"""Ollama model roles stored in /etc/marvinos/system.env."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

SYSTEM_ENV = Path(os.environ.get("MARVINOS_SYSTEM_ENV", "/etc/marvinos/system.env"))
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$")

ROLE_SPECS: dict[str, dict[str, str]] = {
    "chat": {
        "env": "ANSWER_MODEL",
        "label": "Chat",
        "default": "qwen2.5:7b",
        "rebuild": "",
    },
    "summary": {
        "env": "SUMMARY_MODEL",
        "label": "Indexing summary",
        "default": "qwen2.5:1.5b",
        "rebuild": "",
    },
    "ranking": {
        "env": "RANKING_MODEL",
        "label": "Search ranking",
        "default": "qwen2.5:1.5b",
        "rebuild": "",
    },
    "rag": {
        "env": "EMBEDDING_MODEL",
        "label": "RAG",
        "default": "qwen3-embedding:0.6b",
        "rebuild": "rag",
    },
    "vision": {
        "env": "VISION_MODEL",
        "label": "Vision",
        "default": "qwen3-vl:4b",
        "rebuild": "vision",
    },
}

RAG_REBUILD_WARNING = (
    "Replacing the RAG model makes the current embeddings incompatible. "
    "Every file on this system and across the fleet will have to be reindexed. "
    "That can take anywhere from hours to days. Are you sure you want to do this?"
)
VISION_REBUILD_WARNING = (
    "Replacing the vision model means every photo on this system and across the fleet "
    "will have to be described again. That can take anywhere from hours to days. "
    "Are you sure you want to do this?"
)


def normalize_model_name(name: str) -> str:
    value = str(name or "").strip()
    if not MODEL_NAME_RE.fullmatch(value):
        raise ValueError("Model name is not valid")
    return value


def role_spec(role: str) -> dict[str, str]:
    spec = ROLE_SPECS.get(str(role or "").strip())
    if spec is None:
        raise ValueError("Unknown model role")
    return spec


def rebuild_warning(role: str) -> str:
    kind = role_spec(role).get("rebuild") or ""
    if kind == "rag":
        return RAG_REBUILD_WARNING
    if kind == "vision":
        return VISION_REBUILD_WARNING
    return ""


def _read_env_map(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def current_role_models(path: Path | None = None) -> dict[str, str]:
    env_path = path or SYSTEM_ENV
    stored = _read_env_map(env_path)
    out: dict[str, str] = {}
    for role, spec in ROLE_SPECS.items():
        env_key = spec["env"]
        out[role] = (
            os.environ.get(env_key)
            or stored.get(env_key)
            or spec["default"]
        ).strip()
    return out


def write_role_model(role: str, model: str, path: Path | None = None) -> str:
    spec = role_spec(role)
    name = normalize_model_name(model)
    env_path = path or SYSTEM_ENV
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    key = spec["env"]
    replaced = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and stripped.split("=", 1)[0].strip() == key:
            out.append(f"{key}={name}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={name}")
    tmp = env_path.with_suffix(env_path.suffix + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    tmp.replace(env_path)
    os.environ[key] = name
    return name


def public_roles() -> list[dict[str, Any]]:
    current = current_role_models()
    rows = []
    for role, spec in ROLE_SPECS.items():
        rows.append(
            {
                "id": role,
                "label": spec["label"],
                "model": current[role],
                "rebuild": spec["rebuild"],
                "warning": rebuild_warning(role),
            }
        )
    return rows
