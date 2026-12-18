#!/usr/bin/env bash
# Fetch the learned-embedding models used by marvinos-vision-indexer.
#   yunet.onnx        OpenCV YuNet face detector           (~0.2 MB)
#   sface.onnx        OpenCV SFace face embedding           (~39 MB)
#   clip_vision.onnx  CLIP ViT-B/32 image encoder (ONNX)    (~352 MB)
# Prefer ISO/Calamares offline plant when present; else download.
# Existing files are kept. Downloads go to *.part first so a dropped connection
# never leaves a truncated model in place.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=offline-bundle-paths.sh
source "${SCRIPT_DIR}/offline-bundle-paths.sh"

DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
MODEL_DIR="${MARVINOS_VISION_MODEL_DIR:-${DATA_ROOT}/models/vision}"

mkdir -p "${MODEL_DIR}"

# Copy from offline plant if dest missing/too small.
try_offline_copy() {
  local name="$1" min_bytes="$2"
  local dest="${MODEL_DIR}/${name}"
  if [ -f "${dest}" ] && [ "$(stat -c %s "${dest}")" -ge "${min_bytes}" ]; then
    return 0
  fi
  local src=""
  src="$(marvinos_offline_find "vision/${name}" "models/vision/${name}" 2>/dev/null || true)"
  if [ -n "${src}" ] && [ -f "${src}" ] \
    && [ "$(stat -c %s "${src}")" -ge "${min_bytes}" ]; then
    echo "    ok   ${name} (offline plant → ${MODEL_DIR})"
    cp -a "${src}" "${dest}.part"
    mv -f "${dest}.part" "${dest}"
    chmod 644 "${dest}"
    return 0
  fi
  return 1
}

fetch() {
  local name="$1" url="$2" min_bytes="$3"
  local dest="${MODEL_DIR}/${name}"
  if [ -f "${dest}" ] && [ "$(stat -c %s "${dest}")" -ge "${min_bytes}" ]; then
    echo "    ok   ${name} (present)"
    return 0
  fi
  if try_offline_copy "${name}" "${min_bytes}"; then
    return 0
  fi
  echo "    get  ${name} <- ${url}"
  curl -fL --retry 3 --connect-timeout 20 -o "${dest}.part" "${url}"
  local size
  size="$(stat -c %s "${dest}.part")"
  if [ "${size}" -lt "${min_bytes}" ]; then
    rm -f "${dest}.part"
    echo "    FAIL ${name}: got ${size} bytes, expected at least ${min_bytes}" >&2
    return 1
  fi
  mv -f "${dest}.part" "${dest}"
  chmod 644 "${dest}"
}

echo "==> Vision embedding models in ${MODEL_DIR}"
status=0
fetch yunet.onnx \
  "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx" \
  200000 || status=1
fetch sface.onnx \
  "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx" \
  30000000 || status=1
fetch clip_vision.onnx \
  "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model.onnx" \
  300000000 || status=1

if [ "${status}" -ne 0 ]; then
  echo "WARN: some vision models are missing; object/person entity matching stays off until they are present." >&2
fi
exit "${status}"
