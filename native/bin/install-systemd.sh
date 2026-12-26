#!/usr/bin/env bash
# Install MarvinOS native backends as system systemd units.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
# Databases live outside any /home (root:marvinos, 0750, marvinos write ACL); see migrate-db-to-varlib.sh.
DB_DIR="${MARVINOS_DB_DIR:-/var/lib/marvinos/indexer}"
# Data must never live in a user's home directory. SRC_DATA is only an explicit one-time
# migration source (MARVINOS_SRC_DATA=...), moved (not symlinked) into DATA_ROOT.
SRC_DATA="${MARVINOS_SRC_DATA:-}"

# Prefer ISO/Calamares planted assets when present (network remains the fallback).
# shellcheck source=offline-bundle-paths.sh
source "${ROOT}/native/bin/offline-bundle-paths.sh"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

# Minimal Ollama user + unit so offline binary installs match install.sh layout.
_ensure_ollama_user_and_unit() {
  if ! id ollama >/dev/null 2>&1; then
    useradd --system --create-home --home-dir /usr/share/ollama \
      --shell /usr/sbin/nologin --user-group ollama 2>/dev/null \
      || useradd -r -s /bin/false -U -m -d /usr/share/ollama ollama
  fi
  usermod -aG render,video ollama 2>/dev/null || true
  if [ ! -f /etc/systemd/system/ollama.service ]; then
    cat >/etc/systemd/system/ollama.service <<'EOF'
[Unit]
Description=Ollama Service
After=network-online.target

[Service]
ExecStart=/usr/local/bin/ollama serve
User=ollama
Group=ollama
Restart=always
RestartSec=3
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

[Install]
WantedBy=default.target
EOF
  fi
}

# Ollama ≥0.40 needs /usr/local/lib/ollama/llama-server (+ CUDA libs). Bare
# /usr/local/bin/ollama alone serves /api/tags but every embed/generate 500s.
_ollama_runtime_ok() {
  command -v ollama >/dev/null 2>&1 || return 1
  id ollama >/dev/null 2>&1 || return 1
  [ -x /usr/local/lib/ollama/llama-server ] || [ -x /usr/local/bin/llama-server ] || return 1
  return 0
}

# Install lib/ollama tree from a source directory (rsync/cp). Returns 0 if
# llama-server lands under /usr/local/lib/ollama/.
_install_ollama_lib_from_dir() {
  local src="$1"
  local dest="/usr/local/lib/ollama"
  [ -n "${src}" ] && [ -d "${src}" ] || return 1
  mkdir -p /usr/local/lib
  rm -rf "${dest}"
  mkdir -p "${dest}"
  if command -v rsync >/dev/null 2>&1; then
    rsync -a "${src}/" "${dest}/"
  else
    cp -a "${src}/." "${dest}/"
  fi
  chmod 755 "${dest}" 2>/dev/null || true
  find "${dest}" -type f -name 'llama-server' -exec chmod 755 {} + 2>/dev/null || true
  [ -x "${dest}/llama-server" ] || [ -x /usr/local/bin/llama-server ]
}

# Locate planted lib/ollama next to a binary (or under offline roots).
_find_ollama_lib_dir() {
  local bin="${1:-}" root cand
  if [ -n "${bin}" ]; then
    for cand in \
      "$(dirname "${bin}")/../lib/ollama" \
      "$(dirname "${bin}")/lib/ollama" \
      "$(dirname "${bin}")/../lib" \
      "$(dirname "${bin}")/lib"
    do
      if [ -d "${cand}" ] && [ -e "${cand}/llama-server" ]; then
        printf '%s\n' "$(cd "${cand}" && pwd)"
        return 0
      fi
    done
  fi
  while IFS= read -r root; do
    for cand in \
      "${root}/ollama/lib/ollama" \
      "${root}/ollama/lib" \
      "${root}/lib/ollama"
    do
      if [ -d "${cand}" ] && [ -e "${cand}/llama-server" ]; then
        printf '%s\n' "${cand}"
        return 0
      fi
    done
  done < <(marvinos_offline_roots)
  return 1
}

_find_ollama_archive() {
  local archive root cand
  archive="$(marvinos_offline_find \
    ollama/ollama-linux-amd64.tar.zst \
    ollama/ollama-linux-amd64.tgz \
    ollama/ollama-linux-amd64.tar.gz \
    ollama/ollama-linux-amd64.zip \
    2>/dev/null || true)"
  if [ -z "${archive}" ]; then
    while IFS= read -r root; do
      for cand in \
        "${root}/ollama/"ollama-linux-amd64.* \
        "${root}/ollama/"*.tar.zst \
        "${root}/ollama/"*.tgz \
        "${root}/ollama/"*.tar.gz \
        "${root}/ollama/"*.zip
      do
        [ -f "${cand}" ] || continue
        # Skip ROCm/Jetson/MLX extras — want the default CUDA amd64 bundle.
        case "$(basename "${cand}")" in
          *rocm*|*jetpack*|*mlx*) continue ;;
        esac
        archive="${cand}"
        break 2
      done
    done < <(marvinos_offline_roots)
  fi
  [ -n "${archive}" ] && [ -f "${archive}" ] || return 1
  printf '%s\n' "${archive}"
}

# Install full Ollama runtime (bin + lib/ollama) from offline plant.
# Prefer official archive; accept unpacked bin+lib; never succeed on bare binary.
_install_ollama_from_offline() {
  local bin="" archive="" tmp="" extracted="" libdir=""

  archive="$(_find_ollama_archive 2>/dev/null || true)"
  if [ -n "${archive}" ] && [ -f "${archive}" ]; then
    echo "==> Installing Ollama from offline archive (${archive})"
    tmp="$(mktemp -d /tmp/marvinos-ollama-offline.XXXXXX)"
    case "${archive}" in
      *.tar.zst|*.tzst)
        if command -v zstd >/dev/null 2>&1; then
          zstd -d -c "${archive}" | tar -x -C "${tmp}"
        else
          tar --use-compress-program=zstd -xf "${archive}" -C "${tmp}" 2>/dev/null \
            || { rm -rf "${tmp}"; return 1; }
        fi
        ;;
      *.zip)
        unzip -q "${archive}" -d "${tmp}" || { rm -rf "${tmp}"; return 1; }
        ;;
      *)
        tar -xzf "${archive}" -C "${tmp}" || tar -xf "${archive}" -C "${tmp}" \
          || { rm -rf "${tmp}"; return 1; }
        ;;
    esac
    extracted="$(find "${tmp}" -type f -name ollama | head -1 || true)"
    if [ -z "${extracted}" ] || [ ! -f "${extracted}" ]; then
      echo "ERROR: offline Ollama archive has no ollama binary" >&2
      rm -rf "${tmp}"
      return 1
    fi
    install -m 0755 "${extracted}" /usr/local/bin/ollama
    libdir="$(_find_ollama_lib_dir "${extracted}" 2>/dev/null || true)"
    if [ -z "${libdir}" ]; then
      # Upstream layout is lib/ollama relative to archive root.
      for cand in "${tmp}/lib/ollama" "${tmp}/usr/local/lib/ollama"; do
        if [ -d "${cand}" ] && [ -e "${cand}/llama-server" ]; then
          libdir="${cand}"
          break
        fi
      done
    fi
    if [ -z "${libdir}" ] || ! _install_ollama_lib_from_dir "${libdir}"; then
      echo "ERROR: offline Ollama archive missing lib/ollama/llama-server" >&2
      rm -rf "${tmp}"
      return 1
    fi
    rm -rf "${tmp}"
    _ensure_ollama_user_and_unit
    _ollama_runtime_ok && return 0
    echo "ERROR: Ollama archive install incomplete (llama-server missing)" >&2
    return 1
  fi

  bin="$(marvinos_offline_find ollama/bin/ollama ollama/ollama 2>/dev/null || true)"
  if [ -n "${bin}" ] && [ -f "${bin}" ] && { [ -x "${bin}" ] || [ -r "${bin}" ]; }; then
    libdir="$(_find_ollama_lib_dir "${bin}" 2>/dev/null || true)"
    if [ -z "${libdir}" ]; then
      echo "ERROR: offline plant has ${bin} but no lib/ollama/llama-server" >&2
      echo "  Stage ollama/lib/ollama/ (from host /usr/local/lib/ollama) or" >&2
      echo "  ollama/ollama-linux-amd64.tar.zst (full upstream archive)." >&2
      return 1
    fi
    echo "==> Installing Ollama from offline plant (${bin} + ${libdir})"
    install -m 0755 "${bin}" /usr/local/bin/ollama
    _install_ollama_lib_from_dir "${libdir}" || return 1
    _ensure_ollama_user_and_unit
    _ollama_runtime_ok && return 0
    echo "ERROR: offline Ollama plant install incomplete" >&2
    return 1
  fi

  return 1
}

if [ "${MARVINOS_LUKS_CHECKED:-0}" != "1" ] && [ -f "${ROOT}/native/bin/check-luks.sh" ]; then
  bash "${ROOT}/native/bin/check-luks.sh" || true
  export MARVINOS_LUKS_CHECKED=1
fi

echo "==> Installing stack to ${STACK_ROOT}"
mkdir -p "${STACK_ROOT}" "${DATA_ROOT}" /etc/marvinos /opt/marvinos/native/bin

# Sync code (exclude heavy/local artifacts) when installing from a separate source tree
if [ "$(realpath -m "${ROOT}")" != "$(realpath -m "${STACK_ROOT}")" ]; then
  rsync -a --delete \
    --exclude '.git' \
    --exclude 'native/.venv' \
    --exclude 'native/logs' \
    --exclude 'dist' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    "${ROOT}/" "${STACK_ROOT}/"
fi

# Data root must be a real directory outside any home. If an older install left a symlink
# into a home directory, move the data out of the home directory (rename, no copy).
if [ -L "${DATA_ROOT}" ]; then
  _link_target="$(readlink -f "${DATA_ROOT}")"
  echo "==> ${DATA_ROOT} is a symlink to ${_link_target}; moving data into place"
  rm -f "${DATA_ROOT}"
  case "${_link_target}" in
    /home/*) mv "${_link_target}" "${DATA_ROOT}" ;;
    *) ln -s "${_link_target}" "${DATA_ROOT}"; echo "    (non-home target kept as-is)" ;;
  esac
fi
if [ ! -e "${DATA_ROOT}/indexer" ] && [ -n "${SRC_DATA}" ] && [ -d "${SRC_DATA}/indexer" ]; then
  echo "==> Moving data ${SRC_DATA} -> ${DATA_ROOT} (explicit MARVINOS_SRC_DATA migration)"
  mv "${SRC_DATA}" "${DATA_ROOT}"
fi
mkdir -p "${DATA_ROOT}/indexer/"{prompts,config,logs} \
  "${DATA_ROOT}/qdrant/storage" \
  "${DATA_ROOT}/whisper" \
  "${DATA_ROOT}/ollama/models" \
  "${DATA_ROOT}/models/vision"

# Copy prompts from stack if missing
if [ -d "${STACK_ROOT}/prompts" ]; then
  rsync -a "${STACK_ROOT}/prompts/" "${DATA_ROOT}/indexer/prompts/"
fi

# Ensure Ollama is installed (full mode only). Prefer ISO offline plant; else
# download + checksum-pin the upstream install script (never curl|sh).
# Override pin only with MARVINOS_OLLAMA_INSTALL_INSECURE=1 for break-glass.
INSTALL_MODE="${MARVINOS_MODE:-full}"
if [ "${INSTALL_MODE}" = "full" ]; then
  # Repair bare-binary plants (bin without lib/ollama/llama-server) on re-setup.
  if ! _ollama_runtime_ok; then
    if command -v ollama >/dev/null 2>&1; then
      echo "==> Ollama binary present but llama-server missing — repairing runtime"
    fi
    if _install_ollama_from_offline; then
      echo "    offline Ollama ready: $(command -v ollama) (+ /usr/local/lib/ollama)"
    else
      echo "==> Installing Ollama (checksum-pinned install script)"
      OLLAMA_SHA_FILE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/env/ollama-install.sha256"
      EXPECTED_SHA="$(grep -E '^[0-9a-f]{64}$' "${OLLAMA_SHA_FILE}" 2>/dev/null | head -n1 || true)"
      if [ -z "${EXPECTED_SHA}" ]; then
        echo "ERROR: missing pinned digest in ${OLLAMA_SHA_FILE}" >&2
        exit 1
      fi
      echo "    pinned sha256=${EXPECTED_SHA}"
      OLLAMA_SCRIPT="$(mktemp /tmp/marvinos-ollama-install.XXXXXX.sh)"
      cleanup_ollama_script() { rm -f "${OLLAMA_SCRIPT}"; }
      trap cleanup_ollama_script EXIT
      curl -fsSL "https://ollama.com/install.sh" -o "${OLLAMA_SCRIPT}"
      ACTUAL_SHA="$(sha256sum "${OLLAMA_SCRIPT}" | awk '{print $1}')"
      if [ "${ACTUAL_SHA}" != "${EXPECTED_SHA}" ]; then
        echo "ERROR: Ollama install.sh checksum mismatch" >&2
        echo "  expected: ${EXPECTED_SHA}" >&2
        echo "  actual:   ${ACTUAL_SHA}" >&2
        echo "  Refresh native/env/ollama-install.sha256 after reviewing upstream," >&2
        echo "  or set MARVINOS_OLLAMA_INSTALL_INSECURE=1 to bypass (break-glass)." >&2
        if [ "${MARVINOS_OLLAMA_INSTALL_INSECURE:-0}" != "1" ]; then
          exit 1
        fi
        echo "WARNING: proceeding with mismatched script (INSECURE override)" >&2
      fi
      chmod 0700 "${OLLAMA_SCRIPT}"
      sh "${OLLAMA_SCRIPT}"
      trap - EXIT
      cleanup_ollama_script
    fi
    if ! _ollama_runtime_ok; then
      echo "ERROR: Ollama install finished without /usr/local/lib/ollama/llama-server" >&2
      echo "  Embeddings and chat will 500 until the full runtime is installed." >&2
      exit 1
    fi
  fi
fi

# System user for unprivileged services
if ! id marvinos >/dev/null 2>&1; then
  useradd --system --home "${DATA_ROOT}" --shell /usr/sbin/nologin marvinos
fi
usermod -aG ollama marvinos 2>/dev/null || true
chown -R marvinos:marvinos "${DATA_ROOT}/qdrant" "${DATA_ROOT}/whisper" 2>/dev/null || true
# Config/logs/prompts stay in the data root (desktop apps write the config as the user).
mkdir -p "${DATA_ROOT}/indexer"
chown -R root:marvinos "${DATA_ROOT}/indexer"
chmod 775 "${DATA_ROOT}/indexer" || true
# Config is private to root/marvinos; the desktop user who installed MarvinOS gets an ACL
# (no group membership, so they still cannot read the databases under /var/lib).
mkdir -p "${DATA_ROOT}/indexer/config" "${DATA_ROOT}/indexer/logs"
chown root:marvinos "${DATA_ROOT}/indexer/config"
find "${DATA_ROOT}/indexer/config" -type d -exec chmod 2770 {} +
find "${DATA_ROOT}/indexer/config" -type f -exec chmod 0660 {} +
# Desktop users who may hold the local API token / connect to file-api.sock.
# Always include SUDO_USER; also MARVINOS_DESKTOP_USERS=alice,bob (comma-separated).
# Unattended ISO firstboot runs as root with no SUDO_USER — also enroll interactive
# login accounts (UID >= 1000, real shell, home under /home) so Chat/Files work.
_DESKTOP_USERS=()
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  _DESKTOP_USERS+=("${SUDO_USER}")
fi
if [ -n "${MARVINOS_DESKTOP_USERS:-}" ]; then
  IFS=',' read -r -a _extra_users <<<"${MARVINOS_DESKTOP_USERS}"
  for _u in "${_extra_users[@]}"; do
    _u="$(echo "${_u}" | tr -d '[:space:]')"
    [ -n "${_u}" ] || continue
    _DESKTOP_USERS+=("${_u}")
  done
fi
if [ "${#_DESKTOP_USERS[@]}" -eq 0 ]; then
  while IFS=: read -r _name _pw _uid _gid _gecos _home _shell; do
    case "${_uid}" in ''|*[!0-9]*) continue ;; esac
    [ "${_uid}" -ge 1000 ] || continue
    [ "${_uid}" -lt 65534 ] || continue
    case "${_shell}" in
      */nologin|*/false|'' ) continue ;;
    esac
    case "${_home}" in
      /home/*) ;;
      *) continue ;;
    esac
    _DESKTOP_USERS+=("${_name}")
  done </etc/passwd
fi
# de-dupe
_DESKTOP_UNIQUE=()
for _u in "${_DESKTOP_USERS[@]+"${_DESKTOP_USERS[@]}"}"; do
  _seen=0
  for _e in "${_DESKTOP_UNIQUE[@]+"${_DESKTOP_UNIQUE[@]}"}"; do
    [ "${_e}" = "${_u}" ] && _seen=1 && break
  done
  [ "${_seen}" = 0 ] && _DESKTOP_UNIQUE+=("${_u}")
done
_DESKTOP_USERS=("${_DESKTOP_UNIQUE[@]+"${_DESKTOP_UNIQUE[@]}"}")

if command -v setfacl >/dev/null 2>&1; then
  for _u in "${_DESKTOP_USERS[@]+"${_DESKTOP_USERS[@]}"}"; do
    if id "${_u}" >/dev/null 2>&1; then
      setfacl -R -m "u:${_u}:rwX" "${DATA_ROOT}/indexer/config" || true
      setfacl -R -d -m "u:${_u}:rwX" "${DATA_ROOT}/indexer/config" || true
      setfacl -R -m "u:${_u}:rX" "${DATA_ROOT}/indexer/logs" || true
      # Token + sock ACLs (same as marvinos-peer allow-desktop-user).
      if [ -f /etc/marvinos/local-api.token ]; then
        setfacl -m "u:${_u}:r" /etc/marvinos/local-api.token || true
      fi
      if [ -S /run/marvinos/file-api.sock ]; then
        setfacl -m "u:${_u}:rwX" /run/marvinos || true
        setfacl -m "u:${_u}:rw" /run/marvinos/file-api.sock || true
      fi
      _uid="$(id -u "${_u}" 2>/dev/null || true)"
      if [ -n "${_uid}" ]; then
        setfacl -R -m "u:${_uid}:rwX" "${DATA_ROOT}/indexer/config" || true
        setfacl -R -d -m "u:${_uid}:rwX" "${DATA_ROOT}/indexer/config" || true
        if [ -f /etc/marvinos/local-api.token ]; then
          setfacl -m "u:${_uid}:r" /etc/marvinos/local-api.token || true
        fi
        if [ -S /run/marvinos/file-api.sock ]; then
          setfacl -m "u:${_uid}:rwX" /run/marvinos || true
          setfacl -m "u:${_uid}:rw" /run/marvinos/file-api.sock || true
        fi
      fi
      # gpasswd can add NSS/directory users to the local marvinos group.
      gpasswd -a "${_u}" marvinos >/dev/null 2>&1 || usermod -aG marvinos "${_u}" 2>/dev/null || true
    fi
  done
fi
# Remember setup user so revoke-desktop-user refuses to drop them without --force.
_SETUP_USER=""
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  _SETUP_USER="${SUDO_USER}"
elif [ "${#_DESKTOP_USERS[@]}" -gt 0 ]; then
  _SETUP_USER="${_DESKTOP_USERS[0]}"
fi
if [ -n "${_SETUP_USER}" ]; then
  mkdir -p /etc/marvinos
  printf '%s\n' "${_SETUP_USER}" >/etc/marvinos/setup-user
  chmod 644 /etc/marvinos/setup-user
fi
# Databases: root:marvinos 0750 under /var/lib (never inside a user's home).
# migrate-db-to-varlib.sh then grants user marvinos a write ACL for the gateway.
install -d -o root -g marvinos -m 0750 "${DB_DIR}"

# Qdrant API key: reuse secrets store / legacy env if present (never rotate on re-setup)
mkdir -p /etc/marvinos/secrets
chown root:marvinos /etc/marvinos/secrets
chmod 750 /etc/marvinos/secrets
QKEY=""
if [ -f /etc/marvinos/secrets/qdrant.api-key ]; then
  QKEY="$(tr -d ' \t\r\n' </etc/marvinos/secrets/qdrant.api-key || true)"
fi
if [ -z "${QKEY}" ] && [ -f /etc/marvinos/system.env ]; then
  QKEY="$(grep -E '^QDRANT_API_KEY=' /etc/marvinos/system.env | head -1 | cut -d= -f2- || true)"
fi
if [ -z "${QKEY}" ] && [ -f "${DATA_ROOT}/.env" ]; then
  QKEY="$(grep -E '^QDRANT_API_KEY=' "${DATA_ROOT}/.env" | head -1 | cut -d= -f2- || true)"
fi
if [ -z "${QKEY}" ] && [ -f "${SRC_DATA}/.env" ]; then
  QKEY="$(grep -E '^QDRANT_API_KEY=' "${SRC_DATA}/.env" | head -1 | cut -d= -f2- || true)"
fi
if [ -z "${QKEY}" ]; then
  QKEY="$(openssl rand -hex 32)"
fi
umask 077
printf '%s\n' "${QKEY}" >/etc/marvinos/secrets/qdrant.api-key
chown root:marvinos /etc/marvinos/secrets/qdrant.api-key
chmod 640 /etc/marvinos/secrets/qdrant.api-key

# Whisper device: caller may export MARVINOS_WHISPER_DEVICE; else detect / force.
WHISPER_DEVICE="${MARVINOS_WHISPER_DEVICE:-}"
if [ -z "${WHISPER_DEVICE}" ]; then
  case "${MARVINOS_FORCE_DEVICE:-}" in
    cpu|CPU) WHISPER_DEVICE=cpu ;;
    gpu|GPU) WHISPER_DEVICE=cuda ;;
    *)
      if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1 \
        && { [ -e /dev/nvidia0 ] || [ -e /dev/nvidiactl ]; }; then
        WHISPER_DEVICE=cuda
      else
        WHISPER_DEVICE=cpu
      fi
      ;;
  esac
fi

# Render system.env (no inline Qdrant/local-API secrets — FILE refs only)
sed \
  -e "s|__STACK_ROOT__|${STACK_ROOT}|g" \
  -e "s|__DATA_ROOT__|${DATA_ROOT}|g" \
  -e "s|__DB_DIR__|${DB_DIR}|g" \
  -e "s|^MARVINOS_WHISPER_DEVICE=.*|MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}|" \
  "${STACK_ROOT}/native/env/system.env.template" > /etc/marvinos/system.env
# Drop any leftover inline secrets from older installs / template drift.
sed -i \
  -e '/^QDRANT_API_KEY=/d' \
  -e '/^QDRANT__SERVICE__API_KEY=/d' \
  -e '/^MARVINOS_LOCAL_API_TOKEN=/d' \
  /etc/marvinos/system.env
if ! grep -q '^QDRANT_API_KEY_FILE=' /etc/marvinos/system.env; then
  echo "QDRANT_API_KEY_FILE=/etc/marvinos/secrets/qdrant.api-key" >>/etc/marvinos/system.env
fi
if ! grep -q '^MARVINOS_LOCAL_API_TOKEN_FILE=' /etc/marvinos/system.env; then
  echo "MARVINOS_LOCAL_API_TOKEN_FILE=/etc/marvinos/local-api.token" >>/etc/marvinos/system.env
fi
if ! grep -q '^MARVINOS_FILE_API_SOCK=' /etc/marvinos/system.env; then
  echo "MARVINOS_FILE_API_SOCK=/run/marvinos/file-api.sock" >>/etc/marvinos/system.env
fi
if ! grep -q '^FILE_API_URL=' /etc/marvinos/system.env; then
  echo "FILE_API_URL=http://localhost" >>/etc/marvinos/system.env
fi
# Drop legacy TCP file-api URL after UDS migration.
sed -i 's|^FILE_API_URL=http://127.0.0.1:8090|FILE_API_URL=http://localhost|' /etc/marvinos/system.env || true
chown root:marvinos /etc/marvinos/system.env
chmod 640 /etc/marvinos/system.env

# Host-local API token: required by file_api for every non-public loopback call.
# Desktop apps read the copy under indexer/config (ACL'd to the installing user).
# Never append MARVINOS_LOCAL_API_TOKEN= to system.env — file only.
LOCAL_API_TOKEN=""
if [ -f /etc/marvinos/local-api.token ]; then
  LOCAL_API_TOKEN="$(tr -d ' \t\r\n' </etc/marvinos/local-api.token || true)"
fi
if [ -z "${LOCAL_API_TOKEN}" ]; then
  LOCAL_API_TOKEN="$(openssl rand -base64 32 | tr -d '=+/' | head -c 43)"
fi
umask 077
printf '%s\n' "${LOCAL_API_TOKEN}" >/etc/marvinos/local-api.token
chown root:marvinos /etc/marvinos/local-api.token
chmod 640 /etc/marvinos/local-api.token
printf '%s\n' "${LOCAL_API_TOKEN}" >"${DATA_ROOT}/indexer/config/local-api.token"
chown root:marvinos "${DATA_ROOT}/indexer/config/local-api.token"
chmod 640 "${DATA_ROOT}/indexer/config/local-api.token"
if command -v setfacl >/dev/null 2>&1; then
  for _u in "${_DESKTOP_USERS[@]+"${_DESKTOP_USERS[@]}"}"; do
    if id "${_u}" >/dev/null 2>&1; then
      setfacl -m "u:${_u}:r" /etc/marvinos/local-api.token || true
      setfacl -m "u:${_u}:r" "${DATA_ROOT}/indexer/config/local-api.token" || true
      _uid="$(id -u "${_u}" 2>/dev/null || true)"
      if [ -n "${_uid}" ]; then
        setfacl -m "u:${_uid}:r" /etc/marvinos/local-api.token || true
        setfacl -m "u:${_uid}:r" "${DATA_ROOT}/indexer/config/local-api.token" || true
      fi
    fi
  done
fi

# Also refresh native.env used by run-*.sh (quoted paths; secrets via FILE refs)
cat > "${STACK_ROOT}/native/env/native.env" <<EOF
INDEXER_DATA_DIR="${DB_DIR}"
PROMPTS_DIR="${DATA_ROOT}/indexer/prompts"
INDEXER_CONFIG_DIR="${DATA_ROOT}/indexer/config"
INDEXER_LOGS_DIR="${DATA_ROOT}/indexer/logs"
FSI_DB_PATH="${DB_DIR}/fsi.db"
HOST_HOME=/home
HOST_HOME_MOUNT=/home
SCAN_ROOTS=/home
OLLAMA_BASE_URL=http://127.0.0.1:11434
QDRANT_URI=http://127.0.0.1:6333
QDRANT_API_KEY_FILE=/etc/marvinos/secrets/qdrant.api-key
MARVINOS_LOCAL_API_TOKEN_FILE=/etc/marvinos/local-api.token
MARVINOS_FILE_API_SOCK=/run/marvinos/file-api.sock
FILE_API_URL=http://localhost
RANKER_URL=http://127.0.0.1:8091
CONTEXT_BUILDER_URL=http://127.0.0.1:8092
DESKTOP_AGENT_URL=http://127.0.0.1:8765
VISION_ENABLED=true
RAG_ENABLED=true
MARVINOS_ENFORCE_USER_ACCESS=true
MARVINOS_PIPER_MODEL="${DATA_ROOT}/openedai-speech/en_US-libritts-high.onnx"
MARVINOS_WHISPER_MODEL=small
MARVINOS_WHISPER_MODEL_PATH="${DATA_ROOT}/whisper/models--Systran--faster-whisper-small"
MARVINOS_VISION_MODEL_DIR="${DATA_ROOT}/models/vision"
EOF
chown root:marvinos "${STACK_ROOT}/native/env/native.env"
chmod 640 "${STACK_ROOT}/native/env/native.env"

# Move any databases still sitting in the data root (e.g. under /home) to ${DB_DIR}.
# Existing installs upgrade in place; the installer restarts the services afterwards.
MARVINOS_DB_DIR="${DB_DIR}" MARVINOS_DATA_ROOT="${DATA_ROOT}" MARVINOS_STACK_ROOT="${STACK_ROOT}" \
  MARVINOS_DB_MIGRATE_RESTART=0 \
  bash "${STACK_ROOT}/native/bin/migrate-db-to-varlib.sh"

# Point run scripts at /etc env first
for s in run-tts.sh run-file-api.sh run-ranker.sh run-context-builder.sh; do
  :
done

# Bootstrap venv + deps (prefer ISO offline pip-wheels when present)
echo "==> Bootstrap Python venv"
sudo -u marvinos bash -lc "true" 2>/dev/null || true
# venv as root so indexer (root) and marvinos can both execute it
bash "${STACK_ROOT}/native/bin/bootstrap-venv.sh"
PIP_BIN="${STACK_ROOT}/native/.venv/bin/pip"
marvinos_pip_install "${PIP_BIN}" -q -r "${STACK_ROOT}/services/indexer/requirements.txt"
marvinos_pip_install "${PIP_BIN}" -q -r "${STACK_ROOT}/services/rag_indexer/requirements.txt"
marvinos_pip_install "${PIP_BIN}" -q -r "${STACK_ROOT}/services/vision_indexer/requirements.txt"
if [ "${INSTALL_MODE}" = "full" ]; then
  marvinos_pip_install "${PIP_BIN}" -q "faster-whisper>=1.0.0"
  if [ "${WHISPER_DEVICE}" = "cuda" ]; then
    # ctranslate2 4.x is built for CUDA 12 + cuDNN 9. Ship those runtime libraries in the
    # venv so Whisper does not depend on a system CUDA toolkit. The cu12 builds are also
    # the right choice for Maxwell/Pascal/Volta: CUDA 13 libraries dropped those GPUs.
    echo "==> Installing CUDA 12 runtime libraries for Whisper (cuBLAS + cuDNN 9)"
    marvinos_pip_install "${PIP_BIN}" -q nvidia-cublas-cu12 nvidia-cudnn-cu12 \
      || echo "WARNING: could not install CUDA 12 runtime wheels; Whisper will fall back to CPU" >&2
  fi
fi
chmod -R a+rX "${STACK_ROOT}/native/.venv"

# Plant Whisper model cache from offline bundle when present (skip HF download later).
_WHISPER_CACHE_NAME="models--Systran--faster-whisper-small"
_WHISPER_DEST="${DATA_ROOT}/whisper/${_WHISPER_CACHE_NAME}"
if [ "${INSTALL_MODE}" = "full" ] && [ ! -d "${_WHISPER_DEST}" ]; then
  _whisper_src="$(marvinos_offline_find \
    "whisper/${_WHISPER_CACHE_NAME}" \
    "whisper/models/${_WHISPER_CACHE_NAME}" \
    2>/dev/null || true)"
  if [ -n "${_whisper_src}" ] && [ -d "${_whisper_src}" ]; then
    echo "==> Planting Whisper model cache from offline (${_whisper_src})"
    mkdir -p "${DATA_ROOT}/whisper"
    rsync -a "${_whisper_src}/" "${_WHISPER_DEST}/" \
      || cp -a "${_whisper_src}/." "${_WHISPER_DEST}/"
    chown -R marvinos:marvinos "${DATA_ROOT}/whisper" 2>/dev/null || true
  fi
fi

# Qdrant binary: prefer offline plant, else download (full mode only)
QBIN="${STACK_ROOT}/native/bin/qdrant"
if [ "${INSTALL_MODE}" = "full" ] && [ ! -x "${QBIN}" ]; then
  _q_ok=0
  _q_bin="$(marvinos_offline_find qdrant/qdrant qdrant/bin/qdrant 2>/dev/null || true)"
  if [ -n "${_q_bin}" ] && [ -f "${_q_bin}" ]; then
    echo "==> Installing Qdrant from offline plant (${_q_bin})"
    install -m 0755 "${_q_bin}" "${QBIN}"
    _q_ok=1
  else
    _q_archive=""
    while IFS= read -r _root; do
      for _cand in \
        "${_root}/qdrant/"qdrant-*.tar.gz \
        "${_root}/qdrant/"*.tgz \
        "${_root}/qdrant/"*.tar.gz
      do
        [ -f "${_cand}" ] || continue
        _q_archive="${_cand}"
        break 2
      done
    done < <(marvinos_offline_roots)
    if [ -n "${_q_archive}" ]; then
      echo "==> Installing Qdrant from offline archive (${_q_archive})"
      tmp="$(mktemp -d)"
      if tar -xzf "${_q_archive}" -C "${tmp}" \
        && [ -f "${tmp}/qdrant" ]; then
        install -m 0755 "${tmp}/qdrant" "${QBIN}"
        _q_ok=1
      fi
      rm -rf "${tmp}"
    fi
  fi
  if [ "${_q_ok}" -ne 1 ]; then
    echo "==> Downloading Qdrant"
    tmp="$(mktemp -d)"
    ver="v1.13.4"
    curl -fsSL -o "${tmp}/qdrant.tgz" \
      "https://github.com/qdrant/qdrant/releases/download/${ver}/qdrant-x86_64-unknown-linux-musl.tar.gz" \
      || curl -fsSL -o "${tmp}/qdrant.tgz" \
      "https://github.com/qdrant/qdrant/releases/download/${ver}/qdrant-x86_64-unknown-linux-gnu.tar.gz"
    tar -xzf "${tmp}/qdrant.tgz" -C "${tmp}"
    install -m 0755 "${tmp}/qdrant" "${QBIN}"
    rm -rf "${tmp}"
  fi
fi

# Resolve advertise host: use reverse-DNS / FQDN / search-domain FQDN only if it resolves
# to this host's IP; else use the IP.
#
# CRITICAL (offline / no default route): `ip route get` returns exit 2 (ENETUNREACH).
# With `set -euo pipefail`, an unguarded `$(ip route get … | awk …)` aborts this script
# immediately after the Qdrant plant — no TLS certs, no `install-systemd complete`.
# Always tolerate route lookup failure.
_host_ip=""
_host_ip="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')" || true
if [ -z "${_host_ip}" ]; then
  _host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')" || true
fi
_hn="$(hostname -s 2>/dev/null || echo localhost)"
_fqdn="$(hostname -f 2>/dev/null || echo "${_hn}")"
_domain_fqdns=()
if [ -n "${_host_ip}" ] && [ -r /etc/resolv.conf ]; then
  while read -r _dom; do
    [ -n "${_dom}" ] || continue
    _cand="${_hn}.${_dom%.}"
    if getent hosts "${_cand}" 2>/dev/null | awk '{print $1}' | grep -qx "${_host_ip}"; then
      _domain_fqdns+=("${_cand}")
    fi
  done < <(awk '/^(domain|search)[[:space:]]/{for(i=2;i<=NF;i++) print $i}' /etc/resolv.conf 2>/dev/null || true)
fi

_adv_host="${_host_ip:-${_fqdn}}"
if [ -n "${_host_ip}" ]; then
  _ptr="$(getent hosts "${_host_ip}" 2>/dev/null | awk '{print $2; exit}' || true)"
  if [[ "${_ptr}" == *.* ]] && getent hosts "${_ptr}" 2>/dev/null | awk '{print $1}' | grep -qx "${_host_ip}"; then
    _adv_host="${_ptr}"
  elif [[ "${_fqdn}" == *.* ]] && getent hosts "${_fqdn}" 2>/dev/null | awk '{print $1}' | grep -qx "${_host_ip}"; then
    _adv_host="${_fqdn}"
  elif [ "${#_domain_fqdns[@]}" -gt 0 ]; then
    _adv_host="${_domain_fqdns[0]}"
  else
    _adv_host="${_host_ip}"
  fi
fi

_san="DNS:${_fqdn},DNS:${_hn},DNS:localhost,IP:127.0.0.1"
for _cand in "${_domain_fqdns[@]:-}"; do
  [ -n "${_cand}" ] || continue
  case ",${_san}," in
    *",DNS:${_cand},"*) ;;
    *) _san="${_san},DNS:${_cand}" ;;
  esac
done
if [ -n "${_host_ip}" ]; then
  _san="${_san},IP:${_host_ip}"
fi
if [ -n "${_adv_host}" ] && [ "${_adv_host}" != "${_host_ip}" ]; then
  case ",${_san}," in
    *",DNS:${_adv_host},"*) ;;
    *) _san="DNS:${_adv_host},${_san}" ;;
  esac
fi
if [ -n "${MARVINOS_TLS_EXTRA_SANS:-}" ]; then
  _san="${_san},${MARVINOS_TLS_EXTRA_SANS}"
fi

# Post-quantum TLS: ML-DSA-87 leaf certs + TLS 1.3 with hybrid ML-KEM groups
# (enforced via /etc/marvinos/openssl-pq.cnf → OPENSSL_CONF).
PQ_TLS_ALG="${MARVINOS_PQ_TLS_ALG:-mldsa87}"
install -d -m 0755 /etc/marvinos
# Peer/fleet bearer tokens live here (0600), not inline in peer.env / JSON.
install -d -m 0750 -o root -g marvinos /etc/marvinos/secrets 2>/dev/null \
  || install -d -m 0750 /etc/marvinos/secrets
if [ -f "${STACK_ROOT}/native/env/openssl-pq.cnf" ]; then
  install -m 0644 "${STACK_ROOT}/native/env/openssl-pq.cnf" /etc/marvinos/openssl-pq.cnf
fi
if ! openssl list -tls-groups -tls1_3 2>/dev/null | grep -qiE 'MLKEM|ML-KEM'; then
  if [ "${INSTALL_MODE}" = "full" ]; then
    if [ "${MARVINOS_TLS_ALLOW_CLASSICAL_KEX:-}" = "1" ]; then
      echo "WARNING: OpenSSL lacks ML-KEM; proceeding because MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1 (break-glass)." >&2
    else
      echo "ERROR: OpenSSL on this host does not advertise ML-KEM TLS groups." >&2
      echo "       Hybrid ML-KEM is required on full nodes (OpenSSL 3.5+ / Debian 13)." >&2
      echo "       Break-glass classical KEX: sudo MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1 marvinos-setup" >&2
      exit 1
    fi
  else
    echo "WARNING: OpenSSL on this host does not advertise ML-KEM TLS groups." >&2
    echo "         Thin clients may continue; pair to a provider with hybrid ML-KEM." >&2
  fi
fi
_cert_needs_regen() {
  local cert="$1" key="$2"
  [ -f "${cert}" ] && [ -f "${key}" ] || return 0
  # Reject/replace any classical (RSA, ECDSA, Ed25519) certificate.
  if ! openssl x509 -in "${cert}" -noout -text 2>/dev/null | grep -qE "Public Key Algorithm: (ML-DSA|SLH-DSA)"; then
    return 0
  fi
  if [ -n "${_host_ip}" ] && ! openssl x509 -in "${cert}" -noout -text 2>/dev/null | grep -q "IP Address:${_host_ip}"; then
    return 0
  fi
  if [ -n "${_adv_host}" ] && [ "${_adv_host}" != "${_host_ip}" ]; then
    if ! openssl x509 -in "${cert}" -noout -text 2>/dev/null | grep -q "DNS:${_adv_host}"; then
      return 0
    fi
  fi
  return 1
}

# Generate self-signed post-quantum TLS cert for Web Console (both full and thin modes)
# Keys are root:marvinos 0640 so User=marvinos services can load them (not world-readable).
mkdir -p /etc/marvinos/web-tls
if _cert_needs_regen /etc/marvinos/web-tls/cert.pem /etc/marvinos/web-tls/key.pem; then
  echo "==> Generating post-quantum Web Console TLS certificate (${PQ_TLS_ALG}, CN=${_adv_host})"
  rm -f /etc/marvinos/web-tls/cert.pem /etc/marvinos/web-tls/key.pem
  if ! openssl req -x509 -newkey "${PQ_TLS_ALG}" -nodes -days 3650 \
    -keyout /etc/marvinos/web-tls/key.pem \
    -out /etc/marvinos/web-tls/cert.pem \
    -subj "/CN=${_adv_host}" \
    -addext "subjectAltName=${_san}" \
    >/dev/null 2>&1; then
    echo "ERROR: failed to generate ${PQ_TLS_ALG} Web Console TLS certificate" >&2
    exit 1
  fi
fi
if [ ! -f /etc/marvinos/web-tls/cert.pem ] || [ ! -f /etc/marvinos/web-tls/key.pem ]; then
  echo "ERROR: Web Console TLS cert/key missing after generation (${PQ_TLS_ALG})" >&2
  exit 1
fi
if ! openssl x509 -in /etc/marvinos/web-tls/cert.pem -noout -text 2>/dev/null | grep -qE "Public Key Algorithm: (ML-DSA|SLH-DSA)"; then
  echo "ERROR: Web Console cert is not post-quantum (${PQ_TLS_ALG} required)" >&2
  exit 1
fi
# Directory must be group-traversable; openssl mkdir leaves 0700 root:root which
# blocks User=marvinos from loading key.pem (PQ TLS Permission denied crash loop).
chown root:marvinos /etc/marvinos/web-tls
chmod 750 /etc/marvinos/web-tls
chown root:marvinos /etc/marvinos/web-tls/key.pem /etc/marvinos/web-tls/cert.pem
chmod 640 /etc/marvinos/web-tls/key.pem
chmod 644 /etc/marvinos/web-tls/cert.pem

# Generate self-signed post-quantum TLS cert for Peer Gateway (full/provider mode)
if [ "${INSTALL_MODE}" = "full" ]; then
  mkdir -p /etc/marvinos/peer-tls
  if _cert_needs_regen /etc/marvinos/peer-tls/cert.pem /etc/marvinos/peer-tls/key.pem; then
    echo "==> Generating post-quantum Peer Gateway TLS certificate (${PQ_TLS_ALG}, CN=${_adv_host})"
    rm -f /etc/marvinos/peer-tls/cert.pem /etc/marvinos/peer-tls/key.pem
    if ! openssl req -x509 -newkey "${PQ_TLS_ALG}" -nodes -days 3650 \
      -keyout /etc/marvinos/peer-tls/key.pem \
      -out /etc/marvinos/peer-tls/cert.pem \
      -subj "/CN=${_adv_host}" \
      -addext "subjectAltName=${_san}" \
      >/dev/null 2>&1; then
      echo "ERROR: failed to generate ${PQ_TLS_ALG} Peer Gateway TLS certificate" >&2
      exit 1
    fi
  fi
  if [ ! -f /etc/marvinos/peer-tls/cert.pem ] || [ ! -f /etc/marvinos/peer-tls/key.pem ]; then
    echo "ERROR: Peer Gateway TLS cert/key missing after generation (${PQ_TLS_ALG})" >&2
    exit 1
  fi
  if ! openssl x509 -in /etc/marvinos/peer-tls/cert.pem -noout -text 2>/dev/null | grep -qE "Public Key Algorithm: (ML-DSA|SLH-DSA)"; then
    echo "ERROR: Peer Gateway cert is not post-quantum (${PQ_TLS_ALG} required)" >&2
    exit 1
  fi
  chown root:marvinos /etc/marvinos/peer-tls
  chmod 750 /etc/marvinos/peer-tls
  chown root:marvinos /etc/marvinos/peer-tls/key.pem /etc/marvinos/peer-tls/cert.pem
  chmod 640 /etc/marvinos/peer-tls/key.pem
  chmod 644 /etc/marvinos/peer-tls/cert.pem
fi

# Ensure marvinos can write peers/session state under /etc/marvinos and join shadow for PAM.
chown root:marvinos /etc/marvinos
chmod 775 /etc/marvinos
# peers.json / peer.env / fleet / links must be group-writable for User=marvinos gateway.
for _f in peers.json peer.env peer-links.json peer-ca.pem rag-concurrency.json web-session.key; do
  if [ -e "/etc/marvinos/${_f}" ]; then
    chown root:marvinos "/etc/marvinos/${_f}" 2>/dev/null || true
    chmod 660 "/etc/marvinos/${_f}" 2>/dev/null || true
  fi
done
if [ -d /etc/marvinos/fleet ]; then
  chown -R root:marvinos /etc/marvinos/fleet
  find /etc/marvinos/fleet -type d -exec chmod 2770 {} + 2>/dev/null || true
  find /etc/marvinos/fleet -type f -exec chmod 660 {} + 2>/dev/null || true
fi
# Existing secrets may still be 0600 from older installs — open to group marvinos.
if [ -d /etc/marvinos/secrets ]; then
  chown root:marvinos /etc/marvinos/secrets
  chmod 750 /etc/marvinos/secrets
  find /etc/marvinos/secrets -type f ! -name '.master.key' -exec chmod 640 {} + 2>/dev/null || true
fi
if getent group shadow >/dev/null 2>&1; then
  usermod -aG shadow marvinos 2>/dev/null || true
fi

# Runtime dirs outside /home (service users cannot traverse private homes)
mkdir -p /var/lib/marvinos/qdrant/storage /var/lib/marvinos/ollama/models
# Per-service ownership. The indexer databases keep root:marvinos 0750 (never chown them
# to the service user: the whole index must stay closed to every other account).
# User marvinos still needs a write ACL so the unprivileged gateway can serve replica sync.
chown marvinos:marvinos /var/lib/marvinos
chown -R marvinos:marvinos /var/lib/marvinos/qdrant
if [ -d "${DATA_ROOT}/ollama/models" ] && [ ! -d /var/lib/marvinos/ollama/models/blobs ]; then
  rsync -a "${DATA_ROOT}/ollama/models/" /var/lib/marvinos/ollama/models/ || true
fi
if id -u ollama >/dev/null 2>&1; then
  chown -R ollama:ollama /var/lib/marvinos/ollama
fi

# Qdrant config (key from secrets; file readable by marvinos group only).
# Thread budgets are sized from host CPU; tune-rag-performance.py re-applies
# after setup with the same formula and patches live collections.
QDRANT_CPUS="$(nproc 2>/dev/null || echo 4)"
QDRANT_SEARCH_THREADS=$(( QDRANT_CPUS / 2 ))
if [ "${QDRANT_SEARCH_THREADS}" -lt 2 ]; then QDRANT_SEARCH_THREADS=2; fi
if [ "${QDRANT_SEARCH_THREADS}" -gt 16 ]; then QDRANT_SEARCH_THREADS=16; fi
QDRANT_OPT_THREADS=$(( QDRANT_CPUS / 4 ))
if [ "${QDRANT_OPT_THREADS}" -lt 1 ]; then QDRANT_OPT_THREADS=1; fi
if [ "${QDRANT_OPT_THREADS}" -gt 8 ]; then QDRANT_OPT_THREADS=8; fi
cat > /etc/marvinos/qdrant.yaml <<EOF
log_level: INFO
storage:
  storage_path: /var/lib/marvinos/qdrant/storage
  performance:
    max_search_threads: ${QDRANT_SEARCH_THREADS}
    max_optimization_threads: ${QDRANT_OPT_THREADS}
service:
  host: 127.0.0.1
  http_port: 6333
  grpc_port: 6334
  api_key: ${QKEY}
EOF
chown root:marvinos /etc/marvinos/qdrant.yaml
chmod 640 /etc/marvinos/qdrant.yaml

# Ollama: models under /var/lib/marvinos (writable by ollama user)
mkdir -p /etc/systemd/system/ollama.service.d
cat > /etc/systemd/system/ollama.service.d/marvinos.conf <<EOF
[Service]
Environment=OLLAMA_HOST=127.0.0.1:11434
Environment=OLLAMA_MODELS=/var/lib/marvinos/ollama/models
Environment=HOME=/usr/share/ollama
# Prefer keeping interactive answer models resident; indexing uses short keep_alive.
# No OLLAMA_MAX_LOADED_MODELS: Ollama's scheduler checks free VRAM before each load
# and evicts idle models as needed.
# GPU-only inference is enforced in marvinos_common.ollama_client (num_gpu=999)
# so models fail hard instead of spilling layers into system RAM/CPU.
Environment=OLLAMA_KEEP_ALIVE=15m
EOF

# Raise inotify watch limits so recursive /home watching doesn't hit ENOSPC.
mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/99-marvinos-inotify.conf <<EOF
fs.inotify.max_user_watches = 1048576
fs.inotify.max_user_instances = 1024
EOF
sysctl -p /etc/sysctl.d/99-marvinos-inotify.conf >/dev/null 2>&1 || true

# Interactive login: auto-grant File API access for any local desktop user
# (covers accounts created after the initial setup).
# When STACK_ROOT is already /opt/marvinos, do not install onto itself (fails
# with "are the same file" and aborted second-reboot setup on the ISO).
if [ -x "${STACK_ROOT}/native/bin/grant-desktop-on-login.sh" ]; then
  if [ "$(realpath -m "${STACK_ROOT}")" != "/opt/marvinos" ]; then
    install -m 0755 "${STACK_ROOT}/native/bin/grant-desktop-on-login.sh" \
      /opt/marvinos/native/bin/grant-desktop-on-login.sh
  else
    chmod 0755 /opt/marvinos/native/bin/grant-desktop-on-login.sh || true
  fi
fi
if [ -f /usr/share/pam-configs/marvinos-desktop ] && command -v pam-auth-update >/dev/null 2>&1; then
  pam-auth-update --package --force marvinos-desktop >/dev/null 2>&1 || \
    pam-auth-update --package marvinos-desktop >/dev/null 2>&1 || true
fi

# Install units (includes marvinos-ollama-gpu@.service template)
# --remove-destination replaces any thin-mode mask symlink (-> /dev/null) instead of writing through it.
cp -a --remove-destination "${STACK_ROOT}/native/systemd/"*.service "${STACK_ROOT}/native/systemd/"*.target /etc/systemd/system/
if ls "${STACK_ROOT}/native/systemd/"*.timer >/dev/null 2>&1; then
  cp -a --remove-destination "${STACK_ROOT}/native/systemd/"*.timer /etc/systemd/system/
fi
chmod 0755 "${STACK_ROOT}/native/bin/run-snapshot.sh" 2>/dev/null || true
if [ "$(realpath -m "${STACK_ROOT}")" != "/opt/marvinos" ]; then
  install -m 0755 "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh" /opt/marvinos/native/bin/apply-ollama-gpus.sh
  install -m 0755 "${STACK_ROOT}/native/bin/bench-rag-parallel.py" /opt/marvinos/native/bin/bench-rag-parallel.py
  install -m 0755 "${STACK_ROOT}/native/bin/tune-rag-performance.py" /opt/marvinos/native/bin/tune-rag-performance.py
else
  chmod 0755 "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh"
  chmod 0755 "${STACK_ROOT}/native/bin/bench-rag-parallel.py"
  chmod 0755 "${STACK_ROOT}/native/bin/tune-rag-performance.py"
fi
# Fix ExecStart paths already use /opt/marvinos — ensure STACK_ROOT is /opt/marvinos
if [ "${STACK_ROOT}" != "/opt/marvinos" ]; then
  echo "WARNING: units expect /opt/marvinos; STACK_ROOT=${STACK_ROOT}" >&2
fi

systemctl daemon-reload
if [ "${INSTALL_MODE}" = "full" ]; then
  systemctl enable ollama.service marvinos.target marvinos-peer-gateway.service
  # Multi-GPU: pin CUDA devices + start extra Ollama workers when ≥2 cards are present.
  if command -v nvidia-smi >/dev/null 2>&1 && [ "$(nvidia-smi -L 2>/dev/null | wc -l)" -ge 1 ]; then
    echo "==> Applying local Ollama GPU workers"
    INDEXER_CONFIG_DIR="${DATA_ROOT}/indexer/config" \
      bash "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh" || true
  fi
fi
echo "==> install-systemd complete"
echo "    system.env: /etc/marvinos/system.env"
echo "    stack: ${STACK_ROOT}"
echo "    data: ${DATA_ROOT}"
