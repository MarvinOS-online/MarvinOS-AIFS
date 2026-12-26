"""Speaker name parsing and voice-print matching helpers."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "native" / "whisper"))

import speaker_id  # noqa: E402


def test_parse_spoken_name_accepts_introductions():
    assert speaker_id.parse_spoken_name("My name is alex") == "Alex"
    assert speaker_id.parse_spoken_name("I'm Sam Lee") == "Sam Lee"
    assert speaker_id.parse_spoken_name("Jordan") == "Jordan"


def test_parse_spoken_name_rejects_questions_and_long_replies():
    assert speaker_id.parse_spoken_name("Where is the tax folder?") == ""
    assert speaker_id.parse_spoken_name("I would like you to call me later today please") == ""
    assert speaker_id.parse_spoken_name("") == ""
    assert speaker_id.parse_spoken_name("No") == ""
    assert speaker_id.parse_spoken_name("yes") == ""


def test_fbank_shape_and_mean_norm():
    samples = np.zeros(16000, dtype=np.float32)
    samples[1000:4000] = 0.2
    feats = speaker_id.fbank(samples)
    assert feats.ndim == 2
    assert feats.shape[1] == 80
    assert feats.shape[0] > 50
    assert abs(float(feats.mean())) < 1e-4


def test_enroll_and_identify_roundtrip(tmp_path, monkeypatch):
    model = Path("/tmp/marvinos-speaker/wespeaker.onnx")
    if not model.is_file():
        model = speaker_id.model_path()
    if not model.is_file():
        return
    monkeypatch.setenv("MARVINOS_SPEAKER_MODEL", str(model))
    monkeypatch.setenv("MARVINOS_SPEAKER_STORE", str(tmp_path))
    speaker_id._session = None

    rng = np.random.default_rng(0)
    # A voiced tone is not a person, but the same clip must match itself.
    t = np.arange(24000, dtype=np.float32) / 16000.0
    voice = (0.2 * np.sin(2 * np.pi * 180 * t) + 0.05 * rng.normal(size=t.shape)).astype(np.float32)
    saved = speaker_id.enroll_samples("Alex", voice)
    assert saved["name"] == "Alex"
    hit = speaker_id.identify_samples(voice)
    assert hit["ready"] is True
    assert hit["known"] is True
    assert hit["name"] == "Alex"
    people = speaker_id.public_people()
    assert people == [{"id": saved["id"], "name": "Alex"}]
    stored = (tmp_path / "people.json").read_text(encoding="utf-8")
    assert "embedding" in stored
