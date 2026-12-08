#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
if [ "$(sw_vers -productVersion | cut -d. -f1)" -lt 13 ]; then
    echo "CodexAutoPilot 需要 macOS 13 或更新版本。"; exit 1
fi
if [ "$(/usr/sbin/sysctl -in hw.optional.arm64)" != 1 ]; then
    echo "此版本需要搭载 Apple 芯片（M 系列）的 Mac。" >&2
    exit 1
fi
archive="runtime/aarch64.tar.gz"
shasum -a 256 -c "runtime/aarch64.sha256"
stage=$(mktemp -d "${TMPDIR:-/tmp}/cap-install.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
tar -xzf "$archive" -C "$stage"
"$stage/python/bin/python3" -I prepare.py "$@"
