#!/bin/bash
set -euo pipefail

CERT_DIR="${CERT_DIR:-/certs}"
CLIENT_CA="${CERT_DIR}/clients/ca.crt"
SEED_CA="${LLMWORKER_SEED_CA:-/opt/llmworker/seed/clients/ca.crt}"
# Baked configs inside the nginx image (no host binds).
NGINX_BAKED="${LLMWORKER_NGINX_BAKED:-/opt/llmworker/nginx}"
HTML_BAKED="${LLMWORKER_HTML_BAKED:-/opt/llmworker/html}"
NGINX_ETC_DIR="${NGINX_ETC_DIR:-/nginx}"
PUBLIC_HTML_DIR="${PUBLIC_HTML_DIR:-/html}"

mkdir -p "$CERT_DIR/clients" "$NGINX_ETC_DIR" "$PUBLIC_HTML_DIR"

# Seed fleet CA into the certs volume on first start (from image-baked deploy pack).
if [ ! -f "$CLIENT_CA" ] || [ ! -s "$CLIENT_CA" ]; then
  if [ -f "$SEED_CA" ] && [ -s "$SEED_CA" ]; then
    cp -a "$SEED_CA" "$CLIENT_CA"
    chmod 644 "$CLIENT_CA"
    echo "Seeded fleet client CA from $SEED_CA"
  fi
fi

if [ ! -f "$CLIENT_CA" ] || [ ! -s "$CLIENT_CA" ]; then
  echo "ERROR: missing fleet client CA at $CLIENT_CA" >&2
  echo "Rebuild the nginx image with seed/clients/ca.crt from:" >&2
  echo "  sudo marvinos-peer llmworker export-ca" >&2
  echo "or copy ca.crt into the deploy pack seed/clients/ before docker compose build." >&2
  exit 1
fi

PQ_SIG_ALG="${LLMWORKER_PQ_TLS_ALG:-mldsa87}"
SAN_LIST="${LLMWORKER_TLS_SANS:-DNS:localhost,DNS:ollama,IP:127.0.0.1}"

_need_cert=0
if [ ! -f "$CERT_DIR/certificate.crt" ] || [ ! -f "$CERT_DIR/private.key" ]; then
  _need_cert=1
elif ! openssl x509 -in "$CERT_DIR/certificate.crt" -noout -text 2>/dev/null | grep -qE "Public Key Algorithm: (ML-DSA|SLH-DSA)"; then
  echo "Existing certificate is non-quantum-resistant; regenerating ($PQ_SIG_ALG)..."
  rm -f "$CERT_DIR/certificate.crt" "$CERT_DIR/private.key"
  _need_cert=1
fi

if [ "$_need_cert" = "1" ]; then
  echo "Generating post-quantum server certificate ($PQ_SIG_ALG)..."
  openssl req -x509 -nodes -days 3650 -newkey "$PQ_SIG_ALG" \
    -keyout "$CERT_DIR/private.key" \
    -out "$CERT_DIR/certificate.crt" \
    -subj "/C=US/ST=State/L=City/O=LLMWorker/CN=llmworker" \
    -addext "subjectAltName=$SAN_LIST"
  chmod 644 "$CERT_DIR/certificate.crt"
  chmod 600 "$CERT_DIR/private.key"
else
  echo "Server certificate already present in $CERT_DIR"
fi

# Stage baked configs to working dirs used by entrypoint.
if [ -d "$NGINX_BAKED" ]; then
  cp -a "$NGINX_BAKED"/. "$NGINX_ETC_DIR"/
fi
if [ -d "$HTML_BAKED" ]; then
  cp -a "$HTML_BAKED"/. "$PUBLIC_HTML_DIR"/
fi
chmod -R a+rX "$PUBLIC_HTML_DIR" 2>/dev/null || true
