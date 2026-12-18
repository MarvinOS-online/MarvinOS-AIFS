"""Maintain /etc/marvinos/rag-concurrency.json across GPU port / fleet changes.

Setup's ``bench-rag-parallel.py`` keys entries by Ollama URL. When
``apply-ollama-gpus`` reassigns ports (or a GPU leaves), those keys go stale.
This module remaps by GPU UUID and drops URLs that are no longer active.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

BENCH_PATH = Path(
    os.environ.get("MARVINOS_RAG_BENCH_JSON", "/etc/marvinos/rag-concurrency.json")
)
GPUS_PATH = Path(
    os.environ.get("INDEXER_CONFIG_DIR", "/opt/MarvinOS_Data/indexer/config")
) / "ollama_gpus.json"


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def load_bench(path: Path | None = None) -> dict[str, Any]:
    p = path or BENCH_PATH
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_bench(data: dict[str, Any], path: Path | None = None) -> None:
    p = path or BENCH_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o644)
    except OSError:
        pass
    os.replace(tmp, p)


def _current_local_targets(gpus_path: Path | None = None) -> list[dict[str, Any]]:
    path = gpus_path or GPUS_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    out: list[dict[str, Any]] = []
    for g in raw.get("gpus") or []:
        if not isinstance(g, dict) or not g.get("enabled"):
            continue
        if g.get("rag") is False:
            continue
        try:
            port = int(g.get("port") or 11434)
            idx = int(g.get("index", 0))
        except (TypeError, ValueError):
            continue
        out.append(
            {
                "url": f"http://127.0.0.1:{port}",
                "port": port,
                "gpu_index": idx,
                "gpu_name": str(g.get("name") or f"GPU {idx}"),
                "gpu_uuid": str(g.get("uuid") or ""),
                "memory_mib": int(g.get("memory_mib") or 0),
                "primary": bool(g.get("primary") or port == 11434),
            }
        )
    out.sort(key=lambda t: (0 if t["primary"] else 1, t["port"]))
    return out


def remap_bench_to_gpus(
    *,
    bench_path: Path | None = None,
    gpus_path: Path | None = None,
    fallback_parallel: int | None = None,
) -> bool:
    """Rewrite bench ``gpus`` keys to match current local RAG Ollama ports.

    Matches prior measurements by ``gpu_uuid`` (preferred) or ``gpu_name``.
    Drops entries for GPUs that are gone. Returns True when the file changed.
    """
    path = bench_path or BENCH_PATH
    data = load_bench(path)
    old_gpus = data.get("gpus") if isinstance(data.get("gpus"), dict) else {}
    targets = _current_local_targets(gpus_path)

    by_uuid: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for entry in old_gpus.values():
        if not isinstance(entry, dict):
            continue
        uid = str(entry.get("gpu_uuid") or "").strip()
        name = str(entry.get("gpu_name") or "").strip()
        if uid:
            by_uuid[uid] = entry
        if name:
            by_name.setdefault(name, entry)

    if fallback_parallel is None:
        try:
            fallback_parallel = int(
                os.environ.get("MARVINOS_RAG_CONCURRENCY_PER_GPU")
                or data.get("primary_best_parallel")
                or 2
            )
        except (TypeError, ValueError):
            fallback_parallel = 2
    fallback_parallel = max(1, min(10, int(fallback_parallel)))

    claimed: set[int] = set()
    assigned: dict[str, dict[str, Any]] = {}  # url -> prior measurement

    def _take(cand: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(cand, dict):
            return None
        cid = id(cand)
        if cid in claimed:
            return None
        claimed.add(cid)
        return cand

    # Pass 1: UUID (stable across port changes). Pass 2: name. Never bind by
    # stale URL alone — that is what left the 3090 curve on :11434 after remap.
    for t in targets:
        if t.get("gpu_uuid") and t["gpu_uuid"] in by_uuid:
            prev = _take(by_uuid[t["gpu_uuid"]])
            if prev is not None:
                assigned[t["url"]] = prev
    for t in targets:
        if t["url"] in assigned:
            continue
        if t.get("gpu_name") and t["gpu_name"] in by_name:
            prev = _take(by_name[t["gpu_name"]])
            if prev is not None:
                assigned[t["url"]] = prev

    new_gpus: dict[str, Any] = {}
    for t in targets:
        url = t["url"]
        prev = assigned.get(url)
        if isinstance(prev, dict) and int(prev.get("best_parallel") or 0) >= 1:
            entry = dict(prev)
        else:
            entry = {
                "best_parallel": fallback_parallel,
                "peak_chunks_per_sec": 0.0,
                "results": [],
                "note": "seeded after GPU remap; re-run marvinos-setup bench to measure",
            }
        # Identity fields always follow live hardware / ports.
        for drop in ("url", "port", "gpu_index", "gpu_name", "gpu_uuid", "memory_mib", "primary"):
            entry.pop(drop, None)
        entry.update(
            {
                "url": url,
                "port": int(t["port"]),
                "gpu_index": int(t["gpu_index"]),
                "gpu_name": t["gpu_name"],
                "gpu_uuid": t.get("gpu_uuid") or "",
                "memory_mib": int(t.get("memory_mib") or 0),
                "primary": bool(t.get("primary")),
                "best_parallel": max(1, int(entry.get("best_parallel") or fallback_parallel)),
            }
        )
        new_gpus[url] = entry

    primary_best = fallback_parallel
    for t in targets:
        if t.get("primary") and t["url"] in new_gpus:
            try:
                primary_best = max(1, int(new_gpus[t["url"]].get("best_parallel") or fallback_parallel))
            except (TypeError, ValueError):
                primary_best = fallback_parallel
            break
    if not targets and int(data.get("primary_best_parallel") or 0) >= 1:
        primary_best = int(data["primary_best_parallel"])

    new_data = {
        "model": data.get("model") or "qwen3-embedding:0.6b",
        "measured_at": data.get("measured_at") or "",
        "primary_best_parallel": primary_best,
        "gpus": new_gpus,
    }
    if data.get("remapped_at"):
        new_data["remapped_at"] = data["remapped_at"]

    # Detect change without churning measured_at.
    old_cmp = {
        "model": data.get("model"),
        "primary_best_parallel": data.get("primary_best_parallel"),
        "gpus": old_gpus,
    }
    new_cmp = {
        "model": new_data["model"],
        "primary_best_parallel": new_data["primary_best_parallel"],
        "gpus": new_gpus,
    }
    if old_cmp == new_cmp:
        return False

    from datetime import datetime, timezone

    new_data["remapped_at"] = (
        datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    )
    if not new_data.get("measured_at"):
        new_data["measured_at"] = new_data["remapped_at"]
    write_bench(new_data, path)
    return True


def drop_urls_from_bench(
    urls: Iterable[str],
    *,
    bench_path: Path | None = None,
) -> bool:
    """Remove one or more Ollama URLs from the bench map (fleet unlink / GPU gone)."""
    path = bench_path or BENCH_PATH
    data = load_bench(path)
    gpus = data.get("gpus") if isinstance(data.get("gpus"), dict) else {}
    if not gpus:
        return False
    drop = {_norm_url(u) for u in urls if _norm_url(u)}
    if not drop:
        return False
    kept = {k: v for k, v in gpus.items() if _norm_url(k) not in drop}
    if len(kept) == len(gpus):
        return False
    data["gpus"] = kept
    if kept:
        # Refresh primary_best from remaining primary or first entry.
        primary_best = int(data.get("primary_best_parallel") or 2)
        for entry in kept.values():
            if isinstance(entry, dict) and entry.get("primary"):
                try:
                    primary_best = max(1, int(entry.get("best_parallel") or primary_best))
                except (TypeError, ValueError):
                    pass
                break
        data["primary_best_parallel"] = primary_best
    write_bench(data, path)
    return True


def related_endpoint_urls(url: str) -> set[str]:
    """Expand a peer/gateway/Ollama URL to variants that may appear in status EMAs."""
    raw = _norm_url(url)
    if not raw:
        return set()
    out = {raw}
    try:
        from marvinos_common.peer_links import gateway_base

        base = gateway_base(raw)
    except Exception:
        base = raw
    if base:
        out.add(base)
        out.add(f"{base}/peer/ollama")
        # Legacy direct Ollama TLS publish on :11443
        try:
            from urllib.parse import urlparse

            p = urlparse(base if "://" in base else f"https://{base}")
            host = (p.hostname or "").lower()
            if host:
                out.add(f"https://{host}:11443")
                out.add(f"http://{host}:11434")
                out.add(f"http://{host}:11435")
        except Exception:
            pass
    if raw.endswith("/peer/ollama"):
        out.add(raw[: -len("/peer/ollama")])
    return {_norm_url(u) for u in out if u}
