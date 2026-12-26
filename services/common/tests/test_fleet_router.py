import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import fleet, fleet_roster, fleet_router, peer_links  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "fleet"))
    monkeypatch.setenv("MARVINOS_PEER_LINKS", str(tmp_path / "peer-links.json"))
    monkeypatch.setenv("MARVINOS_PEER_ENV", str(tmp_path / "peer.env"))
    monkeypatch.setenv("MARVINOS_PEER_CA_FILE", str(tmp_path / "peer-ca.pem"))
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setenv("MARVINOS_MODE", "thin")
    monkeypatch.delenv("MARVINOS_PEER_URL", raising=False)
    monkeypatch.delenv("MARVINOS_PEER_TOKEN", raising=False)
    fleet_roster._invalidate_caches()
    peer_links._CACHE = None
    fleet_router._FAILED_UNTIL.clear()
    yield
    fleet_roster._invalidate_caches()
    peer_links._CACHE = None
    fleet_router._FAILED_UNTIL.clear()


def _setup_two_thick_peers(monkeypatch, statuses):
    fleet_roster.init_fleet(name="local", url="https://local:8443")
    fleet_roster.add_or_update_member(
        node_id="heavy01",
        name="heavy",
        role="thick",
        url="https://heavy:8443",
        token_sha256=fleet_roster.hash_token("tok-h"),
    )
    fleet_roster.add_or_update_member(
        node_id="light01",
        name="light",
        role="thick",
        url="https://light:8443",
        token_sha256=fleet_roster.hash_token("tok-l"),
    )
    peer_links._CACHE = None

    def fake_status(ollama_url, timeout=3.0):
        for host, st in statuses.items():
            if host in ollama_url:
                return st
        return None

    monkeypatch.setattr(fleet, "fetch_peer_status", fake_status)


def test_qdrant_picks_lightest_healthy_and_fails_over(monkeypatch):
    _setup_two_thick_peers(
        monkeypatch,
        {
            "heavy": {
                "cpu_load_1m": 8.0,
                "cpu_cores": 8,
                "ram_avail_mb": 4096,
                "qdrant_ok": True,
                "qdrant_latency_ms": 80.0,
            },
            "light": {
                "cpu_load_1m": 0.2,
                "cpu_cores": 16,
                "ram_avail_mb": 65536,
                "qdrant_ok": True,
                "qdrant_latency_ms": 5.0,
            },
        },
    )
    ranked = fleet_router.rank_endpoints("qdrant")
    assert [r.name for r in ranked] == ["light", "heavy"]
    my_tok = fleet_roster.my_fleet_token()
    assert ranked[0].headers["Authorization"] == f"Bearer {my_tok}"
    assert ranked[0].headers["api-key"] == my_tok

    # Simulate failure on light -> heavy immediately becomes #1
    fleet_router.mark_failed(ranked[0].url)
    ranked2 = fleet_router.rank_endpoints("qdrant")
    assert [r.name for r in ranked2] == ["heavy", "light"]

    # Recover light
    fleet_router.mark_healthy(ranked[0].url)
    assert fleet_router.pick_best("qdrant").name == "light"


def test_whisper_prefers_idle_node_with_gpu_headroom(monkeypatch):
    _setup_two_thick_peers(
        monkeypatch,
        {
            "heavy": {
                "cpu_load_1m": 1.0,
                "cpu_cores": 8,
                "ram_avail_mb": 16384,
                "whisper_in_flight": 1,
                "gpus": [{"mem_free_mib": 1000, "util_percent": 95}],
            },
            "light": {
                "cpu_load_1m": 1.0,
                "cpu_cores": 8,
                "ram_avail_mb": 16384,
                "whisper_in_flight": 0,
                "gpus": [{"mem_free_mib": 12000, "util_percent": 5}],
            },
        },
    )
    best = fleet_router.pick_best("whisper")
    assert best is not None
    assert best.name == "light"


def test_thick_host_prefers_local_when_healthy(monkeypatch):
    monkeypatch.setenv("MARVINOS_MODE", "full")
    _setup_two_thick_peers(
        monkeypatch,
        {
            "heavy": {"cpu_load_1m": 0.5, "cpu_cores": 8, "qdrant_ok": True},
            "light": {"cpu_load_1m": 0.1, "cpu_cores": 8, "qdrant_ok": True},
        },
    )
    ranked = fleet_router.rank_endpoints("qdrant", local_url="http://127.0.0.1:6333")
    assert ranked[0].is_local is True
    assert ranked[0].url == "http://127.0.0.1:6333"

    # If local fails, remote lightest wins
    fleet_router.mark_failed("http://127.0.0.1:6333")
    ranked2 = fleet_router.rank_endpoints("qdrant", local_url="http://127.0.0.1:6333")
    assert ranked2[0].is_local is False
    assert ranked2[0].name == "light"


def test_rag_benchmark_selection_and_per_endpoint_lookup(tmp_path, monkeypatch):
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location(
        "bench_rag_parallel",
        Path(__file__).resolve().parents[3] / "native" / "bin" / "bench-rag-parallel.py",
    )
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)

    # Bandwidth-bound curve: climbs through p=3, plateaus p=4..10 (within 3% of peak)
    curve = [
        {"parallel": 1, "chunks_per_sec": 12.0, "errors": 0},
        {"parallel": 2, "chunks_per_sec": 21.0, "errors": 0},
        {"parallel": 3, "chunks_per_sec": 24.5, "errors": 0},
        {"parallel": 4, "chunks_per_sec": 25.0, "errors": 0},
        {"parallel": 5, "chunks_per_sec": 24.8, "errors": 0},
        {"parallel": 6, "chunks_per_sec": 24.0, "errors": 0},
        {"parallel": 7, "chunks_per_sec": 22.0, "errors": 1},  # errored -> ignored
    ]
    best_p, peak = bench.pick_optimal_parallel(curve)
    assert best_p == 3
    assert peak == 25.0

    # Verify per-GPU local lookup + remote peer /peer/status lookup
    bench_file = tmp_path / "rag-concurrency.json"
    bench_file.write_text(
        json.dumps(
            {
                "primary_best_parallel": 3,
                "gpus": {
                    "http://127.0.0.1:11434": {"best_parallel": 3},
                    "http://127.0.0.1:11435": {"best_parallel": 2},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MARVINOS_RAG_BENCH_JSON", str(bench_file))
    assert fleet.rag_concurrency_for_endpoint("http://127.0.0.1:11434") == 3
    assert fleet.rag_concurrency_for_endpoint("http://127.0.0.1:11435") == 2

    monkeypatch.setattr(fleet, "fetch_peer_status", lambda url: {"rag_concurrency": 7})
    assert fleet.rag_concurrency_for_endpoint("https://omen.marvinos.online:8443/peer/ollama") == 7

