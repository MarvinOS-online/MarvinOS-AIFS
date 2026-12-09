#!/usr/bin/env python3
"""Tune MarvinOS RAG / Qdrant performance from host resources (setup-time).

Called by ``marvinos-setup`` on full hosts. Derives thread budgets from CPU
count and RAM, rewrites ``/etc/marvinos/qdrant.yaml`` performance knobs,
patches existing collections so HNSW indexes build below the default 20k
threshold, and writes related env overrides into ``system.env``.

Safe to re-run; preserves the Qdrant API key and storage path.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SYSTEM_ENV = Path(os.environ.get("MARVINOS_SYSTEM_ENV", "/etc/marvinos/system.env"))
QDRANT_YAML = Path(os.environ.get("MARVINOS_QDRANT_YAML", "/etc/marvinos/qdrant.yaml"))
QDRANT_KEY_FILE = Path(
    os.environ.get("QDRANT_API_KEY_FILE", "/etc/marvinos/secrets/qdrant.api-key")
)
RAG_BENCH_JSON = Path(
    os.environ.get("MARVINOS_RAG_BENCH_JSON", "/etc/marvinos/rag-concurrency.json")
)
DEFAULT_COLLECTION = "marvinos_files"
DEFAULT_QDRANT_URI = "http://127.0.0.1:6333"


def _truthy(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _read_env(path: Path, key: str, default: str = "") -> str:
    if not path.is_file():
        return default
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


def _upsert_env(path: Path, updates: dict[str, str]) -> None:
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        s = line.strip()
        replaced = False
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in updates:
                out.append(f"{k}={updates[k]}")
                seen.add(k)
                replaced = True
        if not replaced:
            out.append(line)
    for k, v in updates.items():
        if k not in seen:
            out.append(f"{k}={v}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _nproc() -> int:
    try:
        return max(1, int(os.cpu_count() or 1))
    except Exception:
        return 1


def _mem_mib() -> int:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                return max(256, int(parts[1]) // 1024)
    except Exception:
        pass
    return 8192


def _gpu_count() -> int:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "-L"], text=True, timeout=5, stderr=subprocess.DEVNULL
        )
        return sum(1 for line in out.splitlines() if line.strip().startswith("GPU "))
    except Exception:
        return 0


def _derive_budgets(cpus: int, mem_mib: int, gpus: int) -> dict[str, int]:
    """CPU/RAM-aware thread and worker budgets.

    Leave headroom for Ollama, desktop, and indexers — Qdrant should not own
    the whole machine even on a 32-thread box.
    """
    # Search threads: ~half the cores, capped; tiny hosts keep 2.
    search = max(2, min(16, cpus // 2))
    # Index / optimize threads: quarter cores, at least 1, at most 8.
    index = max(1, min(8, max(1, cpus // 4)))
    # Optimizer CPU budget reported to Qdrant (0 = auto); we set explicitly.
    opt_budget = max(1, min(8, max(1, cpus // 4)))
    # Build HNSW earlier than Qdrant's 20k default so mid-size corpora use the graph.
    indexing_threshold = 2000 if mem_mib >= 16384 else 5000
    if mem_mib < 8192:
        indexing_threshold = 10000
    # Prefer in-RAM HNSW when the host has spare memory (collection still on_disk
    # for vectors unless RAM is abundant — handled at create time separately).
    full_scan_threshold = min(indexing_threshold, 2000 if mem_mib >= 16384 else 10000)
    # Filesystem indexer workers scale with cores; thin/low-RAM stays modest.
    if mem_mib < 8192:
        fs_workers = 2
    else:
        fs_workers = max(6, min(24, cpus // 2))
    # Peer RAG slots: at least 4, or 2× measured per-GPU concurrency × local GPUs.
    peer_rag = max(4, min(32, max(2, gpus) * 4))
    return {
        "max_search_threads": search,
        "max_indexing_threads": index,
        "max_optimization_threads": opt_budget,
        "indexing_threshold": indexing_threshold,
        "full_scan_threshold": full_scan_threshold,
        "fs_workers": fs_workers,
        "peer_slots_rag": peer_rag,
    }


def _extract_api_key(yaml_text: str, key_file: Path) -> str:
    if key_file.is_file():
        try:
            key = key_file.read_text(encoding="utf-8").strip()
            if key:
                return key
        except OSError:
            pass
    m = re.search(r"^\s*api_key:\s*(\S+)\s*$", yaml_text, re.MULTILINE)
    return m.group(1) if m else ""


def _write_qdrant_yaml(
    path: Path,
    *,
    api_key: str,
    storage_path: str,
    budgets: dict[str, int],
) -> bool:
    """Rewrite qdrant.yaml with performance section. Returns True if content changed."""
    new = (
        "log_level: INFO\n"
        "storage:\n"
        f"  storage_path: {storage_path}\n"
        "  performance:\n"
        f"    max_search_threads: {budgets['max_search_threads']}\n"
        f"    max_optimization_threads: {budgets['max_optimization_threads']}\n"
        "service:\n"
        "  host: 127.0.0.1\n"
        "  http_port: 6333\n"
        "  grpc_port: 6334\n"
        f"  api_key: {api_key}\n"
    )
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    if old == new:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(new, encoding="utf-8")
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)
    try:
        subprocess.run(
            ["chown", "root:marvinos", str(path)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass
    return True


def _http_json(
    method: str,
    url: str,
    *,
    api_key: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method.upper(),
        headers={
            "Content-Type": "application/json",
            "api-key": api_key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            code = int(resp.status)
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp else b""
        code = int(exc.code)
    except Exception as exc:
        return 0, {"error": str(exc)}
    if not body:
        return code, None
    try:
        return code, json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return code, {"raw": body[:200].decode("utf-8", errors="replace")}


def _wait_qdrant(uri: str, api_key: str, *, seconds: float = 45.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        code, _ = _http_json("GET", f"{uri.rstrip('/')}/readyz", api_key=api_key, timeout=3.0)
        if code == 200:
            return True
        time.sleep(1.0)
    return False


def _list_collections(uri: str, api_key: str) -> list[str]:
    code, data = _http_json("GET", f"{uri.rstrip('/')}/collections", api_key=api_key)
    if code != 200 or not isinstance(data, dict):
        return []
    result = data.get("result") or {}
    cols = result.get("collections") if isinstance(result, dict) else None
    if not isinstance(cols, list):
        return []
    names: list[str] = []
    for item in cols:
        if isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
        elif isinstance(item, str):
            names.append(item)
    return names


def _patch_collection(
    uri: str,
    api_key: str,
    name: str,
    budgets: dict[str, int],
) -> None:
    payload = {
        "optimizers_config": {
            "indexing_threshold": int(budgets["indexing_threshold"]),
            "max_optimization_threads": int(budgets["max_optimization_threads"]),
        },
        "hnsw_config": {
            "max_indexing_threads": int(budgets["max_indexing_threads"]),
            "full_scan_threshold": int(budgets["full_scan_threshold"]),
        },
    }
    code, data = _http_json(
        "PATCH",
        f"{uri.rstrip('/')}/collections/{name}",
        api_key=api_key,
        payload=payload,
        timeout=120.0,
    )
    if code not in (200, 202):
        detail = data if isinstance(data, dict) else {}
        print(
            f"    ! collection {name}: patch HTTP {code} "
            f"{(detail.get('status') or detail.get('error') or detail)!r}"
        )
        return
    # Inspect whether HNSW still needs to catch up.
    code2, info = _http_json(
        "GET", f"{uri.rstrip('/')}/collections/{name}", api_key=api_key, timeout=15.0
    )
    if code2 != 200 or not isinstance(info, dict):
        print(f"    collection {name}: optimizer updated")
        return
    result = info.get("result") or {}
    points = int(result.get("points_count") or 0)
    indexed = int(result.get("indexed_vectors_count") or 0)
    print(
        f"    collection {name}: threshold={budgets['indexing_threshold']} "
        f"index_threads={budgets['max_indexing_threads']} "
        f"points={points} indexed_vectors={indexed}"
    )


def _peer_slots_from_bench(fallback: int) -> int:
    if not RAG_BENCH_JSON.is_file():
        return fallback
    try:
        data = json.loads(RAG_BENCH_JSON.read_text(encoding="utf-8"))
    except Exception:
        return fallback
    gpus = data.get("gpus") if isinstance(data, dict) else None
    if not isinstance(gpus, dict) or not gpus:
        primary = int((data or {}).get("primary_best_parallel") or 0) if isinstance(data, dict) else 0
        return max(fallback, primary * 2) if primary else fallback
    total = 0
    for entry in gpus.values():
        if isinstance(entry, dict):
            total += max(1, int(entry.get("best_parallel") or 1))
    return max(fallback, total * 2)


def _restart_qdrant() -> None:
    try:
        subprocess.run(
            ["systemctl", "restart", "marvinos-qdrant.service"],
            check=False,
            timeout=60,
        )
    except Exception as exc:
        print(f"    ! could not restart marvinos-qdrant: {exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Tune MarvinOS RAG/Qdrant from host resources")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-restart", action="store_true", help="Do not restart Qdrant after yaml change")
    args = ap.parse_args()

    if _truthy(os.environ.get("MARVINOS_SKIP_RAG_TUNE", "")):
        print("==> Skipping RAG performance tune (MARVINOS_SKIP_RAG_TUNE=1)")
        return 0

    cpus = _nproc()
    mem_mib = _mem_mib()
    gpus = _gpu_count()
    budgets = _derive_budgets(cpus, mem_mib, gpus)
    budgets["peer_slots_rag"] = _peer_slots_from_bench(budgets["peer_slots_rag"])

    print(
        f"==> RAG performance tune: cpus={cpus} mem_mib={mem_mib} gpus={gpus} "
        f"search_threads={budgets['max_search_threads']} "
        f"index_threads={budgets['max_indexing_threads']} "
        f"indexing_threshold={budgets['indexing_threshold']}"
    )

    existing_yaml = QDRANT_YAML.read_text(encoding="utf-8") if QDRANT_YAML.is_file() else ""
    api_key = _extract_api_key(existing_yaml, QDRANT_KEY_FILE)
    if not api_key:
        print("    ! no Qdrant API key found; writing yaml performance knobs only")
    storage_path = "/var/lib/marvinos/qdrant/storage"
    m = re.search(r"storage_path:\s*(\S+)", existing_yaml)
    if m:
        storage_path = m.group(1)

    if args.dry_run:
        print(f"    dry-run budgets={budgets}")
        return 0

    yaml_changed = _write_qdrant_yaml(
        QDRANT_YAML, api_key=api_key or "CHANGE_ME", storage_path=storage_path, budgets=budgets
    )
    if yaml_changed:
        print(f"    updated {QDRANT_YAML}")
        if not args.no_restart:
            _restart_qdrant()
            time.sleep(1.0)
    else:
        print(f"    {QDRANT_YAML} already tuned")

    env_updates = {
        "MARVINOS_FS_WORKERS": str(budgets["fs_workers"]),
        "MARVINOS_PEER_SLOTS_RAG": str(budgets["peer_slots_rag"]),
        "MARVINOS_QDRANT_SEARCH_THREADS": str(budgets["max_search_threads"]),
        "MARVINOS_QDRANT_INDEX_THREADS": str(budgets["max_indexing_threads"]),
        "MARVINOS_QDRANT_INDEXING_THRESHOLD": str(budgets["indexing_threshold"]),
    }
    # Keep measured per-GPU concurrency if bench already wrote it; otherwise leave alone.
    _upsert_env(SYSTEM_ENV, env_updates)
    print(
        f"    system.env: FS_WORKERS={budgets['fs_workers']} "
        f"PEER_SLOTS_RAG={budgets['peer_slots_rag']}"
    )

    uri = _read_env(SYSTEM_ENV, "QDRANT_URI", DEFAULT_QDRANT_URI) or DEFAULT_QDRANT_URI
    if not api_key:
        return 0
    if not _wait_qdrant(uri, api_key):
        print("    ! Qdrant not ready; collection optimizer patch deferred")
        return 0

    names = _list_collections(uri, api_key)
    if not names:
        # Collection may not exist yet — still fine; create path uses new defaults.
        default = _read_env(SYSTEM_ENV, "QDRANT_COLLECTION", DEFAULT_COLLECTION)
        print(f"    no collections yet (will apply on create for {default})")
        return 0

    for name in names:
        if not name.startswith("marvinos"):
            continue
        _patch_collection(uri, api_key, name, budgets)

    return 0


if __name__ == "__main__":
    sys.exit(main())
