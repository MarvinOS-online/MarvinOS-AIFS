#!/usr/bin/env bash
# Purge FSI SQLite + Qdrant collection for a clean multi-user reindex.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi
set -a
# shellcheck disable=SC1091
source /etc/marvinos/system.env
set +a

echo "Stopping indexers + file-api briefly…"
systemctl stop marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service marvinos-file-api.service || true

DB="${FSI_DB_PATH:-/var/lib/marvinos/indexer/fsi.db}"
echo "Removing ${DB}*"
rm -f "${DB}" "${DB}-wal" "${DB}-shm" || true

COLLECTION="${QDRANT_COLLECTION:-marvinos_files}"
KEY="${QDRANT_API_KEY:-}"
if [ -z "${KEY}" ] && [ -n "${QDRANT_API_KEY_FILE:-}" ] && [ -f "${QDRANT_API_KEY_FILE}" ]; then
  KEY="$(tr -d ' \t\r\n' <"${QDRANT_API_KEY_FILE}" || true)"
fi
if [ -z "${KEY}" ] && [ -f /etc/marvinos/secrets/qdrant.api-key ]; then
  KEY="$(tr -d ' \t\r\n' </etc/marvinos/secrets/qdrant.api-key || true)"
fi
echo "Deleting Qdrant collection ${COLLECTION}"
if [ -n "${KEY}" ]; then
  curl -sS -X DELETE -H "api-key: ${KEY}" \
    "http://127.0.0.1:6333/collections/${COLLECTION}" || true
else
  curl -sS -X DELETE "http://127.0.0.1:6333/collections/${COLLECTION}" || true
fi

echo "Starting services for reindex…"
systemctl start marvinos-file-api.service marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service
echo "Reindex started (SCAN_ROOTS=${SCAN_ROOTS:-/home})."
