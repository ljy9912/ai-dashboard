#!/bin/bash
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
[ "$#" -ge 2 ] || { echo "用法: codex_spawn.sh SESSION 项目目录 [Codex CLI 参数或任务说明]" >&2; exit 2; }
case "$1" in ''|*[!a-zA-Z0-9_-]*|[-_]* ) echo "会话名仅支持字母、数字、连字符与下划线" >&2; exit 2;; esac
session=$1
project=$(cd "$2" && pwd -P)
shift 2
command -v codex >/dev/null || { echo "请运行 brew install --cask codex" >&2; exit 1; }
exec tmux new-session -d -s "$session" -c "$project" env "PATH=$PATH" "$(command -v codex)" "$@"
