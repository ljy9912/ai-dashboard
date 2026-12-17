#!/bin/bash
# 在 tmux 中启动一个 Claude Code 交互会话。
# - 只给这个会话注入 Stop hook（--settings），完成时向看板推送 claude_done；不改 ~/.claude 全局配置。
# - 清掉代理变量：Claude Code 直连中转站，只有 agy 走代理。
# - 先用 cc task upsert --session 绑定任务，再拉起会话，完成通知才能送达负责人。
set -eu
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

usage() {
    cat >&2 <<'EOF'
用法: claude_spawn.sh [--plain] [--resume 对话ID | --continue] SESSION 项目目录 [任务说明]
  SESSION    tmux 会话名（字母、数字、连字符、下划线），建议以 claude- 开头
  --resume   续接已有的 Claude Code 对话（ID 见 ~/.claude/projects/*/<ID>.jsonl）
  --continue 续接该目录最近一次对话
  --plain    不追加工人须知（机主直接使用的会话）；默认追加 ../worker-prompt.md
环境变量 CC_CLAUDE_ARGS 可追加 claude 参数，例如 "--model opus --permission-mode acceptEdits"。
EOF
    exit 2
}

resume=""
continue_last=0
plain=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --plain) plain=1; shift ;;
        --resume|-r) [ "$#" -ge 2 ] || usage; resume=$2; shift 2 ;;
        --continue|-c) continue_last=1; shift ;;
        -h|--help) usage ;;
        --) shift; break ;;
        -*) echo "未知参数: $1" >&2; usage ;;
        *) break ;;
    esac
done
[ "$#" -ge 2 ] || usage
case "$1" in ''|*[!a-zA-Z0-9_-]*|[-_]*) echo "会话名仅支持字母、数字、连字符与下划线" >&2; exit 2 ;; esac
case "$resume" in *[!a-zA-Z0-9-]*) echo "对话 ID 无效: $resume" >&2; exit 2 ;; esac
session=$1
project=$(cd "$2" 2>/dev/null && pwd -P) || { echo "目录不存在: $2" >&2; exit 2; }
shift 2
prompt="$*"

claude_bin=$(command -v claude) || { echo "未找到 claude 命令，请先安装 Claude Code" >&2; exit 1; }
config="$HOME/.gemini/config/command-center.env"
if [ -r "$config" ]; then
    set -a
    . "$config"
    set +a
fi

if tmux has-session -t "=$session" 2>/dev/null; then
    echo "会话 $session 已存在；联系它请用 claude_msg.py，或换一个会话名" >&2
    exit 3
fi

args=(-n "$session")
if [ -n "$resume" ]; then
    args+=(--resume "$resume")
elif [ "$continue_last" = "1" ]; then
    args+=(--continue)
fi
hook="${CC_HOME:-}/scripts/claude_hook_notify.py"
if [ -n "${CC_HOME:-}" ] && [ -f "$hook" ]; then
    hook_cmd="$(printf '%q %q' "${CC_PYTHON:-python3}" "$hook")"
    # UserPromptSubmit/Stop keep data/claude_state/<session>.json current; Stop also sends claude_done.
    settings=$(python3 -c 'import json, sys; h = [{"hooks": [{"type": "command", "command": sys.argv[1], "timeout": 10}]}]; print(json.dumps({"hooks": {"UserPromptSubmit": h, "Stop": h}}))' "$hook_cmd")
    args+=(--settings "$settings")
    rm -f "$CC_HOME/data/claude_state/$session.json"
else
    echo "提示: 未找到看板的 claude_hook_notify.py（CC_HOME 未配置），会话不会推送完成通知" >&2
fi
worker_prompt="$(cd "$(dirname "$0")/.." && pwd)/worker-prompt.md"
if [ "$plain" = "0" ] && [ -f "$worker_prompt" ]; then
    args+=(--append-system-prompt "$(cat "$worker_prompt")")
fi
if [ -n "${CC_CLAUDE_ARGS:-}" ]; then
    # shellcheck disable=SC2206
    extra=(${CC_CLAUDE_ARGS})
    args+=("${extra[@]}")
fi
[ -n "$prompt" ] && args+=(-- "$prompt")

# 用 systemd 独立 scope 启动 tmux 服务端，关闭编辑器或看板时会话不受牵连。
tmux_cmd=(tmux)
if command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true >/dev/null 2>&1; then
    tmux_cmd=(systemd-run --user --scope --quiet tmux)
fi
"${tmux_cmd[@]}" new-session -d -s "$session" -c "$project" -x 200 -y 50 \
    env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy -u ALL_PROXY -u all_proxy \
    "PATH=$PATH" "$claude_bin" "${args[@]}"

# 等界面出来，报告是否卡在目录信任确认上。
state="starting"
for _ in $(seq 1 30); do
    sleep 0.3
    if ! tmux has-session -t "=$session" 2>/dev/null; then
        state="exited"
        break
    fi
    pane=$(tmux capture-pane -p -t "=$session:" 2>/dev/null || true)
    case "$pane" in
        *"trust this folder"*|*"Do you trust"*) state="needs_trust"; break ;;
        *"esc to interrupt"*|*"? for shortcuts"*|*"shortcuts"*) state="ready"; break ;;
    esac
done

case "$state" in
    exited) echo "Claude Code 会话 $session 启动后立即退出，请检查 claude 能否在 $project 正常运行" >&2; exit 1 ;;
    needs_trust)
        echo "已启动 $session（$project），但 Claude Code 在等待目录信任确认。"
        echo "确认该目录是机主指定的项目后运行: $(dirname "$0")/claude_msg.py $session --trust"
        ;;
    *) echo "已启动 Claude Code 会话 $session（$project）。查看: tmux attach -t $session" ;;
esac
