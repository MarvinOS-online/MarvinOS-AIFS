#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
set -a
if [ -f /etc/marvinos/system.env ]; then
  # shellcheck disable=SC1091
  source /etc/marvinos/system.env
fi
set +a
# Do not force HOST_UID=0 / DISPLAY=:0 — agent.py discovers the active seat.
# Keep HOST_* only when the operator set a real interactive user.
if [ "${HOST_UID:-0}" = "0" ]; then
  unset HOST_UID || true
fi
if [ "${HOST_GID:-0}" = "0" ]; then
  unset HOST_GID || true
fi
if [ "${HOST_HOME:-/home}" = "/home" ] || [ "${HOST_HOME:-}" = "/root" ]; then
  unset HOST_HOME || true
fi
if [ "${HOST_USER:-root}" = "root" ] || [ -z "${HOST_USER:-}" ]; then
  unset HOST_USER || true
fi
export MARVINOS_ALLOWED_ROOTS="${MARVINOS_ALLOWED_ROOTS:-/home}"
exec python3 "${ROOT}/desktop_agent/agent.py" --host 127.0.0.1 --port 8765
