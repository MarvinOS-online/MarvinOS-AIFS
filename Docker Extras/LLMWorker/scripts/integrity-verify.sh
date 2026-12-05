#!/bin/sh
# One-shot integrity check (puller pattern): verify once, write attestation, exit 0/1.
set -eu

ATT_DIR="${ATT_DIR:-/run/attestation}"
mkdir -p "$ATT_DIR"

write_attestation() {
  status="$1"
  reason="${2:-}"
  checked="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u)"
  if [ "$status" = "ok" ]; then
    printf '{"status":"ok","checked_at":"%s"}\n' "$checked" >"$ATT_DIR/attestation.json.tmp"
    rm -f "$ATT_DIR/insecure.flag"
  else
    esc="$(printf '%s' "$reason" | sed 's/\\/\\\\/g; s/"/\\"/g')"
    printf '{"status":"insecure","checked_at":"%s","reason":"%s"}\n' "$checked" "$esc" >"$ATT_DIR/attestation.json.tmp"
    : >"$ATT_DIR/insecure.flag"
  fi
  mv -f "$ATT_DIR/attestation.json.tmp" "$ATT_DIR/attestation.json"
}

if /bin/sh /usr/local/bin/verify-integrity.sh; then
  write_attestation ok
  echo "integrity-verify: OK — exiting 0"
  exit 0
fi

write_attestation insecure "verify-integrity failed"
echo "integrity-verify: FAILED — exiting 1" >&2
exit 1
