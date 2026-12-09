#!/usr/bin/env python3
"""Local Whisper ASR compatible with the previous docker webservice /asr API."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np
from fastapi import FastAPI, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

app = FastAPI(title="MarvinOS Whisper", version="0.1.2")
_model = None
_effective = {"device": None, "compute": None, "note": ""}

# Best-first preference per device. The configured value is tried first, then these.
_COMPUTE_PREFERENCE = {
    "cuda": ["int8_float16", "int8", "float16", "int8_float32", "float32"],
    "cpu": ["int8", "int8_float32", "float32"],
}


def _resolve_compute(device: str, requested: str) -> tuple[str, str]:
    """Pick a compute type the device supports (e.g. Pascal P100 only offers float32).

    ctranslate2 reports what each GPU architecture can run efficiently; asking for
    an unsupported type (int8 on a P100) makes the model refuse to load.
    """
    try:
        import ctranslate2

        supported = set(ctranslate2.get_supported_compute_types(device))
    except Exception:  # noqa: BLE001
        return requested, ""
    if requested in supported:
        return requested, ""
    for cand in _COMPUTE_PREFERENCE.get(device, ["float32"]):
        if cand in supported:
            return cand, f"'{requested}' unsupported on this {device}; using '{cand}'"
    return "default", f"'{requested}' unsupported on this {device}; using backend default"


def _preload_cuda_libs() -> None:
    """Make the venv's CUDA 12 cuBLAS/cuDNN wheels visible to ctranslate2.

    glibc reads LD_LIBRARY_PATH only at process start, so load the libraries by
    absolute path (RTLD_GLOBAL) before ctranslate2 asks for libcublas.so.12 by name.
    """
    import ctypes
    import glob
    import site

    roots = [Path(p) / "nvidia" for p in site.getsitepackages()]
    try:
        roots.append(Path(site.getusersitepackages()) / "nvidia")
    except Exception:  # noqa: BLE001
        pass
    for sub in ("cuda_nvrtc", "cublas", "cudnn"):
        for root in roots:
            for so in sorted(glob.glob(str(root / sub / "lib" / "*.so*"))):
                try:
                    ctypes.CDLL(so, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass  # dependents resolve on demand via $ORIGIN rpath


def _load_model():
    global _model
    if _model is not None:
        return _model
    if os.environ.get("MARVINOS_WHISPER_DEVICE", "cpu") == "cuda":
        _preload_cuda_libs()
    from faster_whisper import WhisperModel

    model_name = os.environ.get("MARVINOS_WHISPER_MODEL", "small")
    model_path = os.environ.get("MARVINOS_WHISPER_MODEL_PATH", "").strip()
    device = os.environ.get("MARVINOS_WHISPER_DEVICE", "cpu")
    requested = os.environ.get("MARVINOS_WHISPER_COMPUTE", "int8")
    target = model_path if model_path and Path(model_path).exists() else model_name

    compute, note = _resolve_compute(device, requested)
    try:
        _model = WhisperModel(target, device=device, compute_type=compute)
    except Exception as exc:  # noqa: BLE001
        if device == "cuda":
            # CUDA runtime/driver problem: stay available on CPU rather than failing every request.
            print(f"whisper CUDA load failed ({exc}); falling back to CPU", flush=True)
            device = "cpu"
            compute, _ = _resolve_compute("cpu", "int8")
            note = f"CUDA unavailable ({exc}); running on CPU"
            _model = WhisperModel(target, device=device, compute_type=compute)
        else:
            raise
    _effective.update({"device": device, "compute": compute, "note": note})
    if note:
        print(f"whisper: {note}", flush=True)
    return _model


def _ffmpeg_to_pcm16_mono(src: Path, dst: Path, rate: int = 16000) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for Whisper ASR")
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-ac",
            "1",
            "-ar",
            str(rate),
            "-f",
            "wav",
            str(dst),
        ],
        check=True,
    )


def _wav_to_float32(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wf:
        if wf.getsampwidth() != 2:
            raise RuntimeError(f"expected 16-bit PCM, got width={wf.getsampwidth()}")
        frames = wf.readframes(wf.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


@app.on_event("startup")
def _warmup() -> None:
    # Load weights at boot so the first wake-word ASR isn't a multi-second stall.
    try:
        _load_model()
    except Exception as exc:  # noqa: BLE001
        print(f"whisper warmup failed: {exc}", flush=True)


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "model": os.environ.get("MARVINOS_WHISPER_MODEL", "small"),
        "device": _effective["device"] or os.environ.get("MARVINOS_WHISPER_DEVICE", "cpu"),
        "compute": _effective["compute"] or os.environ.get("MARVINOS_WHISPER_COMPUTE", "int8"),
        "note": _effective["note"],
        "loaded": _model is not None,
    }


@app.post("/asr")
async def asr(
    audio_file: UploadFile = File(...),
    task: str = Query("transcribe"),
    language: str | None = Query(None),
    output: str = Query("json"),
    encode: str = Query("true"),
    task_form: str | None = Form(None),
    language_form: str | None = Form(None),
    output_form: str | None = Form(None),
):
    del encode
    task = (task_form or task or "transcribe").strip() or "transcribe"
    language = (language_form or language or None)
    output = (output_form or output or "json").strip() or "json"

    model = _load_model()
    suffix = Path(audio_file.filename or "audio.wav").suffix or ".wav"
    with tempfile.TemporaryDirectory(prefix="marvinos-asr-") as tmp:
        raw_path = Path(tmp) / f"in{suffix}"
        wav_path = Path(tmp) / "in16k.wav"
        raw_path.write_bytes(await audio_file.read())
        try:
            _ffmpeg_to_pcm16_mono(raw_path, wav_path)
            audio = _wav_to_float32(wav_path)
        except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
            return JSONResponse({"detail": f"audio decode failed: {exc}"}, status_code=400)

        segments, info = model.transcribe(
            audio,
            task=task,
            language=language or None,
        )
        segs = []
        texts = []
        for i, seg in enumerate(segments, start=1):
            text = (seg.text or "").strip()
            texts.append(text)
            segs.append(
                {
                    "id": i,
                    "start": float(seg.start or 0),
                    "end": float(seg.end or 0),
                    "text": f" {text}" if text else "",
                }
            )
        full = " ".join(t for t in texts if t).strip()
        if output.lower() in {"txt", "text", "plain"}:
            return PlainTextResponse(full)
        return JSONResponse(
            {
                "language": getattr(info, "language", language or "en"),
                "text": f" {full}" if full else "",
                "segments": segs,
            }
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
