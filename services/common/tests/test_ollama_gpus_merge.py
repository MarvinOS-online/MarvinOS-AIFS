"""GPU prefs merge must be UUID-only (slot index must not revive removed cards)."""

from __future__ import annotations

import json
from pathlib import Path


def _merge_like_apply(existing_gpus: list[dict], hardware: list[dict]) -> list[dict]:
    """Mirror apply-ollama-gpus.sh ensure_gpus_config merge rules."""
    by_uuid = {
        str(item["uuid"]): item
        for item in existing_gpus
        if isinstance(item, dict) and item.get("uuid")
    }
    out: list[dict] = []
    for ord_i, hw in enumerate(hardware):
        prev = by_uuid.get(hw["uuid"]) or {}
        enabled = bool(prev["enabled"]) if "enabled" in prev else True
        mem = int(hw.get("memory_mib") or 0)
        if any(k in prev for k in ("text", "rag", "vision")):
            text = bool(prev.get("text", True))
            rag = bool(prev.get("rag", True))
            vision = bool(prev.get("vision", True))
        elif ord_i == 0:
            text, rag, vision = True, len(hardware) < 2, True
        else:
            if mem < 6000:
                text, rag, vision = False, True, False
            else:
                text, rag, vision = True, True, True
        out.append(
            {
                "index": int(hw["index"]),
                "uuid": hw["uuid"],
                "name": hw["name"],
                "memory_mib": mem,
                "enabled": enabled,
                "text": text,
                "rag": rag,
                "vision": vision,
            }
        )
    return out


def test_card_swap_at_same_index_drops_old_uuid_and_roles():
    existing = [
        {
            "index": 0,
            "uuid": "GPU-1080",
            "name": "NVIDIA GeForce GTX 1080",
            "memory_mib": 8192,
            "enabled": True,
            "text": False,
            "rag": True,
            "vision": False,
        },
        {
            "index": 1,
            "uuid": "GPU-970",
            "name": "NVIDIA GeForce GTX 970",
            "memory_mib": 4096,
            "enabled": True,
            "text": False,
            "rag": True,
            "vision": False,
        },
    ]
    hardware = [
        {
            "index": 0,
            "uuid": "GPU-1080",
            "name": "NVIDIA GeForce GTX 1080",
            "memory_mib": 8192,
        },
        {
            "index": 1,
            "uuid": "GPU-3090",
            "name": "NVIDIA GeForce RTX 3090",
            "memory_mib": 24576,
        },
    ]
    merged = _merge_like_apply(existing, hardware)
    assert [g["uuid"] for g in merged] == ["GPU-1080", "GPU-3090"]
    assert "970" not in merged[1]["name"]
    # New 3090 must not inherit 970 RAG-only roles.
    assert merged[1]["text"] is True
    assert merged[1]["rag"] is True
    assert merged[1]["vision"] is True
    # Surviving 1080 keeps saved roles.
    assert merged[0]["text"] is False
    assert merged[0]["rag"] is True
