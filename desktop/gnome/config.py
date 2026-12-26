"""Shared desktop settings stored under ~/.config/marvinos/."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "marvinos" / "desktop.json"
DEFAULT_BASE_URL = "https://127.0.0.1"
DEFAULT_FILE_API_URL = "unix:///run/marvinos/file-api.sock"
DEFAULT_WHISPER_URL = "http://127.0.0.1:9000"
DEFAULT_SPEECH_URL = "http://127.0.0.1:8000"
DEFAULT_SEARCH_RESULT_LIMIT = 25
# Ext4 has no hard files-per-directory limit (the classic ~65k nlink cap is for
# *subdirectories*, not regular files/symlinks). 10M is a practical soft ceiling
# for one directory of search-result symlinks before readdir/UI become unusable.
ALL_RESULTS_LIMIT = 10_000_000
MAX_EXTRA_OLLAMA_URLS = 5
OLLAMA_ENDPOINTS_NAME = "ollama_endpoints.json"
OLLAMA_GPUS_NAME = "ollama_gpus.json"
OLLAMA_ROLE_KEYS = ("text", "rag", "vision")


def default_ollama_roles() -> dict[str, bool]:
    return {key: True for key in OLLAMA_ROLE_KEYS}


def _coerce_roles(raw: object | None) -> dict[str, bool]:
    roles = default_ollama_roles()
    if not isinstance(raw, dict):
        return roles
    for key in OLLAMA_ROLE_KEYS:
        if key in raw:
            roles[key] = bool(raw.get(key))
    return roles


def default_wake_word() -> str:
    """Hostname snapshot for first-time wake default only (never auto-refresh)."""
    return (socket.gethostname() or "marvin").split(".")[0]


def load() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("api_mode", "native")
    data.setdefault("base_url", DEFAULT_BASE_URL)
    data.setdefault("file_api_url", DEFAULT_FILE_API_URL)
    data.setdefault("whisper_url", DEFAULT_WHISPER_URL)
    data.setdefault("speech_url", DEFAULT_SPEECH_URL)
    try:
        search_limit = int(data.get("search_result_limit") or DEFAULT_SEARCH_RESULT_LIMIT)
    except (TypeError, ValueError):
        search_limit = DEFAULT_SEARCH_RESULT_LIMIT
    data["search_result_limit"] = max(1, min(ALL_RESULTS_LIMIT, search_limit))
    data.setdefault("wake_listen", True)
    # Chat Ask diagnosis (mode/source/context counts and packed context) stays hidden.
    data["chat_show_diagnosis"] = bool(data.get("chat_show_diagnosis", False))
    # Ask and Search stay collapsed until the header gear opens them.
    data["chat_show_ask"] = bool(data.get("chat_show_ask", False))
    # Speak every answer aloud (menu / Speak checkbox). Voice requests always speak.
    data["speak_replies"] = bool(data.get("speak_replies", False))
    # RAG/search working bed. Empty path means the shipped working.mp3.
    data["thinking_sound_path"] = str(data.get("thinking_sound_path") or "").strip()
    try:
        data["thinking_sound_volume"] = max(
            0, min(100, int(data.get("thinking_sound_volume", 75)))
        )
    except (TypeError, ValueError):
        data["thinking_sound_volume"] = 75
    # TTS voice id from the speech service (e.g. "piper:en_US-libritts-high",
    # "espeak:en-us"). Empty means the speech service default.
    data["voice_id"] = str(data.get("voice_id") or "").strip()
    # espeak-ng / Piper rate (espeak -s; Piper length-scale ≈ 175/speed). 80–450.
    try:
        data["voice_speed"] = max(80, min(450, int(data.get("voice_speed") or 175)))
    except (TypeError, ValueError):
        data["voice_speed"] = 175
    # espeak-ng pitch (-p). 0–99. Ignored by Piper.
    try:
        data["voice_pitch"] = max(0, min(99, int(data.get("voice_pitch") or 50)))
    except (TypeError, ValueError):
        data["voice_pitch"] = 50
    # Piper multi-speaker id (0-based). Ignored by espeak / single-speaker models.
    try:
        data["voice_speaker"] = max(0, int(data.get("voice_speaker") or 0))
    except (TypeError, ValueError):
        data["voice_speaker"] = 0
    data.setdefault("wake_aliases", [])
    data.setdefault("wake_train_count", 5)
    # One-time default: read hostname only when wake_word has never been set.
    # After that the saved value is sticky unless the user edits settings.
    # Hostname changes later must NOT rewrite wake_word.
    existing_wake = str(data.get("wake_word") or "").strip()
    first_wake_default = False
    if not existing_wake:
        data["wake_word"] = default_wake_word()
        data["wake_word_defaulted_from_hostname"] = True
        first_wake_default = True
    aliases = data.get("wake_aliases")
    if not isinstance(aliases, list):
        data["wake_aliases"] = []
    else:
        data["wake_aliases"] = [
            str(item).strip()
            for item in aliases
            if isinstance(item, str) and str(item).strip()
        ]
    try:
        count = int(data.get("wake_train_count") or 5)
    except (TypeError, ValueError):
        count = 5
    data["wake_train_count"] = max(3, min(12, count))
    # Local stack is native-only; migrate older desktop.json values.
    data["api_mode"] = "native"
    if first_wake_default:
        try:
            save(data)
        except OSError:
            pass
    return data


def save(data: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    CONFIG_PATH.chmod(0o600)


def indexer_config_dir() -> Path:
    """Shared indexer config dir readable by GNOME apps and systemd services."""
    candidates: list[Path] = []
    env = (os.environ.get("INDEXER_CONFIG_DIR") or "").strip()
    if env:
        candidates.append(Path(env))
    configured = ""
    try:
        configured = str(load().get("indexer_config_dir") or "").strip()
    except Exception:
        configured = ""
    if configured:
        candidates.append(Path(configured))
    # Never under a user's home: the canonical data root is /opt/MarvinOS_Data.
    candidates.append(Path("/opt/MarvinOS_Data/indexer/config"))
    for path in candidates:
        try:
            if path.is_dir():
                return path
        except OSError:
            continue
    fallback = Path("/opt/MarvinOS_Data/indexer/config")
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return fallback


def normalize_ollama_url(url: str) -> str:
    value = (url or "").strip().rstrip("/")
    if not value:
        return ""
    if "://" not in value:
        value = f"http://{value}"
    return value.rstrip("/")


def _coerce_endpoint_name(raw: object | None) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip()[:64]


def load_ollama_endpoints() -> dict:
    """Load local + extra Ollama endpoints with per-role enable flags.

    Roles: text (FS LLM), rag (embeddings), vision (VL).
    Optional ``name`` is a user label shown in Files next to the countdown.
    """
    path = indexer_config_dir() / OLLAMA_ENDPOINTS_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if isinstance(data, list):
        data = {"extra_urls": data}
    if not isinstance(data, dict):
        data = {}

    local_raw = data.get("local") if isinstance(data.get("local"), dict) else {}
    local_roles = _coerce_roles(local_raw)
    local_name = _coerce_endpoint_name(local_raw.get("name"))

    by_url: dict[str, dict] = {}
    ordered: list[str] = []

    def _add(
        url: str,
        roles: dict[str, bool] | None = None,
        *,
        name: str = "",
        mtls: bool | None = None,
        require_attestation: bool | None = None,
    ) -> None:
        value = normalize_ollama_url(url)
        key = value.lower()
        if not value or key in by_url:
            return
        entry = dict(roles or default_ollama_roles())
        label = _coerce_endpoint_name(name)
        if label:
            entry["name"] = label
        # LLMWorker defaults: HTTPS :11443 → mTLS + attestation on.
        if mtls is None:
            mtls = value.startswith("https://") and (
                ":11443" in value or value.rstrip("/").endswith(":11443")
            )
        entry["mtls"] = bool(mtls)
        if require_attestation is None:
            require_attestation = bool(entry["mtls"])
        entry["require_attestation"] = bool(require_attestation)
        by_url[key] = entry
        ordered.append(value)

    endpoints_raw = data.get("endpoints")
    if isinstance(endpoints_raw, list):
        for item in endpoints_raw:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                mtls_v = item.get("mtls")
                att_v = item.get("require_attestation")
                _add(
                    str(item.get("url") or ""),
                    _coerce_roles(item),
                    name=str(item.get("name") or ""),
                    mtls=None if mtls_v is None else bool(mtls_v),
                    require_attestation=None if att_v is None else bool(att_v),
                )

    # Legacy extra_urls / urls — keep order, fill missing role defaults.
    legacy = data.get("extra_urls") or data.get("urls") or []
    if isinstance(legacy, list):
        for item in legacy:
            _add(str(item))

    extras = []
    for url in ordered[:MAX_EXTRA_OLLAMA_URLS]:
        item = {"url": url, **by_url[url.lower()]}
        extras.append(item)
    local = {"url": "local", **local_roles}
    if local_name:
        local["name"] = local_name
    return {
        "local": local,
        "extras": extras,
    }


def load_ollama_extra_urls() -> list[str]:
    return [str(item["url"]) for item in load_ollama_endpoints()["extras"]]


def save_ollama_endpoints(
    extras: list[dict],
    *,
    local_roles: dict[str, bool] | None = None,
    local_name: str | None = None,
) -> Path:
    """Persist external Ollama servers + role toggles for local/extras."""
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in extras:
        if not isinstance(item, dict):
            continue
        value = normalize_ollama_url(str(item.get("url") or ""))
        key = value.lower()
        if not value or key in seen:
            continue
        if not value.startswith("http://") and not value.startswith("https://"):
            raise ValueError(f"Ollama URL must start with http:// or https://: {value}")
        roles = _coerce_roles(item)
        seen.add(key)
        entry = {"url": value, **roles}
        label = _coerce_endpoint_name(item.get("name"))
        if label:
            entry["name"] = label
        if "mtls" in item:
            entry["mtls"] = bool(item.get("mtls"))
        else:
            entry["mtls"] = value.startswith("https://") and ":11443" in value
        if "require_attestation" in item:
            entry["require_attestation"] = bool(item.get("require_attestation"))
        else:
            entry["require_attestation"] = bool(entry["mtls"])
        cleaned.append(entry)
        if len(cleaned) >= MAX_EXTRA_OLLAMA_URLS:
            break

    local = _coerce_roles(local_roles)
    label = _coerce_endpoint_name(local_name)
    if label:
        local["name"] = label
    config_dir = indexer_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / OLLAMA_ENDPOINTS_NAME
    payload = {
        "local": local,
        "extra_urls": [item["url"] for item in cleaned],
        "endpoints": cleaned,
        "insecure": False,
        "note": (
            "Supplemental Ollama servers. Free workers pull the next job. "
            "Per-endpoint flags: text (FS LLM), rag (embeddings), vision (VL). "
            "Optional name is a display label in Files. HTTPS is verified by default."
        ),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o660)
    except OSError:
        pass
    return path


def save_ollama_extra_urls(urls: list[str]) -> Path:
    """Compat: save URLs with all roles enabled (preserves prior local roles)."""
    existing = load_ollama_endpoints()
    local_roles = {
        key: bool(existing["local"].get(key, True)) for key in OLLAMA_ROLE_KEYS
    }
    prior = {str(item["url"]).lower(): item for item in existing["extras"]}
    extras = []
    for url in urls:
        value = normalize_ollama_url(str(url))
        if not value:
            continue
        prev = prior.get(value.lower()) or {}
        entry = {"url": value, **_coerce_roles(prev)}
        name = _coerce_endpoint_name(prev.get("name"))
        if name:
            entry["name"] = name
        extras.append(entry)
    local_name = str(existing["local"].get("name") or "")
    return save_ollama_endpoints(
        extras, local_roles=local_roles, local_name=local_name
    )


def ollama_endpoint_display_names() -> dict[str, str]:
    """Map normalized Ollama URL → user display name (empty if unset)."""
    data = load_ollama_endpoints()
    out: dict[str, str] = {}
    local_name = _coerce_endpoint_name(data.get("local", {}).get("name"))
    local_url = normalize_ollama_url("http://127.0.0.1:11434")
    if local_name:
        out[local_url.lower()] = local_name
        out[local_url] = local_name
    for item in data.get("extras") or []:
        if not isinstance(item, dict):
            continue
        url = normalize_ollama_url(str(item.get("url") or ""))
        name = _coerce_endpoint_name(item.get("name"))
        if url and name:
            out[url.lower()] = name
            out[url] = name
    return out


def detect_nvidia_gpus() -> list[dict]:
    """Return installed NVIDIA GPUs via nvidia-smi (empty if none / unavailable)."""
    import subprocess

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
    except (OSError, subprocess.SubprocessError):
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


def load_ollama_gpus() -> dict:
    """Load local multi-GPU worker preferences (merged with live nvidia-smi)."""
    path = indexer_config_dir() / OLLAMA_GPUS_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    # UUID-only merge: never inherit prefs from a vacated PCI slot index.
    saved = {
        str(item.get("uuid") or ""): item
        for item in (data.get("gpus") or [])
        if isinstance(item, dict) and item.get("uuid")
    }
    hardware = detect_nvidia_gpus()
    gpus: list[dict] = []
    for ord_i, hw in enumerate(hardware):
        prev = saved.get(hw["uuid"]) or {}
        enabled = bool(prev["enabled"]) if "enabled" in prev else True
        mem = int(hw.get("memory_mib") or 0)
        if any(k in prev for k in ("text", "rag", "vision")):
            roles = _coerce_roles(prev)
        elif ord_i == 0:
            roles = {
                "text": True,
                "rag": len(hardware) < 2,
                "vision": True,
            }
        else:
            roles = (
                {"text": False, "rag": True, "vision": False}
                if mem < 6000
                else default_ollama_roles()
            )
        gpus.append(
            {
                "index": int(hw["index"]),
                "uuid": hw["uuid"],
                "name": hw["name"],
                "memory_mib": mem,
                "enabled": enabled,
                **roles,
                "label": _coerce_endpoint_name(prev.get("label")),
                "port": prev.get("port"),
                "primary": bool(prev.get("primary")),
            }
        )
    return {"gpus": gpus}


def save_ollama_gpus(gpus: list[dict]) -> Path:
    """Persist GPU enable/role selections (apply-ollama-gpus.sh assigns ports)."""
    cleaned: list[dict] = []
    for item in gpus:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        entry = {
            "index": idx,
            "uuid": str(item.get("uuid") or ""),
            "name": str(item.get("name") or f"GPU {idx}"),
            "memory_mib": int(item.get("memory_mib") or 0),
            "enabled": bool(item.get("enabled", True)),
            **_coerce_roles(item),
            "label": _coerce_endpoint_name(item.get("label")),
        }
        cleaned.append(entry)
    cleaned.sort(key=lambda row: int(row["index"]))
    config_dir = indexer_config_dir()
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / OLLAMA_GPUS_NAME
    payload = {
        "gpus": cleaned,
        "note": (
            "Local NVIDIA GPUs for MarvinOS Ollama workers. "
            "Save in Files Connection prefs, then apply-ollama-gpus assigns ports."
        ),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o660)
    except OSError:
        pass
    return path
