"""One AGY commander process per local development task.

A single long-lived commander accumulates every task in one context. Instead, each task
handled on this machine gets its own commander: owner_id cmd-<task>, tmux session
Acmd_<task>, started in the task's directory with the shared dev-commander agent. It is
started when the task is created or receives a message and stopped once the task is done
or archived and nothing is left for it to read.
"""
from __future__ import annotations

import re
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import db
import sessions
import ssh_fleet

DEFAULT_OWNER = "dev-commander"
OWNER_PREFIX = "cmd-"
SESSION_PREFIX = "Acmd_"
FINISHED = ("done", "archived")
IDLE_GRACE_SEC = 300  # keep a finished task's commander a little longer for follow-ups
_LOCK = threading.Lock()
_finished_since: dict[str, float] = {}


def slug(task_id: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", task_id.lower())


def owner_for(task_id: str) -> str:
    return OWNER_PREFIX + slug(task_id)


def session_for(task_id: str) -> str:
    return SESSION_PREFIX + slug(task_id)


def is_task_commander(owner: str) -> bool:
    return (owner or "").startswith(OWNER_PREFIX)


_SHELLS = {"bash", "zsh", "sh", "dash", "fish"}
_STARTUP_GRACE_SEC = 30  # 刚启动的会话里短暂只有启动脚本，不能当成空壳


def _running(session: str) -> bool:
    return subprocess.run(["tmux", "has-session", "-t", "=" + session], capture_output=True, timeout=3).returncode == 0


def _hollow(session: str) -> bool:
    """会话还在，但里面只剩一个空 shell，没有 agy。
    典型来源：总管被关掉后，网页终端对同名会话用 new-session -A 重新建了个空壳。
    只看会话名会把它当成“总管在运行”，于是永远不会重新拉起。"""
    try:
        out = subprocess.run(["tmux", "display-message", "-p", "-t", f"={session}:",
                              "#{pane_current_command}|#{session_created}"],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        cmd, _, created = out.partition("|")
        return cmd in _SHELLS and time.time() - int(created) > _STARTUP_GRACE_SEC
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def _launcher() -> Path:
    for base in (sessions.CONFIG, sessions.ROOT / "kit"):
        path = base / "bin" / "launch_commander.sh"
        if path.is_file():
            return path
    raise FileNotFoundError("缺少 launch_commander.sh，请重新运行 ./install.sh")


def handles(conn, task: dict[str, Any] | None) -> bool:
    """True when the task is worked on this machine by an AGY commander (not a remote host)."""
    if not task:
        return False
    host = db.resolve_task_target_host(conn, task)
    return not host or db.is_local_host_id(host)


def adopt(conn, task: dict[str, Any]) -> str:
    """Give a local task its own commander identity (owner) if it still belongs to the shared one."""
    owner = task.get("owner_id") or ""
    if is_task_commander(owner) or owner not in ("", DEFAULT_OWNER):
        return owner
    new_owner = owner_for(task["id"])
    db.set_commander(conn, commander_id=new_owner, namespace=task.get("namespace") or "general",
                     name=f"总管·{task['id']}", host=ssh_fleet.LOCAL_HOST_ID,
                     role=f"任务 {task['id']} 的专属研发总管")
    conn.execute("UPDATE tasks SET owner_id = ? WHERE id = ?", (new_owner, task["id"]))
    # Events already queued for the shared commander about this task follow it.
    conn.execute("UPDATE agent_events SET target_owner = ? WHERE task_id = ? AND target_owner = ? AND status = 'unread'",
                 (new_owner, task["id"], DEFAULT_OWNER))
    conn.commit()
    return new_owner


def ensure(task_id: str, *, reason: str = "") -> dict[str, Any]:
    """Make sure the task's own commander exists and is running."""
    with _LOCK, closing(db.connect()) as conn:
        task = db.get_task(conn, task_id)
        if not task:
            return {"ok": False, "message": f"找不到任务 {task_id}"}
        if task.get("status") in FINISHED and not _has_unread(conn, task):
            return {"ok": True, "skipped": True, "message": "任务已结束"}
        owner = adopt(conn, task)
        if not is_task_commander(owner):
            return {"ok": True, "skipped": True, "message": f"任务由 {owner} 负责"}
        session = session_for(task_id)
        _finished_since.pop(task_id, None)
        if _running(session):
            if not _hollow(session):
                return {"ok": True, "session": session, "owner": owner, "started": False}
            # 只剩空 shell 的壳会话：清掉，下面重新拉起总管
            subprocess.run(["tmux", "kill-session", "-t", "=" + session], capture_output=True, timeout=5)
        workdir = (task.get("workdir") or "").strip() or str(Path.home())
        cmd = [str(_launcher()), "--task", task_id, "--cwd", workdir]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env=sessions._env())
        if proc.returncode != 0:
            return {"ok": False, "session": session, "message": (proc.stdout + proc.stderr).strip()[:300]}
        db.log_task_event(conn, task_id=task_id, actor="system", kind="update",
                          title="启动专属研发总管", body=f"会话 {session}（{owner}）在 {workdir} 接手这张任务卡。"
                          + (f" 触发：{reason}" if reason else ""))
        conn.commit()
        threading.Thread(target=_watch_trust_prompt, args=(task_id, session, workdir), daemon=True).start()
        return {"ok": True, "session": session, "owner": owner, "started": True}


def _watch_trust_prompt(task_id: str, session: str, workdir: str) -> None:
    """agy stops at "Do you trust the contents of this project?" in a directory it has not seen.
    The commander cannot answer that itself, so tell the owner on the task card instead of
    letting the task sit silently."""
    for _ in range(20):
        time.sleep(1.5)
        try:
            screen = subprocess.run(["tmux", "capture-pane", "-p", "-t", f"={session}:"], capture_output=True,
                                    text=True, errors="replace", timeout=2).stdout
        except (OSError, subprocess.SubprocessError):
            return
        if "trust the contents of this project" in screen:
            with closing(db.connect()) as conn:
                db.log_task_event(conn, task_id=task_id, actor="system", kind="alert", title="总管在等目录信任确认",
                                  body=f"agy 第一次进入 {workdir}，停在“是否信任此目录”。到「会话」页打开 {session}，"
                                       "确认是你的项目后按回车（默认选中 Yes），总管就会开始工作。")
                conn.commit()
            return
        if "? for shortcuts" in screen or "esc to cancel" in screen:
            return


def ensure_async(task_id: str, *, reason: str = "", on_done=None) -> None:
    def run() -> None:
        try:
            res = ensure(task_id, reason=reason)
        except Exception as exc:  # noqa: BLE001 - background helper must not raise
            res = {"ok": False, "message": str(exc)}
        if on_done:
            on_done(res)
    threading.Thread(target=run, name=f"commander-{task_id}", daemon=True).start()


def _has_unread(conn, task: dict[str, Any]) -> bool:
    owner = task.get("owner_id") or ""
    if conn.execute("SELECT 1 FROM agent_events WHERE target_owner = ? AND status = 'unread' LIMIT 1",
                    (owner,)).fetchone():
        return True
    return bool(conn.execute("SELECT 1 FROM inbox WHERE task_id = ? AND status = 'unread' LIMIT 1",
                             (task["id"],)).fetchone())


def reap() -> list[str]:
    """Stop the commanders of tasks that are finished and have nothing left to read."""
    stopped = []
    try:
        out = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True,
                             text=True, timeout=3).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return stopped
    live = [s for s in out if s.startswith(SESSION_PREFIX)]
    if not live:
        return stopped
    with closing(db.connect()) as conn:
        tasks = {session_for(t["id"]): t for t in db.list_tasks(conn) if is_task_commander(t.get("owner_id") or "")}
        now = time.monotonic()
        for session in live:
            task = tasks.get(session)
            if task is None:
                continue  # Not ours to judge (e.g. a task that was deleted while its commander ran).
            if task.get("status") not in FINISHED or _has_unread(conn, task):
                _finished_since.pop(task["id"], None)
                continue
            since = _finished_since.setdefault(task["id"], now)
            if now - since < IDLE_GRACE_SEC:
                continue
            subprocess.run(["tmux", "kill-session", "-t", "=" + session], capture_output=True, timeout=5)
            db.log_task_event(conn, task_id=task["id"], actor="system", kind="update",
                              title="结束专属研发总管", body=f"任务已{'完成' if task['status'] == 'done' else '归档'}，会话 {session} 已结束。")
            conn.commit()
            _finished_since.pop(task["id"], None)
            stopped.append(session)
    return stopped


def list_running() -> list[dict[str, Any]]:
    try:
        out = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True,
                             text=True, timeout=3).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []
    return [{"session": s} for s in out if s.startswith(SESSION_PREFIX)]


def tend() -> None:
    """Periodic upkeep: revive task commanders that have unread work, retire finished ones."""
    with closing(db.connect()) as conn:
        rows = conn.execute("""
            SELECT DISTINCT t.id FROM tasks t
            WHERE t.owner_id LIKE 'cmd-%' AND (
                EXISTS (SELECT 1 FROM agent_events e WHERE e.target_owner = t.owner_id AND e.status = 'unread')
                OR EXISTS (SELECT 1 FROM inbox i WHERE i.task_id = t.id AND i.status = 'unread'))
        """).fetchall()
    for row in rows:
        if not _running(session_for(row["id"])):
            ensure(row["id"], reason="有未读消息但总管不在运行")
    reap()
