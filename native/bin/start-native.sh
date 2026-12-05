#!/usr/bin/env bash
# Start host-native FSI APIs + TTS (lab/debug helper; prefer systemd via marvinos-setup).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LOG_DIR="${ROOT}/native/logs"
mkdir -p "${LOG_DIR}"

start_one() {
  local name="$1"
  local script="$2"
  local port="$3"
  if ss -ltn 2>/dev/null | grep -qE ":${port}\\b"; then
    echo "${name}: already listening on :${port}"
    return 0
  fi
  nohup "${ROOT}/native/bin/${script}" >"${LOG_DIR}/${name}.log" 2>&1 &
  echo "${name}: started pid $! (log ${LOG_DIR}/${name}.log)"
}

start_uds() {
  local name="$1"
  local script="$2"
  local sock="$3"
  if [ -S "${sock}" ]; then
    echo "${name}: already listening on ${sock}"
    return 0
  fi
  nohup "${ROOT}/native/bin/${script}" >"${LOG_DIR}/${name}.log" 2>&1 &
  echo "${name}: started pid $! (log ${LOG_DIR}/${name}.log)"
}

start_one tts run-tts.sh 8000
start_one ranker run-ranker.sh 8091
start_one context run-context-builder.sh 8092
start_uds file-api run-file-api.sh "${MARVINOS_FILE_API_SOCK:-/run/marvinos/file-api.sock}"

sleep 1
"${ROOT}/native/bin/health-native.sh" || true
