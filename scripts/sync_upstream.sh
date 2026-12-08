#!/usr/bin/env bash
# Synchronize official Google sources separately from normal deployment updates.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python3 "${SCRIPT_DIR}/sync_upstream.py" "$@"
