#!/bin/sh
set -eu

apk add --no-cache openssl >/dev/null

ATT_DIR="/run/attestation"
INTERVAL="${LLMWORKER_INTEGRITY_INTERVAL:-60}"
mkdir -p "$ATT_DIR"

write_attestation() {
  status="$1"
  reason="${2:-}"
  checked="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  if [ "$status" = "ok" ]; then
    printf '{"status":"ok","checked_at":"%s"}\n' "$checked" >"$ATT_DIR/attestation.json.tmp"
    rm -f "$ATT_DIR/insecure.flag"
  else
    # Escape reason for JSON (minimal)
    esc="$(printf '%s' "$reason" | sed 's/\\/\\\\/g; s/"/\\"/g')"
    printf '{"status":"insecure","checked_at":"%s","reason":"%s"}\n' "$checked" "$esc" >"$ATT_DIR/attestation.json.tmp"
    : >"$ATT_DIR/insecure.flag"
  fi
  mv -f "$ATT_DIR/attestation.json.tmp" "$ATT_DIR/attestation.json"
}

run_check() {
  if /bin/sh /usr/local/bin/verify-integrity.sh; then
    write_attestation ok
    return 0
  fi
  write_attestation insecure "verify-integrity failed"
  return 1
}

# Initial check — always publish a status file.
if ! run_check; then
  echo "integrity-watchdog: initial check FAILED — fleet should not use this worker" >&2
fi

while true; do
  sleep "$INTERVAL"
  if ! run_check; then
    echo "integrity-watchdog: check FAILED at $(date -u +%Y-%m-%dT%H:%M:%SZ)" >&2
  fi
done
