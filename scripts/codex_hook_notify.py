#!/usr/bin/env python3
"""Fail-open adapter for Codex top-level notify (argv) or lifecycle hooks (stdin)."""
import os
import signal
import sys


def notify():
    import subprocess
    import json
    import sqlite3
    from pathlib import Path
    from contextlib import closing

    import db
    import live_codex

    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return
    event = json.loads(sys.argv[1]) if len(sys.argv) > 1 else json.load(sys.stdin)
    if event.get("type") != "agent-turn-complete" and event.get("hook_event_name") not in (
        "Stop", "SessionEnd", "Interrupt"
    ):
        return
    session = live_codex.tmux_output("display-message", "-p", "-t", pane, "#S").strip()
    uri = db.get_db_path().resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=0.02)) as conn:
        conn.row_factory = sqlite3.Row
        binding = db.resolve_session_owner(conn, session)
        if not binding:
            return
        if os.environ.get("TMUX") and (event.get("thread-id") or event.get("session_id")):
            # A shared daemon may inherit somebody else's pane. Verify process ancestry.
            pane_pid = live_codex.tmux_output("display-message", "-p", "-t", pane, "#{pane_pid}").strip()
            pid = os.getppid()
            while str(pid) != pane_pid:
                if pid <= 1:
                    return
                pid = int(subprocess.check_output(["ps", "-p", str(pid), "-o", "ppid="], text=True, timeout=.04))
        thread = event.get("thread-id")
        if thread:
            state = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "state_5.sqlite"
            if state.exists():
                # Internal title-generation threads also emit notify, but have no user thread row.
                with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True, timeout=.015)) as codex:
                    fields = {r[1] for r in codex.execute("PRAGMA table_info(threads)")}
                    user_filter = " AND thread_source='user'" if "thread_source" in fields else ""
                    if not codex.execute("SELECT 1 FROM threads WHERE id=?" + user_filter,
                                         (thread,)).fetchone():
                        return
        tail = live_codex.capture_tail(pane)
        message = event.get("last-assistant-message") or event.get("last_assistant_message") or ""
        live_codex.push_pane_event(conn, session, binding, "codex_done", "codex_hook", tail,
                                   message, event.get("turn-id") or event.get("turn_id"))


if __name__ == "__main__":
    # Also bound stalled stdin, filesystem queries and cumulative tmux latency.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.setitimer(signal.ITIMER_REAL, 0.14)
    try:
        notify()
    except Exception:
        pass
