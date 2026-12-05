#!/bin/sh
# Verify signed integrity manifest against on-disk check files.
# Expects: /integrity/{manifest.json,manifest.sig,pubkey.pem}
#          /check/{nginx-entrypoint.sh,NginxConfig.sh,nginx.conf,ollama.conf}
set -eu

MANIFEST="${INTEGRITY_MANIFEST:-/integrity/manifest.json}"
SIG="${INTEGRITY_SIG:-/integrity/manifest.sig}"
PUB="${INTEGRITY_PUBKEY:-/integrity/pubkey.pem}"
CHECK_ROOT="${INTEGRITY_CHECK_ROOT:-/check}"

fail() {
  echo "integrity FAIL: $*" >&2
  exit 1
}

[ -f "$MANIFEST" ] || fail "missing $MANIFEST"
[ -f "$SIG" ] || fail "missing $SIG"
[ -f "$PUB" ] || fail "missing $PUB"

# Verify ML-DSA (or any openssl dgst) detached signature over the manifest bytes.
if ! openssl dgst -sha256 -verify "$PUB" -signature "$SIG" "$MANIFEST" >/dev/null 2>&1; then
  # Try raw pkeyutl verify for PQ algorithms that use pkeyutl instead of dgst -verify
  if ! openssl pkeyutl -verify -pubin -inkey "$PUB" -sigfile "$SIG" -in "$MANIFEST" >/dev/null 2>&1; then
    fail "manifest signature verification failed"
  fi
fi

# Parse file hashes from manifest (simple JSON lines: "path": "sha256hex")
# Expected keys under "files": nginx-entrypoint.sh, NginxConfig.sh, nginx.conf, ollama.conf
_hash_of() {
  sha256sum "$1" | awk '{print $1}'
}

_expect() {
  # Extract "name": "hex" from files object
  _name="$1"
  sed -n "s/.*\"${_name}\"[[:space:]]*:[[:space:]]*\"\\([a-fA-F0-9]\\{64\\}\\)\".*/\\1/p" "$MANIFEST" | head -1
}

for pair in \
  "nginx-entrypoint.sh:${CHECK_ROOT}/nginx-entrypoint.sh" \
  "NginxConfig.sh:${CHECK_ROOT}/NginxConfig.sh" \
  "nginx.conf:${CHECK_ROOT}/nginx.conf" \
  "ollama.conf:${CHECK_ROOT}/ollama.conf"
do
  key="${pair%%:*}"
  path="${pair#*:}"
  [ -f "$path" ] || fail "missing check file $path"
  want="$(_expect "$key")"
  [ -n "$want" ] || fail "manifest missing hash for $key"
  got="$(_hash_of "$path")"
  [ "$got" = "$want" ] || fail "$key hash mismatch (got $got want $want)"
done

echo "integrity OK"
exit 0
