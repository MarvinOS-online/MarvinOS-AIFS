#!/usr/bin/env bash
set -euo pipefail
for port in 8000 8091 8092; do
  if command -v fuser >/dev/null 2>&1; then
    fuser -k "${port}/tcp" 2>/dev/null || true
  else
    pids="$(ss -ltnp "sport = :${port}" 2>/dev/null | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | sort -u)"
    for pid in ${pids}; do
      kill "${pid}" 2>/dev/null || true
    done
  fi
done
# File API listens on a Unix socket (no TCP :8090).
FILE_API_SOCK="${MARVINOS_FILE_API_SOCK:-/run/marvinos/file-api.sock}"
pkill -f 'services/file_api/run.py' 2>/dev/null || true
pkill -f 'run-file-api.sh' 2>/dev/null || true
rm -f "${FILE_API_SOCK}" 2>/dev/null || true
echo "native listeners on 8000/8091-8092 + file-api.sock stopped (if any)"
