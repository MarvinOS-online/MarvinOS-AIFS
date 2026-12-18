#!/usr/bin/env bash
# Apply ollama_gpus.json → systemd Ollama workers + ollama_endpoints.json roles.
# Primary = largest enabled VRAM (tie-break: lowest index) → ollama.service :11434.
# Additional enabled GPUs get marvinos-ollama-gpu@PORT.service.
# All local NVIDIA workers stay on CUDA (no Vulkan pin).
set -euo pipefail

CONFIG_DIR="${INDEXER_CONFIG_DIR:-/opt/MarvinOS_Data/indexer/config}"
export CONFIG_DIR
export GPUS_JSON="${CONFIG_DIR}/ollama_gpus.json"
export ENDPOINTS_JSON="${CONFIG_DIR}/ollama_endpoints.json"
export DROP_DIR=/etc/systemd/system/ollama.service.d
export ENV_DIR=/etc/marvinos
export BASE_PORT=11434

if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo $0" >&2
  exit 1
fi

mkdir -p "${CONFIG_DIR}" "${DROP_DIR}" "${ENV_DIR}"

python3 - <<'PY'
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

CONFIG_DIR = Path(os.environ["CONFIG_DIR"])
GPUS_JSON = Path(os.environ["GPUS_JSON"])
ENDPOINTS_JSON = Path(os.environ["ENDPOINTS_JSON"])
DROP_DIR = Path(os.environ["DROP_DIR"])
ENV_DIR = Path(os.environ["ENV_DIR"])
BASE_PORT = int(os.environ["BASE_PORT"])


def detect_gpus() -> list[dict]:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=index,name,uuid,memory.total",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=8,
        )
    except Exception:
        return []
    rows: list[dict] = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        try:
            idx = int(parts[0])
            mem = int(float(parts[3]))
        except ValueError:
            continue
        rows.append(
            {
                "index": idx,
                "name": parts[1],
                "uuid": parts[2],
                "memory_mib": mem,
            }
        )
    return rows


def short_label(name: str) -> str:
    return (
        (name or "")
        .replace("NVIDIA ", "")
        .replace("GeForce ", "")
        .strip()
    )[:64]


def gpu_priority_key(g: dict) -> tuple:
    """Largest VRAM first; stable tie-break on PCI index."""
    return (-int(g.get("memory_mib") or 0), int(g.get("index") or 0))


def ensure_gpus_config() -> dict:
    hardware = detect_gpus()
    existing: dict = {}
    if GPUS_JSON.exists():
        try:
            existing = json.loads(GPUS_JSON.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    # Match saved prefs by UUID only. Index fallback wrongly reuses a removed
    # card's roles when a different GPU lands in the same slot (e.g. 970→3090).
    by_uuid: dict[str, dict] = {}
    for item in existing.get("gpus") or []:
        if not isinstance(item, dict):
            continue
        if item.get("uuid"):
            by_uuid[str(item["uuid"])] = item

    # Rank by VRAM so default roles treat the biggest card as primary (not PCI order).
    hardware_ranked = sorted(hardware, key=gpu_priority_key)
    rank_by_uuid = {hw["uuid"]: i for i, hw in enumerate(hardware_ranked)}

    gpus: list[dict] = []
    for hw in hardware:
        prev = by_uuid.get(hw["uuid"]) or {}
        enabled = bool(prev["enabled"]) if "enabled" in prev else True
        mem = int(hw.get("memory_mib") or prev.get("memory_mib") or 0)
        rank = int(rank_by_uuid.get(hw["uuid"], 0))
        if any(k in prev for k in ("text", "rag", "vision")):
            text = bool(prev.get("text", True))
            rag = bool(prev.get("rag", True))
            vision = bool(prev.get("vision", True))
        elif rank == 0:
            # Largest card: text + vision; RAG alone only when sole GPU.
            text, rag, vision = True, True, True
        else:
            # Smaller cards: prefer RAG offload; avoid VL/text on tight VRAM.
            if mem < 10000:
                text, rag, vision = False, True, False
            else:
                text, rag, vision = True, True, True
        label = str(prev.get("label") or "").strip()[:64]
        gpus.append(
            {
                "index": int(hw["index"]),
                "uuid": hw["uuid"],
                "name": hw["name"],
                "memory_mib": mem,
                "enabled": enabled,
                "text": text,
                "rag": rag,
                "vision": vision,
                "label": label,
            }
        )

    # Primary port :11434 = largest enabled VRAM (not lowest PCI index).
    port = BASE_PORT
    for item in sorted(gpus, key=gpu_priority_key):
        if item["enabled"]:
            item["port"] = port
            item["primary"] = port == BASE_PORT
            port += 1
        else:
            item["port"] = None
            item["primary"] = False
    gpus.sort(key=lambda g: int(g["index"]))

    payload = {
        "gpus": gpus,
        "note": (
            "Local NVIDIA GPUs for MarvinOS Ollama workers. "
            "Primary (largest enabled VRAM) uses ollama.service on :11434. "
            "Extra enabled GPUs start marvinos-ollama-gpu@PORT. "
            "All workers pin CUDA only (UUID + PCI order; Vulkan disabled)."
        ),
    }
    GPUS_JSON.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        GPUS_JSON.chmod(0o660)
    except OSError:
        pass
    return payload


def apply_systemd(cfg: dict) -> dict:
    gpus = [g for g in cfg.get("gpus") or [] if isinstance(g, dict)]
    enabled = sorted(
        [g for g in gpus if g.get("enabled") and g.get("port")],
        key=lambda g: int(g["port"]),
    )
    DROP_DIR.mkdir(parents=True, exist_ok=True)
    ENV_DIR.mkdir(parents=True, exist_ok=True)

    for old in ENV_DIR.glob("ollama-gpu-*.env"):
        try:
            old.unlink()
        except OSError:
            pass

    primary = enabled[0] if enabled else None
    extra_ports: list[int] = []
    def cuda_pin_env(item: dict) -> list[str]:
        """Pin one GPU. Prefer UUID; force PCI order so nvidia-smi index == CUDA index.

        Without CUDA_DEVICE_ORDER=PCI_BUS_ID, CUDA may use fastest-first ordinals
        (3090=0, 1080=1) while nvidia-smi lists PCI order (1080=0, 3090=1) —
        then CUDA_VISIBLE_DEVICES=<smi-index> silently pins the wrong card.
        """
        idx = int(item["index"])
        uuid = str(item.get("uuid") or "").strip()
        visible = uuid if uuid.startswith("GPU-") else str(idx)
        # After CUDA_VISIBLE_DEVICES isolates one GPU, that device is ordinal 0
        # inside the process. PCI/nvidia-smi index must not be passed here —
        # GPU_DEVICE_ORDINAL=1 with a UUID pin points past the only visible GPU.
        lines = [
            "CUDA_DEVICE_ORDER=PCI_BUS_ID",
            f"CUDA_VISIBLE_DEVICES={visible}",
            "GPU_DEVICE_ORDINAL=0",
            "OLLAMA_VULKAN=0",
        ]
        return lines

    if primary:
        lines = cuda_pin_env(primary)
        env_block = "".join(f"Environment={line}\n" for line in lines)
        (DROP_DIR / "marvinos-cuda.conf").write_text(
            "[Service]\n"
            f"{env_block}"
            "Environment=OLLAMA_HOST=127.0.0.1:11434\n"
            "Environment=OLLAMA_MODELS=/var/lib/marvinos/ollama/models\n"
            "Environment=HOME=/usr/share/ollama\n"
            # GPU-only (num_gpu=999) is enforced by marvinos ollama_client, not here.
            "Environment=OLLAMA_KEEP_ALIVE=15m\n",
            encoding="utf-8",
        )
    else:
        conf = DROP_DIR / "marvinos-cuda.conf"
        if conf.exists():
            conf.unlink()

    for item in enabled[1:]:
        port = int(item["port"])
        extra_ports.append(port)
        lines = cuda_pin_env(item)
        lines.append(f"OLLAMA_HOST=127.0.0.1:{port}")
        (ENV_DIR / f"ollama-gpu-{port}.env").write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
        )

    listed = subprocess.run(
        [
            "systemctl",
            "list-units",
            "--type=service",
            "--all",
            "--no-legend",
            "marvinos-ollama-gpu@*.service",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    wanted = {f"marvinos-ollama-gpu@{p}.service" for p in extra_ports}
    for line in (listed.stdout or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        unit = parts[0]
        if unit.startswith("marvinos-ollama-gpu@") and unit not in wanted:
            subprocess.run(["systemctl", "disable", "--now", unit], check=False)

    subprocess.run(["systemctl", "daemon-reload"], check=False)
    if primary:
        subprocess.run(["systemctl", "enable", "ollama.service"], check=False)
        subprocess.run(["systemctl", "restart", "ollama.service"], check=False)
    for port in extra_ports:
        unit = f"marvinos-ollama-gpu@{port}.service"
        subprocess.run(["systemctl", "enable", "--now", unit], check=False)
        subprocess.run(["systemctl", "restart", unit], check=False)

    return {
        "primary": primary,
        "extra_ports": extra_ports,
        "enabled": enabled,
    }


def sync_endpoints(cfg: dict) -> dict:
    gpus = [g for g in cfg.get("gpus") or [] if isinstance(g, dict)]
    enabled = sorted(
        [g for g in gpus if g.get("enabled") and g.get("port")],
        key=lambda g: int(g["port"]),
    )
    existing: dict = {}
    if ENDPOINTS_JSON.exists():
        try:
            existing = json.loads(ENDPOINTS_JSON.read_text(encoding="utf-8"))
        except Exception:
            existing = {}

    remotes: list[dict] = []
    for item in existing.get("endpoints") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").rstrip("/")
        if url.startswith("http://127.0.0.1:") or url.startswith("https://127.0.0.1:"):
            continue
        remotes.append(item)

    primary = enabled[0] if enabled else None
    if primary:
        local = {
            "text": bool(primary.get("text", True)),
            "rag": bool(primary.get("rag", True)),
            "vision": bool(primary.get("vision", True)),
        }
        label = (primary.get("label") or "").strip() or short_label(str(primary.get("name") or ""))
        if label:
            local["name"] = label[:64]
    else:
        local = {"text": True, "rag": True, "vision": True}

    local_extras: list[dict] = []
    for item in enabled[1:]:
        port = int(item["port"])
        entry = {
            "url": f"http://127.0.0.1:{port}",
            "text": bool(item.get("text", False)),
            "rag": bool(item.get("rag", True)),
            "vision": bool(item.get("vision", False)),
            "gpu_index": int(item["index"]),
            "managed": True,
        }
        label = (item.get("label") or "").strip() or short_label(str(item.get("name") or ""))
        if label:
            entry["name"] = label[:64]
        local_extras.append(entry)

    endpoints = local_extras + remotes
    payload = {
        "local": local,
        "extra_urls": [e["url"] for e in endpoints],
        "endpoints": endpoints,
        "insecure": True,
        "note": (
            "Supplemental Ollama servers. Local multi-GPU workers are managed via "
            "ollama_gpus.json / apply-ollama-gpus.sh. Remote URLs remain editable in Files prefs."
        ),
    }
    ENDPOINTS_JSON.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        ENDPOINTS_JSON.chmod(0o660)
    except OSError:
        pass
    return payload


cfg = ensure_gpus_config()
print(f"==> Wrote {GPUS_JSON} ({len(cfg.get('gpus') or [])} GPU(s))")
applied = apply_systemd(cfg)
print(
    f"==> Primary CUDA={((applied.get('primary') or {}).get('index'))} "
    f"extras={applied.get('extra_ports')}"
)
synced = sync_endpoints(cfg)
print(
    f"==> Synced endpoints local={synced.get('local')} "
    f"extras={len(synced.get('endpoints') or [])}"
)

# Keep /etc/marvinos/rag-concurrency.json keyed to the current ports (by GPU UUID).
try:
    import sys

    for _common in (
        "/opt/marvinos/services/common",
        str(Path(os.environ.get("MARVINOS_STACK_ROOT", "/opt/marvinos")) / "services" / "common"),
    ):
        if _common and Path(_common).is_dir() and _common not in sys.path:
            sys.path.insert(0, _common)
    from marvinos_common.rag_concurrency import remap_bench_to_gpus

    if remap_bench_to_gpus(gpus_path=GPUS_JSON):
        print("==> Remapped rag-concurrency.json to current GPU ports")
    else:
        print("==> rag-concurrency.json already matched current GPUs")
except Exception as exc:
    print(f"==> rag-concurrency remap skipped: {exc}")

print("==> Done")
PY

# Sticky indexer workers capture endpoint lists at process start. Tear them
# down and let systemd build them back up so role/port changes take effect.
# try-restart leaves paused/stopped indexers alone.
for _unit in marvinos-indexer.service marvinos-rag-indexer.service marvinos-vision-indexer.service; do
  systemctl try-restart "${_unit}" || true
done
echo "==> Restarted indexer workers for new GPU/endpoint config"
