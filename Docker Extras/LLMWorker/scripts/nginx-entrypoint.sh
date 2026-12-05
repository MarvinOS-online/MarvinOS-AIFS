#!/bin/sh
set -eu

apk add --no-cache openssl bash >/dev/null

ATT_DIR="/run/attestation"
INTERVAL="${LLMWORKER_INTEGRITY_INTERVAL:-60}"
STALE_LIMIT=$((INTERVAL * 2 + 30))

mkdir -p "$ATT_DIR"

# Generate certs (requires client CA) and stage nginx configs
/bin/bash /usr/local/bin/NginxConfig.sh

rm -rf /etc/nginx/conf.d /etc/nginx/nginx.conf
cp -a /nginx/. /etc/nginx/
cp -a /html/. /usr/share/nginx/html/ 2>/dev/null || true

# Wait briefly for watchdog to publish an initial attestation.
i=0
while [ "$i" -lt 30 ]; do
  if [ -f "$ATT_DIR/attestation.json" ]; then
    break
  fi
  i=$((i + 1))
  sleep 1
done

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

# Background watcher: if attestation goes insecure/stale, stop proxying.
(
  while true; do
    sleep "$INTERVAL"
    if [ -f "$ATT_DIR/insecure.flag" ]; then
      echo "integrity insecure.flag present — stopping nginx" >&2
      nginx -s quit 2>/dev/null || kill -TERM 1 2>/dev/null || true
      exit 1
    fi
    if [ ! -f "$ATT_DIR/attestation.json" ]; then
      echo "attestation.json missing — stopping nginx" >&2
      nginx -s quit 2>/dev/null || kill -TERM 1 2>/dev/null || true
      exit 1
    fi
    _st="$(sed -n 's/.*"status"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$ATT_DIR/attestation.json" | head -1)"
    if [ "$_st" != "ok" ]; then
      echo "attestation status=$_st — stopping nginx" >&2
      nginx -s quit 2>/dev/null || kill -TERM 1 2>/dev/null || true
      exit 1
    fi
    # Stale check via mtime when busybox stat supports it
    if command -v stat >/dev/null 2>&1; then
      _mtime="$(stat -c %Y "$ATT_DIR/attestation.json" 2>/dev/null || echo 0)"
      _now="$(date +%s)"
      _age=$((_now - _mtime))
      if [ "$_age" -gt "$STALE_LIMIT" ]; then
        echo "attestation stale (${_age}s) — stopping nginx" >&2
        nginx -s quit 2>/dev/null || kill -TERM 1 2>/dev/null || true
        exit 1
      fi
    fi
  done
) &

exec nginx -g 'daemon off;'
