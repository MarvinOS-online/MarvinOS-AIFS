#!/usr/bin/env bash
# Purge MarvinOS Local File Intelligence indexes and restart a fresh scan.
# Native systemd entrypoint (no Docker).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NATIVE_PURGE="${ROOT}/native/bin/purge-native-index.sh"

if [ ! -x "${NATIVE_PURGE}" ]; then
  echo "Native purge script missing: ${NATIVE_PURGE}" >&2
  exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

exec bash "${NATIVE_PURGE}" "$@"
