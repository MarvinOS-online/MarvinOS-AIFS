#!/usr/bin/env bash
# Native MarvinOS setup entrypoint (no Docker compose bring-up).
# Used by /usr/bin/marvinos-setup after packaging.
set -euo pipefail

STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# Prefer the packaged tree when present.
if [ -d "${STACK_ROOT}/native/bin" ]; then
  ROOT="${STACK_ROOT}"
fi

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

detect_host_gpu() {
  case "${MARVINOS_FORCE_DEVICE:-}" in
    cpu|CPU) return 1 ;;
    gpu|GPU) return 0 ;;
  esac
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    return 1
  fi
  if ! nvidia-smi -L >/dev/null 2>&1; then
    return 1
  fi
  if [ -e /dev/nvidia0 ] || [ -e /dev/nvidiactl ]; then
    return 0
  fi
  return 1
}

has_nvidia_pci() {
  if command -v lspci >/dev/null 2>&1; then
    lspci -nn 2>/dev/null | grep -qiE 'VGA compatible controller.*NVIDIA|3D controller.*NVIDIA' && return 0
  fi
  grep -qi '^0x10de$' /sys/bus/pci/devices/*/vendor 2>/dev/null && return 0
  return 1
}

prompt_nvidia_cuda_setup() {
  echo "An NVIDIA GPU was detected on this system, but the proprietary NVIDIA/CUDA"
  echo "driver is not currently active (for example, the open-source 'nouveau' driver"
  echo "may still be loaded, or NVIDIA drivers/CUDA are not installed yet)."
  echo ""
  echo "To use GPU acceleration for Whisper and Ollama, MarvinOS can:"
  echo "  1. Blacklist the 'nouveau' driver (/etc/modprobe.d/marvinos-blacklist-nouveau.conf)"
  echo "  2. Install NVIDIA/CUDA driver packages (if missing) and rebuild initramfs"
  echo "  3. Pause so you can reboot into the NVIDIA driver and re-run 'sudo marvinos-setup'"
  echo ""

  local reply=""
  if [ "${MARVINOS_ASSUME_YES:-}" = "1" ]; then
    reply="y"
  elif [ -t 0 ]; then
    read -r -p "Would you like MarvinOS to blacklist nouveau and set up CUDA now? [y/N] " reply
  else
    echo "Non-interactive shell detected; cannot prompt for driver/CUDA changes." >&2
    echo "Re-run interactively, set MARVINOS_ASSUME_YES=1, or force CPU mode with:" >&2
    echo "  sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup" >&2
    exit 1
  fi

  case "${reply}" in
    y|Y|yes|YES)
      echo "==> Blacklisting nouveau driver"
      cat > /etc/modprobe.d/marvinos-blacklist-nouveau.conf <<'EOF'
blacklist nouveau
options nouveau modeset=0
EOF
      if ! command -v nvidia-smi >/dev/null 2>&1; then
        echo "==> Installing NVIDIA driver packages"
        apt-get update
        DEBIAN_FRONTEND=noninteractive apt-get install -y nvidia-driver firmware-misc-nonfree \
          || DEBIAN_FRONTEND=noninteractive apt-get install -y cuda-drivers \
          || {
            echo "Could not install NVIDIA driver packages automatically." >&2
            echo "Ensure Debian 'contrib non-free' or the NVIDIA CUDA repo is enabled, install the driver, reboot, and re-run 'sudo marvinos-setup'." >&2
            exit 1
          }
      fi
      if command -v update-initramfs >/dev/null 2>&1; then
        echo "==> Updating initramfs"
        update-initramfs -u
      fi
      echo ""
      echo "NVIDIA/CUDA driver setup is prepared."
      echo "Please reboot this machine now, then re-run:"
      echo "  sudo marvinos-setup"
      exit 0
      ;;
    *)
      echo "Installation aborted at user request."
      echo "If you want to install in CPU-only mode instead, run:"
      echo "  sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup"
      exit 1
      ;;
  esac
}

if detect_host_gpu; then
  WHISPER_DEVICE=cuda
  DEVICE_LABEL="NVIDIA GPU (Whisper CUDA; Ollama uses host GPU)"
else
  case "${MARVINOS_FORCE_DEVICE:-}" in
    cpu|CPU) ;;
    *)
      if has_nvidia_pci; then
        prompt_nvidia_cuda_setup
      fi
      ;;
  esac
  WHISPER_DEVICE=cpu
  DEVICE_LABEL="CPU only (Whisper CPU; Ollama CPU/Vulkan as available)"
fi
export MARVINOS_WHISPER_DEVICE="${WHISPER_DEVICE}"

echo "=== MarvinOS native setup ==="
echo "Stack:  ${ROOT}"
echo "Data:   ${DATA_ROOT}"
echo "Device: ${DEVICE_LABEL}"
echo ""

# One-time migration: stop orphaned local-stack containers from older installs
# so they cannot steal ports / GPU. Local Docker bring-up is no longer supported.
if command -v docker >/dev/null 2>&1; then
  echo "==> Stopping leftover local-stack containers (if any)"
  docker ps -q --filter name=marvinos --filter name=ollama --filter name=whisper \
    --filter name=stable --filter name=openedai --filter name=qdrant \
    --filter name=ingress --filter name=searxng 2>/dev/null \
    | xargs -r docker stop >/dev/null 2>&1 || true
fi

echo "==> Installing / refreshing systemd units"
MARVINOS_STACK_ROOT="${ROOT}" \
MARVINOS_DATA_ROOT="${DATA_ROOT}" \
MARVINOS_WHISPER_DEVICE="${WHISPER_DEVICE}" \
  bash "${ROOT}/native/bin/install-systemd.sh"

# Ensure whisper device matches this run even when system.env already existed.
if [ -f /etc/marvinos/system.env ]; then
  if grep -q '^MARVINOS_WHISPER_DEVICE=' /etc/marvinos/system.env; then
    sed -i "s|^MARVINOS_WHISPER_DEVICE=.*|MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}|" /etc/marvinos/system.env
  else
    echo "MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}" >> /etc/marvinos/system.env
  fi
fi

echo "==> Enabling and starting native services"
systemctl daemon-reload
systemctl enable ollama.service marvinos.target >/dev/null
# apply-ollama-gpus (from install-systemd) already restarts primary + extras when GPUs exist.
systemctl restart ollama.service || systemctl start ollama.service

# Pull required Ollama models from the canonical list
MODELS_FILE="${ROOT}/native/env/ollama-models.txt"
if [ -f "${MODELS_FILE}" ] && command -v ollama >/dev/null 2>&1; then
  echo "==> Waiting for Ollama API to be ready"
  for _ in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done
  echo "==> Ensuring required Ollama models from ${MODELS_FILE}"
  while IFS= read -r model || [ -n "${model}" ]; do
    model="$(echo "${model}" | sed 's/#.*//' | xargs)"
    [ -z "${model}" ] && continue
    echo "    -> ollama pull ${model}"
    OLLAMA_HOST=127.0.0.1:11434 ollama pull "${model}"
  done < "${MODELS_FILE}"
fi

systemctl start marvinos.target
systemctl restart marvinos-whisper.service marvinos-file-api.service marvinos-ranker.service marvinos-context-builder.service marvinos-tts.service marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service || true

sleep 2
echo ""
echo "MarvinOS native stack is up (${DEVICE_LABEL})."
echo "  File API:  http://127.0.0.1:8090/health"
echo "  Whisper:   http://127.0.0.1:9000"
echo "  TTS:       http://127.0.0.1:8000/health"
echo "  Ollama:    http://127.0.0.1:11434 (primary GPU)"
if systemctl is-active --quiet 'marvinos-ollama-gpu@11435.service' 2>/dev/null; then
  echo "  Ollama:    http://127.0.0.1:11435 (extra GPU)"
fi
echo "  Qdrant:    http://127.0.0.1:6333"
echo ""
echo "Desktop apps: marvinos-chat, marvinos-files (Preferences → API mode = native)"
echo "Multi-GPU:    Files → Connection… → check local GPUs, then Save"
echo "Force CPU:    sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup"
echo "Force GPU:    sudo MARVINOS_FORCE_DEVICE=gpu marvinos-setup"
