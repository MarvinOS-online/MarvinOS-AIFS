#!/usr/bin/env bash
# Best-effort restore of the NVIDIA driver state snapshotted before MarvinOS
# changed it (see ensure-nvidia-driver.sh). Invoked by package postrm or manually:
#   sudo marvinos-restore-nvidia-driver
#   sudo /opt/marvinos/native/bin/restore-nvidia-driver.sh
set -euo pipefail

for _p in /usr/local/sbin /usr/sbin /sbin; do
  case ":${PATH}:" in
    *":${_p}:"*) ;;
    *) [ -d "${_p}" ] && PATH="${PATH}:${_p}" ;;
  esac
done
export PATH

BACKUP_DIR="${MARVINOS_NVIDIA_BACKUP_DIR:-/var/lib/marvinos/nvidia-driver-backup}"
MANIFEST="${BACKUP_DIR}/manifest"
PKGS_FILE="${BACKUP_DIR}/packages.txt"
PIN_FILE="/etc/apt/preferences.d/marvinos-nvidia-legacy.pref"
NOUVEAU_FILE="/etc/modprobe.d/marvinos-blacklist-nouveau.conf"

say() { echo "[nvidia-restore] $*"; }
warn() { echo "[nvidia-restore] WARNING: $*" >&2; }
die() { echo "[nvidia-restore] ERROR: $*" >&2; exit 1; }

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  sed -n '2,6p' "$0" | sed 's/^# \?//'
  exit 0
fi

[ "$(id -u)" -eq 0 ] || die "run as root (sudo marvinos-restore-nvidia-driver)"

if [ ! -f "${MANIFEST}" ]; then
  say "no driver backup at ${BACKUP_DIR} — nothing to restore"
  exit 0
fi

# shellcheck disable=SC1090
. "${MANIFEST}"

if [ "${RESTORED:-0}" = "1" ] && [ "${1:-}" != "--force" ]; then
  say "snapshot already marked restored (${CREATED:-unknown}); pass --force to run again"
  exit 0
fi

say "restoring pre-MarvinOS NVIDIA state (snapshot ${CREATED:-unknown})"
say "  previous version: ${PREV_VERSION:-none}"
say "  previous method:  ${PREV_METHOD:-unknown}"
say "  MarvinOS action:  ${MARVINOS_ACTION:-unknown}"

export DEBIAN_FRONTEND=noninteractive
HAVE_APT=0
command -v apt-get >/dev/null 2>&1 && HAVE_APT=1

stop_gpu_services() {
  local units unit
  local -a marvinos_units=()
  # Discover MarvinOS services at runtime so new units are included automatically.
  # Never restart marvinos-setup-firstboot: that unit may be running setup.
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
    say "restarting MarvinOS services except marvinos-setup-firstboot"
    systemctl restart "${marvinos_units[@]}" 2>/dev/null || true
  fi
  units="$(systemctl list-units --all --plain --no-legend 'ollama*' 'nvidia-persistenced*' 'nvidia-powerd*' 2>/dev/null | awk '{print $1}' | grep -E '\.service$' || true)"
  if [ -n "${units}" ]; then
    say "stopping GPU consumers"
    # shellcheck disable=SC2086
    systemctl stop ${units} 2>/dev/null || true
  fi
}

unload_nvidia_modules() {
  local m
  for m in nvidia_drm nvidia_modeset nvidia_uvm nvidia_peermem nvidia; do
    rmmod "${m}" 2>/dev/null || true
  done
}

purge_current_nvidia_apt() {
  [ "${HAVE_APT}" = 1 ] || return 0
  local pkgs
  pkgs="$(dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^(nvidia|libnvidia|libcuda|libglx-nvidia|libegl-nvidia|libgl1-nvidia|libgles-nvidia|firmware-nvidia|glx-alternative-nvidia|libnvcuvid|xserver-xorg-video-nvidia|cuda-drivers)/ {print $2}' | tr '\n' ' ')"
  if [ -n "${pkgs// /}" ]; then
    say "removing current NVIDIA apt packages"
    # shellcheck disable=SC2086
    apt-get purge -y -qq ${pkgs} >/dev/null 2>&1 || apt-get purge -y ${pkgs} || true
    apt-get autoremove -y -qq >/dev/null 2>&1 || true
  fi
}

uninstall_runfile() {
  if command -v nvidia-uninstall >/dev/null 2>&1; then
    say "running nvidia-uninstall (runfile driver)"
    nvidia-uninstall --silent --no-questions --ui=none >/dev/null 2>&1 \
      || nvidia-uninstall --silent >/dev/null 2>&1 \
      || warn "nvidia-uninstall reported errors (continuing)"
  elif [ -x /usr/bin/nvidia-installer ]; then
    warn "nvidia-uninstall missing; left runfile driver in place — remove manually if needed"
  fi
}

reinstall_saved_packages() {
  [ "${HAVE_APT}" = 1 ] || return 1
  [ -f "${PKGS_FILE}" ] || return 1
  local specs=() line name ver
  while IFS= read -r line || [ -n "${line}" ]; do
    [ -z "${line}" ] && continue
    [[ "${line}" == \#* ]] && continue
    name="${line%%=*}"
    ver="${line#*=}"
    [ -z "${name}" ] && continue
    if [ -n "${ver}" ] && [ "${ver}" != "${name}" ]; then
      specs+=("${name}=${ver}")
    else
      specs+=("${name}")
    fi
  done < "${PKGS_FILE}"
  if [ "${#specs[@]}" -eq 0 ]; then
    return 1
  fi
  say "reinstalling ${#specs[@]} previously recorded NVIDIA package(s) via apt"
  # Soft update: unreachable Pages (marvinos-aifs) must not abort restore.
  if [ -f /opt/marvinos/native/bin/offline-bundle-paths.sh ]; then
    # shellcheck disable=SC1091
    source /opt/marvinos/native/bin/offline-bundle-paths.sh
  fi
  if declare -F marvinos_apt_update_soft >/dev/null 2>&1; then
    marvinos_apt_update_soft
  else
    apt-get update -qq >/dev/null 2>&1 || true
  fi
  if ! apt-get install -y --allow-downgrades "${specs[@]}" >/dev/null 2>&1; then
    warn "exact-version reinstall failed; trying package names only"
    local names=()
    for s in "${specs[@]}"; do names+=("${s%%=*}"); done
    apt-get install -y --allow-downgrades "${names[@]}" >/dev/null 2>&1 \
      || apt-get install -y "${names[@]}" \
      || { warn "apt could not restore previous NVIDIA packages"; return 1; }
  fi
  return 0
}

stop_gpu_services
unload_nvidia_modules || warn "could not unload all NVIDIA modules (display session may hold them)"

# Tear down what MarvinOS installed.
uninstall_runfile
purge_current_nvidia_apt

restored=0
case "${PREV_METHOD:-}" in
  apt|distro)
    if reinstall_saved_packages; then
      restored=1
    fi
    ;;
  runfile)
    if [ -n "${PREV_RUNFILE:-}" ] && [ -s "${PREV_RUNFILE}" ]; then
      say "reinstalling previous runfile driver from ${PREV_RUNFILE}"
      if sh "${PREV_RUNFILE}" --silent --dkms --no-questions --ui=none --no-x-check --no-nouveau-check \
        >"${BACKUP_DIR}/restore-runfile.log" 2>&1; then
        restored=1
      else
        warn "previous runfile reinstall failed (see ${BACKUP_DIR}/restore-runfile.log)"
      fi
    elif reinstall_saved_packages; then
      restored=1
    else
      warn "no cached previous runfile and no apt package list to restore"
    fi
    ;;
  none|"")
    say "no prior NVIDIA driver was recorded — left system without an NVIDIA driver"
    restored=1
    ;;
  *)
    reinstall_saved_packages && restored=1 || true
    ;;
esac

# Undo MarvinOS-only knobs when we created them.
if [ "${NOUVEAU_BLACKLIST_CREATED:-0}" = "1" ] && [ -f "${NOUVEAU_FILE}" ]; then
  rm -f "${NOUVEAU_FILE}"
  say "removed ${NOUVEAU_FILE}"
fi
if [ "${PIN_CREATED:-0}" = "1" ] && [ -f "${PIN_FILE}" ]; then
  rm -f "${PIN_FILE}"
  say "removed ${PIN_FILE}"
fi

command -v update-initramfs >/dev/null 2>&1 && update-initramfs -u >/dev/null 2>&1 || true

mark_restored() {
  local status="$1"
  if [ -f "${MANIFEST}" ]; then
    {
      grep -vE '^(RESTORED|RESTORED_AT)=' "${MANIFEST}" || true
      echo "RESTORED=${status}"
      echo "RESTORED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    } >"${MANIFEST}.tmp"
    mv -f "${MANIFEST}.tmp" "${MANIFEST}"
  fi
}

if [ "${restored}" = 1 ]; then
  mark_restored 1
  say "restore finished — REBOOT REQUIRED before the previous (or cleared) driver is fully active"
  say "backup kept at ${BACKUP_DIR} for reference"
  exit 0
fi

mark_restored 0
warn "could not fully restore the previous driver automatically"
warn "manual recovery: reinstall your preferred NVIDIA driver, then reboot"
warn "backup files remain in ${BACKUP_DIR}"
exit 2
