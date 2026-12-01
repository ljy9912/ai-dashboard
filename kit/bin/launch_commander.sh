#!/bin/bash
# 本机研发总管：AGY 负责拆解、派发和验收，代码交给 Claude Code 会话执行。
#   launch_commander.sh              在 tmux 会话中启动（已在运行则直接返回）
#   launch_commander.sh --inline     在当前终端里运行（看板网页终端用）
#   launch_commander.sh --resume ID  续接 AGY 对话；--continue 续接最近一次
# 可在 ~/.gemini/config/command-center.env 覆盖：
#   CC_COMMANDER_SESSION（默认 Aagy_openlens）、CC_OWNER_ID（默认 dev-commander）、
#   CC_COMMANDER_CWD（默认 $HOME）、CC_AGY_MODEL、
#   CC_AGY_ARGS（默认为空：agy 执行操作前会在终端里征求同意）。要让总管无人值守地工作，
#   由机主自行决定设为 "--mode auto" 或 "--dangerously-skip-permissions"。
set -eu
export PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
cfg_dir="$HOME/.gemini/config"
if [ -r "$cfg_dir/command-center.env" ]; then
    set -a
    . "$cfg_dir/command-center.env"
    set +a
fi

SESSION="${CC_COMMANDER_SESSION:-Aagy_openlens}"
OWNER="${CC_OWNER_ID:-dev-commander}"
HOST_ID="${CC_HOST_ID:-OpenLens-Local}"
WORKDIR="${CC_COMMANDER_CWD:-$HOME}"
[ -d "$WORKDIR" ] || WORKDIR="$HOME"
# The commander's system prompt lives in an agy custom agent named after the owner;
# without one, fall back to the generic L2 handbook passed in the first message.
AGENT_MD="$cfg_dir/agents/$OWNER/agent.md"
GUIDE="$cfg_dir/roles/$OWNER.md"
[ -f "$GUIDE" ] || GUIDE="$cfg_dir/roles/l2-commander.md"

INLINE=0
RESUME_ID=""
CONTINUE_LAST=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --inline) INLINE=1; shift ;;
        --resume|-r) RESUME_ID="${2:-}"; shift 2 ;;
        --continue|-c) CONTINUE_LAST=1; shift ;;
        *) shift ;;
    esac
done
case "$RESUME_ID" in *[!a-zA-Z0-9_-]*) echo "对话 ID 无效" >&2; exit 2 ;; esac

AGY_BIN="$(command -v agy || true)"
if [ -z "$AGY_BIN" ]; then
    echo "未找到 agy 命令" >&2
    [ "$INLINE" = "1" ] && exec "${SHELL:-/bin/bash}" -l
    exit 1
fi

if [ "$INLINE" = "1" ]; then
    cd "$WORKDIR"
    export PATH="$HOME/.local/bin:$cfg_dir/skills/command-center/scripts:$PATH"
    export AGY_CLI_AUTO_COMPACT_OVERRIDE=300K AGY_ROLE="$OWNER"
    # Permission handling is the owner's call: nothing is bypassed unless CC_AGY_ARGS says so.
    # shellcheck disable=SC2206
    AGY_ARGS=(${CC_AGY_ARGS:-})
    [ -n "${CC_AGY_MODEL:-}" ] && AGY_ARGS+=(--model "$CC_AGY_MODEL")
    [ -d "$cfg_dir" ] && [ "$cfg_dir" != "$WORKDIR" ] && AGY_ARGS+=(--add-dir "$cfg_dir")
    [ -f "$AGENT_MD" ] && AGY_ARGS+=(--agent "$OWNER")
    if [ -n "$RESUME_ID" ]; then
        exec "$AGY_BIN" "${AGY_ARGS[@]}" -r "$RESUME_ID"
    elif [ "$CONTINUE_LAST" = "1" ]; then
        exec "$AGY_BIN" "${AGY_ARGS[@]}" -c
    fi
    if [ -f "$AGENT_MD" ]; then
        PROMPT="开始接班：运行 cc wakeup $OWNER，处理名下未读的收件箱和事件并签收，然后用 cc watch --owner $OWNER --json 待命。"
    else
        PROMPT="你是 $HOST_ID 的本机研发总管 $OWNER。先读取 $GUIDE，再运行 cc wakeup $OWNER 检查名下任务、收件箱和事件总线并处理签收。写代码、修缺陷、跑测试交给 Claude Code 会话执行，用法见 $cfg_dir/skills/claude-code-worker/SKILL.md。待命时只保留一个阻塞式 cc watch --owner $OWNER --json。"
    fi
    exec "$AGY_BIN" "${AGY_ARGS[@]}" -i "$PROMPT"
fi

if tmux has-session -t "=$SESSION" 2>/dev/null; then
    echo "研发总管会话 $SESSION 已在运行（attach: tmux attach -t $SESSION）"
    exit 0
fi
pass=()
[ -n "$RESUME_ID" ] && pass+=(--resume "$RESUME_ID")
[ "$CONTINUE_LAST" = "1" ] && pass+=(--continue)
tmux_cmd=(tmux)
if command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true >/dev/null 2>&1; then
    tmux_cmd=(systemd-run --user --scope --quiet tmux)
fi
"${tmux_cmd[@]}" new-session -d -s "$SESSION" -c "$WORKDIR" -x 200 -y 50 "$(readlink -f "$0")" --inline "${pass[@]}"
echo "已在 tmux 会话 $SESSION 启动 $HOST_ID 研发总管 ($OWNER)"
