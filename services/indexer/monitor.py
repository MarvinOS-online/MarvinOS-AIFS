from __future__ import annotations

import logging
import os
import select
import threading
import time
from pathlib import Path
from typing import Callable

from marvinos_common.util import should_exclude

EventCallback = Callable[[str, str, str | None], None]
RescanCallback = Callable[[], None]

DEFAULT_MAX_WATCHES = 65_536
DEFAULT_THIN_MAX_WATCHES = 16_384
DEFAULT_RESCAN_INTERVAL = 600.0


class FilesystemMonitor:
    """Single-thread, exclusion-aware Linux inotify monitor with periodic-rescan fallback.

    Uses one Linux inotify FD (via watchdog.observers.inotify_c.Inotify) and ONE
    reader thread regardless of how many directories are watched, skipping hidden
    and excluded directories before registering watches.

    Never uses watchdog.PollingObserver (which ignores exclusions and holds two
    full DirectorySnapshot dicts in RAM simultaneously).
    """

    def __init__(
        self,
        roots: list[Path],
        callback: EventCallback,
        log: logging.Logger,
        *,
        exclusions: set[str] | None = None,
        exclude_hidden: bool = True,
        path_prefixes: list[str] | None = None,
        rescan_callback: RescanCallback | None = None,
        prefer_periodic: bool = False,
        rescan_interval: float | None = None,
        max_watches: int | None = None,
    ):
        self.roots = roots
        self.callback = callback
        self.log = log
        self.exclusions = exclusions or set()
        self.exclude_hidden = exclude_hidden
        self.path_prefixes = path_prefixes or []
        self.rescan_callback = rescan_callback
        self.prefer_periodic = prefer_periodic
        self.rescan_interval = float(
            rescan_interval
            if rescan_interval is not None
            else os.environ.get("MARVINOS_RESCAN_INTERVAL", DEFAULT_RESCAN_INTERVAL)
        )
        thin = os.environ.get("MARVINOS_MODE", "full").strip().lower() == "thin"
        default_cap = DEFAULT_THIN_MAX_WATCHES if thin else DEFAULT_MAX_WATCHES
        self.max_watches = int(
            max_watches
            if max_watches is not None
            else os.environ.get("MARVINOS_MAX_INOTIFY_WATCHES", default_cap)
        )
        self._inotify = None
        self._watched: set[str] = set()
        self._watch_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.mode: str = "stopped"

    def _is_excluded_dir(self, path: Path) -> bool:
        return should_exclude(
            path,
            self.exclusions,
            exclude_hidden=self.exclude_hidden,
            path_prefixes=self.path_prefixes,
        )

    def _add_watch_dir(self, dir_path: Path) -> bool:
        """Register one non-recursive watch on the single inotify FD."""
        key = str(dir_path)
        with self._watch_lock:
            if key in self._watched:
                return True
            if len(self._watched) >= self.max_watches:
                return False
            assert self._inotify is not None
            try:
                self._inotify._add_watch(os.fsencode(key), self._inotify.event_mask)
            except FileNotFoundError:
                return True
            except PermissionError:
                return True
            self._watched.add(key)
            return True

    def _emit_existing_files(self, root: Path) -> None:
        """Queue files that landed in a new directory before its watch existed."""
        stack: list[Path] = [root]
        while stack and not self._stop.is_set():
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                child = Path(entry.path)
                                if not self._is_excluded_dir(child):
                                    stack.append(child)
                                continue
                            if entry.is_file(follow_symlinks=False):
                                self.callback("create", entry.path, None)
                        except OSError:
                            continue
            except OSError:
                continue

    def _watch_tree(self, root: Path) -> bool:
        """Walk ``root`` skipping excluded/hidden dirs and register non-recursive watches."""
        stack: list[Path] = [root]
        while stack and not self._stop.is_set():
            cur = stack.pop()
            if not self._add_watch_dir(cur):
                return False
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        child = Path(entry.path)
                        if self._is_excluded_dir(child):
                            continue
                        stack.append(child)
            except OSError:
                continue
        return True

    def _inotify_loop(self) -> None:
        inotify = self._inotify
        if inotify is None:
            return
        pending_moves: dict[int, tuple[str, float, bool]] = {}
        while not self._stop.is_set():
            try:
                rlist, _, _ = select.select([inotify.fd], [], [], 0.5)
            except (OSError, ValueError):
                break
            if not rlist:
                # Flush stale unpaired move-from events as deletes.
                now = time.monotonic()
                for cookie, (src_p, ts, is_dir) in list(pending_moves.items()):
                    if now - ts > 1.0:
                        pending_moves.pop(cookie, None)
                        self.callback("delete_dir" if is_dir else "delete", src_p, None)
                continue
            try:
                events = inotify.read_events()
            except OSError:
                break
            for ev in events:
                if self._stop.is_set():
                    break
                try:
                    src = os.fsdecode(ev.src_path)
                except Exception:
                    continue
                if ev.is_directory:
                    if ev.is_moved_from:
                        pending_moves[ev.cookie] = (src, time.monotonic(), True)
                        continue
                    if ev.is_delete:
                        self.callback("delete_dir", src, None)
                        continue
                    if ev.is_create or ev.is_moved_to:
                        prev = pending_moves.pop(ev.cookie, None) if ev.is_moved_to else None
                        p = Path(src)
                        if prev:
                            self.callback("move_dir", prev[0], src)
                        if not self._is_excluded_dir(p):
                            try:
                                self._watch_tree(p)
                                # mkdir + immediate file copy can beat the new
                                # directory watch; index files already present.
                                self._emit_existing_files(p)
                            except OSError:
                                pass
                    continue
                if ev.is_moved_from:
                    pending_moves[ev.cookie] = (src, time.monotonic(), False)
                elif ev.is_moved_to:
                    prev = pending_moves.pop(ev.cookie, None)
                    if prev:
                        self.callback("move", prev[0], src)
                    else:
                        self.callback("create", src, None)
                elif ev.is_create:
                    self.callback("create", src, None)
                elif ev.is_modify or ev.is_close_write:
                    self.callback("modify", src, None)
                elif ev.is_delete:
                    self.callback("delete", src, None)

    def _start_periodic(self, reason: str) -> None:
        self.mode = "periodic"
        interval = max(60.0, self.rescan_interval)
        self.log.info(
            "monitor using lightweight periodic rescan every %.0fs (%s; no snapshot RAM)",
            interval,
            reason,
        )
        if self.rescan_callback is None:
            return

        def _loop() -> None:
            while not self._stop.wait(timeout=interval):
                try:
                    self.rescan_callback()
                except Exception as exc:  # noqa: BLE001
                    self.log.info("periodic rescan failed err=%s", exc)

        self._thread = threading.Thread(
            target=_loop, daemon=True, name="indexer-periodic-rescan"
        )
        self._thread.start()

    def start(self) -> None:
        self._stop.clear()
        env_mode = os.environ.get("MARVINOS_MONITOR_MODE", "").strip().lower()
        if env_mode == "periodic" or (self.prefer_periodic and env_mode != "inotify"):
            self._start_periodic("thin/periodic mode")
            return
        if not self.roots:
            self._start_periodic("no scan roots")
            return

        try:
            from watchdog.observers.inotify_c import Inotify

            # Single inotify FD anchored at first root (non-recursive).
            self._inotify = Inotify(os.fsencode(str(self.roots[0])), recursive=False)
            self._watched.add(str(self.roots[0]))
            for root in self.roots:
                self.log.info(
                    "watching root=%s (single-fd exclusion-aware inotify, cap=%s)",
                    root,
                    self.max_watches,
                )
                if not self._watch_tree(root):
                    raise OSError(
                        f"watch cap {self.max_watches} reached while scanning {root}"
                    )
            self.mode = "inotify"
            self._thread = threading.Thread(
                target=self._inotify_loop, daemon=True, name="indexer-inotify"
            )
            self._thread.start()
            self.log.info("inotify active watches=%s (1 thread)", len(self._watched))
        except Exception as exc:  # noqa: BLE001
            self.log.info(
                "inotify watch setup skipped (%s); switching to periodic rescan",
                exc,
            )
            if self._inotify is not None:
                try:
                    self._inotify.close()
                except Exception:
                    pass
                self._inotify = None
            with self._watch_lock:
                self._watched.clear()
            self._start_periodic(str(exc))

    def stop(self) -> None:
        self._stop.set()
        if self._inotify is not None:
            try:
                self._inotify.close()
            except Exception:
                pass
            self._inotify = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self.mode = "stopped"
