#!/usr/bin/env python3
"""Claude Code Stop hook -> claude_done event on the command-center bus.

claude_spawn.sh injects this per session via `claude --settings`. It only acts when the
tmux session running Claude is bound to a task or commander (cc task upsert --session);
everything else (e.g. Claude in an editor) is ignored. Fail-open and silent: it never
prints to stdout and always exits 0, so it cannot block or alter Claude's turn.
"""
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing

MAX_MESSAGE = 4000
TMUX = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"


def tmux(*args: str) -> str:
    return subprocess.check_output([TMUX, *args], text=True, errors="replace", stderr=subprocess.DEVNULL, timeout=2)


def last_assistant_text(event: dict) -> str:
    text = event.get("last_assistant_message")
    if isinstance(text, str) and text.strip():
        return text.strip()
    path = event.get("transcript_path")
    if not path:
        return ""
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 262144))
            data = stream.read()
    except OSError:
        return ""
    for raw in reversed(data.splitlines()):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content") or []
        parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        joined = "\n".join(p for p in parts if p.strip())
        if joined:
            return joined.strip()
    return ""


def notify() -> None:
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return
    event = json.load(sys.stdin)
    if event.get("hook_event_name") != "Stop" or event.get("stop_hook_active"):
        return

    import db

    session = tmux("display-message", "-p", "-t", pane, "#S").strip()
    if not session:
        return
    uri = db.get_db_path().resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=1.0)) as conn:
        conn.row_factory = sqlite3.Row
        binding = db.resolve_session_owner(conn, session)
        if not binding:
            return
        message = last_assistant_text(event)
        tail = [line.strip() for line in tmux("capture-pane", "-p", "-t", pane, "-S", "-25").splitlines() if line.strip()][-20:]
        summary = " ".join(message.split())[:400] if message else (tail[-1][:400] if tail else "Claude Code 回合结束")
        transcript = event.get("transcript_path") or ""
        try:
            offset = os.path.getsize(transcript) if transcript else 0
        except OSError:
            offset = 0
        # One event per finished turn: the transcript only grows, so its size identifies the turn.
        fingerprint = hashlib.sha256(f"{event.get('session_id')}:{offset}:{message[:200]}".encode()).hexdigest()
        db.push_agent_event(
            conn,
            target_owner=binding[0],
            task_id=binding[1],
            kind="claude_done",
            source="claude_hook",
            session_name=session,
            summary=summary,
            payload={
                "message": message[:MAX_MESSAGE],
                "pane_tail": tail,
                "claude_session_id": event.get("session_id") or "",
                "transcript_path": transcript,
                "cwd": event.get("cwd") or "",
            },
            fingerprint=fingerprint,
            dedupe_sec=600,
        )


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.alarm(5)
    try:
        notify()
    except Exception:
        pass
    os._exit(0)
