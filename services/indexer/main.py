from __future__ import annotations

import json
import signal
import threading
import time
from pathlib import Path

from marvinos_common.config import get_settings
from marvinos_common.db import FSIRepository, utc_now
from marvinos_common.prompts import PromptLoader
from marvinos_common.sidecar import (
    find_matching_sidecar,
    sha256_lock,
    sidecar_path_for,
    write_sidecar,
)
from marvinos_common.util import (
    is_indexable,
    is_stable,
    iter_scannable_files,
    setup_logging,
    sha256_file,
    should_exclude,
)

from monitor import FilesystemMonitor
from processor import process_path


class IndexerService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.settings.ensure_dirs()
        self.log = setup_logging(self.settings.logs_dir, "indexer")
        self.repo = FSIRepository(self.settings.db_path)
        self._ollama_clients = self.settings.make_sticky_ollama_clients(role="text")
        # More FS workers than Ollama hosts: image path is cheap (no LLM) now.
        self._workers = self.settings.filesystem_indexer_parallelism()
        self.log.info(
            "ollama sticky endpoints=%s role=text fs_workers=%s (pull-next when free; Ollama only for text)",
            [c.base_url for c in self._ollama_clients],
            self._workers,
        )
        self.prompts = PromptLoader(self.settings.prompts_dir)
        self._stop = threading.Event()
        self.monitor: FilesystemMonitor | None = None

    def stop(self, *_args) -> None:
        self.log.info("shutdown requested")
        self._stop.set()
        if self.monitor:
            self.monitor.stop()

    def initial_scan(self) -> None:
        exclusions = self.settings.resolved_exclusions()
        path_prefixes = self.settings.resolved_exclusion_paths()
        exclude_hidden = self.settings.exclude_hidden
        indexable = self.settings.resolved_indexable_types()
        roots = self.settings.resolved_scan_roots()
        self.log.info(
            f"starting initial scan roots={roots} exclude_hidden={exclude_hidden} "
            f"indexable={sorted(indexable)} exclusions={sorted(exclusions)} "
            f"exclusion_paths={path_prefixes}"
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
        seen: set[str] = set()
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
                    if not path.is_file():
                        continue
                    if path.is_symlink():
                        continue
                    if not is_indexable(path, indexable):
                        continue
                    seen.add(str(path))
                    self.repo.enqueue_job("index", str(path), {"reason": "initial_scan"})
                except OSError as exc:
                    self.log.info(f"skip unreadable path={path} err={exc}")
        # Mark missing, excluded, or unsupported files deleted
        for existing in self.repo.all_active_paths():
            under_root = any(
                existing == str(r) or existing.startswith(str(r) + "/") for r in roots
            )
            if not under_root:
                continue
            existing_path = Path(existing)
            if existing not in seen:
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
                    self.repo.enqueue_job(
                        "rag_delete", existing, {"reason": "missing_excluded_or_unsupported"}
                    )
        # Also drop active rows whose stored content_type is no longer allowlisted
        dropped = self.repo.mark_deleted_by_content_types(indexable)
        if dropped:
            self.log.info(f"deleted unsupported content_type rows count={dropped}")
        self.repo.set_state("last_successful_scan", utc_now())
        self.log.info(f"initial scan queued files={len(seen)}")

    def queue_worker(self, worker_id: int = 0) -> None:
        ollama = self._ollama_clients[worker_id % len(self._ollama_clients)]
        while not self._stop.is_set():
            if self.repo.indexing_paused():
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
                    process_path(
                        path=Path(job.path),
                        repo=self.repo,
                        settings=self.settings,
                        ollama=ollama,
                        prompts=self.prompts,
                        log=self.log,
                        force=force,
                    )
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
                if target_sidecar != src_sidecar_path or not target_sidecar.is_file():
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

    def on_fs_event(self, event_type: str, src: str, dest: str | None = None) -> None:
        path = Path(src)
        exclusions = self.settings.resolved_exclusions()
        path_prefixes = self.settings.resolved_exclusion_paths()
        exclude_hidden = self.settings.exclude_hidden
        indexable = self.settings.resolved_indexable_types()
        if should_exclude(
            path,
            exclusions,
            exclude_hidden=exclude_hidden,
            path_prefixes=path_prefixes,
        ):
            return
        # Ignore filesystem echoes from our own metadata writes (vision exiftool, etc.)
        if self.repo.is_self_write(src) or (dest and self.repo.is_self_write(dest)):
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
            return
        if event_type == "delete":
            self.repo.enqueue_job("delete", src, {})
            return
        if event_type == "move" and dest:
            if not is_indexable(Path(dest), indexable):
                self.repo.enqueue_job("delete", src, {})
                return
            self.repo.enqueue_job("move", src, {"dest": dest})
            return
        if not is_indexable(path, indexable):
            return

        def _later() -> None:
            time.sleep(self.settings.debounce_interval)
            if self.repo.is_self_write(str(path)):
                self.log.info(f"self-write skip after debounce path={path}")
                return
            if not is_stable(
                path,
                checks=self.settings.settle_checks,
                interval=self.settings.settle_interval,
            ):
                self.log.info(f"unstable skip path={path}")
                return
            if self.repo.is_self_write(str(path)):
                self.log.info(f"self-write skip after settle path={path}")
                return
            if not is_indexable(path, indexable):
                return
            if event_type == "create":
                # Give remote copies a brief grace window for a companion
                # .<name>.marvinos.json sidecar to arrive before dedup/indexing.
                grace = max(0.0, float(getattr(self.settings, "new_file_sidecar_delay", 5.0)))
                if grace > 0.0 and not sidecar_path_for(path).is_file():
                    deadline = time.monotonic() + grace
                    while time.monotonic() < deadline and not self._stop.is_set():
                        if sidecar_path_for(path).is_file():
                            break
                        time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
                payload = self._handle_create_dedup(path)
                self.repo.enqueue_job("index", str(path), payload)
            else:
                self.repo.enqueue_job("index", str(path), {"reason": event_type})

        threading.Thread(target=_later, daemon=True).start()

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        self.repo.set_state("monitor_status", "starting")
        if self.settings.exclude_hidden:
            purged = self.repo.purge_hidden_jobs()
            self.log.info(f"startup purged hidden queued jobs count={purged}")
        # Start pull-workers before heavy DB maintenance so the queue keeps draining.
        for worker_id in range(self._workers):
            threading.Thread(
                target=self.queue_worker,
                args=(worker_id,),
                daemon=True,
                name=f"indexer-worker-{worker_id}",
            ).start()
        self.log.info("started %s sticky pull-workers", self._workers)

        def _startup_maintenance() -> None:
            scan_prefixes = [str(r) for r in self.settings.resolved_scan_roots()]
            try:
                polluted = self.repo.queue_polluted_brand_reprocess(
                    path_prefixes=scan_prefixes
                )
                if polluted:
                    self.log.info(f"queued polluted brand reprocess count={polluted}")
                materialized = self.repo.materialize_structured_fact_cards()
                if materialized:
                    self.log.info(
                        f"materialized structured fact cards count={materialized}"
                    )
                thin_cards = self.repo.queue_thin_fact_card_reprocess(
                    path_prefixes=scan_prefixes
                )
                if thin_cards:
                    self.log.info(
                        f"queued thin fact-card reprocess count={thin_cards}"
                    )
            except Exception as exc:  # noqa: BLE001
                self.log.info(f"startup maintenance failed err={exc}")

        threading.Thread(
            target=_startup_maintenance,
            daemon=True,
            name="indexer-startup-maintenance",
        ).start()
        self.initial_scan()
        roots = [r for r in self.settings.resolved_scan_roots() if r.exists()]
        self.monitor = FilesystemMonitor(roots, self.on_fs_event, self.log)
        self.monitor.start()
        self.repo.set_state("monitor_status", "running")
        self.log.info("indexer running")
        while not self._stop.is_set():
            if self.repo.indexing_paused():
                time.sleep(1)
                continue
            rebuild = self.repo.get_state("rebuild_requested")
            if rebuild:
                self.log.info(f"rebuild requested at={rebuild}")
                self.repo.set_state("rebuild_requested", "")
                self.initial_scan()
            time.sleep(1)
        self.repo.set_state("monitor_status", "stopped")
        self.log.info("indexer stopped")


def main() -> None:
    IndexerService().run()


if __name__ == "__main__":
    main()
