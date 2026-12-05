#!/usr/bin/env bash
# Build + sign the integrity manifest for LLMWorker (run on an admin host).
# Usage:
#   ./scripts/sign-integrity-manifest.sh [/path/to/LLMWorker] [/path/to/signing-key.pem]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="${1:-$ROOT}"
KEY="${2:-${LLMWORKER_INTEGRITY_KEY:-}}"
OUT_DIR="${ROOT}/integrity"
mkdir -p "$OUT_DIR"

hash_file() {
  sha256sum "$1" | awk '{print $1}'
}

EP="$ROOT/scripts/nginx-entrypoint.sh"
NC="$ROOT/scripts/NginxConfig.sh"
NG="$ROOT/nginx/nginx.conf"
OC="$ROOT/nginx/conf.d/ollama.conf"
for f in "$EP" "$NC" "$NG" "$OC"; do
  [ -f "$f" ] || { echo "missing $f" >&2; exit 1; }
done

MANIFEST="$OUT_DIR/manifest.json"
cat >"$MANIFEST" <<EOF
{
  "version": 1,
  "created_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "files": {
    "nginx-entrypoint.sh": "$(hash_file "$EP")",
    "NginxConfig.sh": "$(hash_file "$NC")",
    "nginx.conf": "$(hash_file "$NG")",
    "ollama.conf": "$(hash_file "$OC")"
  }
}
EOF

echo "Wrote $MANIFEST"

if [ -z "$KEY" ] || [ ! -f "$KEY" ]; then
  echo "No signing key provided — manifest is unsigned."
  echo "Generate a key (once): openssl genpkey -algorithm mldsa87 -out integrity-signing.key"
  echo "Export pub: openssl pkey -in integrity-signing.key -pubout -out integrity/pubkey.pem"
  echo "Re-run: $0 \"$ROOT\" integrity-signing.key"
  exit 0
fi

SIG="$OUT_DIR/manifest.sig"
# Prefer pkeyutl for PQ; fall back to dgst for classical keys used in tests.
if openssl pkeyutl -sign -inkey "$KEY" -rawin -in "$MANIFEST" -out "$SIG" 2>/dev/null; then
  :
elif openssl dgst -sha256 -sign "$KEY" -out "$SIG" "$MANIFEST"; then
  :
else
  echo "Failed to sign manifest with $KEY" >&2
  exit 1
fi

PUB="$OUT_DIR/pubkey.pem"
openssl pkey -in "$KEY" -pubout -out "$PUB"
chmod 644 "$MANIFEST" "$PUB"
chmod 600 "$SIG" 2>/dev/null || chmod 644 "$SIG"
echo "Signed $SIG ; pubkey $PUB"
