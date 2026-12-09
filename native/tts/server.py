#!/usr/bin/env python3
"""Minimal OpenAI-compatible TTS on localhost (espeak-ng + optional Piper voices).

POST /v1/audio/speech
{"model":"tts-1","input":"...","voice":"piper:en_US-libritts_r-medium"} -> audio/mpeg (or wav)
GET  /v1/voices -> installed voices (espeak variants + every Piper model in the voices dir)

Voice ids:
  - ``piper:<name>``     a Piper model ``<voices dir>/<name>.onnx`` (needs the piper binary)
  - ``espeak``           default espeak-ng voice
  - ``espeak:<code>``    named espeak-ng voice (e.g. ``espeak:en-us``, ``espeak:en-gb``)
  - ``alloy`` / ``default`` / empty  legacy names -> MARVINOS_PIPER_MODEL if set, else espeak

Optional request fields (espeak + light Piper mapping):
  - ``speed``      speaking rate (espeak ``-s``, default 175; Piper length-scale ≈ 175/speed)
  - ``pitch``      espeak ``-p`` (0–99, default 50); ignored by Piper
  - ``amplitude``  espeak ``-a`` (0–200, default 100); ignored by Piper
  - ``speaker``    Piper multi-speaker id (0-based); ignored by espeak
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

app = FastAPI(title="MarvinOS TTS", version="0.3.0")

ESPEAK_VOICE_ID = "espeak"
ESPEAK_PREFIX = "espeak:"
LEGACY_VOICE_NAMES = frozenset({"", "alloy", "default"})
PIPER_PREFIX = "piper:"

# Curated English espeak-ng voices shown in the UI when installed.
_ESPEAK_CURATED: tuple[tuple[str, str], ...] = (
    (ESPEAK_VOICE_ID, "espeak-ng — default (robotic)"),
    ("espeak:en-us", "espeak — American English"),
    ("espeak:en-gb", "espeak — British English"),
    ("espeak:en-gb-scotland", "espeak — Scottish English"),
    ("espeak:en-gb-x-rp", "espeak — Received Pronunciation"),
    ("espeak:en-gb-x-gbclan", "espeak — Lancaster English"),
    ("espeak:en-us-nyc", "espeak — New York English"),
    ("espeak:en-029", "espeak — Caribbean English"),
)

_DEFAULT_SPEED = 175
_DEFAULT_PITCH = 50
_DEFAULT_AMPLITUDE = 100


class SpeechRequest(BaseModel):
    model: str = "tts-1"
    input: str = Field(..., min_length=1)
    voice: str = "alloy"
    response_format: str | None = "mp3"
    speed: int | None = None
    pitch: int | None = None
    amplitude: int | None = None
    speaker: int | None = None


def voices_dir() -> Path:
    explicit = os.environ.get("MARVINOS_VOICES_DIR", "").strip()
    if explicit:
        return Path(explicit)
    model = os.environ.get("MARVINOS_PIPER_MODEL", "").strip()
    if model:
        return Path(model).parent
    return Path("/opt/MarvinOS_Data/openedai-speech")


def espeak_only() -> bool:
    """Thin clients run espeak-ng only (no Piper models, no extra RAM)."""
    return os.environ.get("MARVINOS_TTS_ESPEAK_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def _espeak_bin() -> str | None:
    return shutil.which("espeak-ng") or shutil.which("espeak")


def _piper_bin() -> str | None:
    found = shutil.which("piper")
    if found:
        return found
    # The venv's console script sits beside the interpreter (not always on PATH).
    sibling = Path(sys.executable).parent / "piper"
    return str(sibling) if sibling.is_file() else None


def _default_piper_model() -> Path | None:
    model = os.environ.get("MARVINOS_PIPER_MODEL", "").strip()
    if model and Path(model).is_file():
        return Path(model)
    return None


def _clamp_int(value: int | None, lo: int, hi: int, default: int) -> int:
    if value is None:
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _installed_espeak_voice_codes() -> set[str]:
    """Voice codes reported by ``espeak-ng --voices`` (lowercased)."""
    espeak = _espeak_bin()
    if not espeak:
        return set()
    try:
        raw = subprocess.check_output(
            [espeak, "--voices"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    codes: set[str] = set()
    for line in raw.splitlines():
        # Pty Language Age/Gender VoiceName File …
        parts = line.split()
        if len(parts) < 2 or parts[0] in {"Pty", "Pty."}:
            continue
        lang = parts[1].strip().lower()
        if lang and lang != "language":
            codes.add(lang)
    return codes


def _espeak_voice_arg(voice: str) -> str | None:
    """Return espeak ``-v`` value, or None when this is not an espeak voice id."""
    name = (voice or "").strip()
    if name == ESPEAK_VOICE_ID or name in LEGACY_VOICE_NAMES:
        # Legacy empty/alloy with no Piper → default espeak voice.
        return "en"
    if name.startswith(ESPEAK_PREFIX):
        code = name[len(ESPEAK_PREFIX) :].strip()
        if not code or "/" in code or code.startswith("."):
            return None
        return code
    return None


def _piper_model_for(voice: str) -> Path | None:
    """Resolve a voice id to a Piper model file, or None (espeak / unknown)."""
    name = (voice or "").strip()
    if espeak_only():
        return None
    if name.startswith(ESPEAK_PREFIX) or name == ESPEAK_VOICE_ID:
        return None
    if name.startswith(PIPER_PREFIX):
        stem = name[len(PIPER_PREFIX) :]
        if not stem or "/" in stem or stem.startswith("."):
            return None
        path = voices_dir() / f"{stem}.onnx"
        return path if path.is_file() else None
    if name in LEGACY_VOICE_NAMES:
        return _default_piper_model()
    return None


def _piper_meta(model: Path) -> dict:
    sidecar = model.with_name(model.name + ".json")
    try:
        return json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.is_file() else {}
    except (OSError, ValueError):
        return {}


def list_voices() -> list[dict]:
    """Installed voices: curated espeak-ng variants + every ``*.onnx`` Piper model."""
    espeak_ok = bool(_espeak_bin())
    installed = _installed_espeak_voice_codes() if espeak_ok else set()
    voices: list[dict] = []
    for voice_id, label in _ESPEAK_CURATED:
        if voice_id == ESPEAK_VOICE_ID:
            available = espeak_ok
        else:
            code = voice_id[len(ESPEAK_PREFIX) :]
            available = espeak_ok and (code.lower() in installed or not installed)
        voices.append(
            {
                "id": voice_id,
                "label": label,
                "engine": "espeak",
                "available": available,
                "supports_rate": True,
                "supports_pitch": True,
                "num_speakers": 1,
            }
        )

    base = voices_dir()
    if espeak_only() or not base.is_dir():
        return voices
    piper_ok = bool(_piper_bin())
    for model in sorted(base.glob("*.onnx")):
        meta = _piper_meta(model)
        language = (meta.get("language") or {}).get("name_english") or ""
        quality = str(meta.get("quality") or "").strip()
        # Infer quality from stem when sidecar omits it (…-high / …-medium / …-low).
        if not quality:
            m = re.search(r"-(high|medium|low)$", model.stem)
            if m:
                quality = m.group(1)
        try:
            num_speakers = int(meta.get("num_speakers") or 1)
        except (TypeError, ValueError):
            num_speakers = 1
        label = model.stem
        extras = [part for part in (language, quality) if part]
        if num_speakers > 1:
            extras.append(f"{num_speakers} speakers")
        if extras:
            label += " — " + ", ".join(extras)
        voices.append(
            {
                "id": f"{PIPER_PREFIX}{model.stem}",
                "label": label,
                "engine": "piper",
                "available": piper_ok,
                "supports_rate": True,
                "supports_pitch": False,
                "num_speakers": max(1, num_speakers),
            }
        )
    return voices


def default_voice_id() -> str:
    if espeak_only():
        return ESPEAK_VOICE_ID
    model = _default_piper_model()
    if model is not None and _piper_bin():
        return f"{PIPER_PREFIX}{model.stem}"
    return ESPEAK_VOICE_ID


def _espeak_to_wav(
    text: str,
    wav_path: Path,
    *,
    voice: str = "en",
    speed: int = _DEFAULT_SPEED,
    pitch: int = _DEFAULT_PITCH,
    amplitude: int = _DEFAULT_AMPLITUDE,
) -> None:
    espeak = _espeak_bin()
    if not espeak:
        raise RuntimeError("espeak-ng is not installed")
    # Prefer stdin so leading "-" in answers is never parsed as a flag.
    cmd = [
        espeak,
        "-w",
        str(wav_path),
        "-v",
        voice or "en",
        "-s",
        str(_clamp_int(speed, 80, 450, _DEFAULT_SPEED)),
        "-p",
        str(_clamp_int(pitch, 0, 99, _DEFAULT_PITCH)),
        "-a",
        str(_clamp_int(amplitude, 0, 200, _DEFAULT_AMPLITUDE)),
        "--stdin",
    ]
    proc = subprocess.run(
        cmd,
        input=(text or "").encode("utf-8"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if proc.returncode != 0 or not wav_path.is_file() or wav_path.stat().st_size < 44:
        raise RuntimeError(f"espeak failed rc={proc.returncode}")


def _piper_to_wav(
    text: str,
    wav_path: Path,
    model: Path,
    *,
    speed: int = _DEFAULT_SPEED,
    speaker: int | None = None,
) -> None:
    piper = _piper_bin()
    if not piper:
        raise RuntimeError("piper binary not found")
    # Higher espeak speed → shorter Piper length-scale.
    rate = _clamp_int(speed, 80, 450, _DEFAULT_SPEED)
    length_scale = max(0.5, min(2.0, _DEFAULT_SPEED / float(rate)))
    cmd = [
        piper,
        "--model",
        str(model),
        "--output_file",
        str(wav_path),
        "--length-scale",
        f"{length_scale:.3f}",
    ]
    if speaker is not None:
        cmd.extend(["--speaker", str(max(0, int(speaker)))])
    subprocess.run(
        cmd,
        input=text.encode("utf-8"),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wav_to_mp3(wav_path: Path, mp3_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is not installed")
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(wav_path),
            "-codec:a",
            "libmp3lame",
            "-qscale:a",
            "4",
            str(mp3_path),
        ],
        check=True,
    )


def synthesize_bytes(
    text: str,
    prefer_mp3: bool = True,
    voice: str = "alloy",
    *,
    speed: int | None = None,
    pitch: int | None = None,
    amplitude: int | None = None,
    speaker: int | None = None,
) -> tuple[bytes, str]:
    text = (text or "").strip()
    if not text:
        raise ValueError("empty input")
    if len(text) > 5000:
        text = text[:5000]

    requested = (voice or "").strip()
    speed_i = _clamp_int(speed, 80, 450, _DEFAULT_SPEED)
    pitch_i = _clamp_int(pitch, 0, 99, _DEFAULT_PITCH)
    amp_i = _clamp_int(amplitude, 0, 200, _DEFAULT_AMPLITUDE)

    # Unknown piper:… on a full host → 404; thin/espeak-only falls through to espeak.
    if (
        requested.startswith(PIPER_PREFIX)
        and not espeak_only()
        and _piper_model_for(requested) is None
    ):
        raise ValueError(f"voice '{requested}' is not installed")
    if requested.startswith(ESPEAK_PREFIX) and _espeak_voice_arg(requested) is None:
        raise ValueError(f"voice '{requested}' is not a valid espeak voice")

    model = _piper_model_for(requested)
    with tempfile.TemporaryDirectory(prefix="marvinos-tts-") as tmp:
        wav_path = Path(tmp) / "out.wav"
        used_piper = False
        if model is not None and _piper_bin():
            try:
                _piper_to_wav(
                    text,
                    wav_path,
                    model,
                    speed=speed_i,
                    speaker=speaker,
                )
                used_piper = True
            except (OSError, subprocess.CalledProcessError, RuntimeError):
                used_piper = False
        if not used_piper:
            espeak_v = _espeak_voice_arg(requested) or "en"
            _espeak_to_wav(
                text,
                wav_path,
                voice=espeak_v,
                speed=speed_i,
                pitch=pitch_i,
                amplitude=amp_i,
            )

        if prefer_mp3 and shutil.which("ffmpeg"):
            mp3_path = Path(tmp) / "out.mp3"
            try:
                _wav_to_mp3(wav_path, mp3_path)
                return mp3_path.read_bytes(), "audio/mpeg"
            except (OSError, subprocess.CalledProcessError, RuntimeError):
                pass
        return wav_path.read_bytes(), "audio/wav"


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "espeak": bool(_espeak_bin()),
        "piper": bool(_piper_bin()),
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "piper_model": os.environ.get("MARVINOS_PIPER_MODEL") or None,
        "voices_dir": str(voices_dir()),
        "espeak_only": espeak_only(),
    }


@app.get("/v1/voices")
def voices() -> dict:
    return {"voices": list_voices(), "default": default_voice_id()}


@app.post("/v1/audio/speech")
def speech(req: SpeechRequest) -> Response:
    prefer_mp3 = (req.response_format or "mp3").lower() in {"mp3", "mpeg", "audio/mpeg"}
    try:
        audio, ctype = synthesize_bytes(
            req.input,
            prefer_mp3=prefer_mp3,
            voice=req.voice,
            speed=req.speed,
            pitch=req.pitch,
            amplitude=req.amplitude,
            speaker=req.speaker,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return Response(content=audio, media_type=ctype)


def main() -> None:
    parser = argparse.ArgumentParser(description="MarvinOS localhost TTS")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
