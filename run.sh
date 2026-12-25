#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if [[ ! -f build/libblooddrop.so ]]; then
    ./build.sh
fi
exec python3 app.py "$@"
