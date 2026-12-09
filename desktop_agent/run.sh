#!/usr/bin/env bash
# Optional host fallback. Prefer: sudo marvinos-setup (systemd unit).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$DIR/agent.py" "$@"
