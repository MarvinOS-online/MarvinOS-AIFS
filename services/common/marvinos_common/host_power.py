"""Host power: measured GPU/CPU watts + class-based RAM/storage estimates.

GPU watts come from nvidia-smi (every GPU it reports — no fixed 2-card cap).
CPU watts come from RAPL energy counters (Intel and AMD via powercap).
RAM and storage use device-class idle/busy tables blended by live activity.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

# --- Class tables (portable; not SKU-specific) ---------------------------------

# Per populated DIMM, watts. Idle ≈ ENERGY STAR DDR4 16GB-class; busy ≈ standby+traffic.
_RAM_CLASS_W: dict[str, tuple[float, float]] = {
    "ddr3": (1.6, 3.0),
    "ddr4": (1.3, 2.5),
    "ddr5": (1.8, 3.5),
    "lpddr4": (0.6, 1.4),
    "lpddr5": (0.7, 1.6),
    "unknown": (1.3, 2.5),
}

# Per whole drive: (idle_w, busy_w). Activity blends between them.
_STORAGE_CLASS_W: dict[str, tuple[float, float]] = {
    "nvme": (0.3, 6.0),
    "sata_ssd": (0.5, 3.0),
    "hdd_35_7200": (5.5, 8.5),
    "hdd_35_5400": (3.5, 5.5),
    "hdd_25": (0.8, 2.0),
    "hdd": (4.0, 7.0),
    "optical": (0.5, 5.0),
    "unknown": (1.0, 4.0),
}
_STORAGE_STANDBY_W = 0.5

_rapl_lock = threading.Lock()
_rapl_prev: dict[str, tuple[float, float]] | None = None  # path -> (energy_uj, monotonic_s)

_disk_lock = threading.Lock()
_disk_prev: dict[str, tuple[int, int, float]] | None = None  # name -> (sectors_rw, ios, t)


def _run_smi(args: list[str], *, timeout: float = 2.0) -> str:
    smi = _which_nvidia_smi()
    if not smi:
        return ""
    try:
        proc = subprocess.run(
            [*smi, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _which_nvidia_smi() -> list[str] | None:
    import shutil

    smi = shutil.which("nvidia-smi")
    if smi:
        return [smi]
    if shutil.which("nsenter") and Path("/proc/1/ns/mnt").exists():
        return ["nsenter", "--target", "1", "--mount", "--", "/usr/bin/nvidia-smi"]
    return None


def _parse_float(value: str | None) -> float | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text or text in {"n/a", "[n/a]", "na", "not supported", "unsupported"}:
        return None
    text = text.replace("w", "").replace("%", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def read_gpu_power() -> dict[str, Any]:
    """Per-GPU power.draw for every GPU nvidia-smi lists (no artificial cap)."""
    raw = _run_smi(
        [
            "--query-gpu=index,uuid,name,power.draw,power.limit,utilization.gpu",
            "--format=csv,noheader,nounits",
        ]
    )
    gpus: list[dict[str, Any]] = []
    total = 0.0
    measured = 0
    if not raw:
        return {
            "watts": None,
            "source": "unavailable",
            "gpus": gpus,
            "count": 0,
        }
    for line in raw.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        idx = _parse_float(parts[0])
        uuid = parts[1] if len(parts) > 1 else None
        name = parts[2] if len(parts) > 2 else None
        draw = _parse_float(parts[3]) if len(parts) > 3 else None
        limit = _parse_float(parts[4]) if len(parts) > 4 else None
        util = _parse_float(parts[5]) if len(parts) > 5 else None
        entry: dict[str, Any] = {
            "index": int(idx) if idx is not None else len(gpus),
            "uuid": uuid,
            "name": name,
            "model": name,
            "power_watts": round(draw, 1) if draw is not None else None,
            "power_limit_watts": round(limit, 1) if limit is not None else None,
            "util_percent": round(util, 1) if util is not None else None,
            "source": "nvidia-smi" if draw is not None else "unavailable",
        }
        gpus.append(entry)
        if draw is not None:
            total += draw
            measured += 1
    return {
        "watts": round(total, 1) if measured else None,
        "source": "nvidia-smi" if measured else "unavailable",
        "gpus": gpus,
        "count": len(gpus),
        "measured_count": measured,
    }


def _rapl_package_paths() -> list[Path]:
    root = Path("/sys/class/powercap")
    if not root.is_dir():
        return []
    paths: list[Path] = []
    for child in sorted(root.iterdir()):
        # Top-level packages: intel-rapl:N (not intel-rapl:N:M subdomains).
        if not child.name.startswith("intel-rapl:"):
            continue
        if child.name.count(":") != 1:
            continue
        name_file = child / "name"
        energy = child / "energy_uj"
        if not energy.is_file():
            continue
        try:
            name = name_file.read_text(encoding="utf-8").strip().lower() if name_file.is_file() else ""
        except OSError:
            name = ""
        # Prefer package-* ; skip pure "core"/"uncore"/"dram" at package level if mis-nested.
        if name.startswith("package") or name.startswith("psys") or not name:
            paths.append(child)
        elif ":" not in name and name not in {"core", "uncore", "dram"}:
            paths.append(child)
    # If nothing matched package filter, take every top-level intel-rapl:N with energy_uj.
    if not paths:
        for child in sorted(root.iterdir()):
            if child.name.startswith("intel-rapl:") and child.name.count(":") == 1:
                if (child / "energy_uj").is_file():
                    paths.append(child)
    return paths


def read_cpu_power() -> dict[str, Any]:
    """RAPL package watts (AMD + Intel). Needs readable energy_uj (typically root)."""
    global _rapl_prev
    paths = _rapl_package_paths()
    if not paths:
        return {"watts": None, "source": "unavailable", "domains": []}

    now = time.monotonic()
    samples: dict[str, float] = {}
    domains: list[dict[str, Any]] = []
    for path in paths:
        energy_path = path / "energy_uj"
        name_path = path / "name"
        try:
            energy = float(energy_path.read_text(encoding="utf-8").strip())
            name = name_path.read_text(encoding="utf-8").strip() if name_path.is_file() else path.name
        except OSError:
            continue
        key = str(energy_path)
        samples[key] = energy
        domains.append({"name": name, "path": key, "energy_uj": energy})

    if not samples:
        return {"watts": None, "source": "unavailable", "domains": domains}

    with _rapl_lock:
        prev = _rapl_prev
        _rapl_prev = {k: (v, now) for k, v in samples.items()}

    if not prev:
        return {"watts": None, "source": "rapl_warming", "domains": domains}

    total_w = 0.0
    used = 0
    for key, energy in samples.items():
        if key not in prev:
            continue
        prev_e, prev_t = prev[key]
        dt = now - prev_t
        if dt <= 0.05:
            continue
        # Handle wrap at max_energy_range_uj when available.
        de = energy - prev_e
        if de < 0:
            max_path = Path(key).parent / "max_energy_range_uj"
            try:
                max_e = float(max_path.read_text(encoding="utf-8").strip())
                de = energy + (max_e - prev_e)
            except OSError:
                continue
        total_w += (de / 1_000_000.0) / dt
        used += 1

    if not used:
        return {"watts": None, "source": "rapl_warming", "domains": domains}
    return {"watts": round(total_w, 1), "source": "rapl", "domains": domains}


def _normalize_ddr(text: str) -> str:
    t = (text or "").strip().lower().replace(" ", "")
    for key in ("lpddr5", "lpddr4", "ddr5", "ddr4", "ddr3"):
        if key in t:
            return key
    return "unknown"


def read_dimm_inventory() -> dict[str, Any]:
    """Count populated DIMMs + type via dmidecode (best) or MemTotal heuristic."""
    try:
        proc = subprocess.run(
            ["dmidecode", "-t", "memory"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        out = proc.stdout or ""
    except (OSError, subprocess.TimeoutExpired):
        out = ""

    dimms: list[dict[str, Any]] = []
    if out:
        blocks = re.split(r"\nMemory Device\n", out)
        for block in blocks[1:]:
            size_m = re.search(r"^\s*Size:\s*(.+)$", block, re.M)
            type_m = re.search(r"^\s*Type:\s*(.+)$", block, re.M)
            if not size_m:
                continue
            size_s = size_m.group(1).strip()
            if size_s.lower().startswith("no module") or size_s.lower() == "0":
                continue
            gb = None
            m = re.match(r"(\d+)\s*GB", size_s, re.I)
            if m:
                gb = int(m.group(1))
            else:
                m = re.match(r"(\d+)\s*MB", size_s, re.I)
                if m:
                    gb = max(1, int(m.group(1)) // 1024)
            dimms.append(
                {
                    "size_gb": gb,
                    "type": _normalize_ddr(type_m.group(1) if type_m else ""),
                }
            )

    if dimms:
        types = [d["type"] for d in dimms]
        primary = max(set(types), key=types.count)
        return {
            "count": len(dimms),
            "type": primary,
            "source": "dmidecode",
            "dimms": dimms,
        }

    # Fallback: assume 16 GiB DIMMs from MemTotal.
    try:
        mem_kb = 0
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_kb = int(line.split()[1])
                    break
        gib = max(1, round(mem_kb / (1024 * 1024)))
        count = max(1, round(gib / 16))
        return {
            "count": count,
            "type": "unknown",
            "source": "meminfo_heuristic",
            "dimms": [{"size_gb": 16, "type": "unknown"}] * count,
        }
    except (OSError, ValueError):
        return {"count": 0, "type": "unknown", "source": "unavailable", "dimms": []}


def estimate_ram_power(*, mem_used_ratio: float | None = None) -> dict[str, Any]:
    inv = read_dimm_inventory()
    count = int(inv.get("count") or 0)
    dtype = str(inv.get("type") or "unknown")
    idle_w, busy_w = _RAM_CLASS_W.get(dtype, _RAM_CLASS_W["unknown"])
    if count <= 0:
        return {
            "watts": None,
            "source": "unavailable",
            "class": dtype,
            "dimm_count": 0,
        }
    ratio = 0.35
    if mem_used_ratio is not None:
        ratio = max(0.0, min(1.0, float(mem_used_ratio)))
    per = idle_w + (busy_w - idle_w) * ratio
    return {
        "watts": round(per * count, 1),
        "source": "class_estimate",
        "class": dtype,
        "dimm_count": count,
        "inventory_source": inv.get("source"),
        "idle_watts_per_dimm": idle_w,
        "busy_watts_per_dimm": busy_w,
        "activity": round(ratio, 3),
    }


def _read_diskstats() -> dict[str, tuple[int, int]]:
    """name -> (sectors_read+written, reads+writes completed)."""
    out: dict[str, tuple[int, int]] = {}
    try:
        with open("/proc/diskstats", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 14:
                    continue
                name = parts[2]
                # Skip partitions: nvme0n1p1, sda1,mmcblk0p1
                if re.search(r"p\d+$", name) or re.match(r"sd[a-z]+\d+$", name):
                    continue
                if name.startswith("loop") or name.startswith("dm-") or name.startswith("ram"):
                    continue
                reads = int(parts[3])
                writes = int(parts[7])
                sect_r = int(parts[5])
                sect_w = int(parts[9])
                out[name] = (sect_r + sect_w, reads + writes)
    except (OSError, ValueError):
        return {}
    return out


def _classify_block(name: str) -> tuple[str, bool]:
    """Return (storage_class, spun_down_or_standby)."""
    base = Path("/sys/block") / name
    rotational = False
    try:
        rotational = (base / "queue/rotational").read_text(encoding="utf-8").strip() == "1"
    except OSError:
        pass

    model = ""
    for rel in ("device/model", "device/name"):
        try:
            model = (base / rel).read_text(encoding="utf-8").strip()
            if model:
                break
        except OSError:
            continue

    # Transport / bus
    is_nvme = name.startswith("nvme")
    if is_nvme:
        return "nvme", False

    # Standby probe via smartctl (best-effort, non-fatal).
    # Exit 2 = device is in STANDBY (smartctl -n standby skips the check).
    standby = False
    try:
        proc = subprocess.run(
            ["smartctl", "-n", "standby", f"/dev/{name}"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        blob = ((proc.stdout or "") + (proc.stderr or "")).upper()
        if proc.returncode == 2 or (
            "STANDBY" in blob and "ACTIVE" not in blob and "IDLE" not in blob
        ):
            standby = True
    except (OSError, subprocess.TimeoutExpired):
        pass

    if not rotational:
        return "sata_ssd", standby

    # RPM from smartctl if available
    rpm = None
    try:
        proc = subprocess.run(
            ["smartctl", "-i", f"/dev/{name}"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        m = re.search(r"Rotation Rate:\s*(\d+)\s*rpm", proc.stdout or "", re.I)
        if m:
            rpm = int(m.group(1))
        if re.search(r"Form Factor:\s*2\.5", proc.stdout or "", re.I):
            return "hdd_25", standby
    except (OSError, subprocess.TimeoutExpired):
        pass

    if rpm is not None and rpm >= 7000:
        return "hdd_35_7200", standby
    if rpm is not None and rpm > 0:
        return "hdd_35_5400", standby
    # Heuristic from model strings
    ml = model.lower()
    if "2.5" in ml:
        return "hdd_25", standby
    return "hdd", standby


def _disk_activity_rates(stats: dict[str, tuple[int, int]]) -> dict[str, float]:
    """0..1 activity per disk from sector/IO deltas."""
    global _disk_prev
    now = time.monotonic()
    with _disk_lock:
        prev = _disk_prev
        _disk_prev = {k: (v[0], v[1], now) for k, v in stats.items()}
    if not prev:
        return {k: 0.0 for k in stats}
    out: dict[str, float] = {}
    for name, (sects, ios) in stats.items():
        if name not in prev:
            out[name] = 0.0
            continue
        p_sects, p_ios, p_t = prev[name]
        dt = max(0.05, now - p_t)
        d_sects = max(0, sects - p_sects)
        d_ios = max(0, ios - p_ios)
        # ~40 MB/s or ~80 IOPS ≈ full busy for estimate purposes.
        mb_s = (d_sects * 512) / (1_000_000 * dt)
        ios_s = d_ios / dt
        out[name] = max(0.0, min(1.0, max(mb_s / 40.0, ios_s / 80.0)))
    return out


def estimate_storage_power() -> dict[str, Any]:
    stats = _read_diskstats()
    activity = _disk_activity_rates(stats)
    drives: list[dict[str, Any]] = []
    total = 0.0
    for name in sorted(stats):
        # Only real block devices that exist under /sys/block
        if not (Path("/sys/block") / name).is_dir():
            continue
        klass, standby = _classify_block(name)
        idle_w, busy_w = _STORAGE_CLASS_W.get(klass, _STORAGE_CLASS_W["unknown"])
        if standby:
            watts = _STORAGE_STANDBY_W
            act = 0.0
        else:
            act = float(activity.get(name) or 0.0)
            # Spun-up idle still draws idle_w even at act=0.
            watts = idle_w + (busy_w - idle_w) * act
        total += watts
        drives.append(
            {
                "name": name,
                "class": klass,
                "standby": standby,
                "activity": round(act, 3),
                "watts": round(watts, 2),
            }
        )
    return {
        "watts": round(total, 1) if drives else None,
        "source": "class_estimate" if drives else "unavailable",
        "drives": drives,
    }


def _mem_used_ratio() -> float | None:
    try:
        vals: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                parts = rest.split()
                if parts:
                    vals[k] = int(parts[0])
        total = vals.get("MemTotal")
        avail = vals.get("MemAvailable")
        if not total:
            return None
        used = total - (avail if avail is not None else 0)
        return max(0.0, min(1.0, used / total))
    except (OSError, ValueError):
        return None


def collect_host_power() -> dict[str, Any]:
    """Aggregate host power for /system/load.

    Measured: GPU (nvidia-smi), CPU (RAPL when permitted).
    Estimated: RAM + storage by device class.
    """
    gpu = read_gpu_power()
    cpu = read_cpu_power()
    ram = estimate_ram_power(mem_used_ratio=_mem_used_ratio())
    storage = estimate_storage_power()

    parts = [
        ("cpu", cpu.get("watts"), cpu.get("source")),
        ("gpu", gpu.get("watts"), gpu.get("source")),
        ("ram", ram.get("watts"), ram.get("source")),
        ("storage", storage.get("watts"), storage.get("source")),
    ]
    known = [(n, w, s) for n, w, s in parts if isinstance(w, (int, float))]
    total = round(sum(w for _, w, _ in known), 1) if known else None
    any_est = any(
        str(s).startswith("class") for _, _, s in known
    )
    any_meas = any(s in {"nvidia-smi", "rapl"} for _, _, s in known)

    return {
        "watts": total,
        "estimated": bool(any_est) if total is not None else None,
        "partial": len(known) < 4 if total is not None else True,
        "sources": {
            "cpu": cpu.get("source"),
            "gpu": gpu.get("source"),
            "ram": ram.get("source"),
            "storage": storage.get("source"),
        },
        "cpu_watts": cpu.get("watts"),
        "gpu_watts": gpu.get("watts"),
        "ram_watts": ram.get("watts"),
        "storage_watts": storage.get("watts"),
        "gpu": gpu,
        "cpu": cpu,
        "ram": ram,
        "storage": storage,
        "measured": any_meas,
    }


def merge_power_into_load(load: dict[str, Any]) -> dict[str, Any]:
    """Attach power block; also copy per-GPU power_watts onto load['gpus'] when present."""
    power = collect_host_power()
    load = dict(load)
    load["power"] = {
        "watts": power.get("watts"),
        "estimated": power.get("estimated"),
        "partial": power.get("partial"),
        "sources": power.get("sources"),
        "cpu_watts": power.get("cpu_watts"),
        "gpu_watts": power.get("gpu_watts"),
        "ram_watts": power.get("ram_watts"),
        "storage_watts": power.get("storage_watts"),
        "gpus": (power.get("gpu") or {}).get("gpus") or [],
        "ram": power.get("ram"),
        "storage": power.get("storage"),
    }
    # Overlay power onto existing gpu rows by index.
    by_idx = {
        int(g["index"]): g
        for g in (power.get("gpu") or {}).get("gpus") or []
        if isinstance(g, dict) and g.get("index") is not None
    }
    gpus = load.get("gpus")
    if isinstance(gpus, list) and gpus:
        merged = []
        for g in gpus:
            if not isinstance(g, dict):
                continue
            row = dict(g)
            idx = row.get("index")
            try:
                idx_i = int(idx) if idx is not None else None
            except (TypeError, ValueError):
                idx_i = None
            extra = by_idx.get(idx_i) if idx_i is not None else None
            if extra and extra.get("power_watts") is not None:
                row["power_watts"] = extra["power_watts"]
                row["power_limit_watts"] = extra.get("power_limit_watts")
            merged.append(row)
        load["gpus"] = merged
        if merged:
            load["gpu"] = merged[0]
    elif by_idx:
        # Agent had no gpus list — still expose measured GPU util/power rows.
        rows = []
        for g in (power.get("gpu") or {}).get("gpus") or []:
            rows.append(
                {
                    "index": g.get("index"),
                    "available": True,
                    "name": g.get("name"),
                    "model": g.get("model"),
                    "util_percent": g.get("util_percent"),
                    "power_watts": g.get("power_watts"),
                    "power_limit_watts": g.get("power_limit_watts"),
                }
            )
        if rows:
            load["gpus"] = rows
            load["gpu"] = rows[0]
    return load
