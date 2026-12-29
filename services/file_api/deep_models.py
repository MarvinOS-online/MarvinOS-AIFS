"""DeepThink models: Magnitude models too large for the GPU, and their downloads."""

from __future__ import annotations

import json
import logging
import os
import pwd
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import model_library

log = logging.getLogger("marvinos.deep_models")

LIST_PATH = Path(os.environ.get("MARVINOS_DEEP_THINKING_LIST") or "/var/lib/marvinos/deep-thinking-list.json")
INSTALLER_URL = "https://magnitude.dev/install.sh"
MAGNITUDE_VERSION = os.environ.get("MARVINOS_MAGNITUDE_VERSION") or "0.3.55"
CATALOG_TTL = 10 * 60
PULL_TIMEOUT = 24 * 60 * 60
GIB = 1024 ** 3

_lock = threading.Lock()
_catalog_lock = threading.Lock()
_engine_lock = threading.Lock()
_catalog: tuple[float, list[dict[str, Any]]] = (0.0, [])
_vram: tuple[float, int] = (0.0, 0)
_job: dict[str, Any] = {"state": "idle", "items": []}


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def configured() -> bool:
    return bool(_read(LIST_PATH).get("configured"))


def chosen() -> list[str]:
    return [str(n) for n in _read(LIST_PATH).get("models") or [] if isinstance(n, str) and n]


def default() -> str:
    return str(_read(LIST_PATH).get("default") or "")


def _save(names: list[str]) -> None:
    kept = list(dict.fromkeys(names))
    data: dict[str, Any] = {"configured": True, "models": kept, "updated_at": time.time()}
    if default() in kept:
        data["default"] = default()
    _write(LIST_PATH, data)


def set_default(model_id: str) -> None:
    data = _read(LIST_PATH)
    data["default"] = model_id
    data["updated_at"] = time.time()
    _write(LIST_PATH, data)


# ---------------------------------------------------------------- host

def _gpus() -> dict[str, int]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=uuid,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    gpus = {}
    for line in out.splitlines():
        uuid, _, mib = line.partition(",")
        try:
            gpus[uuid.strip().lower().removeprefix("gpu-")] = int(float(mib.strip())) * 1024 * 1024
        except ValueError:
            continue
    return gpus


def _chat_gpus() -> set[str]:
    import deep_thinking
    from marvinos_common.config import get_settings
    from marvinos_common.ollama_client import is_loopback_url

    for url in get_settings().resolved_ollama_urls(role="text", rank=False):
        if is_loopback_url(url):
            return set(deep_thinking._ollama_gpu_map().get(urlparse(url).port or 11434) or ())
    return set()


def _deep_gpus() -> set[str]:
    import deep_thinking

    found = model_library.find_magnitude()
    pinned = deep_thinking.Magnitude(found).gpu_uuids() if found else set()
    return pinned or _chat_gpus()


def vram_bytes() -> int:
    """VRAM of the GPU that runs deep thinking."""
    global _vram
    stamp, value = _vram
    if stamp and time.monotonic() - stamp < 300:
        return value
    gpus = _gpus()
    pinned = _deep_gpus() & set(gpus)
    value = sum(v for k, v in gpus.items() if not pinned or k in pinned)
    _vram = (time.monotonic(), value)
    return value


def supported() -> bool:
    from marvinos_common.config import get_settings

    return not get_settings().is_thin_mode() and vram_bytes() > 0


def qualifies(row: dict[str, Any], vram: int | None = None) -> bool:
    """True when the model is too large to sit whole on the GPU."""
    capacity = vram_bytes() if vram is None else vram
    if capacity <= 0:
        return False
    residency = str(row.get("residency") or "")
    if residency == "Streamed":
        return True
    if residency == "Resident":
        return False
    return model_library.needs_deepthink(int(row.get("size") or 0), capacity)


def _label(size: int) -> str:
    return f"{size / GIB:.1f} GB" if size >= GIB else f"{size / 1024 ** 2:.0f} MB"


# ---------------------------------------------------------------- engine

def engine_installed() -> bool:
    return model_library.find_magnitude() is not None


def install_engine() -> None:
    """Install the Magnitude CLI for the marvinos service account."""
    with _engine_lock:
        if engine_installed():
            return
        home = model_library.MAGNITUDE_HOME
        user = model_library.MAGNITUDE_USER
        pw = pwd.getpwnam(user)
        home.mkdir(parents=True, exist_ok=True)
        os.chown(home, pw.pw_uid, pw.pw_gid)
        os.chmod(home, 0o700)
        script = home / "install.sh"
        script.write_text(model_library._http_get(INSTALLER_URL, timeout=60.0), encoding="utf-8")
        os.chown(script, pw.pw_uid, pw.pw_gid)
        try:
            proc = model_library._run_as(user, home, ["sh", str(script), "--version", MAGNITUDE_VERSION], timeout=900)
        finally:
            script.unlink(missing_ok=True)
        if proc.returncode != 0 or not engine_installed():
            detail = (proc.stderr or proc.stdout or "Magnitude install failed").strip().splitlines()
            raise RuntimeError((detail[-1] if detail else "Magnitude install failed")[:240])
        pinned = sorted(_chat_gpus())
        if pinned:
            config = home / ".magnitude" / "config.json"
            data = _read(config) or {"autoDownloadUpdates": False, "pinnedVersion": MAGNITUDE_VERSION}
            data["devices"] = {"mode": "custom", "deviceIds": [f"cuda:{g}" for g in pinned]}
            config.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            os.chown(config, pw.pw_uid, pw.pw_gid)
            os.chmod(config, 0o600)


def _magnitude(uid: int | None = None):
    import deep_thinking

    found = model_library.find_magnitude(uid)
    if found is None:
        raise LookupError("Magnitude is not installed on this computer")
    mag = deep_thinking.Magnitude(found)
    mag.ensure()
    return mag


# ---------------------------------------------------------------- catalog

def candidate(rec: dict[str, Any], vram: int) -> dict[str, Any] | None:
    model = rec.get("model") if isinstance(rec.get("model"), dict) else rec
    model_id = str(model.get("modelId") or "")
    serving = model.get("servingState") or {}
    assessment = serving.get("assessment") or {}
    if not model_id or assessment.get("_tag") != "Fits":
        return None
    residency = assessment.get("residency") or {}
    size = int(model.get("storageBytes") or 0)
    if not qualifies({"size": size, "residency": residency.get("_tag")}, vram):
        return None
    pres = model.get("presentation") or {}
    explore = model.get("explore") or {}
    samples = (residency.get("performance") or {}).get("samples") or []
    speed = float(samples[0].get("estimatedTokensPerSecond") or 0) if samples else 0.0
    label = " ".join(str(pres.get(k) or "") for k in ("displayName", "variantLabel")).strip() or model_id
    return {
        "name": model_id,
        "label": label,
        "size": size,
        "size_label": _label(size),
        "description": " ".join(str(pres.get("description") or explore.get("description") or "").split())[:240],
        "context": int((assessment.get("served") or {}).get("contextLength") or 0),
        "tokens_per_second": round(speed, 1),
        "intelligence": explore.get("intelligence"),
        "rungs": [str(r) for r in rec.get("rungs") or []],
    }


def _installed(mag) -> dict[str, dict[str, Any]]:
    import deep_thinking

    rows = [deep_thinking._summary(r) for r in mag.rows()]
    deep_thinking._cache_models(mag, rows)
    return {str(r["id"]): r for r in rows}


def _recommendations(mag) -> list[dict[str, Any]]:
    deadline = time.monotonic() + 120
    while True:
        data = mag.cli("models", "recommend", "--limit", "100", timeout=120)
        rows = [r for r in data.get("models") or [] if isinstance(r, dict)]
        pending = data.get("initializing") or any(
            ((r.get("model") or {}).get("servingState") or {}).get("_tag") not in {"Assessed", "Unsupported", "Failed"}
            for r in rows
        )
        if (rows and not pending) or time.monotonic() >= deadline:
            return rows
        time.sleep(2)


def catalog(*, refresh: bool = False, uid: int | None = None) -> dict[str, Any]:
    global _catalog
    if not supported():
        raise LookupError("DeepThink models need a GPU on this computer")
    vram = vram_bytes()
    if not engine_installed():
        return {"models": [], "engine_installed": False, "vram_bytes": vram, "disk_free_bytes": 0,
                "configured": configured(), "selected": chosen()}
    mag = _magnitude(uid)
    have = _installed(mag)
    with _catalog_lock:
        stamp, base = _catalog
        if refresh or not base or time.monotonic() - stamp > CATALOG_TTL:
            base = [c for c in (candidate(r, vram) for r in _recommendations(mag)) if c]
            _catalog = (time.monotonic(), base)
    picked = chosen()
    rows: list[dict[str, Any]] = []
    listed: set[str] = set()
    for row in base:
        item = {k: v for k, v in row.items() if k != "rungs"}
        # Keep the version of this model that is already downloaded.
        for rung in [row["name"], *row.get("rungs", [])]:
            if rung in have and qualifies(have[rung], vram):
                got = have[rung]
                item.update(name=rung, label=got.get("label") or rung, size=got["size"], size_label=_label(got["size"]))
                break
        listed.add(item["name"])
        rows.append(item)
    for model_id, got in have.items():
        if model_id not in listed and qualifies(got, vram) and got.get("fits", True):
            rows.append({"name": model_id, "label": got.get("label") or model_id, "size": got["size"],
                         "size_label": _label(got["size"]), "description": "", "context": 0,
                         "tokens_per_second": 0.0, "intelligence": None})
    for row in rows:
        row["installed"] = row["name"] in have
        row["selected"] = row["name"] in picked if configured() else row["installed"]
    try:
        free = shutil.disk_usage(mag.root).free
    except OSError:
        free = 0
    return {"models": rows, "engine_installed": True, "vram_bytes": vram, "disk_free_bytes": free,
            "configured": configured(), "selected": picked, "installing": status()["state"] == "running"}


# ---------------------------------------------------------------- install

def status() -> dict[str, Any]:
    with _lock:
        return {**_job, "items": [dict(i) for i in _job["items"]], "models": chosen(), "configured": configured()}


def _pull(mag, model_id: str, item: dict[str, Any]) -> None:
    mag.cli("models", "pull", model_id, timeout=300)
    started = time.monotonic()
    while time.monotonic() - started < PULL_TIMEOUT:
        model = mag.cli("models", "show", model_id, timeout=120).get("model") or {}
        acq = model.get("acquisitionState") or {}
        tag = str(acq.get("_tag") or "")
        if tag in {"Installed", "UpdateAvailable", "Updating"}:
            return
        if tag in {"InstallFailed", "Unavailable"}:
            failure = acq.get("failure") or {}
            message = failure.get("message") if isinstance(failure, dict) else failure
            raise RuntimeError(str(message or "The download failed")[:240])
        if tag == "NotInstalled" and time.monotonic() - started > 60:
            raise RuntimeError("The download stopped")
        progress = acq.get("progress") or {}
        total = int(progress.get("totalBytes") or 0)
        with _lock:
            item["status"] = str(progress.get("stage") or tag)
            if total:
                item["progress"] = round(int(progress.get("completedBytes") or 0) / total, 3)
        time.sleep(3)
    raise RuntimeError("The download took too long")


def _run_job(wanted: list[str], uid: int | None) -> None:
    kept = [n for n in chosen() if n in wanted]
    failed = False
    try:
        mag = _magnitude(uid)
        have = _installed(mag)
    except Exception as exc:
        with _lock:
            for item in _job["items"]:
                item.update(state="failed", error=str(exc)[:240])
            _job["state"] = "failed"
        return
    for item in _job["items"]:
        name = item["name"]
        with _lock:
            item["state"] = "downloading"
        try:
            if name not in have:
                _pull(mag, name, item)
            if name not in kept:
                kept.append(name)
            _save([n for n in wanted if n in kept])
            with _lock:
                item.update(state="done", progress=1.0, status="ready")
        except Exception as exc:
            failed = True
            log.warning("deep-thinking download of %s failed: %s", name, exc)
            with _lock:
                item.update(state="failed", error=str(exc)[:240] or exc.__class__.__name__)
    try:
        _installed(mag)
        if kept or not wanted:
            _save([n for n in wanted if n in kept])
    except Exception as exc:
        log.warning("could not save the deep-thinking list: %s", exc)
        failed = True
    with _lock:
        _job["state"] = "failed" if failed else "done"


def install(names: list[str], uid: int | None = None) -> dict[str, Any]:
    """Make ``names`` the DeepThink list, downloading any that are missing."""
    wanted = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
    with _lock:
        if _job["state"] == "running":
            raise FileExistsError("DeepThink models are already downloading")
    data = catalog(uid=uid)
    if not data["engine_installed"]:
        raise LookupError("Magnitude is not installed on this computer")
    offered = {r["name"]: r for r in data["models"]}
    unknown = [n for n in wanted if n not in offered]
    if unknown:
        raise ValueError(f"Not a DeepThink model for this computer: {', '.join(unknown)}")
    need = sum(int(offered[n]["size"]) for n in wanted if not offered[n]["installed"])
    free = int(data["disk_free_bytes"] or 0)
    if need and free and need + 2 * GIB > free:
        raise ValueError(f"These models need {_label(need)}, and only {_label(free)} of disk is free")
    with _lock:
        if _job["state"] == "running":
            raise FileExistsError("DeepThink models are already downloading")
        _job.clear()
        _job.update(state="running", items=[
            {"name": n, "label": offered[n]["label"], "state": "queued", "progress": 0.0, "status": ""} for n in wanted
        ])
    threading.Thread(target=_run_job, args=(wanted, uid), daemon=True, name="deep-thinking-install").start()
    return status()
