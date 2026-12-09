"""Flag for a setup-time GPU embedding benchmark run.

While the flag is fresh, the peer gateway refuses GPU-consuming requests from
peers (HTTP 429 + Retry-After, which clients already back off on) so the
benchmark sees an idle GPU. The flag is written by ``bench-rag-parallel.py``
and removed when it finishes. A stale flag (crashed run) expires by age.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

DEFAULT_FLAG = "/run/marvinos/gpu-bench.lock"
DEFAULT_MAX_AGE_SEC = 3600.0


def flag_path() -> Path:
    return Path(os.environ.get("MARVINOS_GPU_BENCH_FLAG", DEFAULT_FLAG))


def is_active(max_age_sec: float = DEFAULT_MAX_AGE_SEC, *, now: float | None = None) -> bool:
    try:
        mtime = flag_path().stat().st_mtime
    except OSError:
        return False
    current = time.time() if now is None else now
    return (current - mtime) <= max_age_sec


def write_flag(info: dict[str, Any]) -> bool:
    path = flag_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        payload = {**info, "started_at": time.time()}
        tmp.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def clear_flag() -> None:
    try:
        flag_path().unlink()
    except OSError:
        pass
