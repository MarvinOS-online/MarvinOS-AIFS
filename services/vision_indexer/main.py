"""Extract anonymous visual entities + image fact cards for pending_vision rows."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# Cap BLAS/OpenCV threads before native imports (see entities.py). Prevents
# cgroup TasksMax exhaustion → SEGV on multi-core full hosts.
for _env_key in (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "OPENCV_FOR_THREADS_NUM",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_env_key, "4")

# Fit images inside a 1080p frame before VL so prompt+image stays under Ollama's
# default ~4096 context (full camera JPEGs were landing ~4250 tokens → HTTP 400).
_VISION_MAX_WIDTH = 1920
_VISION_MAX_HEIGHT = 1080
_VISION_JPEG_QUALITY = 85

# Prefer the on-disk common tree over a stale venv site-packages copy.
_COMMON_ROOT = Path(__file__).resolve().parents[1] / "common"
if _COMMON_ROOT.is_dir():
    sys.path.insert(0, str(_COMMON_ROOT))

from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
from marvinos_common.vision_names import apply_stored_names_to_file
from marvinos_common.vision_text import finalize_vision_description
from marvinos_common.ollama_config_watch import OllamaConfigWatcher
from marvinos_common.image_meta_write import write_image_description_keywords
from marvinos_common.sidecar import (
    drop_sidecar,
    path_is_index_supported,
    read_vision_sidecar,
    sidecar_path_for,
    write_vision_sidecar,
)
from marvinos_common.prompts import PromptLoader
from marvinos_common.util import sha256_file, setup_logging
from marvinos_common.worker_activity import EndpointExclusiveLock, WorkerActivityStore
from marvinos_common.yaml_doc import format_fact_line

from entities import (
    detect_faces,
    detect_salient_blobs,
    detect_unknown_objects,
    mint_entity_id,
    parse_object_proposals,
)

OBJECT_PROMPT = """List distinct visible objects in this image as JSON only.
No thinking aloud. JSON only.
Return: {"objects":[{"label":"short name","unknown":false,"bbox":[x,y,w,h]}]}
Rules:
- bbox is normalized 0..1 as [x,y,width,height] from top-left.
- Set unknown=true when you cannot confidently name the object with an ordinary noun
  (vague gadget/device/thing, abstract geometric prop, unlabeled apparatus, striped panel).
- Prefer ordinary names (mug, laptop, chair, person, hat) with unknown=false when clear.
- Abstract colored rectangles, panels, or props without a clear real-world name MUST be unknown=true.
- At most 12 objects. No markdown fences.
"""

_COT_START_RE = re.compile(
    r"(?is)^(?:got it|okay|ok|sure|alright|let'?s(?:\s+\w+)?|first[, ]|"
    r"the user\b|i need to|need to\b|wait[, ]|hmm|so focus|also[, ]|"
    r"check the|so the two people are)\b"
)
_COT_MARKERS_RE = re.compile(
    r"(?is)\b(?:let'?s(?:\s+\w+)?|need to\b|check the rules|check the filename|"
    r"don'?t invent|the user\b|focus on the|as per the filename|"
    r"mention readable|structure it|include that|filename mentions|"
    r"searchable tags|return only json|wait[, ]|hmm)\b"
)
_META_SENT_RE = re.compile(
    r"(?is)\b(?:filename|need to|let'?s|structure|mention readable|"
    r"check the|as per|include that|focus on|the user|rules?:)\b"
)
class VisionIndexerService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.settings.ensure_dirs()
        self.log = setup_logging(self.settings.logs_dir, "vision_indexer")
        self.repo = FSIRepository(self.settings.db_path)
        self._vision_timeout = max(120.0, float(self.settings.vision_ollama_timeout))
        self._bind_ollama_workers()
        self.prompts = PromptLoader(self.settings.prompts_dir)
        self._stop = False
        self._worker_gen = 0
        self._worker_threads: list[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self._config_watch = OllamaConfigWatcher(self.settings.config_dir)
        self._last_stale_reclaim = 0.0
        self._activity = WorkerActivityStore(
            self.settings.config_dir / "worker_activity.json"
        )
        self._lock_dir = self.settings.config_dir / "locks"
        try:
            self._activity.clear_role("vision")
        except Exception:
            pass

    def stop(self, *_args) -> None:
        self.log.info("shutdown requested")
        self._stop = True

    def _bind_ollama_workers(self) -> None:
        self._ollama_clients = self.settings.make_sticky_ollama_clients(
            timeout=self._vision_timeout, role="vision"
        )
        self._workers = len(self._ollama_clients)
        per_host = {c.base_url: int(c.preferred.timeout) for c in self._ollama_clients}
        self._max_sticky_timeout = max(
            (float(c.preferred.timeout) for c in self._ollama_clients),
            default=self._vision_timeout,
        )
        self.log.info(
            "ollama sticky endpoints=%s role=vision workers=%s timeouts=%s "
            "(pull-next when free, preferred-only; exclusive vs rag per host)",
            [c.base_url for c in self._ollama_clients],
            self._workers,
            per_host,
        )

    def _start_vision_workers(self) -> None:
        gen = self._worker_gen
        threads: list[threading.Thread] = []
        for worker_id in range(self._workers):
            thread = threading.Thread(
                target=self.worker_loop,
                args=(worker_id, gen),
                daemon=True,
                name=f"vision-worker-{worker_id}-g{gen}",
            )
            thread.start()
            threads.append(thread)
        self._worker_threads = threads

    def _reload_ollama_workers(self) -> None:
        with self._worker_lock:
            if self._stop:
                return
            self.log.info("ollama config changed — rebuilding vision sticky workers")
            self._worker_gen += 1
            old = list(self._worker_threads)
            for thread in old:
                thread.join(timeout=45.0)
            alive = [t.name for t in old if t.is_alive()]
            if alive:
                self.log.info(
                    "vision workers still finishing in-flight jobs after reload: %s",
                    alive,
                )
            try:
                get_settings.cache_clear()
            except Exception:
                pass
            self.settings = get_settings()
            self._vision_timeout = max(120.0, float(self.settings.vision_ollama_timeout))
            self._bind_ollama_workers()
            try:
                self.repo.set_stage_parallel_workers("vision", self._workers)
            except Exception:
                pass
            try:
                self._activity.clear_role("vision")
            except Exception:
                pass
            self._start_vision_workers()
            self._config_watch.mark_current()

    def _maybe_reload_ollama_workers(self) -> None:
        if self._stop:
            return
        if self._config_watch.poll_ready():
            try:
                self._reload_ollama_workers()
            except Exception as exc:  # noqa: BLE001
                self.log.info("ollama worker reload failed err=%s", exc)

    def _reclaim_stale_claims(self) -> None:
        """Free jobs stuck in processing_vision past the sticky-host timeout."""
        now = time.monotonic()
        if now - self._last_stale_reclaim < 30.0:
            return
        self._last_stale_reclaim = now
        # Prefer-host may take its sticky HTTP timeout; reclaim shortly after the
        # slowest host's budget so abandoned claims return to the free-worker pool.
        stale_after = max(180.0, float(self._max_sticky_timeout) + 60.0)
        try:
            n = self.repo.reclaim_stale_vision(older_than_seconds=stale_after)
        except Exception as exc:
            self.log.info("reclaim_stale_vision failed err=%s", exc)
            return
        if n:
            self.log.info(
                "requeued %s stale processing_vision claim(s) older than %ss",
                n,
                int(stale_after),
            )

    def _acquire_endpoint(
        self,
        *,
        excl: EndpointExclusiveLock,
        worker_id: int,
        endpoint: str,
        gen: int = 0,
    ) -> bool:
        """Block until this sticky host is free of a concurrent rag job."""
        while not self._stop and self._worker_gen == gen:
            if self.repo.indexing_held():
                time.sleep(1.0)
                continue
            if excl.acquire(blocking=False):
                self._activity.try_acquire(
                    role="vision",
                    endpoint=endpoint,
                    path="(waiting)",
                    worker_id=worker_id,
                    force=True,
                )
                return True
            time.sleep(0.5)
        return False

    def worker_loop(self, worker_id: int = 0, gen: int = 0) -> None:
        from marvinos_common.fleet import endpoint_can_accept_batch
        from marvinos_common.ollama_client import PeerRateLimited

        ollama = self._ollama_clients[worker_id % len(self._ollama_clients)]
        excl = EndpointExclusiveLock(self._lock_dir, ollama.base_url)
        while not self._stop and self._worker_gen == gen:
            if not self.settings.vision_enabled:
                time.sleep(5.0)
                continue
            if self.repo.indexing_held():
                time.sleep(1.0)
                continue
            # Soft fair-share gate: leave jobs for other sticky hosts when this
            # peer is at its provider-enforced share.
            if not endpoint_can_accept_batch(ollama.base_url, "vision"):
                time.sleep(2.0)
                continue
            self._reclaim_stale_claims()
            try:
                pending = self.repo.list_pending_vision(limit=self._workers)
            except Exception as exc:
                self.log.info("list_pending_vision failed err=%s", exc)
                time.sleep(3.0)
                continue
            if not pending:
                time.sleep(2.0)
                continue
            claimed = False
            used_gpu = False
            for rec in pending:
                if self._stop:
                    break
                if not rec.id:
                    continue
                if not self.repo.claim_pending_vision(rec.id):
                    continue
                claimed = True
                self.log.info(
                    "worker=%s ollama=%s claim vision path=%s",
                    worker_id,
                    ollama.base_url,
                    rec.path,
                )
                # Same-bytes sibling already vision-indexed → copy, no GPU/exclusive.
                if self.try_reuse_vision_from_hash(rec):
                    break
                # Companion .<name>.marvinos.json sidecar with matching sha256 → import, no GPU.
                if self.try_import_vision_from_sidecar(rec):
                    break
                # Linked peer already vision-indexed this sha256 (any user) → import, no GPU.
                if self.try_import_vision_from_peer_hash(rec):
                    break
                if not self._acquire_endpoint(
                    excl=excl, worker_id=worker_id, endpoint=ollama.base_url, gen=gen
                ):
                    note = "vision requeue: shutdown before exclusive acquire"
                    if not self.repo.requeue_vision(rec.id, note=note):
                        self.log.info(
                            "vision requeue skipped path=%s (no longer processing_vision)",
                            rec.path,
                        )
                    break
                used_gpu = True
                try:
                    self._activity.set_busy(
                        role="vision",
                        endpoint=ollama.base_url,
                        path=rec.path,
                        worker_id=worker_id,
                    )
                    self.process_record(rec, ollama=ollama)
                except PeerRateLimited as exc:
                    note = f"vision fair-share 429 via {ollama.base_url}: {exc}"[:2000]
                    self.log.info(
                        "vision fair-share backoff path=%s retry_after=%s",
                        rec.path,
                        exc.retry_after,
                    )
                    if not self.repo.requeue_vision(rec.id, note=note):
                        self.log.info(
                            "vision requeue skipped path=%s (no longer processing_vision)",
                            rec.path,
                        )
                    time.sleep(exc.retry_after)
                except Exception as exc:
                    # Preferred host failed/timed out — put the job back so a free
                    # sticky worker (often another endpoint) can service it instead
                    # of this worker blocking on remote failover timeouts.
                    note = f"vision requeue via {ollama.base_url}: {exc}"[:2000]
                    self.log.info("vision requeue path=%s err=%s", rec.path, exc)
                    if not self.repo.requeue_vision(rec.id, note=note):
                        self.log.info(
                            "vision requeue skipped path=%s (no longer processing_vision)",
                            rec.path,
                        )
                finally:
                    self._activity.clear(
                        role="vision",
                        endpoint=ollama.base_url,
                    )
                    excl.release()
                break
            if used_gpu:
                time.sleep(0.35)
            elif claimed:
                time.sleep(0.05)
            else:
                time.sleep(0.5)

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        try:
            self.repo.set_stage_parallel_workers("vision", self._workers)
        except Exception:
            pass
        self.log.info(
            "vision indexer started enabled=%s model=%s workers=%s",
            self.settings.vision_enabled,
            self.settings.vision_model,
            self._workers,
        )
        self._start_vision_workers()
        # Backfill same-hash twins in the background so workers are not blocked.
        if self.settings.vision_enabled:
            threading.Thread(
                target=self._startup_hash_backfill,
                daemon=True,
                name="vision-hash-backfill",
            ).start()
        last_stub_requeue = 0.0
        while not self._stop:
            self._maybe_reload_ollama_workers()
            now_m = time.monotonic()
            if (
                self.settings.vision_enabled
                and not self.repo.indexing_held()
                and now_m - last_stub_requeue >= 60.0
            ):
                last_stub_requeue = now_m
                try:
                    requeued = self.repo.requeue_stub_vision(
                        max_bytes=int(self.settings.vision_max_image_bytes)
                    )
                    if requeued:
                        self.log.info(
                            "vision requeued %s stub-indexed image(s)", requeued
                        )
                except Exception as exc:
                    self.log.info("vision stub requeue failed err=%s", exc)
            time.sleep(1)
        for thread in list(self._worker_threads):
            thread.join(timeout=2)

    def _startup_hash_backfill(self) -> None:
        self.log.info("vision hash backfill starting")
        try:
            requeued = self.repo.requeue_stub_vision(
                max_bytes=int(self.settings.vision_max_image_bytes)
            )
            if requeued:
                self.log.info("vision requeued %s stub-indexed image(s)", requeued)
            stats = self.repo.backfill_vision_from_hash_duplicates()
            self.log.info(
                "vision hash backfill digests=%s files=%s",
                stats.get("digests"),
                stats.get("files"),
            )
        except Exception as exc:
            self.log.info("vision hash backfill failed err=%s", exc)

    def try_reuse_vision_from_hash(self, rec) -> bool:
        """Copy description/tags/entities from a same-sha256 sibling; no VL GPU work."""
        t0 = time.monotonic()
        path = Path(rec.path)
        digest = (rec.sha256 or "").strip()
        if not digest and path.is_file():
            try:
                digest = sha256_file(path)
                rec.sha256 = digest
            except Exception:
                digest = ""
        if not digest or not rec.id:
            return False
        donor = self.repo.find_vision_donor_by_sha256(
            digest, exclude_id=int(rec.id)
        )
        if not donor or not donor.id:
            return False

        rec.image_description = donor.image_description
        rec.fact_card = donor.fact_card
        rec.tags = donor.tags
        if donor.summary and not rec.summary:
            rec.summary = donor.summary
        rec.vision_prompt_version = donor.vision_prompt_version
        rec.processing_status = "indexed"
        rec.processing_error = (
            f"vision reused sha256 from {donor.path}"
        )[:2000]
        rec.indexed_at = utc_now()
        rec.updated_at = utc_now()
        if not path.is_file():
            self.repo.mark_deleted(rec.path)
            return False
        file_id = self.repo.upsert_file(rec)

        entities = self.repo.list_visual_entities_for_file(int(donor.id))
        copied = [
            {
                "entity_id": e.get("entity_id"),
                "kind": e.get("kind"),
                "label": e.get("label"),
                "bbox": e.get("bbox"),
                "embedding": e.get("embedding") or [],
                "quality": e.get("quality") or 0.0,
            }
            for e in entities
            if e.get("entity_id") and e.get("kind")
        ]
        self.repo.replace_visual_entities(file_id, copied)
        apply_stored_names_to_file(self.repo, file_id)
        # Fill every other same-hash twin and dequeue them from vision.
        try:
            propagated = self.repo.propagate_vision_to_sha256_siblings(
                int(donor.id),
                digest,
                note=f"vision reused sha256 from {donor.path}",
            )
        except Exception as exc:
            propagated = 0
            self.log.info("vision sibling propagate failed sha256=%s err=%s", digest[:12], exc)
        self.log.info(
            "vision reused sha256=%s donor=%s path=%s entities=%s siblings=%s (no VL)",
            digest[:12],
            donor.path,
            rec.path,
            len(copied),
            propagated,
        )
        try:
            self.repo.record_stage_duration("vision", time.monotonic() - t0)
        except Exception:
            pass
        return True

    def _propagate_siblings_after_vision(self, file_id: int, digest: str) -> None:
        digest = (digest or "").strip()
        if not file_id or not digest:
            return
        try:
            n = self.repo.propagate_vision_to_sha256_siblings(
                int(file_id),
                digest,
                note=f"vision cloned sha256 after indexed id={file_id}",
            )
            if n:
                self.log.info(
                    "vision propagated sha256=%s donor_id=%s siblings=%s (dequeued)",
                    digest[:12],
                    file_id,
                    n,
                )
        except Exception as exc:
            self.log.info(
                "vision sibling propagate failed sha256=%s err=%s", digest[:12], exc
            )

    def _export_vision_sidecar(self, rec) -> None:
        """Write vision metadata into `.<filename>.marvinos.json`."""
        path = Path(rec.path)
        digest = (rec.sha256 or "").strip()
        if not digest or not path.is_file():
            return
        if path_is_index_supported(
            path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        ):
            return
        try:
            target = sidecar_path_for(path)
            self.repo.mark_self_write(str(target), ttl_seconds=60.0)
            tags_val = rec.tags or "[]"
            try:
                parsed_tags = json.loads(tags_val) if isinstance(tags_val, str) else tags_val
            except ValueError:
                parsed_tags = []
            write_vision_sidecar(
                path,
                sha256=digest,
                model=self.settings.vision_model,
                image_description=rec.image_description or "",
                summary=rec.summary or rec.image_description or "",
                tags=parsed_tags,
                fact_card=rec.fact_card or "",
                vision_prompt_version=rec.vision_prompt_version,
            )
            self.log.info("vision exported sidecar sha256=%s path=%s", digest[:12], target)
        except Exception as exc:
            self.log.info("vision sidecar export failed path=%s err=%s", path, exc)

    def _drop_indexed_sidecar(self, rec) -> None:
        path = Path(rec.path)
        if not path_is_index_supported(
            path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        ):
            return
        fresh = self.repo.get_by_path(rec.path) if hasattr(self.repo, "get_by_path") else rec
        rag_status = str(getattr(fresh or rec, "rag_status", "") or "")
        if rag_status not in {"indexed", "skipped", ""}:
            return
        if drop_sidecar(path):
            self.log.info("vision dropped indexed sidecar path=%s", path)

    def try_import_vision_from_sidecar(self, rec) -> bool:
        """Import vision metadata from a matching `.<filename>.marvinos.json` sidecar (no GPU)."""
        path = Path(rec.path)
        digest = (rec.sha256 or "").strip()
        if not digest or not path.is_file():
            return False
        vision = read_vision_sidecar(
            path,
            expected_sha256=digest,
            expected_model=self.settings.vision_model,
        )
        if not vision:
            return False
        rec.image_description = str(vision.get("image_description") or "")
        rec.summary = str(vision.get("summary") or rec.image_description)
        tags_val = vision.get("tags")
        rec.tags = json.dumps(tags_val) if isinstance(tags_val, list) else str(tags_val or "[]")
        rec.fact_card = str(vision.get("fact_card") or "")
        rec.vision_prompt_version = vision.get("vision_prompt_version") or rec.vision_prompt_version
        rec.processing_error = None
        rec.processing_status = "indexed"
        rec.indexed_at = utc_now()
        rec.updated_at = utc_now()
        if not path.is_file():
            self.repo.mark_deleted(rec.path)
            return False
        file_id = self.repo.upsert_file(rec)
        self.log.info(
            "vision imported from sidecar sha256=%s path=%s (no gpu)",
            digest[:12],
            path,
        )
        self._propagate_siblings_after_vision(file_id, digest)
        self._drop_indexed_sidecar(rec)
        return True

    def try_import_vision_from_peer_hash(self, rec) -> bool:
        """Reuse vision description/tags/fact-card from a linked peer by sha256 (any user, no GPU)."""
        path = Path(rec.path)
        digest = (rec.sha256 or "").strip()
        if not digest and path.is_file():
            try:
                digest = sha256_file(path)
                rec.sha256 = digest
            except OSError:
                return False
        if not digest:
            return False
        try:
            from marvinos_common.peer_hash import lookup_peer_hash

            hit = lookup_peer_hash(digest, parts="vision", timeout=8.0)
        except Exception:
            return False
        vision = (hit or {}).get("vision") if isinstance(hit, dict) else None
        from marvinos_common.vision_text import is_real_vision_description

        if not isinstance(vision, dict) or not is_real_vision_description(
            str(vision.get("image_description") or "")
        ):
            return False
        rec.image_description = str(vision.get("image_description") or "")
        rec.summary = str(vision.get("summary") or rec.image_description)
        tags_val = vision.get("tags")
        rec.tags = json.dumps(tags_val) if isinstance(tags_val, list) else str(tags_val or "[]")
        rec.fact_card = str(vision.get("fact_card") or "")
        rec.vision_prompt_version = vision.get("vision_prompt_version") or rec.vision_prompt_version
        rec.processing_error = None
        rec.processing_status = "indexed"
        rec.indexed_at = utc_now()
        rec.updated_at = utc_now()
        if not path.is_file():
            self.repo.mark_deleted(rec.path)
            return False
        file_id = self.repo.upsert_file(rec)
        self._export_vision_sidecar(rec)
        self._drop_indexed_sidecar(rec)
        self.log.info(
            "vision imported from peer hash sha256=%s path=%s peer=%s (no gpu)",
            digest[:12],
            path,
            hit.get("_peer_url", ""),
        )
        self._propagate_siblings_after_vision(file_id, digest)
        return True

    def process_record(self, rec, *, ollama=None) -> None:
        ollama = ollama or self._ollama_clients[0]
        path = Path(rec.path)
        if not path.is_file():
            self.repo.mark_deleted(rec.path)
            if self.settings.rag_enabled:
                self.repo.enqueue_job("rag_delete", rec.path, {"reason": "missing"})
            self.log.info("vision dropped missing path=%s", path)
            return
        size = path.stat().st_size
        if size > self.settings.vision_max_image_bytes:
            rec.processing_status = "error"
            rec.processing_error = "vision: image exceeds VISION_MAX_IMAGE_BYTES"
            self.repo.upsert_file(rec)
            return
        if self.try_reuse_vision_from_hash(rec):
            return

        t0 = time.monotonic()
        try:
            b64, send_w, send_h, scaled = _image_b64_for_vision(path)
        except Exception as exc:
            rec.processing_status = "error"
            rec.processing_error = f"vision: image decode failed: {exc}"[:2000]
            self.repo.upsert_file(rec)
            return
        if scaled:
            self.log.info(
                "vision downscale path=%s to=%sx%s (max %sp)",
                path,
                send_w,
                send_h,
                f"{_VISION_MAX_WIDTH}x{_VISION_MAX_HEIGHT}",
            )
        prior = (
            f"filename: {rec.filename}\n"
            f"path: {rec.path}\n"
            f"technical: {(rec.summary or rec.image_description or '')[:400]}"
        )

        try:
            desc_prompt, desc_ver = self.prompts.render(
                "image_description.txt",
                document_content=prior,
            )
        except FileNotFoundError:
            desc_prompt = (
                "Describe the image factually in 1-3 short sentences.\n\n" + prior
            )
            desc_ver = "builtin"

        description = ollama.chat_with_images(
            self.settings.vision_model,
            desc_prompt,
            [b64],
            options={"temperature": 0.0, "num_predict": 400},
            isolate=True,
        )
        description = finalize_vision_description(description)

        try:
            tags_prompt, _tags_ver = self.prompts.render(
                "image_tags.txt",
                document_content=prior + "\n" + description,
            )
        except FileNotFoundError:
            tags_prompt = (
                'Return JSON array of lowercase tags only.\n\nContext:\n'
                + description
            )

        # Tags + objects only need the caption — run them concurrently on this host.
        def _tags() -> str:
            return ollama.chat_with_images(
                self.settings.vision_model,
                tags_prompt,
                [b64],
                options={"temperature": 0.0, "num_predict": 300},
                isolate=True,
            )

        def _objects() -> str:
            return ollama.chat_with_images(
                self.settings.vision_model,
                OBJECT_PROMPT + "\n\nCaption:\n" + description,
                [b64],
                options={"temperature": 0.0, "num_predict": 800},
                isolate=True,
                format="json",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            tags_fut = pool.submit(_tags)
            objects_fut = pool.submit(_objects)
            tags_raw = tags_fut.result()
            objects_raw = objects_fut.result()

        tags = _parse_tag_list(tags_raw)
        if len(tags) < 2:
            tags = _tags_from_description(
                description,
                extra=[n.lower() for n in _filename_people(rec.filename)],
            )
        proposals = parse_object_proposals(objects_raw)

        face_ents = detect_faces(path)
        obj_ents, known_labels = detect_unknown_objects(path, proposals)
        if not obj_ents:
            obj_ents = detect_salient_blobs(path)
        for lab in known_labels:
            if lab.lower() not in {t.lower() for t in tags}:
                tags.append(lab.lower().replace(" ", "-")[:48])

        resolved: list[dict[str, Any]] = []
        entity_ids: list[str] = []
        for ent in face_ents + obj_ents:
            matched = self.repo.match_visual_entity(
                ent.kind,
                ent.embedding,
                threshold=(
                    self.settings.face_match_threshold
                    if ent.kind == "person"
                    else self.settings.object_match_threshold
                ),
                exclude_file_id=rec.id,
            )
            if matched:
                entity_id, score = matched
                self.log.info(
                    "entity match kind=%s id=%s score=%.3f path=%s",
                    ent.kind,
                    entity_id,
                    score,
                    path.name,
                )
            else:
                entity_id = mint_entity_id(ent.kind, ent.embedding)
            entity_ids.append(entity_id)
            resolved.append(
                {
                    "entity_id": entity_id,
                    "kind": ent.kind,
                    "label": ent.label,
                    "bbox": ent.bbox,
                    "embedding": ent.embedding,
                    "quality": ent.quality,
                }
            )
            if entity_id not in tags:
                tags.append(entity_id)

        subjects = list(dict.fromkeys(entity_ids))
        name_subjects = _filename_people(rec.filename)
        for name in name_subjects:
            if name not in subjects:
                subjects.append(name)

        lines: list[str] = []
        # Dense attributed facts from the cleaned caption (not one giant CoT dump).
        primary = subjects[:1] or name_subjects[:1] or [Path(rec.filename).stem or "image"]
        for sentence in _split_fact_sentences(description):
            lines.append(format_fact_line(primary, "fact", sentence[:512]))
        for name in name_subjects:
            lines.append(format_fact_line([name], "person", name))
        for e in resolved:
            lines.append(
                format_fact_line(
                    [e["entity_id"]],
                    "person" if e["kind"] == "person" else "topic",
                    e["label"],
                )
            )
        for lab in known_labels[:12]:
            lines.append(
                format_fact_line(
                    primary,
                    "topic",
                    lab[:200],
                )
            )

        # Keep keywords concrete — drop CoT/leak fragments and entity id noise from keyword list display.
        clean_tags = [
            t
            for t in tags
            if t
            and len(t) <= 40
            and " " not in t
            and t.count("-") <= 3
            and not t.startswith(("okay", "let", "first", "wait", "need", "user", "person_", "object_"))
        ][:24]

        card = _format_image_fact_card(
            path=path,
            filename=rec.filename,
            content_type=rec.content_type,
            modified_time=rec.modified_time or "",
            subjects=subjects,
            keywords=clean_tags,
            summary=description,
            lines=lines,
            version="llm-v3",
        )

        from marvinos_common.vision_text import is_real_vision_description
        from marvinos_common.util import file_times

        if not is_real_vision_description(description):
            retries = 0
            note = str(rec.processing_error or "")
            if note.startswith("vision caption retry "):
                try:
                    retries = int(note.split()[-1])
                except ValueError:
                    retries = 0
            if retries + 1 >= 3:
                rec.processing_status = "error"
                rec.processing_error = "vision: caption was empty"
            else:
                rec.processing_status = "pending_vision"
                rec.processing_error = f"vision caption retry {retries + 1}"
            rec.updated_at = utc_now()
            self.repo.upsert_file(rec)
            self.log.info(
                "vision caption missing path=%s status=%s",
                path,
                rec.processing_status,
            )
            return

        rec.image_description = description
        rec.summary = description
        rec.tags = json.dumps(clean_tags[:40])
        rec.fact_card = card
        rec.vision_prompt_version = desc_ver
        rec.processing_error = None

        # Pre-stamp so inotify events during exiftool are ignored.
        self.repo.mark_self_write(str(path), ttl_seconds=120.0)
        meta = write_image_description_keywords(
            path,
            description=description,
            keywords=clean_tags[:30],
        )
        if meta.written:
            try:
                rec.sha256 = sha256_file(path)
            except OSError as exc:
                self.log.info("rehash after meta write failed path=%s err=%s", path, exc)
            try:
                rec.size = path.stat().st_size
                _created, modified = file_times(path)
                if modified:
                    rec.modified_time = modified
            except OSError as exc:
                self.log.info("mtime refresh after meta write failed path=%s err=%s", path, exc)
            # Refresh stamp with post-write mtime and drop any echo jobs.
            self.repo.mark_self_write(str(path), ttl_seconds=120.0)
            self.log.info("self-write stamped path=%s (skip FS reindex echo)", path)
        elif meta.skipped_readonly:
            note = "metadata_write_skipped: read-only"
            rec.processing_error = note
            self.log.info("%s path=%s", note, path)
        elif meta.error:
            self.log.info(
                "metadata write failed path=%s err=%s", path, meta.error
            )

        if not path.is_file():
            self.repo.mark_deleted(rec.path)
            if self.settings.rag_enabled:
                self.repo.enqueue_job("rag_delete", rec.path, {"reason": "missing"})
            self.log.info("vision dropped missing path=%s", path)
            return
        rec.processing_status = "indexed"
        rec.indexed_at = utc_now()
        rec.updated_at = utc_now()
        file_id = self.repo.upsert_file(rec)
        self.repo.replace_visual_entities(file_id, resolved)
        apply_stored_names_to_file(self.repo, file_id)
        rec = self.repo.get_by_id(file_id) or rec
        self._export_vision_sidecar(rec)
        self._drop_indexed_sidecar(rec)
        self.log.info(
            "vision indexed path=%s faces=%s objects=%s tags=%s meta_written=%s",
            path,
            sum(1 for e in resolved if e["kind"] == "person"),
            sum(1 for e in resolved if e["kind"] == "object"),
            len(tags),
            meta.written,
        )
        self._propagate_siblings_after_vision(file_id, rec.sha256 or "")
        try:
            self.repo.record_stage_duration(
                "vision",
                time.monotonic() - t0,
                endpoint=getattr(ollama, "base_url", None),
            )
        except Exception:
            pass


def _rasterize_with_imagemagick(
    path: Path,
    *,
    max_width: int = _VISION_MAX_WIDTH,
    max_height: int = _VISION_MAX_HEIGHT,
    timeout: float = 30.0,
) -> bytes | None:
    """Fallback rasterizer for vector/exotic formats (SVG, XCF, AVIF, HDR) via ImageMagick."""
    import shutil
    import subprocess

    bin_path = shutil.which("magick") or shutil.which("convert")
    if not bin_path:
        return None
    cmd = [
        bin_path,
        "-background",
        "white",
        f"{path}[0]",
        "-flatten",
        "-thumbnail",
        f"{max_width}x{max_height}>",
        "png:-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout
    return None


def _image_b64_for_vision(
    path: Path,
    *,
    max_width: int = _VISION_MAX_WIDTH,
    max_height: int = _VISION_MAX_HEIGHT,
) -> tuple[str, int, int, bool]:
    """Return (base64, width, height, scaled) for Ollama VL.

    Images larger than a 1080p frame (1920×1080) are downscaled in-memory,
    preserving aspect ratio, then re-encoded as JPEG (or PNG when alpha).
    Falls back to ImageMagick for vector/exotic formats Pillow cannot decode.
    """
    from PIL import Image, ImageOps

    def _encode_pil(im: Image.Image) -> tuple[str, int, int, bool]:
        im = ImageOps.exif_transpose(im)
        src_w, src_h = im.size
        scale = min(1.0, float(max_width) / max(src_w, 1), float(max_height) / max(src_h, 1))
        scaled = scale < 0.999
        if scaled:
            new_w = max(1, int(round(src_w * scale)))
            new_h = max(1, int(round(src_h * scale)))
            im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
        else:
            new_w, new_h = src_w, src_h

        buf = io.BytesIO()
        has_alpha = im.mode in {"RGBA", "LA"} or (
            im.mode == "P" and "transparency" in im.info
        )
        if has_alpha:
            if im.mode != "RGBA":
                im = im.convert("RGBA")
            im.save(buf, format="PNG", optimize=True)
        else:
            if im.mode != "RGB":
                im = im.convert("RGB")
            im.save(buf, format="JPEG", quality=_VISION_JPEG_QUALITY, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii"), new_w, new_h, scaled

    try:
        with Image.open(path) as im:
            return _encode_pil(im)
    except Exception as pil_err:
        png_bytes = _rasterize_with_imagemagick(
            path, max_width=max_width, max_height=max_height
        )
        if not png_bytes:
            raise pil_err
        with Image.open(io.BytesIO(png_bytes)) as im:
            return _encode_pil(im)


def _clean_text(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"^```(?:\w+)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    return " ".join(t.split())


def _finalize_description(text: str, *, max_chars: int = 600) -> str:
    """Keep a factual caption; drop model chain-of-thought dumps."""
    return finalize_vision_description(text, max_chars=max_chars)


def _split_fact_sentences(text: str) -> list[str]:
    out: list[str] = []
    for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        s = s.strip(" -•\t")
        if len(s) < 8:
            continue
        if _META_SENT_RE.search(s):
            continue
        out.append(s)
        if len(out) >= 8:
            break
    return out


def _filename_people(filename: str) -> list[str]:
    """Pull CamelCase / and-separated names from stems like EricandJohn.png."""
    stem = Path(filename or "").stem
    if not stem:
        return []
    # EricandJohn / Eric_and_John / Eric-and-John / EricAndJohn
    bits = re.split(
        r"(?:_and_|-and-|_And_|-And-|(?<=[a-z])and(?=[A-Z])|(?<=[a-z])And(?=[A-Z])|\band\b|\bAnd\b)",
        stem,
    )
    names: list[str] = []
    for bit in bits:
        parts = re.findall(r"[A-Z][a-z]+|[A-Z]+(?![a-z])|[a-z]+", bit)
        if not parts and bit.strip():
            parts = [bit.strip()]
        for p in parts:
            p = p.strip(" _-")
            if len(p) < 2:
                continue
            if p.lower() in {"img", "image", "photo", "pic", "scan", "other", "images"}:
                continue
            pretty = p[:1].upper() + p[1:]
            if pretty not in names:
                names.append(pretty)
    return names[:6]


def _tags_from_description(description: str, extra: list[str] | None = None) -> list[str]:
    """Fallback concrete tags when the vision tagger returns CoT instead of JSON."""
    stop = {
        "the", "and", "with", "from", "that", "this", "have", "has", "are", "was",
        "person", "people", "left", "right", "some", "text", "clear", "maybe",
        "room", "image", "filename", "based", "about", "into", "onto",
    }
    out: list[str] = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,24}", description or ""):
        tok = raw.lower().strip("-")
        if tok in stop or len(tok) < 3:
            continue
        if tok not in out:
            out.append(tok)
        if len(out) >= 16:
            break
    for e in extra or []:
        e = (e or "").strip().lower().replace(" ", "-")
        if e and e not in out:
            out.append(e)
    return out[:24]


def _parse_tag_list(raw: str) -> list[str]:
    text = _clean_text(raw)
    m = re.search(r"\[[\s\S]*\]", text)
    if m:
        text = m.group(0)
    try:
        data = json.loads(text)
        if isinstance(data, list):
            tags = [
                str(x).strip().lower().replace(" ", "-")[:48]
                for x in data
                if str(x).strip()
                and len(str(x).strip()) <= 40
                and " " not in str(x).strip()
                and not _COT_MARKERS_RE.search(str(x))
            ]
            # Reject CoT-looking "tags"
            tags = [t for t in tags if t.count("-") <= 3 and not t.endswith(("-the", "-to", "-a"))]
            if len(tags) >= 2:
                return tags[:40]
    except json.JSONDecodeError:
        pass
    return []

def _format_image_fact_card(
    *,
    path: Path,
    filename: str,
    content_type: str,
    modified_time: str,
    subjects: list[str],
    keywords: list[str],
    summary: str,
    lines: list[str],
    version: str,
) -> str:
    identity = "\n".join(
        [
            f"fact_card_version: {version}",
            f"filename: {filename}",
            f"path: {path}",
            f"content_type: {content_type}",
            f"modified_time: {modified_time}",
            f"subjects: {', '.join(subjects)}",
            f"keywords: {', '.join(keywords)}",
            f"summary: {(summary or '').replace(chr(10), ' ').strip()}",
        ]
    )
    body_lines = "\n".join(lines) if lines else (
        "- subjects: [image] | kind: fact | text: no attributed facts yet"
    )
    return (
        "[[section:identity]]\n"
        f"{identity}\n\n"
        "[[section:lines]]\n"
        f"{body_lines}\n"
    )


def main() -> None:
    VisionIndexerService().run()


if __name__ == "__main__":
    main()
