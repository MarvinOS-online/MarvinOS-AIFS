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
VENV="${ROOT}/native/.venv"
cd "${ROOT}/services/context_builder"
exec "${VENV}/bin/uvicorn" main:app --host 127.0.0.1 --port 8092
