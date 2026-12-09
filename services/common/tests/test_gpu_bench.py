import importlib.util
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import gpu_bench  # noqa: E402

BENCH_PATH = Path(__file__).resolve().parents[3] / "native" / "bin" / "bench-rag-parallel.py"


@pytest.fixture
def flag(tmp_path, monkeypatch):
    path = tmp_path / "run" / "gpu-bench.lock"
    monkeypatch.setenv("MARVINOS_GPU_BENCH_FLAG", str(path))
    return path


@pytest.fixture
def bench(monkeypatch):
    spec = importlib.util.spec_from_file_location("bench_rag_parallel", BENCH_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)
    return mod


def test_flag_absent_is_inactive(flag):
    assert gpu_bench.is_active() is False


def test_flag_roundtrip_and_stale_expiry(flag):
    assert gpu_bench.write_flag({"purpose": "test"}) is True
    assert flag.is_file()
    assert gpu_bench.is_active() is True
    mtime = flag.stat().st_mtime
    assert gpu_bench.is_active(max_age_sec=60, now=mtime + 30) is True
    assert gpu_bench.is_active(max_age_sec=60, now=mtime + 120) is False
    gpu_bench.clear_flag()
    assert gpu_bench.is_active() is False


def test_wait_gpu_quiet_requires_consecutive_idle_samples(bench, monkeypatch):
    target = {"gpu_name": "GPU A", "gpu_uuid": "GPU-a", "gpu_index": 0}
    # busy, then idle for 5 in a row
    samples = iter([80.0, 0.0, 1.0, 50.0, 0.0, 0.0, 2.0, 0.0, 0.0])
    monkeypatch.setattr(
        bench, "_gpu_utilization", lambda: {"GPU-a": (0, next(samples))}
    )
    assert bench.wait_gpu_quiet(target, stable=5, timeout=1000) is True


def test_wait_gpu_quiet_skips_gpu_that_never_settles(bench, monkeypatch):
    target = {"gpu_name": "GPU B", "gpu_uuid": "GPU-b", "gpu_index": 1}
    clock = iter(range(0, 10_000))
    monkeypatch.setattr(bench.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(bench, "_gpu_utilization", lambda: {"GPU-b": (1, 95.0)})
    assert bench.wait_gpu_quiet(target, stable=5, timeout=20) is False


def test_wait_gpu_quiet_falls_back_to_index_when_uuid_missing(bench, monkeypatch):
    target = {"gpu_name": "GPU C", "gpu_uuid": "", "gpu_index": 0}
    monkeypatch.setattr(bench, "_gpu_utilization", lambda: {"GPU-z": (0, 0.0)})
    assert bench.wait_gpu_quiet(target, stable=2, timeout=1000) is True
