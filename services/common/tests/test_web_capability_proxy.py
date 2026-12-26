"""Remote Web Console speech and model calls stay behind PAM."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from fastapi.testclient import TestClient

_WEB_DIR = Path(__file__).resolve().parents[2] / "web_ui"
_WEB_MAIN = _WEB_DIR / "main.py"
_PAM = _WEB_DIR / "pam_auth.py"
_COMMON = Path(__file__).resolve().parents[1]
if str(_COMMON) not in sys.path:
    sys.path.insert(0, str(_COMMON))


def _load_web():
    if "pam_auth" not in sys.modules:
        pam_spec = importlib.util.spec_from_file_location("pam_auth", _PAM)
        assert pam_spec and pam_spec.loader
        pam = importlib.util.module_from_spec(pam_spec)
        sys.modules["pam_auth"] = pam
        pam_spec.loader.exec_module(pam)
    spec = importlib.util.spec_from_file_location("marvinos_web_ui_main", _WEB_MAIN)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["marvinos_web_ui_main"] = module
    spec.loader.exec_module(module)
    return module


def test_unauthenticated_capability_proxy_is_rejected():
    web = sys.modules.get("marvinos_web_ui_main") or _load_web()
    client = TestClient(web.app)
    assert client.get("/api/file-api/llm/health").status_code == 401
    assert client.get("/api/file-api/whisper/health").status_code == 401
    assert client.get("/api/file-api/sanitize/health").status_code == 401
    assert client.get("/api/file-api/web/health").status_code == 401
    assert client.get("/api/file-api/tts/v1/voices").status_code == 401
    assert client.get("/api/whisper/health").status_code == 401
    assert client.get("/api/tts/v1/voices").status_code == 401
