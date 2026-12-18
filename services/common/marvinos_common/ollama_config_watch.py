"""Detect Ollama GPU/endpoint config changes so indexers can rebuild workers."""

from __future__ import annotations

import time
from pathlib import Path

# Files that change which sticky Ollama URLs / per-GPU concurrency workers use.
WATCHED_CONFIG_NAMES = (
    "ollama_gpus.json",
    "ollama_endpoints.json",
    "rag-concurrency.json",
    "peer-links.json",
)


def ollama_config_fingerprint(config_dir: Path) -> tuple[tuple[str, int, int], ...]:
    """Stable fingerprint of watched config files (name, mtime_ns, size)."""
    root = Path(config_dir)
    rows: list[tuple[str, int, int]] = []
    for name in WATCHED_CONFIG_NAMES:
        path = root / name
        try:
            st = path.stat()
            rows.append((name, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            rows.append((name, 0, 0))
    return tuple(rows)


class OllamaConfigWatcher:
    """Poll config files; report a change only after the new state has settled."""

    def __init__(self, config_dir: Path, *, settle_seconds: float = 1.5) -> None:
        self.config_dir = Path(config_dir)
        self.settle_seconds = max(0.0, float(settle_seconds))
        self._seen = ollama_config_fingerprint(self.config_dir)
        self._pending: tuple[tuple[str, int, int], ...] | None = None
        self._pending_since = 0.0

    def poll_ready(self) -> bool:
        """True once watched files changed and the new fingerprint held steady."""
        fp = ollama_config_fingerprint(self.config_dir)
        now = time.monotonic()
        if fp == self._seen:
            self._pending = None
            return False
        if fp != self._pending:
            self._pending = fp
            self._pending_since = now
            return False
        if (now - self._pending_since) >= self.settle_seconds:
            self._seen = fp
            self._pending = None
            return True
        return False

    def mark_current(self) -> None:
        self._seen = ollama_config_fingerprint(self.config_dir)
        self._pending = None
