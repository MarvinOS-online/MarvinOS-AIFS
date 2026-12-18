#!/usr/bin/env python3
"""Benchmark Ollama embedding concurrency (1..10) per local GPU during setup.

Run as root (sudo marvinos-setup), the benchmark runs on its own:
  1. Writes the GPU benchmark flag, so the peer gateway refuses GPU work from
     peers (HTTP 429, clients back off and retry).
  2. Stops the file, RAG, and vision indexers.
  3. For each GPU, in turn, waits until that GPU is quiet (near-zero
     utilization for several samples). A GPU that never goes quiet is skipped
     and keeps its previously saved value.
  4. Sends real file chunks through each GPU's Ollama instance at concurrency
     levels 1..10, measures sustained chunks/sec and latency, and picks the
     optimal concurrency for each GPU (memory-bandwidth & compute aware).
  5. Clears the flag and restarts the indexers it stopped.

Writes:
  - /etc/marvinos/rag-concurrency.json  (per-GPU optimal concurrency + curve)
  - /etc/marvinos/system.env            (MARVINOS_RAG_CONCURRENCY_PER_GPU,
                                         MARVINOS_PEER_SLOTS_RAG)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

for _common in (
    Path(__file__).resolve().parents[2] / "services" / "common",
    Path("/opt/marvinos/services/common"),
):
    if _common.is_dir() and str(_common) not in sys.path:
        sys.path.insert(0, str(_common))

from marvinos_common import gpu_bench  # noqa: E402

OUTPUT_JSON = Path(os.environ.get("MARVINOS_RAG_BENCH_JSON", "/etc/marvinos/rag-concurrency.json"))
SYSTEM_ENV = Path(os.environ.get("MARVINOS_SYSTEM_ENV", "/etc/marvinos/system.env"))
GPUS_JSON = Path(
    os.environ.get("INDEXER_CONFIG_DIR", "/opt/MarvinOS_Data/indexer/config")
) / "ollama_gpus.json"
DEFAULT_MODEL = "qwen3-embedding:0.6b"
PLATEAU_RATIO = 0.97  # pick smallest p within 97% of peak throughput

# Indexers that load the GPU; stopped for the duration of the benchmark.
PAUSE_UNITS = (
    "marvinos-indexer.service",
    "marvinos-rag-indexer.service",
    "marvinos-vision-indexer.service",
)
# Display GPUs (desktop on the same card) often never fall to ~0%; override with
# MARVINOS_BENCH_QUIET_UTIL when needed (e.g. 40 on a GNOME host GPU).
QUIET_UTIL_PCT = float(os.environ.get("MARVINOS_BENCH_QUIET_UTIL", "3"))
QUIET_STABLE_SAMPLES = 5  # consecutive 1s samples required
QUIET_TIMEOUT_SEC = float(os.environ.get("MARVINOS_BENCH_QUIET_TIMEOUT", "300"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _truthy(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "yes", "on")


def _read_env_value(env_path: Path, key: str, default: str = "") -> str:
    if not env_path.is_file():
        return default
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    except OSError:
        pass
    return default


def _upsert_env_values(env_path: Path, updates: dict[str, str]) -> None:
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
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
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _detect_local_gpus() -> list[dict[str, Any]]:
    """Return local Ollama GPU targets from ollama_gpus.json or nvidia-smi."""
    targets: list[dict[str, Any]] = []
    if GPUS_JSON.is_file():
        try:
            data = json.loads(GPUS_JSON.read_text(encoding="utf-8"))
            for g in data.get("gpus") or []:
                if not isinstance(g, dict) or not g.get("enabled"):
                    continue
                if g.get("rag") is False:
                    continue
                port = int(g.get("port") or 11434)
                targets.append(
                    {
                        "url": f"http://127.0.0.1:{port}",
                        "port": port,
                        "gpu_index": int(g.get("index", 0)),
                        "gpu_name": str(g.get("name") or f"GPU {g.get('index', 0)}"),
                        "gpu_uuid": str(g.get("uuid") or ""),
                        "memory_mib": int(g.get("memory_mib") or 0),
                        "primary": bool(g.get("primary") or port == 11434),
                    }
                )
        except Exception:
            targets = []

    if targets:
        targets.sort(key=lambda t: (0 if t["primary"] else 1, t["port"]))
        return targets

    # Fallback: query nvidia-smi for primary GPU on :11434
    gpu_name, gpu_uuid, mem_mib = "Local GPU", "", 0
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,uuid,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=5,
        )
        first = next((ln.strip() for ln in out.splitlines() if ln.strip()), "")
        parts = [p.strip() for p in first.split(",")]
        if len(parts) >= 3:
            gpu_name = parts[0]
            gpu_uuid = parts[1]
            mem_mib = int(float(parts[2]))
    except Exception:
        pass
    return [
        {
            "url": "http://127.0.0.1:11434",
            "port": 11434,
            "gpu_index": 0,
            "gpu_name": gpu_name,
            "gpu_uuid": gpu_uuid,
            "memory_mib": mem_mib,
            "primary": True,
        }
    ]


def _collect_sample_chunks(count: int = 40, chunk_chars: int = 1200) -> list[str]:
    """Gather realistic file text chunks (~1200 chars) from local source/doc files."""
    roots = [
        Path("/opt/marvinos/services"),
        Path("/opt/marvinos/docs"),
        Path(__file__).resolve().parents[2] / "services",
        Path(__file__).resolve().parents[2] / "docs",
    ]
    chunks: list[str] = []
    exts = {".py", ".md", ".sh", ".json", ".txt", ".conf"}
    for root in roots:
        if not root.is_dir():
            continue
        for p in sorted(root.rglob("*")):
            if len(chunks) >= count:
                break
            if not p.is_file() or p.suffix.lower() not in exts or p.name.startswith("."):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) < 250:
                continue
            for pos in range(0, min(len(text), chunk_chars * 3), chunk_chars):
                piece = text[pos : pos + chunk_chars].strip()
                if len(piece) >= 200:
                    chunks.append(f"File: {p.name}\n{piece}")
                    if len(chunks) >= count:
                        break
        if len(chunks) >= count:
            break

    # Deterministic fallback if no local source tree was readable
    base = (
        "MarvinOS distributed file indexer benchmark document chunk measuring GPU "
        "embedding throughput across varying concurrency levels for memory-bandwidth "
        "bound transformer inference. "
    )
    i = 0
    while len(chunks) < count:
        i += 1
        chunks.append((f"Sample document #{i}: " + base * 12)[:chunk_chars])
    return chunks[:count]


def _embed_one(ollama_url: str, model: str, prompt: str, timeout: float = 60.0) -> tuple[bool, float]:
    body = json.dumps({"model": model, "prompt": prompt}).encode("utf-8")
    req = urllib.request.Request(
        f"{ollama_url.rstrip('/')}/api/embeddings",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.status != 200:
                return False, (time.perf_counter() - t0) * 1000.0
            data = json.loads(raw.decode("utf-8"))
            vec = data.get("embedding")
            ok = isinstance(vec, list) and len(vec) > 0
            return ok, (time.perf_counter() - t0) * 1000.0
    except Exception:
        return False, (time.perf_counter() - t0) * 1000.0


def _ollama_reachable(ollama_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{ollama_url.rstrip('/')}/api/tags", timeout=3.0) as r:
            return r.status == 200
    except Exception:
        return False


def _gpu_utilization() -> dict[str, tuple[int, float]]:
    """Map GPU UUID -> (index, utilization %) from nvidia-smi."""
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=index,uuid,utilization.gpu", "--format=csv,noheader,nounits"],
        text=True,
        timeout=10,
    )
    result: dict[str, tuple[int, float]] = {}
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            result[parts[1]] = (int(parts[0]), float(parts[2]))
        except ValueError:
            continue
    return result


def _target_utilization(target: dict[str, Any], util: dict[str, tuple[int, float]]) -> float | None:
    uuid = str(target.get("gpu_uuid") or "")
    if uuid and uuid in util:
        return util[uuid][1]
    idx = int(target.get("gpu_index") or 0)
    for gpu_idx, pct in util.values():
        if gpu_idx == idx:
            return pct
    return None


def wait_gpu_quiet(
    target: dict[str, Any],
    *,
    threshold: float = QUIET_UTIL_PCT,
    stable: int = QUIET_STABLE_SAMPLES,
    timeout: float = QUIET_TIMEOUT_SEC,
) -> bool:
    """Block until this GPU is near-idle for ``stable`` consecutive samples."""
    name = target["gpu_name"]
    deadline = time.monotonic() + timeout
    quiet_run = 0
    last: float | None = None
    announced = False
    while True:
        try:
            last = _target_utilization(target, _gpu_utilization())
        except Exception:
            last = None
        if last is not None and last <= threshold:
            quiet_run += 1
            if quiet_run >= stable:
                return True
        else:
            quiet_run = 0
            if not announced:
                shown = "unknown (nvidia-smi unavailable)" if last is None else f"{last:.0f}%"
                print(f"    waiting for {name} to go quiet (utilization {shown})")
                announced = True
        if time.monotonic() >= deadline:
            shown = "unknown" if last is None else f"{last:.0f}%"
            print(
                f"    ! {name} did not go quiet within {int(timeout)}s "
                f"(utilization {shown}); skipping its benchmark"
            )
            return False
        time.sleep(1.0)


def _is_root() -> bool:
    return os.geteuid() == 0


def _pause_indexing() -> list[str]:
    """Stop the GPU-loading indexers. Returns the units that were running."""
    running = [
        u for u in PAUSE_UNITS
        if subprocess.call(["systemctl", "is-active", "--quiet", u]) == 0
    ]
    if running:
        print("==> Pausing indexers for the benchmark: " + ", ".join(running))
        subprocess.call(["systemctl", "stop", *running], timeout=300)
    return running


def _resume_indexing(units: list[str]) -> None:
    if units:
        print("==> Resuming indexers: " + ", ".join(units))
        subprocess.call(["systemctl", "start", *units], timeout=300)


def pick_optimal_parallel(
    results: list[dict[str, Any]],
    *,
    plateau_ratio: float = PLATEAU_RATIO,
) -> tuple[int, float]:
    """Select the smallest concurrency within ``plateau_ratio`` of peak chunks/sec."""
    valid = [
        r
        for r in results
        if int(r.get("errors") or 0) == 0 and float(r.get("chunks_per_sec") or 0.0) > 0.0
    ]
    if not valid:
        return 1, 0.0
    peak = max(float(r["chunks_per_sec"]) for r in valid)
    threshold = peak * plateau_ratio
    for r in sorted(valid, key=lambda x: int(x["parallel"])):
        if float(r["chunks_per_sec"]) >= threshold:
            return int(r["parallel"]), round(peak, 2)
    best = max(valid, key=lambda x: float(x["chunks_per_sec"]))
    return int(best["parallel"]), round(peak, 2)


def benchmark_gpu(
    target: dict[str, Any],
    model: str,
    chunks: list[str],
    *,
    min_p: int = 1,
    max_p: int = 10,
    min_chunks_per_level: int = 20,
    max_chunks_per_level: int = 40,
) -> dict[str, Any]:
    url = target["url"]
    name = target["gpu_name"]
    mem = target.get("memory_mib") or 0
    print(f"==> Benchmarking RAG embedding concurrency ({min_p}..{max_p}) on {name} ({mem} MiB) @ {url}")

    # Warmup so model loading doesn't skew p=1
    for w in range(min(4, len(chunks))):
        ok, _ = _embed_one(url, model, chunks[w], timeout=90.0)
        if not ok:
            print(f"    ! Warmup failed on {url} for model {model}; skipping GPU")
            return {
                **target,
                "best_parallel": 1,
                "peak_chunks_per_sec": 0.0,
                "results": [],
                "error": "warmup failed",
            }

    results: list[dict[str, Any]] = []
    print(f"    {'Par':>3} | {'Chunks':>6} | {'Elapsed':>7} | {'Throughput':>12} | {'Avg ms':>7} | {'P95 ms':>7} | {'Err':>3}")
    print("    " + "-" * 63)

    for p in range(min_p, max_p + 1):
        n_jobs = max(min_chunks_per_level, min(max_chunks_per_level, p * 4))
        batch = [chunks[i % len(chunks)] for i in range(n_jobs)]
        latencies: list[float] = []
        errors = 0

        t0 = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=p) as pool:
            futs = [pool.submit(_embed_one, url, model, txt) for txt in batch]
            for fut in concurrent.futures.as_completed(futs):
                ok, ms = fut.result()
                latencies.append(ms)
                if not ok:
                    errors += 1
        elapsed = max(0.001, time.perf_counter() - t0)
        ok_count = n_jobs - errors
        cps = ok_count / elapsed
        latencies.sort()
        avg_ms = sum(latencies) / len(latencies) if latencies else 0.0
        p95_idx = min(len(latencies) - 1, int(len(latencies) * 0.95)) if latencies else 0
        p95_ms = latencies[p95_idx] if latencies else 0.0

        row = {
            "parallel": p,
            "chunks": n_jobs,
            "elapsed_sec": round(elapsed, 3),
            "chunks_per_sec": round(cps, 2),
            "avg_ms": round(avg_ms, 1),
            "p95_ms": round(p95_ms, 1),
            "errors": errors,
        }
        results.append(row)
        print(
            f"    {p:>3} | {n_jobs:>6} | {elapsed:>6.2f}s | {cps:>8.2f} ch/s | {avg_ms:>7.1f} | {p95_ms:>7.1f} | {errors:>3}"
        )
        if errors > 0:
            print(f"    ! Stopping ramp at parallel={p} due to {errors} error(s)")
            break

    best_p, peak_cps = pick_optimal_parallel(results)
    print(f"    => Selected optimal RAG concurrency for {name}: {best_p} (peak {peak_cps:.2f} chunks/s)")
    return {
        **target,
        "best_parallel": best_p,
        "peak_chunks_per_sec": peak_cps,
        "results": results,
    }


def _load_existing() -> dict[str, Any]:
    if not OUTPUT_JSON.is_file():
        return {}
    try:
        d = json.loads(OUTPUT_JSON.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _benchmark_all(
    targets: list[dict[str, Any]],
    *,
    model: str,
    force: bool,
    min_parallel: int,
    max_parallel: int,
    dry_run: bool,
) -> int:
    existing = _load_existing()
    existing_model = str(existing.get("model") or "")
    existing_gpus = existing.get("gpus") if isinstance(existing.get("gpus"), dict) else {}

    chunks: list[str] | None = None
    out_gpus: dict[str, Any] = {}
    measured_any = False

    for t in targets:
        url = t["url"]
        prev = existing_gpus.get(url) if isinstance(existing_gpus, dict) else None
        if not _ollama_reachable(url):
            print(f"    (skipping {t['gpu_name']} @ {url}: Ollama not reachable)")
            if isinstance(prev, dict):
                out_gpus[url] = prev
            continue
        same_hw = (
            not force
            and existing_model == model
            and isinstance(prev, dict)
            and int(prev.get("best_parallel") or 0) >= 1
            and (
                (t.get("gpu_uuid") and prev.get("gpu_uuid") == t.get("gpu_uuid"))
                or (not t.get("gpu_uuid") and prev.get("gpu_name") == t.get("gpu_name"))
            )
        )
        if same_hw:
            best_p = int(prev["best_parallel"])
            peak = float(prev.get("peak_chunks_per_sec") or 0.0)
            print(
                f"==> Using cached RAG concurrency for {t['gpu_name']} @ {url}: "
                f"{best_p} (peak {peak:.2f} chunks/s; run without --reuse-cached to re-measure)"
            )
            out_gpus[url] = prev
            continue

        if chunks is None:
            chunks = _collect_sample_chunks(count=max(40, max_parallel * 4))
        if not wait_gpu_quiet(t):
            # Never save a number measured against a busy GPU; keep the last good one.
            if isinstance(prev, dict):
                out_gpus[url] = prev
            continue
        res = benchmark_gpu(
            t,
            model,
            chunks,
            min_p=max(1, min_parallel),
            max_p=max(1, min(16, max_parallel)),
        )
        out_gpus[url] = res
        measured_any = True

    if not out_gpus:
        print("    (no reachable local Ollama GPU instances found for RAG benchmark)")
        return 0
    if not measured_any:
        print("    (no new measurements; existing RAG concurrency profile left unchanged)")
        return 0

    primary_url = next((t["url"] for t in targets if t.get("primary")), targets[0]["url"])
    primary_best: int | None = None
    if isinstance(out_gpus.get(primary_url), dict):
        bp = int(out_gpus[primary_url].get("best_parallel") or 0)
        if bp >= 1:
            primary_best = bp

    payload = {
        "model": model,
        "measured_at": _utc_now(),
        "primary_best_parallel": primary_best or 1,
        "gpus": out_gpus,
    }
    if dry_run:
        return 0

    OUTPUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUTPUT_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUTPUT_JSON)

    if primary_best and primary_best >= 1:
        _upsert_env_values(
            SYSTEM_ENV,
            {
                "MARVINOS_RAG_CONCURRENCY_PER_GPU": str(primary_best),
                "MARVINOS_PEER_SLOTS_RAG": str(max(4, primary_best * 2)),
            },
        )
    print(f"    Saved per-GPU RAG concurrency profile -> {OUTPUT_JSON}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark per-GPU RAG embedding concurrency (1..10)")
    ap.add_argument("--min-parallel", type=int, default=1)
    ap.add_argument("--max-parallel", type=int, default=10)
    ap.add_argument("--model", type=str, default="")
    ap.add_argument(
        "--reuse-cached",
        action="store_true",
        help="Reuse a saved profile for matching GPUs instead of re-measuring (default: always measure)",
    )
    ap.add_argument(
        "--no-pause",
        action="store_true",
        help="Do not pause indexers or block peer GPU requests (results may be contaminated)",
    )
    ap.add_argument("--force", action="store_true", help=argparse.SUPPRESS)  # default now; kept for scripts
    ap.add_argument("--dry-run", action="store_true", help="Run benchmark without saving config")
    args = ap.parse_args()

    if os.environ.get("MARVINOS_SKIP_RAG_BENCH", "").strip().lower() in ("1", "true", "yes"):
        print("==> Skipping RAG concurrency benchmark (MARVINOS_SKIP_RAG_BENCH=1)")
        return 0

    reuse = args.reuse_cached or _truthy(os.environ.get("MARVINOS_REUSE_RAG_BENCH", ""))
    force = not reuse
    model = (
        args.model.strip()
        or os.environ.get("EMBEDDING_MODEL", "").strip()
        or _read_env_value(SYSTEM_ENV, "EMBEDDING_MODEL", DEFAULT_MODEL)
        or DEFAULT_MODEL
    )

    targets = _detect_local_gpus()

    pause = not args.no_pause and _truthy(os.environ.get("MARVINOS_BENCH_PAUSE_INDEXING", "1"))
    if pause and not _is_root():
        print("    (not root: cannot pause indexers or block peers; waiting for GPU idle only)")
        pause = False

    flag_set = False
    paused: list[str] = []
    if pause:
        flag_set = gpu_bench.write_flag({"purpose": "rag-concurrency-benchmark", "pid": os.getpid()})
        if not flag_set:
            print("    ! could not write the benchmark flag; peers may still send GPU work")
        paused = _pause_indexing()

    def _on_term(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_term)
    try:
        return _benchmark_all(
            targets,
            model=model,
            force=force,
            min_parallel=args.min_parallel,
            max_parallel=args.max_parallel,
            dry_run=args.dry_run,
        )
    finally:
        if flag_set:
            gpu_bench.clear_flag()
        _resume_indexing(paused)


if __name__ == "__main__":
    raise SystemExit(main())
