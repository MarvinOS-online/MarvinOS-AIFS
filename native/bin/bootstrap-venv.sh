#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=offline-bundle-paths.sh
source "${SCRIPT_DIR}/offline-bundle-paths.sh"

VENV="${ROOT}/native/.venv"
python3 -m venv "${VENV}"
PIP="${VENV}/bin/pip"

marvinos_pip_install "${PIP}" --upgrade pip
marvinos_pip_install "${PIP}" \
  fastapi \
  "uvicorn[standard]" \
  httpx \
  pydantic \
  pydantic-settings \
  "${ROOT}/services/common"
# File-api / ranker / context / indexer runtime deps
if [ -f "${ROOT}/services/file_api/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/file_api/requirements.txt"
fi
if [ -f "${ROOT}/services/ranker/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/ranker/requirements.txt"
fi
if [ -f "${ROOT}/services/context_builder/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/context_builder/requirements.txt"
fi
if [ -f "${ROOT}/services/indexer/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/indexer/requirements.txt"
fi
if [ -f "${ROOT}/services/rag_indexer/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/rag_indexer/requirements.txt"
fi
if [ -f "${ROOT}/services/vision_indexer/requirements.txt" ]; then
  marvinos_pip_install "${PIP}" -r "${ROOT}/services/vision_indexer/requirements.txt"
fi
marvinos_pip_install "${PIP}" "faster-whisper>=1.0.0" python-multipart
# Piper neural voices for the TTS service (best effort: espeak-ng is the fallback).
if [ "${MARVINOS_MODE:-full}" = "thin" ]; then
  echo "(thin client: skipping piper-tts; TTS uses espeak-ng)"
else
  marvinos_pip_install "${PIP}" piper-tts \
    || echo "(piper-tts not installed; only espeak-ng voices will be available)"
fi
echo "venv ready: ${VENV}"
