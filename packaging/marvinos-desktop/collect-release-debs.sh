#!/usr/bin/env bash
# Download the newest .deb for each package name from GitHub Releases.
# Usage: collect-release-debs.sh <owner/repo> <dest-dir> [required-tag]
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <owner/repo> <dest-dir> [required-tag]" >&2
  exit 2
fi

REPO="$1"
DEST="$2"
REQUIRED_TAG="${3:-}"

command -v gh >/dev/null 2>&1 || { echo "gh is required" >&2; exit 1; }
command -v dpkg-deb >/dev/null 2>&1 || { echo "dpkg-deb is required" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 1; }

mkdir -p "${DEST}"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT

mapfile -t TAGS < <(
  gh release list -R "${REPO}" --limit 200 --json tagName,isDraft \
    --jq '.[] | select(.isDraft | not) | .tagName'
)

if [ -n "${REQUIRED_TAG}" ]; then
  found=0
  for tag in "${TAGS[@]+"${TAGS[@]}"}"; do
    if [ "${tag}" = "${REQUIRED_TAG}" ]; then
      found=1
      break
    fi
  done
  if [ "${found}" -ne 1 ]; then
    echo "required release tag not found: ${REQUIRED_TAG}" >&2
    exit 1
  fi
fi

for tag in "${TAGS[@]+"${TAGS[@]}"}"; do
  dir="${TMP}/${tag}"
  mkdir -p "${dir}"
  # Releases without .deb assets are skipped; a later package can live on its own tag.
  gh release download "${tag}" -R "${REPO}" -p '*.deb' -D "${dir}" >/dev/null 2>&1 || true
done

python3 - "${TMP}" "${DEST}" <<'PY'
import shutil
import subprocess
import sys
from pathlib import Path

src = Path(sys.argv[1])
dest = Path(sys.argv[2])
best = {}

def meta(deb: Path):
    pkg = subprocess.check_output(["dpkg-deb", "-f", str(deb), "Package"], text=True).strip()
    ver = subprocess.check_output(["dpkg-deb", "-f", str(deb), "Version"], text=True).strip()
    if not pkg or not ver:
        raise SystemExit(f"missing Package/Version in {deb}")
    return pkg, ver

for deb in src.rglob("*.deb"):
    pkg, ver = meta(deb)
    prev = best.get(pkg)
    if prev is None or subprocess.call(["dpkg", "--compare-versions", ver, "gt", prev[0]]) == 0:
        best[pkg] = (ver, deb)

if not best:
    raise SystemExit("no .deb assets found on any release")

for pkg, (ver, path) in sorted(best.items()):
    target = dest / path.name
    shutil.copy2(path, target)
    print(f"{pkg} {ver} -> {target.name}")
PY
