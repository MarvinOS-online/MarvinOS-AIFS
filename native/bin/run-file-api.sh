#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
set -a
if [ -f /etc/marvinos/system.env ]; then
  # shellcheck disable=SC1091
  source /etc/marvinos/system.env
fi
# shellcheck disable=SC1091
source "${ROOT}/native/env/native.env"
# Paired-provider overrides (thin/full peer.env) must win over native.env defaults.
if [ -r /etc/marvinos/peer.env ]; then
  # shellcheck disable=SC1091
  source /etc/marvinos/peer.env
fi
set +a
export MARVINOS_FILE_API_SOCK="${MARVINOS_FILE_API_SOCK:-/run/marvinos/file-api.sock}"
mkdir -p "$(dirname "${MARVINOS_FILE_API_SOCK}")"
VENV="${ROOT}/native/.venv"
cd "${ROOT}/services/file_api"
exec "${VENV}/bin/python" run.py
