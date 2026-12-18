#!/usr/bin/env bash
# Check whether critical MarvinOS paths sit on LUKS-encrypted volumes.
# Default: warn and exit 0 when unencrypted (setup must not abort).
# --detect: warn and exit 1 when unencrypted (flag for callers; not fatal to setup).
# --strict: exit 2 when unencrypted — only for opt-in MARVINOS_LUKS_STRICT=1;
# never use --strict from unattended first-boot / install-systemd mid-setup.
set -euo pipefail

STRICT=0
DETECT=0
QUIET_OK=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --strict) STRICT=1 ;;
    --detect) DETECT=1 ;;
    --quiet-ok) QUIET_OK=1 ;;
  esac
  shift
done

DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
PATHS=("/" "/var/lib/marvinos" "/home" "${DATA_ROOT}")

has_luks_backing() {
  local raw_path="$1"
  local probe
  probe="$(realpath -m "${raw_path}" 2>/dev/null || echo "${raw_path}")"
  while [ ! -e "${probe}" ] && [ "${probe}" != "/" ]; do
    probe="$(dirname "${probe}")"
  done
  local src
  src="$(findmnt -no SOURCE -T "${probe}" 2>/dev/null | head -n1 || true)"
  # Strip btrfs subvolume suffix like /dev/mapper/vg-root[@]
  src="${src%%\[*}"
  if [ -z "${src}" ] || [[ "${src}" != /dev/* ]]; then
    echo "unknown(${src:-none})"
    return 1
  fi
  if lsblk -srno FSTYPE "${src}" 2>/dev/null | grep -qi '^crypto_LUKS$'; then
    echo "${src}"
    return 0
  fi
  if command -v cryptsetup >/dev/null 2>&1; then
    local dm
    while IFS= read -r dm; do
      [ -n "${dm}" ] || continue
      if cryptsetup status "${dm}" 2>/dev/null | grep -qi 'type:[[:space:]]*LUKS'; then
        echo "${src}"
        return 0
      fi
    done < <(lsblk -srno NAME,TYPE "${src}" 2>/dev/null | awk '$2=="crypt"{print $1}')
  fi
  echo "${src}"
  return 1
}

unencrypted=()
verified=()
seen_probes=()

for p in "${PATHS[@]}"; do
  [ -n "${p}" ] || continue
  probe="$(realpath -m "${p}" 2>/dev/null || echo "${p}")"
  skip=0
  for s in "${seen_probes[@]:-}"; do
    if [ "${s}" = "${probe}" ]; then
      skip=1
      break
    fi
  done
  [ "${skip}" -eq 1 ] && continue
  seen_probes+=("${probe}")

  src=""
  if src="$(has_luks_backing "${probe}")"; then
    verified+=("${probe}")
  else
    unencrypted+=("${probe} (device: ${src})")
  fi
done

if [ "${#unencrypted[@]}" -eq 0 ]; then
  if [ "${QUIET_OK}" -eq 0 ]; then
    echo "==> Disk encryption: LUKS verified on ${verified[*]}"
  fi
  exit 0
fi

cat >&2 <<EOF

========================================================================
WARNING: LUKS disk encryption was NOT detected on:
$(printf '  - %s\n' "${unencrypted[@]}")

The developer highly recommends that MarvinOS only be used on machines
where the drive has LUKS encryption. Any endpoint that does not have
LUKS encryption represents a potential vulnerability (indexed text,
databases, embeddings, and fleet credentials may sit unencrypted).
========================================================================

EOF

if [ "${STRICT}" -eq 1 ]; then
  exit 2
fi
if [ "${DETECT}" -eq 1 ]; then
  exit 1
fi
exit 0
