#!/usr/bin/env bash
# Fetch the default Piper neural TTS voice used by marvinos-tts on full hosts.
#   en_US-libritts_r-medium.onnx       (~79 MB)
#   en_US-libritts_r-medium.onnx.json  (~20 KB, required next to the model)
# Thin clients skip this (espeak-ng only). Existing files are kept. Downloads go
# to *.part first so a dropped connection never leaves a truncated model in place.
set -euo pipefail

DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
VOICE_DIR="${MARVINOS_PIPER_VOICES_DIR:-${DATA_ROOT}/openedai-speech}"
VOICE_STEM="en_US-libritts_r-medium"
BASE_URL="https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/libritts_r/medium"

mkdir -p "${VOICE_DIR}"

fetch() {
  local name="$1" url="$2" min_bytes="$3"
  local dest="${VOICE_DIR}/${name}"
  if [ -f "${dest}" ] && [ "$(stat -c %s "${dest}")" -ge "${min_bytes}" ]; then
    echo "    ok   ${name} (present)"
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

echo "==> Piper TTS voice in ${VOICE_DIR}"
status=0
fetch "${VOICE_STEM}.onnx" \
  "${BASE_URL}/${VOICE_STEM}.onnx" \
  70000000 || status=1
fetch "${VOICE_STEM}.onnx.json" \
  "${BASE_URL}/${VOICE_STEM}.onnx.json" \
  1000 || status=1

if [ "${status}" -ne 0 ]; then
  echo "WARN: Piper voice incomplete; TTS falls back to espeak-ng until the model is present." >&2
fi
exit "${status}"
