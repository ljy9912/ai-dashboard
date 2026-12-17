"""Tasks in 独立 Claude Code mode (exec_mode claude_only): the owner talks to Claude Code directly.

No AGY commander. Each such task gets its own Claude Code session in its directory (tmux session
and owner id cc-<task>, started --plain, i.e. without the worker rules):
  - the card's question, comments and approvals are typed into the session;
  - every finished Claude turn (claude_done from the Stop hook) is posted on the card as a reply,
    including turns the owner started in the terminal.
The session is not stopped when the task is done. If it was closed, the next card message starts
it again and resumes the same Claude conversation.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import commanders
import db
import sessions

MODE = "claude_only"
PREFIX = "cc-"  # owner id and tmux session name
ACTOR = "Claude Code"
RETRY_SEC = 120  # after a failed start, wait before trying again
_LABELS = {"comment": "看板评论", "approval": "看板批复", "question": "看板提问", "new_question": "看板提问"}
_LOCK = threading.RLock()
_failed_at: dict[str, float] = {}


def name_for(task_id: str) -> str:
    return PREFIX + commanders.slug(task_id)


def handles(conn, task: dict[str, Any] | None) -> bool:
    return bool(task) and task.get("exec_mode") == MODE and commanders.handles(conn, task)


def _msg_tool() -> Path:
    rel = Path("skills/claude-code-worker/scripts/claude_msg.py")
    for base in (sessions.CONFIG, sessions.ROOT / "kit"):
        if (base / rel).is_file():
            return base / rel
    raise FileNotFoundError("找不到 claude_msg.py")


def _as_text(row) -> str:
    label = _LABELS.get(row["kind"], "看板消息")
    code = f" · 选择 {row['choice_code']}" if row["choice_code"] else ""
    return f"[{label}{code}] {(row['message'] or '').strip()}"


def _unread(conn, task_id: str) -> list:
    return conn.execute("SELECT id, kind, choice_code, message FROM inbox WHERE task_id = ? AND status = 'unread' "
                        "ORDER BY id", (task_id,)).fetchall()


def _ack(conn, task_id: str, ids: list[int], note: str) -> None:
    ts = db.now_iso()
    conn.executemany("UPDATE inbox SET status = 'acked', acked_at = ?, ack_note = ? WHERE id = ?",
                     [(ts, note, i) for i in ids])
    conn.execute("UPDATE tasks SET dispatch_pending = 0 WHERE id = ?", (task_id,))
    conn.commit()


def _bind(conn, task: dict[str, Any]) -> str:
    """Own the task and bind its session, so the Stop hook's claude_done reaches this card."""
    name = name_for(task["id"])
    bound = list(task.get("codex_sessions") or [])
    if task.get("owner_id") != name or name not in bound:
        if name not in bound:
            bound.append(name)
        conn.execute("UPDATE tasks SET owner_id = ?, domain = ?, codex_sessions_json = ? WHERE id = ?",
                     (name, ACTOR, json.dumps(bound, ensure_ascii=False), task["id"]))
        conn.commit()
    return name


def _forward(conn, task_id: str, session: str, rows: list) -> int:
    sent = []
    for row in rows:
        proc = subprocess.run([sys.executable, str(_msg_tool()), session, "-m", _as_text(row)],
                              capture_output=True, text=True, timeout=20)
        if proc.returncode != 0:
            break  # e.g. a choice dialog is open; the next tend() tries again
        sent.append(row["id"])
    if sent:
        _ack(conn, task_id, sent, "已发进 Claude Code 会话")
    return len(sent)


def _last_conversation(conn, task_id: str, session: str) -> str:
    row = conn.execute("SELECT payload_json FROM agent_events WHERE task_id = ? AND session_name = ? "
                       "AND kind = 'claude_done' ORDER BY id DESC LIMIT 1", (task_id, session)).fetchone()
    try:
        sid = str(json.loads(row["payload_json"] or "{}").get("claude_session_id") or "") if row else ""
    except ValueError:
        return ""
    return sid if sessions.CONVERSATION_RE.fullmatch(sid) else ""


def ensure(task_id: str, *, reason: str = "") -> dict[str, Any]:
    """Make sure the task's Claude Code session runs and has every unread card message."""
    with _LOCK, closing(db.connect()) as conn:
        task = db.get_task(conn, task_id)
        if not task:
            return {"ok": False, "message": f"找不到任务 {task_id}"}
        session = _bind(conn, task)
        rows = _unread(conn, task_id)
        if commanders._running(session):
            return {"ok": True, "session": session, "started": False,
                    "forwarded": _forward(conn, task_id, session, rows)}
        if task.get("status") in commanders.FINISHED and not rows:
            return {"ok": True, "skipped": True, "message": "任务已结束"}
        workdir = (task.get("workdir") or "").strip() or str(Path.home())
        resume = _last_conversation(conn, task_id, session)
        text = "\n\n".join(_as_text(r) for r in rows)
        if not resume:
            brief = text or (task.get("detail_md") or task.get("summary") or "").strip()
            text = f"这是看板任务卡 {task_id}「{task.get('title') or ''}」，机主会直接和你对话。\n\n{brief}".strip()
        cmd = [str(sessions._script("claude")), "--plain"] + (["--resume", resume] if resume else []) + [session, workdir]
        if text:
            cmd.append(text)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=sessions._env())
        out = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0:
            _failed_at[task_id] = time.monotonic()
            return {"ok": False, "session": session, "message": out[:300]}
        _failed_at.pop(task_id, None)
        if rows:
            _ack(conn, task_id, [r["id"] for r in rows], "已发给 Claude Code")
        trust = "信任确认" in out
        body = (f"会话 {session} 在 {workdir} " + ("续接原来的对话。" if resume else "接手这张卡。")
                + "到「会话」页打开它直接对话；卡片上的评论和批复也会发给它，它每轮的回复会记在这里。")
        if trust:
            body += "\n\nClaude Code 在等你确认是否信任这个目录：打开会话，用 ↓ 选 Yes 再回车。"
        if reason:
            body += f"\n\n触发：{reason}"
        db.log_task_event(conn, task_id=task_id, actor="system", kind="update",
                          title="启动独立 Claude Code 会话", body=body)
        conn.commit()
        return {"ok": True, "session": session, "started": True, "needs_trust": trust}


def ensure_async(task_id: str, *, reason: str = "", on_done=None) -> None:
    def run() -> None:
        try:
            res = ensure(task_id, reason=reason)
        except Exception as exc:  # noqa: BLE001 - background helper must not raise
            res = {"ok": False, "message": str(exc)}
        if on_done:
            on_done(res)
    threading.Thread(target=run, name=f"claude-direct-{task_id}", daemon=True).start()


def tend() -> bool:
    """Post finished Claude turns on their cards and deliver card messages. True when a card changed."""
    changed, revive = False, []
    with _LOCK, closing(db.connect()) as conn:
        events = conn.execute(
            "SELECT id, target_owner, task_id, kind, session_name, summary, payload_json FROM agent_events "
            "WHERE target_owner LIKE ? AND kind IN ('claude_done', 'claude_gone') AND status = 'unread' ORDER BY id",
            (PREFIX + "%",)).fetchall()
        for ev in events:
            if ev["task_id"] and db.get_task(conn, ev["task_id"]):
                if ev["kind"] == "claude_done":
                    try:
                        payload = json.loads(ev["payload_json"] or "{}")
                    except ValueError:
                        payload = {}
                    body = (payload.get("message") or ev["summary"] or "").strip() or "（这一轮没有文字回复）"
                    db.reply_task(conn, task_id=ev["task_id"], actor=ACTOR, body=body, title="Claude Code 回复",
                                  meta={"session": ev["session_name"]})
                else:
                    db.log_task_event(conn, task_id=ev["task_id"], actor="system", kind="update",
                                      title="Claude Code 会话已结束",
                                      body=f"会话 {ev['session_name']} 已关闭。再在卡片上评论会重新拉起它，并续接原来的对话。")
            db.ack_agent_events(conn, event_id=ev["id"], target_owner=ev["target_owner"])
            changed = True
        conn.commit()
        now = time.monotonic()
        for task in db.list_tasks(conn):
            if task.get("exec_mode") != MODE or not (task.get("owner_id") or "").startswith(PREFIX):
                continue
            rows = _unread(conn, task["id"])
            if not rows:
                continue
            session = name_for(task["id"])
            if commanders._running(session):
                changed = _forward(conn, task["id"], session, rows) > 0 or changed
            elif now - _failed_at.get(task["id"], -RETRY_SEC) >= RETRY_SEC:
                revive.append(task["id"])
    for task_id in revive:
        changed = bool(ensure(task_id, reason="有未读消息但会话不在运行").get("started")) or changed
    return changed
