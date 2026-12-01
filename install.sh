#!/bin/bash
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
root=$(cd "$(dirname "$0")" && pwd -P)
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    echo "需要 Python 3.9 或以上，请先运行 brew install python" >&2
    exit 1
fi
exec python3 "$root/scripts/install_portable.py" "$@"
