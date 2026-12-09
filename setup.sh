#!/usr/bin/env bash
# MarvinOS setup entrypoint — host-native systemd stack only.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NATIVE_SETUP="${ROOT}/native/bin/setup-native.sh"

if [ ! -x "${NATIVE_SETUP}" ]; then
  echo "Native setup script missing: ${NATIVE_SETUP}" >&2
  exit 1
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

exec bash "${NATIVE_SETUP}" "$@"
