#!/bin/bash
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
root=$(cd "$(dirname "$0")" && pwd -P)
exec python3 "$root/scripts/service.py" status "$@"
