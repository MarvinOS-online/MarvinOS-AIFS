#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
set -a
if [ -f /etc/marvinos/system.env ]; then
  # shellcheck disable=SC1091
  source /etc/marvinos/system.env
fi
if [ -f "${ROOT}/native/env/native.env" ]; then
  # shellcheck disable=SC1091
  source "${ROOT}/native/env/native.env"
fi
set +a
export PYTHONPATH="${ROOT}/services/common${PYTHONPATH:+:${PYTHONPATH}}"
VENV="${ROOT}/native/.venv"
exec "${VENV}/bin/python" -m marvinos_common.snapshots scheduled
