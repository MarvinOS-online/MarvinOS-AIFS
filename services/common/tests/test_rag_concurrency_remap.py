from __future__ import annotations

import json
from pathlib import Path

from marvinos_common.rag_concurrency import remap_bench_to_gpus, related_endpoint_urls


def test_remap_moves_entry_by_uuid(tmp_path: Path) -> None:
    gpus = {
        "gpus": [
            {
                "index": 0,
                "uuid": "GPU-AAAA",
                "name": "GTX 1080",
                "memory_mib": 8192,
                "enabled": True,
                "rag": True,
                "port": 11434,
                "primary": True,
            },
            {
                "index": 1,
                "uuid": "GPU-BBBB",
                "name": "RTX 3090",
                "memory_mib": 24576,
                "enabled": True,
                "rag": True,
                "port": 11435,
                "primary": False,
            },
        ]
    }
    gpus_path = tmp_path / "ollama_gpus.json"
    gpus_path.write_text(json.dumps(gpus), encoding="utf-8")

    # Stale: 3090 was primary on :11434 during the bench.
    bench = {
        "model": "qwen3-embedding:0.6b",
        "measured_at": "2026-12-11T00:00:00+00:00",
        "primary_best_parallel": 2,
        "gpus": {
            "http://127.0.0.1:11434": {
                "url": "http://127.0.0.1:11434",
                "port": 11434,
                "gpu_index": 1,
                "gpu_name": "RTX 3090",
                "gpu_uuid": "GPU-BBBB",
                "memory_mib": 24576,
                "primary": True,
                "best_parallel": 2,
                "peak_chunks_per_sec": 68.0,
                "results": [{"parallel": 2, "chunks_per_sec": 68.0}],
            }
        },
    }
    bench_path = tmp_path / "rag-concurrency.json"
    bench_path.write_text(json.dumps(bench), encoding="utf-8")

    assert remap_bench_to_gpus(bench_path=bench_path, gpus_path=gpus_path) is True
    data = json.loads(bench_path.read_text(encoding="utf-8"))
    assert set(data["gpus"]) == {
        "http://127.0.0.1:11434",
        "http://127.0.0.1:11435",
    }
    assert data["gpus"]["http://127.0.0.1:11435"]["gpu_uuid"] == "GPU-BBBB"
    assert data["gpus"]["http://127.0.0.1:11435"]["best_parallel"] == 2
    assert data["gpus"]["http://127.0.0.1:11435"]["primary"] is False
    assert data["gpus"]["http://127.0.0.1:11434"]["gpu_uuid"] == "GPU-AAAA"
    assert data["gpus"]["http://127.0.0.1:11434"]["best_parallel"] == 2
    # Idempotent
    assert remap_bench_to_gpus(bench_path=bench_path, gpus_path=gpus_path) is False


def test_related_endpoint_urls_covers_peer_variants() -> None:
    urls = related_endpoint_urls("https://omen.marvinos.online:8443")
    assert "https://omen.marvinos.online:8443" in urls
    assert "https://omen.marvinos.online:8443/peer/ollama" in urls
    assert "https://omen.marvinos.online:11443" in urls
