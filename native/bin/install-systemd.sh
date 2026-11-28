#!/usr/bin/env bash
# Install MarvinOS native backends as system systemd units.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
SRC_DATA="${MARVINOS_SRC_DATA:-}"
if [ -z "${SRC_DATA}" ]; then
  SRC_DATA="/home/john/john's playland/MarvinOS_Data"
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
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

# Data: prefer existing lab data dir via bind/symlink if /opt empty
if [ ! -e "${DATA_ROOT}/indexer" ] && [ -d "${SRC_DATA}/indexer" ]; then
  echo "==> Linking data ${SRC_DATA} -> ${DATA_ROOT}"
  # Keep /opt/MarvinOS_Data as the canonical path; bind-mount style via symlink of contents
  rm -rf "${DATA_ROOT}"
  ln -s "${SRC_DATA}" "${DATA_ROOT}"
fi
mkdir -p "${DATA_ROOT}/indexer/"{prompts,config,logs} \
  "${DATA_ROOT}/qdrant/storage" \
  "${DATA_ROOT}/whisper" \
  "${DATA_ROOT}/ollama/models"

# Copy prompts from stack if missing
if [ -d "${STACK_ROOT}/prompts" ]; then
  rsync -a "${STACK_ROOT}/prompts/" "${DATA_ROOT}/indexer/prompts/"
fi

# Ensure Ollama is installed (native systemd unit + ollama system user)
if ! command -v ollama >/dev/null 2>&1 || ! id ollama >/dev/null 2>&1; then
  echo "==> Installing Ollama"
  curl -fsSL https://ollama.com/install.sh | sh
fi

# System user for unprivileged services
if ! id marvinos >/dev/null 2>&1; then
  useradd --system --home "${DATA_ROOT}" --shell /usr/sbin/nologin marvinos
fi
usermod -aG ollama marvinos 2>/dev/null || true
chown -R marvinos:marvinos "${DATA_ROOT}/qdrant" "${DATA_ROOT}/whisper" 2>/dev/null || true
# Indexer DB may be root-owned during reindex
mkdir -p "${DATA_ROOT}/indexer"
chown -R root:marvinos "${DATA_ROOT}/indexer"
chmod 775 "${DATA_ROOT}/indexer" || true

# Qdrant API key: reuse existing if present (never rotate on re-setup)
QKEY=""
if [ -f /etc/marvinos/system.env ]; then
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

# Render system.env
sed \
  -e "s|__STACK_ROOT__|${STACK_ROOT}|g" \
  -e "s|__DATA_ROOT__|${DATA_ROOT}|g" \
  -e "s|__QDRANT_API_KEY__|${QKEY}|g" \
  -e "s|^MARVINOS_WHISPER_DEVICE=.*|MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}|" \
  "${STACK_ROOT}/native/env/system.env.template" > /etc/marvinos/system.env
chown root:marvinos /etc/marvinos/system.env
chmod 640 /etc/marvinos/system.env

# Also refresh native.env used by run-*.sh (quoted paths)
cat > "${STACK_ROOT}/native/env/native.env" <<EOF
INDEXER_DATA_DIR="${DATA_ROOT}/indexer"
PROMPTS_DIR="${DATA_ROOT}/indexer/prompts"
INDEXER_CONFIG_DIR="${DATA_ROOT}/indexer/config"
INDEXER_LOGS_DIR="${DATA_ROOT}/indexer/logs"
FSI_DB_PATH="${DATA_ROOT}/indexer/fsi.db"
HOST_HOME=/home
HOST_HOME_MOUNT=/home
SCAN_ROOTS=/home
OLLAMA_BASE_URL=http://127.0.0.1:11434
QDRANT_URI=http://127.0.0.1:6333
QDRANT_API_KEY=${QKEY}
RANKER_URL=http://127.0.0.1:8091
CONTEXT_BUILDER_URL=http://127.0.0.1:8092
DESKTOP_AGENT_URL=http://127.0.0.1:8765
VISION_ENABLED=true
RAG_ENABLED=true
MARVINOS_ENFORCE_USER_ACCESS=true
MARVINOS_PIPER_MODEL="${DATA_ROOT}/openedai-speech/en_US-libritts_r-medium.onnx"
MARVINOS_WHISPER_MODEL=small
MARVINOS_WHISPER_MODEL_PATH="${DATA_ROOT}/whisper/models--Systran--faster-whisper-small"
EOF

# Point run scripts at /etc env first
for s in run-tts.sh run-file-api.sh run-ranker.sh run-context-builder.sh; do
  :
done

# Bootstrap venv + deps
echo "==> Bootstrap Python venv"
sudo -u marvinos bash -lc "true" 2>/dev/null || true
# venv as root so indexer (root) and marvinos can both execute it
bash "${STACK_ROOT}/native/bin/bootstrap-venv.sh"
"${STACK_ROOT}/native/.venv/bin/pip" install -q -r "${STACK_ROOT}/services/indexer/requirements.txt"
"${STACK_ROOT}/native/.venv/bin/pip" install -q -r "${STACK_ROOT}/services/rag_indexer/requirements.txt"
"${STACK_ROOT}/native/.venv/bin/pip" install -q -r "${STACK_ROOT}/services/vision_indexer/requirements.txt"
"${STACK_ROOT}/native/.venv/bin/pip" install -q "faster-whisper>=1.0.0"
chmod -R a+rX "${STACK_ROOT}/native/.venv"

# Download qdrant binary if missing
QBIN="${STACK_ROOT}/native/bin/qdrant"
if [ ! -x "${QBIN}" ]; then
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

# Runtime dirs outside /home (service users cannot traverse private homes)
mkdir -p /var/lib/marvinos/qdrant/storage /var/lib/marvinos/ollama/models
chown -R marvinos:marvinos /var/lib/marvinos
if [ -d "${DATA_ROOT}/ollama/models" ] && [ ! -d /var/lib/marvinos/ollama/models/blobs ]; then
  rsync -a "${DATA_ROOT}/ollama/models/" /var/lib/marvinos/ollama/models/ || true
fi
chown -R ollama:ollama /var/lib/marvinos/ollama

# Qdrant config
cat > /etc/marvinos/qdrant.yaml <<EOF
log_level: INFO
storage:
  storage_path: /var/lib/marvinos/qdrant/storage
service:
  host: 127.0.0.1
  http_port: 6333
  grpc_port: 6334
  api_key: ${QKEY}
EOF
chown marvinos:marvinos /etc/marvinos/qdrant.yaml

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
Environment=OLLAMA_KEEP_ALIVE=15m
EOF

# Install units (includes marvinos-ollama-gpu@.service template)
cp -a "${STACK_ROOT}/native/systemd/"*.service "${STACK_ROOT}/native/systemd/"*.target /etc/systemd/system/
if [ "$(realpath -m "${STACK_ROOT}")" != "/opt/marvinos" ]; then
  install -m 0755 "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh" /opt/marvinos/native/bin/apply-ollama-gpus.sh
else
  chmod 0755 "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh"
fi
# Fix ExecStart paths already use /opt/marvinos — ensure STACK_ROOT is /opt/marvinos
if [ "${STACK_ROOT}" != "/opt/marvinos" ]; then
  echo "WARNING: units expect /opt/marvinos; STACK_ROOT=${STACK_ROOT}" >&2
fi

systemctl daemon-reload
systemctl enable ollama.service marvinos.target
# Multi-GPU: pin CUDA devices + start extra Ollama workers when ≥2 cards are present.
if command -v nvidia-smi >/dev/null 2>&1 && [ "$(nvidia-smi -L 2>/dev/null | wc -l)" -ge 1 ]; then
  echo "==> Applying local Ollama GPU workers"
  INDEXER_CONFIG_DIR="${DATA_ROOT}/indexer/config" \
    bash "${STACK_ROOT}/native/bin/apply-ollama-gpus.sh" || true
fi
echo "==> install-systemd complete"
echo "    system.env: /etc/marvinos/system.env"
echo "    stack: ${STACK_ROOT}"
echo "    data: ${DATA_ROOT}"
