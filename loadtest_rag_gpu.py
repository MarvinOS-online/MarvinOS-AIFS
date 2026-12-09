#!/usr/bin/env python3
"""TEMPORARY — load-test the RAG GPU (GTX 970 / Ollama :11435 embeds).

Hammers concurrent /api/embeddings requests for a fixed duration, samples
nvidia-smi for GPU 1, and prints a summary. Does not touch MarvinOS config
or services. Delete when done.

Usage:
  python3 loadtest_rag_gpu.py
  python3 loadtest_rag_gpu.py --seconds 300 --workers 8
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass, field

DEFAULT_URL = "http://127.0.0.1:11435"
DEFAULT_MODEL = "qwen3-embedding:0.6b"
DEFAULT_GPU_INDEX = 1  # GTX 970 on this host
DEFAULT_SECONDS = 300
DEFAULT_WORKERS = 8


@dataclass
class Stats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    ok: int = 0
    fail: int = 0
    latencies: list[float] = field(default_factory=list)
    errors: Counter = field(default_factory=Counter)
    stop_at: float = 0.0


def embed_once(url: str, model: str, text: str, timeout: float) -> tuple[bool, float, str]:
    payload = json.dumps({"model": model, "prompt": text}).encode()
    req = urllib.request.Request(
        f"{url.rstrip('/')}/api/embeddings",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            data = json.loads(body)
            if not data.get("embedding"):
                return False, time.perf_counter() - t0, "empty embedding"
            return True, time.perf_counter() - t0, ""
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return False, time.perf_counter() - t0, f"HTTP {exc.code} {detail}".strip()
    except Exception as exc:
        return False, time.perf_counter() - t0, f"{type(exc).__name__}: {exc}"


def worker(wid: int, stats: Stats, url: str, model: str, timeout: float) -> None:
    n = 0
    while time.time() < stats.stop_at:
        n += 1
        text = (
            f"loadtest rag gpu worker={wid} n={n} "
            f"ts={time.time():.3f} "
            "The quick brown fox jumps over the lazy dog. "
            "John Vincent resume embedding stress sample. "
            + ("lorem ipsum " * 40)
        )
        ok, lat, err = embed_once(url, model, text, timeout)
        with stats.lock:
            if ok:
                stats.ok += 1
                stats.latencies.append(lat)
            else:
                stats.fail += 1
                stats.errors[err or "unknown"] += 1


def sample_gpu(index: int) -> dict | None:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                f"--id={index}",
                "--query-gpu=name,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,power.draw",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=3,
        ).strip()
    except Exception as exc:
        return {"error": str(exc)}
    parts = [p.strip() for p in out.split(",")]
    if len(parts) < 6:
        return {"raw": out}
    return {
        "name": parts[0],
        "util_gpu": _num(parts[1]),
        "util_mem": _num(parts[2]),
        "mem_used_mib": _num(parts[3]),
        "mem_total_mib": _num(parts[4]),
        "temp_c": _num(parts[5]),
        "power_w": _num(parts[6]) if len(parts) > 6 else None,
    }


def _num(value: str):
    try:
        return float(value)
    except Exception:
        return None


def monitor(stats: Stats, gpu_index: int, samples: list[dict], interval: float) -> None:
    while time.time() < stats.stop_at:
        snap = sample_gpu(gpu_index) or {}
        snap["t"] = time.time()
        with stats.lock:
            snap["ok"] = stats.ok
            snap["fail"] = stats.fail
        samples.append(snap)
        util = snap.get("util_gpu")
        mem = snap.get("mem_used_mib")
        temp = snap.get("temp_c")
        print(
            f"[mon] util={util}% mem={mem}/{snap.get('mem_total_mib')} MiB "
            f"temp={temp}C ok={snap.get('ok')} fail={snap.get('fail')}",
            flush=True,
        )
        time.sleep(interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="TEMPORARY RAG GPU embed load test")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--gpu-index", type=int, default=DEFAULT_GPU_INDEX)
    ap.add_argument("--seconds", type=int, default=DEFAULT_SECONDS)
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--sample-every", type=float, default=5.0)
    args = ap.parse_args()

    # Sanity: endpoint reachable
    try:
        with urllib.request.urlopen(f"{args.url.rstrip('/')}/api/tags", timeout=5) as r:
            tags = json.loads(r.read())
        names = [m.get("name") for m in tags.get("models") or []]
        if args.model not in names and not any(args.model in (n or "") for n in names):
            print(f"WARN: model {args.model!r} not listed on {args.url}: {names}", flush=True)
    except Exception as exc:
        print(f"ERROR: cannot reach {args.url}: {exc}", file=sys.stderr)
        return 1

    baseline = sample_gpu(args.gpu_index)
    print(
        f"TEMPORARY loadtest → {args.url} model={args.model} "
        f"workers={args.workers} duration={args.seconds}s gpu_index={args.gpu_index}",
        flush=True,
    )
    print(f"baseline GPU: {baseline}", flush=True)

    stats = Stats(stop_at=time.time() + args.seconds)
    samples: list[dict] = []
    threads = [
        threading.Thread(
            target=worker,
            args=(i, stats, args.url, args.model, args.timeout),
            daemon=True,
        )
        for i in range(args.workers)
    ]
    mon = threading.Thread(
        target=monitor,
        args=(stats, args.gpu_index, samples, args.sample_every),
        daemon=True,
    )
    t0 = time.time()
    for t in threads:
        t.start()
    mon.start()
    for t in threads:
        t.join()
    # let monitor finish one last sleep cycle or exit
    deadline = stats.stop_at + 1.0
    while mon.is_alive() and time.time() < deadline:
        time.sleep(0.2)
    elapsed = time.time() - t0

    final = sample_gpu(args.gpu_index)
    with stats.lock:
        ok, fail = stats.ok, stats.fail
        lats = list(stats.latencies)
        errs = dict(stats.errors.most_common(10))

    def series(key: str) -> list[float]:
        out = []
        for s in samples:
            v = s.get(key)
            if isinstance(v, (int, float)):
                out.append(float(v))
        return out

    utils = series("util_gpu")
    mems = series("mem_used_mib")
    temps = series("temp_c")

    summary = {
        "elapsed_sec": round(elapsed, 1),
        "target_sec": args.seconds,
        "url": args.url,
        "model": args.model,
        "workers": args.workers,
        "requests_ok": ok,
        "requests_fail": fail,
        "requests_total": ok + fail,
        "rps": round((ok + fail) / elapsed, 2) if elapsed else 0,
        "latency_sec": {
            "p50": round(statistics.median(lats), 3) if lats else None,
            "mean": round(statistics.mean(lats), 3) if lats else None,
            "p95": round(sorted(lats)[max(0, int(len(lats) * 0.95) - 1)], 3) if lats else None,
            "max": round(max(lats), 3) if lats else None,
        },
        "errors_top": errs,
        "gpu_index": args.gpu_index,
        "gpu_baseline": baseline,
        "gpu_final": final,
        "gpu_during": {
            "samples": len(samples),
            "util_pct": {
                "min": min(utils) if utils else None,
                "avg": round(statistics.mean(utils), 1) if utils else None,
                "max": max(utils) if utils else None,
            },
            "mem_used_mib": {
                "min": min(mems) if mems else None,
                "avg": round(statistics.mean(mems), 1) if mems else None,
                "max": max(mems) if mems else None,
            },
            "temp_c": {
                "min": min(temps) if temps else None,
                "avg": round(statistics.mean(temps), 1) if temps else None,
                "max": max(temps) if temps else None,
            },
        },
    }
    print("\n=== LOADTEST SUMMARY (5 min) ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if fail == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
