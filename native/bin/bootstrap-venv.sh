#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV="${ROOT}/native/.venv"
python3 -m venv "${VENV}"
"${VENV}/bin/pip" install --upgrade pip
"${VENV}/bin/pip" install \
  fastapi \
  "uvicorn[standard]" \
  httpx \
  pydantic \
  pydantic-settings \
  "${ROOT}/services/common"
# File-api / ranker / context / indexer runtime deps
if [ -f "${ROOT}/services/file_api/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/file_api/requirements.txt"
fi
if [ -f "${ROOT}/services/ranker/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/ranker/requirements.txt"
fi
if [ -f "${ROOT}/services/context_builder/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/context_builder/requirements.txt"
fi
if [ -f "${ROOT}/services/indexer/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/indexer/requirements.txt"
fi
if [ -f "${ROOT}/services/rag_indexer/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/rag_indexer/requirements.txt"
fi
if [ -f "${ROOT}/services/vision_indexer/requirements.txt" ]; then
  "${VENV}/bin/pip" install -r "${ROOT}/services/vision_indexer/requirements.txt"
fi
"${VENV}/bin/pip" install "faster-whisper>=1.0.0" python-multipart
# Piper neural voices for the TTS service (best effort: espeak-ng is the fallback).
if [ "${MARVINOS_MODE:-full}" = "thin" ]; then
  echo "(thin client: skipping piper-tts; TTS uses espeak-ng)"
else
  "${VENV}/bin/pip" install piper-tts || echo "(piper-tts not installed; only espeak-ng voices will be available)"
fi
echo "venv ready: ${VENV}"
