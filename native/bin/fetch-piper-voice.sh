#!/usr/bin/env bash
# Fetch curated high-quality Piper neural TTS voices for marvinos-tts on full hosts.
# Thin clients skip this (espeak-ng only). Existing files are kept. Downloads go
# to *.part first so a dropped connection never leaves a truncated model in place.
#
# Default (also MARVINOS_PIPER_MODEL):
#   en_US-libritts_r-medium   multi-speaker, natural US English (~79 MB)
# Extra curated voices:
#   en_US-lessac-high         high-quality US female (~100 MB+)
#   en_US-amy-medium          clear US female
#   en_US-ryan-high           high-quality US male
#   en_GB-northern_english_male-medium
set -euo pipefail

DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
VOICE_DIR="${MARVINOS_PIPER_VOICES_DIR:-${DATA_ROOT}/openedai-speech}"
HF="https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0"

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

fetch_pair() {
  local stem="$1" rel="$2" onnx_min="$3"
  local base="${HF}/${rel}"
  local st=0
  fetch "${stem}.onnx" "${base}/${stem}.onnx" "${onnx_min}" || st=1
  fetch "${stem}.onnx.json" "${base}/${stem}.onnx.json" 1000 || st=1
  return "${st}"
}

echo "==> Piper TTS voices in ${VOICE_DIR}"
status=0
fetch_pair "en_US-libritts_r-medium" \
  "en/en_US/libritts_r/medium" 70000000 || status=1
fetch_pair "en_US-lessac-high" \
  "en/en_US/lessac/high" 90000000 || status=1
fetch_pair "en_US-amy-medium" \
  "en/en_US/amy/medium" 50000000 || status=1
fetch_pair "en_US-ryan-high" \
  "en/en_US/ryan/high" 90000000 || status=1
fetch_pair "en_GB-northern_english_male-medium" \
  "en/en_GB/northern_english_male/medium" 50000000 || status=1

if [ "${status}" -ne 0 ]; then
  echo "WARN: One or more Piper voices incomplete; TTS still works with whatever is present (espeak-ng fallback)." >&2
fi
# Keep exit 0 when the default voice is present so setup is not blocked by extras.
if [ -f "${VOICE_DIR}/en_US-libritts_r-medium.onnx" ]; then
  exit 0
fi
exit "${status}"
