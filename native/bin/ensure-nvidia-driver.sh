#!/usr/bin/env bash
# Ensure the NVIDIA driver (and therefore the usable CUDA level) matches the GPU
# architectures present on this host.  Called by setup-native.sh (marvinos-setup).
#
# Why a driver matrix?  Ollama's CUDA backend refuses drivers older than R570, and
# NVIDIA's driver branches have hard architecture limits:
#
#   Architecture (compute cap)       Min driver  Max driver  Kernel flavor   CUDA @ driver
#   Maxwell 5.x / Pascal 6.x / Volta 7.0    570        580      proprietary    570=12.8 575=12.9 580=13.0
#   Turing 7.5 / Ampere 8.0-8.7 / Ada 8.9 / Hopper 9.0   570   none     open or proprietary
#   Blackwell 10.x-12.x                     570        none     open modules only
#   Kepler <5.0 / unknown                   unsupported by Ollama CUDA (ignored, CPU/Vulkan)
#
# Maxwell/Pascal/Volta stopped at R580 (R590+ cannot drive them), so a mixed host is
# resolved by intersecting the ranges. Pascal + Blackwell cannot share one driver.
#
# Policy
#   * Upgrading (no driver, or driver < R570) is automatic.
#   * A DOWNGRADE (installed driver is newer than the architecture supports) is never
#     done silently: interactive hosts are asked; unattended runs must set
#     MARVINOS_ALLOW_DRIVER_DOWNGRADE=1 (also implied by MARVINOS_ASSUME_YES=1 / setup -y).
#   * Installing a driver where none exists asks first (MARVINOS_ASSUME_YES=1 or
#     `marvinos-setup -y` / `--yes` to skip).
#
# Exit codes: 0 = driver OK / nothing to do, 10 = driver changed - REBOOT REQUIRED,
#             11 = declined, conflict or failure (do not continue).
#
# Usage: ensure-nvidia-driver.sh [--check]   (--check prints the plan, changes nothing)
# Test hook: MARVINOS_TEST_GPUS="NVIDIA GeForce GTX 1080:6.1;NVIDIA GeForce RTX 3090:8.6"
#            MARVINOS_TEST_DRIVER=550.163.01  (simulate installed driver; implies --check)
set -euo pipefail

# Debian/Ubuntu omit sbin from non-root PATH (and some sudo configs); dkms,
# modinfo, rmmod, and update-initramfs live there.
for _p in /usr/local/sbin /usr/sbin /sbin; do
  case ":${PATH}:" in
    *":${_p}:"*) ;;
    *) [ -d "${_p}" ] && PATH="${PATH}:${_p}" ;;
  esac
done
export PATH

MIN_MAJOR=570
LEGACY_MAX_MAJOR=580
LEGACY_RUN_FALLBACK="580.196.11"
NV_DOWNLOAD_BASE="https://download.nvidia.com/XFree86/Linux-x86_64"
CACHE_DIR="/var/cache/marvinos/nvidia"
BACKUP_DIR="${MARVINOS_NVIDIA_BACKUP_DIR:-/var/lib/marvinos/nvidia-driver-backup}"
PIN_FILE="/etc/apt/preferences.d/marvinos-nvidia-legacy.pref"
NOUVEAU_FILE="/etc/modprobe.d/marvinos-blacklist-nouveau.conf"
NOUVEAU_BLACKLIST_CREATED=0
PIN_CREATED=0

CHECK_ONLY=0
for arg in "$@"; do
  case "${arg}" in
    --check|--plan) CHECK_ONLY=1 ;;
  esac
done
# Simulated driver => never touch the system. MARVINOS_TEST_CONFIRM=1 additionally
# exercises the confirmation prompts, then stops before applying anything.
if [ -n "${MARVINOS_TEST_DRIVER:-}" ] && [ "${MARVINOS_TEST_CONFIRM:-}" != "1" ]; then
  CHECK_ONLY=1
fi

say() { echo "[nvidia-driver] $*"; }
warn() { echo "[nvidia-driver] WARNING: $*" >&2; }
die() { echo "[nvidia-driver] ERROR: $*" >&2; exit 11; }

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Prefer-local offline helpers (nvidia/debs, soft apt update).
# shellcheck source=offline-bundle-paths.sh
if [ -f "${_SCRIPT_DIR}/offline-bundle-paths.sh" ]; then
  # shellcheck disable=SC1091
  source "${_SCRIPT_DIR}/offline-bundle-paths.sh"
fi

if [ "${MARVINOS_SKIP_DRIVER_CHECK:-}" = "1" ] || [ "${MARVINOS_FORCE_DEVICE:-}" = "cpu" ] || [ "${MARVINOS_FORCE_DEVICE:-}" = "CPU" ]; then
  say "driver check skipped (MARVINOS_SKIP_DRIVER_CHECK / FORCE_DEVICE=cpu)"
  exit 0
fi

# --------------------------------------------------------------------------- GPUs
classify_cc() {
  local cc="$1" maj min
  maj="${cc%%.*}"
  min="${cc#*.}"
  case "${maj}" in
    ''|*[!0-9]*) echo unknown; return ;;
  esac
  case "${maj}" in
    1|2|3|4) echo kepler ;;
    5) echo maxwell ;;
    6) echo pascal ;;
    7) if [ "${min:-0}" -ge 5 ] 2>/dev/null; then echo turing; else echo volta; fi ;;
    8) if [ "${min:-0}" = "9" ]; then echo ada; else echo ampere; fi ;;
    9) echo hopper ;;
    10|11|12) echo blackwell ;;
    *) echo unknown ;;
  esac
}

classify_codename() {
  # Chip codename from pci.ids, e.g. "GP104 [GeForce GTX 1080]" -> GP
  local dev="$1" code
  code="$(echo "${dev}" | sed -E 's/^([A-Za-z]{1,2})[0-9]{2,3}.*/\1/' | tr 'a-z' 'A-Z')"
  case "${code}" in
    GK|GF|G) echo kepler ;;
    GM) echo maxwell ;;
    GP) echo pascal ;;
    GV) echo volta ;;
    TU) echo turing ;;
    GA) echo ampere ;;
    AD) echo ada ;;
    GH) echo hopper ;;
    GB) echo blackwell ;;
    *) echo unknown ;;
  esac
}

# Emits "name|arch" lines.
enumerate_gpus() {
  local line name cc arch
  if [ -n "${MARVINOS_TEST_GPUS:-}" ]; then
    IFS=';' read -ra _t <<<"${MARVINOS_TEST_GPUS}"
    for entry in "${_t[@]}"; do
      name="${entry%:*}"
      cc="${entry##*:}"
      echo "${name}|$(classify_cc "${cc}")"
    done
    return
  fi
  if command -v nvidia-smi >/dev/null 2>&1 \
    && nvidia-smi --query-gpu=name,compute_cap --format=csv,noheader >/tmp/.marvinos-gpus.$$ 2>/dev/null \
    && [ -s /tmp/.marvinos-gpus.$$ ]; then
    while IFS= read -r line; do
      name="$(echo "${line%,*}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
      cc="$(echo "${line##*,}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
      arch="$(classify_cc "${cc}")"
      [ "${arch}" = "unknown" ] && arch="$(classify_codename "${name}")"
      echo "${name}|${arch}"
    done </tmp/.marvinos-gpus.$$
    rm -f /tmp/.marvinos-gpus.$$
    return
  fi
  rm -f /tmp/.marvinos-gpus.$$ 2>/dev/null || true
  # No working driver: identify cards from PCI data.
  if command -v lspci >/dev/null 2>&1; then
    lspci -mm -d 10de: 2>/dev/null | while IFS= read -r line; do
      case "${line}" in
        *'VGA compatible'*|*'3D controller'*|*'Display controller'*) ;;
        *) continue ;;
      esac
      name="$(echo "${line}" | awk -F'"' '{print $6}')"
      echo "${name}|$(classify_codename "${name}")"
    done
  fi
}

# --------------------------------------------------------------------- driver state
installed_driver_version() {
  local v=""
  if [ -n "${MARVINOS_TEST_DRIVER:-}" ]; then
    [ "${MARVINOS_TEST_DRIVER}" = "none" ] || echo "${MARVINOS_TEST_DRIVER}"
    return
  fi
  if command -v nvidia-smi >/dev/null 2>&1; then
    v="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1 | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' || true)"
  fi
  if ! [[ "${v}" =~ ^[0-9]+\.[0-9]+ ]] && [ -r /proc/driver/nvidia/version ]; then
    v="$(sed -n 's/.*Kernel Module[[:space:]]*\([0-9][0-9.]*\).*/\1/p' /proc/driver/nvidia/version | head -1)"
  fi
  if ! [[ "${v}" =~ ^[0-9]+\.[0-9]+ ]]; then
    v="$(modinfo -F version nvidia 2>/dev/null | head -1 || true)"
  fi
  # Unpacked (iU) packages are not a driver. Only configured kernel packages count.
  if ! [[ "${v}" =~ ^[0-9]+\.[0-9]+ ]]; then
    local pkg status
    for pkg in nvidia-kernel-open-dkms nvidia-kernel-dkms; do
      status="$(dpkg-query -W -f='${Status}' "${pkg}" 2>/dev/null || true)"
      if [ "${status}" = "install ok installed" ]; then
        v="$(dpkg-query -W -f='${Version}' "${pkg}" 2>/dev/null | sed -E 's/^[0-9]+://; s/-.*//' || true)"
        break
      fi
    done
  fi
  [[ "${v}" =~ ^[0-9]+\.[0-9]+ ]] && echo "${v}"
  return 0
}

nvidia_smi_ok() {
  command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1
}

secure_boot_enabled() {
  command -v mokutil >/dev/null 2>&1 || return 1
  mokutil --sb-state 2>/dev/null | grep -qi 'SecureBoot enabled'
}

dkms_mok_enrolled() {
  local cert="${1:-/var/lib/dkms/mok.pub}"
  [ -f "${cert}" ] || return 1
  command -v mokutil >/dev/null 2>&1 || return 1
  mokutil --test-key "${cert}" >/dev/null 2>&1
}

# Queue the DKMS signing key for MokManager. The enroll password is always
# MarvinOS and must stay visible on the installer console before reboot.
prepare_secure_boot_mok() {
  local cert=/var/lib/dkms/mok.pub pass="MarvinOS" stamp=/var/lib/marvinos/mok-enroll-required
  secure_boot_enabled || return 0
  if ! command -v mokutil >/dev/null 2>&1; then
    warn "Secure Boot is enabled but mokutil is missing"
    return 1
  fi
  if [ ! -f "${cert}" ] && command -v dkms >/dev/null 2>&1; then
    dkms generate_mok >/dev/null 2>&1 || true
  fi
  if [ ! -f "${cert}" ]; then
    warn "Secure Boot is enabled but ${cert} is missing"
    return 1
  fi
  if dkms_mok_enrolled "${cert}"; then
    rm -f "${stamp}" /var/lib/marvinos/mok-enroll.pass
    return 0
  fi
  mkdir -p /var/lib/marvinos
  printf '%s\n' "${pass}" >/var/lib/marvinos/mok-enroll.pass
  chmod 644 /var/lib/marvinos/mok-enroll.pass
  if printf '%s\n%s\n' "${pass}" "${pass}" | mokutil --import "${cert}" >/dev/null 2>&1; then
    printf '%s\n' "${pass}" >"${stamp}"
    chmod 644 "${stamp}"
    say "Secure Boot: enroll the DKMS key on the next reboot"
    say "MokManager password: ${pass}"
    say "On the blue MokManager screen choose Enroll MOK, then Continue, Yes, and enter that password"
    return 0
  fi
  warn "could not queue the DKMS key for Secure Boot enrollment"
  return 1
}

# Live ISO / first-boot may ship marvinos-blacklist-nouveau.conf that also
# blacklists nvidia* (and `install nvidia /bin/true`) so nothing binds the GPU
# before setup. After we install the real driver those stubs must go or
# nvidia-smi stays dead forever and setup falls through to thin/CPU mode.
allow_nvidia_modules() {
  local f="${NOUVEAU_FILE}"
  if [ -f "${f}" ] && grep -qsE '^(blacklist|install) nvidia' "${f}"; then
    cat >"${f}" <<'EOF'
# Nouveau only — proprietary/open NVIDIA modules must load after install.
blacklist nouveau
options nouveau modeset=0
install nouveau /bin/true
EOF
    say "removed pre-setup nvidia* blacklist stubs from ${f}"
  fi
  # Drop any other MarvinOS-era nvidia install-stubs if present.
  for stub in /etc/modprobe.d/*marvinos*.conf; do
    [ -f "${stub}" ] || continue
    [ "${stub}" = "${f}" ] && continue
    if grep -qsE '^(blacklist|install) nvidia' "${stub}"; then
      sed -i -E '/^(blacklist|install) nvidia/d' "${stub}" || true
      say "cleared nvidia stubs from ${stub}"
    fi
  done
}

clear_grub_nvidia_blacklist() {
  local grub=/etc/default/grub
  [ -f "${grub}" ] || return 0
  if grep -q 'modprobe.blacklist=.*nvidia' "${grub}"; then
    sed -i -E 's/modprobe\.blacklist=[^[:space:]'\''"]+/modprobe.blacklist=nouveau/' "${grub}"
    if command -v update-grub >/dev/null 2>&1; then
      update-grub >/dev/null 2>&1 || true
    fi
    say "removed nvidia modules from GRUB modprobe.blacklist"
  fi
}

# Avoid piping dkms into `grep -q`: under `set -o pipefail`, grep closing the
# pipe on the first match sends SIGPIPE (141) to dkms when more modules follow.
dkms_has_nvidia() {
  command -v dkms >/dev/null 2>&1 || return 1
  local out
  out="$(dkms status 2>/dev/null || true)"
  grep -qi '^nvidia' <<<"${out}"
}

cuda_for_driver() {
  case "${1%%.*}" in
    550) echo "12.4" ;;
    555|560) echo "12.6" ;;
    565) echo "12.7" ;;
    570) echo "12.8" ;;
    575) echo "12.9" ;;
    580) echo "13.0" ;;
    5[0-4][0-9]) echo "<12.4" ;;
    *) echo "13.x+" ;;
  esac
}

# --------------------------------------------------------------------------- plan
declare -A SEEN_ARCH=()
GPU_LINES="$(enumerate_gpus || true)"
if [ -z "${GPU_LINES}" ]; then
  say "no NVIDIA GPU found - nothing to do"
  exit 0
fi

say "GPUs / architectures:"
while IFS='|' read -r gname garch; do
  [ -z "${gname}" ] && continue
  echo "    - ${gname}  [${garch}]"
  SEEN_ARCH["${garch}"]=1
done <<<"${GPU_LINES}"

has_legacy=0
has_blackwell=0
has_modern=0
for a in "${!SEEN_ARCH[@]}"; do
  case "${a}" in
    maxwell|pascal|volta) has_legacy=1 ;;
    blackwell) has_blackwell=1 ;;
    turing|ampere|ada|hopper) has_modern=1 ;;
    kepler|unknown) warn "architecture '${a}' is not supported by Ollama's CUDA backend; those GPUs are ignored" ;;
  esac
done

if [ "${has_legacy}" = 0 ] && [ "${has_blackwell}" = 0 ] && [ "${has_modern}" = 0 ]; then
  say "no CUDA-capable architecture present - driver left unchanged"
  exit 0
fi

if [ "${has_legacy}" = 1 ] && [ "${has_blackwell}" = 1 ]; then
  echo "[nvidia-driver] ERROR: this host mixes Maxwell/Pascal/Volta GPUs (need the proprietary R${MIN_MAJOR}-R${LEGACY_MAX_MAJOR} driver)" >&2
  echo "                with Blackwell GPUs (need open kernel modules). No single NVIDIA driver supports both." >&2
  echo "                Remove one class of GPU, or set MARVINOS_SKIP_DRIVER_CHECK=1 to manage the driver yourself." >&2
  exit 11
fi

if [ "${has_legacy}" = 1 ]; then
  FLAVOR="proprietary"
  RANGE="R${MIN_MAJOR}-R${LEGACY_MAX_MAJOR}"
  say "target: ${RANGE} (${FLAVOR} kernel module; R${LEGACY_MAX_MAJOR} is the last branch for Maxwell/Pascal/Volta)"
  say "CUDA: driver ${LEGACY_MAX_MAJOR} provides CUDA $(cuda_for_driver "${LEGACY_MAX_MAJOR}"); Ollama uses its bundled CUDA 12 runtime on these GPUs"
else
  FLAVOR="open"
  RANGE="R${MIN_MAJOR}+"
  say "target: ${RANGE} (open kernel modules via the NVIDIA CUDA repository)"
fi

INSTALLED="$(installed_driver_version || true)"
INSTALLED_MAJOR="${INSTALLED%%.*}"
ACTION="none"
REASON=""

if [ -z "${INSTALLED}" ]; then
  ACTION="install"
  REASON="no NVIDIA driver is installed or active"
elif [ "${INSTALLED_MAJOR}" -lt "${MIN_MAJOR}" ] 2>/dev/null; then
  ACTION="upgrade"
  REASON="installed driver ${INSTALLED} (CUDA $(cuda_for_driver "${INSTALLED}")) is older than R${MIN_MAJOR}, which Ollama's CUDA backend requires"
elif [ "${has_legacy}" = 1 ] && [ "${INSTALLED_MAJOR}" -gt "${LEGACY_MAX_MAJOR}" ] 2>/dev/null; then
  ACTION="downgrade"
  REASON="installed driver ${INSTALLED} is newer than R${LEGACY_MAX_MAJOR}, which dropped Maxwell/Pascal/Volta support"
else
  say "installed driver ${INSTALLED} (CUDA $(cuda_for_driver "${INSTALLED}")) is within ${RANGE} - OK"
  # A runfile-installed legacy driver must be tracked by DKMS or the next kernel
  # update silently leaves the host without a driver.
  if [ "${has_legacy}" = 1 ] && [ -z "${MARVINOS_TEST_DRIVER:-}" ] \
    && { command -v nvidia-uninstall >/dev/null 2>&1 || [ -x /usr/bin/nvidia-installer ]; }; then
    if ! dkms_has_nvidia; then
      ACTION="repair"
      REASON="driver ${INSTALLED} was installed without DKMS; a kernel update would break it"
    fi
  fi
fi

if [ "${ACTION}" = "none" ]; then
  # Legacy GPUs + a CUDA apt repo present: make sure apt can never pull R590+ drivers.
  if [ "${CHECK_ONLY}" = 0 ] && [ "$(id -u)" -eq 0 ] && [ "${has_legacy}" = 1 ] \
    && ls /etc/apt/sources.list.d/cuda* >/dev/null 2>&1 && [ ! -f "${PIN_FILE}" ]; then
    printf 'Package: nvidia-* libnvidia-* cuda-drivers* xserver-xorg-video-nvidia*\nPin: origin developer.download.nvidia.com\nPin-Priority: -1\n' >"${PIN_FILE}"
    say "pinned the NVIDIA CUDA apt repo away from driver packages (they would pull R590+, which cannot drive these GPUs)"
  fi
  if [ "${CHECK_ONLY}" = 0 ] && [ "$(id -u)" -eq 0 ]; then
    allow_nvidia_modules
    clear_grub_nvidia_blacklist
    if ! nvidia_smi_ok; then
      modprobe nvidia >/dev/null 2>&1 || true
      modprobe nvidia_uvm >/dev/null 2>&1 || true
    fi
    if ! nvidia_smi_ok; then
      if grep -qs 'modprobe.blacklist=.*nvidia' /proc/cmdline 2>/dev/null \
        || grep -qs 'modprobe.blacklist=.*nvidia' /etc/default/grub 2>/dev/null; then
        say "NVIDIA driver packages are present, but the kernel cmdline still blacklists nvidia modules"
        say "REBOOT REQUIRED, then re-run: sudo marvinos-setup"
        exit 10
      fi
      if secure_boot_enabled; then
        if prepare_secure_boot_mok; then
          say "REBOOT REQUIRED, then re-run: sudo marvinos-setup"
          exit 10
        fi
        die "Secure Boot is enabled and the NVIDIA driver is not active. Enroll the DKMS signing key, reboot, then re-run marvinos-setup"
      fi
      die "NVIDIA driver ${INSTALLED} is installed but nvidia-smi cannot talk to the GPU"
    fi
  fi
  exit 0
fi

say "plan: ${ACTION} - ${REASON}"
if [ "${CHECK_ONLY}" = 1 ]; then
  say "(check only - no changes made)"
  exit 0
fi

# ---------------------------------------------------------------- confirmations
[ "$(id -u)" -eq 0 ] || [ -n "${MARVINOS_TEST_DRIVER:-}" ] || die "run as root"

ask_yes_no() {
  local prompt="$1" reply=""
  if [ -t 0 ]; then
    read -r -p "${prompt} [y/N] " reply
    case "${reply}" in y|Y|yes|YES) return 0 ;; esac
  fi
  return 1
}

case "${ACTION}" in
  install)
    if [ "${MARVINOS_ASSUME_YES:-}" != "1" ]; then
      if [ -t 0 ]; then
        ask_yes_no "Install the NVIDIA ${RANGE} driver now (nouveau will be blacklisted; a reboot is required)?" \
          || { say "declined - re-run with MARVINOS_FORCE_DEVICE=cpu for CPU-only"; exit 11; }
      else
        echo "[nvidia-driver] Non-interactive shell: cannot ask before installing a driver." >&2
        echo "                Re-run with: sudo marvinos-setup -y   (or MARVINOS_ASSUME_YES=1 / FORCE_DEVICE=cpu)." >&2
        exit 11
      fi
    fi
    ;;
  upgrade|repair)
    if [ "${MARVINOS_DRIVER_AUTOUPGRADE:-1}" = "0" ]; then
      warn "${REASON}; automatic upgrade disabled (MARVINOS_DRIVER_AUTOUPGRADE=0) - Ollama will not use CUDA"
      exit 0
    fi
    say "upgrading automatically (upgrades are allowed; a reboot will be required)"
    ;;
  downgrade)
    echo "[nvidia-driver] A DOWNGRADE is required: ${REASON}." >&2
    if [ "${MARVINOS_ALLOW_DRIVER_DOWNGRADE:-}" = "1" ] || [ "${MARVINOS_ASSUME_YES:-}" = "1" ]; then
      say "downgrade pre-approved (MARVINOS_ALLOW_DRIVER_DOWNGRADE / MARVINOS_ASSUME_YES / setup -y)"
    elif [ -t 0 ]; then
      ask_yes_no "Downgrade the NVIDIA driver from ${INSTALLED} to the R${LEGACY_MAX_MAJOR} branch? This replaces the current driver and requires a reboot." \
        || { say "downgrade declined - leaving the driver unchanged"; exit 11; }
    else
      echo "                Not confirmed. Re-run interactively, or approve with:" >&2
      echo "                sudo marvinos-setup -y   (or MARVINOS_ALLOW_DRIVER_DOWNGRADE=1)." >&2
      exit 11
    fi
    ;;
esac

if [ -n "${MARVINOS_TEST_DRIVER:-}" ]; then
  say "(test) confirmation passed - would now ${ACTION} the driver"
  exit 0
fi

# ------------------------------------------------------------------- apply helpers
export DEBIAN_FRONTEND=noninteractive
HAVE_APT=0
command -v apt-get >/dev/null 2>&1 && HAVE_APT=1

stop_gpu_services() {
  local units unit
  local -a marvinos_units=()
  # Discover MarvinOS services at runtime so new units are included automatically.
  # Never restart marvinos-setup-firstboot: that unit is the installer currently
  # running this driver change, and bouncing it aborts auto-setup before reboot.
  while IFS= read -r unit; do
    [ -n "${unit}" ] || continue
    case "${unit}" in
      marvinos-setup-firstboot.service) continue ;;
    esac
    marvinos_units+=("${unit}")
  done < <(
    systemctl list-units --all --type=service --plain --no-legend --no-pager 2>/dev/null \
      | awk '{print $1}' \
      | grep -E '^marvinos-.*\.service$' \
      || true
  )
  if [ "${#marvinos_units[@]}" -gt 0 ]; then
    say "restarting MarvinOS services except marvinos-setup-firstboot while the driver is replaced"
    systemctl restart "${marvinos_units[@]}" 2>/dev/null || true
  fi
  units="$(systemctl list-units --all --plain --no-legend 'ollama*' 'nvidia-persistenced*' 'nvidia-powerd*' 2>/dev/null | awk '{print $1}' | grep -E '\.service$' || true)"
  if [ -n "${units}" ]; then
    say "stopping GPU consumers while the driver is replaced"
    # shellcheck disable=SC2086
    systemctl stop ${units} 2>/dev/null || true
  fi
}

nvidia_modules_loaded() {
  lsmod 2>/dev/null | awk '$1 ~ /^nvidia(_|$)/ { found=1 } END { exit !found }'
}

# Try to unload the running NVIDIA kernel modules (needed: the NVIDIA .run installer
# refuses to proceed non-interactively while any are loaded). Fails when a live
# display session (GNOME/Xorg on the NVIDIA GPU) holds them - then we stage for reboot.
unload_nvidia_modules() {
  nvidia_modules_loaded || return 0
  local m
  for m in nvidia_drm nvidia_modeset nvidia_uvm nvidia_peermem nvidia; do
    rmmod "${m}" 2>/dev/null || true
  done
  ! nvidia_modules_loaded
}

purge_distro_nvidia() {
  [ "${HAVE_APT}" = 1 ] || return 0
  local pkgs
  pkgs="$(dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^(nvidia|libnvidia|libcuda|libglx-nvidia|libegl-nvidia|libgl1-nvidia|libgles-nvidia|firmware-nvidia|glx-alternative-nvidia|libnvcuvid|xserver-xorg-video-nvidia|cuda-drivers)/ {print $2}' | tr '\n' ' ')"
  if [ -n "${pkgs// /}" ]; then
    say "removing distro NVIDIA packages (they cannot coexist with the new driver)"
    # shellcheck disable=SC2086
    apt-get purge -y -qq ${pkgs} >/dev/null
  fi
}

ensure_build_prereqs() {
  [ "${HAVE_APT}" = 1 ] || { warn "apt not found - make sure dkms, a compiler and kernel headers are installed"; return 0; }
  local hdr="linux-headers-$(uname -r)"
  local need=()
  local pkg
  for pkg in dkms build-essential pkg-config "${hdr}"; do
    if ! dpkg-query -W -f='${Status}' "${pkg}" 2>/dev/null | grep -q 'install ok installed'; then
      need+=("${pkg}")
    fi
  done
  if [ "${#need[@]}" -eq 0 ]; then
    say "build prerequisites already installed (dkms, compiler, ${hdr})"
    apt-mark manual dkms build-essential >/dev/null 2>&1 || true
    return 0
  fi
  say "installing missing build prerequisites: ${need[*]}"
  if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
    marvinos_apt_update_soft
  else
    apt-get update -qq >/dev/null 2>&1 || true
  fi
  if ! apt-get install -y -qq "${need[@]}" >/dev/null; then
    die "could not install build tools (${need[*]}). Offline ISO should preseed dkms/build-essential/${hdr}."
  fi
  # Keep them: an earlier 'autoremove' of the purged distro driver took dkms with it.
  apt-mark manual dkms build-essential >/dev/null 2>&1 || true
}

blacklist_nouveau() {
  if ! grep -rqs '^blacklist nouveau' /etc/modprobe.d/; then
    printf 'blacklist nouveau\noptions nouveau modeset=0\n' >"${NOUVEAU_FILE}"
    NOUVEAU_BLACKLIST_CREATED=1
    say "blacklisted nouveau"
  fi
}

# Snapshot the current driver so package uninstall / marvinos-restore-nvidia-driver
# can put the previous stack back if setup's driver change goes sideways.
detect_driver_method() {
  if command -v nvidia-uninstall >/dev/null 2>&1 || [ -x /usr/bin/nvidia-installer ]; then
    echo runfile
  elif dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^(nvidia|libnvidia|cuda-drivers)/ { found=1 } END { exit !found }'; then
    echo apt
  elif [ -n "$(installed_driver_version || true)" ]; then
    echo unknown
  else
    echo none
  fi
}

snapshot_driver_state() {
  local method ver pkgs_file manifest run_copy self_dir
  mkdir -p "${BACKUP_DIR}"
  pkgs_file="${BACKUP_DIR}/packages.txt"
  manifest="${BACKUP_DIR}/manifest"
  ver="$(installed_driver_version || true)"
  method="$(detect_driver_method)"

  # Durable copy: package files under /opt and /usr/bin are gone after apt remove,
  # so postrm must be able to restore from this directory alone.
  self_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [ -f "${self_dir}/restore-nvidia-driver.sh" ]; then
    cp -a "${self_dir}/restore-nvidia-driver.sh" "${BACKUP_DIR}/restore-nvidia-driver.sh"
    chmod 0755 "${BACKUP_DIR}/restore-nvidia-driver.sh"
  fi

  : >"${pkgs_file}"
  dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^(nvidia|libnvidia|libcuda|libglx-nvidia|libegl-nvidia|libgl1-nvidia|libgles-nvidia|firmware-nvidia|glx-alternative-nvidia|libnvcuvid|xserver-xorg-video-nvidia|cuda-drivers)/ {print $2 "=" $3}' \
    >"${pkgs_file}" || true

  run_copy=""
  if [ "${method}" = "runfile" ] && [ -n "${ver}" ]; then
    local cand
    for cand in \
      "${CACHE_DIR}/NVIDIA-Linux-x86_64-${ver}.run" \
      /var/cache/marvinos/nvidia/NVIDIA-Linux-x86_64-"${ver}".run \
      /root/NVIDIA-Linux-x86_64-"${ver}".run
    do
      if [ -s "${cand}" ]; then
        cp -a "${cand}" "${BACKUP_DIR}/previous-NVIDIA-Linux-x86_64-${ver}.run" 2>/dev/null \
          && run_copy="${BACKUP_DIR}/previous-NVIDIA-Linux-x86_64-${ver}.run" \
          && break
      fi
    done
  fi

  cat >"${manifest}" <<EOF
# Pre-change NVIDIA driver snapshot written by ensure-nvidia-driver.sh
CREATED=$(date -u +%Y-%m-%dT%H:%M:%SZ)
PREV_VERSION=${ver:-}
PREV_METHOD=${method}
PREV_RUNFILE=${run_copy}
MARVINOS_ACTION=${ACTION}
MARVINOS_FLAVOR=${FLAVOR}
NOUVEAU_BLACKLIST_CREATED=0
PIN_CREATED=0
RESTORED=0
EOF
  say "snapshotted previous NVIDIA driver state to ${BACKUP_DIR} (restore: sudo marvinos-restore-nvidia-driver)"
}

finalize_snapshot_flags() {
  local manifest="${BACKUP_DIR}/manifest"
  [ -f "${manifest}" ] || return 0
  # Rewrite creation flags after apply helpers may have set them.
  {
    grep -vE '^(NOUVEAU_BLACKLIST_CREATED|PIN_CREATED)=' "${manifest}" || true
    echo "NOUVEAU_BLACKLIST_CREATED=${NOUVEAU_BLACKLIST_CREATED}"
    echo "PIN_CREATED=${PIN_CREATED}"
  } >"${manifest}.tmp"
  mv -f "${manifest}.tmp" "${manifest}"
}

latest_legacy_run_version() {
  # Newest R580.x that actually ships a Linux-x86_64 .run; pinned fallback if offline.
  local cands cand
  cands="$(curl -fsS -m 30 "${NV_DOWNLOAD_BASE}/" 2>/dev/null \
    | grep -oE "${LEGACY_MAX_MAJOR}\.[0-9]+(\.[0-9]+)?/" | tr -d / | sort -uV | tail -5 | sort -rV || true)"
  for cand in ${cands}; do
    if curl -fsI -m 20 "${NV_DOWNLOAD_BASE}/${cand}/NVIDIA-Linux-x86_64-${cand}.run" >/dev/null 2>&1; then
      echo "${cand}"
      return
    fi
  done
  echo "${LEGACY_RUN_FALLBACK}"
}

install_legacy_runfile() {
  [ "$(uname -m)" = "x86_64" ] || die "legacy (Maxwell/Pascal/Volta) driver install is only automated on x86_64"
  local ver run
  ver="$(latest_legacy_run_version)"
  run="${CACHE_DIR}/NVIDIA-Linux-x86_64-${ver}.run"
  mkdir -p "${CACHE_DIR}"
  if [ ! -s "${run}" ] || ! sh "${run}" --check >/dev/null 2>&1; then
    say "downloading NVIDIA ${ver} (proprietary, last branch supporting Maxwell/Pascal/Volta)"
    curl -fSL --retry 3 -o "${run}.part" "${NV_DOWNLOAD_BASE}/${ver}/NVIDIA-Linux-x86_64-${ver}.run" \
      || die "download of NVIDIA ${ver} failed"
    mv "${run}.part" "${run}"
  fi
  if [ "${1:-}" = "--download-only" ]; then
    say "NVIDIA ${ver} downloaded and verified (cached in ${CACHE_DIR})"
    return 0
  fi
  say "installing NVIDIA ${ver} with DKMS (this takes a few minutes)"
  if ! sh "${run}" --silent --dkms --no-questions --ui=none --no-x-check --no-nouveau-check >"${CACHE_DIR}/install-${ver}.log" 2>&1; then
    tail -20 "${CACHE_DIR}/install-${ver}.log" >&2 || true
    die "NVIDIA ${ver} installer failed (full log: ${CACHE_DIR}/install-${ver}.log)"
  fi
  if command -v dkms >/dev/null 2>&1 && ! dkms_has_nvidia; then
    warn "driver installed but DKMS is not tracking it - it will need re-installing after a kernel update"
  else
    say "driver ${ver} registered with DKMS (survives kernel updates)"
  fi
  # NVIDIA-repo driver packages would pull R590+, which cannot drive these GPUs.
  if [ ! -f "${PIN_FILE}" ]; then
    PIN_CREATED=1
  fi
  printf 'Package: nvidia-* libnvidia-* cuda-drivers* xserver-xorg-video-nvidia*\nPin: origin developer.download.nvidia.com\nPin-Priority: -1\n' >"${PIN_FILE}" 2>/dev/null || true
}

cuda_repo_distro() {
  local id ver like codename
  # shellcheck disable=SC1091
  . /etc/os-release
  id="${ID:-}"
  ver="${VERSION_ID:-}"
  like="${ID_LIKE:-}"
  codename="${VERSION_CODENAME:-}"
  case "${id}" in
    debian) echo "debian${ver%%.*}" ;;
    ubuntu) echo "ubuntu${ver//./}" ;;
    marvinos)
      # MarvinOS os-release uses ID=marvinos VERSION_ID=0.1; CUDA repos are Debian.
      case "${codename}" in
        bookworm) echo "debian12" ;;
        trixie|"") echo "debian13" ;;
        *)
          if [[ "${like}" == *debian* ]]; then
            echo "debian13"
          else
            echo ""
          fi
          ;;
      esac
      ;;
    *)
      if [[ "${like}" == *debian* ]]; then
        echo "debian13"
      else
        echo ""
      fi
      ;;
  esac
}

write_local_deb_packages() {
  local dir="$1" deb pkg ver arch
  : >"${dir}/Packages"
  shopt -s nullglob
  for deb in "${dir}"/*.deb; do
    pkg="$(dpkg-deb -f "${deb}" Package)"
    ver="$(dpkg-deb -f "${deb}" Version)"
    arch="$(dpkg-deb -f "${deb}" Architecture)"
    {
      echo "Package: ${pkg}"
      echo "Version: ${ver}"
      echo "Architecture: ${arch}"
      dpkg-deb -f "${deb}" Depends Pre-Depends Conflicts Breaks Replaces Provides \
        | sed '/^$/d'
      echo "Filename: ./$(basename "${deb}")"
      echo "Size: $(stat -c%s "${deb}")"
      echo "SHA256: $(sha256sum "${deb}" | awk '{print $1}')"
      echo
    } >>"${dir}/Packages"
  done
  shopt -u nullglob
  gzip -kf "${dir}/Packages"
}

# Install nvidia-open from a planted directory of .deb files only.
# Do not dpkg -i every file: the plant can contain conflicting alternatives
# such as nvidia-kernel-support and nvidia-installer-cleanup.
install_open_driver_from_debs() {
  local dir="$1"
  local repo list parts
  local -a debs=()
  local f
  shopt -s nullglob
  for f in "${dir}"/*.deb; do
    debs+=("${f}")
  done
  shopt -u nullglob
  [ "${#debs[@]}" -gt 0 ] || return 1
  say "installing nvidia-open from offline debs (${dir}, ${#debs[@]} package(s))"
  repo="$(mktemp -d /tmp/marvinos-nvdebs-XXXXXX)"
  cp -a "${dir}/." "${repo}/"
  if command -v apt-ftparchive >/dev/null 2>&1; then
    ( cd "${repo}" && apt-ftparchive packages . >Packages && gzip -kf Packages )
  else
    write_local_deb_packages "${repo}"
  fi
  list="/etc/apt/sources.list.d/marvinos-nvidia-offline.list"
  pin="/etc/apt/preferences.d/marvinos-nvidia-offline.pref"
  local cuda_off=""
  printf 'deb [trusted=yes] file:%s ./\n' "${repo}" >"${list}"
  printf 'Package: *\nPin: origin ""\nPin-Priority: 1001\n' >"${pin}"
  # Hide the CUDA repo so apt cannot choose an HTTP URI that --no-download
  # refuses even when the same .deb is in the local plant.
  shopt -s nullglob
  for cuda_list in /etc/apt/sources.list.d/cuda*.list /etc/apt/sources.list.d/cuda*.sources; do
    mv -f "${cuda_list}" "${cuda_list}.marvinos-offline-off"
    cuda_off=1
  done
  shopt -u nullglob
  restore_cuda_lists() {
    local f
    shopt -s nullglob
    for f in /etc/apt/sources.list.d/cuda*.marvinos-offline-off; do
      mv -f "${f}" "${f%.marvinos-offline-off}"
    done
    shopt -u nullglob
  }
  # Keep the host Debian sources so already-installed base packages satisfy
  # Depends. --no-download refuses a missing plant or uncached Debian dep.
  # Pages/CUDA update failures must not abort an otherwise local install.
  if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
    marvinos_apt_update_soft
  else
    apt-get update -qq || true
  fi
  if apt-get install -y --no-download --no-install-recommends nvidia-open; then
    restore_cuda_lists
    rm -f "${list}" "${pin}"
    rm -rf "${repo}"
    if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
      marvinos_apt_update_soft
    fi
    if nvidia_open_packages_configured; then
      return 0
    fi
    warn "offline nvidia debs installed but nvidia-kernel-open-dkms is not configured"
    return 1
  fi
  restore_cuda_lists
  rm -f "${list}" "${pin}"
  rm -rf "${repo}"
  warn "offline nvidia deb install failed in ${dir}"
  return 1
}

nvidia_open_packages_configured() {
  local status
  status="$(dpkg-query -W -f='${Status}' nvidia-kernel-open-dkms 2>/dev/null || true)"
  [ "${status}" = "install ok installed" ] || return 1
  status="$(dpkg-query -W -f='${Status}' nvidia-open 2>/dev/null || true)"
  [ "${status}" = "install ok installed" ] || return 1
  return 0
}

install_open_driver() {
  [ "${HAVE_APT}" = 1 ] || die "automatic driver install needs apt (Debian/Ubuntu); install an R${MIN_MAJOR}+ open driver manually"
  local distro arch debs_dir=""
  rm -f "${PIN_FILE}"

  # --- Prefer ISO / Calamares planted nvidia/debs (no NVIDIA network) ---
  if declare -F marvinos_offline_nvidia_debs_dir >/dev/null 2>&1; then
    debs_dir="$(marvinos_offline_nvidia_debs_dir 2>/dev/null || true)"
  fi
  if [ -z "${debs_dir}" ] && [ -d /var/cache/marvinos/nvidia/debs ]; then
    debs_dir="/var/cache/marvinos/nvidia/debs"
  fi
  if [ -n "${debs_dir}" ] && declare -F marvinos_offline_nvidia_debs_usable >/dev/null 2>&1; then
    if marvinos_offline_nvidia_debs_usable "${debs_dir}"; then
      if install_open_driver_from_debs "${debs_dir}"; then
        say "nvidia-open installed from offline plant (${debs_dir})"
        return 0
      fi
      warn "offline nvidia debs present but install failed; trying network CUDA repo"
    else
      warn "offline nvidia debs in ${debs_dir} are incomplete; need the full nvidia-open closure"
    fi
  elif [ -n "${debs_dir}" ] && compgen -G "${debs_dir}/*.deb" >/dev/null 2>&1; then
    if install_open_driver_from_debs "${debs_dir}"; then
      say "nvidia-open installed from offline plant (${debs_dir})"
      return 0
    fi
  fi

  # --- Network fallback (online installs) ---
  distro="$(cuda_repo_distro)"
  [ -n "${distro}" ] || die "unsupported distribution for the NVIDIA CUDA repo; install an R${MIN_MAJOR}+ driver manually"
  case "$(uname -m)" in x86_64) arch="x86_64" ;; aarch64) arch="sbsa" ;; *) die "unsupported CPU architecture $(uname -m)" ;; esac
  if ! ls /etc/apt/sources.list.d/cuda* >/dev/null 2>&1; then
    say "adding the NVIDIA CUDA apt repository (${distro}/${arch})"
    curl -fsSL -o /tmp/cuda-keyring.deb \
      "https://developer.download.nvidia.com/compute/cuda/repos/${distro}/${arch}/cuda-keyring_1.1-1_all.deb" \
      || die "could not fetch the CUDA repo keyring for ${distro}/${arch} (and no usable offline nvidia/debs/)"
    dpkg -i /tmp/cuda-keyring.deb >/dev/null
  fi
  if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
    marvinos_apt_update_soft
  else
    apt-get update -qq >/dev/null 2>&1 || true
  fi
  say "installing nvidia-open (open kernel modules, latest R${MIN_MAJOR}+ branch)"
  apt-get install -y nvidia-open >/dev/null \
    || die "apt could not install nvidia-open (offline plant missing and network/CUDA repo failed)"
}

# ------------------------------------------------------------------------- apply
snapshot_driver_state
blacklist_nouveau
stop_gpu_services
purge_distro_nvidia
if [ "${FLAVOR}" = "proprietary" ]; then
  ensure_build_prereqs
  if ! unload_nvidia_modules; then
    # The running display session still holds the old kernel modules, so the .run
    # installer cannot proceed now. Everything is staged (old distro driver purged,
    # nouveau blacklisted, build tools present, installer cached); after a reboot no
    # NVIDIA module is loaded and re-running this script completes the install.
    install_legacy_runfile --download-only
    finalize_snapshot_flags
    allow_nvidia_modules
    command -v update-initramfs >/dev/null 2>&1 && update-initramfs -u >/dev/null 2>&1 || true
    warn "the old NVIDIA kernel modules are in use by the running desktop session and cannot be unloaded"
    warn "the old driver is now removed; the desktop will use basic (non-NVIDIA) graphics after the reboot until the install finishes"
    say "REBOOT REQUIRED, then re-run: sudo marvinos-setup   (it will install NVIDIA ${LEGACY_MAX_MAJOR} on the clean boot)"
    say "(alternative without a reboot: switch to a text console with Ctrl+Alt+F3, log in, run 'sudo systemctl isolate multi-user.target', then 'sudo marvinos-setup')"
    say "to undo the staged driver removal without finishing setup: sudo marvinos-restore-nvidia-driver"
    exit 10
  fi
  install_legacy_runfile
else
  ensure_build_prereqs
  install_open_driver
fi
finalize_snapshot_flags
allow_nvidia_modules
clear_grub_nvidia_blacklist
command -v update-initramfs >/dev/null 2>&1 && update-initramfs -u >/dev/null 2>&1 || true
if [ "${FLAVOR}" = "open" ] && ! nvidia_open_packages_configured; then
  die "nvidia-open install finished without a configured nvidia-kernel-open-dkms package"
fi
if secure_boot_enabled; then
  prepare_secure_boot_mok || warn "Secure Boot is enabled; enroll the DKMS signing key before nvidia-smi can work"
fi

say "NVIDIA driver ${ACTION} complete - REBOOT REQUIRED, then re-run: sudo marvinos-setup"
say "to put the previous driver back later: sudo marvinos-restore-nvidia-driver (also runs on apt purge)"
exit 10
