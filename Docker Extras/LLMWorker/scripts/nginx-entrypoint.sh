#!/bin/sh
set -eu

ATT_DIR="/run/attestation"
INTERVAL="${LLMWORKER_INTEGRITY_INTERVAL:-60}"
CHECK_ROOT="${INTEGRITY_CHECK_ROOT:-/opt/llmworker/check}"

mkdir -p "$ATT_DIR" /certs/clients

# Generate/seed certs and stage baked nginx configs
/bin/bash /usr/local/bin/NginxConfig.sh

rm -rf /etc/nginx/conf.d /etc/nginx/nginx.conf
cp -a /nginx/. /etc/nginx/
cp -a /html/. /usr/share/nginx/html/ 2>/dev/null || true

# Attestation must already exist from integrity-verify one-shot
# (compose depends_on service_completed_successfully).
if [ ! -f "$ATT_DIR/attestation.json" ]; then
  echo "ERROR: integrity attestation missing; refusing to start nginx" >&2
  exit 1
fi
_status="$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$ATT_DIR/attestation.json" | head -1)"
if [ "$_status" != "ok" ]; then
  echo "ERROR: integrity status=$_status; refusing to start nginx" >&2
  cat "$ATT_DIR/attestation.json" >&2 || true
  exit 1
fi

nginx -t

# Continuous re-check against baked copies inside this image (no host binds).
(
  while true; do
    sleep "$INTERVAL"
    if ! INTEGRITY_CHECK_ROOT="$CHECK_ROOT" /bin/sh /usr/local/bin/verify-integrity.sh; then
      echo "integrity re-check FAILED — stopping nginx" >&2
      checked="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u)"
      printf '{"status":"insecure","checked_at":"%s","reason":"nginx re-check failed"}\n' \
        "$checked" >"$ATT_DIR/attestation.json.tmp"
      mv -f "$ATT_DIR/attestation.json.tmp" "$ATT_DIR/attestation.json"
      : >"$ATT_DIR/insecure.flag"
      nginx -s quit 2>/dev/null || kill -TERM 1 2>/dev/null || true
      exit 1
    fi
    # Refresh attestation timestamp while healthy
    checked="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u)"
    printf '{"status":"ok","checked_at":"%s"}\n' "$checked" >"$ATT_DIR/attestation.json.tmp"
    mv -f "$ATT_DIR/attestation.json.tmp" "$ATT_DIR/attestation.json"
    rm -f "$ATT_DIR/insecure.flag"
  done
) &

exec nginx -g 'daemon off;'
