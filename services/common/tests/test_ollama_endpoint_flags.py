"""Round-trip mtls / require_attestation on ollama_endpoints.json."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DESKTOP = ROOT / "desktop" / "gnome"
if str(DESKTOP) not in sys.path:
    sys.path.insert(0, str(DESKTOP))

import config as desktop_config  # noqa: E402


def test_endpoint_mtls_attestation_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_config, "indexer_config_dir", lambda: tmp_path)

    extras = [
        {
            "url": "https://192.168.5.31:11443",
            "text": True,
            "rag": True,
            "vision": False,
            "mtls": True,
            "require_attestation": True,
        },
        {
            "url": "http://10.0.0.2:11434",
            "text": True,
            "rag": False,
            "vision": False,
            "mtls": False,
            "require_attestation": False,
        },
    ]
    path = desktop_config.save_ollama_endpoints(extras, local_roles={"text": True, "rag": True, "vision": True})
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["endpoints"][0]["mtls"] is True
    assert raw["endpoints"][0]["require_attestation"] is True
    assert raw["endpoints"][1]["mtls"] is False
    assert raw["endpoints"][1]["require_attestation"] is False

    loaded = desktop_config.load_ollama_endpoints()
    by_url = {e["url"]: e for e in loaded["extras"]}
    assert by_url["https://192.168.5.31:11443"]["mtls"] is True
    assert by_url["https://192.168.5.31:11443"]["require_attestation"] is True
    assert by_url["http://10.0.0.2:11434"]["mtls"] is False
    assert by_url["http://10.0.0.2:11434"]["require_attestation"] is False


def test_https_11443_defaults_mtls_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(desktop_config, "indexer_config_dir", lambda: tmp_path)
    path = tmp_path / desktop_config.OLLAMA_ENDPOINTS_NAME
    path.write_text(
        json.dumps({"endpoints": [{"url": "https://worker.example:11443"}]}),
        encoding="utf-8",
    )
    loaded = desktop_config.load_ollama_endpoints()
    ex = loaded["extras"][0]
    assert ex["mtls"] is True
    assert ex["require_attestation"] is True
