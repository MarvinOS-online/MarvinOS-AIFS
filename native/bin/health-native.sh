#!/usr/bin/env bash
set -euo pipefail
fail=0
check() {
  local name="$1" url="$2"
  shift 2 || true
  code="$(curl -sS -o /tmp/marvinos-health.out -w '%{http_code}' --max-time 5 "$@" "${url}" || echo err)"
  if [ "${code}" = "200" ]; then
    echo "OK  ${name} (${url})"
  else
    echo "FAIL ${name} (${url}) -> ${code}"
    fail=1
  fi
}
FILE_API_SOCK="${MARVINOS_FILE_API_SOCK:-/run/marvinos/file-api.sock}"
check tts "http://127.0.0.1:8000/health"
if [ -S "${FILE_API_SOCK}" ]; then
  check file-api "http://localhost/health" --unix-socket "${FILE_API_SOCK}"
else
  check file-api "http://127.0.0.1:8090/health"
fi
check ranker "http://127.0.0.1:8091/health"
check context "http://127.0.0.1:8092/health"
check ollama "http://127.0.0.1:11434/api/tags"
check whisper-asr "http://127.0.0.1:9000/openapi.json"
check agent "http://127.0.0.1:8765/health"
exit "${fail}"
