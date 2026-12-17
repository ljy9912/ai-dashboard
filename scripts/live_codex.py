#!/usr/bin/env python3
"""Read-only adapter importing codex_board.py to expose structured live tmux/Codex status."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import db

CODEX_BOARD_PATH = Path(
    os.environ.get(
        "CODEX_BOARD_SCRIPT",
        Path.home() / ".gemini/config/skills/codex-chief-of-staff/scripts/codex_board.py",
    )
)

TMUX_BIN = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"
_BOARD_MOD = None


def _load_board_module():
    global _BOARD_MOD
    if _BOARD_MOD is not None:
        return _BOARD_MOD
    if not CODEX_BOARD_PATH.exists():
        return None
    spec = importlib.util.spec_from_file_location("_codex_board_ro", str(CODEX_BOARD_PATH))
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_codex_board_ro"] = mod
    spec.loader.exec_module(mod)
    _BOARD_MOD = mod
    return mod


def _norm_ts_sec(ts: Any) -> int:
    try:
        v = int(ts or 0)
        if v > 10**12:
            v //= 1000
        return v
    except Exception:
        return 0


CLAUDE_STATE_DIR = Path(__file__).resolve().parents[1] / "data" / "claude_state"


def claude_hook_state(session: str) -> str:
    """working / idle as last recorded by claude_hook_notify.py, or "" when unknown."""
    try:
        return str(json.loads((CLAUDE_STATE_DIR / f"{session}.json").read_text()).get("state") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def collect_live_codex() -> list[dict[str, Any]]:
    """Return structured list of active tmux sessions enriched with Codex SQLite ground truth."""
    mod = _load_board_module()
    if mod is None:
        return []
    try:
        threads, in_progress, queued, goals, last_user = mod.load_codex_state()
        tmux_list = mod.inspect_tmux()
    except Exception:
        return []

    tail_cache: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    for raw in tmux_list:
        sname = raw.get("session", "")
        native_agy = sname.startswith(("Aagy_", "Bagy_", "Cagy_")) or sname == "chief" or raw.get("kind") == "agy"
        kind = "agy" if native_agy else raw.get("kind", "other")
        state_detail = raw.get("state", "Idle")
        is_working = state_detail.startswith("Working")
        if kind == "claude" and not is_working and not state_detail.startswith("Waiting"):
            # The screen misses activity when the view is scrolled or in fullscreen mode; the hooks don't.
            if claude_hook_state(sname) == "working":
                is_working = True
                state_detail = "Working (hook)"
        if is_working:
            state_short = "Working"
        elif kind == "claude" and state_detail.startswith("Waiting"):
            state_short = "Waiting"
        else:
            state_short = "Idle" if kind in ("codex", "claude") else "Active"

        if kind != "codex":
            claude_turn_started_at_ms = 0
            if kind == "claude" and is_working:
                try:
                    hook = json.loads((CLAUDE_STATE_DIR / f"{sname}.json").read_text())
                    if hook.get("state") == "working" and hook.get("at"):
                        claude_turn_started_at_ms = int(hook["at"]) * 1000
                except (OSError, ValueError, AttributeError):
                    pass
            items.append(
                {
                    "session": sname,
                    "kind": kind,
                    "native_commander": native_agy,
                    "sid": "",
                    "state": state_short,
                    "state_detail": "AGY 指挥会话" if native_agy else state_detail,
                    "is_working": is_working if kind == "claude" else False,
                    "model": raw.get("cmd", "-"),
                    "context_pct": None,
                    "warn_ctx": False,
                    "in_progress": 0,
                    "queued": 0,
                    "goal": False,
                    "title": "",
                    "cwd": raw.get("cwd", ""),
                    "last_user_ts": 0,
                    "last_user_fmt": "",
                    "last_user_text": "",
                    "pane_tail": raw.get("pane_tail", ""),
                    "updated_at": 0,
                    "updated_fmt": "",
                    "turn_started_at_ms": claude_turn_started_at_ms,
                }
            )
            continue

        tid = mod.match_thread(raw, threads, last_user, tail_cache, in_progress)
        tinfo = threads.get(tid) if tid else None
        ctx = raw.get("context_pct")
        model_str = raw.get("tui_model") or (
            f"{tinfo['model']} {tinfo['effort']}".strip() if tinfo else "?"
        )
        lu_ts = 0
        lu_txt = ""
        if tid and tid in last_user:
            lu_ts = _norm_ts_sec(last_user[tid][0])
            lu_txt = last_user[tid][1][:220]
        upd_ts = _norm_ts_sec(tinfo["updated_at"]) if tinfo else lu_ts

        turn_started_at_ms = 0
        if is_working and tid:
            _turn = latest_turn(tid)
            if _turn and _turn["started_at"]:
                turn_started_at_ms = int(_turn["started_at"]) * 1000

        items.append(
            {
                "session": sname,
                "kind": "codex",
                "sid": tid or "unmapped",
                "rollout_path": tinfo.get("rollout_path") if tinfo else None,
                "state": state_short,
                "state_detail": state_detail,
                "is_working": is_working,
                "model": model_str,
                "context_pct": ctx,
                "warn_ctx": bool(ctx is not None and ctx >= 80),
                "in_progress": int(in_progress.get(tid, 0)) if tid else 0,
                "queued": int(queued.get(tid, 0)) if tid else 0,
                "goal": bool((tid and tid in goals) or raw.get("goal_flag")),
                "title": (tinfo["title"][:120] if tinfo else ""),
                "cwd": raw.get("cwd") or (tinfo["cwd"] if tinfo else ""),
                "last_user_ts": lu_ts,
                "last_user_fmt": mod.fmt_ts(lu_ts) if lu_ts else "",
                "last_user_text": lu_txt,
                "pane_tail": raw.get("pane_tail", "")[:220],
                "updated_at": upd_ts,
                "updated_fmt": mod.fmt_ts(upd_ts) if upd_ts else "",
                "turn_started_at_ms": turn_started_at_ms,
            }
        )
    return items


def latest_turn(thread_id):
    """Read the latest turn and any still-open turn in one ledger snapshot."""
    if not thread_id or thread_id == "unmapped":
        return None
    history = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "thread_history_1.sqlite"
    try:
        with closing(sqlite3.connect(history.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("""
                SELECT turn_id, status, started_at, completed_at, rollout_end_byte_offset,
                       EXISTS(SELECT 1 FROM thread_turns WHERE thread_id=? AND status='inProgress') AS busy
                FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1
            """, (thread_id, thread_id)).fetchone()
    except sqlite3.Error:
        return None


def pane_busy(lines):
    tail = " ".join(lines).casefold()
    if any(marker in tail for marker in ("esc to interrupt", "• working (", "• compacting context")):
        return True
    # Background shells can survive a finished turn. Require its visible end marker in that case.
    return "background terminals running" in tail and not any(
        re.match(r"^[─•\s]*Worked for \d", line) for line in lines
    )


def rollout_caught_up(path, end_offset):
    """Veto an indexed completion if the rollout already started a newer turn."""
    if not path:
        return True  # Some installations have only the SQLite history.
    if end_offset is None:
        return False
    try:
        with open(path, "rb") as stream:
            if stream.seek(0, os.SEEK_END) < end_offset:
                return False
            stream.seek(end_offset)
            for line in stream:
                entry = json.loads(line)
                if entry.get("type") == "event_msg" and entry["payload"].get("type") == "task_started":
                    return False
    except (OSError, ValueError, KeyError):
        return False
    return True


def tmux_output(*args):
    return subprocess.check_output([TMUX_BIN, *args], text=True, errors="replace",
                                   stderr=subprocess.DEVNULL, timeout=0.08)


def capture_tail(target):
    text = tmux_output("capture-pane", "-t", target, "-p", "-S", "-25")
    return [line.strip() for line in text.splitlines() if line.strip()][-20:]


def push_pane_event(conn, session, binding, kind, source, lines, message="", turn_id=None):
    fingerprint = turn_id if kind == "codex_done" and turn_id else hashlib.sha256("\n".join(lines[-5:]).encode()).hexdigest()
    body = [line for line in lines if not line.startswith(("›", "←", "Worked for ", "• Working ("))
            and "Context " not in line and "for shortcuts" not in line]
    summary_lines = message.strip().splitlines() or body
    payload = {"pane_tail": lines}
    if turn_id:
        payload["turn_id"] = turn_id
    return db.push_agent_event(conn, target_owner=binding[0], task_id=binding[1], kind=kind,
                               source=source, session_name=session, payload=payload,
                               summary=summary_lines[-1][:500] if summary_lines else kind,
                               fingerprint=fingerprint, dedupe_sec=60)


def collect_snapshot():
    """Bound the entire external board scan, including any stalled tmux or ps child."""
    with subprocess.Popen([sys.executable, __file__], stdout=subprocess.PIPE, start_new_session=True) as worker:
        try:
            output, _ = worker.communicate(timeout=4)
        except subprocess.TimeoutExpired:
            os.killpg(worker.pid, signal.SIGKILL)
            raise
        if worker.returncode:
            raise subprocess.CalledProcessError(worker.returncode, worker.args)
    return json.loads(output)


if __name__ == "__main__":
    json.dump(collect_live_codex(), sys.stdout, ensure_ascii=False)
