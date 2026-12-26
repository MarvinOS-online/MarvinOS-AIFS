#!/usr/bin/env bash
# Native MarvinOS setup entrypoint (no Docker compose bring-up).
# Used by /usr/bin/marvinos-setup after packaging.
#
# Non-interactive / accept-all prompts:
#   sudo marvinos-setup -y
#   sudo marvinos-setup --yes
#   sudo MARVINOS_ASSUME_YES=1 marvinos-setup
# (-y also approves NVIDIA driver downgrades; equivalent env:
#  MARVINOS_ASSUME_YES=1 MARVINOS_ALLOW_DRIVER_DOWNGRADE=1)
#
# Reboot when finished (also after an NVIDIA driver change that requires one):
#   sudo marvinos-setup -y -r
#   sudo marvinos-setup --yes --reboot
#   sudo MARVINOS_REBOOT_WHEN_DONE=1 marvinos-setup -y
#
# Cron / first-boot note: use absolute path and a sane PATH, e.g.
#   @reboot root sleep 60; /usr/bin/marvinos-setup -y -r >>/var/log/marvinos-setup.log 2>&1
# If the NVIDIA driver is installed/replaced, setup stops early and reboots (-r);
# schedule setup to run again on the next boot until it completes without a driver change.
set -euo pipefail

# Cron and minimal sudo PATH often omit sbin; systemctl/dkms live there.
for _p in /usr/local/sbin /usr/sbin /sbin /usr/local/bin /usr/bin /bin; do
  case ":${PATH}:" in
    *":${_p}:"*) ;;
    *) [ -d "${_p}" ] && PATH="${PATH}:${_p}" ;;
  esac
done
export PATH

STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# Prefer the packaged tree when present.
if [ -d "${STACK_ROOT}/native/bin" ]; then
  ROOT="${STACK_ROOT}"
fi
# shellcheck source=offline-bundle-paths.sh
if [ -f "${ROOT}/native/bin/offline-bundle-paths.sh" ]; then
  # shellcheck disable=SC1091
  source "${ROOT}/native/bin/offline-bundle-paths.sh"
fi

MARVINOS_REBOOT_WHEN_DONE="${MARVINOS_REBOOT_WHEN_DONE:-0}"

for arg in "$@"; do
  case "${arg}" in
    -y|--yes|--assume-yes)
      export MARVINOS_ASSUME_YES=1
      export MARVINOS_ALLOW_DRIVER_DOWNGRADE=1
      ;;
    -r|--reboot)
      MARVINOS_REBOOT_WHEN_DONE=1
      ;;
    -h|--help)
      sed -n '2,22p' "$0" | sed 's/^# \?//'
      exit 0
      ;;
  esac
done
export MARVINOS_REBOOT_WHEN_DONE

maybe_reboot() {
  local reason="${1:-setup finished}"
  if [ "${MARVINOS_REBOOT_WHEN_DONE}" != "1" ]; then
    return 0
  fi
  echo ""
  echo "Rebooting now (${reason}; requested via -r / --reboot / MARVINOS_REBOOT_WHEN_DONE=1)."
  sync
  # Prefer systemd; fall back if somehow unavailable.
  if command -v systemctl >/dev/null 2>&1; then
    systemctl reboot || /sbin/reboot || reboot
  else
    /sbin/reboot || reboot
  fi
}

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

# LUKS check is advisory during setup. Never abort marvinos-setup for missing
# LUKS — offline ISO / first-boot must continue (warning only). Opt-in hard fail:
#   MARVINOS_LUKS_STRICT=1 sudo marvinos-setup
LUKS_UNENCRYPTED=0
if [ -f "${ROOT}/native/bin/check-luks.sh" ]; then
  if [ "${MARVINOS_LUKS_STRICT:-0}" = "1" ]; then
    if ! bash "${ROOT}/native/bin/check-luks.sh" --strict; then
      LUKS_UNENCRYPTED=1
      echo "ERROR: MARVINOS_LUKS_STRICT=1 and LUKS was not detected — refusing setup." >&2
      exit 2
    fi
  else
    # Soft path: --detect exits 1 if unencrypted (sets flag); never --strict (exit 2).
    if ! bash "${ROOT}/native/bin/check-luks.sh" --detect; then
      LUKS_UNENCRYPTED=1
    fi
  fi
  export MARVINOS_LUKS_CHECKED=1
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

# Packages the setup/install scripts call at runtime. The .deb declares them as
# dependencies; this also repairs hosts where the package was force-installed
# (`dpkg -i` does not resolve dependencies - use `apt install ./marvinos-desktop_*.deb`).
ensure_runtime_prereqs() {
  command -v apt-get >/dev/null 2>&1 || return 0
  local missing=()
  need_cmd() { command -v "$1" >/dev/null 2>&1 || missing+=("$2"); }
  need_cmd curl curl
  need_cmd openssl openssl
  need_cmd zstd zstd
  need_cmd lspci pciutils
  need_cmd mokutil mokutil
  need_cmd ip iproute2
  need_cmd ss iproute2
  need_cmd sudo sudo
  need_cmd ffmpeg ffmpeg
  need_cmd rsync rsync
  need_cmd fuser psmisc
  need_cmd python3 python3
  # Used by indexer/extractors (.doc) and vision EXIF/XMP writeback.
  need_cmd antiword antiword
  need_cmd exiftool libimage-exiftool-perl
  need_cmd btrfs btrfs-progs
  need_cmd zstd zstd
  [ -e /etc/ssl/certs/ca-certificates.crt ] || missing+=(ca-certificates)
  python3 -c 'import ensurepip, venv' >/dev/null 2>&1 || missing+=(python3-venv)
  if [ "${#missing[@]}" -eq 0 ]; then
    return 0
  fi
  echo "==> Installing missing runtime prerequisites: ${missing[*]}"
  if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
    marvinos_apt_update_soft
  else
    apt-get update -qq >/dev/null 2>&1 || true
  fi
  DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}" \
    || { echo "Could not install prerequisites: ${missing[*]} (offline ISO should preseed these)" >&2; exit 1; }
}

# Make sure the NVIDIA driver (hence usable CUDA level) matches every GPU architecture
# present: upgrades are automatic, downgrades and first-time installs need confirmation.
run_driver_check() {
  case "${MARVINOS_FORCE_DEVICE:-}" in cpu|CPU) return 0 ;; esac
  has_nvidia_pci || return 0
  local rc=0
  bash "${ROOT}/native/bin/ensure-nvidia-driver.sh" || rc=$?
  case "${rc}" in
    0) return 0 ;;
    10)
      # Stable contract for unattended wrappers (ISO marvinos-auto-setup, cron):
      # exit 10 = driver changed, reboot required, then re-run setup. Do not
      # collapse this to 0 — nvidia-smi can look OK before reboot and callers
      # that only check "PCI && !nvidia_ok" will miss the reboot.
      echo ""
      echo "The NVIDIA driver was changed. Setup cannot finish until after a reboot."
      echo "MARVINOS_REBOOT_REQUIRED=1"
      echo "To undo the driver change instead: sudo marvinos-restore-nvidia-driver"
      if [ "${MARVINOS_REBOOT_WHEN_DONE}" = "1" ]; then
        echo "Re-run the same setup command after reboot (e.g. keep your @reboot cron until setup completes)."
        maybe_reboot "NVIDIA driver changed"
        exit 10
      fi
      echo "Reboot this machine now, then re-run:"
      echo "  sudo marvinos-setup -y"
      echo "Or: sudo marvinos-setup -y -r"
      exit 10
      ;;
    *)
      echo ""
      echo "NVIDIA driver check did not complete (exit ${rc}); not continuing."
      echo "CPU-only alternative: sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup"
      exit 1
      ;;
  esac
}

# Total VRAM across ALL NVIDIA GPUs (MiB) and the number of cards.
detect_gpu_vram_mib() {
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo 0
    return
  fi
  local total=0 mib
  while IFS= read -r mib; do
    mib="$(echo "${mib}" | tr -dc '0-9')"
    [ -n "${mib}" ] && total=$((total + mib))
  done < <(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null || true)
  echo "${total}"
}

detect_gpu_count() {
  command -v nvidia-smi >/dev/null 2>&1 || { echo 0; return; }
  nvidia-smi -L 2>/dev/null | grep -c '^GPU ' || true
}

ensure_runtime_prereqs
run_driver_check

MIN_FULL_VRAM_MIB="${MARVINOS_MIN_VRAM_MIB:-12000}"
GPU_VRAM_MIB="$(detect_gpu_vram_mib)"
GPU_COUNT="$(detect_gpu_count)"

if detect_host_gpu; then
  WHISPER_DEVICE=cuda
  DEVICE_LABEL="NVIDIA ${GPU_COUNT} GPU(s), ${GPU_VRAM_MIB} MiB total VRAM (Whisper CUDA; Ollama uses host GPUs)"
else
  WHISPER_DEVICE=cpu
  DEVICE_LABEL="CPU only (no active NVIDIA CUDA GPU)"
fi

# Auto-select full vs thin client mode:
#   Full/Provider requires NVIDIA CUDA and >= 12 GB of TOTAL VRAM summed across all
#   GPUs (12000 MiB), so e.g. an 8 GiB + 4 GiB pair qualifies.
#   Override with MARVINOS_MODE=full or MARVINOS_MODE=thin.
MODE_OVERRIDE="${MARVINOS_MODE:-}"
case "${MARVINOS_MODE:-}" in
  full|FULL) INSTALL_MODE=full ;;
  thin|THIN) INSTALL_MODE=thin ;;
  *)
    if detect_host_gpu && [ "${GPU_VRAM_MIB}" -ge "${MIN_FULL_VRAM_MIB}" ]; then
      INSTALL_MODE=full
    else
      INSTALL_MODE=thin
    fi
    ;;
esac
export MARVINOS_MODE="${INSTALL_MODE}"
export MARVINOS_WHISPER_DEVICE="${WHISPER_DEVICE}"

# A machine with an NVIDIA GPU must not silently become a thin client just
# because the driver is missing. Explicit MARVINOS_MODE=thin or
# MARVINOS_FORCE_DEVICE=cpu still allows that choice.
if has_nvidia_pci && ! detect_host_gpu; then
  case "${MARVINOS_FORCE_DEVICE:-}" in
    cpu|CPU) ;;
    *)
      case "${MODE_OVERRIDE}" in
        thin|THIN) ;;
        *)
          echo "NVIDIA GPU is present but the CUDA driver is not active." >&2
          echo "Refusing to continue as a thin/CPU host. Fix the driver, reboot if setup asked for one, then re-run marvinos-setup." >&2
          echo "CPU-only alternative: sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup" >&2
          exit 1
          ;;
      esac
      ;;
  esac
fi

echo "=== MarvinOS native setup ==="
echo "Stack:  ${ROOT}"
echo "Data:   ${DATA_ROOT}"
echo "Device: ${DEVICE_LABEL}"
echo "Mode:   ${INSTALL_MODE} (full requires NVIDIA CUDA and >= ${MIN_FULL_VRAM_MIB} MiB total VRAM across all GPUs)"
echo ""

echo "==> Installing / refreshing systemd units"
MARVINOS_STACK_ROOT="${ROOT}" \
MARVINOS_DATA_ROOT="${DATA_ROOT}" \
MARVINOS_MODE="${INSTALL_MODE}" \
MARVINOS_WHISPER_DEVICE="${WHISPER_DEVICE}" \
  bash "${ROOT}/native/bin/install-systemd.sh"

# Record mode and whisper device in system.env.
if [ -f /etc/marvinos/system.env ]; then
  if grep -q '^MARVINOS_WHISPER_DEVICE=' /etc/marvinos/system.env; then
    sed -i "s|^MARVINOS_WHISPER_DEVICE=.*|MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}|" /etc/marvinos/system.env
  else
    echo "MARVINOS_WHISPER_DEVICE=${WHISPER_DEVICE}" >> /etc/marvinos/system.env
  fi
  if grep -q '^MARVINOS_MODE=' /etc/marvinos/system.env; then
    sed -i "s|^MARVINOS_MODE=.*|MARVINOS_MODE=${INSTALL_MODE}|" /etc/marvinos/system.env
  else
    echo "MARVINOS_MODE=${INSTALL_MODE}" >> /etc/marvinos/system.env
  fi
  # Thin clients speak with espeak-ng only (light enough for any box); full hosts add Piper voices.
  sed -i '/^MARVINOS_TTS_ESPEAK_ONLY=/d' /etc/marvinos/system.env
  if [ "${INSTALL_MODE}" = "thin" ]; then
    echo "MARVINOS_TTS_ESPEAK_ONLY=1" >> /etc/marvinos/system.env
  fi
  # Persist classical-KEX break-glass so peer-gateway/web see it via EnvironmentFile.
  sed -i '/^MARVINOS_TLS_ALLOW_CLASSICAL_KEX=/d' /etc/marvinos/system.env
  if [ "${MARVINOS_TLS_ALLOW_CLASSICAL_KEX:-}" = "1" ]; then
    echo "MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1" >> /etc/marvinos/system.env
    echo "    (break-glass: classical TLS KEX allowed — hybrid ML-KEM not enforced)"
  fi
fi

systemctl daemon-reload

resolve_advertise_host() {
  local host_ip fqdn ptr hn cand dom
  # Guard: offline `ip route get` exits 2 under pipefail (see install-systemd.sh).
  host_ip="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}')" || true
  if [ -z "${host_ip}" ]; then
    host_ip="$(hostname -I 2>/dev/null | awk '{print $1}')" || true
  fi
  hn="$(hostname -s 2>/dev/null || echo localhost)"
  fqdn="$(hostname -f 2>/dev/null || echo "${hn}")"
  if [ -n "${host_ip}" ]; then
    ptr="$(getent hosts "${host_ip}" 2>/dev/null | awk '{print $2; exit}' || true)"
    if [[ "${ptr}" == *.* ]] && getent hosts "${ptr}" 2>/dev/null | awk '{print $1}' | grep -qx "${host_ip}"; then
      echo "${ptr}"
      return
    fi
    if [[ "${fqdn}" == *.* ]] && getent hosts "${fqdn}" 2>/dev/null | awk '{print $1}' | grep -qx "${host_ip}"; then
      echo "${fqdn}"
      return
    fi
    if [ -r /etc/resolv.conf ]; then
      while read -r dom; do
        [ -n "${dom}" ] || continue
        cand="${hn}.${dom%.}"
        if getent hosts "${cand}" 2>/dev/null | awk '{print $1}' | grep -qx "${host_ip}"; then
          echo "${cand}"
          return
        fi
      done < <(awk '/^(domain|search)[[:space:]]/{for(i=2;i<=NF;i++) print $i}' /etc/resolv.conf 2>/dev/null || true)
    fi
    echo "${host_ip}"
    return
  fi
  echo "${fqdn}"
}

ADVERTISE_HOST="$(resolve_advertise_host)"

# Externalize any leftover inline peer/fleet tokens into /etc/marvinos/secrets.
if [ -x "${ROOT}/native/.venv/bin/python" ] && [ -f "${ROOT}/services/peer_gateway/cli.py" ]; then
  echo "==> Migrating peer/fleet tokens into secrets store"
  "${ROOT}/native/.venv/bin/python" "${ROOT}/services/peer_gateway/cli.py" secrets migrate >/dev/null 2>&1 \
    || echo "    (secrets migrate skipped; run: sudo marvinos-peer secrets migrate)"
fi

write_unit_limit() {
  local unit="$1" high="$2" max="$3" swap="$4" tasks="$5"
  mkdir -p "/etc/systemd/system/${unit}.d"
  cat > "/etc/systemd/system/${unit}.d/10-limits.conf" <<EOF
[Service]
MemoryAccounting=yes
MemoryHigh=${high}
MemoryMax=${max}
MemorySwapMax=${swap}
TasksMax=${tasks}
EOF
}

apply_service_limits() {
  local mode="$1"
  # Vision/RAG import OpenCV + OpenBLAS, which otherwise spawn ~nproc threads per
  # call. A hard TasksMax of 64 on a 32-core box rejects those forks and SEGV's
  # the worker (cgroup pids controller), leaving images stuck in processing_vision.
  local cpus tasks_vision tasks_rag
  cpus="$(nproc 2>/dev/null || echo 4)"
  if [ "${mode}" = "thin" ]; then
    tasks_vision=128
    tasks_rag=64
    # Tight cgroup ceilings so MarvinOS can never starve a thin desktop or thrash swap.
    write_unit_limit marvinos-indexer.service         512M 768M 256M 64
    write_unit_limit marvinos-rag-indexer.service     384M 640M 256M "${tasks_rag}"
    write_unit_limit marvinos-vision-indexer.service  512M 768M 256M "${tasks_vision}"
    write_unit_limit marvinos-file-api.service        384M 512M 256M 64
    write_unit_limit marvinos-ranker.service          384M 512M 256M 64
    write_unit_limit marvinos-context-builder.service 384M 512M 256M 64
    write_unit_limit marvinos-web.service             384M 512M 256M 64
    write_unit_limit marvinos-desktop-agent.service   192M 256M 128M 32
    write_unit_limit marvinos-fleet-sync.service      256M 384M 128M 32
    write_unit_limit marvinos-tts.service             128M 256M 128M 32
  else
    # Scale PID budget with cores; floor high enough for BLAS/OpenCV + sticky workers.
    tasks_vision=$(( cpus * 16 ))
    if [ "${tasks_vision}" -lt 512 ]; then tasks_vision=512; fi
    if [ "${tasks_vision}" -gt 2048 ]; then tasks_vision=2048; fi
    tasks_rag=$(( cpus * 8 ))
    if [ "${tasks_rag}" -lt 256 ]; then tasks_rag=256; fi
    if [ "${tasks_rag}" -gt 1024 ]; then tasks_rag=1024; fi
    # Generous upper guardrails on full hosts so a leak cannot lock up the machine.
    write_unit_limit marvinos-indexer.service         2G 4G 1G 256
    write_unit_limit marvinos-rag-indexer.service     2G 4G 1G "${tasks_rag}"
    write_unit_limit marvinos-vision-indexer.service  2G 4G 1G "${tasks_vision}"
    write_unit_limit marvinos-file-api.service        768M 1G 512M 128
    write_unit_limit marvinos-ranker.service          768M 1G 512M 64
    write_unit_limit marvinos-context-builder.service 768M 1G 512M 64
    write_unit_limit marvinos-web.service             512M 768M 256M 64
    write_unit_limit marvinos-desktop-agent.service   256M 512M 256M 64
    write_unit_limit marvinos-fleet-sync.service      512M 1G 256M 64
  fi
  # Cap native math/CV thread pools so they cannot exhaust TasksMax on big CPUs.
  mkdir -p /etc/systemd/system/marvinos-vision-indexer.service.d
  cat > /etc/systemd/system/marvinos-vision-indexer.service.d/20-thread-caps.conf <<EOF
[Service]
Environment=OPENBLAS_NUM_THREADS=4
Environment=OMP_NUM_THREADS=4
Environment=MKL_NUM_THREADS=4
Environment=NUMEXPR_NUM_THREADS=4
Environment=OPENCV_FOR_THREADS_NUM=4
Environment=VECLIB_MAXIMUM_THREADS=4
EOF
  mkdir -p /etc/systemd/system/marvinos-rag-indexer.service.d
  cat > /etc/systemd/system/marvinos-rag-indexer.service.d/20-thread-caps.conf <<EOF
[Service]
Environment=OPENBLAS_NUM_THREADS=4
Environment=OMP_NUM_THREADS=4
Environment=MKL_NUM_THREADS=4
Environment=NUMEXPR_NUM_THREADS=4
EOF
  systemctl daemon-reload
}

if [ "${INSTALL_MODE}" = "thin" ]; then
  echo "==> Configuring Thin Client mode (offloading GPU/Qdrant/vision to a Fleet Group provider)"
  systemctl disable --now ollama.service marvinos-qdrant.service marvinos-whisper.service marvinos-peer-gateway.service marvinos-vision-indexer.service 2>/dev/null || true
  # Other units declare Wants= on these; mask so they are not pulled back in
  # (and crash-loop) on a thin client. Full mode unmasks them again.
  # (`systemctl mask` refuses while a real unit file exists in /etc/systemd/system.)
  # Vision stays on the provider: thin hosts only run light FS + RAG workers.
  rm -f /etc/systemd/system/marvinos-qdrant.service /etc/systemd/system/marvinos-whisper.service \
        /etc/systemd/system/marvinos-peer-gateway.service /etc/systemd/system/marvinos-vision-indexer.service
  systemctl daemon-reload
  systemctl mask --now marvinos-qdrant.service marvinos-whisper.service marvinos-peer-gateway.service marvinos-vision-indexer.service >/dev/null 2>&1 || true
  # Older thin installs masked TTS; thin clients now run a local espeak-ng TTS.
  systemctl unmask marvinos-tts.service >/dev/null 2>&1 || true
  systemctl reset-failed 'marvinos-*' >/dev/null 2>&1 || true
  apply_service_limits thin
  THIN_UNITS=(
    marvinos-file-api.service
    marvinos-web.service
    marvinos-ranker.service
    marvinos-context-builder.service
    marvinos-indexer.service
    marvinos-rag-indexer.service
    marvinos-desktop-agent.service
    marvinos-fleet-sync.service
    marvinos-tts.service
  )
  systemctl enable marvinos.target "${THIN_UNITS[@]}" >/dev/null 2>&1 || true
  systemctl restart "${THIN_UNITS[@]}" || true
  sleep 2
  echo ""
  echo "MarvinOS Thin Client is up (no local Ollama/Qdrant/Whisper/vision; espeak-ng TTS runs locally)."
  echo "  File API:     unix:///run/marvinos/file-api.sock (curl --unix-socket … http://localhost/health)"
  echo "  TTS:          http://127.0.0.1:8000/health (espeak-ng)"
  echo "  Web Console:  https://${ADVERTISE_HOST}:8444 (PAM login)"
  if [ -f /etc/marvinos/peer.env ]; then
    echo "  Peer:      $(grep -E '^MARVINOS_PEER_URL=' /etc/marvinos/peer.env | cut -d= -f2-)"
  else
    echo ""
    echo "Next step — join a Fleet Group:"
    echo "  1. On a thick host: sudo marvinos-peer fleet invite --name \"$(hostname -s)\""
    echo "  2. On this host:    sudo marvinos-peer fleet join https://<thick-host>:8443 --code <CODE>"
  fi
  echo ""
  echo "Force mode: sudo MARVINOS_MODE=full marvinos-setup"
  echo "Non-interactive: sudo marvinos-setup -y"
  echo "Reboot when done: sudo marvinos-setup -y -r"
  if [ "${LUKS_UNENCRYPTED:-0}" -eq 1 ]; then
    bash "${ROOT}/native/bin/check-luks.sh" || true
  fi
  maybe_reboot "thin-client setup finished"
  exit 0
fi

echo "==> Enabling and starting native services (Full + Provider mode)"
# Undo thin-mode masks if this host is being promoted back to full.
systemctl unmask marvinos-qdrant.service marvinos-whisper.service marvinos-peer-gateway.service marvinos-vision-indexer.service >/dev/null 2>&1 || true
apply_service_limits full
systemctl enable ollama.service marvinos.target marvinos-peer-gateway.service marvinos-vision-indexer.service >/dev/null

# Offline ISO / Calamares plant → OLLAMA_MODELS before any pull.
# Prefer already-planted trees; fall back to DATA_ROOT mirror; fix ownership
# to match a normal `ollama pull` (ollama:ollama, dirs 755, files 644).
export OLLAMA_MODELS="${OLLAMA_MODELS:-/var/lib/marvinos/ollama/models}"
echo "==> Ensuring Ollama model directory ${OLLAMA_MODELS}"
mkdir -p "${OLLAMA_MODELS}"
if [ ! -d "${OLLAMA_MODELS}/blobs" ] && [ -d "${DATA_ROOT}/ollama/models/blobs" ]; then
  echo "    moving/copying offline models from ${DATA_ROOT}/ollama/models"
  rsync -a "${DATA_ROOT}/ollama/models/" "${OLLAMA_MODELS}/" || \
    cp -a "${DATA_ROOT}/ollama/models/." "${OLLAMA_MODELS}/"
fi
# ISO helper (present on MarvinOS live/installed images) can still plant from
# optical media when Calamares missed it and the DVD is attached.
if [ ! -d "${OLLAMA_MODELS}/blobs" ] && [ -x /usr/sbin/marvinos-install-offline-bundle ]; then
  echo "    trying marvinos-install-offline-bundle /"
  /usr/sbin/marvinos-install-offline-bundle / || true
fi
if id -u ollama >/dev/null 2>&1; then
  chown -R ollama:ollama /var/lib/marvinos/ollama 2>/dev/null || true
  find "${OLLAMA_MODELS}" -type d -exec chmod 755 {} + 2>/dev/null || true
  find "${OLLAMA_MODELS}" -type f -exec chmod 644 {} + 2>/dev/null || true
fi
if [ -d "${OLLAMA_MODELS}/blobs" ]; then
  echo "    offline models ready ($(du -sh "${OLLAMA_MODELS}" 2>/dev/null | awk '{print $1}'))"
else
  echo "    no offline blobs yet — will ollama pull as needed"
fi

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
    if OLLAMA_HOST=127.0.0.1:11434 ollama list 2>/dev/null | awk 'NR>1 {print $1}' | grep -Fxq "${model}"; then
      echo "    ok   ${model} (already present — skip download)"
      continue
    fi
    echo "    -> ollama pull ${model}"
    OLLAMA_HOST=127.0.0.1:11434 ollama pull "${model}"
  done < "${MODELS_FILE}"
fi

echo "==> Vision embedding models (face + CLIP)"
MARVINOS_DATA_ROOT="${DATA_ROOT}" "${ROOT}/native/bin/fetch-vision-models.sh" \
  || echo "    (vision models incomplete; re-run sudo marvinos-setup when the network is available)"

echo "==> Speaker voice-print model"
MARVINOS_DATA_ROOT="${DATA_ROOT}" "${ROOT}/native/bin/fetch-speaker-model.sh" \
  || echo "    (speaker model incomplete; Chat will ask again after the model is present)"

# Default Piper neural voice for full-host TTS (thin clients stay espeak-ng-only).
if [ -x "${ROOT}/native/bin/fetch-piper-voice.sh" ]; then
  echo "==> Piper TTS voice"
  MARVINOS_DATA_ROOT="${DATA_ROOT}" "${ROOT}/native/bin/fetch-piper-voice.sh" \
    || echo "    (Piper voice incomplete; TTS falls back to espeak-ng)"
fi

# Benchmark local GPU embedding parallelization (1..10) and save optimal concurrency per GPU.
# Runs on its own: indexers are paused, peers are told to back off, and each GPU is only
# measured once it is idle. Re-measures every setup run (use MARVINOS_REUSE_RAG_BENCH=1 to skip).
if [ -x "${ROOT}/native/bin/bench-rag-parallel.py" ] && [ "${MARVINOS_SKIP_RAG_BENCH:-0}" != "1" ]; then
  # The peer gateway must run the current code so it refuses peer GPU work during the sweep.
  systemctl restart marvinos-peer-gateway.service >/dev/null 2>&1 || true
  sleep 2
  INDEXER_CONFIG_DIR="${DATA_ROOT}/indexer/config" \
    "${ROOT}/native/.venv/bin/python" "${ROOT}/native/bin/bench-rag-parallel.py" \
    || echo "    (RAG concurrency benchmark skipped or incomplete; using default)"
fi

# Size Qdrant search/index threads + collection HNSW thresholds from CPU/RAM, and
# write FS indexer / peer RAG slot budgets into system.env.
if [ -x "${ROOT}/native/bin/tune-rag-performance.py" ] && [ "${MARVINOS_SKIP_RAG_TUNE:-0}" != "1" ]; then
  systemctl start marvinos-qdrant.service >/dev/null 2>&1 || true
  "${ROOT}/native/.venv/bin/python" "${ROOT}/native/bin/tune-rag-performance.py" \
    || echo "    (RAG performance tune incomplete; Qdrant defaults remain)"
fi

# Flag a driver/Ollama mismatch instead of silently running on CPU/Vulkan.
if [ "${WHISPER_DEVICE}" = "cuda" ]; then
  sleep 3
  if journalctl -u ollama.service --since "-2 min" --no-pager 2>/dev/null | grep -aq "NVIDIA driver too old"; then
    echo "WARNING: Ollama rejected the installed NVIDIA driver (too old for its CUDA backend)." >&2
    echo "         Re-run 'sudo marvinos-setup' - the driver check will upgrade it for your GPU architecture." >&2
  fi
fi

systemctl start marvinos.target
systemctl enable marvinos-web.service marvinos-fleet-sync.service >/dev/null 2>&1 || true
# Snapshot timer is installed with the stack. Enable it on btrfs roots; the
# engine skips scheduled creates until Files/Web turn the schedule on.
if [ -f /etc/systemd/system/marvinos-snapshot.timer ]; then
  systemctl daemon-reload >/dev/null 2>&1 || true
  if [ "$(findmnt -no FSTYPE / 2>/dev/null || true)" = "btrfs" ]; then
    install -d -m 0750 -o root -g marvinos /var/lib/marvinos/snapshots >/dev/null 2>&1 || \
      install -d -m 0750 /var/lib/marvinos/snapshots
    systemctl enable marvinos-snapshot.timer >/dev/null 2>&1 || true
  fi
fi
systemctl restart marvinos-whisper.service marvinos-file-api.service marvinos-web.service marvinos-ranker.service marvinos-context-builder.service marvinos-tts.service marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service marvinos-desktop-agent.service marvinos-peer-gateway.service marvinos-fleet-sync.service || true

sleep 2
echo ""
echo "MarvinOS native stack is up (${DEVICE_LABEL})."
echo "  File API:     unix:///run/marvinos/file-api.sock (curl --unix-socket … http://localhost/health)"
echo "Desktop users: granted at setup + on interactive login (new accounts auto-enroll)."
echo "Manual grant/revoke: sudo marvinos-peer allow-desktop-user|revoke-desktop-user <name>"
echo "  Web Console:  https://${ADVERTISE_HOST}:8444 (PAM login)"
echo "  Whisper:      http://127.0.0.1:9000"
echo "  TTS:          http://127.0.0.1:8000/health"
echo "  Ollama:       http://127.0.0.1:11434 (primary GPU)"
if systemctl is-active --quiet 'marvinos-ollama-gpu@11435.service' 2>/dev/null; then
  echo "  Ollama:       http://127.0.0.1:11435 (extra GPU)"
fi
echo "  Qdrant:       http://127.0.0.1:6333"
echo "  Peer Gateway: https://${ADVERTISE_HOST}:8443/peer/health"
echo ""
echo "Invite a thin client: sudo marvinos-peer fleet invite --name <client-name>"
echo ""
echo "Desktop apps: marvinos-chat, marvinos-files (Preferences → API mode = native)"
echo "Multi-GPU:    Files → Connection… → check local GPUs, then Save"
echo "Force CPU:    sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup"
echo "Force GPU:    sudo MARVINOS_FORCE_DEVICE=gpu marvinos-setup"
echo "Non-interactive: sudo marvinos-setup -y"
echo "Reboot when done: sudo marvinos-setup -y -r"
if [ "${LUKS_UNENCRYPTED:-0}" -eq 1 ]; then
  bash "${ROOT}/native/bin/check-luks.sh" || true
fi
maybe_reboot "full setup finished"
