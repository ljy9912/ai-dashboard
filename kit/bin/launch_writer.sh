#!/bin/bash
# 启动一个直接和你对话的 AGY 会话（写作、改文章等），不挂指挥角色、不接任务总线。
# agy 走 ~/.local/bin/agy 包装器，只有它经代理。
set -eu
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

[ "$#" -ge 2 ] || { echo "用法: launch_writer.sh SESSION 目录 [开场说明]" >&2; exit 2; }
case "$1" in ''|*[!a-zA-Z0-9_-]*|[-_]*) echo "会话名仅支持字母、数字、连字符与下划线" >&2; exit 2 ;; esac
session=$1
dir=$(cd "$2" 2>/dev/null && pwd -P) || { echo "目录不存在: $2" >&2; exit 2; }
shift 2
prompt="$*"

agy_bin=$(command -v agy) || { echo "未找到 agy 命令" >&2; exit 1; }
config="$HOME/.gemini/config/command-center.env"
if [ -r "$config" ]; then
    set -a
    . "$config"
    set +a
fi
if tmux has-session -t "=$session" 2>/dev/null; then
    echo "会话 $session 已存在" >&2
    exit 3
fi

args=()
# 写作搭档的系统提示在 ~/.gemini/config/agents/writer/agent.md；CC_WRITER_AGENT 设为空则用 agy 默认 agent。
agent="${CC_WRITER_AGENT-writer}"
if [ -n "$agent" ] && [ -f "$HOME/.gemini/config/agents/$agent/agent.md" ]; then
    args+=(--agent "$agent")
fi
if [ -n "${CC_WRITER_AGY_ARGS:-}" ]; then
    # shellcheck disable=SC2206
    extra=(${CC_WRITER_AGY_ARGS})
    args+=("${extra[@]}")
fi
[ -n "$prompt" ] && args+=(-i "$prompt")

tmux_cmd=(tmux)
if command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true >/dev/null 2>&1; then
    tmux_cmd=(systemd-run --user --scope --quiet tmux)
fi
"${tmux_cmd[@]}" new-session -d -s "$session" -c "$dir" -x 200 -y 50 \
    env AGY_CLI_AUTO_COMPACT_OVERRIDE=300K "$agy_bin" "${args[@]}"
sleep 1
tmux has-session -t "=$session" 2>/dev/null || { echo "写作会话 $session 启动后立即退出，请在终端运行 agy 检查登录状态" >&2; exit 1; }
echo "已启动写作会话 $session（$dir）。查看: tmux attach -t $session"
