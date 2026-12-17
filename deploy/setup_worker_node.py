#!/usr/bin/env python3
"""Reusable compute-node setup for co-located AGY Commander + local Codex CLI.

Installs/configures:
  1. Antigravity CLI (`agy`) if missing on Linux x86_64/arm64.
  2. Remote `cc` CLI & `codex_hook_notify_remote.py` pointing to the central board.
  3. Co-located `codex-chief-of-staff` scripts (`codex_spawn.sh`, `codex_board.py`, `codex_msg.py`, `codex_tune.py`).
  4. Machine-specific Commander role handbook & `launch_commander.sh`.
  5. Optional Codex `notify` hook in ~/.codex/config.toml (preserves existing notify).
  6. Registers this node's commander on the central Command Center board.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

KIT_SRC = Path(__file__).resolve().parent.parent / "kit"
GEMINI_CFG = Path.home() / ".gemini" / "config"
LOCAL_BIN = Path.home() / ".local" / "bin"


def ensure_agy() -> str:
    env_path = f"{LOCAL_BIN}:/usr/local/bin:/usr/bin:/bin:" + os.environ.get("PATH", "")
    existing = shutil.which("agy", path=env_path)
    if existing:
        print(f"[ok] agy already installed: {existing}")
        return existing
    print("[install] Installing Antigravity CLI (agy)...")
    proc = subprocess.run(
        ["bash", "-lc", "curl -fsSL https://antigravity.google/cli/install.sh | bash"],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        print(f"[warn] agy installer exited {proc.returncode}:\n{proc.stdout}\n{proc.stderr}", file=sys.stderr)
    found = shutil.which("agy", path=env_path)
    print(f"[info] agy binary: {found or 'NOT FOUND'}")
    return found or ""


def copy_kit_files() -> None:
    GEMINI_CFG.mkdir(parents=True, exist_ok=True)
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)

    for src in sorted(KIT_SRC.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(KIT_SRC)
        dst = GEMINI_CFG / rel
        if rel == Path("AGENTS.md") and dst.exists():
            dst = GEMINI_CFG / "AGENTS.command-center.md"
        dst.parent.mkdir(parents=True, exist_ok=True)
        content = src.read_bytes()
        # Adapt macOS Homebrew paths to include Linux ~/.local/bin cleanly
        if src.suffix in (".sh", ".py"):
            txt = content.decode("utf-8", errors="replace")
            txt = txt.replace(
                'export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"',
                'export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"',
            )
            txt = txt.replace(
                'path="/opt/homebrew/bin:/usr/local/bin:"',
                'path=os.path.expanduser("~/.local/bin") + ":/opt/homebrew/bin:/usr/local/bin:"',
            )
            content = txt.encode("utf-8")
        dst.write_bytes(content)
        mode = 0o755 if src.suffix in (".sh", ".py") or src.name == "cc" else 0o644
        dst.chmod(mode)

    # Symlink ~/.local/bin/cc -> ~/.gemini/config/skills/command-center/scripts/cc
    cc_target = GEMINI_CFG / "skills/command-center/scripts/cc"
    cc_link = LOCAL_BIN / "cc"
    if cc_link.is_symlink() or cc_link.exists():
        cc_link.unlink()
    cc_link.symlink_to(cc_target)
    print(f"[ok] Installed kit into {GEMINI_CFG} and symlinked {cc_link}")


def write_env_and_role(
    *,
    host_id: str,
    owner_id: str,
    commander_name: str,
    api_url: str,
    api_token: str,
    tmux_session: str,
    default_cwd: str,
) -> None:
    env_text = (
        f"CC_API_URL={shlex.quote(api_url)}\n"
        f"CC_API_TOKEN={shlex.quote(api_token)}\n"
        f"CC_HOST_ID={shlex.quote(host_id)}\n"
        f"CC_OWNER_ID={shlex.quote(owner_id)}\n"
        f"CC_COMMANDER_SESSION={shlex.quote(tmux_session)}\n"
        f"CC_PYTHON={shlex.quote(sys.executable)}\n"
    )
    env_file = GEMINI_CFG / "command-center.env"
    env_file.write_text(env_text, encoding="utf-8")
    env_file.chmod(0o600)

    role_md = f"""# {commander_name}（`{owner_id}` @ `{host_id}`）角色手册

你是驻守在算力服务器 **`{host_id}`** 上的本地 AGY 总管（`owner_id={owner_id}`）。
你与本机的 **Codex CLI** 运行在同一台服务器上，共享本地文件系统、环境与 GPU，同时通过 `cc` 命令与公网汇总看板（`{api_url}`）同步状态。

## 接班与待命节奏
1. 启动或上下文压缩后，第一时间执行：
   ```sh
   cc wakeup {owner_id}
   ```
2. 逐条处理名下未读收件箱（`inbox`）与事件总线（`bus`）：
   - 收到新任务（`ASK-xxx`）或用户拍板/追问后，先在看板上更新任务进展（`cc task upsert` / `cc task log`）或回复用户（`cc task reply`）。
   - 需要写代码、跑测试或执行训练实验时，在本机拉起本地 Codex 会话并把会话名以 **`{host_id}:<tmux会话名>`** 绑定到任务卡：
     ```sh
     tools="$HOME/.gemini/config/skills/codex-chief-of-staff/scripts"
     "$tools/codex_spawn.sh" codex-task1 "$PWD" "你的详细任务目标与验收条件"
     cc task upsert --id TASK-1 --host {host_id} --codex "{host_id}:codex-task1"
     ```
   - 处理完每条消息后按 ID 签收：`cc inbox ack <ID>` 或 `cc bus ack <ID> --owner {owner_id}`。
3. 需要用户拍板（方案选择、资源取舍、高风险变更）时，调用 `cc task choices` 发布选项卡。
4. 待命时只保留一个零 Token 阻塞监听命令：
   ```sh
   cc watch --owner {owner_id} --json
   ```
"""
    role_file = GEMINI_CFG / "roles" / f"{owner_id}.md"
    role_file.parent.mkdir(parents=True, exist_ok=True)
    role_file.write_text(role_md, encoding="utf-8")

    launcher = f"""#!/bin/bash
set -eu
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
config="$HOME/.gemini/config/command-center.env"
if [ -r "$config" ]; then
    set -a
    . "$config"
    set +a
fi

SESSION="${{CC_COMMANDER_SESSION:-{tmux_session}}}"
OWNER="${{CC_OWNER_ID:-{owner_id}}}"
HOST_ID="${{CC_HOST_ID:-{host_id}}}"
GUIDE="$HOME/.gemini/config/roles/$OWNER.md"
WORKDIR="{default_cwd}"
[ -d "$WORKDIR" ] || WORKDIR="$HOME"

INLINE=0
RESUME_ID=""
CONTINUE_LAST=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --inline) INLINE=1; shift ;;
        --resume|-r) RESUME_ID="${{2:-}}"; shift 2 ;;
        --continue|-c) CONTINUE_LAST=1; shift ;;
        *) shift ;;
    esac
done

AGY_BIN="$(command -v agy || true)"
if [ -z "$AGY_BIN" ]; then
    echo "未找到 agy，请先运行: curl -fsSL https://antigravity.google/cli/install.sh | bash" >&2
    exec "${{SHELL:-/bin/bash}}" -l
fi

PROMPT="你是 $HOST_ID 的本机总管 $OWNER。先读取 $GUIDE，再运行 cc wakeup $OWNER 检查名下任务、收件箱和事件总线并处理签收；待命时保持一个阻塞式 cc watch --owner $OWNER --json。"

AGY_ARGS=(--dangerously-skip-permissions)
if [ -n "${{CC_AGY_MODEL:-}}" ]; then
    AGY_ARGS+=(--model "$CC_AGY_MODEL")
fi
for d in "/data/workspace/$(whoami)" "/data/$(whoami)" "$HOME/projects" "$HOME/workspace" "$HOME/.gemini/config"; do
    if [ -d "$d" ] && [ "$d" != "$WORKDIR" ]; then
        AGY_ARGS+=(--add-dir "$d")
    fi
done

if [ "$INLINE" = "1" ]; then
    cd "$WORKDIR"
    export PATH="$HOME/.local/bin:$HOME/.gemini/config/skills/command-center/scripts:$PATH"
    export AGY_CLI_AUTO_COMPACT_OVERRIDE="300K"
    export AGY_ROLE="$OWNER"
    if [ -n "$RESUME_ID" ]; then
        exec "$AGY_BIN" "${{AGY_ARGS[@]}}" -r "$RESUME_ID"
    elif [ "$CONTINUE_LAST" = "1" ]; then
        exec "$AGY_BIN" "${{AGY_ARGS[@]}}" -c
    else
        exec "$AGY_BIN" "${{AGY_ARGS[@]}}" -i "$PROMPT"
    fi
fi

if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "AGY 总管会话 $SESSION 已在运行 (attach: tmux attach -t $SESSION)"
    exit 0
fi

# Sync critical proxy & CC vars into any pre-existing tmux server global env
for v in HTTP_PROXY HTTPS_PROXY NO_PROXY CC_API_URL CC_API_TOKEN CC_HOME CC_HOST_ID CC_OWNER_ID CC_COMMANDER_SESSION CC_PYTHON; do
    val="${{!v:-}}"
    if [ -n "$val" ]; then
        tmux set-environment -g "$v" "$val" 2>/dev/null || true
    fi
done

INNER_CMD='config="$HOME/.gemini/config/command-center.env"; [ -r "$config" ] && {{ set -a; . "$config"; set +a; }}; export PATH="$HOME/.local/bin:$HOME/.gemini/config/skills/command-center/scripts:$HOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin:$PATH"; export AGY_CLI_AUTO_COMPACT_OVERRIDE=300K; export AGY_ROLE="$1"; shift; exec "$@"'

if [ -n "$RESUME_ID" ]; then
    tmux new-session -d -s "$SESSION" -c "$WORKDIR" /bin/bash -c "$INNER_CMD" _ "$OWNER" "$AGY_BIN" "${{AGY_ARGS[@]}}" -r "$RESUME_ID"
elif [ "$CONTINUE_LAST" = "1" ]; then
    tmux new-session -d -s "$SESSION" -c "$WORKDIR" /bin/bash -c "$INNER_CMD" _ "$OWNER" "$AGY_BIN" "${{AGY_ARGS[@]}}" -c
else
    tmux new-session -d -s "$SESSION" -c "$WORKDIR" /bin/bash -c "$INNER_CMD" _ "$OWNER" "$AGY_BIN" "${{AGY_ARGS[@]}}" -i "$PROMPT"
fi
echo "已在 tmux 会话 $SESSION 启动 $HOST_ID 总管 ($OWNER)"
"""
    launch_file = GEMINI_CFG / "bin" / "launch_commander.sh"
    launch_file.parent.mkdir(parents=True, exist_ok=True)
    launch_file.write_text(launcher, encoding="utf-8")
    launch_file.chmod(0o755)
    print(f"[ok] Wrote {env_file}, {role_file}, and {launch_file}")


def wire_codex_notify() -> None:
    codex_cfg = Path.home() / ".codex" / "config.toml"
    hook_script = GEMINI_CFG / "skills/command-center/scripts/codex_hook_notify_remote.py"
    if not codex_cfg.parent.exists():
        print("[skip] ~/.codex directory not found, skipping Codex notify wiring")
        return
    orig = codex_cfg.read_text(encoding="utf-8", errors="replace") if codex_cfg.exists() else ""
    if re.search(r'(?m)^\s*(?:notify|"notify"|\'notify\')\s*=', orig):
        print("[skip] ~/.codex/config.toml already defines `notify`, leaving untouched")
        return
    if codex_cfg.exists():
        bak = codex_cfg.with_suffix(".toml.bak.cc")
        if not bak.exists():
            shutil.copy2(codex_cfg, bak)
    line = "notify = " + json.dumps([sys.executable, str(hook_script)], ensure_ascii=False) + "\n"
    codex_cfg.write_text(line + orig, encoding="utf-8")
    codex_cfg.chmod(0o600)
    print(f"[ok] Wired Codex completion notify hook in {codex_cfg}")


def register_commander(*, host_id: str, owner_id: str, commander_name: str, role: str) -> None:
    cc_bin = LOCAL_BIN / "cc"
    res = subprocess.run(
        [
            str(cc_bin),
            "commander",
            "set",
            "--id", owner_id,
            "--ns", "general",
            "--name", commander_name,
            "--host", host_id,
            "--role", role,
            "--status", "active",
            "--focus", f"驻守 {host_id}，与本机 Codex 协同处理研发与算力任务",
        ],
        text=True,
        capture_output=True,
    )
    if res.returncode != 0:
        print(f"[warn] commander registration returned {res.returncode}: {res.stderr}", file=sys.stderr)
    else:
        print(f"[ok] Registered commander on central board: {res.stdout.strip()}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Configure a compute host with co-located AGY + Codex + remote cc")
    ap.add_argument("--host-id", required=True, help="Host ID on central dashboard (e.g., gpu-node-1)")
    ap.add_argument("--owner-id", required=True, help="Commander ID (e.g., fleet-commander)")
    ap.add_argument("--name", required=True, help="Display name (e.g., gpu-node-1 总管)")
    ap.add_argument("--role", default="本机总管 · 统筹本机 AGY 与 Codex 协同执行")
    ap.add_argument("--tmux-session", default="Aagy_fleet")
    ap.add_argument("--workdir", default=str(Path.home()))
    ap.add_argument("--api-url", required=True)
    ap.add_argument("--api-token", required=True)
    args = ap.parse_args()

    ensure_agy()
    copy_kit_files()
    write_env_and_role(
        host_id=args.host_id,
        owner_id=args.owner_id,
        commander_name=args.name,
        api_url=args.api_url,
        api_token=args.api_token,
        tmux_session=args.tmux_session,
        default_cwd=args.workdir,
    )
    wire_codex_notify()
    register_commander(
        host_id=args.host_id,
        owner_id=args.owner_id,
        commander_name=args.name,
        role=args.role,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
