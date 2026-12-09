"""Low-energy wake keyword spotting + rolling microphone buffer.

Architecture
------------
1. ``MicRingBuffer`` continuously captures 16 kHz mono PCM into a 10 s ring.
2. ``KeywordSpotter`` slides a short window over that ring and scores it against
   on-disk wake templates (numpy FFT features — no Whisper).
3. On a hit, callers snapshot the full ring and send *that* WAV to Whisper once
   so a command spoken right after the keyword is still captured.

Volume gating is intentionally not implemented here (future work).
"""

from __future__ import annotations

import json
import math
import os
import re
import struct
import shutil
import subprocess
import threading
import time
import wave
from collections.abc import Sequence
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
RING_SECONDS = 10.0
SPOT_WINDOW_SECONDS = 1.35
SPOT_HOP_SECONDS = 0.18
# Cosine similarity on log-filterbank features. Slightly permissive so a
# speaker's own enrolled samples still match day-to-day mic variance.
# Calibrated on mean-centered features: enrolled-word matches score ~0.82-1.0 in
# ambient-noise sliding windows, other words <= ~0.73, room noise <= ~0.5.
DEFAULT_THRESHOLD = 0.78


def wake_templates_dir() -> Path:
    return Path.home() / ".config" / "marvinos" / "wake_templates"


def slugify_keyword(keyword: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", (keyword or "").strip().lower())
    return text.strip("-") or "wake"


# --------------------------------------------------------------------------------------
# Acoustic echo cancellation (PipeWire WebRTC canceller)
#
# A microphone near speakers hears whatever the speakers play. The canceller subtracts
# a known copy of the playback from the mic signal (and suppresses steady noise such as
# mains hum). It only works if the audio actually flows THROUGH the canceller's sink, so
# while voice listening is on, the canceller's sink becomes the default output and
# forwards to the real output device. Everything is undone on stop.
# --------------------------------------------------------------------------------------

EC_SOURCE = "marvinos_ec_source"
EC_SINK = "marvinos_ec_sink"
EC_AEC_ARGS = (
    "analog_gain_control=0 digital_gain_control=0 noise_suppression=1 "
    "high_pass_filter=1 voice_detection=0"
)
_EC_STATE = Path.home() / ".config" / "marvinos" / "echo_cancel_state.json"


def _pactl(*args: str, timeout: float = 5.0) -> str:
    try:
        return subprocess.run(
            ["pactl", *args], capture_output=True, text=True, timeout=timeout, check=False
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def echo_cancel_source() -> str | None:
    """Name of the echo-cancelled mic source if the canceller is loaded."""
    for line in _pactl("list", "short", "sources").splitlines():
        parts = line.split("\t")
        if len(parts) > 1 and parts[1] == EC_SOURCE:
            return EC_SOURCE
    return None


def echo_cancel_active() -> bool:
    """True while the canceller is loaded. It follows the real output, so the default stays put."""
    return echo_cancel_source() is not None


def _read_ec_state() -> dict:
    try:
        return json.loads(_EC_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _real_defaults() -> tuple[str, str]:
    """The real output and microphone currently selected in the desktop (never our virtual devices)."""
    sink = _pactl("get-default-sink").strip()
    src = _pactl("get-default-source").strip()
    state = _read_ec_state()
    if not sink or sink == EC_SINK:
        sink = str(state.get("sink") or "")  # left over from an older build: use what we recorded
    if not src or src == EC_SOURCE or src.endswith(".monitor"):
        src = str(state.get("source") or "")
    return sink, src


def _unload_echo_cancel() -> None:
    for line in _pactl("list", "short", "modules").splitlines():
        if "module-echo-cancel" in line and EC_SOURCE in line:
            _pactl("unload-module", line.split("\t", 1)[0])


def echo_cancel_routing_changed() -> bool:
    """True when the desktop's output or mic no longer matches the canceller's routing."""
    if echo_cancel_source() is None:
        return False
    sink, src = _real_defaults()
    if not sink or not src:
        return False
    state = _read_ec_state()
    return (sink, src) != (state.get("sink"), state.get("source"))


def echo_cancel_start() -> bool:
    """Load the canceller for the desktop's current output and mic. Idempotent.

    The default output is left alone: the canceller forwards to it, and only our own
    playback is routed through the canceller (see ``echo_playback_args``).
    """
    if not shutil.which("pactl"):
        return False
    sink, src = _real_defaults()
    if not sink or not src:
        return False
    if echo_cancel_source() is not None and not echo_cancel_routing_changed():
        return True
    _unload_echo_cancel()  # stale routing (e.g. the output was switched): rebuild it
    module = _pactl(
        "load-module", "module-echo-cancel", "use_master_format=1", "aec_method=webrtc",
        f'aec_args="{EC_AEC_ARGS}"', f"source_name={EC_SOURCE}", f"sink_name={EC_SINK}",
        f"source_master={src}", f"sink_master={sink}",
    ).strip()
    if not module.isdigit():
        return False
    for _ in range(30):  # wait up to ~3 s for the virtual devices to appear
        if echo_cancel_source():
            break
        time.sleep(0.1)
    else:
        _unload_echo_cancel()
        return False
    if _pactl("get-default-sink").strip() == EC_SINK:
        _pactl("set-default-sink", sink)  # repair a default left pointing at the canceller
    try:
        _EC_STATE.parent.mkdir(parents=True, exist_ok=True)
        _EC_STATE.write_text(json.dumps({"sink": sink, "source": src}) + "\n", encoding="utf-8")
    except OSError:
        pass
    return True


def echo_cancel_stop() -> None:
    """Unload the canceller. The desktop's default output is never changed by it."""
    if _pactl("get-default-sink").strip() == EC_SINK:
        prev = str(_read_ec_state().get("sink") or "")
        if prev:
            _pactl("set-default-sink", prev)
    _unload_echo_cancel()
    try:
        _EC_STATE.unlink()
    except OSError:
        pass


def echo_playback_args() -> list[str]:
    """mpv arguments that send our own speech through the canceller (empty when it is off)."""
    if echo_cancel_source() is None:
        return []
    return [f"--audio-device=pulse/{EC_SINK}"]


def write_wav_s16(path: str | Path, samples: Sequence[int] | np.ndarray, rate: int = SAMPLE_RATE) -> None:
    arr = np.asarray(samples, dtype=np.int16)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(arr.tobytes())


def read_wav_s16(path: str | Path) -> tuple[int, np.ndarray]:
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if width != 2:
        raise ValueError("expected s16 wav")
    values = np.frombuffer(frames, dtype="<i2")
    if channels > 1:
        values = values.reshape(-1, channels)[:, 0].copy()
    if rate != SAMPLE_RATE and values.size:
        # Nearest-neighbor resample is enough for template matching.
        duration = values.size / float(rate)
        target = max(1, int(round(duration * SAMPLE_RATE)))
        idx = (np.linspace(0, values.size - 1, target)).astype(np.int64)
        values = values[idx]
        rate = SAMPLE_RATE
    return rate, values.astype(np.int16, copy=False)


def _pcm_feature(samples: np.ndarray, *, n_fft: int = 512, hop: int = 160, bands: int = 24) -> np.ndarray:
    """Compact log-power filterbank vector for template comparison."""
    if samples.size < n_fft:
        padded = np.zeros(n_fft, dtype=np.float32)
        padded[: samples.size] = samples.astype(np.float32)
        samples_f = padded
    else:
        samples_f = samples.astype(np.float32)
    # Pre-emphasis + normalize.
    samples_f = samples_f - float(np.mean(samples_f))
    peak = float(np.max(np.abs(samples_f))) + 1e-6
    samples_f = samples_f / peak
    window = np.hanning(n_fft).astype(np.float32)
    frames = []
    for start in range(0, max(1, samples_f.size - n_fft + 1), hop):
        chunk = samples_f[start : start + n_fft] * window
        spec = np.fft.rfft(chunk)
        power = (spec.real * spec.real + spec.imag * spec.imag).astype(np.float32)
        frames.append(power)
    if not frames:
        return np.zeros(bands, dtype=np.float32)
    power = np.mean(np.stack(frames, axis=0), axis=0)
    # Uniform mel-ish bands over usable speech range.
    freqs = np.linspace(0.0, SAMPLE_RATE / 2.0, power.size)
    # Speech band only: mains hum (50/60/120 Hz) and rumble must not shape the match.
    edges = np.linspace(250.0, 6000.0, bands + 1)
    out = np.zeros(bands, dtype=np.float32)
    for index in range(bands):
        mask = (freqs >= edges[index]) & (freqs < edges[index + 1])
        if not np.any(mask):
            continue
        out[index] = float(np.log1p(np.mean(power[mask]) * 1e3))
    # Remove the common level/tilt shared by all sounds. Without this the vectors are
    # all-positive and any two spectra score ~0.85+ (room noise matched the wake word).
    out = out - float(np.mean(out))
    norm = float(np.linalg.norm(out)) + 1e-9
    return out / norm


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    if a.size == 0 or b.size == 0 or a.size != b.size:
        return 0.0
    return float(np.dot(a, b) / ((np.linalg.norm(a) + 1e-9) * (np.linalg.norm(b) + 1e-9)))


class MicRingBuffer:
    """Continuous mic capture into a fixed-duration PCM ring (default 10 s)."""

    def __init__(self, seconds: float = RING_SECONDS, rate: int = SAMPLE_RATE):
        self.rate = int(rate)
        self.capacity = max(self.rate, int(round(float(seconds) * self.rate)))
        self._buf = np.zeros(self.capacity, dtype=np.int16)
        self._write = 0
        self._filled = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self.error: str | None = None

    @property
    def seconds(self) -> float:
        return self.capacity / float(self.rate)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self.error = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="mic-ring")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        # Raw s16le mono stream — no per-chunk Whisper, just PCM into the ring.
        cmd = [
            "pw-record",
            "--raw",
            "--rate",
            str(self.rate),
            "--channels",
            "1",
            "--format",
            "s16",
            "-",
        ]
        while not self._stop.is_set():
            target = echo_cancel_source()
            if target and "--target" not in cmd:
                cmd[1:1] = ["--target", target]  # pw-record --target <src> --raw ...
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                self.error = str(exc)
                time.sleep(1.0)
                continue
            self._proc = proc
            assert proc.stdout is not None
            got_audio = False
            carry = b""
            try:
                while not self._stop.is_set():
                    chunk = proc.stdout.read(self.rate * 2 // 5)  # ~200 ms
                    if not chunk:
                        break
                    got_audio = True
                    if self.error is not None:
                        self.error = None
                    if carry:
                        chunk = carry + chunk
                        carry = b""
                    if len(chunk) < 2:
                        carry = chunk
                        continue
                    if len(chunk) % 2:
                        carry = chunk[-1:]
                        chunk = chunk[:-1]
                    samples = np.frombuffer(chunk, dtype="<i2")
                    self._push(samples)
            finally:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.8)
                    except Exception:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                if not self._stop.is_set() and not got_audio and proc.returncode not in (0, None):
                    err_text = ""
                    if proc.stderr is not None:
                        try:
                            err_text = proc.stderr.read(512).decode("utf-8", errors="replace").strip()
                        except OSError:
                            err_text = ""
                    first_line = err_text.splitlines()[0].strip() if err_text else ""
                    self.error = first_line or f"pw-record exited with status {proc.returncode}"
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if self._proc is proc:
                    self._proc = None
            if self._stop.is_set():
                break
            time.sleep(0.35)

    def _push(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        with self._lock:
            data = samples.astype(np.int16, copy=False)
            n = int(data.size)
            if n >= self.capacity:
                self._buf[:] = data[-self.capacity :]
                self._write = 0
                self._filled = self.capacity
                return
            first = min(n, self.capacity - self._write)
            self._buf[self._write : self._write + first] = data[:first]
            second = n - first
            if second:
                self._buf[0:second] = data[first:]
            self._write = (self._write + n) % self.capacity
            self._filled = min(self.capacity, self._filled + n)

    def snapshot(self, seconds: float | None = None) -> np.ndarray:
        """Return the most recent ``seconds`` of audio (or the full ring)."""
        want = self.capacity if seconds is None else max(1, int(round(float(seconds) * self.rate)))
        with self._lock:
            filled = self._filled
            if filled <= 0:
                return np.zeros(0, dtype=np.int16)
            take = min(want, filled)
            end = self._write
            start = (end - take) % self.capacity
            if start < end:
                return self._buf[start:end].copy()
            return np.concatenate((self._buf[start:], self._buf[:end])).copy()

    def write_snapshot_wav(self, path: str | Path, seconds: float | None = None) -> int:
        samples = self.snapshot(seconds)
        write_wav_s16(path, samples, rate=self.rate)
        return int(samples.size)


GATE_FRAME_SECONDS = 0.03
GATE_RATIO = 2.5          # frame must exceed the room noise floor by this factor
GATE_ABS_MIN = 90.0       # ...and this absolute (pre-emphasized) rms
GATE_MIN_FRAMES = 5       # ~150 ms of such frames in the probed tail
GATE_TAIL_SECONDS = 1.8


def _frame_levels(samples: np.ndarray) -> np.ndarray:
    """Per-frame rms of pre-emphasized audio (pre-emphasis suppresses low-frequency hum)."""
    x = samples.astype(np.float32)
    if x.size < 2:
        return np.zeros(0, dtype=np.float32)
    x = x[1:] - 0.97 * x[:-1]
    frame = int(GATE_FRAME_SECONDS * SAMPLE_RATE)
    n = x.size // frame
    if n < 1:
        return np.zeros(0, dtype=np.float32)
    fr = x[: n * frame].reshape(n, frame)
    return np.sqrt(np.mean(fr * fr, axis=1))


def speech_gate_open(samples: np.ndarray) -> bool:
    """True when the newest audio has speech-like energy bursts above the noise floor."""
    levels = _frame_levels(samples)
    if levels.size < 20:
        return False
    floor = float(np.percentile(levels, 25))
    tail = levels[-int(GATE_TAIL_SECONDS / GATE_FRAME_SECONDS):]
    threshold = max(GATE_RATIO * floor, GATE_ABS_MIN)
    return int(np.sum(tail >= threshold)) >= GATE_MIN_FRAMES


SEG_MIN_SECONDS = 0.25
SEG_MAX_SECONDS = 1.8


def active_segment(samples: np.ndarray, floor: float | None = None) -> np.ndarray:
    """The loudest contiguous speech-like run in ``samples`` (noise floor excluded).

    Matching the whole window averages room noise into the spectrum, and that noise
    scores ~0.95 against any template. Matching only the burst itself avoids that.
    Returns an empty array if nothing stands out from the noise floor.
    """
    x = samples.astype(np.float32)
    levels = _frame_levels(x)
    if levels.size < 3:
        return np.zeros(0, dtype=np.float32)
    if floor is None:
        floor = float(np.percentile(levels, 25))
    active = np.flatnonzero(levels >= max(GATE_RATIO * floor, GATE_ABS_MIN))
    if active.size == 0:
        return np.zeros(0, dtype=np.float32)
    runs: list[tuple[int, int]] = []
    start = prev = int(active[0])
    for idx in active[1:]:
        idx = int(idx)
        if idx - prev > 4:  # bridge short gaps (stops/plosives inside a word)
            runs.append((start, prev))
            start = idx
        prev = idx
    runs.append((start, prev))
    lo, hi = max(runs, key=lambda r: r[1] - r[0])
    frame = int(GATE_FRAME_SECONDS * SAMPLE_RATE)
    lo = max(0, lo - 2)
    hi = min(levels.size - 1, hi + 2)
    return x[lo * frame : (hi + 1) * frame + 1]


def _template_feature(samples: np.ndarray) -> np.ndarray:
    seg = active_segment(samples)
    if seg.size < int(SEG_MIN_SECONDS * SAMPLE_RATE):
        seg = samples.astype(np.float32)  # e.g. a clip that is nothing but the word
    return _pcm_feature(seg)


# Echo cancel + noise suppression (WebRTC AEC) scale the mic down: live speech through
# the canceller peaks near 90 where the raw webcam peaks near 900, so the raw absolute
# minimum silently blocked every wake word once the canceller was on.
GATE_ABS_MIN_ECHO_CANCELLED = 25.0


def gate_abs_min(echo_cancelled: bool) -> float:
    return GATE_ABS_MIN_ECHO_CANCELLED if echo_cancelled else GATE_ABS_MIN


def completed_burst(
    samples: np.ndarray,
    *,
    quiet_after: float = 0.45,
    max_seconds: float = 6.0,
    abs_min: float = GATE_ABS_MIN,
) -> tuple[np.ndarray, float] | None:
    """Latest *finished* speech-like burst in ``samples`` and how long ago it ended.

    A burst is audio that stands out from this room's own noise floor (steady hum and
    fan noise never do). It is finished once ``quiet_after`` seconds of quiet follow it.
    Returns ``(audio_with_padding, seconds_since_it_ended)`` or ``None``.
    """
    levels = _frame_levels(samples)
    if levels.size < 20:
        return None
    floor = float(np.percentile(levels, 20))
    active = np.flatnonzero(levels >= max(GATE_RATIO * floor, abs_min))
    if active.size == 0:
        return None
    runs: list[tuple[int, int]] = []
    start = prev = int(active[0])
    for idx in active[1:]:
        idx = int(idx)
        if idx - prev > 8:  # pauses up to ~0.24 s stay inside one utterance
            runs.append((start, prev))
            start = idx
        prev = idx
    runs.append((start, prev))
    lo, hi = runs[-1]
    end_age = (levels.size - 1 - hi) * GATE_FRAME_SECONDS
    if end_age < quiet_after:
        return None  # still talking
    if (hi - lo + 1) * GATE_FRAME_SECONDS < SEG_MIN_SECONDS:
        return None  # click or pop, not speech
    frame = int(GATE_FRAME_SECONDS * SAMPLE_RATE)
    seg = samples[max(0, lo - 6) * frame : min(levels.size, hi + 7) * frame + 1]
    cap = int(max_seconds * SAMPLE_RATE)
    if seg.size > cap:
        seg = seg[-cap:]
    return seg, float(end_age)


class KeywordSpotter:
    """Template-matching keyword spotter over a live ``MicRingBuffer``."""

    def __init__(self, threshold: float = DEFAULT_THRESHOLD):
        self.threshold = float(threshold)
        self._templates: list[tuple[str, np.ndarray]] = []
        self._keywords: list[str] = []
        self._lock = threading.Lock()

    @property
    def template_count(self) -> int:
        with self._lock:
            return len(self._templates)

    def set_keywords(self, keywords: Sequence[str]) -> None:
        cleaned = []
        seen: set[str] = set()
        for raw in keywords:
            text = re.sub(r"\s+", " ", str(raw or "").strip())
            if not text:
                continue
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(text)
        with self._lock:
            self._keywords = cleaned
        self.reload_templates()

    def reload_templates(self) -> int:
        loaded: list[tuple[str, np.ndarray]] = []
        root = wake_templates_dir()
        with self._lock:
            keywords = list(self._keywords)
        for keyword in keywords:
            folder = root / slugify_keyword(keyword)
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.wav")):
                try:
                    _rate, samples = read_wav_s16(path)
                except (OSError, wave.Error, ValueError):
                    continue
                if samples.size < SAMPLE_RATE // 5:
                    continue
                loaded.append((keyword, _template_feature(samples.astype(np.float32))))
        with self._lock:
            self._templates = loaded
            return len(loaded)

    def save_template(self, keyword: str, samples: Sequence[int] | np.ndarray) -> Path:
        arr = np.asarray(samples, dtype=np.int16)
        if arr.size < SAMPLE_RATE // 5:
            raise ValueError("template audio too short")
        folder = wake_templates_dir() / slugify_keyword(keyword)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{int(time.time())}-{os.getpid()}.wav"
        # Keep ~1.4 s centered on loudest region when longer.
        if arr.size > int(SPOT_WINDOW_SECONDS * SAMPLE_RATE * 1.6):
            window = int(SPOT_WINDOW_SECONDS * SAMPLE_RATE)
            energy = np.convolve(arr.astype(np.float32) ** 2, np.ones(window), mode="valid")
            start = int(np.argmax(energy))
            arr = arr[start : start + window]
        write_wav_s16(path, arr)
        # Cap per-keyword samples so successful wakes cannot fill the disk.
        keep = 12
        wavs = sorted(folder.glob("*.wav"), key=lambda p: p.stat().st_mtime)
        for old in wavs[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
        meta = folder / "meta.json"
        payload = {"keyword": keyword, "updated_at": time.time()}
        meta.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        self.reload_templates()
        return path

    def clear_templates(self, keyword: str | None = None) -> None:
        root = wake_templates_dir()
        if keyword:
            folder = root / slugify_keyword(keyword)
            if folder.is_dir():
                for path in folder.glob("*"):
                    try:
                        path.unlink()
                    except OSError:
                        pass
        self.reload_templates()

    def score_samples(self, samples: np.ndarray) -> tuple[float, str | None]:
        feat = _pcm_feature(samples.astype(np.float32))
        best = 0.0
        matched: str | None = None
        with self._lock:
            templates = list(self._templates)
        for keyword, template in templates:
            score = cosine_similarity(feat, template)
            if score > best:
                best = score
                matched = keyword
        return best, matched

    def poll(self, ring: MicRingBuffer) -> tuple[float, str | None]:
        """Score the newest speech-like burst against the enrolled templates.

        Silent or steady-noise audio never reaches the matcher: a burst has to stand
        out from this room's own noise floor first, and only that burst is compared.
        """
        recent = ring.snapshot(None)
        levels = _frame_levels(recent)
        if levels.size < 20:
            return 0.0, None
        floor = float(np.percentile(levels, 25))
        tail = recent[-int((SEG_MAX_SECONDS + 0.6) * SAMPLE_RATE) :]
        seg = active_segment(tail, floor)
        if seg.size < int(SEG_MIN_SECONDS * SAMPLE_RATE):
            return 0.0, None
        candidates = [seg]
        limit = int(SEG_MAX_SECONDS * SAMPLE_RATE)
        if seg.size > limit:
            # Long burst (a sentence): the keyword may be at either end.
            candidates = [seg[:limit], seg[-limit:]]
        best_score = 0.0
        best_match: str | None = None
        for chunk in candidates:
            score, matched = self.score_samples(chunk)
            if score > best_score:
                best_score, best_match = score, matched
        if best_match is None or best_score < self.threshold:
            return best_score, None
        return best_score, best_match


def wait_for_spot(
    ring: MicRingBuffer,
    spotter: KeywordSpotter,
    stop_event: threading.Event,
    *,
    deaf_check=None,
    hop_seconds: float = SPOT_HOP_SECONDS,
) -> tuple[str | None, float]:
    """Block until a keyword is spotted or ``stop_event`` is set."""
    while not stop_event.is_set():
        if deaf_check is not None and deaf_check():
            time.sleep(0.15)
            continue
        if spotter.template_count <= 0:
            time.sleep(0.4)
            continue
        score, matched = spotter.poll(ring)
        if matched:
            return matched, score
        time.sleep(max(0.05, float(hop_seconds)))
    return None, 0.0
