#!/bin/bash
set -eu
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
config="$HOME/.gemini/config/command-center.env"
if [ -r "$config" ]; then
    set -a
    . "$config"
    set +a
fi
[ "$#" -ge 2 ] && [ "$#" -le 3 ] || { echo "用法: launch_l2.sh SESSION OWNER [项目目录]" >&2; exit 2; }
case "$1" in ''|*[!a-zA-Z0-9_-]*|[-_]* ) echo "会话名仅支持字母、数字、连字符和下划线" >&2; exit 2;; esac
case "$2" in ''|*[!a-z0-9_-]*|[-_]* ) echo "负责人 ID 无效" >&2; exit 2;; esac
session=$1
owner=$2
project=$(cd "${3:-.}" && pwd -P)
guide="$HOME/.gemini/config/roles/$owner.md"
[ -f "$guide" ] || guide="$HOME/.gemini/config/roles/l2-commander.md"
prompt="你是 $owner。读取 $guide，运行 cc wakeup $owner，处理名下事件并签收。待命时只保留一个 cc watch --owner $owner --json，用阻塞等待接收事件。"
HARNESS="${CC_COMMANDER_HARNESS:-agy}"
case "$HARNESS" in
    [Oo][Pp][Ee][Nn][Cc][Oo][Dd][Ee]) HARNESS=opencode ;;
    *) HARNESS=agy ;;
esac
if [ "$HARNESS" = "opencode" ]; then
    prompt="${prompt}（OpenCode 环境：等待事件时用 shell 工具的 background=true 运行 cc watch，避免默认 120 秒超时。）"
    oc_bin="${CC_OPENCODE_BIN:-$(command -v opencode || true)}"
    if [ -z "$oc_bin" ] && [ -x "$HOME/.opencode/bin/opencode" ]; then
        oc_bin="$HOME/.opencode/bin/opencode"
    fi
    [ -n "$oc_bin" ] || { echo "未找到 opencode 命令" >&2; exit 1; }
    oc_model="${CC_OPENCODE_MODEL:-}"
    if [ -z "$oc_model" ] && [ -r "$HOME/.config/opencode/opencode.json" ]; then
        oc_model="$(python3 - "$HOME/.config/opencode/opencode.json" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
    m = d.get("model")
    if isinstance(m, str) and m.strip():
        print(m.strip())
    elif isinstance(m, dict) and m.get("providerID") and m.get("model"):
        print(f"{m['providerID']}/{m['model']}")
except Exception:
    pass
PY
)"
    fi
    [ -n "$oc_model" ] || oc_model="company/gemini-4-carbon"
    oc_cfg="$(python3 - "$oc_model" <<'PY'
import json, sys
print(json.dumps({"model": sys.argv[1]}, ensure_ascii=False))
PY
)"
    exec tmux new-session -d -s "$session" -c "$project" env \
        "PATH=$HOME/.opencode/bin:$HOME/.gemini/config/skills/command-center/scripts:$PATH" \
        "AGY_ROLE=$owner" "OPENCODE_CONFIG_CONTENT=$oc_cfg" OPENCODE_DISABLE_FREE_MODELS=1 \
        "$oc_bin" --auto --prompt "$prompt"
fi
command -v agy >/dev/null || { echo "请运行 brew install --cask antigravity-cli" >&2; exit 1; }
exec tmux new-session -d -s "$session" -c "$project" env "PATH=$HOME/.gemini/config/skills/command-center/scripts:$PATH" AGY_CLI_AUTO_COMPACT_OVERRIDE=300K "AGY_ROLE=$owner" "$(command -v agy)" -i "$prompt"
