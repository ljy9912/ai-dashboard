#!/usr/bin/env python3
"""Look at or talk to a Claude Code TUI running in tmux.

  claude_msg.py SESSION --peek              状态 + 最近屏幕内容
  claude_msg.py SESSION -m "补充要求"         粘贴并回车发送（Claude 工作中也可发，会排在当前回合之后处理）
  claude_msg.py SESSION -m "..." --dry-run  只检查能否发送
  claude_msg.py SESSION --trust             在目录信任提示上选择 "Yes, I trust this folder"
  claude_msg.py SESSION --key Escape        发送单个按键（Escape 可打断当前回合）
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

TMUX = shutil.which("tmux", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)) or "tmux"
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ALLOWED_KEYS = {"Enter", "Escape", "Up", "Down", "Tab", "BTab", "C-c"}


def tmux(*args: str) -> str:
    return subprocess.check_output([TMUX, *args], text=True, errors="replace", stderr=subprocess.DEVNULL)


def capture(session: str) -> list[str]:
    # Visible screen only: Claude Code draws in the normal buffer, so old prompts stay in scrollback.
    text = tmux("capture-pane", "-p", "-t", f"={session}:")
    return [line.rstrip() for line in text.splitlines()]


def parse(lines: list[str]) -> dict:
    tail = "\n".join([line for line in lines if line.strip()][-30:])
    low = tail.casefold()
    if "trust this folder" in low or "do you trust" in low:
        state = "needs_trust"
    elif re.search(r"(?m)^\s*❯\s*\d*\.?\s*(Yes|No)\b", tail) or "Do you want to" in tail:
        state = "dialog"
    elif "esc to interrupt" in low:
        state = "working"
    else:
        state = "idle"
    return {"state": state, "tail": tail}


def paste_and_submit(session: str, text: str) -> None:
    buf = f"claude_msg_{os.getpid()}"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tmp:
        tmp.write(text.rstrip("\n"))
        path = tmp.name
    try:
        subprocess.check_call([TMUX, "load-buffer", "-b", buf, path])
        subprocess.check_call([TMUX, "paste-buffer", "-p", "-d", "-b", buf, "-t", f"={session}:"])
    finally:
        os.unlink(path)
    time.sleep(0.4)
    subprocess.check_call([TMUX, "send-keys", "-t", f"={session}:", "Enter"])


def main() -> int:
    ap = argparse.ArgumentParser(description="查看或联系 tmux 中的 Claude Code 会话")
    ap.add_argument("session")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("-m", "--message", help="要发送的文本")
    group.add_argument("--peek", action="store_true", help="只看状态与屏幕")
    group.add_argument("--trust", action="store_true", help="确认目录信任提示")
    group.add_argument("--key", choices=sorted(ALLOWED_KEYS), help="发送单个按键")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="即使界面上有选择框也发送消息")
    opts = ap.parse_args()

    if not SESSION_RE.fullmatch(opts.session):
        print("会话名无效", file=sys.stderr)
        return 2
    try:
        info = parse(capture(opts.session))
    except subprocess.CalledProcessError:
        print(f"找不到 tmux 会话 {opts.session}", file=sys.stderr)
        return 1

    if opts.peek:
        print(f"[{opts.session}] state={info['state']}\n{info['tail']}")
        return 0

    if opts.trust:
        if info["state"] != "needs_trust":
            print(f"[{opts.session}] 当前没有目录信任提示（state={info['state']}），未发送按键")
            return 1
        if not opts.dry_run:
            # The highlighted default is "No, exit"; move to "Yes, I trust this folder" first.
            subprocess.check_call([TMUX, "send-keys", "-t", f"={opts.session}:", "Down"])
            time.sleep(0.3)
            subprocess.check_call([TMUX, "send-keys", "-t", f"={opts.session}:", "Enter"])
        print(f"[{opts.session}] 已确认目录信任" + ("（dry-run）" if opts.dry_run else ""))
        return 0

    if opts.key:
        if not opts.dry_run:
            subprocess.check_call([TMUX, "send-keys", "-t", f"={opts.session}:", opts.key])
        print(f"[{opts.session}] 已发送按键 {opts.key}" + ("（dry-run）" if opts.dry_run else ""))
        return 0

    if info["state"] in ("needs_trust", "dialog") and not opts.force:
        print(f"[{opts.session}] 界面上有待选择的提示（state={info['state']}），未发送。先 --peek 查看，"
              "处理提示后再发；确需发送请加 --force", file=sys.stderr)
        print(info["tail"], file=sys.stderr)
        return 1
    if opts.dry_run:
        print(f"[{opts.session}] state={info['state']}，可以发送（dry-run，未发送）")
        return 0
    paste_and_submit(opts.session, opts.message)
    note = "，Claude 正在工作，消息会在当前回合后处理" if info["state"] == "working" else ""
    print(f"[{opts.session}] 已发送{note}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
