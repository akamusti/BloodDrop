#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
mkdir -p build
cd core
blood build blooddrop --emit cdylib -o ../build/libblooddrop.so
