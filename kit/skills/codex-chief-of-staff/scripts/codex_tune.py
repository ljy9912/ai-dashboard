#!/usr/bin/env python3
"""Safely tune a live Codex TUI tmux session's model, reasoning effort, or /fast mode.

Uses live tmux capture-pane parsing rather than blind keystrokes:
- Refuses to inject keys while the pane is Working or has unsent user text.
- Uses 's' (session-only) in Codex /model menu by default so ~/.codex/config.toml stays untouched.
- Makes /fast on|off idempotent by checking the live status bar first.
"""

import argparse
import re
import os
import shutil
import subprocess
import sys
import time


TMUX_BIN = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"

def capture(session, lines=40):
    out = subprocess.check_output(
        [TMUX_BIN, "capture-pane", "-p", "-S", f"-{lines}", "-t", session],
        text=True,
        errors="replace",
    )
    return out


def send(session, *keys, delay=0.25):
    subprocess.check_call([TMUX_BIN, "send-keys", "-t", session, *keys])
    if delay > 0:
        time.sleep(delay)


def parse_status(pane):
    lines = [l.rstrip() for l in pane.splitlines()]
    non_empty = [l.strip() for l in lines if l.strip()]
    tail = "\n".join(non_empty[-20:])
    working = bool(re.search(r"•\s*Working\s*\(", tail))
    status_line = ""
    for l in reversed(non_empty[-12:]):
        if "Context " in l and "·" in l:
            status_line = l
            break
    fast_on = bool(re.search(r"\bfast\b", status_line))
    # Check composer line
    composer_text = ""
    for idx in range(len(non_empty) - 1, -1, -1):
        l = non_empty[idx]
        if l.startswith("›"):
            composer_text = l[1:].strip()
            break
    has_draft = bool(composer_text) and composer_text != "Ask Codex to do anything"
    return {
        "working": working,
        "status_line": status_line,
        "fast_on": fast_on,
        "composer": composer_text,
        "has_draft": has_draft,
    }


def parse_menu(pane):
    """Parse numbered popup menu lines like '› 3. GPT-6.1 Terra (current) ...'."""
    items = []
    cur_idx = None
    for line in pane.splitlines():
        m = re.match(r"^\s*(›)?\s*(\d+)\.\s+(.+?)\s*$", line)
        if m:
            is_cur = bool(m.group(1))
            num = int(m.group(2))
            text = m.group(3).strip()
            if is_cur:
                cur_idx = len(items)
            items.append((num, text))
    return items, cur_idx


def move_and_select(session, cur_idx, target_idx, confirm_key="Enter"):
    diff = target_idx - cur_idx
    if diff > 0:
        for _ in range(diff):
            send(session, "Down", delay=0.12)
    elif diff < 0:
        for _ in range(-diff):
            send(session, "Up", delay=0.12)
    send(session, confirm_key, delay=0.55)


def open_model_menu(session):
    send(session, "/model", delay=0.45)
    send(session, "Enter", delay=0.6)
    pane = capture(session, 35)
    if "Select Model" not in pane:
        # Sometimes first Enter only completes the slash command
        send(session, "Enter", delay=0.6)
        pane = capture(session, 35)
    return pane


def set_model_effort(session, model_query, effort_query, save_default=False):
    pane = open_model_menu(session)
    if "Select Model" not in pane:
        send(session, "Escape", delay=0.2)
        raise RuntimeError("Failed to open /model selector popup.")

    items, cur_idx = parse_menu(pane)
    if not items or cur_idx is None:
        send(session, "Escape", delay=0.2)
        raise RuntimeError("Could not parse /model menu items.")

    if model_query:
        q = model_query.lower().replace("_", "-")
        matches = [
            i for i, (_, txt) in enumerate(items)
            if q in txt.lower().replace(" ", "-") or q in txt.lower()
        ]
        if not matches:
            send(session, "Escape", delay=0.2)
            avail = ", ".join(txt.split("  ")[0] for _, txt in items)
            raise RuntimeError(f"Model '{model_query}' not found. Available: {avail}")
        target_i = matches[0]
    else:
        target_i = cur_idx

    move_and_select(session, cur_idx, target_i, confirm_key="Enter")
    pane2 = capture(session, 35)
    if "Select Reasoning Level" not in pane2:
        send(session, "Escape", delay=0.2)
        raise RuntimeError("Failed to open reasoning level submenu.")

    eff_items, eff_cur = parse_menu(pane2)
    if not eff_items or eff_cur is None:
        send(session, "Escape", delay=0.2)
        raise RuntimeError("Could not parse reasoning level menu.")

    eff_map = {
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "extra high",
        "extra-high": "extra high",
        "max": "max",
        "ultra": "ultra",
    }
    eq = eff_map.get((effort_query or "").lower(), (effort_query or "").lower())

    if eq in ("max", "ultra"):
        # Enter "More reasoning..." first
        more_idx = [i for i, (_, txt) in enumerate(eff_items) if "more reasoning" in txt.lower()]
        if more_idx:
            move_and_select(session, eff_cur, more_idx[0], confirm_key="Enter")
            pane2 = capture(session, 35)
            eff_items, eff_cur = parse_menu(pane2)

    if eq:
        ematches = [
            i for i, (_, txt) in enumerate(eff_items)
            if txt.lower().startswith(eq) or eq in txt.lower().split("  ")[0]
        ]
        if not ematches:
            send(session, "Escape", delay=0.2)
            send(session, "Escape", delay=0.2)
            avail = ", ".join(txt.split("  ")[0] for _, txt in eff_items)
            raise RuntimeError(f"Effort '{effort_query}' not found. Available: {avail}")
        etarget = ematches[0]
    else:
        etarget = eff_cur

    confirm_key = "Enter" if save_default else "s"
    move_and_select(session, eff_cur, etarget, confirm_key=confirm_key)
    time.sleep(0.3)
    return parse_status(capture(session, 30))


def set_fast(session, desired_on):
    st = parse_status(capture(session, 30))
    if st["fast_on"] == desired_on:
        return st, False
    send(session, "/fast", delay=0.45)
    send(session, "Enter", delay=0.45)
    st2 = parse_status(capture(session, 30))
    if st2["fast_on"] != desired_on:
        # First Enter only accepted autocomplete
        send(session, "Enter", delay=0.6)
        st2 = parse_status(capture(session, 30))
    return st2, True


def main():
    ap = argparse.ArgumentParser(description="Tune a live Codex tmux session.")
    ap.add_argument("session", help="tmux session name (e.g. codex-dev)")
    ap.add_argument("--model", help="Target model substring (e.g. gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra)")
    ap.add_argument("--effort", help="Target reasoning effort (low|medium|high|xhigh|max|ultra)")
    ap.add_argument("--fast", choices=["on", "off"], help="Toggle Codex /fast mode (NOTE: updates global service_tier in config.toml)")
    ap.add_argument("--default", action="store_true", help="Save model/effort as global default (Enter) instead of session-only (s)")
    ap.add_argument("--clear-draft", action="store_true", help="Clear existing composer draft before running (for test panes only)")
    ap.add_argument("--status-only", action="store_true", help="Only print parsed status without changing anything")
    args = ap.parse_args()

    st = parse_status(capture(args.session, 35))
    print(f"Before [{args.session}]: {st['status_line']} | working={st['working']} | fast={st['fast_on']} | draft={st['has_draft']}")
    if args.status_only:
        return

    if st["working"]:
        print("ABORT: session is currently Working. Wait until Idle before tuning via TUI.", file=sys.stderr)
        sys.exit(4)

    if st["has_draft"]:
        if not args.clear_draft:
            print(f"ABORT: composer has unsent text ({st['composer']!r}). Refusing to overwrite.", file=sys.stderr)
            sys.exit(5)
        send(args.session, "Escape", delay=0.15)
        for _ in range(5):
            send(args.session, "C-e", delay=0.05)
            send(args.session, "C-u", delay=0.05)
            send(args.session, "BSpace", delay=0.05)

    if args.model or args.effort:
        st = set_model_effort(args.session, args.model, args.effort, save_default=args.default)
        scope = "global default" if args.default else "session-only"
        print(f"After model/effort ({scope}): {st['status_line']}")

    if args.fast:
        desired = args.fast == "on"
        st, changed = set_fast(args.session, desired)
        note = "toggled (NOTE: /fast also updates service_tier in ~/.codex/config.toml)" if changed else "already in desired state"
        print(f"After /fast {args.fast} ({note}): {st['status_line']}")


if __name__ == "__main__":
    main()
