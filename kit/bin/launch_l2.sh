#!/bin/bash
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
[ "$#" -ge 2 ] && [ "$#" -le 3 ] || { echo "用法: launch_l2.sh SESSION OWNER [项目目录]" >&2; exit 2; }
case "$1" in ''|*[!a-zA-Z0-9_-]*|[-_]* ) echo "会话名仅支持字母、数字、连字符与下划线" >&2; exit 2;; esac
case "$2" in ''|*[!a-z0-9_-]*|[-_]* ) echo "负责人 ID 无效" >&2; exit 2;; esac
session=$1
owner=$2
project=$(cd "${3:-.}" && pwd -P)
guide="$HOME/.gemini/config/roles/$owner.md"
[ -f "$guide" ] || guide="$HOME/.gemini/config/roles/l2-commander.md"
command -v agy >/dev/null || { echo "请运行 brew install --cask antigravity-cli" >&2; exit 1; }
prompt="你是 $owner。读取 $guide，运行 cc wakeup $owner，处理名下事件并签收。待命时只保留一个 cc watch --owner $owner --json，用阻塞等待接收事件。"
exec tmux new-session -d -s "$session" -c "$project" env "PATH=$HOME/.gemini/config/skills/command-center/scripts:$PATH" AGY_CLI_AUTO_COMPACT_OVERRIDE=300K "AGY_ROLE=$owner" "$(command -v agy)" -i "$prompt"
