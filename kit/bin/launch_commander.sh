#!/bin/bash
# 本机研发总管：上层总管负责拆解、派发和验收，代码交给 Claude Code 会话执行。
# 看板为每张研发任务卡单独启动一个总管（--task），各自一个进程和上下文，互不挤占。
# 上层总管默认用 AGY（Antigravity）；在 command-center.env 设 CC_COMMANDER_HARNESS=opencode
# 可改用 OpenCode + 公司 Gemini 中转（看板会话页也有切换下拉框）。
#
#   launch_commander.sh --task ASK-003 [--cwd 目录]   为一张任务卡启动专属总管：owner=cmd-ask-003，会话 Acmd_ask-003
#   launch_commander.sh                              启动默认总管（dev-commander / Aagy_dev），接没指定任务的活
#   launch_commander.sh --inline ...                 在当前终端里运行（tmux 会话内部、看板网页终端用）
#   launch_commander.sh --resume ID / --continue     续接上一次总管对话
#
# 可在 ~/.gemini/config/command-center.env 覆盖：
#   CC_COMMANDER_HARNESS（agy | opencode，默认 agy）
#   CC_COMMANDER_SESSION（默认 Aagy_dev）、CC_OWNER_ID（默认 dev-commander）、
#   CC_COMMANDER_CWD（默认 $HOME）、CC_AGY_MODEL、
#   CC_AGY_ARGS（默认为空：agy 执行操作前会在终端里征求同意）。要让总管无人值守地工作，
#   由机主自行决定设为 "--mode auto" 或 "--dangerously-skip-permissions"。
#   CC_OPENCODE_MODEL（默认取 ~/.config/opencode/opencode.json 的 model，其次 company/gemini-4-carbon）、
#   CC_OPENCODE_BIN（默认 command -v opencode 或 ~/.opencode/bin/opencode）。
set -eu
export PATH="$HOME/.local/bin:$HOME/.opencode/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
cfg_dir="$HOME/.gemini/config"
if [ -r "$cfg_dir/command-center.env" ]; then
    set -a
    . "$cfg_dir/command-center.env"
    set +a
fi

SESSION="${CC_COMMANDER_SESSION:-Aagy_dev}"
OWNER="${CC_OWNER_ID:-dev-commander}"
HOST_ID="${CC_HOST_ID:-local}"
WORKDIR="${CC_COMMANDER_CWD:-$HOME}"
TASK=""
INLINE=0
RESUME_ID=""
CONTINUE_LAST=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --inline) INLINE=1; shift ;;
        --resume|-r) RESUME_ID="${2:-}"; shift 2 ;;
        --continue|-c) CONTINUE_LAST=1; shift ;;
        --task) TASK="${2:-}"; shift 2 ;;
        --owner) OWNER="${2:-}"; shift 2 ;;
        --session) SESSION="${2:-}"; shift 2 ;;
        --cwd) WORKDIR="${2:-}"; shift 2 ;;
        *) shift ;;
    esac
done
case "$RESUME_ID" in *[!a-zA-Z0-9_-]*) echo "对话 ID 无效" >&2; exit 2 ;; esac
case "$TASK" in *[!a-zA-Z0-9_.-]*) echo "任务 ID 无效: $TASK" >&2; exit 2 ;; esac
if [ -n "$TASK" ]; then
    # One commander per task card: the identity and the tmux session are derived from the task ID.
    slug=$(printf %s "$TASK" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9-\n' '-')
    OWNER="cmd-$slug"
    SESSION="Acmd_$slug"
fi
case "$OWNER" in ''|*[!a-z0-9_-]*) echo "负责人 ID 无效: $OWNER" >&2; exit 2 ;; esac
case "$SESSION" in ''|*[!a-zA-Z0-9_-]*) echo "会话名无效: $SESSION" >&2; exit 2 ;; esac
[ -d "$WORKDIR" ] || WORKDIR="$HOME"
# All commanders share the dev-commander agent (system prompt); only their identity differs.
AGENT_NAME="${CC_COMMANDER_AGENT:-dev-commander}"
AGENT_MD="$cfg_dir/agents/$AGENT_NAME/agent.md"
GUIDE="$cfg_dir/roles/l2-commander.md"

HARNESS="${CC_COMMANDER_HARNESS:-agy}"
case "$HARNESS" in
    [Oo][Pp][Ee][Nn][Cc][Oo][Dd][Ee]) HARNESS=opencode ;;
    *) HARNESS=agy ;;
esac

AGY_BIN=""
OC_BIN=""
if [ "$HARNESS" = "opencode" ]; then
    OC_BIN="${CC_OPENCODE_BIN:-$(command -v opencode || true)}"
    if [ -z "$OC_BIN" ] && [ -x "$HOME/.opencode/bin/opencode" ]; then
        OC_BIN="$HOME/.opencode/bin/opencode"
    fi
    if [ -z "$OC_BIN" ]; then
        echo "未找到 opencode 命令" >&2
        [ "$INLINE" = "1" ] && exec "${SHELL:-/bin/bash}" -l
        exit 1
    fi
else
    AGY_BIN="$(command -v agy || true)"
    if [ -z "$AGY_BIN" ]; then
        echo "未找到 agy 命令" >&2
        [ "$INLINE" = "1" ] && exec "${SHELL:-/bin/bash}" -l
        exit 1
    fi
fi

if [ "$INLINE" = "1" ]; then
    cd "$WORKDIR"
    export PATH="$HOME/.local/bin:$cfg_dir/skills/command-center/scripts:$PATH"
    export AGY_CLI_AUTO_COMPACT_OVERRIDE=300K AGY_ROLE="$OWNER" CC_TASK_ID="$TASK"
    if [ -n "$TASK" ]; then
        PROMPT="你是任务 $TASK 的专属研发总管（owner_id=$OWNER）。运行 cc wakeup $OWNER 和 cc task show $TASK 了解这张卡，处理名下未读的收件箱和事件并签收，然后用 cc watch --owner $OWNER --json 待命。"
    elif [ -f "$AGENT_MD" ]; then
        PROMPT="开始接班：运行 cc wakeup $OWNER，处理名下未读的收件箱和事件并签收，然后用 cc watch --owner $OWNER --json 待命。"
    else
        PROMPT="你是 $HOST_ID 的本机研发总管 $OWNER。先读取 $GUIDE，再运行 cc wakeup $OWNER 检查名下任务、收件箱和事件总线并处理签收。写代码、修缺陷、跑测试交给 Claude Code 会话执行，用法见 $cfg_dir/skills/claude-code-worker/SKILL.md。待命时只保留一个阻塞式 cc watch --owner $OWNER --json。"
    fi

    if [ "$HARNESS" = "opencode" ]; then
        OC_MODEL="${CC_OPENCODE_MODEL:-}"
        if [ -z "$OC_MODEL" ]; then
            OC_MODEL="$(python3 - "$HOME/.config/opencode/opencode.json" <<'PY'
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
        [ -n "$OC_MODEL" ] || OC_MODEL="company/gemini-4-carbon"
        AGENT_PROMPT=""
        if [ -f "$AGENT_MD" ]; then
            AGENT_PROMPT="$(cat "$AGENT_MD")"$'\n\n'"# OpenCode 运行提示
- 等待看板事件时，用 shell 工具的 background=true 运行 \`cc watch --owner $OWNER --json\`（默认前台超时 120 秒）；watch 退出后再读取输出并处理事件。
- 调用 shell 工具时可传 workdir 指定当前项目目录。"
        fi
        OPENCODE_CONFIG_CONTENT="$(python3 - "$OC_MODEL" "$AGENT_PROMPT" <<'PY'
import json, sys
cfg = {"model": sys.argv[1]}
if sys.argv[2].strip():
    cfg["agent"] = {"build": {"prompt": sys.argv[2]}}
print(json.dumps(cfg, ensure_ascii=False))
PY
)"
        export OPENCODE_CONFIG_CONTENT OPENCODE_DISABLE_FREE_MODELS=1
        unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy ALL_PROXY all_proxy
        if [ -n "$RESUME_ID" ]; then
            exec "$OC_BIN" --auto --session "$RESUME_ID"
        elif [ "$CONTINUE_LAST" = "1" ]; then
            exec "$OC_BIN" --auto --continue
        fi
        exec "$OC_BIN" --auto --prompt "$PROMPT"
    fi

    # Permission handling is the owner's call: nothing is bypassed unless CC_AGY_ARGS says so.
    # shellcheck disable=SC2206
    AGY_ARGS=(${CC_AGY_ARGS:-})
    [ -n "${CC_AGY_MODEL:-}" ] && AGY_ARGS+=(--model "$CC_AGY_MODEL")
    [ -d "$cfg_dir" ] && [ "$cfg_dir" != "$WORKDIR" ] && AGY_ARGS+=(--add-dir "$cfg_dir")
    [ -f "$AGENT_MD" ] && AGY_ARGS+=(--agent "$AGENT_NAME")
    if [ -n "$RESUME_ID" ]; then
        exec "$AGY_BIN" "${AGY_ARGS[@]}" -r "$RESUME_ID"
    elif [ "$CONTINUE_LAST" = "1" ]; then
        exec "$AGY_BIN" "${AGY_ARGS[@]}" -c
    fi
    exec "$AGY_BIN" "${AGY_ARGS[@]}" -i "$PROMPT"
fi

if tmux has-session -t "=$SESSION" 2>/dev/null; then
    echo "研发总管会话 $SESSION 已在运行（attach: tmux attach -t $SESSION）"
    exit 0
fi
pass=(--owner "$OWNER" --session "$SESSION" --cwd "$WORKDIR")
[ -n "$TASK" ] && pass+=(--task "$TASK")
[ -n "$RESUME_ID" ] && pass+=(--resume "$RESUME_ID")
[ "$CONTINUE_LAST" = "1" ] && pass+=(--continue)
tmux_cmd=(tmux)
if command -v systemd-run >/dev/null 2>&1 && systemd-run --user --scope --quiet true >/dev/null 2>&1; then
    tmux_cmd=(systemd-run --user --scope --quiet tmux)
fi
"${tmux_cmd[@]}" new-session -d -s "$SESSION" -c "$WORKDIR" -x 200 -y 50 "$(readlink -f "$0")" --inline "${pass[@]}"
echo "已在 tmux 会话 $SESSION 启动 $HOST_ID 研发总管 ($OWNER)"
