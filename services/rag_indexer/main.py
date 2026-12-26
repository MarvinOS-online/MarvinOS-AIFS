from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

# Prefer the on-disk common tree over a stale venv site-packages copy.
_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common import fleet_router
from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository
from marvinos_common.ollama_config_watch import OllamaConfigWatcher
from marvinos_common.fleet_sync_state import safe_record_rag_op
from marvinos_common.sidecar import (
    drop_sidecar,
    find_matching_sidecar,
    path_is_index_supported,
    sha256_lock,
    sidecar_path_for,
    write_sidecar,
)
from marvinos_common.sidecar import write_vision_sidecar
from marvinos_common.util import setup_logging
from marvinos_common.worker_activity import EndpointExclusiveLock, WorkerActivityStore


def chunk_text(text: str, chunk_size: int = 1200, overlap: int = 150) -> list[str]:
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        chunks.append(text[start:end])
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


class PendingUpsertStore:
    """On-disk queue of already-embedded RAG points waiting for Qdrant.

    Embeddings are written as JSON files (same shape Qdrant upsert expects) so
    drain is a straight read → HTTP PUT — no SQLite round-trip to rehydrate
    float vectors. Layout: ``{data_dir}/rag_pending_upserts/<document_id>.json``.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # rag-indexer runs as root with CapabilityBoundingSet=CAP_DAC_READ_SEARCH
        # only (no DAC_OVERRIDE) — directory must be writable by uid 0 via mode.
        try:
            self.root.chmod(0o755)
        except OSError:
            pass

    def path_for(self, document_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in document_id)[:80]
        return self.root / f"{safe}.json"

    def write(
        self,
        *,
        document_id: str,
        file_id: int | None,
        path: str,
        filename: str,
        sha256: str | None,
        model: str,
        points: list[dict[str, Any]],
    ) -> Path:
        target = self.path_for(document_id)
        payload = {
            "version": 1,
            "document_id": document_id,
            "file_id": file_id,
            "path": path,
            "filename": filename,
            "sha256": sha256,
            "model": model,
            "created_at": time.time(),
            "points": points,
        }
        tmp = target.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
        return target

    def count(self) -> int:
        return sum(1 for p in self.root.glob("*.json") if p.is_file())

    def claim_one(self) -> tuple[Path, dict[str, Any]] | None:
        """Atomically claim one pending file via rename to ``.uploading``."""
        for path in sorted(self.root.glob("*.json")):
            if not path.is_file():
                continue
            uploading = path.with_suffix(".uploading")
            try:
                os.rename(path, uploading)
            except OSError:
                continue
            try:
                data = json.loads(uploading.read_text(encoding="utf-8"))
            except Exception:
                try:
                    os.rename(uploading, path)
                except OSError:
                    pass
                continue
            if not isinstance(data, dict) or not data.get("points"):
                try:
                    uploading.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            return uploading, data
        return None

    def complete(self, uploading: Path) -> None:
        try:
            uploading.unlink(missing_ok=True)
        except OSError:
            pass

    def release(self, uploading: Path) -> None:
        """Return a failed claim to the pending queue."""
        pending = uploading.with_suffix(".json")
        try:
            os.rename(uploading, pending)
        except OSError:
            pass

    def drop_for_document(self, document_id: str) -> None:
        path = self.path_for(document_id)
        for candidate in (path, path.with_suffix(".uploading")):
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


class QdrantClient:
    def __init__(self, uri: str, api_key: str, collection: str):
        self.uri = uri.rstrip("/")
        self.api_key = api_key
        self.collection = collection

    def _targets(self) -> list[fleet_router.TargetEndpoint]:
        ranked = fleet_router.rank_endpoints(
            "qdrant",
            local_url=self.uri,
            local_api_key=self.api_key,
            collection=self.collection,
        )
        if ranked:
            return ranked
        headers: dict[str, str] = {}
        if self.api_key:
            headers["api-key"] = self.api_key
        return [
            fleet_router.TargetEndpoint(
                service="qdrant",
                url=self.uri,
                gateway_base="",
                headers=headers,
                verify_tls=not self.uri.lower().startswith("https://"),
                node_id="configured",
                name="configured",
                score=0.0,
                is_local=True,
            )
        ]

    @staticmethod
    def _headers_for(ep: fleet_router.TargetEndpoint) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        headers.update(ep.headers)
        return headers

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
        return headers

    def healthy(self) -> bool:
        for ep in self._targets():
            try:
                with httpx.Client(timeout=5.0, verify=ep.verify_tls) as client:
                    resp = client.get(f"{ep.url}/readyz", headers=self._headers_for(ep))
                    if resp.status_code == 200:
                        fleet_router.mark_healthy(ep.url)
                        return True
                    fleet_router.mark_failed(ep.url)
            except Exception:
                fleet_router.mark_failed(ep.url)
        return False

    def ensure_collection(self, vector_size: int) -> None:
        last_exc: Exception | None = None
        for ep in self._targets():
            try:
                with httpx.Client(timeout=30.0, verify=ep.verify_tls) as client:
                    hdrs = self._headers_for(ep)
                    resp = client.get(f"{ep.url}/collections/{self.collection}", headers=hdrs)
                    if resp.status_code == 200:
                        try:
                            cfg = ((resp.json() or {}).get("result") or {}).get("config") or {}
                            vectors = (cfg.get("params") or {}).get("vectors") or {}
                            on_disk = None
                            if isinstance(vectors, dict) and "size" in vectors:
                                on_disk = vectors.get("on_disk")
                            elif isinstance(vectors, dict):
                                first = next(iter(vectors.values()), None)
                                if isinstance(first, dict):
                                    on_disk = first.get("on_disk")
                            if on_disk is not True:
                                patch = client.patch(
                                    f"{ep.url}/collections/{self.collection}",
                                    headers=hdrs,
                                    json={"vectors": {"": {"on_disk": True}}},
                                    timeout=600.0,
                                )
                                patch.raise_for_status()
                        except Exception:
                            pass
                        fleet_router.mark_healthy(ep.url)
                        return
                    if resp.status_code >= 500:
                        fleet_router.mark_failed(ep.url)
                        continue
                    payload = {
                        "vectors": {
                            "size": vector_size,
                            "distance": "Cosine",
                            "on_disk": True,
                        },
                        "hnsw_config": {
                            "on_disk": True,
                            "max_indexing_threads": int(
                                os.environ.get("MARVINOS_QDRANT_INDEX_THREADS", "0") or 0
                            ),
                            "full_scan_threshold": int(
                                os.environ.get("MARVINOS_QDRANT_INDEXING_THRESHOLD", "2000")
                                or 2000
                            ),
                        },
                        "optimizers_config": {
                            "indexing_threshold": int(
                                os.environ.get("MARVINOS_QDRANT_INDEXING_THRESHOLD", "2000")
                                or 2000
                            ),
                            "max_optimization_threads": int(
                                os.environ.get("MARVINOS_QDRANT_INDEX_THREADS", "0") or 0
                            ),
                        },
                    }
                    create = client.put(
                        f"{ep.url}/collections/{self.collection}",
                        headers=hdrs,
                        json=payload,
                    )
                    create.raise_for_status()
                    fleet_router.mark_healthy(ep.url)
                    return
            except Exception as exc:
                last_exc = exc
                fleet_router.mark_failed(ep.url)
        if last_exc is not None:
            raise last_exc

    def upsert_points(self, points: list[dict[str, Any]], *, batch_size: int = 64) -> None:
        """Upsert in batches across the lightest healthy Qdrant provider."""
        if not points:
            return
        step = max(1, int(batch_size))
        last_exc: Exception | None = None
        for ep in self._targets():
            try:
                hdrs = self._headers_for(ep)
                with httpx.Client(timeout=120.0, verify=ep.verify_tls) as client:
                    for start in range(0, len(points), step):
                        batch = points[start : start + step]
                        resp = client.put(
                            f"{ep.url}/collections/{self.collection}/points",
                            headers=hdrs,
                            json={"points": batch},
                        )
                        if resp.status_code == 404:
                            # Cold failover target hasn't created this collection yet: create on-demand and retry.
                            vec = batch[0].get("vector") if batch and isinstance(batch[0], dict) else None
                            vsize = len(vec) if isinstance(vec, list) and vec else 1024
                            _idx_threads = int(
                                os.environ.get("MARVINOS_QDRANT_INDEX_THREADS", "0") or 0
                            )
                            _idx_thresh = int(
                                os.environ.get("MARVINOS_QDRANT_INDEXING_THRESHOLD", "2000")
                                or 2000
                            )
                            client.put(
                                f"{ep.url}/collections/{self.collection}",
                                headers=hdrs,
                                json={
                                    "vectors": {
                                        "size": vsize,
                                        "distance": "Cosine",
                                        "on_disk": True,
                                    },
                                    "hnsw_config": {
                                        "on_disk": True,
                                        "max_indexing_threads": _idx_threads,
                                        "full_scan_threshold": _idx_thresh,
                                    },
                                    "optimizers_config": {
                                        "indexing_threshold": _idx_thresh,
                                        "max_optimization_threads": _idx_threads,
                                    },
                                },
                            )
                            resp = client.put(
                                f"{ep.url}/collections/{self.collection}/points",
                                headers=hdrs,
                                json={"points": batch},
                            )
                        if resp.status_code >= 500:
                            fleet_router.mark_failed(ep.url)
                            raise httpx.HTTPStatusError(
                                f"{resp.status_code} upserting {len(batch)} points",
                                request=resp.request,
                                response=resp,
                            )
                        if resp.status_code >= 400:
                            detail = (resp.text or "").strip()[:500]
                            raise httpx.HTTPStatusError(
                                f"{resp.status_code} upserting {len(batch)} points "
                                f"(batch {start // step + 1}): {detail or resp.reason_phrase}",
                                request=resp.request,
                                response=resp,
                            )
                fleet_router.mark_healthy(ep.url)
                if ep.is_local:
                    doc_ids = {
                        str((pt.get("payload") or {}).get("document_id") or "")
                        for pt in points
                        if isinstance(pt, dict)
                    }
                    for did in doc_ids:
                        if did:
                            safe_record_rag_op(self.collection, "upsert", did)
                return
            except httpx.HTTPStatusError as exc:
                if exc.response is not None and 400 <= exc.response.status_code < 500:
                    raise
                last_exc = exc
                fleet_router.mark_failed(ep.url)
            except Exception as exc:
                last_exc = exc
                fleet_router.mark_failed(ep.url)
        if last_exc is not None:
            raise last_exc

    def delete_by_document_id(self, document_id: str) -> None:
        if not document_id:
            return
        self.delete_by_document_ids([document_id])

    def delete_by_document_ids(
        self, document_ids: list[str], *, batch_size: int = 256
    ) -> None:
        uniq = list(dict.fromkeys(str(d) for d in document_ids if d))
        if not uniq:
            return
        step = max(1, int(batch_size))
        last_exc: Exception | None = None
        for ep in self._targets():
            try:
                hdrs = self._headers_for(ep)
                with httpx.Client(timeout=60.0, verify=ep.verify_tls) as client:
                    for start in range(0, len(uniq), step):
                        chunk = uniq[start : start + step]
                        match: dict[str, Any] = (
                            {"value": chunk[0]} if len(chunk) == 1 else {"any": chunk}
                        )
                        resp = client.post(
                            f"{ep.url}/collections/{self.collection}/points/delete",
                            headers=hdrs,
                            json={
                                "filter": {
                                    "must": [{"key": "document_id", "match": match}]
                                }
                            },
                        )
                        if resp.status_code not in (200, 404):
                            resp.raise_for_status()
                fleet_router.mark_healthy(ep.url)
                if ep.is_local:
                    for did in uniq:
                        safe_record_rag_op(self.collection, "delete", did)
                return
            except Exception as exc:
                last_exc = exc
                fleet_router.mark_failed(ep.url)
        if last_exc is not None:
            raise last_exc

    def scroll_by_document_id(self, document_id: str) -> list[dict[str, Any]]:
        """Return all points for a document_id, including vectors (for hash reuse)."""
        last_exc: Exception | None = None
        for ep in self._targets():
            try:
                points: list[dict[str, Any]] = []
                offset: Any = None
                hdrs = self._headers_for(ep)
                with httpx.Client(timeout=120.0, verify=ep.verify_tls) as client:
                    while True:
                        body: dict[str, Any] = {
                            "filter": {
                                "must": [{"key": "document_id", "match": {"value": document_id}}]
                            },
                            "limit": 128,
                            "with_payload": True,
                            "with_vector": True,
                        }
                        if offset is not None:
                            body["offset"] = offset
                        resp = client.post(
                            f"{ep.url}/collections/{self.collection}/points/scroll",
                            headers=hdrs,
                            json=body,
                        )
                        if resp.status_code >= 400:
                            detail = (resp.text or "").strip()[:500]
                            raise httpx.HTTPStatusError(
                                f"{resp.status_code} scrolling document_id={document_id}: "
                                f"{detail or resp.reason_phrase}",
                                request=resp.request,
                                response=resp,
                            )
                        result = resp.json().get("result") or {}
                        batch = result.get("points") or []
                        points.extend(batch)
                        offset = result.get("next_page_offset")
                        if offset is None or not batch:
                            break
                fleet_router.mark_healthy(ep.url)
                return points
            except Exception as exc:
                last_exc = exc
                fleet_router.mark_failed(ep.url)
        if last_exc is not None:
            raise last_exc
        return []

    def search(self, vector: list[float], limit: int = 25) -> list[dict[str, Any]]:
        last_exc: Exception | None = None
        for ep in self._targets():
            try:
                with httpx.Client(timeout=30.0, verify=ep.verify_tls) as client:
                    resp = client.post(
                        f"{ep.url}/collections/{self.collection}/points/search",
                        headers=self._headers_for(ep),
                        json={"vector": vector, "limit": limit, "with_payload": True},
                    )
                    resp.raise_for_status()
                    fleet_router.mark_healthy(ep.url)
                    return list(resp.json().get("result", []))
            except Exception as exc:
                last_exc = exc
                fleet_router.mark_failed(ep.url)
        if last_exc is not None:
            raise last_exc
        return []


class RagIndexer:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.settings.ensure_dirs()
        self.log = setup_logging(self.settings.logs_dir, "rag_indexer")
        self.repo = FSIRepository(self.settings.db_path)
        self._rag_timeout = max(60.0, float(self.settings.rag_ollama_timeout))
        self._bind_ollama_workers()
        self.qdrant = QdrantClient(
            self.settings.qdrant_uri,
            self.settings.qdrant_api_key,
            self.settings.qdrant_collection,
        )
        self.pending_upserts = PendingUpsertStore(
            self.settings.data_dir / "rag_pending_upserts"
        )
        self._stop = False
        self._worker_gen = 0
        self._worker_threads: list[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self._config_watch = OllamaConfigWatcher(self.settings.config_dir)
        self._vector_size: int | None = None
        self._vector_lock = threading.Lock()
        self._delete_lock = threading.Lock()
        self._qdrant_down_log_at = 0.0
        self._thin_ollama_wait_log_at = 0.0
        self._activity = WorkerActivityStore(
            self.settings.config_dir / "worker_activity.json"
        )
        self._lock_dir = self.settings.config_dir / "locks"
        try:
            self._activity.clear_role("rag")
        except Exception:
            pass
        pending_n = self.pending_upserts.count()
        if pending_n:
            self.log.info(
                "rag pending upsert files=%s dir=%s",
                pending_n,
                self.pending_upserts.root,
            )

    def stop(self, *_args) -> None:
        self._stop = True

    def _thin_local_ollama_unpaired(self, base_url: str) -> bool:
        """Thin hosts have no local Ollama until a provider is paired."""
        if not self.settings.is_thin_mode():
            return False
        url = (base_url or "").lower()
        if "127.0.0.1" not in url and "localhost" not in url:
            return False
        try:
            with httpx.Client(timeout=1.5) as client:
                resp = client.get(f"{base_url.rstrip('/')}/api/tags")
                return resp.status_code >= 500
        except Exception:
            return True

    def _bind_ollama_workers(self) -> None:
        from marvinos_common.fleet import rag_concurrency_for_endpoint

        self._ollama_clients = self.settings.make_sticky_ollama_clients(
            timeout=self._rag_timeout, role="rag"
        )
        per_gpu_counts: dict[str, int] = {}
        buckets: list[list[Any]] = []
        for c in self._ollama_clients:
            n = rag_concurrency_for_endpoint(c.base_url)
            per_gpu_counts[c.base_url] = n
            buckets.append([c] * n)
        # Interleave across GPUs so worker IDs spread evenly across endpoints
        self._worker_clients: list[Any] = []
        max_len = max((len(b) for b in buckets), default=0)
        for i in range(max_len):
            for b in buckets:
                if i < len(b):
                    self._worker_clients.append(b[i])
        if not self._worker_clients:
            self._worker_clients = list(self._ollama_clients)
        self._workers = len(self._worker_clients)
        per_host = {c.base_url: int(c.preferred.timeout) for c in self._ollama_clients}
        self.log.info(
            "ollama sticky endpoints=%s role=rag workers=%s per_gpu=%s timeouts=%s "
            "(shared rag lock per host; exclusive vs vision)",
            [c.base_url for c in self._ollama_clients],
            self._workers,
            per_gpu_counts,
            per_host,
        )

    def _start_rag_workers(self) -> None:
        gen = self._worker_gen
        threads: list[threading.Thread] = []
        for worker_id in range(self._workers):
            thread = threading.Thread(
                target=self.worker_loop,
                args=(worker_id, gen),
                daemon=True,
                name=f"rag-worker-{worker_id}-g{gen}",
            )
            thread.start()
            threads.append(thread)
        self._worker_threads = threads

    def _reload_ollama_workers(self) -> None:
        with self._worker_lock:
            if self._stop:
                return
            self.log.info("ollama config changed — rebuilding rag sticky workers")
            self._worker_gen += 1
            old = list(self._worker_threads)
            for thread in old:
                thread.join(timeout=45.0)
            alive = [t.name for t in old if t.is_alive()]
            if alive:
                self.log.info(
                    "rag workers still finishing in-flight jobs after reload: %s",
                    alive,
                )
            try:
                get_settings.cache_clear()
            except Exception:
                pass
            self.settings = get_settings()
            self._rag_timeout = max(60.0, float(self.settings.rag_ollama_timeout))
            self._bind_ollama_workers()
            try:
                self.repo.set_stage_parallel_workers("rag", self._workers)
            except Exception:
                pass
            try:
                self._activity.clear_role("rag")
            except Exception:
                pass
            self._start_rag_workers()
            self._config_watch.mark_current()

    def _maybe_reload_ollama_workers(self) -> None:
        if self._stop:
            return
        if self._config_watch.poll_ready():
            try:
                self._reload_ollama_workers()
            except Exception as exc:  # noqa: BLE001
                self.log.info("ollama worker reload failed err=%s", exc)

    def _doc_id(self, path: str, sha256: str) -> str:
        return hashlib.sha256(f"{path}:{sha256}".encode()).hexdigest()

    def _export_sidecar(
        self,
        record,
        *,
        chunks: list[str],
        embeddings: list[list[float]],
        model: str,
        record_version: int | None = None,
    ) -> None:
        """Write hidden dot-file embedding sidecar and record hash in SQLite."""
        digest = (getattr(record, "sha256", None) or "").strip().lower()
        if not digest or not chunks or not embeddings:
            return
        file_path = Path(record.path)
        if not file_path.parent.is_dir():
            return
        if path_is_index_supported(
            file_path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        ):
            return
        sidecar_chunks = [
            {"chunk_index": i, "text": ch, "vector": emb}
            for i, (ch, emb) in enumerate(zip(chunks, embeddings))
        ]
        target = sidecar_path_for(file_path)
        ver = (
            int(record_version)
            if record_version is not None
            else int(getattr(record, "record_version", 0) or 0)
        )
        try:
            self.repo.mark_self_write(str(target), ttl_seconds=60.0)
            written = write_sidecar(
                file_path,
                sha256=digest,
                model=model,
                chunks=sidecar_chunks,
                record_version=ver,
            )
            self.repo.record_embedding_sidecar(
                digest,
                str(written),
                str(file_path),
                model=model,
                vector_size=len(embeddings[0]),
                chunk_count=len(sidecar_chunks),
            )
            self.log.info(
                "rag exported sidecar sha256=%s path=%s chunks=%s",
                digest[:12],
                written,
                len(sidecar_chunks),
            )
        except OSError as exc:
            self.log.info("rag sidecar export failed path=%s err=%s", file_path, exc)

    def try_import_from_sidecar(self, record) -> bool:
        """Import embeddings from a matching JSON sidecar; no Ollama embed call."""
        if not record or not record.id or not record.sha256:
            return False
        digest = str(record.sha256).strip().lower()
        file_path = Path(record.path)
        known_sidecars: list[str] = []
        rec_sidecar = self.repo.get_embedding_sidecar(digest)
        if rec_sidecar and rec_sidecar.get("sidecar_path"):
            known_sidecars.append(str(rec_sidecar["sidecar_path"]))
        sibling_paths = self.repo.list_paths_by_sha256(
            digest, exclude_path=record.path
        )
        found = find_matching_sidecar(
            file_path,
            digest,
            known_sidecar_paths=known_sidecars,
            sibling_file_paths=sibling_paths,
            expected_model=self.settings.embedding_model,
        )
        if found is None:
            return False

        src_sidecar_path, data = found
        raw_chunks = list(data["chunks"])
        chunks = [str(c.get("text") or "") for c in raw_chunks]
        embeddings = [list(c["vector"]) for c in raw_chunks]
        model = str(data.get("model") or self.settings.embedding_model)
        document_id = self._doc_id(record.path, digest)
        points = self._build_points(
            document_id=document_id,
            record=record,
            chunks=chunks,
            embeddings=embeddings,
        )
        if not points:
            return False

        with self._vector_lock:
            if self._vector_size is None and embeddings:
                self._vector_size = len(embeddings[0])

        target_sidecar = sidecar_path_for(file_path)
        indexed_here = path_is_index_supported(
            file_path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        )
        if (
            not indexed_here
            and (target_sidecar != src_sidecar_path or not target_sidecar.is_file())
        ):
            self._export_sidecar(
                record,
                chunks=chunks,
                embeddings=embeddings,
                model=model,
                record_version=int(data.get("record_version") or 0),
            )
        else:
            self.repo.record_embedding_sidecar(
                digest,
                str(target_sidecar),
                record.path,
                model=model,
                vector_size=len(embeddings[0]),
                chunk_count=len(raw_chunks),
            )

        if not self.qdrant.healthy():
            self.pending_upserts.write(
                document_id=document_id,
                file_id=int(record.id),
                path=record.path,
                filename=record.filename or file_path.name,
                sha256=digest,
                model=model,
                points=points,
            )
            self.repo.set_rag_status(record.id, "pending_upsert")
            self.log.info(
                "rag imported sidecar offline sha256=%s path=%s chunks=%s (queued upsert)",
                digest[:12],
                record.path,
                len(points),
            )
            return True

        self._upsert_points_to_qdrant(
            document_id=document_id,
            record=record,
            points=points,
            prior_document_id=getattr(record, "qdrant_document_id", None),
        )
        self.log.info(
            "rag imported from sidecar sha256=%s path=%s from=%s chunks=%s (no embed)",
            digest[:12],
            record.path,
            src_sidecar_path,
            len(points),
        )
        return True

    def try_import_from_peer_hash(self, record) -> bool:
        """Reuse pre-computed chunk embeddings from a linked peer by sha256 (any user, no GPU)."""
        if not record or not record.id or not record.sha256:
            return False
        digest = str(record.sha256).strip().lower()
        try:
            from marvinos_common.peer_hash import lookup_peer_hash

            hit = lookup_peer_hash(digest, parts="rag", timeout=10.0)
        except Exception:
            return False
        rag = (hit or {}).get("rag") if isinstance(hit, dict) else None
        raw_chunks = rag.get("chunks") if isinstance(rag, dict) else None
        if not isinstance(raw_chunks, list) or not raw_chunks:
            return False
        chunks = [str(c.get("text") or "") for c in raw_chunks if isinstance(c, dict) and c.get("vector")]
        embeddings = [list(c["vector"]) for c in raw_chunks if isinstance(c, dict) and c.get("vector")]
        if not chunks or not embeddings:
            return False

        t0 = time.monotonic()
        model_name = str(rag.get("model") or "").strip()
        if model_name != self.settings.embedding_model:
            return False
        document_id = self._doc_id(record.path, digest)
        points = self._build_points(
            document_id=document_id,
            record=record,
            chunks=chunks,
            embeddings=embeddings,
        )
        with self._vector_lock:
            if self._vector_size is None:
                self._vector_size = len(embeddings[0])

        self._export_sidecar(record, chunks=chunks, embeddings=embeddings, model=model_name)

        if not self.qdrant.healthy():
            self.pending_upserts.write(
                document_id=document_id,
                file_id=int(record.id),
                path=record.path,
                filename=record.filename or Path(record.path).name,
                sha256=digest,
                model=model_name,
                points=points,
            )
            self.repo.set_rag_status(record.id, "pending_upsert")
            self.log.info(
                "rag imported from peer hash offline sha256=%s path=%s chunks=%s peer=%s",
                digest[:12],
                record.path,
                len(points),
                hit.get("_peer_url", ""),
            )
            return True

        self._upsert_points_to_qdrant(points, document_id=document_id, record=record)
        self.repo.set_rag_status(record.id, "indexed", qdrant_document_id=document_id)
        try:
            self.repo.record_stage_duration("rag", time.monotonic() - t0)
        except Exception:
            pass
        self.log.info(
            "rag imported from peer hash sha256=%s path=%s chunks=%s peer=%s (no embed)",
            digest[:12],
            record.path,
            len(points),
            hit.get("_peer_url", ""),
        )
        fresh = self.repo.get_by_id(int(record.id)) if record.id else record
        self._propagate_rag_siblings(fresh or record)
        return True

    def try_reuse_rag_from_hash(self, record, *, propagate: bool = True) -> bool:
        """Link this duplicate file to a same-sha256 donor's Qdrant document (no Qdrant copy)."""
        t0 = time.monotonic()
        if not record or not record.id or not record.sha256:
            return False
        donor = self.repo.find_rag_donor_by_sha256(
            record.sha256, exclude_id=int(record.id)
        )
        if not donor or not donor.qdrant_document_id:
            return False
        donor_doc_id = str(donor.qdrant_document_id)

        old_doc_id = getattr(record, "qdrant_document_id", None)
        if old_doc_id and str(old_doc_id) != donor_doc_id and self.qdrant.healthy():
            orphan = self.repo.unreferenced_qdrant_document_ids(
                [str(old_doc_id)], exclude_ids={int(record.id)}
            )
            if orphan:
                try:
                    self.qdrant.delete_by_document_id(orphan[0])
                except Exception as exc:
                    self.log.info(
                        "rag reuse orphan delete failed doc_id=%s err=%s",
                        orphan[0],
                        exc,
                    )

        self.repo.set_rag_status(record.id, "indexed", qdrant_document_id=donor_doc_id)
        self.log.info(
            "rag linked sha256=%s donor=%s path=%s doc_id=%s (shared; no qdrant dup)",
            record.sha256[:12],
            donor.path,
            record.path,
            donor_doc_id[:20],
        )
        try:
            self.repo.record_stage_duration("rag", time.monotonic() - t0)
        except Exception:
            pass
        if propagate:
            self._propagate_rag_siblings(record)
        return True

    def _propagate_rag_siblings(self, record) -> None:
        """Clone embeddings into other same-hash files still waiting on RAG."""
        digest = (getattr(record, "sha256", None) or "").strip()
        if not digest or not record or not record.id:
            return
        try:
            siblings = self.repo.list_rag_incomplete_by_sha256(
                digest, exclude_id=int(record.id)
            )
        except Exception as exc:
            self.log.info("rag sibling list failed sha256=%s err=%s", digest[:12], exc)
            return
        done = 0
        for sib in siblings:
            try:
                fresh = self.repo.get_by_id(int(sib.id)) if sib.id else None
                if fresh and self.try_reuse_rag_from_hash(fresh, propagate=False):
                    done += 1
            except Exception as exc:
                self.log.info(
                    "rag sibling reuse failed path=%s err=%s",
                    getattr(sib, "path", "?"),
                    exc,
                )
        if done:
            self.log.info(
                "rag propagated sha256=%s siblings=%s (dequeued)",
                digest[:12],
                done,
            )

    def backfill_rag_from_hash_duplicates(self) -> dict:
        digests = self.repo.list_sha256_needing_rag_backfill()
        files = 0
        used = 0
        empty_scrolls = 0
        for digest in digests:
            if self._stop:
                break
            if not self.qdrant.healthy():
                self.log.info("rag hash backfill paused; qdrant unhealthy")
                break
            donor = self.repo.find_rag_donor_by_sha256(digest)
            if not donor:
                continue
            used += 1
            siblings = self.repo.list_rag_incomplete_by_sha256(digest)
            for sib in siblings:
                try:
                    fresh = self.repo.get_by_id(int(sib.id)) if sib.id else None
                    if not fresh:
                        continue
                    if self.try_reuse_rag_from_hash(fresh, propagate=False):
                        files += 1
                    else:
                        # Donor row exists but vectors missing (common during recovery).
                        empty_scrolls += 1
                except Exception as exc:
                    self.log.info(
                        "rag backfill reuse failed path=%s err=%s",
                        getattr(sib, "path", "?"),
                        exc,
                    )
        return {"digests": used, "files": files, "empty_scrolls": empty_scrolls}

    def _build_points(
        self,
        *,
        document_id: str,
        record,
        chunks: list[str],
        embeddings: list[list[float]],
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
            points.append(
                {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{document_id}:{i}")),
                    "vector": emb,
                    "payload": {
                        "document_id": document_id,
                        "file_id": record.id,
                        "path": record.path,
                        "filename": record.filename,
                        "sha256": record.sha256,
                        "chunk_index": i,
                        "chunk_text": chunk[:2000],
                        "summary": record.summary or "",
                    },
                }
            )
        return points

    def _upsert_points_to_qdrant(
        self,
        *,
        document_id: str,
        record,
        points: list[dict[str, Any]],
        prior_document_id: str | None = None,
    ) -> None:
        with self._vector_lock:
            if points and self._vector_size is None:
                vec = points[0].get("vector") or []
                self._vector_size = len(vec)
            if self._vector_size:
                self.qdrant.ensure_collection(self._vector_size)
        if prior_document_id and str(prior_document_id) != str(document_id):
            excl = {int(record.id)} if record.id is not None else set()
            orphan = self.repo.unreferenced_qdrant_document_ids(
                [str(prior_document_id)], exclude_ids=excl
            )
            if orphan:
                self.qdrant.delete_by_document_id(orphan[0])
        self.qdrant.delete_by_document_id(document_id)
        self.qdrant.upsert_points(points)
        self.repo.set_rag_status(record.id, "indexed", qdrant_document_id=document_id)
        self.pending_upserts.drop_for_document(document_id)

    def drain_pending_upsert(self) -> bool:
        """Upsert one on-disk embed file into Qdrant. Returns True if work was done."""
        if not self.qdrant.healthy():
            return False
        claimed = self.pending_upserts.claim_one()
        if not claimed:
            return False
        uploading, data = claimed
        document_id = str(data.get("document_id") or "")
        points = data.get("points") or []
        file_id = data.get("file_id")
        path = str(data.get("path") or "")
        try:
            record = None
            if file_id is not None:
                record = self.repo.get_by_id(int(file_id))
            if record is None and path:
                record = self.repo.get_by_path(path, include_deleted=True)
            if record is None or not record.id:
                self.log.info(
                    "rag pending upsert orphan dropped document_id=%s path=%s",
                    document_id[:16],
                    path[:120],
                )
                self.pending_upserts.complete(uploading)
                return True
            if not points or not document_id:
                self.pending_upserts.complete(uploading)
                self.repo.set_rag_status(record.id, "pending")
                return True
            prior = getattr(record, "qdrant_document_id", None)
            self._upsert_points_to_qdrant(
                document_id=document_id,
                record=record,
                points=points,
                prior_document_id=prior,
            )
            self.pending_upserts.complete(uploading)
            self.log.info(
                "rag drained pending upsert path=%s chunks=%s",
                record.path,
                len(points),
            )
            fresh = self.repo.get_by_id(int(record.id))
            self._propagate_rag_siblings(fresh or record)
            return True
        except Exception as exc:
            self.log.info(
                "rag pending upsert failed document_id=%s err=%s",
                document_id[:16],
                exc,
            )
            self.pending_upserts.release(uploading)
            time.sleep(1.0)
            return True

    def index_record(self, record, *, ollama=None) -> None:
        if not self.settings.rag_enabled:
            return
        if not record.extracted_text:
            self.repo.set_rag_status(record.id, "skipped")
            return
        digest = (getattr(record, "sha256", None) or "").strip().lower()
        lock = sha256_lock(digest) if digest else None
        if lock is not None:
            lock.acquire()
        try:
            if self.try_import_from_sidecar(record):
                self._drop_indexed_sidecar(record)
                return
            qdrant_ok = self.qdrant.healthy()
            if qdrant_ok and self.try_reuse_rag_from_hash(record):
                self._drop_indexed_sidecar(record)
                return
            if self.try_import_from_peer_hash(record):
                self._drop_indexed_sidecar(record)
                return
            t0 = time.monotonic()
            chunks = chunk_text(record.extracted_text)
            if not chunks:
                self.repo.set_rag_status(record.id, "skipped")
                return
            client = ollama or self._ollama_clients[0]
            embeddings = [client.embed(self.settings.embedding_model, c) for c in chunks]
            document_id = self._doc_id(record.path, record.sha256 or "")
            points = self._build_points(
                document_id=document_id,
                record=record,
                chunks=chunks,
                embeddings=embeddings,
            )
            with self._vector_lock:
                if self._vector_size is None and embeddings:
                    self._vector_size = len(embeddings[0])

            # Export dot-file sidecar for newly embedded file so future copies skip embedding.
            self._export_sidecar(
                record,
                chunks=chunks,
                embeddings=embeddings,
                model=self.settings.embedding_model,
            )

            if not qdrant_ok:
                # Qdrant cold-recovering: keep the 970 busy encoding, stash for later.
                self.pending_upserts.write(
                    document_id=document_id,
                    file_id=int(record.id) if record.id else None,
                    path=record.path,
                    filename=record.filename or Path(record.path).name,
                    sha256=record.sha256,
                    model=self.settings.embedding_model,
                    points=points,
                )
                self.repo.set_rag_status(record.id, "pending_upsert")
                self.log.info(
                    "rag embedded offline path=%s chunks=%s (queued file upsert)",
                    record.path,
                    len(points),
                )
                try:
                    self.repo.record_stage_duration(
                        "rag",
                        time.monotonic() - t0,
                        endpoint=getattr(client, "base_url", None),
                    )
                except Exception:
                    pass
                return

            self._upsert_points_to_qdrant(
                document_id=document_id,
                record=record,
                points=points,
                prior_document_id=getattr(record, "qdrant_document_id", None),
            )
            self.log.info(f"rag indexed path={record.path} chunks={len(points)}")
            try:
                self.repo.record_stage_duration(
                    "rag",
                    time.monotonic() - t0,
                    endpoint=getattr(client, "base_url", None),
                )
            except Exception:
                pass
            # Reload with qdrant_document_id for sibling cloning.
            fresh = self.repo.get_by_id(int(record.id)) if record.id else record
            self._propagate_rag_siblings(fresh or record)
            self._drop_indexed_sidecar(fresh or record)
        finally:
            if lock is not None:
                lock.release()

    def _drop_indexed_sidecar(self, record) -> None:
        """Indexed files keep embeddings in the database, not in a sidecar."""
        if not record or not getattr(record, "path", None):
            return
        path = Path(record.path)
        if not path_is_index_supported(
            path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        ):
            return
        status = str(getattr(record, "processing_status", "") or "")
        if status in {"pending_vision", "processing_vision"}:
            return
        if drop_sidecar(path):
            self.log.info("rag dropped indexed sidecar path=%s", path)

    def export_copied_sidecar(self, dest: Path) -> bool:
        """Write a sidecar next to a copy that left the indexed directories."""
        if not dest.is_file() or path_is_index_supported(
            dest,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        ):
            return True
        try:
            from marvinos_common.util import sha256_file

            digest = sha256_file(dest)
        except OSError as exc:
            self.log.info("sidecar export hash failed path=%s err=%s", dest, exc)
            return False
        donor = self.repo.find_rag_donor_by_sha256(digest)
        vision_donor = None
        from marvinos_common.vision_text import is_real_vision_description

        for rec in self.repo.list_active_by_sha256(digest):
            if is_real_vision_description(getattr(rec, "image_description", None)):
                vision_donor = rec
                break
        if donor is None and vision_donor is None:
            return True
        if donor is not None:
            if not self.qdrant.healthy():
                return False
            points = self.qdrant.scroll_by_document_id(str(donor.qdrant_document_id))
            points.sort(key=lambda pt: int((pt.get("payload") or {}).get("chunk_index") or 0))
            embeddings = [list(pt.get("vector") or []) for pt in points]
            chunks = chunk_text(getattr(donor, "extracted_text", None) or "")
            if len(chunks) != len(embeddings):
                chunks = [str((pt.get("payload") or {}).get("chunk_text") or "") for pt in points]
            if not chunks or not embeddings or not embeddings[0]:
                return False
            export_rec = type("ExportRecord", (), {})()
            export_rec.path = str(dest)
            export_rec.sha256 = digest
            export_rec.record_version = int(getattr(donor, "record_version", 0) or 0)
            self._export_sidecar(
                export_rec,
                chunks=chunks,
                embeddings=embeddings,
                model=self.settings.embedding_model,
            )
        if vision_donor is not None:
            try:
                tags_val = vision_donor.tags or "[]"
                try:
                    parsed_tags = json.loads(tags_val) if isinstance(tags_val, str) else tags_val
                except ValueError:
                    parsed_tags = []
                self.repo.mark_self_write(str(sidecar_path_for(dest)), ttl_seconds=60.0)
                write_vision_sidecar(
                    dest,
                    sha256=digest,
                    model=self.settings.vision_model,
                    image_description=vision_donor.image_description or "",
                    summary=vision_donor.summary or vision_donor.image_description or "",
                    tags=parsed_tags,
                    fact_card=vision_donor.fact_card or "",
                    vision_prompt_version=vision_donor.vision_prompt_version,
                )
            except Exception as exc:
                self.log.info("vision sidecar export failed path=%s err=%s", dest, exc)
                return False
        self.log.info("exported sidecar for copy path=%s sha256=%s", dest, digest[:12])
        return sidecar_path_for(dest).is_file()

    def delete_record(self, record) -> None:
        if not self.qdrant.healthy():
            self.log.info("qdrant unavailable for delete; will retry")
            return
        doc_id = record.qdrant_document_id
        if doc_id:
            excl = {int(record.id)} if record.id is not None else set()
            orphan = self.repo.unreferenced_qdrant_document_ids(
                [str(doc_id)], exclude_ids=excl
            )
            if orphan:
                self.qdrant.delete_by_document_id(orphan[0])
        if record.id is not None:
            self.repo.mark_rag_deleted_batch([int(record.id)])
        self.log.info(f"rag deleted path={record.path}")

    def drain_rag_deletes(self, *, batch_size: int = 256) -> int:
        """Batch-drain pending_delete files and rag_delete jobs.

        Non-blocking lock ensures only one worker drains deletes at a time
        while other workers continue embedding on their GPUs, and prevents
        multiple workers from racing on the same pending_delete rows.
        """
        if not self._delete_lock.acquire(blocking=False):
            return 0
        total = 0
        try:
            # 1) Files marked pending_delete or deleted with a lingering qdrant_document_id.
            deletes = self.repo.list_pending_rag_deletes(limit=batch_size)
            if deletes:
                doc_ids = [
                    str(r.qdrant_document_id)
                    for r in deletes
                    if getattr(r, "qdrant_document_id", None)
                ]
                file_ids = [int(r.id) for r in deletes if r.id is not None]
                safe_doc_ids = self.repo.unreferenced_qdrant_document_ids(
                    doc_ids, exclude_ids=set(file_ids)
                )
                try:
                    if safe_doc_ids:
                        self.qdrant.delete_by_document_ids(safe_doc_ids, batch_size=batch_size)
                    self.repo.mark_rag_deleted_batch(file_ids)
                    total += len(file_ids)
                    self.log.info(
                        "rag deleted batch files=%s qdrant_docs=%s",
                        len(file_ids),
                        len(safe_doc_ids),
                    )
                except Exception as exc:
                    self.log.info(f"rag delete batch failed files={len(file_ids)} err={exc}")
                    time.sleep(1.0)

            # 2) Queued rag_delete jobs — claim and complete in one batch.
            jobs = self.repo.claim_jobs_batch(["rag_delete"], limit=batch_size)
            if jobs:
                job_ids = [int(j.id) for j in jobs if j.id is not None]
                try:
                    targets = self.repo.get_rag_delete_targets_by_paths(
                        [j.path for j in jobs]
                    )
                    file_ids = [fid for fid, _ in targets.values()]
                    doc_ids = [doc for _, doc in targets.values() if doc]
                    safe_doc_ids = self.repo.unreferenced_qdrant_document_ids(
                        doc_ids, exclude_ids=set(file_ids)
                    )
                    if safe_doc_ids:
                        self.qdrant.delete_by_document_ids(safe_doc_ids, batch_size=batch_size)
                    if file_ids:
                        self.repo.mark_rag_deleted_batch(file_ids)
                    self.repo.complete_jobs_batch(job_ids)
                    total += len(job_ids)
                    self.log.info(
                        "rag delete jobs batch jobs=%s files=%s qdrant_docs=%s",
                        len(job_ids),
                        len(file_ids),
                        len(safe_doc_ids),
                    )
                except Exception as exc:
                    self.log.info(f"rag delete jobs batch failed jobs={len(job_ids)} err={exc}")
                    for j in jobs:
                        if j.id is not None:
                            self.repo.fail_job(j.id, str(exc))
                    time.sleep(1.0)
        finally:
            self._delete_lock.release()
        return total

    def _acquire_endpoint(
        self,
        *,
        excl: EndpointExclusiveLock,
        worker_id: int,
        endpoint: str,
        gen: int = 0,
    ) -> bool:
        """Block until this sticky host is free of a concurrent vision job.

        Uses a shared lock (LOCK_SH) so multiple RAG workers run concurrently on
        the same GPU while still remaining mutually exclusive with Vision (LOCK_EX).
        """
        while not self._stop and self._worker_gen == gen:
            if self.repo.indexing_held():
                time.sleep(1.0)
                continue
            if excl.acquire(blocking=False, shared=True):
                self._activity.try_acquire(
                    role="rag",
                    endpoint=endpoint,
                    path="(waiting)",
                    worker_id=worker_id,
                    force=True,
                )
                return True
            time.sleep(0.25)
        return False

    def worker_loop(self, worker_id: int = 0, gen: int = 0) -> None:
        from marvinos_common.fleet import endpoint_can_accept_batch
        from marvinos_common.ollama_client import PeerRateLimited

        # Per-thread sticky client (never store on self — races across workers).
        ollama = self._worker_clients[worker_id % len(self._worker_clients)]
        excl = EndpointExclusiveLock(self._lock_dir, ollama.base_url)
        while not self._stop and self._worker_gen == gen:
            try:
                if not self.settings.rag_enabled:
                    time.sleep(5)
                    continue
                if self.repo.indexing_held():
                    time.sleep(1.0)
                    continue
                if self._thin_local_ollama_unpaired(ollama.base_url):
                    now = time.monotonic()
                    if worker_id == 0 and now - self._thin_ollama_wait_log_at >= 30.0:
                        self._thin_ollama_wait_log_at = now
                        self.log.info(
                            "thin client waiting for paired provider Ollama "
                            "(local %s is not running)",
                            ollama.base_url,
                        )
                    time.sleep(5.0)
                    continue

                qdrant_ok = self.qdrant.healthy()

                # When Qdrant is up: drain file-backed embeds first (no GPU), then
                # deletes. When down: skip both and keep the embed GPU working —
                # vectors land in rag_pending_upserts/ until Qdrant recovers.
                if qdrant_ok:
                    upsert_budget = 8
                    while upsert_budget > 0 and not self._stop:
                        if not self.drain_pending_upsert():
                            break
                        upsert_budget -= 1

                    # Batch-drain deletes (one worker at a time) so a large
                    # rag_delete backlog clears fast without starving RAG GPUs
                    # or hammering Qdrant with single-ID delete calls.
                    if not self._stop:
                        self.drain_rag_deletes(batch_size=256)
                elif worker_id == 0:
                    now = time.monotonic()
                    if now - self._qdrant_down_log_at >= 30.0:
                        self._qdrant_down_log_at = now
                        self.log.info(
                            "qdrant not ready — embedding to files "
                            "(pending_upsert_files=%s)",
                            self.pending_upserts.count(),
                        )

                # Hash-identical files: copy vectors without taking the Ollama slot.
                export_job = self.repo.claim_next_job(["export_sidecar"])
                if export_job:
                    try:
                        ok = self.export_copied_sidecar(Path(export_job.path))
                        if ok:
                            self.repo.complete_job(export_job.id)  # type: ignore[arg-type]
                        else:
                            self.repo.release_job_wait(
                                export_job.id,
                                "sidecar export waiting for embeddings",
                                delay_seconds=5.0,
                            )  # type: ignore[arg-type]
                    except Exception as exc:
                        self.log.info(
                            "sidecar export failed path=%s err=%s",
                            export_job.path,
                            exc,
                        )
                        self.repo.fail_job(export_job.id, str(exc), retry=True)  # type: ignore[arg-type]
                    continue

                job = self.repo.claim_next_job(["rag_index"])
                if job:
                    try:
                        self.log.info(
                            "worker=%s ollama=%s claim rag job id=%s type=%s path=%s",
                            worker_id,
                            ollama.base_url,
                            job.id,
                            job.job_type,
                            job.path,
                        )
                        rec = self.repo.get_by_path(job.path)
                        if rec and self.try_reuse_rag_from_hash(rec):
                            self.repo.complete_job(job.id)  # type: ignore[arg-type]
                            continue
                        if not endpoint_can_accept_batch(ollama.base_url, "rag"):
                            if rec and rec.id:
                                self.repo.set_rag_status(rec.id, "pending")
                            self.repo.release_job_wait(
                                job.id,
                                f"fair-share wait on {ollama.base_url}",
                                delay_seconds=2.0,
                            )  # type: ignore[arg-type]
                            time.sleep(2.0)
                            continue
                        if not self._acquire_endpoint(
                            excl=excl, worker_id=worker_id, endpoint=ollama.base_url, gen=gen
                        ):
                            if rec and rec.id:
                                self.repo.set_rag_status(rec.id, "pending")
                            self.repo.release_job_wait(
                                job.id,
                                "shutdown before exclusive acquire",
                                delay_seconds=0.5,
                            )  # type: ignore[arg-type]
                            continue
                        try:
                            if rec:
                                self._activity.set_busy(
                                    role="rag",
                                    endpoint=ollama.base_url,
                                    path=rec.path,
                                    worker_id=worker_id,
                                )
                                self.index_record(rec, ollama=ollama)
                            self.repo.complete_job(job.id)  # type: ignore[arg-type]
                        except PeerRateLimited as exc:
                            self.log.info(
                                "rag fair-share 429 path=%s retry_after=%s",
                                job.path,
                                exc.retry_after,
                            )
                            if rec and rec.id:
                                self.repo.set_rag_status(rec.id, "pending")
                            self.repo.release_job_wait(
                                job.id,
                                str(exc),
                                delay_seconds=float(exc.retry_after or 2.0),
                            )  # type: ignore[arg-type]
                            time.sleep(exc.retry_after)
                        except Exception as exc:
                            self.log.info(f"rag job failed path={job.path} err={exc}")
                            rec = self.repo.get_by_path(job.path)
                            if rec and rec.id:
                                self.repo.set_rag_status(
                                    rec.id, "error", error=str(exc)[:500]
                                )
                            self.repo.fail_job(job.id, str(exc))  # type: ignore[arg-type]
                        finally:
                            self._activity.clear(
                                role="rag",
                                endpoint=ollama.base_url,
                                worker_id=worker_id,
                            )
                            excl.release()
                        time.sleep(0.05)
                    except Exception as exc:
                        self.log.info(f"rag job failed path={job.path} err={exc}")
                        self.repo.fail_job(job.id, str(exc))  # type: ignore[arg-type]
                    continue

                rec = self.repo.claim_next_pending_rag()
                if not rec:
                    time.sleep(2)
                    continue
                self.log.info(
                    "worker=%s ollama=%s claim pending rag path=%s",
                    worker_id,
                    ollama.base_url,
                    rec.path,
                )
                if self.try_reuse_rag_from_hash(rec):
                    continue
                if not endpoint_can_accept_batch(ollama.base_url, "rag"):
                    if rec.id:
                        self.repo.set_rag_status(rec.id, "pending")
                    time.sleep(2.0)
                    continue
                if not self._acquire_endpoint(
                    excl=excl, worker_id=worker_id, endpoint=ollama.base_url, gen=gen
                ):
                    if rec.id:
                        self.repo.set_rag_status(rec.id, "pending")
                    continue
                try:
                    self._activity.set_busy(
                        role="rag",
                        endpoint=ollama.base_url,
                        path=rec.path,
                        worker_id=worker_id,
                    )
                    self.index_record(rec, ollama=ollama)
                except PeerRateLimited as exc:
                    self.log.info(
                        "rag fair-share 429 path=%s retry_after=%s",
                        rec.path,
                        exc.retry_after,
                    )
                    if rec.id:
                        self.repo.set_rag_status(rec.id, "pending")
                    time.sleep(exc.retry_after)
                except Exception as exc:
                    self.log.info(
                        "rag index failed path=%s err=%s",
                        rec.path,
                        exc,
                    )
                    if rec.id:
                        self.repo.set_rag_status(
                            rec.id, "error", error=str(exc)[:500]
                        )
                finally:
                    self._activity.clear(
                        role="rag",
                        endpoint=ollama.base_url,
                        worker_id=worker_id,
                    )
                    excl.release()
                time.sleep(0.05)
            except Exception as exc:
                self.log.info(f"rag loop error err={exc}")
                time.sleep(3)

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        try:
            self.repo.set_stage_parallel_workers("rag", self._workers)
        except Exception:
            pass
        try:
            reclaimed = self.repo.reclaim_stale_jobs(
                ["rag_index", "rag_delete"],
                older_than_seconds=None,
                reason="rag_indexer startup: reclaimed interrupted processing job",
            )
            rag_files = self.repo.reclaim_stale_rag_indexing(older_than_seconds=None)
            if reclaimed["total"] or rag_files:
                self.log.info(
                    "startup reclaimed stale rag jobs requeued=%s errored=%s files=%s",
                    reclaimed["requeued"],
                    reclaimed["errored"],
                    rag_files,
                )
        except Exception as exc:  # noqa: BLE001
            self.log.info("startup stale rag reclaim failed err=%s", exc)
        self.log.info("rag indexer running workers=%s", self._workers)
        self._start_rag_workers()
        # Backfill same-hash twins in the background so workers are not blocked.
        if self.settings.rag_enabled:
            threading.Thread(
                target=self._startup_hash_backfill,
                daemon=True,
                name="rag-hash-backfill",
            ).start()
        stale_after = max(
            300.0, float(getattr(self.settings, "rag_ollama_timeout", 120.0)) + 180.0
        )
        last_stale_reclaim = time.monotonic()
        while not self._stop:
            self._maybe_reload_ollama_workers()
            now_m = time.monotonic()
            if now_m - last_stale_reclaim >= 60.0:
                last_stale_reclaim = now_m
                if not self.repo.indexing_held():
                    try:
                        reclaimed = self.repo.reclaim_stale_jobs(
                            ["rag_index", "rag_delete"],
                            older_than_seconds=stale_after,
                            reason=f"rag_indexer timeout: stale processing job >{int(stale_after)}s",
                        )
                        rag_files = self.repo.reclaim_stale_rag_indexing(
                            older_than_seconds=stale_after
                        )
                        if reclaimed["total"] or rag_files:
                            self.log.info(
                                "reclaimed stale rag jobs requeued=%s errored=%s files=%s",
                                reclaimed["requeued"],
                                reclaimed["errored"],
                                rag_files,
                            )
                    except Exception as exc:  # noqa: BLE001
                        self.log.info("stale rag job reclaim failed err=%s", exc)
            time.sleep(1)
        for thread in list(self._worker_threads):
            thread.join(timeout=2)
        self.log.info("rag indexer stopped")

    def _startup_hash_backfill(self) -> None:
        self.log.info("rag hash backfill starting")
        # Qdrant can be CPU-bound recovering segments and refuse HTTP for a long
        # time; do not burn through digests while scroll/upsert cannot work.
        waited = 0
        while not self._stop and not self.qdrant.healthy():
            if waited == 0 or waited % 60 == 0:
                self.log.info(
                    "rag hash backfill waiting for qdrant healthy waited_s=%s",
                    waited,
                )
            time.sleep(2)
            waited += 2
            if waited >= 1800:
                self.log.info("rag hash backfill skipped; qdrant still unhealthy")
                return
        if self._stop:
            return
        try:
            stats = self.backfill_rag_from_hash_duplicates()
            self.log.info(
                "rag hash backfill digests=%s files=%s empty_scrolls=%s",
                stats.get("digests"),
                stats.get("files"),
                stats.get("empty_scrolls"),
            )
        except Exception as exc:
            self.log.info("rag hash backfill failed err=%s", exc)


def main() -> None:
    RagIndexer().run()


if __name__ == "__main__":
    main()
