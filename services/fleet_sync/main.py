"""MarvinOS Fleet Sync Daemon — async SQLite + Qdrant replication & roster sync.

Runs on every Fleet Group member:
  - Thin clients: refreshes the signed Fleet Roster and pushes small bounded
    SQLite delta batches to the lightest healthy thick node (never pulls peers'
    replicas, keeping RAM and disk footprint tiny).
  - Thick clients: pulls SQLite replicas (snapshot bootstrap + incremental
    deltas) and Qdrant collections (native snapshot bootstrap + oplog deltas)
    from all other thick peers so every thick node holds the full fleet dataset
    with zero Raft quorum lockouts.
"""

from __future__ import annotations

import gzip
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir() and str(_COMMON_ROOT) not in sys.path:
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common import fleet_roster, fleet_router, fleet_sync_state  # noqa: E402
from marvinos_common.config import get_settings  # noqa: E402
from marvinos_common.db import FSIRepository  # noqa: E402
from marvinos_common.util import setup_logging  # noqa: E402

SYNC_INTERVAL_SEC = max(5.0, float(os.environ.get("MARVINOS_FLEET_SYNC_INTERVAL", "15")))
THIN_PUSH_BATCH = max(25, min(250, int(os.environ.get("MARVINOS_THIN_SQL_PUSH_BATCH", "100"))))
THIN_PUSH_MAX_BATCHES = max(1, int(os.environ.get("MARVINOS_THIN_SQL_PUSH_MAX_BATCHES", "5")))
THICK_DELTA_BATCH = max(50, min(500, int(os.environ.get("MARVINOS_THICK_SQL_DELTA_BATCH", "250"))))
SNAPSHOT_ROW_THRESHOLD = max(100, int(os.environ.get("MARVINOS_SQL_SNAPSHOT_THRESHOLD", "500")))
RAG_SNAPSHOT_MAX_POINTS = max(1000, int(os.environ.get("MARVINOS_RAG_SNAPSHOT_MAX_POINTS", "25000")))
RAG_SCROLL_BATCH_LIMIT = max(16, min(128, int(os.environ.get("MARVINOS_RAG_SCROLL_BATCH", "64"))))
RAG_SCROLL_BATCHES_PER_TICK = max(1, int(os.environ.get("MARVINOS_RAG_SCROLL_BATCHES_PER_TICK", "12")))

LOCAL_QDRANT = os.environ.get("MARVINOS_LOCAL_QDRANT", "http://127.0.0.1:6333").rstrip("/")


def _resolve_qdrant_key() -> str:
    try:
        from marvinos_common import secrets_store

        return secrets_store.resolve_qdrant_api_key(
            inline=os.environ.get("QDRANT_API_KEY"),
            key_file=os.environ.get("QDRANT_API_KEY_FILE"),
        )
    except Exception:
        return (os.environ.get("QDRANT_API_KEY") or "").strip()


LOCAL_QDRANT_KEY = _resolve_qdrant_key()


class FleetSyncDaemon:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.settings.ensure_dirs()
        self.log = setup_logging(self.settings.logs_dir, "fleet_sync")
        self.repo = FSIRepository(self.settings.db_path)
        self.repo.init_db()
        self.store = fleet_sync_state.SyncStateStore()
        self.stop_event = threading.Event()
        self.thin = self.settings.is_thin_mode()

    def _local_node_id(self) -> str:
        return fleet_roster.my_node_id() or fleet_sync_state.safe_id(socket.gethostname())

    def _local_collection(self) -> str:
        return fleet_roster.my_collection() or str(self.settings.qdrant_collection or "marvinos_files")

    def _qdrant_headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if LOCAL_QDRANT_KEY:
            h["api-key"] = LOCAL_QDRANT_KEY
        return h

    def _auth_headers(self) -> dict[str, str]:
        tok = fleet_roster.my_fleet_token()
        return {"Authorization": f"Bearer {tok}"} if tok else {}

    # ------------------------------------------------------------------
    # Roster sync (needed especially on thin clients which don't run gateway)
    # ------------------------------------------------------------------

    def sync_roster(self) -> None:
        if not fleet_roster.is_fleet_member():
            return
        headers = self._auth_headers()
        if not headers:
            return
        for m in fleet_roster.active_thick_members(exclude_self=True):
            url = str(m.get("url") or "").rstrip("/")
            if not url:
                continue
            try:
                with httpx.Client(timeout=8.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                    r = client.get(f"{url}/peer/fleet/roster", headers=headers)
                if r.status_code == 200:
                    updated, reason = fleet_roster.merge_signed_roster(r.json())
                    if updated:
                        self.log.info(f"fleet roster synced from {m.get('name')}: {reason}")
            except Exception:
                continue

    # ------------------------------------------------------------------
    # Thin client: push local SQLite deltas to lightest healthy thick node
    # ------------------------------------------------------------------

    def _thin_cursor_for_gateway(
        self, gw_base: str, my_nid: str, headers: dict[str, str]
    ) -> tuple[int, int]:
        """Return (seq, after_id) for ``gw_base``, initializing from peer watermarks on first failover."""
        seq_key = f"thin_push_seq:{gw_base}"
        id_key = f"thin_push_id:{gw_base}"
        raw_seq = self.store.get_kv(seq_key, "")
        raw_id = self.store.get_kv(id_key, "")
        if raw_seq != "" and raw_id != "":
            return int(raw_seq), int(raw_id)

        # First push to this thick gateway (e.g. failover after primary shut down):
        # query what it already holds for us so we fill any gap cleanly with zero missing rows.
        try:
            with httpx.Client(timeout=8.0, verify=fleet_roster.peer_ssl_verify(gw_base)) as client:
                r = client.get(f"{gw_base}/peer/sync/watermarks", headers=headers)
            if r.status_code == 200:
                info = ((r.json() or {}).get("sql") or {}).get(my_nid) or {}
                w_seq = int(info.get("seq") or 0)
                w_id = int(info.get("after_id") or 0)
                self.store.set_kv(seq_key, str(w_seq))
                self.store.set_kv(id_key, str(w_id))
                return w_seq, w_id
        except Exception:
            pass
        return 0, 0

    def thin_push_sql(self) -> None:
        if not fleet_roster.is_fleet_member():
            return
        my_nid = self._local_node_id()
        targets = [
            ep for ep in fleet_router.rank_endpoints("sql") if not ep.is_local and ep.gateway_base
        ]
        if not targets:
            return

        # Pick the lightest reachable thick node and push starting from what THAT node holds.
        for ep in targets:
            if self.stop_event.is_set():
                return
            gw = ep.gateway_base.rstrip("/")
            cur_seq, cur_id = self._thin_cursor_for_gateway(gw, my_nid, ep.headers)
            seq_key = f"thin_push_seq:{gw}"
            id_key = f"thin_push_id:{gw}"
            pushed_total = 0
            gw_failed = False
            for _ in range(THIN_PUSH_MAX_BATCHES):
                if self.stop_event.is_set():
                    break
                rows = self.repo.export_delta_rows(
                    since_seq=cur_seq, after_id=cur_id, limit=THIN_PUSH_BATCH
                )
                if not rows:
                    break
                try:
                    with httpx.Client(timeout=30.0, verify=fleet_roster.peer_ssl_verify(gw)) as client:
                        resp = client.post(
                            f"{gw}/peer/sync/sql/push",
                            headers=ep.headers,
                            json={"node_id": my_nid, "rows": rows},
                        )
                    if resp.status_code == 200:
                        fleet_router.mark_healthy(gw)
                        cur_seq = int(rows[-1]["sync_seq"])
                        cur_id = int(rows[-1]["id"])
                        self.store.set_kv(seq_key, str(cur_seq))
                        self.store.set_kv(id_key, str(cur_id))
                        self.store.set_kv("thin_push_seq", str(cur_seq))
                        self.store.set_kv("thin_push_id", str(cur_id))
                        pushed_total += len(rows)
                    else:
                        fleet_router.mark_failed(gw)
                        gw_failed = True
                        break
                except Exception as exc:
                    fleet_router.mark_failed(gw)
                    self.log.debug(f"thin sql push failed host={ep.name} err={exc}")
                    gw_failed = True
                    break
                if len(rows) < THIN_PUSH_BATCH:
                    break
                time.sleep(0.05)  # keep thin client responsive

            if pushed_total:
                self.log.info(
                    f"thin sql push host={ep.name} applied={pushed_total} cursor=({cur_seq},{cur_id})"
                )
            if not gw_failed:
                return

    # ------------------------------------------------------------------
    # Thick client: pull SQLite & Qdrant replicas from other thick peers
    # ------------------------------------------------------------------

    def thick_sync_all(self) -> None:
        if not fleet_roster.is_fleet_member():
            return
        headers = self._auth_headers()
        if not headers:
            return
        peers = fleet_roster.active_thick_members(exclude_self=True)
        if not peers:
            return
        my_nid = self._local_node_id()
        my_col = self._local_collection()

        # Fetch watermarks from all reachable thick peers
        peer_wms: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for m in peers:
            url = str(m.get("url") or "").rstrip("/")
            if not url:
                continue
            try:
                with httpx.Client(timeout=10.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                    r = client.get(f"{url}/peer/sync/watermarks", headers=headers)
                if r.status_code == 200:
                    peer_wms.append((m, r.json()))
            except Exception as exc:
                self.log.debug(f"watermarks unreachable peer={m.get('name')} err={exc}")

        if not peer_wms:
            return

        # 1. SQLite sync: build sorted fallback source list per node_id (highest watermark first)
        sql_sources: dict[str, list[tuple[tuple[int, int, int], int, dict[str, Any]]]] = {}
        for m, wm in peer_wms:
            for nid, info in (wm.get("sql") or {}).items():
                if not nid or nid == my_nid:
                    continue
                rank_key = (
                    int(info.get("seq") or 0),
                    int(info.get("after_id") or 0),
                    int(info.get("rows") or 0),
                )
                sz = int(info.get("size_bytes") or 0)
                sql_sources.setdefault(nid, []).append((rank_key, sz, m))

        sql_fast: list[tuple[str, list[tuple[tuple[int, int, int], int, dict[str, Any]]]]] = []
        sql_cold: list[tuple[str, list[tuple[tuple[int, int, int], int, dict[str, Any]]]]] = []
        for nid, cands in sql_sources.items():
            cands.sort(key=lambda item: item[0], reverse=True)
            _, _, boot = self.store.get_sql_cursor(nid)
            if boot and fleet_sync_state.replica_db_path(nid).is_file():
                sql_fast.append((nid, cands))
            else:
                sql_cold.append((nid, cands))

        # 2. Qdrant sync: split fast oplog delta syncs from cold bootstrap/scroll merges
        rag_fast: list[tuple[str, str, int, int, dict[str, Any]]] = []
        rag_cold: list[tuple[str, str, int, int, dict[str, Any]]] = []
        for m, wm in peer_wms:
            src_nid = fleet_sync_state.safe_id(str(wm.get("node_id") or m.get("node_id") or ""))
            base_url = str(m.get("url") or "").rstrip("/")
            for col, info in (wm.get("rag") or {}).items():
                if not col or not col.startswith("marvinos_"):
                    continue
                if col == my_col:
                    continue
                p_seq = int(info.get("seq") or 0)
                p_pts = int(info.get("points_count") or 0)
                if p_pts <= 0 and p_seq <= 0:
                    continue
                dst_col = col
                if col == "marvinos_files":
                    local_pts = self._local_qdrant_points_count("marvinos_files")
                    _, already_boot = self.store.get_rag_cursor(base_url, "marvinos_files")
                    if local_pts and local_pts > 0 and not already_boot:
                        if src_nid and src_nid != my_nid:
                            dst_col = f"marvinos_{src_nid}"
                        else:
                            continue
                _, boot = self.store.get_rag_cursor(base_url, dst_col)
                if boot:
                    rag_fast.append((col, dst_col, p_seq, p_pts, m))
                else:
                    rag_cold.append((col, dst_col, p_seq, p_pts, m))

        # Pass 1: Fast live incremental SQL + RAG deltas FIRST (never starved by cold bootstrap)
        for nid, cands in sql_fast:
            if self.stop_event.is_set():
                return
            self._sync_sql_node_with_fallback(nid, cands, headers)
        for col, dst_col, p_seq, p_pts, m in rag_fast:
            if self.stop_event.is_set():
                return
            self._sync_rag_collection(col, dst_col, p_seq, p_pts, m, headers)

        # Pass 2: Bounded cold bootstrap / additive scroll merges
        for nid, cands in sql_cold:
            if self.stop_event.is_set():
                return
            self._sync_sql_node_with_fallback(nid, cands, headers)
        for col, dst_col, p_seq, p_pts, m in rag_cold:
            if self.stop_event.is_set():
                return
            self._sync_rag_collection(col, dst_col, p_seq, p_pts, m, headers)

    def _sync_sql_node_with_fallback(
        self,
        node_id: str,
        candidates: list[tuple[tuple[int, int, int], int, dict[str, Any]]],
        headers: dict[str, str],
    ) -> None:
        for (p_seq, p_id, p_rows), p_size, src_member in candidates:
            if self.stop_event.is_set():
                return
            if self._sync_sql_node(node_id, p_seq, p_id, p_rows, p_size, src_member, headers):
                return

    def _sync_sql_node(
        self,
        node_id: str,
        peer_seq: int,
        peer_id: int,
        peer_rows: int,
        peer_size_bytes: int,
        src_member: dict[str, Any],
        headers: dict[str, str],
    ) -> bool:
        if peer_rows <= 0 and peer_seq <= 0:
            return True
        cur_seq, cur_id, bootstrapped = self.store.get_sql_cursor(node_id)
        rpath = fleet_sync_state.replica_db_path(node_id)
        if not rpath.is_file():
            bootstrapped = False
            cur_seq, cur_id = 0, 0

        if bootstrapped and (peer_seq, peer_id) <= (cur_seq, cur_id):
            return True

        base_url = str(src_member.get("url") or "").rstrip("/")
        use_snapshot = (
            not bootstrapped
            and SNAPSHOT_ROW_THRESHOLD <= peer_rows <= 25000
            and (peer_size_bytes == 0 or peer_size_bytes <= 256 * 1024 * 1024)
        )
        if use_snapshot:
            if self._pull_sql_snapshot(node_id, base_url, src_member.get("name", node_id), headers):
                return True
            # Fall through to incremental delta sync if snapshot was refused or failed.

        # Incremental delta pull
        rpath.parent.mkdir(parents=True, exist_ok=True)
        repo = FSIRepository(rpath)
        repo.init_db()
        repo.mark_as_replica(node_id)
        applied_total = 0
        succeeded = False
        for _ in range(20):
            if self.stop_event.is_set():
                break
            try:
                with httpx.Client(timeout=30.0, verify=fleet_roster.peer_ssl_verify(base_url)) as client:
                    r = client.get(
                        f"{base_url}/peer/sync/sql/{node_id}/delta",
                        headers=headers,
                        params={"since_seq": cur_seq, "after_id": cur_id, "limit": THICK_DELTA_BATCH},
                    )
                if r.status_code != 200:
                    break
                succeeded = True
                data = r.json()
                rows = data.get("rows") or []
                if not rows:
                    self.store.set_sql_cursor(node_id, cur_seq, cur_id, bootstrapped=True)
                    break
                applied_total += repo.apply_replica_rows(rows)
                cur_seq = int(data.get("next_seq") or cur_seq)
                cur_id = int(data.get("next_id") or cur_id)
                self.store.set_sql_cursor(node_id, cur_seq, cur_id, bootstrapped=True)
                if not data.get("has_more"):
                    break
            except Exception as exc:
                self.log.warning(f"sql delta pull failed node={node_id} peer={src_member.get('name')} err={exc}")
                break
        if applied_total:
            self.log.info(
                f"sql replica synced node={node_id} from={src_member.get('name')} rows={applied_total} cursor=({cur_seq},{cur_id})"
            )
        return succeeded

    def _pull_sql_snapshot(
        self, node_id: str, base_url: str, peer_name: str, headers: dict[str, str]
    ) -> bool:
        rpath = fleet_sync_state.replica_db_path(node_id)
        rpath.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"marvinos-rx-sql-{node_id}-", dir=str(rpath.parent)))
        gz_path = tmp_dir / "snap.db.gz"
        raw_path = tmp_dir / "snap.db"
        try:
            self.log.info(f"pulling SQL snapshot node={node_id} from={peer_name}")
            with httpx.Client(timeout=180.0, verify=fleet_roster.peer_ssl_verify(base_url)) as client:
                with client.stream(
                    "GET", f"{base_url}/peer/sync/sql/{node_id}/snapshot", headers=headers
                ) as resp:
                    if resp.status_code != 200:
                        self.log.warning(
                            f"sql snapshot HTTP {resp.status_code} node={node_id} from={peer_name}"
                        )
                        return False
                    snap_seq = int(resp.headers.get("X-MarvinOS-Sync-Seq") or 0)
                    snap_id = int(resp.headers.get("X-MarvinOS-Sync-Id") or 0)
                    with gz_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(256 * 1024):
                            if self.stop_event.is_set():
                                return False
                            fh.write(chunk)

            with gzip.open(gz_path, "rb") as f_in, raw_path.open("wb") as f_out:
                shutil.copyfileobj(f_in, f_out, length=256 * 1024)
            gz_path.unlink(missing_ok=True)

            repo = FSIRepository(raw_path)
            repo.init_db()
            repo.mark_as_replica(node_id)
            os.chmod(raw_path, 0o664)
            os.replace(raw_path, rpath)
            # Clean any stale WAL/SHM from previous replica
            for sfx in ("-wal", "-shm"):
                Path(str(rpath) + sfx).unlink(missing_ok=True)
            self.store.set_sql_cursor(node_id, snap_seq, snap_id, bootstrapped=True)
            self.log.info(
                f"sql snapshot installed node={node_id} from={peer_name} cursor=({snap_seq},{snap_id})"
            )
            return True
        except Exception as exc:
            self.log.warning(f"sql snapshot failed node={node_id} from={peer_name} err={exc}")
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    # Qdrant replication (native snapshot bootstrap + oplog delta sync)
    # ------------------------------------------------------------------

    def _local_qdrant_points_count(self, collection: str) -> int | None:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(
                    f"{LOCAL_QDRANT}/collections/{collection}", headers=self._qdrant_headers()
                )
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return int(((r.json() or {}).get("result") or {}).get("points_count") or 0)
        except Exception:
            pass
        return None

    def _sync_rag_collection(
        self,
        src_collection: str,
        dst_collection: str,
        peer_seq: int,
        peer_points: int,
        src_member: dict[str, Any],
        headers: dict[str, str],
    ) -> None:
        base_url = str(src_member.get("url") or "").rstrip("/")
        peer_name = str(src_member.get("name") or base_url)
        cur_seq, bootstrapped = self.store.get_rag_cursor(base_url, dst_collection)
        local_pts = self._local_qdrant_points_count(dst_collection)

        if (local_pts is None or local_pts == 0) and peer_points > 0:
            bootstrapped = False

        if not bootstrapped and peer_points > 0:
            # NEVER overwrite a populated local collection (e.g. multi-writer thin collection)
            # with a destructive snapshot, and never stall on huge collections (>25k pts).
            can_snapshot = (
                (local_pts is None or local_pts == 0)
                and peer_points <= RAG_SNAPSHOT_MAX_POINTS
            )
            if can_snapshot:
                if self._pull_rag_snapshot(src_collection, dst_collection, base_url, peer_name, headers):
                    return
            self._scroll_rag_merge(
                src_collection, dst_collection, base_url, peer_name, peer_seq, headers
            )
            return

        if peer_seq <= cur_seq:
            return

        # Pull incremental oplog deltas
        try:
            with httpx.Client(timeout=120.0, verify=fleet_roster.peer_ssl_verify(base_url)) as client:
                r = client.get(
                    f"{base_url}/peer/sync/rag/{src_collection}/deltas",
                    headers=headers,
                    params={"since_seq": cur_seq, "limit": 50},
                )
            if r.status_code != 200:
                return
            data = r.json()
            ops = data.get("ops") or []
            last_seq = int(data.get("last_seq") or cur_seq)
            if not ops:
                if last_seq > cur_seq:
                    self.store.set_rag_cursor(base_url, dst_collection, last_seq, bootstrapped=True)
                return

            q_hdrs = self._qdrant_headers()
            with httpx.Client(timeout=120.0) as qclient:
                for op in ops:
                    doc_id = str(op.get("document_id") or "")
                    kind = str(op.get("op") or "")
                    if not doc_id:
                        continue
                    # Always clear old points for doc_id before upserting/deleting
                    qclient.post(
                        f"{LOCAL_QDRANT}/collections/{dst_collection}/points/delete",
                        headers=q_hdrs,
                        json={"filter": {"must": [{"key": "document_id", "match": {"value": doc_id}}]}},
                    )
                    if kind == "upsert":
                        pts = op.get("points") or []
                        if pts:
                            # Ensure collection exists if first delta before snapshot
                            if self._local_qdrant_points_count(dst_collection) is None:
                                vec = pts[0].get("vector")
                                vsize = len(vec) if isinstance(vec, list) else 1024
                                qclient.put(
                                    f"{LOCAL_QDRANT}/collections/{dst_collection}",
                                    headers=q_hdrs,
                                    json={
                                        "vectors": {"size": vsize, "distance": "Cosine", "on_disk": True},
                                        "hnsw_config": {"on_disk": True},
                                    },
                                )
                            for start in range(0, len(pts), 64):
                                batch = pts[start : start + 64]
                                ur = qclient.put(
                                    f"{LOCAL_QDRANT}/collections/{dst_collection}/points",
                                    headers=q_hdrs,
                                    json={"points": batch},
                                )
                                ur.raise_for_status()
            self.store.set_rag_cursor(base_url, dst_collection, last_seq, bootstrapped=True)
            self.log.info(
                f"rag deltas synced src={src_collection} dst={dst_collection} from={peer_name} ops={len(ops)} seq={last_seq}"
            )
        except Exception as exc:
            self.log.warning(f"rag delta sync failed col={src_collection} from={peer_name} err={exc}")

    def _ensure_local_qdrant_collection(
        self, qclient: httpx.Client, dst_collection: str, sample_points: list[dict[str, Any]]
    ) -> None:
        if self._local_qdrant_points_count(dst_collection) is not None:
            return
        vec = sample_points[0].get("vector") if sample_points else None
        vsize = len(vec) if isinstance(vec, list) and vec else 1024
        qclient.put(
            f"{LOCAL_QDRANT}/collections/{dst_collection}",
            headers=self._qdrant_headers(),
            json={
                "vectors": {"size": vsize, "distance": "Cosine", "on_disk": True},
                "hnsw_config": {"on_disk": True},
            },
        )

    def _scroll_rag_merge(
        self,
        src_collection: str,
        dst_collection: str,
        base_url: str,
        peer_name: str,
        peer_seq: int,
        headers: dict[str, str],
    ) -> None:
        """Bounded, resumable, non-destructive additive Qdrant merge via /scroll."""
        off_key = f"rag_scroll_off:{base_url}:{dst_collection}"
        seq_key = f"rag_scroll_seq:{base_url}:{dst_collection}"
        offset_raw = self.store.get_kv(off_key, "")
        base_seq_raw = self.store.get_kv(seq_key, "")
        if not offset_raw and not base_seq_raw:
            # Record peer oplog watermark before first scroll page so writes arriving
            # mid-scroll are replayed by oplog deltas once scroll finishes.
            self.store.set_kv(seq_key, str(int(peer_seq)))
            base_seq = int(peer_seq)
        else:
            base_seq = int(base_seq_raw or 0)

        offset: str | None = offset_raw or None
        merged = 0
        finished = False
        q_hdrs = self._qdrant_headers()
        try:
            with (
                httpx.Client(timeout=60.0, verify=fleet_roster.peer_ssl_verify(base_url)) as peer_client,
                httpx.Client(timeout=120.0) as qclient,
            ):
                for _ in range(RAG_SCROLL_BATCHES_PER_TICK):
                    if self.stop_event.is_set():
                        break
                    params: dict[str, Any] = {"limit": RAG_SCROLL_BATCH_LIMIT}
                    if offset is not None:
                        params["offset"] = offset
                    r = peer_client.get(
                        f"{base_url}/peer/sync/rag/{src_collection}/scroll",
                        headers=headers,
                        params=params,
                    )
                    if r.status_code != 200:
                        self.log.warning(
                            f"rag scroll HTTP {r.status_code} src={src_collection} from={peer_name}"
                        )
                        return
                    data = r.json() or {}
                    pts = data.get("points") or []
                    clean_pts = [
                        {
                            "id": p["id"],
                            "vector": p["vector"],
                            "payload": p.get("payload") or {},
                        }
                        for p in pts
                        if isinstance(p, dict) and "id" in p and p.get("vector") is not None
                    ]
                    if clean_pts:
                        self._ensure_local_qdrant_collection(qclient, dst_collection, clean_pts)
                        ur = qclient.put(
                            f"{LOCAL_QDRANT}/collections/{dst_collection}/points",
                            headers=q_hdrs,
                            json={"points": clean_pts},
                        )
                        ur.raise_for_status()
                        merged += len(clean_pts)
                    next_off = data.get("next_offset")
                    if next_off is None or not pts:
                        finished = True
                        break
                    offset = str(next_off)
                    self.store.set_kv(off_key, offset)
            if finished:
                self.store.set_kv(off_key, "")
                self.store.set_kv(seq_key, "")
                self.store.set_rag_cursor(base_url, dst_collection, base_seq, bootstrapped=True)
                self.log.info(
                    f"rag additive merge complete src={src_collection} dst={dst_collection} from={peer_name} merged={merged} base_seq={base_seq}"
                )
            elif merged:
                self.log.info(
                    f"rag additive merge progress src={src_collection} dst={dst_collection} from={peer_name} merged={merged}"
                )
        except Exception as exc:
            self.log.warning(
                f"rag scroll merge failed src={src_collection} from={peer_name} err={exc}"
            )

    def _pull_rag_snapshot(
        self,
        src_collection: str,
        dst_collection: str,
        base_url: str,
        peer_name: str,
        headers: dict[str, str],
    ) -> bool:
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"marvinos-rx-rag-{dst_collection}-"))
        snap_file = tmp_dir / f"{dst_collection}.snapshot"
        try:
            self.log.info(f"pulling Qdrant snapshot src={src_collection} dst={dst_collection} from={peer_name}")
            with httpx.Client(timeout=180.0, verify=fleet_roster.peer_ssl_verify(base_url)) as client:
                with client.stream(
                    "GET", f"{base_url}/peer/sync/rag/{src_collection}/snapshot", headers=headers
                ) as resp:
                    if resp.status_code != 200:
                        self.log.warning(
                            f"rag snapshot HTTP {resp.status_code} col={src_collection} from={peer_name}"
                        )
                        return False
                    snap_seq = int(resp.headers.get("X-MarvinOS-Rag-Seq") or 0)
                    with snap_file.open("wb") as fh:
                        for chunk in resp.iter_bytes(256 * 1024):
                            if self.stop_event.is_set():
                                return False
                            fh.write(chunk)

            q_hdrs = {"api-key": LOCAL_QDRANT_KEY} if LOCAL_QDRANT_KEY else {}
            with snap_file.open("rb") as fh:
                with httpx.Client(timeout=300.0) as qclient:
                    up = qclient.post(
                        f"{LOCAL_QDRANT}/collections/{dst_collection}/snapshots/upload",
                        params={"priority": "snapshot"},
                        headers=q_hdrs,
                        files={"snapshot": (snap_file.name, fh, "application/octet-stream")},
                    )
                    up.raise_for_status()
                    # Ensure restored collection keeps on_disk=True for low RAM
                    try:
                        qclient.patch(
                            f"{LOCAL_QDRANT}/collections/{dst_collection}",
                            headers=self._qdrant_headers(),
                            json={"vectors": {"": {"on_disk": True}}},
                            timeout=120.0,
                        )
                    except Exception:
                        pass
            self.store.set_rag_cursor(base_url, dst_collection, snap_seq, bootstrapped=True)
            self.log.info(
                f"rag snapshot restored src={src_collection} dst={dst_collection} from={peer_name} seq={snap_seq}"
            )
            return True
        except Exception as exc:
            self.log.warning(f"rag snapshot failed col={src_collection} from={peer_name} err={exc}")
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def run_once(self) -> None:
        self.sync_roster()
        if self.thin:
            self.thin_push_sql()
        else:
            self.thick_sync_all()

    def run_forever(self) -> None:
        self.log.info(
            f"fleet_sync starting mode={'thin' if self.thin else 'thick'} interval={SYNC_INTERVAL_SEC}s"
        )
        while not self.stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                self.log.warning(f"fleet_sync cycle error: {exc}")
            self.stop_event.wait(SYNC_INTERVAL_SEC)
        self.log.info("fleet_sync stopped cleanly")


def main() -> int:
    daemon = FleetSyncDaemon()

    def _stop(_sig: int, _frame: Any) -> None:
        daemon.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
