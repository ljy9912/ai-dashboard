#!/usr/bin/env python3
"""Fail-open remote Codex completion hook -> central AGY Command Center HTTPS API."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import urllib.request
from pathlib import Path


def _load_env() -> dict[str, str]:
    env = dict(os.environ)
    cfg = Path.home() / ".gemini/config/command-center.env"
    if cfg.is_file():
        for raw in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            env.setdefault(k, v.strip().strip('"').strip("'"))
    return env


def notify() -> None:
    env = _load_env()
    api_url = env.get("CC_API_URL", "").strip()
    token = env.get("CC_API_TOKEN", "").strip()
    host_id = env.get("CC_HOST_ID", "").strip()
    pane = os.environ.get("TMUX_PANE", "").strip()
    if not api_url or not pane:
        return

    event = json.loads(sys.argv[1]) if len(sys.argv) > 1 else json.load(sys.stdin)
    if event.get("type") != "agent-turn-complete" and event.get("hook_event_name") not in (
        "Stop", "SessionEnd", "Interrupt"
    ):
        return

    tmux_bin = shutil.which("tmux", path="/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")) or "tmux"
    session = subprocess.check_output(
        [tmux_bin, "display-message", "-p", "-t", pane, "#S"],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=0.3,
    ).strip()
    if not session:
        return

    raw_tail = subprocess.check_output(
        [tmux_bin, "capture-pane", "-t", pane, "-p", "-S", "-25"],
        text=True,
        errors="replace",
        stderr=subprocess.DEVNULL,
        timeout=0.4,
    )
    tail = [line.strip() for line in raw_tail.splitlines() if line.strip()][-20:]
    message = event.get("last-assistant-message") or event.get("last_assistant_message") or ""
    turn_id = event.get("turn-id") or event.get("turn_id")

    payload = {
        "host": host_id,
        "session": session,
        "tail": tail,
        "message": str(message)[:600],
        "turn_id": turn_id,
    }
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        api_url.rstrip("/") + "/api/rpc/codex_notify",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=1.8):
        pass


if __name__ == "__main__":
    signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
    signal.setitimer(signal.ITIMER_REAL, 2.2)
    try:
        notify()
    except Exception:
        pass
