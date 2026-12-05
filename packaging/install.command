#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [ "$(sw_vers -productVersion | cut -d. -f1)" -lt 13 ]; then
    echo "CodexAutoPilot 需要 macOS 13 或更新版本。"; exit 1
fi
arch=x86_64
if [ "$(/usr/sbin/sysctl -in hw.optional.arm64)" = 1 ]; then arch=aarch64; fi
archive="runtime/$arch.tar.gz"
shasum -a 256 -c "runtime/$arch.sha256"
stage=$(mktemp -d "${TMPDIR:-/tmp}/cap-install.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
tar -xzf "$archive" -C "$stage"
"$stage/python/bin/python3" -I prepare.py "$@"
