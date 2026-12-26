#!/usr/bin/env bash
# Move the MarvinOS indexer databases out of the data root (which may live under a
# user's /home) into /var/lib/marvinos/indexer, owned by root:marvinos and closed to
# every other account. The index describes files from ALL users, so it must never
# sit in one user's home directory.
#
# Moved (only the databases and queued vectors, not config/logs/prompts):
#   fsi.db(+wal/shm)  sync_state.db(+wal/shm)  replicas/  rag_pending_upserts/
# Legacy Open WebUI data (webui.db) is moved to /var/lib/marvinos/open-webui if present.
#
# Safe to re-run: nothing to move -> it only re-applies permissions and env values.
# Nothing is deleted from the old location until the copy has been compared byte for byte.
#
#   sudo /opt/marvinos/native/bin/migrate-db-to-varlib.sh
#   sudo /opt/marvinos/native/bin/migrate-db-to-varlib.sh --perms-only
#   MARVINOS_DB_MIGRATE_RESTART=0   leave the services stopped (installer restarts them)
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

ENV_SYS="${MARVINOS_SYSTEM_ENV:-/etc/marvinos/system.env}"
NEW_DB_DIR="${MARVINOS_DB_DIR:-/var/lib/marvinos/indexer}"
RESTART="${MARVINOS_DB_MIGRATE_RESTART:-1}"
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
# Test hook: do not stop or start any service (used for dry runs on scratch data).
NO_SERVICES="${MARVINOS_DB_MIGRATE_NO_SERVICES:-0}"

env_value() {
  # env_value FILE KEY -> value without quotes (empty if missing)
  [ -f "$1" ] || return 0
  grep -E "^$2=" "$1" | head -n1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' || true
}

DATA_ROOT="${MARVINOS_DATA_ROOT:-$(env_value "${ENV_SYS}" MARVINOS_DATA_ROOT)}"
DATA_ROOT="${DATA_ROOT:-/opt/MarvinOS_Data}"
OLD_DB_DIR="${DATA_ROOT}/indexer"

DB_NAMES=(fsi.db fsi.db-wal fsi.db-shm sync_state.db sync_state.db-wal sync_state.db-shm replicas rag_pending_upserts)
DB_UNITS=(
  marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service
  marvinos-file-api.service marvinos-ranker.service marvinos-context-builder.service
  marvinos-fleet-sync.service marvinos-peer-gateway.service
)

set_kv() {
  # set_kv FILE KEY VALUE [quote] : replace or append KEY=VALUE
  local file="$1" key="$2" value="$3" quote="${4:-}"
  [ -f "${file}" ] || return 0
  local line="${key}=${value}"
  [ -n "${quote}" ] && line="${key}=\"${value}\""
  if grep -qE "^${key}=" "${file}"; then
    sed -i "s|^${key}=.*|${line//|/\\|}|" "${file}"
  else
    printf '%s\n' "${line}" >> "${file}"
  fi
}

harden_db_dir() {
  # Keep the all-user index closed to accounts outside root/marvinos.
  # Desktop users are often in group marvinos, so group stays read-only.
  # The peer gateway runs as user marvinos and must write SQLite/WAL files;
  # grant that one account write with an ACL instead of group write.
  install -d -o root -g marvinos -m 0750 "${NEW_DB_DIR}"
  chown -R root:marvinos "${NEW_DB_DIR}"
  find "${NEW_DB_DIR}" -type d -exec chmod 0750 {} +
  find "${NEW_DB_DIR}" -type f -exec chmod 0640 {} +
  if ! command -v setfacl >/dev/null 2>&1; then
    echo "ERROR: setfacl is required so the marvinos gateway can write indexer databases." >&2
    exit 1
  fi
  find "${NEW_DB_DIR}" -type d -exec setfacl -m u:marvinos:rwx,d:u:marvinos:rwx,d:g::r-x,d:m::rwx,d:o::--- {} +
  find "${NEW_DB_DIR}" -type f -exec setfacl -m u:marvinos:rw,m::rw {} +
}

update_env_files() {
  set_kv "${ENV_SYS}" INDEXER_DATA_DIR "${NEW_DB_DIR}"
  set_kv "${ENV_SYS}" FSI_DB_PATH "${NEW_DB_DIR}/fsi.db"
  set_kv "${STACK_ROOT}/native/env/native.env" INDEXER_DATA_DIR "${NEW_DB_DIR}" quote
  set_kv "${STACK_ROOT}/native/env/native.env" FSI_DB_PATH "${NEW_DB_DIR}/fsi.db" quote
}

if ! id marvinos >/dev/null 2>&1; then
  useradd --system --home "${DATA_ROOT}" --shell /usr/sbin/nologin marvinos
fi

if [ "${1:-}" = "--perms-only" ]; then
  echo "==> Re-applying indexer database permissions in ${NEW_DB_DIR}"
  harden_db_dir
  exit 0
fi

real_old="$(readlink -f "${OLD_DB_DIR}" 2>/dev/null || echo "${OLD_DB_DIR}")"
real_new="$(readlink -f "${NEW_DB_DIR}" 2>/dev/null || echo "${NEW_DB_DIR}")"

need_move=0
if [ "${real_old}" != "${real_new}" ] && [ -d "${OLD_DB_DIR}" ]; then
  for n in "${DB_NAMES[@]}"; do
    [ -e "${OLD_DB_DIR}/${n}" ] && need_move=1
  done
fi
LEGACY_WEBUI="${DATA_ROOT}/open-webui"
need_webui=0
[ -f "${LEGACY_WEBUI}/webui.db" ] && need_webui=1

if [ "${need_move}" = "0" ] && [ "${need_webui}" = "0" ]; then
  echo "==> Databases already live in ${NEW_DB_DIR}; re-applying permissions"
  harden_db_dir
  update_env_files
  exit 0
fi

echo "==> Moving MarvinOS databases to ${NEW_DB_DIR}"
echo "    from: ${OLD_DB_DIR}"

# Refuse to guess when both locations hold a database: that would overwrite one of them.
if [ "${need_move}" = "1" ] && [ -f "${OLD_DB_DIR}/fsi.db" ] && [ -f "${NEW_DB_DIR}/fsi.db" ]; then
  if ! cmp -s "${OLD_DB_DIR}/fsi.db" "${NEW_DB_DIR}/fsi.db"; then
    echo "ERROR: ${OLD_DB_DIR}/fsi.db and ${NEW_DB_DIR}/fsi.db both exist and differ." >&2
    echo "       Keep the one you want, move the other aside, and re-run." >&2
    exit 1
  fi
fi

# Space check: the copy needs room for everything being moved.
need_kb=0
for n in "${DB_NAMES[@]}"; do
  [ -e "${OLD_DB_DIR}/${n}" ] && need_kb=$((need_kb + $(du -sk "${OLD_DB_DIR}/${n}" | cut -f1)))
done
mkdir -p "$(dirname "${NEW_DB_DIR}")"
avail_kb="$(df -Pk "$(dirname "${NEW_DB_DIR}")" | awk 'NR==2 {print $4}')"
if [ "${need_kb}" -gt $((avail_kb - 2097152)) ]; then
  echo "ERROR: need ~$((need_kb / 1024)) MiB under $(dirname "${NEW_DB_DIR}"), only $((avail_kb / 1024)) MiB free." >&2
  exit 1
fi

# Stop everything that has the databases open; remember what was running.
was_active=()
if [ "${need_move}" = "1" ]; then
  if [ "${NO_SERVICES}" != "1" ]; then
    for u in "${DB_UNITS[@]}"; do
      if systemctl is-active --quiet "${u}" 2>/dev/null; then
        was_active+=("${u}")
      fi
    done
  fi
  if [ "${#was_active[@]}" -gt 0 ]; then
    echo "==> Stopping: ${was_active[*]}"
    systemctl stop "${was_active[@]}"
  fi
  if command -v fuser >/dev/null 2>&1 && [ -f "${OLD_DB_DIR}/fsi.db" ]; then
    if fuser -s "${OLD_DB_DIR}/fsi.db" 2>/dev/null; then
      echo "ERROR: something still has ${OLD_DB_DIR}/fsi.db open; not moving." >&2
      fuser -v "${OLD_DB_DIR}/fsi.db" >&2 || true
      if [ "${#was_active[@]}" -gt 0 ]; then systemctl start "${was_active[@]}" || true; fi
      exit 1
    fi
  fi
fi

harden_db_dir

if [ "${need_move}" = "1" ]; then
  for n in "${DB_NAMES[@]}"; do
    src="${OLD_DB_DIR}/${n}"
    [ -e "${src}" ] || continue
    echo "==> Copying ${n} ($(du -sh "${src}" | cut -f1))"
    if [ -d "${src}" ]; then
      rsync -a "${src}/" "${NEW_DB_DIR}/${n}/"
    else
      rsync -a "${src}" "${NEW_DB_DIR}/${n}"
    fi
  done

  echo "==> Verifying the copy byte for byte"
  for n in "${DB_NAMES[@]}"; do
    src="${OLD_DB_DIR}/${n}"
    [ -e "${src}" ] || continue
    if [ -d "${src}" ]; then
      diff -rq "${src}" "${NEW_DB_DIR}/${n}" >/dev/null || { echo "ERROR: ${n} differs after copy; old data left in place." >&2; exit 1; }
    else
      cmp -s "${src}" "${NEW_DB_DIR}/${n}" || { echo "ERROR: ${n} differs after copy; old data left in place." >&2; exit 1; }
    fi
  done
fi

harden_db_dir

if [ "${need_move}" = "1" ]; then
  echo "==> Removing the old copies from ${OLD_DB_DIR}"
  for n in "${DB_NAMES[@]}"; do
    rm -rf "${OLD_DB_DIR:?}/${n}"
  done
fi

if [ "${need_webui}" = "1" ]; then
  WEBUI_DEST="$(dirname "${NEW_DB_DIR}")/open-webui"
  echo "==> Moving legacy Open WebUI data to ${WEBUI_DEST}"
  install -d -o root -g marvinos -m 0750 "${WEBUI_DEST}"
  rsync -a "${LEGACY_WEBUI}/" "${WEBUI_DEST}/"
  diff -rq "${LEGACY_WEBUI}" "${WEBUI_DEST}" >/dev/null \
    || { echo "ERROR: open-webui copy differs; old data left in place." >&2; exit 1; }
  chown -R root:marvinos "${WEBUI_DEST}"
  find "${WEBUI_DEST}" -type d -exec chmod 0750 {} +
  find "${WEBUI_DEST}" -type f -exec chmod 0640 {} +
  rm -rf "${LEGACY_WEBUI:?}"
fi

update_env_files

echo "==> Databases now in ${NEW_DB_DIR} (root:marvinos, 0750/0640, marvinos write ACL)"
if [ "${RESTART}" = "1" ]; then
  if [ "${#was_active[@]}" -gt 0 ]; then
    systemctl daemon-reload
    echo "==> Restarting: ${was_active[*]}"
    systemctl start "${was_active[@]}"
  fi
else
  echo "    Services left stopped; the installer restarts them next."
fi
echo "==> migrate-db-to-varlib complete"
