#!/usr/bin/env bash
# Enable the MarvinOS Chat top bar button for the current desktop user.
set -euo pipefail

UUID="chat@marvinos"

if ! command -v gnome-extensions >/dev/null 2>&1; then
  exit 0
fi

if gnome-extensions info "${UUID}" >/dev/null 2>&1; then
  gnome-extensions enable "${UUID}" >/dev/null 2>&1 || true
fi
