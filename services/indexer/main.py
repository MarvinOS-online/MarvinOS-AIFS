from __future__ import annotations

import json
import os
import signal
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
from marvinos_common.ollama_config_watch import OllamaConfigWatcher
from marvinos_common.prompts import PromptLoader
from marvinos_common.sidecar import (
    companion_path_for_sidecar,
    drop_sidecar,
    find_matching_sidecar,
    path_is_index_supported,
    sha256_lock,
    sidecar_path_for,
    write_sidecar,
)
from marvinos_common.util import (
    classify_content,
    detect_mime,
    is_indexable,
    is_stable,
    iter_scannable_files,
    setup_logging,
    sha256_file,
    should_exclude,
)
from marvinos_common.worker_activity import EndpointExclusiveLock, WorkerActivityStore

from monitor import FilesystemMonitor
from processor import process_path


class IndexerService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.settings.ensure_dirs()
        self.log = setup_logging(self.settings.logs_dir, "indexer")
        self.repo = FSIRepository(self.settings.db_path)
        self._bind_ollama_workers()
        self._lock_dir = self.settings.config_dir / "locks"
        self.prompts = PromptLoader(self.settings.prompts_dir)
        self._activity = WorkerActivityStore(
            self.settings.config_dir / "worker_activity.json"
        )
        try:
            self._activity.clear_role("text")
        except Exception:
            pass
        self._stop = threading.Event()
        self._worker_gen = 0
        self._worker_threads: list[threading.Thread] = []
        self._worker_lock = threading.Lock()
        self._config_watch = OllamaConfigWatcher(self.settings.config_dir)
        self.monitor: FilesystemMonitor | None = None
        self._scan_lock = threading.Lock()
        # Bounded single-thread debouncer: coalesces FS event bursts instead of
        # spawning one OS thread per event.
        self._debounce_lock = threading.Lock()
        self._debounce_pending: dict[str, tuple[float, str]] = {}
        self._debounce_cap = 10_000

    def stop(self, *_args) -> None:
        self.log.info("shutdown requested")
        self._stop.set()
        if self.monitor:
            self.monitor.stop()

    def _bind_ollama_workers(self) -> None:
        self._ollama_clients = self.settings.make_sticky_ollama_clients(role="text")
        # More FS workers than Ollama hosts: image path is cheap (no LLM) now.
        self._workers = self.settings.filesystem_indexer_parallelism()
        self._text_concurrency = self.settings.text_concurrency_per_endpoint()
        # Cap concurrent text LLM calls per sticky URL (FS workers stay high).
        self._text_slots: dict[str, threading.BoundedSemaphore] = {
            c.base_url.rstrip("/"): threading.BoundedSemaphore(self._text_concurrency)
            for c in self._ollama_clients
        }
        self.log.info(
            "ollama sticky endpoints=%s role=text fs_workers=%s "
            "text_concurrency_per_gpu=%s (FS pull-workers; LLM gated per endpoint)",
            [c.base_url for c in self._ollama_clients],
            self._workers,
            self._text_concurrency,
        )

    def _start_pull_workers(self) -> None:
        gen = self._worker_gen
        threads: list[threading.Thread] = []
        for worker_id in range(self._workers):
            thread = threading.Thread(
                target=self.queue_worker,
                args=(worker_id, gen),
                daemon=True,
                name=f"indexer-worker-{worker_id}-g{gen}",
            )
            thread.start()
            threads.append(thread)
        self._worker_threads = threads
        self.log.info("started %s sticky pull-workers gen=%s", self._workers, gen)

    def _reload_ollama_workers(self) -> None:
        """Tear down sticky pull-workers and bind them to the new endpoint map."""
        with self._worker_lock:
            if self._stop.is_set():
                return
            self.log.info("ollama config changed — rebuilding text sticky workers")
            self._worker_gen += 1
            old = list(self._worker_threads)
            for thread in old:
                thread.join(timeout=45.0)
            alive = [t.name for t in old if t.is_alive()]
            if alive:
                self.log.info(
                    "text workers still finishing in-flight jobs after reload: %s",
                    alive,
                )
            try:
                get_settings.cache_clear()
            except Exception:
                pass
            self.settings = get_settings()
            self._bind_ollama_workers()
            self._lock_dir = self.settings.config_dir / "locks"
            try:
                self._activity.clear_role("text")
            except Exception:
                pass
            self._start_pull_workers()
            self._config_watch.mark_current()

    def _maybe_reload_ollama_workers(self) -> None:
        if self._stop.is_set():
            return
        if self._config_watch.poll_ready():
            try:
                self._reload_ollama_workers()
            except Exception as exc:  # noqa: BLE001
                self.log.info(f"ollama worker reload failed err={exc}")

    def _periodic_rescan(self) -> None:
        if self._stop.is_set() or self.repo.indexing_held():
            return
        if not self._scan_lock.acquire(blocking=False):
            return
        try:
            self.initial_scan(force=False)
        finally:
            self._scan_lock.release()

    def initial_scan(self, *, force: bool = False) -> None:
        exclusions = self.settings.resolved_exclusions()
        path_prefixes = self.settings.resolved_exclusion_paths()
        exclude_hidden = self.settings.exclude_hidden
        indexable = self.settings.resolved_indexable_types()
        roots = self.settings.resolved_scan_roots()
        self.log.info(
            f"starting initial scan roots={roots} exclude_hidden={exclude_hidden} "
            f"indexable={sorted(indexable)} exclusions={sorted(exclusions)} "
            f"exclusion_paths={path_prefixes} force={force}"
        )
        for pref in path_prefixes:
            dropped = self.repo.mark_deleted_under_prefix(pref)
            if dropped:
                self.log.info(
                    "excluded path prefix=%s marked_deleted=%s", pref, dropped
                )
        if exclude_hidden:
            purged = self.repo.purge_hidden_jobs()
            self.log.info(f"purged hidden queued jobs count={purged}")

        known = self.repo.active_file_signatures()
        # Files that permanently fail (or hit the failure limit) are not requeued
        # on every scan; they only change when their size/mtime changes or via
        # a forced rebuild / Failed queue retry.
        blocked = {} if force else self.repo.blocked_error_signatures()
        blocked_skipped = 0
        stable_statuses = {"indexed", "unchanged", "pending_vision", "processing_vision"}
        seen: set[str] = set()
        batch: list[str] = []
        queued = 0
        skipped = 0
        payload = {"reason": "initial_scan"}

        for root in roots:
            if not root.exists():
                self.log.info(f"scan root missing: {root}")
                continue
            for path in iter_scannable_files(
                root,
                exclusions,
                exclude_hidden=exclude_hidden,
                path_prefixes=path_prefixes,
            ):
                if self._stop.is_set():
                    return
                try:
                    st = os.lstat(path)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    if not is_indexable(path, indexable):
                        continue
                    path_str = str(path)
                    seen.add(path_str)
                    if not force and path_str in blocked:
                        b_size, b_mtime = blocked[path_str]
                        if b_size == st.st_size:
                            b_iso = (
                                datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                                .replace(microsecond=0)
                                .isoformat()
                            )
                            if b_mtime == b_iso:
                                blocked_skipped += 1
                                continue
                    if not force and path_str in known:
                        db_size, db_mtime, db_status, db_error = known[path_str]
                        vision_caption_error = (
                            db_status == "error"
                            and str(db_error or "").startswith("vision:")
                        )
                        if (
                            (db_status in stable_statuses or vision_caption_error)
                            and db_size == st.st_size
                        ):
                            mtime_iso = (
                                datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                                .replace(microsecond=0)
                                .isoformat()
                            )
                            if db_mtime == mtime_iso:
                                skipped += 1
                                continue
                    batch.append(path_str)
                    if len(batch) >= 500:
                        queued += self.repo.enqueue_jobs_batch("index", batch, payload)
                        batch.clear()
                except OSError as exc:
                    self.log.info(f"skip unreadable path={path} err={exc}")

        if batch and not self._stop.is_set():
            queued += self.repo.enqueue_jobs_batch("index", batch, payload)
            batch.clear()

        # Mark missing, excluded, or unsupported files deleted
        rag_deletes: list[str] = []
        for existing in known:
            if existing in seen:
                continue
            under_root = any(
                existing == str(r) or existing.startswith(str(r) + "/") for r in roots
            )
            if not under_root:
                continue
            existing_path = Path(existing)
            if (
                should_exclude(
                    existing_path,
                    exclusions,
                    exclude_hidden=exclude_hidden,
                    path_prefixes=path_prefixes,
                )
                or not existing_path.exists()
                or not is_indexable(existing_path, indexable)
            ):
                self.repo.mark_deleted(existing)
                rag_deletes.append(existing)
        if rag_deletes:
            self.repo.enqueue_jobs_batch(
                "rag_delete",
                rag_deletes,
                {"reason": "missing_excluded_or_unsupported"},
            )
        # Also drop active rows whose stored content_type is no longer allowlisted
        dropped = self.repo.mark_deleted_by_content_types(indexable)
        if dropped:
            self.log.info(f"deleted unsupported content_type rows count={dropped}")
        self.repo.set_state("last_successful_scan", utc_now())
        self.log.info(
            f"initial scan scanned={len(seen)} queued={queued} skipped_unchanged={skipped} "
            f"skipped_blocked={blocked_skipped}"
        )

    def _first_boot_home_scan(self) -> None:
        """One-time /home scan after first boot so planted docs enter RAG.

        Later boots rely on inotify. The marker is written only after the
        extra scan finishes, so a crash retries on the next start.
        """
        marker = Path("/var/lib/marvinos/home-initial-scan.done")
        if marker.exists():
            return
        self.log.info("first-boot home scan starting")
        # Give plant-user-help a moment if it is still writing /home docs.
        time.sleep(2.0)
        self.initial_scan()
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(utc_now() + "\n", encoding="utf-8")
        except OSError as exc:
            self.log.info(f"first-boot home scan marker not written err={exc}")
            return
        self.log.info("first-boot home scan complete")

    def queue_worker(self, worker_id: int = 0, gen: int = 0) -> None:
        from marvinos_common.fleet import endpoint_can_accept_batch
        from marvinos_common.ollama_client import PeerRateLimited

        ollama = self._ollama_clients[worker_id % len(self._ollama_clients)]
        ep_key = ollama.base_url.rstrip("/")
        text_slot = self._text_slots.get(ep_key) or threading.BoundedSemaphore(
            self._text_concurrency
        )
        excl = EndpointExclusiveLock(self._lock_dir, ollama.base_url)
        while not self._stop.is_set() and self._worker_gen == gen:
            if self.repo.indexing_held():
                time.sleep(1.0)
                continue
            job = self.repo.claim_next_job(["index", "reprocess", "delete", "move"])
            if not job:
                time.sleep(self.settings.queue_poll_interval)
                continue
            try:
                if job.job_type in ("index", "reprocess"):
                    force = job.job_type == "reprocess"
                    # Drop FS-echo index jobs even if they slipped past enqueue.
                    if (
                        not force
                        and self.repo.is_self_write(job.path)
                    ):
                        self.log.info(f"self-write skip job id={job.id} path={job.path}")
                        self.repo.complete_job(job.id)  # type: ignore[arg-type]
                        continue
                    self.log.info(
                        "worker=%s ollama=%s claim job id=%s type=%s path=%s",
                        worker_id,
                        ollama.base_url,
                        job.id,
                        job.job_type,
                        job.path,
                    )
                    job_path = Path(job.path)
                    show_text_busy = False
                    try:
                        ct = classify_content(job_path, detect_mime(job_path))
                        show_text_busy = ct in ("text", "document")
                    except Exception:
                        show_text_busy = False
                    if show_text_busy and not endpoint_can_accept_batch(
                        ollama.base_url, "text"
                    ):
                        self.repo.release_job_wait(
                            job.id,
                            f"fair-share wait on {ollama.base_url}",
                            delay_seconds=2.0,
                        )  # type: ignore[arg-type]
                        time.sleep(2.0)
                        continue
                    # Text LLM: respect per-GPU concurrency (default 1). Extra FS
                    # workers keep hashing images; they must not pile generates
                    # onto the same Ollama URL. Shared flock yields to vision.
                    held_text_slot = False
                    held_excl = False
                    if show_text_busy:
                        if not text_slot.acquire(blocking=False):
                            self.repo.release_job_wait(
                                job.id,
                                f"text concurrency wait on {ollama.base_url}",
                                delay_seconds=0.5,
                            )  # type: ignore[arg-type]
                            time.sleep(0.5)
                            continue
                        held_text_slot = True
                        if not excl.acquire(blocking=False, shared=True):
                            text_slot.release()
                            held_text_slot = False
                            self.repo.release_job_wait(
                                job.id,
                                f"vision exclusive wait on {ollama.base_url}",
                                delay_seconds=0.5,
                            )  # type: ignore[arg-type]
                            time.sleep(0.5)
                            continue
                        held_excl = True
                        try:
                            self._activity.set_busy(
                                role="text",
                                endpoint=ollama.base_url,
                                path=job.path,
                                worker_id=worker_id,
                            )
                        except Exception:
                            pass
                    try:
                        process_path(
                            path=job_path,
                            repo=self.repo,
                            settings=self.settings,
                            ollama=ollama,
                            prompts=self.prompts,
                            log=self.log,
                            force=force,
                        )
                        if not job_path.exists():
                            self.repo.mark_deleted(str(job_path))
                            self.log.info("dropped missing path after index path=%s", job_path)
                    except Exception:
                        if not job_path.exists():
                            self.repo.mark_deleted(str(job_path))
                            self.log.info("dropped missing path after index error path=%s", job_path)
                        else:
                            raise
                    finally:
                        if show_text_busy:
                            try:
                                self._activity.clear(
                                    role="text",
                                    endpoint=ollama.base_url,
                                    path=job.path,
                                )
                            except Exception:
                                pass
                            if held_excl:
                                excl.release()
                            if held_text_slot:
                                text_slot.release()
                elif job.job_type == "delete":
                    self.repo.mark_deleted(job.path)
                    if self.settings.rag_enabled:
                        self.repo.enqueue_job("rag_delete", job.path, {})
                elif job.job_type == "move":
                    payload = json.loads(job.payload or "{}")
                    dest = payload.get("dest")
                    if dest and self.repo.is_self_write(dest):
                        self.log.info(
                            f"self-write skip move job id={job.id} dest={dest}"
                        )
                        self.repo.complete_job(job.id)  # type: ignore[arg-type]
                        continue
                    if dest:
                        dest_path = Path(dest)
                        self.repo.update_identity(
                            job.path,
                            dest,
                            str(self._root_for(dest_path)),
                            dest_path.name,
                        )
                        self.repo.enqueue_job("index", dest, {"reason": "move"})
                self.repo.complete_job(job.id)  # type: ignore[arg-type]
                if self.settings.is_thin_mode():
                    time.sleep(0.05)
            except PeerRateLimited as exc:
                self.log.info(
                    "job fair-share 429 id=%s path=%s retry_after=%s",
                    job.id,
                    job.path,
                    exc.retry_after,
                )
                self.repo.release_job_wait(
                    job.id,
                    str(exc),
                    delay_seconds=float(exc.retry_after or 2.0),
                )  # type: ignore[arg-type]
                time.sleep(exc.retry_after)
            except Exception as exc:
                self.log.info(f"job failed id={job.id} type={job.job_type} path={job.path} err={exc}")
                self.repo.fail_job(job.id, str(exc), retry=True)  # type: ignore[arg-type]

    def _root_for(self, path: Path) -> Path:
        for root in self.settings.resolved_scan_roots():
            try:
                path.resolve().relative_to(root.resolve())
                return root
            except Exception:
                continue
        return path.parent

    def _handle_create_dedup(self, path: Path) -> dict[str, object]:
        """Create-time SHA-256 dedup hook (import from sidecar or mark for export)."""
        payload: dict[str, object] = {"reason": "create"}
        try:
            digest = sha256_file(path)
        except OSError as exc:
            self.log.info("create dedup hash failed path=%s err=%s", path, exc)
            return payload
        if not digest:
            return payload
        payload["sha256"] = digest

        with sha256_lock(digest):
            known_sidecars: list[str] = []
            rec_sidecar = self.repo.get_embedding_sidecar(digest)
            if rec_sidecar and rec_sidecar.get("sidecar_path"):
                known_sidecars.append(str(rec_sidecar["sidecar_path"]))
            sibling_paths = self.repo.list_paths_by_sha256(
                digest, exclude_path=str(path)
            )
            found = find_matching_sidecar(
                path,
                digest,
                known_sidecar_paths=known_sidecars,
                sibling_file_paths=sibling_paths,
            )
            if found is not None:
                src_sidecar_path, data = found
                target_sidecar = sidecar_path_for(path)
                indexed_here = path_is_index_supported(
                    path,
                    self.settings.resolved_scan_roots(),
                    exclusions=self.settings.resolved_exclusions(),
                    exclude_hidden=self.settings.exclude_hidden,
                    path_prefixes=self.settings.resolved_exclusion_paths(),
                )
                if (
                    not indexed_here
                    and (target_sidecar != src_sidecar_path or not target_sidecar.is_file())
                ):
                    try:
                        self.repo.mark_self_write(str(target_sidecar), ttl_seconds=60.0)
                        write_sidecar(
                            path,
                            sha256=digest,
                            model=str(data.get("model") or ""),
                            chunks=list(data["chunks"]),
                            record_version=int(data.get("record_version") or 0),
                        )
                    except OSError as exc:
                        self.log.info(
                            "create dedup sidecar write failed path=%s err=%s",
                            path,
                            exc,
                        )
                self.repo.record_embedding_sidecar(
                    digest,
                    str(target_sidecar if target_sidecar.is_file() else src_sidecar_path),
                    str(path),
                    model=str(data.get("model") or ""),
                    vector_size=int(data.get("vector_size") or 0),
                    chunk_count=len(data["chunks"]),
                )
                payload["sidecar_imported"] = True
                self.log.info(
                    "create dedup imported sidecar sha256=%s path=%s from=%s chunks=%s",
                    digest[:12],
                    path,
                    src_sidecar_path,
                    len(data["chunks"]),
                )
                return payload

            payload["write_sidecar"] = True
            return payload

    def _export_roots(self) -> list[Path]:
        roots: list[Path] = []
        scan = []
        for root in self.settings.resolved_scan_roots():
            try:
                scan.append(root.resolve())
            except OSError:
                scan.append(root)
        candidates = [Path("/media"), Path("/mnt"), Path("/run/media")]
        try:
            mounts = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            mounts = []
        for line in mounts:
            parts = line.split()
            if len(parts) < 3:
                continue
            target = Path(parts[1].replace("\\040", " "))
            fstype = parts[2]
            # tmpfs mounts such as /tmp are scratch space, not copy-out destinations.
            if fstype in {"tmpfs", "devtmpfs", "proc", "sysfs", "cgroup", "cgroup2", "devpts", "securityfs", "pstore", "bpf", "tracefs", "debugfs", "fusectl", "configfs", "efivarfs", "mqueue", "hugetlbfs"}:
                if not (str(target) == "/media" or str(target).startswith("/media/") or str(target) == "/mnt" or str(target).startswith("/mnt/") or str(target).startswith("/run/media")):
                    continue
            candidates.append(target)
        seen: set[str] = set()
        for cand in candidates:
            try:
                if not cand.is_dir():
                    continue
                resolved = cand.resolve()
            except OSError:
                continue
            key = str(resolved)
            if key in seen or key in {"/", "/home", "/boot", "/usr", "/var", "/opt", "/run", "/tmp", "/var/tmp"}:
                continue
            if any(str(resolved) == str(root) or str(resolved).startswith(str(root) + "/") for root in scan):
                continue
            if key.startswith("/run/") and not (key == "/run/media" or key.startswith("/run/media/")):
                continue
            if any(key.startswith(str(existing) + "/") for existing in roots):
                continue
            if any(key == p or key.startswith(p + "/") for p in ("/proc", "/sys", "/dev", "/snap", "/boot", "/usr", "/opt/marvinos", "/var/lib", "/var/log")):
                continue
            seen.add(key)
            roots.append(resolved)
        for pref in self.settings.resolved_exclusion_paths():
            path = Path(pref)
            if path.is_dir():
                roots.append(path)
        return roots

    def _start_export_monitor(self) -> None:
        roots = self._export_roots()
        if not roots:
            return
        self.export_monitor = FilesystemMonitor(
            roots,
            self.on_export_event,
            self.log,
            exclusions=set(),
            exclude_hidden=True,
            path_prefixes=[],
            prefer_periodic=self.settings.is_thin_mode(),
        )
        self.export_monitor.start()
        self.log.info("sidecar export monitor roots=%s", roots)

    def _sidecar_maintenance(self) -> None:
        removed = 0
        for root in self.settings.resolved_scan_roots():
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not name.startswith(".") and name not in self.settings.resolved_exclusions()
                ]
                for name in filenames:
                    sidecar = Path(dirpath) / name
                    companion = companion_path_for_sidecar(sidecar)
                    if companion is None:
                        continue
                    if companion.exists() and not self._index_supported(companion):
                        continue
                    if not companion.exists() and not self._index_supported(Path(dirpath)):
                        continue
                    rec = self.repo.get_by_path(str(companion)) if companion.exists() else None
                    if companion.exists() and rec is None:
                        continue
                    if rec is not None:
                        rag_status = str(getattr(rec, "rag_status", "") or "")
                        proc = str(getattr(rec, "processing_status", "") or "")
                        if rag_status not in {"indexed", "skipped"}:
                            continue
                        if proc in {"pending_vision", "processing_vision"}:
                            continue
                    try:
                        sidecar.unlink()
                        removed += 1
                    except OSError:
                        continue
        if removed:
            self.log.info("removed indexed sidecars count=%s", removed)

    def _index_supported(self, path: Path) -> bool:
        return path_is_index_supported(
            path,
            self.settings.resolved_scan_roots(),
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
        )

    def on_export_event(self, event_type: str, src: str, dest: str | None = None) -> None:
        """Queue a sidecar export when an indexed file is copied outside the index."""
        if event_type == "delete":
            return
        path = Path(dest or src)
        if path.name.startswith(".") or not path.is_file():
            return
        if self._index_supported(path):
            return
        if self.repo.is_self_write(str(path)):
            return
        if not is_indexable(path, self.settings.resolved_indexable_types()):
            return
        self.repo.enqueue_job("export_sidecar", str(path), {"reason": event_type})

    def _drop_missing_path(self, path: str, *, directory: bool = False) -> None:
        """Remove a deleted file or folder from the index immediately."""
        if directory:
            dropped = self.repo.mark_deleted_under_prefix(path)
            cancelled = self.repo.cancel_jobs_under_prefix(path)
            self.log.info(
                "deleted folder path=%s rows=%s cancelled_jobs=%s",
                path,
                dropped,
                cancelled,
            )
            return
        self.repo.enqueue_job("delete", path, {})

    def on_fs_event(self, event_type: str, src: str, dest: str | None = None) -> None:
        path = Path(src)
        exclusions = self.settings.resolved_exclusions()
        path_prefixes = self.settings.resolved_exclusion_paths()
        exclude_hidden = self.settings.exclude_hidden
        indexable = self.settings.resolved_indexable_types()
        if event_type in {"delete", "delete_dir"}:
            self._drop_missing_path(src, directory=event_type == "delete_dir")
            return
        if should_exclude(
            path,
            exclusions,
            exclude_hidden=exclude_hidden,
            path_prefixes=path_prefixes,
        ):
            return
        # Ignore filesystem echoes from our own metadata writes (vision exiftool, etc.)
        # A real delete is never an echo: if the path is gone, drop it even when
        # vision just wrote metadata.
        if event_type not in {"delete", "delete_dir"} and (
            self.repo.is_self_write(src) or (dest and self.repo.is_self_write(dest))
        ):
            self.log.info(
                f"self-write skip event={event_type} path={src}"
                + (f" dest={dest}" if dest else "")
            )
            return
        if dest and should_exclude(
            Path(dest),
            exclusions,
            exclude_hidden=exclude_hidden,
            path_prefixes=path_prefixes,
        ):
            if event_type == "move":
                self.repo.enqueue_job("delete", src, {})
            elif event_type == "move_dir":
                self._drop_missing_path(src, directory=True)
            return
        if event_type == "move_dir" and dest:
            self._drop_missing_path(src, directory=True)
            return
        if event_type == "move" and dest:
            if not is_indexable(Path(dest), indexable):
                self.repo.enqueue_job("delete", src, {})
                return
            self.repo.enqueue_job("move", src, {"dest": dest})
            return
        if not is_indexable(path, indexable):
            return

        ready_at = time.monotonic() + float(self.settings.debounce_interval)
        key = str(path)
        with self._debounce_lock:
            if key in self._debounce_pending:
                prev_at, prev_type = self._debounce_pending[key]
                # Preserve "create" if a modify follows right after.
                keep_type = "create" if prev_type == "create" else event_type
                self._debounce_pending[key] = (max(prev_at, ready_at), keep_type)
            elif len(self._debounce_pending) < self._debounce_cap:
                self._debounce_pending[key] = (ready_at, event_type)

    def _debounce_worker(self) -> None:
        """Drain coalesced FS events on a single background thread."""
        while not self._stop.is_set():
            now = time.monotonic()
            due: list[tuple[str, str]] = []
            with self._debounce_lock:
                for p, (ready_at, etype) in list(self._debounce_pending.items()):
                    if ready_at <= now:
                        due.append((p, etype))
                        del self._debounce_pending[p]
            if not due:
                time.sleep(0.25)
                continue
            indexable = self.settings.resolved_indexable_types()
            for path_str, event_type in due:
                if self._stop.is_set():
                    return
                path = Path(path_str)
                if self.repo.is_self_write(path_str):
                    self.log.info(f"self-write skip after debounce path={path}")
                    continue
                if not is_stable(
                    path,
                    checks=self.settings.settle_checks,
                    interval=self.settings.settle_interval,
                ):
                    self.log.info(f"unstable skip path={path}")
                    continue
                if self.repo.is_self_write(path_str):
                    self.log.info(f"self-write skip after settle path={path}")
                    continue
                if not is_indexable(path, indexable):
                    continue
                if event_type == "create":
                    grace = max(
                        0.0, float(getattr(self.settings, "new_file_sidecar_delay", 5.0))
                    )
                    if grace > 0.0 and not sidecar_path_for(path).is_file():
                        deadline = time.monotonic() + grace
                        while time.monotonic() < deadline and not self._stop.is_set():
                            if sidecar_path_for(path).is_file():
                                break
                            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
                    payload = self._handle_create_dedup(path)
                    self.repo.enqueue_job("index", path_str, payload)
                else:
                    self.repo.enqueue_job("index", path_str, {"reason": event_type})

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.repo.set_state("monitor_status", "starting")
        if self.settings.exclude_hidden:
            purged = self.repo.purge_hidden_jobs()
            self.log.info(f"startup purged hidden queued jobs count={purged}")
        try:
            reclaimed = self.repo.reclaim_stale_jobs(
                ["index", "reprocess", "delete", "move"],
                older_than_seconds=None,
                reason="indexer startup: reclaimed interrupted processing job",
            )
            if reclaimed["total"]:
                self.log.info(
                    "startup reclaimed stale jobs requeued=%s errored=%s",
                    reclaimed["requeued"],
                    reclaimed["errored"],
                )
        except Exception as exc:  # noqa: BLE001
            self.log.info(f"startup stale job reclaim failed err={exc}")
        try:
            wait_fix = self.repo.requeue_admission_wait_errors()
            if wait_fix.get("requeued_jobs"):
                self.log.info(
                    "startup requeued admission-wait errors count=%s",
                    wait_fix["requeued_jobs"],
                )
        except Exception as exc:  # noqa: BLE001
            self.log.info(f"startup admission-wait requeue failed err={exc}")
        # Start pull-workers before heavy DB maintenance so the queue keeps draining.
        self._start_pull_workers()

        def _startup_maintenance() -> None:
            try:
                materialized = self.repo.materialize_structured_fact_cards()
                if materialized:
                    self.log.info(
                        f"materialized structured fact cards count={materialized}"
                    )
                # Brand-leak and thin-fact-card reprocess are manual only now:
                # POST /ops/reprocess with mode=leak_cleanup or fact_card_refresh.
            except Exception as exc:  # noqa: BLE001
                self.log.info(f"startup maintenance failed err={exc}")

        threading.Thread(
            target=_startup_maintenance,
            daemon=True,
            name="indexer-startup-maintenance",
        ).start()
        threading.Thread(
            target=self._debounce_worker,
            daemon=True,
            name="indexer-debouncer",
        ).start()
        threading.Thread(
            target=self._sidecar_maintenance,
            daemon=True,
            name="indexer-sidecar-maintenance",
        ).start()
        roots = [r for r in self.settings.resolved_scan_roots() if r.exists()]
        self.monitor = FilesystemMonitor(
            roots,
            self.on_fs_event,
            self.log,
            exclusions=self.settings.resolved_exclusions(),
            exclude_hidden=self.settings.exclude_hidden,
            path_prefixes=self.settings.resolved_exclusion_paths(),
            rescan_callback=self._periodic_rescan,
            prefer_periodic=self.settings.is_thin_mode(),
        )
        self.monitor.start()
        self._start_export_monitor()
        self.repo.set_state("monitor_status", f"running:{self.monitor.mode}")
        self.log.info("indexer running (monitor=%s)", self.monitor.mode)
        with self._scan_lock:
            self.initial_scan()
            self._first_boot_home_scan()
        last_stale_reclaim = time.monotonic()
        while not self._stop.is_set():
            self._maybe_reload_ollama_workers()
            if self.repo.indexing_held():
                time.sleep(1)
                continue
            now_m = time.monotonic()
            if now_m - last_stale_reclaim >= 60.0:
                last_stale_reclaim = now_m
                try:
                    reclaimed = self.repo.reclaim_stale_jobs(
                        ["index", "reprocess", "delete", "move"],
                        older_than_seconds=600.0,
                        reason="indexer timeout: stale processing job >600s",
                    )
                    if reclaimed["total"]:
                        self.log.info(
                            "reclaimed stale indexer jobs requeued=%s errored=%s",
                            reclaimed["requeued"],
                            reclaimed["errored"],
                        )
                except Exception as exc:  # noqa: BLE001
                    self.log.info(f"stale indexer job reclaim failed err={exc}")
            rebuild = self.repo.get_state("rebuild_requested")
            if rebuild:
                self.log.info(f"rebuild requested at={rebuild}")
                self.repo.set_state("rebuild_requested", "")
                self.initial_scan(force=True)
            time.sleep(1)
        try:
            self._activity.clear_role("text")
        except Exception:
            pass
        self.repo.set_state("monitor_status", "stopped")
        self.log.info("indexer stopped")


def main() -> None:
    IndexerService().run()


if __name__ == "__main__":
    main()
