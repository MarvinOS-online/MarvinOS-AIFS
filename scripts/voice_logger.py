#!/usr/bin/env python3
"""Diagnostic: record the microphone, transcribe it, and score it against the wake word.

Records the microphone in short chunks (the echo-cancelled mic when Chat has the
canceller running, otherwise the raw mic). With --skip-playing, a chunk is skipped
whenever anything is playing out of the speakers. Each chunk is checked with the same
speech-burst detector the Chat app uses; bursts are transcribed by the local Whisper
service and checked for the wake word, so the log shows what Chat hears and why it
would or would not wake.

Everything stays on this machine:
  ~/marvinos-voice-log/YYYYMMDD.log      human-readable lines
  ~/marvinos-voice-log/YYYYMMDD.jsonl    same, machine-readable
  ~/marvinos-voice-log/chunks/*.wav      audio of chunks that contained sound

Stop with Ctrl-C, SIGTERM, or:  touch ~/marvinos-voice-log/STOP
Delete everything with:         rm -rf ~/marvinos-voice-log
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "desktop" / "gnome"))
if Path("/usr/lib/marvinos-desktop").is_dir():
    sys.path.insert(1, "/usr/lib/marvinos-desktop")

import wake_audio as wa  # noqa: E402

RATE = 16000
LOG_DIR = Path.home() / "marvinos-voice-log"
HALLUCINATIONS = {"you", "thank you.", "thanks for watching!", "bye.", "thank you", "."}

_stop = False


def _on_signal(*_a) -> None:
    global _stop
    _stop = True


def playing_audio() -> bool:
    """True if any application is currently sending audio to a speaker/sink."""
    try:
        out = subprocess.run(
            ["pactl", "list", "sink-inputs", "short"],
            capture_output=True, text=True, timeout=3, check=False,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(out.strip())


def record_chunk(path: str, seconds: float) -> bool:
    src = wa.echo_cancel_source()
    cmd = [
        "timeout", "-s", "INT", f"{seconds:.2f}",
        "pw-record", *(["--target", src] if src else []),
        "--rate", str(RATE), "--channels", "1", "--format", "s16", path,
    ]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return os.path.isfile(path) and os.path.getsize(path) > 44


def transcribe(path: str, url: str) -> str:
    try:
        out = subprocess.run(
            ["curl", "-s", "-m", "60", "-X", "POST", f"{url}/asr?task=transcribe&output=json",
             "-F", f"audio_file=@{path};type=audio/wav"],
            capture_output=True, text=True, timeout=70, check=False,
        ).stdout
        return str(json.loads(out).get("text", "")).strip()
    except Exception as exc:  # noqa: BLE001
        return f"<whisper error: {exc}>"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--minutes", type=float, default=60.0, help="run time (default 60)")
    ap.add_argument("--chunk", type=float, default=6.0, help="seconds per chunk (default 6)")
    ap.add_argument("--whisper", default="http://127.0.0.1:9000")
    ap.add_argument(
        "--keyword",
        default=(socket.gethostname() or "marvin").split(".")[0],
    )
    ap.add_argument("--skip-playing", action="store_true",
                    help="skip chunks while audio is playing (default: log them too, since the canceller handles echo)")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    (LOG_DIR / "chunks").mkdir(parents=True, exist_ok=True)
    stop_file = LOG_DIR / "STOP"
    stop_file.unlink(missing_ok=True)

    sys.path.insert(0, str(REPO / "desktop" / "gnome"))
    import chat_app as ca  # same keyword matcher the app uses

    print(f"voice_logger: mic source = {wa.echo_cancel_source() or 'raw default mic'}; "
          f"logging to {LOG_DIR}", flush=True)

    end = time.time() + args.minutes * 60
    n = skipped = 0
    while not _stop and time.time() < end and not stop_file.exists():
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        day = time.strftime("%Y%m%d")
        wav = tempfile.mktemp(suffix=".wav", prefix="vlog-")
        was_playing = playing_audio()
        ok = record_chunk(wav, args.chunk)
        is_playing = was_playing or playing_audio()
        rec: dict = {"time": stamp, "playing": is_playing}
        if is_playing and args.skip_playing:
            skipped += 1
            rec["note"] = "skipped: audio was playing"
        elif not ok:
            rec["note"] = "record failed"
        else:
            try:
                _r, samples = wa.read_wav_s16(wav)
                samples = samples.astype(np.float32)
            except Exception as exc:  # noqa: BLE001
                samples = np.zeros(0, np.float32)
                rec["note"] = f"unreadable wav: {exc}"
            rms = float(np.sqrt(np.mean(samples ** 2))) if samples.size else 0.0
            peak = float(np.max(np.abs(samples))) if samples.size else 0.0
            rec.update({"rms": round(rms, 1), "peak": round(peak),
                        "mic": "echo-cancelled" if wa.echo_cancel_source() else "raw"})
            burst = wa.completed_burst(samples.astype(np.int16), quiet_after=0.0) if samples.size else None
            if burst is None:
                rec["text"] = ""
                rec["note"] = "no speech burst"
            else:
                seg = burst[0]
                bw = tempfile.mktemp(suffix=".wav", prefix="vlog-burst-")
                wa.write_wav_s16(bw, seg)
                text = transcribe(bw, args.whisper)
                rec["text"] = text
                rec["hallucination?"] = text.strip().lower() in HALLUCINATIONS
                rec["wake_word_heard"] = bool(ca.any_keyword_heard(text, [args.keyword]))
                keep = LOG_DIR / "chunks" / f"{time.strftime('%Y%m%d-%H%M%S')}.wav"
                shutil.move(bw, keep)
                rec["audio"] = keep.name
        try:
            os.remove(wav)
        except OSError:
            pass
        n += 1
        line = (f"{stamp} rms={rec.get('rms', '-'):>6} "
                f"{'WAKE ' if rec.get('wake_word_heard') else ''}"
                f"{'[audio playing] ' if rec['playing'] else ''}"
                f"{rec.get('text', '') or rec.get('note', '')}")
        with open(LOG_DIR / f"{day}.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        with open(LOG_DIR / f"{day}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(line, flush=True)
    print(f"voice_logger: done ({n} chunks, {skipped} skipped while audio was playing)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
