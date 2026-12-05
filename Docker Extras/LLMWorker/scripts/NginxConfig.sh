#!/bin/bash
set -euo pipefail

CERT_DIR="/certs"
NGINX_REPO_CONFIGS="/nginx_repo_configs"
NGINX_ETC_DIR="/nginx"
NGINX_REPO_HTML="/nginx_repo_html"
PUBLIC_HTML_DIR="/html"
CLIENT_CA="${CERT_DIR}/clients/ca.crt"

mkdir -p "$CERT_DIR" "$CERT_DIR/clients" "$NGINX_ETC_DIR" "$PUBLIC_HTML_DIR"

# Fail closed: fleet CA must be installed on the worker before nginx listens.
if [ ! -f "$CLIENT_CA" ] || [ ! -s "$CLIENT_CA" ]; then
    echo "ERROR: missing fleet client CA at $CLIENT_CA" >&2
    echo "Copy the MarvinOS LLMWorker CA cert here (marvinos-peer llmworker export-ca)," >&2
    echo "then restart. Refusing to start without mTLS." >&2
    exit 1
fi

PQ_SIG_ALG="${LLMWORKER_PQ_TLS_ALG:-mldsa87}"
SAN_LIST="${LLMWORKER_TLS_SANS:-DNS:localhost,DNS:ollama,IP:127.0.0.1}"

_need_cert=0
if [ ! -f "$CERT_DIR/certificate.crt" ] || [ ! -f "$CERT_DIR/private.key" ]; then
    _need_cert=1
elif ! openssl x509 -in "$CERT_DIR/certificate.crt" -noout -text 2>/dev/null | grep -qE "Public Key Algorithm: (ML-DSA|SLH-DSA)"; then
    echo "Existing certificate is non-quantum-resistant; removing and upgrading to $PQ_SIG_ALG..."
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
    echo "Server certificate written under $CERT_DIR"
else
    echo "Post-quantum server certificates already exist in $CERT_DIR"
fi

cp -a "$NGINX_REPO_CONFIGS"/. "$NGINX_ETC_DIR"/
if [ -d "$NGINX_REPO_HTML" ]; then
    cp -a "$NGINX_REPO_HTML"/. "$PUBLIC_HTML_DIR"/
fi
chmod -R a+rX "$PUBLIC_HTML_DIR"
