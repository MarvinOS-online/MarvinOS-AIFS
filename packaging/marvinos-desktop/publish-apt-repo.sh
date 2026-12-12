#!/usr/bin/env bash
# Build a signed static apt repository from one or more marvinos-desktop .deb files.
# Output: packaging/marvinos-desktop/apt/out/  (safe to publish to GitHub Pages root)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
APT_DIR="${ROOT}/packaging/marvinos-desktop/apt"
OUT="${APT_OUT:-${APT_DIR}/out}"
KEY_ID="${AIFS_APT_GPG_KEY_ID:-$(tr -d ' \n' < "${APT_DIR}/KEY_ID")}"
PUB_GPG="${APT_DIR}/marvinos-aifs.gpg"
PUB_ASC="${APT_DIR}/marvinos-aifs.asc"

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <marvinos-desktop_*.deb> [more.deb…]" >&2
  exit 2
fi

command -v reprepro >/dev/null 2>&1 || {
  echo "reprepro is required (apt install reprepro)" >&2
  exit 1
}
command -v gpg >/dev/null 2>&1 || {
  echo "gpg is required" >&2
  exit 1
}

if ! gpg --batch --list-secret-keys "${KEY_ID}" >/dev/null 2>&1; then
  echo "Signing secret key ${KEY_ID} not found in GNUPGHOME=${GNUPGHOME:-~/.gnupg}" >&2
  echo "Import AIFS_APT_GPG_PRIVATE_KEY or set GNUPGHOME to the apt keyring." >&2
  exit 1
fi

rm -rf "${OUT}"
mkdir -p "${OUT}/conf"
cp -a "${APT_DIR}/reprepro/conf/distributions" "${OUT}/conf/"
# CI has no passphrase; drop ask-passphrase for noninteractive runs.
cat > "${OUT}/conf/options" <<EOF
verbose
EOF
# Ensure SignWith matches env override if any.
sed -i "s|^SignWith:.*|SignWith: ${KEY_ID}|" "${OUT}/conf/distributions"

for deb in "$@"; do
  [ -f "${deb}" ] || { echo "missing deb: ${deb}" >&2; exit 1; }
  echo "==> reprepro includedeb stable $(basename "${deb}")"
  reprepro -Vb "${OUT}" includedeb stable "${deb}"
done

install -m 0644 "${PUB_GPG}" "${OUT}/marvinos-aifs.gpg"
install -m 0644 "${PUB_ASC}" "${OUT}/marvinos-aifs.asc"
cat > "${OUT}/index.html" <<EOF
<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>MarvinOS-AIFS apt</title></head>
<body>
<h1>MarvinOS-AIFS apt repository</h1>
<p>Origin <code>MarvinOS-AIFS</code>, suite <code>stable</code>, component <code>main</code>.</p>
<pre>
curl -fsSL https://marvinos-online.github.io/MarvinOS-AIFS/marvinos-aifs.gpg \\
  | sudo tee /usr/share/keyrings/marvinos-aifs.gpg &gt;/dev/null
echo 'deb [signed-by=/usr/share/keyrings/marvinos-aifs.gpg] https://marvinos-online.github.io/MarvinOS-AIFS stable main' \\
  | sudo tee /etc/apt/sources.list.d/marvinos-aifs.list
sudo apt update &amp;&amp; sudo apt install marvinos-desktop
</pre>
<p>Key id: <code>${KEY_ID}</code></p>
</body>
</html>
EOF

echo "==> apt repo ready: ${OUT}"
reprepro -Vb "${OUT}" list stable || true
