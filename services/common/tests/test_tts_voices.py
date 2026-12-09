import importlib.util
import json
from pathlib import Path

import pytest

TTS_PATH = Path(__file__).resolve().parents[3] / "native" / "tts" / "server.py"


@pytest.fixture
def tts(tmp_path, monkeypatch):
    voices = tmp_path / "voices"
    voices.mkdir()
    (voices / "en_US-test-medium.onnx").write_bytes(b"x")
    (voices / "en_US-test-medium.onnx.json").write_text(
        json.dumps(
            {
                "language": {"name_english": "English (US)"},
                "quality": "medium",
                "num_speakers": 1,
            }
        ),
        encoding="utf-8",
    )
    (voices / "en_GB-other-low.onnx").write_bytes(b"x")
    (voices / "en_US-libritts_r-medium.onnx").write_bytes(b"x")
    (voices / "en_US-libritts_r-medium.onnx.json").write_text(
        json.dumps(
            {
                "language": {"name_english": "English (US)"},
                "num_speakers": 904,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MARVINOS_VOICES_DIR", str(voices))
    monkeypatch.setenv("MARVINOS_PIPER_MODEL", str(voices / "en_US-test-medium.onnx"))
    monkeypatch.delenv("MARVINOS_TTS_ESPEAK_ONLY", raising=False)
    spec = importlib.util.spec_from_file_location("tts_server_under_test", TTS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_list_voices_includes_espeak_variants_and_piper(tts, monkeypatch):
    monkeypatch.setattr(tts, "_piper_bin", lambda: "/usr/bin/piper")
    monkeypatch.setattr(tts, "_espeak_bin", lambda: "/usr/bin/espeak-ng")
    monkeypatch.setattr(
        tts,
        "_installed_espeak_voice_codes",
        lambda: {"en-us", "en-gb", "en-gb-scotland", "en-gb-x-rp", "en-gb-x-gbclan", "en-us-nyc", "en-029"},
    )
    voices = {v["id"]: v for v in tts.list_voices()}
    assert "espeak" in voices
    assert "espeak:en-us" in voices
    assert "espeak:en-gb" in voices
    assert voices["espeak:en-us"]["engine"] == "espeak"
    assert voices["espeak:en-us"]["supports_pitch"] is True
    assert voices["piper:en_US-test-medium"]["engine"] == "piper"
    assert "English (US)" in voices["piper:en_US-test-medium"]["label"]
    assert voices["piper:en_US-libritts_r-medium"]["num_speakers"] == 904
    assert voices["piper:en_US-test-medium"]["available"] is True


def test_piper_model_resolution(tts):
    assert tts._piper_model_for("piper:en_GB-other-low").name == "en_GB-other-low.onnx"
    assert tts._piper_model_for("piper:missing") is None
    assert tts._piper_model_for("piper:../etc/passwd") is None
    assert tts._piper_model_for("piper:") is None
    assert tts._piper_model_for("espeak") is None
    assert tts._piper_model_for("espeak:en-us") is None
    # Legacy names fall back to the configured default Piper model.
    assert tts._piper_model_for("alloy").name == "en_US-test-medium.onnx"
    assert tts._piper_model_for("").name == "en_US-test-medium.onnx"


def test_unknown_piper_voice_is_rejected_before_synthesis(tts):
    with pytest.raises(ValueError):
        tts.synthesize_bytes("hello", voice="piper:missing")


def test_default_voice_prefers_piper_when_binary_present(tts, monkeypatch):
    monkeypatch.setattr(tts, "_piper_bin", lambda: "/usr/bin/piper")
    assert tts.default_voice_id() == "piper:en_US-test-medium"
    monkeypatch.setattr(tts, "_piper_bin", lambda: None)
    assert tts.default_voice_id() == "espeak"


def test_voices_endpoint_reports_unavailable_piper(tts, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(tts, "_piper_bin", lambda: None)
    monkeypatch.setattr(tts, "_espeak_bin", lambda: "/usr/bin/espeak-ng")
    monkeypatch.setattr(tts, "_installed_espeak_voice_codes", lambda: {"en-us", "en-gb"})
    body = TestClient(tts.app).get("/v1/voices").json()
    assert body["default"] == "espeak"
    piper = [v for v in body["voices"] if v["engine"] == "piper"]
    assert piper and all(v["available"] is False for v in piper)


def test_espeak_only_mode_for_thin_clients(tts, monkeypatch):
    monkeypatch.setenv("MARVINOS_TTS_ESPEAK_ONLY", "1")
    monkeypatch.setattr(tts, "_piper_bin", lambda: "/usr/bin/piper")
    monkeypatch.setattr(tts, "_espeak_bin", lambda: "/usr/bin/espeak-ng")
    monkeypatch.setattr(tts, "_installed_espeak_voice_codes", lambda: {"en-us"})
    ids = [v["id"] for v in tts.list_voices()]
    assert ids[0] == "espeak"
    assert all(not i.startswith("piper:") for i in ids)
    assert tts.default_voice_id() == "espeak"
    assert tts._piper_model_for("alloy") is None
    assert tts._piper_model_for("piper:en_US-test-medium") is None
    # A voice picked elsewhere (e.g. a provider's Piper voice) still speaks, via espeak-ng.
    monkeypatch.setattr(
        tts,
        "_espeak_to_wav",
        lambda text, path, **kwargs: path.write_bytes(b"RIFFwav"),
    )
    data, mime = tts.synthesize_bytes(
        "hello", prefer_mp3=False, voice="piper:en_US-test-medium"
    )
    assert (data, mime) == (b"RIFFwav", "audio/wav")


def test_speech_request_passes_espeak_options(tts, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(tts, "_piper_bin", lambda: None)
    monkeypatch.setattr(tts, "_espeak_bin", lambda: "/usr/bin/espeak-ng")
    seen = {}

    def fake_espeak(text, path, **kwargs):
        seen.update(kwargs)
        path.write_bytes(b"RIFFfakewavxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")

    monkeypatch.setattr(tts, "_espeak_to_wav", fake_espeak)
    monkeypatch.setattr(tts, "_wav_to_mp3", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("skip")))
    client = TestClient(tts.app)
    r = client.post(
        "/v1/audio/speech",
        json={
            "input": "hello there",
            "voice": "espeak:en-us",
            "speed": 200,
            "pitch": 60,
            "amplitude": 120,
            "response_format": "wav",
        },
    )
    assert r.status_code == 200
    assert seen.get("voice") == "en-us"
    assert seen.get("speed") == 200
    assert seen.get("pitch") == 60
    assert seen.get("amplitude") == 120
