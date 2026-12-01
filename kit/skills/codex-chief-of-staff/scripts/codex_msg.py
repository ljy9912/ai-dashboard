#!/usr/bin/env python3
"""Safe unified message dispatcher for live Codex TUI tmux sessions.

Verified on Codex CLI 0.172.0:
- --mode steer:  In Working state, uses bracketed paste (-p) + Enter to inject
                 immediately into the active turn (does not interrupt running
                 tools like clock.sleep; takes effect as soon as the tool returns).
                 In Idle state, sends immediately with Enter.
- --mode queue:  In Working state, uses bracketed paste (-p) + Tab to enqueue into
                 visible `Queued follow-up inputs` (runs as next turn after current
                 turn completes). In Idle state, falls back to Enter so text is not
                 left stranded in the composer.
- --via cli:     Uses `codex queue --thread <UUID> --message ...` (never touches
                 TUI composer; safe even if user has draft text; queues silently in
                 queue_1.sqlite and drains automatically once the active turn finishes).
"""

import argparse
import os
import re
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import time




TMUX_BIN = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"

def capture(session: str, lines: int = 45) -> str:
    return subprocess.check_output(
        [TMUX_BIN, "capture-pane", "-p", "-S", f"-{lines}", "-t", session],
        text=True,
        errors="replace",
    )


def parse_tui(pane: str) -> dict:
    non_empty = [l.strip() for l in pane.splitlines() if l.strip()]
    tail = "\n".join(non_empty[-25:])
    working = bool(re.search(r"•\s*Working\s*\(", tail))
    has_ctx = any("Context " in l and "·" in l for l in non_empty[-10:])
    has_modal = any(
        k in tail for k in ("Update now", "Select Model", "Select Reasoning", "Skip until next version")
    )
    composer = ""
    for l in reversed(non_empty[-12:]):
        if l.startswith("›"):
            composer = l[1:].strip()
            break
    has_draft = bool(composer) and composer != "Ask Codex to do anything"
    has_queued_ui = "Queued follow-up inputs" in tail
    return {
        "working": working,
        "has_ctx": has_ctx,
        "has_modal": has_modal,
        "composer": composer,
        "has_draft": has_draft,
        "has_queued_ui": has_queued_ui,
    }


def paste_and_key(session: str, text: str, submit_key: str) -> None:
    buf_name = f"codex_msg_{os.getpid()}"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
        # Strip trailing newline so bracketed paste doesn't leave an extra blank line
        tf.write(text.rstrip("\n"))
        tmp_path = tf.name
    try:
        subprocess.check_call([TMUX_BIN, "load-buffer", "-b", buf_name, tmp_path])
        subprocess.check_call([TMUX_BIN, "paste-buffer", "-p", "-b", buf_name, "-t", session])
    finally:
        subprocess.run([TMUX_BIN, "delete-buffer", "-b", buf_name], stderr=subprocess.DEVNULL)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    time.sleep(0.35)
    subprocess.check_call([TMUX_BIN, "send-keys", "-t", session, submit_key])


def resolve_thread_id(prefix: str) -> str:
    db = os.path.expanduser("~/.codex/state_5.sqlite")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT id FROM threads WHERE id LIKE ? ORDER BY updated_at DESC",
            (prefix + "%",),
        ).fetchall()
    finally:
        con.close()
    if len(rows) == 1:
        return rows[0][0]
    if len(rows) > 1:
        raise RuntimeError(f"Ambiguous thread prefix '{prefix}': {len(rows)} matches")
    raise RuntimeError(f"Thread '{prefix}' not found in state_5.sqlite")


def send_via_cli(thread_prefix: str, text: str) -> None:
    tid = resolve_thread_id(thread_prefix)
    subprocess.check_call(["codex", "queue", "--thread", tid, "--message", text])


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe steer/queue message sender for Codex sessions.")
    ap.add_argument("target", help="tmux session name (for --via tui) or thread UUID/prefix (for --via cli)")
    ap.add_argument("--mode", choices=["steer", "queue"], default="steer",
                    help="steer=inject immediately into active turn (Enter); queue=wait for next turn (Tab or CLI)")
    ap.add_argument("--via", choices=["tui", "cli"], default="tui",
                    help="tui=bracketed paste into live tmux TUI; cli=codex queue (queue mode only)")
    ap.add_argument("-m", "--message", help="Message string")
    ap.add_argument("-f", "--file", help="Read message from file (or '-' for stdin)")
    ap.add_argument("--dry-run", action="store_true", help="Inspect state without sending")
    args = ap.parse_args()

    if bool(args.message) == bool(args.file):
        ap.error("Provide exactly one of --message or --file")

    if args.file:
        text = sys.stdin.read() if args.file == "-" else open(args.file, "r", encoding="utf-8").read()
    else:
        text = args.message

    text = text.strip("\n")
    if not text.strip():
        print("ABORT: empty message", file=sys.stderr)
        return 2

    if args.via == "cli":
        if args.mode == "steer":
            print("ABORT: --via cli only supports --mode queue (CLI cannot steer an active turn). Use --via tui for steer.", file=sys.stderr)
            return 2
        if args.dry_run:
            tid = resolve_thread_id(args.target)
            print(f"[DRY-RUN] cli queue -> {tid} ({len(text)} chars)")
            return 0
        send_via_cli(args.target, text)
        return 0

    # TUI delivery path
    pane = capture(args.target)
    st = parse_tui(pane)
    if not st["has_ctx"] or st["has_modal"]:
        print(f"ABORT: [{args.target}] is not at a ready Codex TUI prompt (has_ctx={st['has_ctx']}, has_modal={st['has_modal']}).", file=sys.stderr)
        return 3
    if st["has_draft"]:
        print(f"ABORT: [{args.target}] has unsent draft text in composer: {st['composer']!r}. Use --via cli --mode queue if you want zero-interference queueing.", file=sys.stderr)
        return 4

    state_str = "Working" if st["working"] else "Idle"
    if args.mode == "queue" and st["working"]:
        key = "Tab"
        effective = "queue (visible TUI Queued follow-up inputs)"
    else:
        key = "Enter"
        effective = "steer (inject into active turn)" if st["working"] else "send immediately (session Idle)"

    if args.dry_run:
        print(f"[DRY-RUN] [{args.target}] state={state_str} -> key={key} ({effective}), {len(text)} chars, {text.count(chr(10))+1} line(s)")
        return 0

    paste_and_key(args.target, text, key)
    time.sleep(0.8)
    after = parse_tui(capture(args.target))
    if after["has_draft"]:
        print(f"WARN: composer still contains draft text after sending: {after['composer']!r}", file=sys.stderr)
        return 5

    print(f"OK [{args.target}] state={state_str} -> {effective} (queued_ui={after['has_queued_ui']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
