"""Local session workspace: list, start and stop the tmux sessions the dashboard can attach to.

Three kinds of sessions the user starts from the dashboard:
  claude     Claude Code worker (kit/skills/claude-code-worker/scripts/claude_spawn.sh)
  writer     AGY session the user talks to directly, e.g. for writing (kit/bin/launch_writer.sh)
  commander  AGY dev commander that delegates code work to Claude Code (kit/bin/launch_commander.sh)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / ".gemini" / "config"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
CONVERSATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")

# Installed kit copy first (what the commander uses), then the repo copy.
_SCRIPTS = {
    "claude": "skills/claude-code-worker/scripts/claude_spawn.sh",
    "writer": "bin/launch_writer.sh",
    "commander": "bin/launch_commander.sh",
}
_PREFIX = {"claude": "claude", "writer": "write"}


def _script(kind: str) -> Path:
    rel = _SCRIPTS[kind]
    for base in (CONFIG, ROOT / "kit"):
        path = base / rel
        if path.is_file():
            return path
    raise FileNotFoundError(f"缺少启动脚本 {rel}，请重新运行 ./install.sh")


def _tmux(*args: str, timeout: float = 5.0) -> subprocess.CompletedProcess:
    return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=timeout)


def session_exists(name: str) -> bool:
    return _tmux("has-session", "-t", "=" + name).returncode == 0


def _default_name(kind: str) -> str:
    stamp = time.strftime("%m%d-%H%M")
    base = f"{_PREFIX[kind]}-{stamp}"
    name, n = base, 2
    while session_exists(name):
        name, n = f"{base}-{n}", n + 1
    return name


def spawn(kind: str, *, name: str = "", cwd: str = "", prompt: str = "", resume: str = "") -> dict[str, Any]:
    """Start a session and return {session, message}. Raises ValueError for bad input."""
    if kind not in _SCRIPTS:
        raise ValueError("会话类型只能是 claude / writer / commander")
    if kind == "commander":
        script = _script(kind)
        proc = subprocess.run([str(script)], capture_output=True, text=True, timeout=20, env=_env())
        output = (proc.stdout + proc.stderr).strip()
        if proc.returncode != 0:
            raise RuntimeError(output or "启动研发总管失败")
        match = re.search(r"会话 (\S+)", output)
        return {"session": match.group(1) if match else "", "message": output}

    name = (name or "").strip() or _default_name(kind)
    if not SESSION_RE.fullmatch(name):
        raise ValueError("会话名仅支持字母、数字、连字符与下划线，且不能以符号开头")
    if session_exists(name):
        raise ValueError(f"会话 {name} 已存在")
    directory = Path(os.path.expanduser((cwd or "").strip() or "~"))
    if not directory.is_dir():
        raise ValueError(f"目录不存在: {directory}")
    resume = (resume or "").strip()
    if resume and not CONVERSATION_RE.fullmatch(resume):
        raise ValueError("对话 ID 无效")
    if resume and kind != "claude":
        raise ValueError("目前只支持续接 Claude Code 对话")

    args = [str(_script(kind))]
    if kind == "claude":
        args.append("--plain")  # Opened by the owner directly, not a commander's worker.
    if resume:
        args += ["--resume", resume]
    args += [name, str(directory)]
    if prompt.strip():
        args.append(prompt.strip())
    proc = subprocess.run(args, capture_output=True, text=True, timeout=30, env=_env())
    output = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        raise RuntimeError(output or f"启动 {name} 失败")
    return {"session": name, "message": output, "needs_trust": "信任确认" in output}


def kill(name: str) -> None:
    if not SESSION_RE.fullmatch(name or ""):
        raise ValueError("会话名无效")
    proc = _tmux("kill-session", "-t", "=" + name)
    if proc.returncode != 0:
        raise ValueError(proc.stderr.strip() or f"找不到会话 {name}")
    forget_claude_state(name)


def forget_claude_state(name: str) -> None:
    if SESSION_RE.fullmatch(name or ""):
        (ROOT / "data" / "claude_state" / f"{name}.json").unlink(missing_ok=True)


def _env() -> dict[str, str]:
    home = str(Path.home())
    path = os.environ.get("PATH", os.defpath)
    return {**os.environ, "PATH": f"{home}/.local/bin:{CONFIG}/skills/command-center/scripts:{path}"}


def _first_user_text(entry: dict[str, Any]) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    text = " ".join(str(content or "").split())
    # Skip slash-command echoes, hook notes and other system-generated turns.
    if not text or text.startswith("<") or text.startswith("Caveat:"):
        return ""
    return text


def recent_claude_conversations(limit: int = 12, running_names: set[str] | None = None) -> list[dict[str, Any]]:
    """Recent Claude Code conversations on this machine, newest first, for one-click resume."""
    if not CLAUDE_PROJECTS.is_dir():
        return []
    files = []
    for project_dir in CLAUDE_PROJECTS.iterdir():
        if not project_dir.is_dir():
            continue
        for f in project_dir.glob("*.jsonl"):
            if CONVERSATION_RE.fullmatch(f.stem) and not f.stem.startswith("agent-"):
                try:
                    files.append((f.stat().st_mtime, f))
                except OSError:
                    pass
    files.sort(reverse=True)
    out = []
    for mtime, path in files[: limit * 2]:
        cwd = title = custom = ""
        try:
            with path.open("rb") as stream:
                head = stream.read(262144)
        except OSError:
            continue
        for raw in head.splitlines():
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            cwd = cwd or str(entry.get("cwd") or "")
            if entry.get("type") == "custom-title":
                custom = str(entry.get("customTitle") or entry.get("title") or "")
            elif entry.get("type") == "summary" and not title:
                title = str(entry.get("summary") or "")
            elif entry.get("type") == "user" and not title and not entry.get("isMeta"):
                title = _first_user_text(entry)
            if cwd and (title or custom):
                break
        if not (title or custom):
            continue  # Empty or tool-only transcripts are not worth resuming.
        out.append({
            "id": path.stem,
            "cwd": cwd,
            "title": (custom or title)[:120],
            "name": custom,
            "running": bool(custom and running_names and custom in running_names),
            "updated_at": int(mtime),
        })
        if len(out) >= limit:
            break
    return out


def describe(items: list[dict[str, Any]], bindings: dict[str, tuple[str, str]], tasks: dict[str, str]) -> list[dict[str, Any]]:
    """Annotate live tmux items with their group and task binding for the sessions view."""
    out = []
    for item in items:
        name = item.get("session", "")
        if ":" in name:
            continue  # Remote fleet overlay entries are shown on the fleet page.
        kind = item.get("kind", "other")
        if name.startswith(("Aagy_", "Bagy_", "Cagy_", "Acmd_")) or name == "chief":
            # Commander sessions follow the launcher naming regardless of their harness.
            group = "commander"
        elif kind == "agy":
            group = "writer"
        elif kind in ("claude", "codex", "opencode"):
            group = kind
        else:
            group = "other"
        owner, task = bindings.get(name, ("", ""))
        if name.startswith("Acmd_") and not task:
            # A per-task commander: Acmd_<task slug>, e.g. Acmd_ask-003 -> ASK-003.
            slug = name[len("Acmd_"):]
            task = next((tid for tid in tasks if re.sub(r"[^a-z0-9-]", "-", tid.lower()) == slug), "")
            owner = "cmd-" + slug
        out.append({
            **{k: item.get(k) for k in ("session", "kind", "state", "state_detail", "is_working",
                                        "cwd", "pane_tail", "model", "context_pct")},
            "group": group,
            "owner": owner,
            "task_id": task,
            "task_title": tasks.get(task, ""),
        })
    order = {"commander": 0, "claude": 1, "opencode": 2, "writer": 3, "codex": 4, "other": 5}
    out.sort(key=lambda x: (order.get(x["group"], 9), x["session"]))
    return out
