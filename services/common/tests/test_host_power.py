"""Tests for host power measurement + class-based estimates."""

from __future__ import annotations

from marvinos_common import host_power as hp


def test_parse_float_na():
    assert hp._parse_float("N/A") is None
    assert hp._parse_float("[N/A]") is None
    assert hp._parse_float("53.12") == 53.12
    assert hp._parse_float("180.00 W") == 180.0


def test_read_gpu_power_all_cards(monkeypatch):
    # Eight GPUs — ensure we do not cap at 2.
    lines = [
        f"{i}, GPU-{i}, Fake GPU {i}, {10.0 + i}, 350.00, {i * 10}"
        for i in range(8)
    ]
    monkeypatch.setattr(hp, "_run_smi", lambda *a, **k: "\n".join(lines))
    out = hp.read_gpu_power()
    assert out["count"] == 8
    assert out["measured_count"] == 8
    assert out["watts"] == sum(10.0 + i for i in range(8))
    assert len(out["gpus"]) == 8
    assert out["gpus"][7]["index"] == 7


def test_read_gpu_power_skips_na(monkeypatch):
    monkeypatch.setattr(
        hp,
        "_run_smi",
        lambda *a, **k: "0, GPU-a, A, 50.0, 100, 10\n1, GPU-b, B, [N/A], 100, 20",
    )
    out = hp.read_gpu_power()
    assert out["count"] == 2
    assert out["measured_count"] == 1
    assert out["watts"] == 50.0


def test_estimate_ram_power_class(monkeypatch):
    monkeypatch.setattr(
        hp,
        "read_dimm_inventory",
        lambda: {
            "count": 4,
            "type": "ddr4",
            "source": "dmidecode",
            "dimms": [{"size_gb": 16, "type": "ddr4"}] * 4,
        },
    )
    idle = hp.estimate_ram_power(mem_used_ratio=0.0)
    busy = hp.estimate_ram_power(mem_used_ratio=1.0)
    assert idle["source"] == "class_estimate"
    assert idle["watts"] == round(1.3 * 4, 1)
    assert busy["watts"] == round(2.5 * 4, 1)
    assert busy["watts"] > idle["watts"]


def test_estimate_storage_blends_activity(monkeypatch):
    monkeypatch.setattr(
        hp,
        "_read_diskstats",
        lambda: {"nvme0n1": (0, 0), "sda": (0, 0)},
    )
    monkeypatch.setattr(
        hp,
        "_disk_activity_rates",
        lambda stats: {"nvme0n1": 0.0, "sda": 1.0},
    )

    def classify(name: str):
        if name.startswith("nvme"):
            return "nvme", False
        return "hdd_35_7200", False

    monkeypatch.setattr(hp, "_classify_block", classify)

    class FakePath:
        def __init__(self, *parts):
            self._p = "/".join(str(p) for p in parts)

        def __truediv__(self, other):
            return FakePath(self._p, str(other))

        def is_dir(self):
            return self._p.endswith("/nvme0n1") or self._p.endswith("/sda")

    monkeypatch.setattr(hp, "Path", FakePath)
    out = hp.estimate_storage_power()
    assert out["source"] == "class_estimate"
    assert out["watts"] is not None
    # nvme idle 0.3 + hdd busy 8.5
    assert abs(out["watts"] - (0.3 + 8.5)) < 0.2


def test_merge_power_into_load(monkeypatch):
    monkeypatch.setattr(
        hp,
        "collect_host_power",
        lambda: {
            "watts": 123.4,
            "estimated": True,
            "partial": False,
            "sources": {"cpu": "rapl", "gpu": "nvidia-smi", "ram": "class_estimate", "storage": "class_estimate"},
            "cpu_watts": 70.0,
            "gpu_watts": 40.0,
            "ram_watts": 5.0,
            "storage_watts": 8.4,
            "gpu": {
                "gpus": [
                    {"index": 0, "name": "A", "power_watts": 10.0, "power_limit_watts": 100, "util_percent": 1},
                    {"index": 1, "name": "B", "power_watts": 30.0, "power_limit_watts": 200, "util_percent": 2},
                ]
            },
            "cpu": {},
            "ram": {},
            "storage": {},
            "measured": True,
        },
    )
    load = {
        "cpu_percent": 10,
        "gpus": [
            {"index": 0, "available": True, "name": "A", "util_percent": 1, "mem_used_mib": 1, "mem_total_mib": 2},
            {"index": 1, "available": True, "name": "B", "util_percent": 2, "mem_used_mib": 1, "mem_total_mib": 2},
        ],
    }
    merged = hp.merge_power_into_load(load)
    assert merged["power"]["watts"] == 123.4
    assert merged["gpus"][0]["power_watts"] == 10.0
    assert merged["gpus"][1]["power_watts"] == 30.0


def test_format_host_load_power_bit():
    # Import from files_app would pull GTK; duplicate the tiny format logic check here.
    data = {
        "cpu_model": "CPU",
        "cpu_percent": 10,
        "ram_used_gib": 10,
        "ram_total_gib": 64,
        "gpus": [],
        "power": {"watts": 412.6},
    }
    power = data.get("power") or {}
    watts = power.get("watts")
    bit = f" · Est. Power Consumption ~{float(watts):.0f} watts"
    assert bit == " · Est. Power Consumption ~413 watts"
