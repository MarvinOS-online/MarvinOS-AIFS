"""Local speaker voice prints for MarvinOS Whisper.

WeSpeaker ResNet34-LM turns a 16 kHz utterance into a 256-d embedding.
Enrolled prints stay on this host. Matching uses cosine similarity.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import numpy as np

MODEL_NAME = "wespeaker-resnet34-LM.onnx"
MODEL_URL = (
    "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM/"
    "resolve/main/voxceleb_resnet34_LM.onnx"
)
MODEL_SHA256 = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
MODEL_MIN_BYTES = 20_000_000
SAMPLE_RATE = 16000
# Same-speaker scores on this host's microphone landed near 0.55.
# A second enrolled print of the same voice measured 0.555 against the first.
MATCH_THRESHOLD = 0.48
MATCH_MARGIN = 0.04
MIN_SAMPLES = int(0.7 * SAMPLE_RATE)

_NAME_LEAD = re.compile(
    r"^(?:(?:hi|hey|hello|okay|ok|well)[,.]?\s+)*"
    r"(?:(?:my name is|i am|i'm|im|this is|it's|its|call me|the name is)\s+)",
    re.IGNORECASE,
)
_NAME_OK = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,40}$")
_NOT_A_NAME = {
    "no", "yes", "yeah", "yep", "nope", "what", "who", "why", "how",
    "hello", "hi", "hey", "okay", "ok", "thanks", "thank", "please",
    "marvin", "blackbox", "nobody", "someone", "unknown", "nothing",
}

_lock = threading.Lock()
_session = None
_session_error = ""


def data_root() -> Path:
    return Path(os.environ.get("MARVINOS_DATA_ROOT", "/opt/MarvinOS_Data"))


def model_path() -> Path:
    override = os.environ.get("MARVINOS_SPEAKER_MODEL", "").strip()
    if override:
        return Path(override)
    return data_root() / "models" / "speaker" / MODEL_NAME


def store_dir() -> Path:
    override = os.environ.get("MARVINOS_SPEAKER_STORE", "").strip()
    if override:
        return Path(override)
    return Path("/var/lib/marvinos/speakers")


def store_path() -> Path:
    return store_dir() / "people.json"


def model_ready() -> bool:
    path = model_path()
    try:
        return path.is_file() and path.stat().st_size >= MODEL_MIN_BYTES
    except OSError:
        return False


def _hz_to_mel(hz: np.ndarray | float) -> np.ndarray | float:
    return 1127.0 * np.log(1.0 + np.asarray(hz) / 700.0)


def _mel_filterbank(n_fft: int, n_mels: int, sample_rate: int) -> np.ndarray:
    low_mel = float(_hz_to_mel(20.0))
    high_mel = float(_hz_to_mel(sample_rate / 2.0))
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = 700.0 * (np.exp(mel_points / 1127.0) - 1.0)
    bins = np.floor((n_fft + 1) * hz_points / sample_rate).astype(int)
    filters = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for mel in range(n_mels):
        left, center, right = bins[mel], bins[mel + 1], bins[mel + 2]
        if center == left:
            center += 1
        if right == center:
            right += 1
        for bin_idx in range(left, center):
            if 0 <= bin_idx < filters.shape[1] and center != left:
                filters[mel, bin_idx] = (bin_idx - left) / (center - left)
        for bin_idx in range(center, right):
            if 0 <= bin_idx < filters.shape[1] and right != center:
                filters[mel, bin_idx] = (right - bin_idx) / (right - center)
    return filters


_MEL = _mel_filterbank(512, 80, SAMPLE_RATE)
_HAMMING = np.hamming(400).astype(np.float32)


def fbank(samples: np.ndarray) -> np.ndarray:
    """80-bin log-mel fbank with utterance mean subtraction, shape [T, 80]."""
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    if wav.size < 400:
        wav = np.pad(wav, (0, 400 - wav.size))
    # Match torchaudio/kaldi inference: int16-scale samples, no dither.
    if float(np.max(np.abs(wav))) <= 1.5:
        wav = wav * 32768.0
    emphasized = np.empty_like(wav)
    emphasized[0] = wav[0]
    emphasized[1:] = wav[1:] - 0.97 * wav[:-1]
    frame_count = 1 + (emphasized.size - 400) // 160
    if frame_count < 1:
        frame_count = 1
    feats = np.empty((frame_count, 80), dtype=np.float32)
    for index in range(frame_count):
        start = index * 160
        frame = emphasized[start : start + 400]
        if frame.size < 400:
            frame = np.pad(frame, (0, 400 - frame.size))
        frame = frame - frame.mean()
        frame = frame * _HAMMING
        spectrum = np.fft.rfft(frame, n=512)
        power = (spectrum.real ** 2 + spectrum.imag ** 2).astype(np.float32)
        mel = np.maximum(_MEL @ power, 1.0e-10)
        feats[index] = np.log(mel)
    feats -= feats.mean(axis=0, keepdims=True)
    return feats


def _load_session():
    global _session, _session_error
    if _session is not None:
        return _session
    if not model_ready():
        _session_error = "speaker model is not installed"
        return None
    try:
        import onnxruntime as ort

        _session = ort.InferenceSession(str(model_path()), providers=["CPUExecutionProvider"])
        _session_error = ""
    except Exception as exc:  # noqa: BLE001
        _session = None
        _session_error = str(exc)
    return _session


def embed_samples(samples: np.ndarray) -> np.ndarray | None:
    session = _load_session()
    if session is None:
        return None
    wav = np.asarray(samples, dtype=np.float32).reshape(-1)
    if wav.size < MIN_SAMPLES:
        return None
    feats = fbank(wav)[None, :, :]
    outputs = session.run(None, {session.get_inputs()[0].name: feats})
    vec = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if not math.isfinite(norm) or norm <= 0:
        return None
    return vec / norm


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


def parse_spoken_name(text: str) -> str:
    raw = re.sub(r"\s+", " ", (text or "").strip(" \t\r\n,.;:!?\"'"))
    if not raw:
        return ""
    cleaned = _NAME_LEAD.sub("", raw).strip(" \t\r\n,.;:!?\"'")
    cleaned = re.sub(r"\b(?:please|thanks|thank you)\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n,.;:!?\"'")
    if not cleaned or not _NAME_OK.match(cleaned):
        return ""
    words = cleaned.split()
    if not words or len(words) > 3:
        return ""
    if any(word.casefold() in _NOT_A_NAME for word in words):
        return ""
    return " ".join(word[:1].upper() + word[1:] for word in words)


def _empty_store() -> dict[str, Any]:
    return {"people": []}


def load_people() -> list[dict[str, Any]]:
    path = store_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    people = data.get("people") if isinstance(data, dict) else None
    if not isinstance(people, list):
        return []
    out = []
    for item in people:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        embedding = item.get("embedding")
        if not name or not isinstance(embedding, list) or len(embedding) != 256:
            continue
        out.append(item)
    return out


def save_people(people: list[dict[str, Any]]) -> None:
    directory = store_dir()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = store_path()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"people": people}, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    os.chmod(path, 0o600)


def public_people() -> list[dict[str, str]]:
    return [{"id": str(item.get("id") or ""), "name": str(item.get("name") or "")} for item in load_people()]


def identify_samples(samples: np.ndarray) -> dict[str, Any]:
    if not model_ready() or _load_session() is None:
        return {"ready": False, "known": False, "name": "", "score": 0.0, "reason": _session_error or "speaker model unavailable"}
    embedding = embed_samples(samples)
    if embedding is None:
        return {"ready": True, "known": False, "name": "", "score": 0.0, "reason": "utterance too short"}
    best_name = ""
    best_id = ""
    best = -1.0
    second = -1.0
    people = load_people()
    for person in people:
        score = cosine(embedding, np.asarray(person["embedding"], dtype=np.float32))
        if score > best:
            second = best
            best = score
            best_name = str(person.get("name") or "")
            best_id = str(person.get("id") or "")
        elif score > second:
            second = score
    # A runner-up only blocks the match when that other print is itself a plausible hit.
    rival = second >= MATCH_THRESHOLD
    known = bool(best_name) and best >= MATCH_THRESHOLD and (not rival or (best - second) >= MATCH_MARGIN)
    if known:
        _remember(best_id, embedding)
    return {
        "ready": True,
        "known": known,
        "name": best_name if known else "",
        "speaker_id": best_id if known else "",
        "score": round(float(best if best >= 0 else 0.0), 4),
        "reason": "" if known else "unknown voice",
    }


def _remember(speaker_id: str, embedding: np.ndarray) -> None:
    with _lock:
        people = load_people()
        changed = False
        for person in people:
            if str(person.get("id") or "") != speaker_id:
                continue
            previous = np.asarray(person.get("embedding"), dtype=np.float32)
            count = max(1, int(person.get("samples") or 1))
            mixed = previous * count + embedding
            norm = float(np.linalg.norm(mixed))
            if norm > 0:
                person["embedding"] = (mixed / norm).astype(float).tolist()
                person["samples"] = count + 1
                person["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                changed = True
            break
        if changed:
            save_people(people)


def enroll_samples(name: str, samples: np.ndarray, extra: np.ndarray | None = None) -> dict[str, Any]:
    clean = parse_spoken_name(name)
    if not clean:
        raise ValueError("A spoken name is required.")
    embedding = embed_samples(samples)
    if extra is not None:
        other = embed_samples(extra)
        if embedding is None:
            embedding = other
        elif other is not None:
            mixed = embedding + other
            norm = float(np.linalg.norm(mixed))
            embedding = mixed / norm if norm > 0 else embedding
    if embedding is None:
        raise ValueError("That recording was too short to make a voice print.")
    with _lock:
        people = load_people()
        existing = None
        for person in people:
            if str(person.get("name") or "").casefold() == clean.casefold():
                existing = person
                break
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if existing is None:
            person = {
                "id": uuid.uuid4().hex,
                "name": clean,
                "embedding": embedding.astype(float).tolist(),
                "samples": 1,
                "created_at": now,
                "updated_at": now,
            }
            people.append(person)
        else:
            previous = np.asarray(existing.get("embedding"), dtype=np.float32)
            count = max(1, int(existing.get("samples") or 1))
            mixed = previous * count + embedding
            norm = float(np.linalg.norm(mixed))
            existing["embedding"] = ((mixed / norm) if norm > 0 else embedding).astype(float).tolist()
            existing["samples"] = count + 1
            existing["updated_at"] = now
            existing["name"] = str(existing.get("name") or clean)
            person = existing
        save_people(people)
    return {"id": str(person.get("id") or ""), "name": str(person.get("name") or clean), "samples": int(person.get("samples") or 1)}


def status() -> dict[str, Any]:
    ready = model_ready() and _load_session() is not None
    return {
        "ready": ready,
        "model": str(model_path()),
        "people": public_people(),
        "error": "" if ready else (_session_error or "speaker model is not installed"),
    }
