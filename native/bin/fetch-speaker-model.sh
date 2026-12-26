#!/usr/bin/env bash
# Fetch the WeSpeaker speaker-embedding model used to recognize voices in Chat.
# Prefer an ISO/offline plant when present; otherwise download the ungated ONNX.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=offline-bundle-paths.sh
source "${SCRIPT_DIR}/offline-bundle-paths.sh"

DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
MODEL_DIR="${MARVINOS_SPEAKER_MODEL_DIR:-${DATA_ROOT}/models/speaker}"
NAME="wespeaker-resnet34-LM.onnx"
URL="https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/resolve/main/voxceleb_resnet34_LM.onnx"
SHA256="7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
MIN_BYTES=20000000
DEST="${MODEL_DIR}/${NAME}"

mkdir -p "${MODEL_DIR}"

have_good_model() {
  local path="$1"
  [ -f "${path}" ] || return 1
  [ "$(stat -c %s "${path}")" -ge "${MIN_BYTES}" ] || return 1
  echo "${SHA256}  ${path}" | sha256sum -c --status
}

if have_good_model "${DEST}"; then
  echo "    ok   ${NAME} (present)"
  exit 0
fi

src="$(marvinos_offline_find "speaker/${NAME}" "models/speaker/${NAME}" 2>/dev/null || true)"
if [ -n "${src}" ] && have_good_model "${src}"; then
  echo "    ok   ${NAME} (offline plant → ${MODEL_DIR})"
  cp -a "${src}" "${DEST}.part"
  mv -f "${DEST}.part" "${DEST}"
  chmod 644 "${DEST}"
  exit 0
fi

echo "    get  ${NAME} <- ${URL}"
curl -fL --retry 3 --connect-timeout 20 -o "${DEST}.part" "${URL}"
if ! have_good_model "${DEST}.part"; then
  rm -f "${DEST}.part"
  echo "    FAIL ${NAME}: download missing or checksum mismatch" >&2
  exit 1
fi
mv -f "${DEST}.part" "${DEST}"
chmod 644 "${DEST}"
echo "    ok   ${NAME}"
