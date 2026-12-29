#!/usr/bin/env python3
"""MarvinOS Chat — independent copy of the Files client.

Same search, ask, and file actions. This file does not import files_app,
so edits here do not change MarvinOS Files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
import uuid
import wave
from difflib import SequenceMatcher
from urllib.parse import quote

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from config import ALL_RESULTS_LIMIT, DEFAULT_SEARCH_RESULT_LIMIT, default_wake_word
from model_prefs import append_model_prefs, show_deep_chooser
from ollama_prefs import (
    append_ollama_server_prefs,
    save_ollama_server_prefs,
    wire_llmworker_deploy_button,
)
from peer_prefs import append_open_fleet_controls
from config import load as load_config
from config import save as save_config
from context_dialog import show_context_dialog
from barge_in import (
    BARGE_RELEVANCE_SYSTEM,
    looks_not_addressed,
    parse_barge_likelihood,
    parse_yes_no,
)
from conversation_end import CONVERSATION_END_SYSTEM, parse_conversation_end
from markdown import to_pango
from net import Client
from sound_prefs import (
    default_working_sound_path,
    show_sound_prefs,
    thinking_volume,
    working_sound_path,
)
from dictation_flag import dictation_active
from voice_prefs import show_voice_prefs
from voice_tts import synthesize_pref, voice_options
from wake_prefs import append_wake_prefs, normalize_aliases, save_wake_prefs
from wake_audio import (
    RING_SECONDS,
    KeywordSpotter,
    MicRingBuffer,
    completed_burst,
    echo_cancel_active,
    echo_cancel_routing_changed,
    echo_cancel_source,
    echo_cancel_start,
    echo_cancel_stop,
    echo_playback_args,
    gate_abs_min,
    write_wav_s16,
)

APP_ID = "com.marvinos.Chat"
MODES = ("filesystem", "rag", "both")
ASK_STEPS = ("search", "select", "context", "answer")


def format_bytes(n) -> str:
    if n is None:
        return "—"
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def format_eta(seconds) -> str | None:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    if seconds < 45:
        return "under a minute"
    if seconds < 3600:
        return f"~{max(1, round(seconds / 60))} min"
    if seconds < 86400:
        hours = int(seconds // 3600)
        minutes = round((seconds % 3600) / 60)
        return f"~{hours}h {minutes}m" if minutes else f"~{hours}h"
    days = int(seconds // 86400)
    hours = round((seconds % 86400) / 3600)
    return f"~{days}d {hours}h" if hours else f"~{days}d"


def format_eta_finish(seconds) -> str | None:
    """Wall-clock finish hint from ETA seconds, local 12-hour time."""
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    from datetime import datetime, timedelta

    finish = datetime.now() + timedelta(seconds=seconds)
    clock = finish.strftime("%-I:%M %p")
    if seconds < 86400:
        stamp = clock
    elif seconds < 86400 * 7:
        stamp = f"{finish.strftime('%a')} {clock}"
    else:
        stamp = finish.strftime("%b %-d")
    return f"estimated completion time ~{stamp}"


def short_gpu(name: str) -> str:
    text = (name or "").replace("NVIDIA ", "").replace("GeForce ", "").strip()
    return text or "GPU"


def format_gib(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{number:.0f}G" if number >= 10 else f"{number:.1f}G"


def format_host_load(data: dict) -> str:
    cpu = data.get("cpu_model") or "CPU"
    cpu_pct = data.get("cpu_percent")
    cpu_bit = f"{float(cpu_pct):.0f}%" if cpu_pct is not None else "—"
    ram = "—"
    if data.get("ram_used_gib") is not None and data.get("ram_total_gib") is not None:
        ram = f"{format_gib(data['ram_used_gib'])}/{format_gib(data['ram_total_gib'])} RAM"
    gpus = data.get("gpus") if isinstance(data.get("gpus"), list) else None
    if not gpus:
        gpu = data.get("gpu") or {}
        gpus = [gpu] if gpu.get("available") else []
    gpu_bits: list[str] = []
    for gpu in gpus:
        if not isinstance(gpu, dict) or not gpu.get("available"):
            continue
        model = short_gpu(gpu.get("model") or gpu.get("name") or "")
        util = f"{float(gpu.get('util_percent') or 0):.0f}%"
        used = gpu.get("mem_used_mib")
        total = gpu.get("mem_total_mib")
        vram = "—"
        if used is not None and total is not None:
            vram = f"{float(used) / 1024:.1f}/{float(total) / 1024:.1f}G"
        gpu_bits.append(f"{model} {util} {vram}")
    gpu_bit = " · ".join(gpu_bits) if gpu_bits else "GPU —"
    power = data.get("power") if isinstance(data.get("power"), dict) else {}
    watts = power.get("watts") if isinstance(power, dict) else None
    power_bit = ""
    if watts is not None:
        try:
            power_bit = f" · Est. Power Consumption ~{float(watts):.0f} watts"
        except (TypeError, ValueError):
            power_bit = ""
    return f"{cpu} · {cpu_bit} · {ram} · {gpu_bit}{power_bit}"


def is_image(item: dict) -> bool:
    mime = str(item.get("mime_type") or "").lower()
    return str(item.get("content_type") or "").lower() == "image" or mime.startswith("image/")


def visible_tags(tags) -> list[str]:
    if not isinstance(tags, list):
        return []
    return [tag for tag in tags if isinstance(tag, str) and not tag.startswith("meta:")]


def access_bits(fs: dict) -> str:
    bits = []
    if fs.get("exists") is False:
        bits.append("missing")
    if fs.get("readable") is True:
        bits.append("readable")
    elif fs.get("readable") is False:
        bits.append("not-readable")
    if fs.get("mode_writable") is True:
        bits.append("mode-writable")
    elif fs.get("mode_writable") is False:
        bits.append("mode-read-only")
    if fs.get("writable") is True:
        bits.append("container-writable")
    elif fs.get("writable") is False:
        bits.append("container-read-only")
    text = ", ".join(bits) or "—"
    if fs.get("error"):
        text = f"{text} · {fs['error']}" if bits else str(fs["error"])
    return text


_COPY_FILENAME_RE = re.compile(
    r" \(\d+\)(?=\.[^.]+$)|(?: - copy| copy)(?=\.[^.]+$)",
    re.IGNORECASE,
)


def citation_filename(name: str) -> str:
    """Drop download/copy suffixes so 'Profile (1).pdf' still matches 'Profile.pdf'."""
    return _COPY_FILENAME_RE.sub("", (name or "").strip())


def _filename_mentioned(blob: str, name: str) -> bool:
    if not name:
        return False
    return bool(
        re.search(rf"(?:^|[^\w.-]){re.escape(name)}(?=$|[^\w.-])", blob, re.IGNORECASE)
    )


def filenames_in_text(text: str, sources: list[dict]) -> list[dict]:
    blob = text or ""
    ranked = sorted(
        [row for row in sources if row.get("filename") and row.get("path")],
        key=lambda row: len(str(row.get("filename"))),
        reverse=True,
    )
    hits: list[dict] = []
    seen_paths: set[str] = set()
    exact_names: set[str] = set()
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        if _filename_mentioned(blob, name):
            seen_paths.add(path)
            exact_names.add(name.lower())
            hits.append(src)
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        cited = citation_filename(name)
        # Answers often drop " (1)" from the real filename. Attach that file
        # unless the unsuffixed name already matched a different source.
        if (
            cited
            and cited.lower() != name.lower()
            and cited.lower() not in exact_names
            and _filename_mentioned(blob, cited)
        ):
            seen_paths.add(path)
            hits.append(src)

    def appear_at(src: dict) -> int:
        name = str(src.get("filename") or "")
        positions = [
            match.start()
            for candidate in (name, citation_filename(name))
            if candidate
            for match in [
                re.search(
                    rf"(?:^|[^\w.-]){re.escape(candidate)}(?=$|[^\w.-])",
                    blob,
                    re.IGNORECASE,
                )
            ]
            if match
        ]
        return min(positions) if positions else 10**9

    hits.sort(key=appear_at)
    return hits


def selected_sources(data: dict) -> list[dict]:
    results = data.get("results") or []
    chosen = set(data.get("selected_paths") or [])
    used = [row for row in results if row.get("path") in chosen or row.get("selected")]
    if not used:
        used = results[:5]
    return [{**row, "selected": True} for row in used]


def speakable(text: str) -> str:
    """Plain text for the speech engine. The screen still shows the original answer."""
    cleaned = re.sub(r"```.*?```", " ", text, flags=re.S)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cleaned)
    cleaned = re.sub(r"^#{1,6}\s*", "", cleaned, flags=re.M)
    cleaned = cleaned.replace("**", "").replace("__", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned



def normalize_spoken(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def flex_keyword_pattern(keyword: str) -> str:
    """Match a wake word even when Whisper splits it ("Blackbox" ≈ "black box")."""
    key = (keyword or "").strip()
    compact = normalize_spoken(key)
    if len(compact) >= 2:
        return r"[\s\-']*".join(re.escape(ch) for ch in compact)
    return re.escape(key).replace(r"\ ", r"[\s\-]*")


def content_words(text: str) -> list[str]:
    return [word for word in (text or "").split() if normalize_spoken(word)]


def keyword_heard(transcript: str, keyword: str) -> bool:
    words = (transcript or "").strip()
    key = (keyword or "").strip()
    if not words or not key:
        return False
    pattern = flex_keyword_pattern(key)
    if re.search(rf"(?:^|[^\w]){pattern}(?:$|[^\w])", words, re.IGNORECASE):
        return True
    spoken = normalize_spoken(words)
    target = normalize_spoken(key)
    if not spoken or not target:
        return False
    if target in spoken:
        return True
    # Short utterances that are almost the wake word ("blackjack" ≈ "blackbox").
    if len(spoken) <= max(len(target) + 5, 16):
        if SequenceMatcher(None, spoken, target).ratio() >= 0.78:
            return True
    return False


def any_keyword_heard(transcript: str, keywords: list[str]) -> str | None:
    """Return the matched keyword/alias, preferring the longest match."""
    ranked = sorted(
        {str(item).strip() for item in keywords if str(item).strip()},
        key=lambda item: len(normalize_spoken(item)),
        reverse=True,
    )
    for key in ranked:
        if keyword_heard(transcript, key):
            return key
    return None


def strip_wake_word(transcript: str, keyword: str) -> str:
    words = (transcript or "").strip()
    key = (keyword or "").strip()
    if not words or not key:
        return words
    pattern = flex_keyword_pattern(key)
    cleaned = re.sub(rf"(?:^|[^\w]){pattern}(?:$|[^\w])", " ", words, count=1, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\s,.:;\-]+", "", cleaned)
    cleaned = re.sub(r"[\s,.:;\-]+$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if cleaned and normalize_spoken(cleaned) != normalize_spoken(words):
        return cleaned
    if cleaned and normalize_spoken(key) not in normalize_spoken(cleaned):
        return cleaned
    collapsed = normalize_spoken(words)
    needle = normalize_spoken(key)
    if needle and needle in collapsed:
        # Wake word still present as a glued token — drop one flex occurrence.
        cleaned = re.sub(rf"(?:^|[^\w]){pattern}(?:$|[^\w])", " ", words, count=1, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.:;-")
        return cleaned
    return words


def strip_any_wake_word(transcript: str, keywords: list[str]) -> str:
    matched = any_keyword_heard(transcript, keywords)
    if not matched:
        return (transcript or "").strip()
    return strip_wake_word(transcript, matched)


def keyword_edge(transcript: str, keyword: str) -> str | None:
    """Return 'start', 'end', or 'middle' when the wake word is present."""
    words = content_words(transcript)
    key = normalize_spoken(keyword)
    if not words or not key:
        return None
    first = normalize_spoken(words[0])
    last = normalize_spoken(words[-1])
    # Whisper may split "Blackbox" into "black box".
    head = normalize_spoken(" ".join(words[:2])) if len(words) >= 2 else first
    tail = normalize_spoken(" ".join(words[-2:])) if len(words) >= 2 else last
    if first == key or head == key or first.startswith(key) or key.startswith(first) and len(first) >= 4:
        return "start"
    if last == key or tail == key or last.endswith(key) or key.endswith(last) and len(last) >= 4:
        return "end"
    if keyword_heard(transcript, keyword):
        return "middle"
    return None


def merge_spoken_commands(*parts: str) -> str:
    merged: list[str] = []
    seen = ""
    for part in parts:
        text = re.sub(r"\s+", " ", (part or "").strip())
        if not text:
            continue
        norm = normalize_spoken(text)
        if not norm:
            continue
        if seen and (norm in seen or seen in norm):
            if len(norm) > len(seen):
                merged = [text]
                seen = norm
            continue
        merged.append(text)
        seen += norm
    return " ".join(merged).strip()


def _cache_dir() -> str:
    path = os.path.join(os.path.expanduser("~"), ".cache", "marvinos")
    os.makedirs(path, exist_ok=True)
    return path


def ensure_wake_beep() -> str:
    path = os.path.join(_cache_dir(), "wake-ack.wav")
    if os.path.isfile(path) and os.path.getsize(path) > 1000:
        return path
    # Two rising beeps — clear “I heard my name” cue.
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=740:duration=0.09",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1175:duration=0.14",
            "-filter_complex",
            "[0][1]concat=n=2:v=0:a=1,volume=0.9",
            path,
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def ensure_thinking_loop() -> str:
    """Compatibility alias for the Ask/RAG working bed."""
    return default_working_sound_path()


def espeak_wav(text: str, path: str, *, speed: int = 150, amplitude: int = 220) -> str:
    """Render text with the mechanical espeak voice to ``path``; return path."""
    espeak = shutil.which("espeak-ng") or shutil.which("espeak")
    if not espeak:
        raise RuntimeError("espeak-ng not installed")
    spoken = re.sub(r"\s+", " ", (text or "").strip())
    if not spoken:
        raise RuntimeError("nothing to speak")
    # Feed text on stdin. Passing it as a trailing argv token breaks when the
    # answer starts with markdown "- …" — espeak-ng treats that as a flag,
    # exits 0, and leaves a tiny/empty wav (logged as "espeak failed rc=0").
    proc = subprocess.run(
        [espeak, "-w", path, "-s", str(speed), "-a", str(amplitude), "--stdin"],
        input=spoken,
        text=True,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=120,
    )
    if proc.returncode != 0 or not os.path.isfile(path) or os.path.getsize(path) < 100:
        raise RuntimeError(f"espeak failed rc={proc.returncode}")
    return path


def force_sink_input_audible(proc: subprocess.Popen, *, volume: str = "100%") -> None:
    """WirePlumber can restore media.role=Music streams near-silent; bump them up."""

    def _boost() -> None:
        deadline = time.time() + 2.5
        while time.time() < deadline and proc.poll() is None:
            try:
                out = subprocess.check_output(
                    ["pactl", "list", "sink-inputs"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.CalledProcessError):
                time.sleep(0.1)
                continue
            current_id: str | None = None
            is_mpv = False
            for line in out.splitlines():
                if line.startswith("Sink Input #"):
                    if current_id and is_mpv:
                        subprocess.run(
                            ["pactl", "set-sink-input-volume", current_id, volume],
                            check=False,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        subprocess.run(
                            ["pactl", "set-sink-input-mute", current_id, "0"],
                            check=False,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    current_id = line.split("#", 1)[-1].strip()
                    is_mpv = False
                elif "application.name" in line and "mpv" in line.lower():
                    is_mpv = True
                elif "application.id" in line and "mpv" in line.lower():
                    is_mpv = True
            if current_id and is_mpv:
                subprocess.run(
                    ["pactl", "set-sink-input-volume", current_id, volume],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                subprocess.run(
                    ["pactl", "set-sink-input-mute", current_id, "0"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            time.sleep(0.15)

    threading.Thread(target=_boost, daemon=True).start()


def _pactl_list(kind: str) -> str:
    try:
        return subprocess.check_output(
            ["pactl", "list", kind],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return ""


def player_client_ids(pid: int) -> set[str]:
    """PipeWire/Pulse client serials for one process. Native mpv sink-inputs omit the pid."""
    wanted = str(int(pid))
    found: set[str] = set()
    current: str | None = None
    matched = False
    for line in _pactl_list("clients").splitlines():
        if line.startswith("Client #"):
            if current and matched:
                found.add(current)
            current = line.split("#", 1)[-1].strip()
            matched = False
        elif f'application.process.id = "{wanted}"' in line or f'pipewire.sec.pid = "{wanted}"' in line:
            matched = True
        elif "object.serial" in line and current:
            serial = line.split("=", 1)[-1].strip().strip('"')
            if serial:
                current = serial
    if current and matched:
        found.add(current)
    return found


def player_sink_input_ids(pid: int) -> list[str]:
    """Pulse/PipeWire sink-input ids owned by one player process."""
    if pid <= 0:
        return []
    clients = player_client_ids(pid)
    found: list[str] = []
    current_id: str | None = None
    client_id: str | None = None
    matched = False
    needle = f'application.process.id = "{int(pid)}"'
    for line in _pactl_list("sink-inputs").splitlines():
        if line.startswith("Sink Input #"):
            if current_id and (matched or (client_id and client_id in clients)):
                found.append(current_id)
            current_id = line.split("#", 1)[-1].strip()
            client_id = None
            matched = False
        elif line.strip().startswith("Client:"):
            client_id = line.split(":", 1)[-1].strip()
        elif needle in line:
            matched = True
    if current_id and (matched or (client_id and client_id in clients)):
        found.append(current_id)
    return found


def set_player_silenced(proc: subprocess.Popen | None, silenced: bool) -> None:
    """Mute or unmute one player immediately. This PipeWire pactl has no cork command."""
    if proc is None or proc.pid is None:
        return
    flag = "1" if silenced else "0"
    deadline = time.time() + (0.8 if silenced else 0.2)
    while True:
        ids = player_sink_input_ids(int(proc.pid))
        for sink_id in ids:
            subprocess.run(
                ["pactl", "set-sink-input-mute", sink_id, flag],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if ids or time.time() >= deadline or proc.poll() is not None:
            return
        time.sleep(0.05)


def kill_orphaned_tts_players() -> None:
    """Drop leftover Chat speech players, including ones frozen by barge-in."""
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,cmd="], text=True)
    except (OSError, subprocess.CalledProcessError):
        return
    for line in out.splitlines():
        text = line.strip()
        if "mpv" not in text or "marvinos-tts-" not in text:
            continue
        try:
            pid = int(text.split(None, 1)[0])
        except (TypeError, ValueError):
            continue
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def play_wav(
    path: str,
    *,
    loop: bool = False,
    prefer_default: bool = False,
    volume: int = 100,
) -> subprocess.Popen | None:
    """Play a WAV. Spoken cues use EC when active; the computer bed prefers default."""
    if not path or not isinstance(path, (str, os.PathLike)) or not os.path.isfile(path):
        return None
    ensure_playback_audible()
    attempts: list[list[str]] = []
    ec = echo_playback_args()
    level = max(0, min(100, int(volume)))
    # Stereo upmix avoids a mono/front-center path that WirePlumber often restores quiet.
    mpv_base = [
        "mpv",
        "--no-video",
        "--really-quiet",
        f"--volume={level}",
        "--audio-channels=stereo",
    ]
    if loop:
        # Gapless file loop — speech plays on a separate mpv process over this bed.
        mpv_base.extend(["--loop-file=inf", "--gapless-audio=yes"])
    else:
        # Explicit: answers/acks must never inherit a looping playlist state.
        mpv_base.append("--loop=no")
    if prefer_default:
        # Computer bed: default sink first (same path as audible system sounds).
        attempts.append([*mpv_base, path])
        if ec:
            attempts.append([*mpv_base, *ec, path])
        attempts.append(["paplay", path])
        if echo_cancel_source() is not None:
            attempts.append(["paplay", "-d", "marvinos_ec_sink", path])
    else:
        if ec:
            attempts.append([*mpv_base, *ec, path])
        attempts.append([*mpv_base, path])
        if echo_cancel_source() is not None:
            attempts.append(["paplay", "-d", "marvinos_ec_sink", path])
        attempts.append(["paplay", path])
    attempts.append(["pw-play", path])
    for cmd in attempts:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            continue
        force_sink_input_audible(proc, volume=f"{level}%")
        return proc
    return None


def ask_progress_phrase(step: str, label: str) -> str:
    """Short spoken status so the user can follow Ask without watching the screen."""
    text = (label or "").strip().lower()
    if "searching" in text or step == "search":
        if "keeping" in text or "previous context" in text:
            return "Using the previous context."
        if "reusing" in text or "previous sources" in text:
            return "Reusing previous sources."
        return "Searching the knowledge base."
    if step == "select" or "select" in text:
        return "Selecting the best sources."
    if step == "context" or "context" in text or "assembl" in text:
        if "reus" in text:
            return "Reusing the context window."
        return "Building the context window."
    if step == "answer" or "answer" in text or "compos" in text or "chatting" in text:
        return "Composing the answer."
    if text:
        # Fall back to a cleaned label.
        return re.sub(r"[.]+$", "", label.strip()) + "."
    return ""


def play_wake_ack() -> None:
    """Audible acknowledgment that the wake word was recognized."""
    path = ensure_wake_beep()
    if play_wav(path) is not None:
        return
    sounds = [
        "/usr/share/sounds/freedesktop/stereo/message.oga",
        "/usr/share/sounds/freedesktop/stereo/bell.oga",
        "/usr/share/sounds/freedesktop/stereo/complete.oga",
    ]
    for sound in sounds:
        if os.path.isfile(sound) and play_wav(sound) is not None:
            return


def wav_rms(path: str) -> float:
    try:
        samples = _read_wav_mono_s16(path)[1]
    except (OSError, wave.Error, struct.error, ValueError):
        return 0.0
    return _samples_rms(samples)


def _samples_rms(samples: list[int] | list[float]) -> float:
    if not samples:
        return 0.0
    total = 0.0
    for sample in samples:
        value = float(sample)
        total += value * value
    return (total / len(samples)) ** 0.5


def _read_wav_mono_s16(path: str) -> tuple[int, list[int]]:
    with wave.open(path, "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        if channels < 1 or width != 2:
            raise ValueError("expected s16 wav")
        frames = handle.readframes(handle.getnframes())
    values = list(struct.unpack("<" + "h" * (len(frames) // 2), frames))
    if channels == 1:
        return rate, values
    mono = [values[index] for index in range(0, len(values), channels)]
    return rate, mono


def _write_wav_mono_s16(path: str, samples: list[float] | list[int], rate: int = 16000) -> None:
    clamped: list[int] = []
    for sample in samples:
        value = int(sample)
        if value > 32767:
            value = 32767
        elif value < -32767:
            value = -32767
        clamped.append(value)
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(struct.pack("<" + "h" * len(clamped), *clamped))


def default_sink_monitor_target() -> str:
    return "@DEFAULT_AUDIO_SINK@.monitor"


def estimate_echo_delay(mic: list[int], ref: list[int], max_delay: int = 5600, step: int = 4) -> int:
    """Estimate how many samples later the speaker signal appears on the mic."""
    import math

    limit = min(len(mic), len(ref), 12000)
    best_delay = 0
    best_score: float | None = None
    for delay in range(0, max_delay + 1, step):
        chunk = mic[delay:limit]
        ref_chunk = ref[: len(chunk)]
        if len(chunk) < 200:
            continue
        mic_ds = chunk[::step]
        ref_ds = ref_chunk[::step]
        length = min(len(mic_ds), len(ref_ds))
        if length < 50:
            continue
        mic_ds = mic_ds[:length]
        ref_ds = ref_ds[:length]
        dot = 0.0
        mic_norm = 0.0
        ref_norm = 0.0
        for left, right in zip(mic_ds, ref_ds):
            a = float(left)
            b = float(right)
            dot += a * b
            mic_norm += a * a
            ref_norm += b * b
        score = dot / ((math.sqrt(mic_norm) + 1e-9) * (math.sqrt(ref_norm) + 1e-9))
        if best_score is None or score > best_score:
            best_score = score
            best_delay = delay
    return best_delay


def nlms_echo_cancel(
    mic: list[int],
    ref: list[int],
    filter_len: int = 256,
    mu: float = 0.55,
    delta: float = 1e-3,
) -> list[float]:
    """Normalized LMS acoustic echo cancellation using the speaker monitor as reference."""
    count = min(len(mic), len(ref))
    weights = [0.0] * filter_len
    x_hist = [0.0] * filter_len
    residual = [0.0] * count
    cursor = 0
    for index in range(count):
        x_hist[cursor] = ref[index] / 32768.0
        estimate = 0.0
        power = 0.0
        tap = cursor
        for coeff in range(filter_len):
            sample = x_hist[tap]
            estimate += weights[coeff] * sample
            power += sample * sample
            tap -= 1
            if tap < 0:
                tap = filter_len - 1
        desired = mic[index] / 32768.0
        error = desired - estimate
        residual[index] = error * 32768.0
        scale = (mu * error) / (power + delta)
        tap = cursor
        for coeff in range(filter_len):
            weights[coeff] += scale * x_hist[tap]
            tap -= 1
            if tap < 0:
                tap = filter_len - 1
        cursor = (cursor + 1) % filter_len
    return residual


def cancel_playback_echo(mic_path: str, ref_path: str, out_path: str) -> dict:
    """Remove our own speaker playback from a mic capture using the sink monitor."""
    rate, mic = _read_wav_mono_s16(mic_path)
    _rate_ref, ref = _read_wav_mono_s16(ref_path)
    if not mic:
        _write_wav_mono_s16(out_path, [], rate)
        return {"delay": 0, "mic_rms": 0.0, "ref_rms": 0.0, "res_rms": 0.0, "cancelled": True}
    delay = estimate_echo_delay(mic, ref) if ref else 0
    aligned = [0] * delay + list(ref)
    if len(aligned) < len(mic):
        aligned.extend([0] * (len(mic) - len(aligned)))
    else:
        aligned = aligned[: len(mic)]
    residual = nlms_echo_cancel(mic, aligned) if any(aligned) else [float(v) for v in mic]
    _write_wav_mono_s16(out_path, residual, rate)
    return {
        "delay": delay,
        "mic_rms": _samples_rms(mic),
        "ref_rms": _samples_rms(ref),
        "res_rms": _samples_rms(residual),
        "cancelled": True,
    }


def _stop_process(proc: subprocess.Popen | None, grace: float = 1.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
        proc.wait(timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def kill_orphaned_recorders() -> int:
    """Kill leftover pw-record jobs that can monopolize the microphone."""
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,args="], text=True)
    except (OSError, subprocess.CalledProcessError):
        return 0
    markers = (
        "/tmp/marvinos-wake-",
        "/tmp/marvinos-cmd-",
        "/tmp/marvinos-voice-",
        "/tmp/marvinos-barge-",
        "/tmp/marvinos-aec-",
        "/tmp/marvinos-spot-",
        "marvinos-wake-",
        "marvinos-cmd-",
        "marvinos-voice-",
        "marvinos-barge-",
        "marvinos-aec-",
        "marvinos-spot-",
    )
    pids: list[int] = []
    for line in out.splitlines():
        text = line.strip()
        if "pw-record" not in text:
            continue
        if not any(marker in text for marker in markers):
            continue
        try:
            pid = int(text.split(None, 1)[0])
        except ValueError:
            continue
        if pid <= 0 or pid == os.getpid():
            continue
        pids.append(pid)
    killed = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed += 1
        except OSError:
            pass
    if pids:
        time.sleep(0.25)
    for pid in pids:
        try:
            os.kill(pid, 0)
        except OSError:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return killed


def _pw_record_cmd(path: str, duration: float, *, target: str | None = None) -> list[str]:
    cmd = ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16"]
    target = target or echo_cancel_source()
    if target:
        cmd.extend(["--target", target])
    cmd.append(path)
    timeout_bin = "/usr/bin/timeout"
    if os.path.isfile(timeout_bin):
        cmd = [
            timeout_bin,
            "--signal=TERM",
            "--kill-after=2",
            f"{duration + 1.5:.1f}",
            *cmd,
        ]
    return cmd


def record_wav(
    seconds: float,
    path: str,
    stop_event: threading.Event | None = None,
    *,
    cancel_echo: bool = False,
) -> dict:
    """Capture mic audio. Optionally cancel speaker playback via the sink monitor.

    Always hard-stops recorders so orphans cannot hold the mic. Returns RMS stats;
    when cancel_echo is True, `path` contains the echo-cancelled residual.
    """
    duration = max(0.2, float(seconds))
    mic_path = path
    ref_path = None
    procs: list[subprocess.Popen] = []
    if cancel_echo:
        mic_path = f"{path}.mic.wav"
        ref_path = f"{path}.ref.wav"
        procs.append(
            subprocess.Popen(
                _pw_record_cmd(mic_path, duration),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        )
        procs.append(
            subprocess.Popen(
                _pw_record_cmd(ref_path, duration, target=default_sink_monitor_target()),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        )
    else:
        procs.append(
            subprocess.Popen(
                _pw_record_cmd(mic_path, duration),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        )
    try:
        deadline = time.time() + duration
        while time.time() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            if all(proc.poll() is not None for proc in procs):
                break
            time.sleep(0.05)
    finally:
        for proc in procs:
            _stop_process(proc, grace=0.8)

    if cancel_echo and ref_path is not None:
        if not os.path.isfile(mic_path) or os.path.getsize(mic_path) < 44:
            for temp in (mic_path, ref_path):
                try:
                    os.remove(temp)
                except OSError:
                    pass
            raise RuntimeError("Microphone capture failed")
        if not os.path.isfile(ref_path) or os.path.getsize(ref_path) < 44:
            # Monitor unavailable — fall back to raw mic rather than failing listen.
            try:
                with open(mic_path, "rb") as src, open(path, "wb") as dst:
                    dst.write(src.read())
            finally:
                for temp in (mic_path, ref_path):
                    try:
                        os.remove(temp)
                    except OSError:
                        pass
            level = wav_rms(path)
            return {
                "delay": 0,
                "mic_rms": level,
                "ref_rms": 0.0,
                "res_rms": level,
                "cancelled": False,
            }
        try:
            stats = cancel_playback_echo(mic_path, ref_path, path)
        finally:
            for temp in (mic_path, ref_path):
                try:
                    os.remove(temp)
                except OSError:
                    pass
        return stats

    if not os.path.isfile(path) or os.path.getsize(path) < 44:
        raise RuntimeError("Microphone capture failed")
    level = wav_rms(path)
    return {
        "delay": 0,
        "mic_rms": level,
        "ref_rms": 0.0,
        "res_rms": level,
        "cancelled": False,
    }


def concat_wavs(paths: list[str], out_path: str) -> None:
    if not paths:
        raise RuntimeError("No audio to join")
    if len(paths) == 1:
        with open(paths[0], "rb") as src, open(out_path, "wb") as dst:
            dst.write(src.read())
        return
    frames = []
    params = None
    for path in paths:
        with wave.open(path, "rb") as handle:
            if params is None:
                params = handle.getparams()
            frames.append(handle.readframes(handle.getnframes()))
    with wave.open(out_path, "wb") as handle:
        handle.setparams(params)
        for chunk in frames:
            handle.writeframes(chunk)


def sink_is_muted() -> bool:
    try:
        out = subprocess.check_output(
            ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return False
    return "yes" in out.lower()


def set_sink_mute(muted: bool) -> None:
    value = "1" if muted else "0"
    try:
        subprocess.run(
            ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", value],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return
    except OSError:
        pass
    subprocess.run(
        ["pactl", "set-sink-mute", "@DEFAULT_SINK@", value],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def ensure_playback_audible() -> None:
    """Unmute default + echo-cancel sinks before Chat plays anything."""
    for sink in ("@DEFAULT_SINK@", "marvinos_ec_sink"):
        subprocess.run(
            ["pactl", "set-sink-mute", sink, "0"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    try:
        subprocess.run(
            ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def run_bg(work, done):
    def worker():
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001 — surface any API/network failure
            GLib.idle_add(done, None, exc)
            return
        GLib.idle_add(done, result, None)

    threading.Thread(target=worker, daemon=True).start()


class ChatText(Gtk.Label):
    """Read-only conversation text: select, right-click Copy, but nothing can be pasted in.

    A Gtk.Label measures its full wrapped height before it is shown. A Gtk.TextView
    filled before it was mapped collapsed to a thin strip when a conversation reloaded.
    """

    _styled = False

    def __init__(self) -> None:
        super().__init__(
            xalign=0,
            yalign=0,
            wrap=True,
            wrap_mode=Pango.WrapMode.WORD_CHAR,
            selectable=True,
            hexpand=True,
        )
        self.set_max_width_chars(1)
        self.set_natural_wrap_mode(Gtk.NaturalWrapMode.NONE)
        self.add_css_class("chat-text")
        if not ChatText._styled:
            provider = Gtk.CssProvider()
            provider.load_from_string(
                "label.chat-text { padding: 4px 8px; background-color: @view_bg_color; }"
            )
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )
            ChatText._styled = True

    def set_text(self, text: str) -> None:
        super().set_text(text or "")

    def set_use_markup(self, _flag: bool) -> None:
        # set_text and set_markup each choose their own mode.
        return

    def set_markup(self, markup: str) -> None:
        markup = markup or ""
        # Gtk.Label only warns on bad markup; raise so callers can fall back to plain text.
        Pango.parse_markup(markup, -1, "\0")
        super().set_markup(markup)

class ChatWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="MarvinOS Chat")
        self.set_default_size(1320, 820)
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)
        self._gpu_lease_id = ""
        self._gpu_lease_stop = threading.Event()
        self._gpu_lease_thread: threading.Thread | None = None
        self._gpu_acquire_wanted = False
        self._gpu_acquire_thread: threading.Thread | None = None
        self._gpu_acquire_lock = threading.Lock()
        self.results: list[dict] = []
        self.ask_history: list[dict] = []
        self.ask_paths: list[str] = []
        self.ask_context = ""
        self.ask_path_scope = ""
        self.chat_session_id = ""
        self._host_diagnosis_unit: str | None = None
        self.search_context = ""
        self._last_search_query = ""
        self._ask_busy = False
        self._voice_hold = False
        self._dictation_status_shown = False
        self._record_proc = None
        self._record_path = None
        self._speech_proc = None
        self._thinking_proc = None
        self._ask_pending = None
        self._ask_epoch = 0
        self._last_progress_phrase = ""
        self._status_speech_proc = None
        self._source_rows: list[dict] = []
        self._ask_from_voice = False
        self._voice_input_pending = False
        self._speaker_name = ""
        self._last_voice_audio = b""
        self._wake_stop = threading.Event()
        self._wake_busy = False
        self._wake_train = False
        self._wake_muted_by_us = False
        self._last_burst_wall = 0.0
        self._ignore_bursts_before = 0.0
        self._last_barge_check = 0.0
        self._barge_armed_at = 0.0
        self._speech_paused = False
        self._speech_pending = False
        self._speech_id = 0
        self._held_tts: tuple[bytes, str] | None = None
        self._last_spoken_answer = ""
        self._ask_started_at = 0.0
        self._wake_thread = None
        self._wake_ring: MicRingBuffer | None = None
        self._wake_spotter = KeywordSpotter()
        self._echo_follow_id = 0
        # While True, wake listening ignores the mic (covers TTS synth + playback).
        self._speaking = False
        # Extra silence after our own audio so room echo cannot re-trigger the wake word.
        self._wake_deaf_until = 0.0
        self._pending_prewake = ""
        self._pending_prewake_at = 0.0
        self._clarify_listen = False
        self._conversation_open = False
        self._wake_listen_forced = False
        self._history_loading = False
        self._ask_ack_phrase = ""
        # Free the mic if a previous Chat session left pw-record running.
        kill_orphaned_recorders()
        kill_orphaned_tts_players()
        # Warm audio assets in the background so the first wake beep is instant.
        threading.Thread(target=ensure_wake_beep, daemon=True).start()

        self.toast = Adw.ToastOverlay()
        self.set_content(self.toast)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast.set_child(root)

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle.new("MarvinOS Chat", "Ask and listen"))
        self.wake_label = Gtk.Label(xalign=1)
        self.wake_label.set_tooltip_text("Wake-word listener status")
        header.pack_end(self.wake_label)
        menu = Gio.Menu()
        menu.append("Preferences…", "win.prefs")
        menu.append("Speak replies", "win.speak-replies")
        menu.append("Voice…", "win.voice")
        menu.append("Sound effects…", "win.search-sound")
        menu.append("Fleet controls…", "win.fleet")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_btn.set_menu_model(menu)
        header.pack_end(menu_btn)
        self.ask_toggle = Gtk.ToggleButton()
        self.ask_toggle.set_icon_name("preferences-system-symbolic")
        self.ask_toggle.set_tooltip_text("Show Ask and Search")
        self.ask_toggle.set_active(bool(self.cfg.get("chat_show_ask")))
        if self.ask_toggle.get_active():
            self.ask_toggle.set_tooltip_text("Hide Ask and Search")
        self.ask_toggle.connect("toggled", self._on_ask_toggle)
        header.pack_end(self.ask_toggle)
        root.append(header)
        self.connect("close-request", self._on_close_request)

        workspace = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        workspace.set_position(260)
        workspace.set_shrink_start_child(False)
        workspace.set_start_child(self._build_history_column())
        root.append(workspace)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        paned.set_position(720)
        self.tools_paned = paned
        self._build_conversation()
        split = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, hexpand=True, vexpand=True)
        split.set_position(280)
        split.set_shrink_start_child(False)
        split.set_start_child(self.ask_chat_block)
        split.set_end_child(paned)
        self.chat_split = split
        workspace.set_end_child(split)
        workspace.set_shrink_end_child(False)

        left_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.left_scroll = left_scroll
        left_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        left.set_margin_start(16)
        left.set_margin_end(12)
        left.set_margin_top(12)
        left.set_margin_bottom(16)
        left_scroll.set_child(left)
        paned.set_start_child(left_scroll)
        paned.set_shrink_start_child(False)

        self.ask_panel = self._build_ask()
        left.append(self.ask_panel)
        self.search_panel = self._build_search()
        left.append(self.search_panel)
        results_header = Gtk.Box(spacing=8)
        self.results_header = results_header
        self.results_meta = Gtk.Label(xalign=0, hexpand=True)
        self.results_meta.add_css_class("dim-label")
        self.open_results_btn = Gtk.Button(label="Open results folder")
        self.open_results_btn.set_tooltip_text(
            "Create symlinks for the current results in a temp folder and open it"
        )
        self.open_results_btn.set_sensitive(False)
        self.open_results_btn.connect("clicked", lambda *_: self.open_results_folder())
        results_header.append(self.results_meta)
        results_header.append(self.open_results_btn)
        left.append(results_header)
        self.results_box = Gtk.ListBox()
        self.results_box.add_css_class("boxed-list")
        self.results_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.results_box.connect("row-selected", self._on_result_selected)
        left.append(self.results_box)

        self.detail_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.detail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.detail.set_margin_start(12)
        self.detail.set_margin_end(16)
        self.detail.set_margin_top(12)
        self.detail.set_margin_bottom(16)
        self.detail_scroll.set_child(self.detail)
        paned.set_end_child(self.detail_scroll)
        self._show_empty_detail()

        prefs_action = Gio.SimpleAction.new("prefs", None)
        prefs_action.connect("activate", lambda *_: self.show_prefs())
        self.add_action(prefs_action)
        self._speak_action = Gio.SimpleAction.new_stateful(
            "speak-replies", None, GLib.Variant.new_boolean(bool(self.cfg.get("speak_replies")))
        )
        self._speak_action.connect("activate", self._on_speak_menu)
        self.add_action(self._speak_action)
        voice_action = Gio.SimpleAction.new("voice", None)
        voice_action.connect("activate", lambda *_: self.show_voice_prefs())
        self.add_action(voice_action)
        sound_action = Gio.SimpleAction.new("search-sound", None)
        sound_action.connect("activate", lambda *_: self.show_search_sound_prefs())
        self.add_action(sound_action)
        fleet_action = Gio.SimpleAction.new("fleet", None)
        fleet_action.connect("activate", lambda *_: self.show_fleet_controls())
        self.add_action(fleet_action)

        self._apply_diagnosis_visibility()
        self._apply_ask_visibility()
        self._refresh_wake_label()
        self._wake_listen_forced = False
        self._start_wake_listen()
        self._load_chat_sessions()
        self._load_deep_models()

    def _load_deep_models(self, then=None) -> None:
        def done(data, err) -> bool:
            data = data if isinstance(data, dict) and not err else {}
            rows = [row for row in data.get("models") or [] if isinstance(row, dict) and row.get("name")]
            self._deep_available = bool(data.get("available")) and bool(rows)
            self._deep_models = [str(row["name"]) for row in rows]
            self._deep_labels = [str(row.get("label") or row["name"]) for row in rows]
            self._deep_default = str(data.get("model") or "")
            chats = [row for row in data.get("chat_models") or [] if isinstance(row, dict) and row.get("name")]
            self._chat_models = [str(row["name"]) for row in chats]
            self._chat_default = str(data.get("default_chat_model") or data.get("chat_model") or "")
            self._picker_mode = ""
            self._deep_setup = data.get("deep_setup") if isinstance(data.get("deep_setup"), dict) else {}
            usable = self._deep_available or bool(self._deep_setup.get("supported"))
            self.deep_switch.set_sensitive(usable)
            self.deep_switch.set_tooltip_text(
                "Answer this conversation's questions with a larger DeepThink model"
                if usable else "Deep thinking needs a GPU on this computer or a fleet peer"
            )
            self._show_deep_state(self.deep_switch.get_active(), getattr(self, "_deep_current", ""))
            if then is not None:
                then()
            return False

        run_bg(self.client.chat_tools, done)

    def _show_deep_state(self, enabled: bool, model: str = "") -> None:
        self._deep_current = model
        self._deep_syncing = True
        try:
            self.deep_switch.set_active(bool(enabled))
            mode = "deep" if enabled else "chat"
            if enabled:
                names, labels = self._deep_models, self._deep_labels
                wanted = model or self._deep_default
            else:
                names = labels = self._chat_models
                wanted = self._chat_current if self._chat_current in names else self._chat_default
            if self._picker_mode != mode:
                self._picker_mode = mode
                self.deep_model.set_model(Gtk.StringList.new(list(labels)))
                self.deep_model.set_tooltip_text(
                    "DeepThink model for this conversation" if enabled else "Chat model for this conversation"
                )
            if wanted in names:
                self.deep_model.set_selected(names.index(wanted))
            self.deep_model.set_visible(bool(names))
            self.model_label.set_visible(bool(names))
            self.model_label.set_text("DeepThink model" if enabled else "Model")
            self.deep_edit.set_visible(bool(enabled) and bool(self._deep_setup.get("supported")))
        finally:
            self._deep_syncing = False

    def _show_session_models(self, session: dict) -> bool:
        self._chat_current = str(session.get("chat_model") or "")
        self._show_deep_state(bool(session.get("deep_thinking")), str(session.get("deep_thinking_model") or ""))
        return False

    def _selected_deep_model(self) -> str:
        if self._picker_mode == "deep":
            index = self.deep_model.get_selected()
            if 0 <= index < len(self._deep_models):
                return self._deep_models[index]
        current = getattr(self, "_deep_current", "")
        if self._deep_models and current not in self._deep_models:
            return self._deep_default
        return current or self._deep_default

    def _store_chat_model(self, model: str) -> None:
        session_id = self._ensure_chat_session()
        if not session_id:
            self._show_deep_state(False, getattr(self, "_deep_current", ""))
            self.notify("Could not reach Chat sessions")
            return
        previous = self._chat_current
        self._chat_current = "" if model == self._chat_default else model

        def done(_data, err) -> bool:
            if err:
                if session_id == self.chat_session_id:
                    self._chat_current = previous
                    self._show_deep_state(self.deep_switch.get_active(), getattr(self, "_deep_current", ""))
                self.notify(f"Chat model: {err}")
                return False
            self.cfg["chat_model"] = "" if model == self._chat_default else model
            save_config(self.cfg)
            return False

        run_bg(lambda: self.client.chat_set_model(session_id, model), done)

    def _store_deep_state(self, enabled: bool, model: str) -> None:
        session_id = self._ensure_chat_session()
        if not session_id:
            self._show_deep_state(False)
            self.notify("Could not reach Chat sessions")
            return
        self._show_deep_state(enabled, model)

        def done(data, err) -> bool:
            if session_id != self.chat_session_id:
                return False
            if err:
                self._show_deep_state(not enabled if enabled else True, model)
                self.notify(f"Deep thinking: {err}")
                return False
            self._show_deep_state(bool(data.get("deep_thinking")), str(data.get("model") or model))
            return False

        run_bg(lambda: self.client.chat_set_deep_thinking(session_id, enabled, model or None), done)

    def _on_deep_toggled(self, switch, _pspec) -> None:
        if self._deep_syncing:
            return
        model = self._selected_deep_model()
        if not switch.get_active():
            self._store_deep_state(False, model)
            return
        self._show_deep_state(False, model)
        setup = self._deep_setup
        if setup.get("installing"):
            def again() -> None:
                if self._deep_setup.get("installing"):
                    self._show_deep_setup(turn_on=True)
                else:
                    self.deep_switch.set_active(True)
            self._load_deep_models(again)
            return
        if setup.get("supported") and (setup.get("needed") or not self._deep_available):
            self._show_deep_setup(turn_on=True)
            return
        dialog = Adw.MessageDialog.new(
            self,
            "Turn on deep thinking?",
            "Questions in this conversation will use a larger DeepThink model. "
            "Each answer can take a couple of minutes, and other GPU work waits until it finishes.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "Turn on")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        session_id = self.chat_session_id

        def responded(_dlg, response):
            if response == "ok" and session_id == self.chat_session_id:
                self._store_deep_state(True, model)

        dialog.connect("response", responded)
        dialog.present()

    def _show_deep_setup(self, turn_on: bool = False) -> None:
        existing = getattr(self, "_deep_setup_window", None)
        if existing is not None:
            existing.present()
            return
        session_id = self.chat_session_id

        def after() -> None:
            if not self._deep_available:
                return
            model = self._selected_deep_model()
            if turn_on and session_id == self.chat_session_id:
                self._store_deep_state(True, self._deep_default or model)
            elif self.deep_switch.get_active() and model != getattr(self, "_deep_current", ""):
                self._store_deep_state(True, model)

        def closed() -> None:
            self._deep_setup_window = None

        self._deep_setup_window = show_deep_chooser(
            self,
            client=self.client,
            run_bg=run_bg,
            on_done=lambda: self._load_deep_models(after),
            on_change=self._load_deep_models,
            on_close=closed,
        )

    def _on_deep_model_changed(self, *_args) -> None:
        if self._deep_syncing:
            return
        if self.deep_switch.get_active():
            self._store_deep_state(True, self._selected_deep_model())
            return
        index = self.deep_model.get_selected()
        if self._picker_mode == "chat" and 0 <= index < len(self._chat_models):
            self._store_chat_model(self._chat_models[index])

    def _show_deep_confirm(self, pending: dict) -> None:
        actions = pending.get("actions")
        if actions is None:
            return
        row = Gtk.Box(spacing=8)
        allow = Gtk.Button(label="Use deep thinking")
        allow.add_css_class("suggested-action")
        skip = Gtk.Button(label="Not now")
        row.append(allow)
        row.append(skip)
        actions.append(row)
        self._deep_confirm_row = row
        allow.connect("clicked", lambda *_: self._answer_deep_confirm("yes"))
        skip.connect("clicked", lambda *_: self._answer_deep_confirm("no"))

    def _drop_deep_confirm(self) -> None:
        row = getattr(self, "_deep_confirm_row", None)
        self._deep_confirm_row = None
        if row is not None and row.get_parent() is not None:
            row.get_parent().remove(row)

    def _answer_deep_confirm(self, reply: str) -> None:
        if self._ask_busy:
            return
        self.chat_entry.get_buffer().set_text(reply)
        self.submit_ask(from_voice=False)

    def _build_history_column(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(12)
        box.set_margin_end(8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        heading = Gtk.Label(label="Conversations", xalign=0)
        heading.add_css_class("heading")
        new_btn = Gtk.Button(label="New conversation")
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda *_: self._new_conversation())
        scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.history_list = Gtk.ListBox()
        self.history_list.add_css_class("boxed-list")
        self.history_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.history_list.connect("row-selected", self._on_history_selected)
        scroll.set_child(self.history_list)
        box.append(heading)
        box.append(new_btn)
        box.append(scroll)
        return box

    def _build_conversation(self) -> None:
        block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        block.set_margin_start(16)
        block.set_margin_end(16)
        block.set_margin_top(8)
        # Match the gap above the type box: block spacing 6 + compose margin 4.
        block.set_margin_bottom(10)
        heading = Gtk.Label(label="Conversation", xalign=0)
        heading.add_css_class("heading")
        scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(180)
        chat = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        chat.set_margin_top(8)
        chat.set_margin_bottom(8)
        chat.set_margin_start(10)
        chat.set_margin_end(10)
        scroll.set_child(chat)
        scroll.add_css_class("card")
        heading.set_hexpand(True)
        top = Gtk.Box(spacing=8)
        top.append(heading)
        self._deep_syncing = False
        self._deep_models: list[str] = []
        self._deep_labels: list[str] = []
        self._deep_default = ""
        self._deep_available = False
        self._chat_models: list[str] = []
        self._chat_default = ""
        self._chat_current = ""
        self._picker_mode = ""
        self.model_label = Gtk.Label(label="Model")
        self.model_label.set_visible(False)
        top.append(self.model_label)
        self.deep_model = Gtk.DropDown.new_from_strings([])
        self.deep_model.set_tooltip_text("Chat model for this conversation")
        self.deep_model.set_visible(False)
        self.deep_model.connect("notify::selected", self._on_deep_model_changed)
        top.append(self.deep_model)
        self._deep_setup: dict = {}
        self.deep_edit = Gtk.Button(label="Edit list")
        self.deep_edit.set_tooltip_text("Choose which models are on the DeepThink list")
        self.deep_edit.set_visible(False)
        self.deep_edit.connect("clicked", lambda *_: self._show_deep_setup())
        top.append(self.deep_edit)
        deep_label = Gtk.Label(label="Deep thinking")
        self.deep_switch = Gtk.Switch(valign=Gtk.Align.CENTER)
        self.deep_switch.set_tooltip_text(
            "Answer this conversation's questions with a larger DeepThink model"
        )
        self.deep_switch.connect("notify::active", self._on_deep_toggled)
        top.append(deep_label)
        top.append(self.deep_switch)
        block.append(top)
        block.append(scroll)

        self.chat_entry = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.chat_entry.set_left_margin(8)
        self.chat_entry.set_right_margin(8)
        self.chat_entry.set_top_margin(6)
        self.chat_entry.set_bottom_margin(6)
        self.chat_entry.set_tooltip_text("Type a message. Enter sends it. Shift+Enter adds a new line.")
        entry_scroll = Gtk.ScrolledWindow(min_content_height=72, max_content_height=120)
        entry_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        entry_scroll.set_child(self.chat_entry)
        entry_scroll.set_hexpand(True)
        entry_scroll.set_vexpand(False)
        self.chat_placeholder = Gtk.Label(label="Type a message…", xalign=0)
        self.chat_placeholder.add_css_class("dim-label")
        self.chat_placeholder.set_margin_start(10)
        self.chat_placeholder.set_margin_top(8)
        self.chat_placeholder.set_halign(Gtk.Align.START)
        self.chat_placeholder.set_valign(Gtk.Align.START)
        self.chat_placeholder.set_can_target(False)
        entry_overlay = Gtk.Overlay()
        entry_overlay.set_child(entry_scroll)
        entry_overlay.add_overlay(self.chat_placeholder)
        entry_overlay.set_hexpand(True)
        entry_frame = Gtk.Frame()
        entry_frame.set_child(entry_overlay)
        entry_frame.set_hexpand(True)
        self.chat_entry.get_buffer().connect("changed", self._on_chat_entry_changed)
        self.chat_send = Gtk.Button(label="Send")
        self.chat_send.add_css_class("suggested-action")
        self.chat_send.set_valign(Gtk.Align.END)
        self.chat_send.set_tooltip_text("Send the typed message")
        self.chat_send.connect("clicked", lambda *_: self.submit_ask())
        compose = Gtk.Box(spacing=8)
        compose.set_margin_top(4)
        compose.append(entry_frame)
        compose.append(self.chat_send)
        block.append(compose)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_chat_entry_key)
        self.chat_entry.add_controller(keys)

        self.ask_chat_block = block
        self.ask_chat_scroll = scroll
        self.ask_chat = chat
        self._show_chat_placeholder()

    def _on_chat_entry_changed(self, buf) -> None:
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        placeholder = getattr(self, "chat_placeholder", None)
        if placeholder is not None:
            placeholder.set_visible(not text)

    def _on_chat_entry_key(self, _controller, keyval, _keycode, state) -> bool:
        if keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        if state & Gdk.ModifierType.SHIFT_MASK:
            return False
        self.submit_ask()
        return True

    def _show_chat_placeholder(self) -> None:
        self.ask_placeholder = Gtk.Label(label="Answers show up here.", xalign=0, wrap=True)
        self.ask_placeholder.add_css_class("dim-label")
        self.ask_chat.append(self.ask_placeholder)

    def _build_ask(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = Gtk.Label(label="Ask", xalign=0)
        title.add_css_class("heading")
        box.append(title)

        scope_row = Gtk.Box(spacing=8)
        self.ask_path_label = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.ask_path_label.add_css_class("caption")
        self.ask_path_clear = Gtk.Button(label="Ask all files")
        self.ask_path_clear.set_tooltip_text("Stop limiting Ask and Search to the selected file or folder")
        self.ask_path_clear.connect("clicked", lambda *_: self.set_ask_path(""))
        scope_row.append(self.ask_path_label)
        scope_row.append(self.ask_path_clear)
        self.ask_path_row = scope_row
        box.append(scope_row)
        self._refresh_ask_path_scope()

        wake_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        wake_box.add_css_class("card")
        wake_box.set_margin_top(4)
        wake_box.set_margin_bottom(4)
        wake_box.set_margin_start(8)
        wake_box.set_margin_end(8)
        wake_title = Gtk.Label(label="Always listen", xalign=0)
        wake_title.add_css_class("heading")
        wake_box.append(wake_title)
        wake_row = Gtk.Box(spacing=8)
        self.wake_listen_btn = Gtk.CheckButton(
            label="Listen for wake word",
            active=bool(self.cfg.get("wake_listen", True)),
        )
        self.wake_listen_btn.set_tooltip_text(
            "Default: fuzzy-match your trained voice samples on a rolling mic buffer. "
            "Whisper is only a fallback when no voice templates are enrolled."
        )
        self.wake_listen_btn.connect("toggled", self._on_wake_listen_toggled)
        wake_row.append(self.wake_listen_btn)
        wake_row.append(Gtk.Label(label="Wake word", xalign=0))
        self.wake_word_entry = Gtk.Entry(text=self._wake_word(), hexpand=True)
        self.wake_word_entry.set_placeholder_text(default_wake_word())
        self.wake_word_entry.set_tooltip_text(
            f"First-run default was this machine’s hostname at install "
            f"({default_wake_word()}). It stays fixed unless you change it here."
        )
        wake_row.append(self.wake_word_entry)
        wake_apply = Gtk.Button(label="Apply")
        wake_apply.connect("clicked", lambda *_: self._apply_wake_settings())
        wake_row.append(wake_apply)
        train_btn = Gtk.Button(label="Train voice…")
        train_btn.set_tooltip_text(
            "Record your voice saying the wake word. Those samples are the primary trigger "
            "(fuzzy audio match). Optional Whisper aliases are a fallback."
        )
        train_btn.connect("clicked", lambda *_: self.show_wake_train())
        wake_row.append(train_btn)
        test_btn = Gtk.Button(label="Hear once")
        test_btn.set_tooltip_text("Record a short sample and show exactly what Whisper heard.")
        test_btn.connect("clicked", lambda *_: self.test_wake_once())
        wake_row.append(test_btn)
        wake_box.append(wake_row)
        self.wake_aliases_label = Gtk.Label(xalign=0, wrap=True)
        self.wake_aliases_label.add_css_class("caption")
        self.wake_aliases_label.add_css_class("dim-label")
        wake_box.append(self.wake_aliases_label)
        self.wake_status_main = Gtk.Label(xalign=0, wrap=True)
        self.wake_status_main.add_css_class("dim-label")
        wake_box.append(self.wake_status_main)
        box.append(wake_box)

        self.ask_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.ask_view.set_left_margin(8)
        self.ask_view.set_right_margin(8)
        self.ask_view.set_top_margin(6)
        self.ask_view.set_bottom_margin(6)
        ask_scroll = Gtk.ScrolledWindow(min_content_height=72, max_content_height=120)
        ask_scroll.set_child(self.ask_view)
        ask_scroll.set_hexpand(True)
        ask_scroll.add_css_class("card")
        composer = Gtk.Box(spacing=8)
        composer.append(ask_scroll)
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        side.set_valign(Gtk.Align.CENTER)
        self.voice_button = Gtk.ToggleButton(label="Voice")
        self.voice_button.set_tooltip_text("Record speech and put the words in this box")
        self.voice_button.connect("toggled", self._on_voice_toggled)
        self.voice_search = Gtk.Button(label="Search")
        self.voice_search.add_css_class("suggested-action")
        self.voice_search.set_tooltip_text("Search files for the text in this box")
        self.voice_search.connect("clicked", lambda *_: self.search_from_voice())
        self.speak_answer = Gtk.CheckButton(label="Speak", active=bool(self.cfg.get("speak_replies")))
        self.speak_answer.set_tooltip_text(
            "Show every answer and also play it with text-to-speech. "
            "Keyword (voice) requests are always spoken. Same as the ☰ menu's Speak replies."
        )
        self.speak_answer.connect("toggled", self._on_speak_toggled)
        side.append(self.voice_button)
        side.append(self.voice_search)
        side.append(self.speak_answer)
        composer.append(side)
        box.append(composer)

        controls = Gtk.Box(spacing=8)
        self.ask_mode = Gtk.DropDown.new_from_strings(
            [
                "Auto (web or RAG)",
                "Both (filesystem + RAG)",
                "Filesystem",
                "RAG",
                "Web",
                "RAG + Web",
            ]
        )
        self.ask_mode.set_selected(0)
        self.ask_scope = Gtk.DropDown.new_from_strings(["This machine", "All fleet hosts"])
        self.ask_scope.set_selected(0)
        self.search_again = Gtk.CheckButton(label="Search again")
        ask_btn = Gtk.Button(label="Ask")
        ask_btn.add_css_class("suggested-action")
        ask_btn.connect("clicked", lambda *_: self.submit_ask())
        clear_btn = Gtk.Button(label="Clear context")
        clear_btn.connect("clicked", lambda *_: self.clear_ask())
        controls.append(self.ask_mode)
        controls.append(self.ask_scope)
        controls.append(self.search_again)
        controls.append(ask_btn)
        controls.append(clear_btn)
        self.ask_button = ask_btn
        box.append(controls)

        self.ask_steps = Gtk.Box(spacing=8)
        self.step_labels = {}
        for step in ASK_STEPS:
            label = Gtk.Label(label=step.capitalize())
            label.add_css_class("caption")
            label.add_css_class("dim-label")
            self.step_labels[step] = label
            self.ask_steps.append(label)
        self.ask_step_text = Gtk.Label(xalign=0, hexpand=True)
        self.ask_step_text.add_css_class("caption")
        self.ask_steps.append(self.ask_step_text)
        self.ask_steps.set_visible(False)
        box.append(self.ask_steps)

        self.ask_status = Gtk.Label(xalign=0)
        self.ask_status.add_css_class("dim-label")
        self.ask_status.set_wrap(True)
        box.append(self.ask_status)
        self.ask_status.set_visible(False)

        self.context_expander = Gtk.Expander(label="Context sent to model (0 chars)")
        self.context_view = Gtk.TextView(
            editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True
        )
        ctx_scroll = Gtk.ScrolledWindow(min_content_height=120, max_content_height=220)
        ctx_scroll.set_child(self.context_view)
        ctx_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        copy_btn = Gtk.Button(label="Copy context")
        copy_btn.set_halign(Gtk.Align.START)
        copy_btn.connect("clicked", self._copy_context)
        ctx_box.append(copy_btn)
        ctx_box.append(ctx_scroll)
        self.context_expander.set_child(ctx_box)
        self.context_expander.set_visible(False)
        box.append(self.context_expander)

        self.sources_meta = Gtk.Label(xalign=0)
        self.sources_meta.add_css_class("dim-label")
        self.sources_box = Gtk.ListBox()
        self.sources_box.add_css_class("boxed-list")
        self.sources_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.sources_box.connect("row-selected", self._on_source_selected)
        box.append(self.sources_meta)
        box.append(self.sources_box)
        return box

    def _on_ask_toggle(self, button) -> None:
        self.cfg["chat_show_ask"] = bool(button.get_active())
        save_config(self.cfg)
        self._apply_ask_visibility()

    def _apply_ask_visibility(self) -> None:
        show = bool(self.cfg.get("chat_show_ask"))
        for widget in (
            getattr(self, "ask_panel", None),
            getattr(self, "search_panel", None),
            getattr(self, "results_header", None),
            getattr(self, "results_meta", None),
            getattr(self, "results_box", None),
            getattr(self, "left_scroll", None),
            getattr(self, "detail_scroll", None),
            getattr(self, "tools_paned", None),
        ):
            if widget is not None:
                widget.set_visible(show)
        toggle = getattr(self, "ask_toggle", None)
        if toggle is not None:
            toggle.set_tooltip_text("Hide Ask and Search" if show else "Show Ask and Search")
            if toggle.get_active() != show:
                toggle.handler_block_by_func(self._on_ask_toggle)
                toggle.set_active(show)
                toggle.handler_unblock_by_func(self._on_ask_toggle)
        split = getattr(self, "chat_split", None)
        if split is not None:
            split.set_position(280 if show else 900)

    def _build_search(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = Gtk.Label(label="Search", xalign=0)
        title.add_css_class("heading")
        row = Gtk.Box(spacing=8)
        self.query = Gtk.SearchEntry(placeholder_text="Search your files…", hexpand=True)
        self.query.connect("activate", lambda *_: self.submit_search())
        self.search_mode = Gtk.DropDown.new_from_strings(["Filesystem", "RAG", "Both"])
        self.search_scope = Gtk.DropDown.new_from_strings(["This machine", "All fleet hosts"])
        self.search_scope.set_selected(0)
        self.rank = Gtk.CheckButton(label="Rank", active=True)
        self.use_result_cap = Gtk.CheckButton(label="Use result cap", active=False)
        self.use_result_cap.set_tooltip_text(
            "When checked, limit results to the Search result cap in Preferences. "
            "When unchecked, return up to all matching results."
        )
        button = Gtk.Button(label="Search")
        button.connect("clicked", lambda *_: self.submit_search())
        self.view_search_context_btn = Gtk.Button(label="View context")
        self.view_search_context_btn.set_tooltip_text(
            "Show the exact context text that would be packed for this search"
        )
        self.view_search_context_btn.set_sensitive(False)
        self.view_search_context_btn.connect("clicked", lambda *_: self.view_search_context())
        row.append(self.query)
        row.append(self.search_mode)
        row.append(self.search_scope)
        row.append(self.rank)
        row.append(self.use_result_cap)
        row.append(button)
        row.append(self.view_search_context_btn)
        box.append(title)
        box.append(row)
        return box

    def notify(self, message: str) -> None:
        self.toast.add_toast(Adw.Toast.new(message))

    def _mode_value(self, dropdown: Gtk.DropDown, ask: bool) -> str:
        labels = (
            ["auto", "both", "filesystem", "rag", "web", "rag-web"]
            if ask
            else ["filesystem", "rag", "both"]
        )
        index = dropdown.get_selected()
        if index < 0 or index >= len(labels):
            return labels[0]
        return labels[index]

    def _search_limit(self) -> int:
        if getattr(self, "use_result_cap", None) is not None and self.use_result_cap.get_active():
            try:
                limit = int(self.cfg.get("search_result_limit") or DEFAULT_SEARCH_RESULT_LIMIT)
            except (TypeError, ValueError):
                limit = DEFAULT_SEARCH_RESULT_LIMIT
            return max(1, min(ALL_RESULTS_LIMIT, limit))
        return ALL_RESULTS_LIMIT

    def submit_search(self) -> None:
        query = self.query.get_text().strip()
        if not query:
            return
        self.results_meta.set_text("Searching…")
        self.open_results_btn.set_sensitive(False)
        self.view_search_context_btn.set_sensitive(False)
        self.search_context = ""
        self._last_search_query = query
        mode = self._mode_value(self.search_mode, ask=False)
        scope = "fleet" if self.search_scope.get_selected() == 1 else "local"
        rank = self.rank.get_active()
        limit = self._search_limit()

        def work():
            self._ensure_chat_session()
            return self.client.chat_search(
                query,
                mode=mode,
                scope=scope,
                limit=limit,
                rank=rank,
                restrict_path=self.ask_path_scope or None,
                session_id=self.chat_session_id or None,
                show_all=not rank and not self.use_result_cap.get_active(),
                narrow=False,
                timeout=900 if limit > 1000 else (180 if limit > 100 else 90),
            )

        run_bg(work, self._show_search)

    def _show_search(self, data, err) -> bool:
        if err or not data:
            self.results_meta.set_text(f"Search failed: {err}")
            self.open_results_btn.set_sensitive(False)
            self.view_search_context_btn.set_sensitive(False)
            return False
        if data.get("needs_narrowing"):
            question = str(data.get("narrow_question") or "").strip() or (
                "That search turned up a huge pile of information. Could you narrow it down a little?"
            )
            query = self._last_search_query or self.query.get_text().strip()
            pending = self._append_exchange(query)
            pending["live"] = False
            self._reveal_assistant(pending, text=question)
            if data.get("session"):
                self._apply_chat_session(data)
            else:
                self.ask_history.append({"role": "user", "content": query})
                self.ask_history.append({"role": "assistant", "content": question})
            self.results = []
            self.search_context = ""
            self.results_meta.set_text("That search needs a narrower question.")
            self.open_results_btn.set_sensitive(False)
            self._clear_list(self.results_box)
            self.view_search_context_btn.set_sensitive(False)
            self._reveal_chat()
            return False
        rows = data.get("results") or []
        self.search_context = data.get("context") or data.get("assembled_context") or ""
        capped = "capped" if self.use_result_cap.get_active() else "all"
        rank_note = "ranked" if self.rank.get_active() else "unranked"
        ctx_note = f" · {len(self.search_context)} context chars" if self.search_context else ""
        self._fill_results(
            rows,
            f"{len(rows)} results · mode {data.get('mode')} · {capped} · {rank_note}{ctx_note}",
        )
        self.view_search_context_btn.set_sensitive(bool(self.search_context) or bool(rows))
        return False

    def view_search_context(self, *_args) -> None:
        if self.search_context:
            show_context_dialog(
                self,
                self.search_context,
                title="Search context window",
                subtitle=f"Query: {self._last_search_query or '(none)'} · {len(self.search_context)} characters",
            )
            return
        query = self.query.get_text().strip() or self._last_search_query
        if not query:
            self.notify("Run a search first")
            return
        self.notify("Building context…")
        mode = self._mode_value(self.search_mode, ask=False)
        scope = "fleet" if self.search_scope.get_selected() == 1 else "local"
        rank = self.rank.get_active()

        def work():
            self._ensure_chat_session()
            limit = self._search_limit()
            return self.client.chat_search(
                query,
                mode=mode,
                scope=scope,
                limit=limit,
                rank=rank,
                restrict_path=self.ask_path_scope or None,
                session_id=self.chat_session_id or None,
                show_all=not rank and not self.use_result_cap.get_active(),
                narrow=False,
                timeout=900 if limit > 1000 else 180,
            )

        def done(data, err) -> bool:
            if err or not data:
                self.notify(f"Context failed: {err or 'no result'}")
                return False
            context = data.get("context") or data.get("assembled_context") or ""
            self.search_context = context
            self.view_search_context_btn.set_sensitive(True)
            show_context_dialog(
                self,
                context,
                title="Search context window",
                subtitle=f"Query: {query} · {len(context)} characters",
            )
            return False

        run_bg(work, done)

    def _fill_results(self, rows: list[dict], meta: str) -> None:
        self.results = rows
        self.results_meta.set_text(meta)
        if hasattr(self, "open_results_btn"):
            self.open_results_btn.set_sensitive(bool(rows))
        if hasattr(self, "view_search_context_btn"):
            self.view_search_context_btn.set_sensitive(
                bool(self.search_context) or bool(rows)
            )
        self._clear_list(self.results_box)
        if not rows:
            if meta:
                self.results_box.append(self._plain_row("No matches."))
            self._show_empty_detail()
            return
        for item in rows:
            self.results_box.append(self._result_row(item))

    @staticmethod
    def _unique_symlink_name(dest_dir: str, filename: str, used: set[str]) -> str:
        base = os.path.basename(filename) or "file"
        name, ext = os.path.splitext(base)
        candidate = base
        n = 2
        while candidate.lower() in used or os.path.lexists(os.path.join(dest_dir, candidate)):
            candidate = f"{name}__{n}{ext}"
            n += 1
        used.add(candidate.lower())
        return candidate

    def open_results_folder(self) -> None:
        rows = list(self.results or [])
        if not rows:
            self.notify("No search results to open")
            return

        def work():
            dest = tempfile.mkdtemp(prefix="marvinos-search-")
            used: set[str] = set()
            linked = 0
            skipped = 0
            for item in rows:
                target = (item.get("host_path") or item.get("path") or "").strip()
                if not target or not os.path.lexists(target):
                    skipped += 1
                    continue
                name = self._unique_symlink_name(
                    dest,
                    item.get("filename") or os.path.basename(target) or "file",
                    used,
                )
                try:
                    os.symlink(target, os.path.join(dest, name))
                    linked += 1
                except OSError:
                    skipped += 1
            return {"dir": dest, "linked": linked, "skipped": skipped}

        def done(data, err) -> bool:
            if err or not data:
                self.notify(f"Open results folder failed: {err}")
                return False
            dest = data.get("dir") or ""
            linked = int(data.get("linked") or 0)
            skipped = int(data.get("skipped") or 0)
            if linked <= 0:
                self.notify("No reachable local paths to link")
                return False
            try:
                subprocess.Popen(["xdg-open", dest], start_new_session=True)
            except OSError as exc:
                self.notify(f"Linked {linked} files in {dest}, but open failed: {exc}")
                return False
            note = f"Opened {linked} linked results"
            if skipped:
                note += f" ({skipped} skipped)"
            self.notify(f"{note} · {dest}")
            return False

        run_bg(work, done)

    def _plain_row(self, text: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(selectable=False)
        label = Gtk.Label(label=text, xalign=0, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        row.set_child(label)
        return row

    def _result_row(self, item: dict) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(12)
        box.set_margin_end(12)
        host_tag = f"[{item['host_name']}] " if item.get("host_name") else ""
        name = Gtk.Label(label=host_tag + (item.get("filename") or "(unnamed)"), xalign=0)
        name.add_css_class("heading")
        path = Gtk.Label(label=item.get("path") or "", xalign=0, wrap=True, selectable=True)
        path.add_css_class("caption")
        path.add_css_class("dim-label")
        summary = Gtk.Label(
            label=item.get("summary") or item.get("snippet") or "No summary yet.",
            xalign=0,
            wrap=True,
        )
        chips = Gtk.Box(spacing=6)
        for source in item.get("sources") or []:
            chips.append(self._chip(str(source)))
        if item.get("content_type"):
            chips.append(self._chip(str(item["content_type"])))
        if item.get("modified_time"):
            chips.append(self._chip(str(item["modified_time"])))
        if item.get("selected"):
            chips.append(self._chip("selected"))
        box.append(name)
        box.append(path)
        box.append(summary)
        box.append(chips)
        if item.get("path") or item.get("host_path"):
            open_btn = Gtk.Button(label="Open on host")
            open_btn.set_halign(Gtk.Align.START)
            open_btn.connect("clicked", lambda _b, current=item: self.open_file(current))
            box.append(open_btn)
        if is_image(item) and item.get("id"):
            picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
            picture.set_size_request(-1, 96)
            thumb = Gtk.Button()
            thumb.set_child(picture)
            thumb.set_tooltip_text("Open on host")
            thumb.connect("clicked", lambda _b, current=item: self.open_file(current))
            box.prepend(thumb)
            self._load_thumb(item["id"], picture)
        row.set_child(box)
        return row

    def _chip(self, text: str) -> Gtk.Widget:
        label = Gtk.Label(label=text)
        label.add_css_class("caption")
        label.add_css_class("chip")
        return label

    def _load_thumb(self, file_id, picture: Gtk.Picture) -> None:
        def work():
            data, _ctype = self.client.bytes(f"/file-api/files/{quote(str(file_id))}/content", timeout=20)
            return data

        def done(data, err):
            if err or not data:
                return False
            try:
                picture.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
            except GLib.Error:
                pass
            return False

        run_bg(work, done)

    def _clear_list(self, box: Gtk.ListBox) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _on_result_selected(self, _box, row) -> None:
        if row is None:
            return
        index = row.get_index()
        if index < 0 or index >= len(self.results):
            return
        item = self.results[index]
        self.render_detail(item)
        if item.get("id"):
            run_bg(
                lambda: self.client.request("GET", f"/file-api/files/{item['id']}", timeout=20),
                lambda data, err, item=item: self._merge_detail(item, data, err),
            )

    def _merge_detail(self, item, data, err) -> bool:
        if err or not data:
            return False
        item.update(data)
        self.render_detail(item)
        return False

    def _show_empty_detail(self) -> None:
        child = self.detail.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.detail.remove(child)
            child = nxt
        label = Gtk.Label(label="Select a result to inspect metadata.", xalign=0)
        label.add_css_class("dim-label")
        self.detail.append(label)

    def render_detail(self, item: dict) -> None:
        child = self.detail.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.detail.remove(child)
            child = nxt
        title = Gtk.Label(label=item.get("filename") or "(unnamed)", xalign=0, wrap=True)
        title.add_css_class("title-2")
        self.detail.append(title)
        if is_image(item) and item.get("id"):
            picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
            picture.set_size_request(-1, 180)
            thumb = Gtk.Button()
            thumb.set_child(picture)
            thumb.set_halign(Gtk.Align.START)
            thumb.set_tooltip_text("Open on host")
            thumb.connect("clicked", lambda *_: self.open_file(item))
            self.detail.append(thumb)
            self._load_thumb(item["id"], picture)
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        fs = item.get("fs") or {}
        owner = "—"
        if fs.get("owner") is not None:
            owner = str(fs.get("owner"))
            if fs.get("uid") is not None:
                owner += f" (uid {fs['uid']})"
        group = "—"
        if fs.get("group") is not None:
            group = str(fs.get("group"))
            if fs.get("gid") is not None:
                group += f" (gid {fs['gid']})"
        perms = f"{fs.get('permissions') or '—'} {fs.get('mode_octal') or ''}".strip()
        size_label = format_bytes(item.get("size"))
        disk_size = fs.get("size_bytes")
        if disk_size is not None and disk_size != item.get("size"):
            size_label += f" · disk {format_bytes(disk_size)}"
        rag = item.get("rag_status") or "—"
        qdrant_id = item.get("qdrant_document_id")
        if qdrant_id:
            rag = f"{rag} · {str(qdrant_id)[:24]}…"
        prompts = (
            f"summary {item.get('summary_prompt_version') or '—'} · "
            f"vision {item.get('vision_prompt_version') or '—'}"
        )
        entities = item.get("visual_entities") or []
        entity_text = (
            "\n".join(
                f"{ent.get('entity_id') or '?'} ({ent.get('kind') or '?'})"
                + (f" — {ent['label']}" if ent.get("label") else "")
                for ent in entities
            )
            or "—"
        )
        rows = [
            ("Path", item.get("path") or "—"),
            ("Host path", item.get("host_path") or "—"),
            ("Type", item.get("content_type") or item.get("mime_type") or "—"),
            ("Size", size_label),
            ("Owner", owner),
            ("Group", group),
            ("Rights", perms or "—"),
            ("Access", access_bits(fs)),
            ("Disk mtime", fs.get("mtime") or "—"),
            ("Indexed mtime", item.get("modified_time") or "—"),
            ("Document date", item.get("document_date") or "—"),
            ("Status", item.get("processing_status") or "—"),
            ("Error", item.get("processing_error") or "—"),
            ("RAG", rag),
            ("Sources", ", ".join(item.get("sources") or []) or "—"),
            ("Relevance", item.get("relevance_score")),
            ("SHA-256", item.get("sha256") or "—"),
            ("Indexed at", item.get("indexed_at") or "—"),
            ("Updated at", item.get("updated_at") or "—"),
            ("Prompts", prompts),
            ("Tags", ", ".join(visible_tags(item.get("tags"))) or "—"),
            ("Entities", entity_text),
        ]
        for index, (key, value) in enumerate(rows):
            key_label = Gtk.Label(label=key, xalign=0)
            key_label.add_css_class("dim-label")
            val = Gtk.Label(label=str(value if value is not None else "—"), xalign=0, wrap=True, selectable=True)
            val.set_hexpand(True)
            grid.attach(key_label, 0, index, 1, 1)
            grid.attach(val, 1, index, 1, 1)
        self.detail.append(grid)
        summary = Gtk.Label(
            label=item.get("summary") or item.get("image_description") or "No summary.",
            xalign=0,
            wrap=True,
            selectable=True,
        )
        self.detail.append(summary)
        fact_title = Gtk.Label(label="Fact card", xalign=0)
        fact_title.add_css_class("heading")
        fact = Gtk.Label(
            label=(item.get("fact_card") or "").strip() or "(no fact card)",
            xalign=0,
            wrap=True,
            selectable=True,
        )
        self.detail.append(fact_title)
        self.detail.append(fact)
        actions = Gtk.Box(spacing=8)
        actions.set_margin_top(8)
        for label, handler in (
            ("Open on host", lambda: self.open_file(item)),
            ("Show in folder", lambda: self.reveal(item)),
            ("Copy path", lambda: self.copy_text(item.get("host_path") or item.get("path") or "")),
            ("Refresh metadata", lambda: self.refresh_meta(item)),
            ("Reprocess", lambda: self.reprocess(item)),
            ("Similar files", lambda: self.similar(item)),
            ("Extracted text", lambda: self.show_text(item)),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, fn=handler: fn())
            actions.append(button)
        self.detail.append(actions)

    def open_file(self, item: dict) -> None:
        candidates = []
        for key in ("host_path", "path"):
            value = str(item.get(key) or "").strip()
            if value and value not in candidates:
                candidates.append(value)
        if not candidates:
            self.notify("No path available for this result")
            return

        for path in candidates:
            local = path[6:] if path.startswith("/host/") else path
            if local.startswith("http://") or local.startswith("https://"):
                try:
                    subprocess.Popen(["xdg-open", local], start_new_session=True)
                    self.notify(f"Opening {local}")
                    return
                except OSError as exc:
                    self.notify(f"Open failed: {exc}")
                    return
            if os.path.isfile(local):
                try:
                    subprocess.Popen(["xdg-open", local], start_new_session=True)
                    self.notify(f"Opening {os.path.basename(local)}")
                    return
                except OSError as exc:
                    self.notify(f"Open failed: {exc}")
                    return

        path = candidates[0]

        def work():
            return self.client.request("POST", "/file-api/open", json_body={"path": path}, timeout=20)

        def done(data, err):
            if err:
                self.notify(f"Open failed: {err}")
            else:
                self.notify(f"Opened on host: {(data or {}).get('path') or item.get('filename') or 'file'}")
            return False

        run_bg(work, done)

    def reveal(self, item: dict) -> None:
        host = item.get("host_path") or ""
        folder = os.path.dirname(host) if host else ""
        if not folder or not os.path.isdir(folder):
            self.notify("Host folder is not available on this machine")
            return
        subprocess.Popen(["xdg-open", folder], start_new_session=True)
        self.notify(f"Opened folder {folder}")

    def copy_text(self, text: str) -> None:
        if not text:
            self.notify("Nothing to copy")
            return
        self.get_clipboard().set(text)
        self.notify("Copied")

    def refresh_meta(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return
        run_bg(
            lambda: self.client.request("GET", f"/file-api/files/{item['id']}"),
            lambda data, err: self._refreshed(item, data, err),
        )

    def _refreshed(self, item, data, err) -> bool:
        if err or not data:
            self.notify(f"Metadata failed: {err}")
            return False
        item.update(data)
        self.render_detail(item)
        self.notify("Metadata refreshed")
        return False

    def reprocess(self, item: dict) -> None:
        path = item.get("path")
        if not path:
            self.notify("No path to reprocess")
            return
        run_bg(
            lambda: self.client.request("POST", "/file-api/ops/reprocess", json_body={"path": path}),
            lambda data, err: self._queued("Reprocess", data, err),
        )

    def similar(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return
        run_bg(
            lambda: self.client.request("GET", f"/file-api/files/{item['id']}/similar-entities", query={"limit": 25}),
            self._show_similar,
        )

    def _show_similar(self, data, err) -> bool:
        if err or not data:
            self.notify(f"Similar files failed: {err}")
            return False
        rows = data.get("results") or []
        self._fill_results(rows, f"{len(rows)} files sharing visual entities")
        return False

    def show_text(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return

        def done(data, err):
            if err or not data:
                self.notify(f"Text failed: {err}")
                return False
            self._text_dialog(item.get("filename") or "Extracted text", data.get("text") or "")
            return False

        run_bg(lambda: self.client.request("GET", f"/file-api/files/{item['id']}/text"), done)

    def _text_dialog(self, title: str, text: str) -> None:
        window = Adw.Window(transient_for=self, modal=True, title=title, default_width=720, default_height=520)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Adw.HeaderBar())
        view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True)
        view.get_buffer().set_text(text or "(no extracted text)")
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(view)
        box.append(scroll)
        window.set_content(box)
        window.present()

    def _queued(self, label, data, err) -> bool:
        if err:
            self.notify(f"{label} failed: {err}")
        else:
            self.notify(f"{label} queued")
        return False

    def _on_rebuild_action(self, _action, param) -> None:
        mode = param.get_string() if param else "fsi"
        dialog = Adw.MessageDialog.new(
            self,
            f"Rebuild {mode}?",
            "Queues indexer work. Existing files stay on disk.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "Rebuild")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def responded(_dlg, response):
            if response == "ok":
                run_bg(
                    lambda: self.client.request("POST", "/file-api/ops/rebuild", json_body={"mode": mode}),
                    lambda data, err: self._queued(f"Rebuild ({mode})", data, err),
                )

        dialog.connect("response", responded)
        dialog.present()

    def show_duplicates(self) -> None:
        run_bg(
            lambda: self.client.request("GET", "/file-api/duplicates", query={"limit": 100}, timeout=60),
            self._duplicates_ready,
        )

    def _duplicates_ready(self, data, err) -> bool:
        if err or not data:
            self.notify(f"Duplicates failed: {err}")
            return False
        groups = data.get("groups") or []
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title=f"Duplicates ({len(groups)})",
            default_width=640,
            default_height=520,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Adw.HeaderBar())
        listing = Gtk.ListBox()
        listing.add_css_class("boxed-list")
        if not groups:
            listing.append(self._plain_row("No duplicate groups."))
        for group in groups:
            names = ", ".join(member.get("filename") or member.get("path") or "?" for member in group.get("files") or [])
            row = Gtk.ListBoxRow()
            label = Gtk.Label(
                label=f"{group.get('count')} copies · {(group.get('sha256') or '')[:12]}…\n{names}",
                xalign=0,
                wrap=True,
                margin_top=8,
                margin_bottom=8,
                margin_start=12,
                margin_end=12,
            )
            row.set_child(label)
            listing.append(row)
        def open_group(_listing, row):
            index = row.get_index()
            if index < 0 or index >= len(groups):
                return
            files = groups[index].get("files") or []
            self._fill_results(files, f"{len(files)} copies of the same content")
            window.close()

        listing.connect("row-activated", open_group)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(listing)
        box.append(scroll)
        window.set_content(box)
        window.present()
        return False

    def show_prefs(self) -> None:
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title="Preferences",
            default_width=560,
            default_height=680,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(Adw.HeaderBar())
        scroll = Gtk.ScrolledWindow(vexpand=True)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        form.set_margin_start(16)
        form.set_margin_end(16)
        form.set_margin_bottom(16)
        diag = Gtk.CheckButton(
            label="Show Ask diagnosis",
            active=bool(self.cfg.get("chat_show_diagnosis")),
        )
        diag.set_tooltip_text(
            "Show Ask mode, source counts, context size, and the packed context sent to the model."
        )
        form.append(diag)
        form.append(Gtk.Label(label="File-api URL", xalign=0))
        file_api_entry = Gtk.Entry(text=self.cfg.get("file_api_url") or "unix:///run/marvinos/file-api.sock")
        form.append(file_api_entry)
        form.append(Gtk.Label(label="Whisper URL", xalign=0))
        whisper_entry = Gtk.Entry(text=self.cfg.get("whisper_url") or "http://127.0.0.1:9000")
        form.append(whisper_entry)
        form.append(Gtk.Label(label="Speech URL", xalign=0))
        speech_entry = Gtk.Entry(text=self.cfg.get("speech_url") or "http://127.0.0.1:8000")
        form.append(speech_entry)
        ollama_entries = append_ollama_server_prefs(form)
        wire_llmworker_deploy_button(
            ollama_entries, parent=self, client=self.client
        )
        append_open_fleet_controls(form, launch=self.show_fleet_controls)
        append_model_prefs(
            form,
            parent=window,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
        )
        window.connect("close-request", lambda *_: self._load_deep_models() or False)

        wake_widgets = append_wake_prefs(
            form,
            self.cfg,
            on_train=lambda count: self.show_wake_train(parent=window, suggested_count=count),
        )
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.set_halign(Gtk.Align.END)

        def on_save(*_args):
            file_api = file_api_entry.get_text().strip().rstrip("/")
            whisper = whisper_entry.get_text().strip().rstrip("/")
            speech = speech_entry.get_text().strip().rstrip("/")
            check = file_api
            if not (
                check.startswith("https://")
                or check.startswith("http://")
                or check.startswith("unix://")
            ):
                self.notify("URL must start with http://, https://, or unix://")
                return
            try:
                ollama_urls = save_ollama_server_prefs(ollama_entries)
            except (OSError, ValueError) as exc:
                self.notify(f"Ollama servers not saved: {exc}")
                return
            self.cfg["api_mode"] = "native"
            self.cfg["file_api_url"] = file_api or "unix:///run/marvinos/file-api.sock"
            self.cfg["whisper_url"] = whisper or "http://127.0.0.1:9000"
            self.cfg["speech_url"] = speech or "http://127.0.0.1:8000"
            save_wake_prefs(self.cfg, wake_widgets)
            self.cfg["chat_show_diagnosis"] = bool(diag.get_active())
            save_config(self.cfg)
            self._apply_diagnosis_visibility()
            wake = str(self.cfg.get("wake_word") or default_wake_word())
            aliases = list(self.cfg.get("wake_aliases") or [])
            self.client = Client.from_config(self.cfg)
            self.client.gpu_lease = self._gpu_lease_id
            self.wake_listen_btn.set_active(bool(self.cfg["wake_listen"]))
            self.wake_word_entry.set_text(wake)
            self._refresh_wake_label()
            if self.cfg["wake_listen"]:
                self._start_wake_listen()
            else:
                self._stop_wake_listen()
            shown = self.cfg["file_api_url"]
            gpu_n = len(getattr(ollama_entries, "gpu_rows", None) or [])
            extra = f" · {len(ollama_urls)} remote Ollama" if ollama_urls else ""
            if gpu_n:
                extra = f" · {gpu_n} local GPU(s)" + extra
            self.notify(
                f"Using {shown} · wake “{wake}” · {len(aliases)} alias(es){extra} · applying…"
            )
            window.close()

            def restart_done(data, err) -> bool:
                if err:
                    self.notify(f"Prefs saved, but GPU/indexer apply failed: {err}")
                else:
                    ollama_units = (data or {}).get("ollama_units") or {}
                    indexers = (data or {}).get("indexer_units") or (data or {}).get("units") or {}
                    active = sum(1 for state in indexers.values() if state == "active")
                    gpu_active = sum(1 for state in ollama_units.values() if state == "active")
                    self.notify(
                        f"Applied ({gpu_active} Ollama worker(s), {active}/{len(indexers)} indexers)"
                    )
                return False

            def apply_work():
                try:
                    return self.client.request(
                        "POST",
                        "/file-api/ops/ollama-gpus",
                        json_body={"restart_indexers": True},
                        timeout=180,
                    )
                except Exception:
                    return self.client.request(
                        "POST",
                        "/file-api/ops/indexer-services",
                        json_body={"action": "restart", "unpause": True},
                        timeout=180,
                    )

            run_bg(apply_work, restart_done)

        save.connect("clicked", on_save)
        form.append(save)
        scroll.set_child(form)
        box.append(scroll)
        window.set_content(box)
        window.present()

    def show_voice_prefs(self) -> None:
        show_voice_prefs(
            self,
            cfg=self.cfg,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
            play_audio=self._play_mp3,
            sample_text=f"Hi, I'm {self._wake_word()}. This is how I sound.",
        )

    def show_search_sound_prefs(self) -> None:
        """Choose the RAG/search working sound and its playback volume."""
        show_sound_prefs(self, cfg=self.cfg, notify=self.notify)

    def show_fleet_controls(self) -> None:
        subprocess.Popen(["marvinos-fleet-controls"], start_new_session=True)

    def _diagnosis_visible(self) -> bool:
        return bool(self.cfg.get("chat_show_diagnosis"))

    def _apply_diagnosis_visibility(self) -> None:
        show = self._diagnosis_visible()
        if getattr(self, "ask_status", None) is not None:
            self.ask_status.set_visible(show)
        if getattr(self, "context_expander", None) is not None and not show:
            self.context_expander.set_visible(False)
        chat = getattr(self, "ask_chat", None)
        if chat is None:
            return
        child = chat.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            last = child.get_last_child()
            while last is not None:
                if isinstance(last, Gtk.Box):
                    btn = last.get_first_child()
                    while btn is not None:
                        if isinstance(btn, Gtk.Button) and btn.get_label() == "View context":
                            btn.set_visible(show)
                        btn = btn.get_next_sibling()
                last = last.get_prev_sibling()
            child = nxt

    def _ensure_chat_session(self) -> str:
        if self.chat_session_id:
            return self.chat_session_id
        try:
            data = self.client.chat_session_create(
                restrict_path=self.ask_path_scope or None,
                assistant_name=self._wake_word(),
                mode=self._mode_value(self.ask_mode, ask=True),
                chat_model=str(self.cfg.get("chat_model") or "") or None,
            )
            self.chat_session_id = str((data or {}).get("id") or "")
            self._refresh_history_list()
        except Exception as exc:  # noqa: BLE001
            self.chat_session_id = ""
            self._ask_log(f"chat-session create failed err={exc}")
        return self.chat_session_id

    def _load_chat_sessions(self) -> None:
        def work():
            listed = self.client.chat_session_list()
            sessions = list((listed or {}).get("sessions") or [])
            if sessions:
                first = str(sessions[0].get("id") or "")
                session = self.client.chat_session_get(first) if first else {}
                return {"sessions": sessions, "session": session}
            created = self.client.chat_session_create(
                restrict_path=self.ask_path_scope or None,
                assistant_name=self._wake_word(),
                mode=self._mode_value(self.ask_mode, ask=True),
                chat_model=str(self.cfg.get("chat_model") or "") or None,
            )
            listed = self.client.chat_session_list()
            return {"sessions": list((listed or {}).get("sessions") or []), "session": created}

        def done(data, err) -> bool:
            if err or not data:
                self._ensure_chat_session()
                return False
            self._fill_history_list(data.get("sessions") or [])
            session = data.get("session") if isinstance(data.get("session"), dict) else {}
            if session.get("id"):
                self._open_session_payload(session)
            else:
                self._ensure_chat_session()
            return False

        run_bg(work, done)

    def _refresh_history_list(self) -> None:
        def work():
            return self.client.chat_session_list()

        def done(data, err) -> bool:
            if err or not data:
                return False
            self._fill_history_list(data.get("sessions") or [])
            return False

        run_bg(work, done)

    def _fill_history_list(self, sessions: list) -> None:
        self._history_loading = True
        child = self.history_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.history_list.remove(child)
            child = nxt
        selected = None
        for row in sessions:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            session_id = str(row["id"])
            title = str(row.get("title") or "New conversation")
            item = Gtk.ListBoxRow()
            item.session_id = session_id
            wrap = Gtk.Box(spacing=6)
            wrap.set_margin_start(8)
            wrap.set_margin_end(6)
            wrap.set_margin_top(6)
            wrap.set_margin_bottom(6)
            label = Gtk.Label(label=title, xalign=0, hexpand=True, wrap=True)
            delete = Gtk.Button(icon_name="user-trash-symbolic")
            delete.set_tooltip_text("Delete this conversation")
            delete.connect("clicked", lambda *_a, sid=session_id: self._delete_conversation(sid))
            wrap.append(label)
            wrap.append(delete)
            item.set_child(wrap)
            self.history_list.append(item)
            if session_id == self.chat_session_id:
                selected = item
        if selected is not None:
            self.history_list.select_row(selected)
        self._history_loading = False

    def _on_history_selected(self, _list, row) -> None:
        if self._history_loading or row is None:
            return
        session_id = str(getattr(row, "session_id", "") or "")
        if not session_id or session_id == self.chat_session_id:
            return
        self._open_conversation(session_id)

    def _open_conversation(self, session_id: str) -> None:
        def work():
            return self.client.chat_session_get(session_id)

        def done(data, err) -> bool:
            if err or not data:
                self.notify(f"Could not open conversation: {err or 'missing'}")
                return False
            self._open_session_payload(data)
            return False

        run_bg(work, done)

    def _open_session_payload(self, session: dict) -> None:
        self.chat_session_id = str(session.get("id") or "")
        self._apply_session_state(session)
        self._rebuild_chat_from_history()
        self._refresh_history_list()

    def _adopt_session_context(
        self, payload: dict | None, question: str, pending: dict | None = None, stored: bool = False
    ) -> bool:
        data = payload if isinstance(payload, dict) else {}
        session = data.get("session") if isinstance(data.get("session"), dict) else None
        new_id = str(data.get("session_id") or (session or {}).get("id") or "")
        if not new_id or new_id == self.chat_session_id:
            return False
        if session is None:
            try:
                session = self.client.chat_session_get(new_id)
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"resume session fetch failed err={exc}")
                return False
        self.chat_session_id = new_id
        self._apply_session_state(session)
        self._rebuild_chat_from_history()
        last_pending = getattr(self, "_history_pending", None)
        # Only reuse the last exchange when the server already stored this turn.
        # A repeated question still gets its own exchange.
        if stored and isinstance(last_pending, dict):
            if isinstance(pending, dict):
                self._drop_deep_confirm()
                files = last_pending.get("files")
                if files is not None:
                    self._clear_list(files)
                expander = last_pending.get("sources_expander")
                if expander is not None:
                    expander.set_visible(False)
                pending.update(last_pending)
        elif question:
            fresh = self._append_exchange(question)
            if isinstance(pending, dict):
                pending.update(fresh)
        if isinstance(pending, dict):
            self._ask_pending = pending
        self._refresh_history_list()
        self.notify("Continuing the earlier conversation")
        return False

    def _apply_session_state(self, session: dict | None) -> None:
        if not isinstance(session, dict):
            return
        history = []
        for turn in session.get("history") or []:
            if not isinstance(turn, dict) or not turn.get("role") or not turn.get("content"):
                continue
            row = {"role": turn.get("role"), "content": turn.get("content")}
            sources = turn.get("sources")
            if isinstance(sources, list) and sources:
                row["sources"] = [src for src in sources if isinstance(src, dict)]
            if isinstance(turn.get("office"), dict):
                row["office"] = turn["office"]
            if isinstance(turn.get("generated"), dict):
                row["generated"] = turn["generated"]
            history.append(row)
        self.ask_history = history
        self.ask_paths = [str(path) for path in (session.get("reuse_paths") or []) if path]
        self.ask_context = str(session.get("reuse_context") or "")
        if getattr(self, "deep_switch", None) is not None:
            self._show_session_models(session)

    def _apply_chat_session(self, data: dict | None) -> None:
        session = (data or {}).get("session") if isinstance(data, dict) else None
        if not isinstance(session, dict) and isinstance(data, dict) and data.get("history") is not None:
            session = data
        if not isinstance(session, dict):
            return
        if session.get("id"):
            self.chat_session_id = str(session.get("id") or self.chat_session_id)
        self._apply_session_state(session)
        self._refresh_history_list()

    def _clear_chat_widgets(self) -> None:
        self._deep_confirm_row = None
        child = self.ask_chat.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.ask_chat.remove(child)
            child = nxt
        self._show_chat_placeholder()

    def _rebuild_chat_from_history(self) -> None:
        self._clear_chat_widgets()
        history = list(self.ask_history)
        self._history_pending = None
        if not history:
            return
        pending = None
        for turn in history:
            role = str(turn.get("role") or "")
            content = str(turn.get("content") or "")
            if role == "user":
                pending = self._append_exchange(content)
                pending["live"] = False
                self._history_pending = pending
            elif role == "assistant":
                if pending is None:
                    pending = self._append_exchange("")
                    pending["live"] = False
                    self._history_pending = pending
                self._reveal_assistant(pending, markup=to_pango(content), text=content)
                if isinstance(turn.get("office"), dict):
                    self._show_office_files(pending, turn["office"], latest=turn is history[-1])
                if isinstance(turn.get("generated"), dict):
                    self._show_office_files(pending, turn["generated"], latest=turn is history[-1])
                sources = turn.get("sources") if isinstance(turn.get("sources"), list) else []
                if sources:
                    self._source_buttons(
                        pending["files"],
                        [src for src in sources if isinstance(src, dict)],
                        expander=pending.get("sources_expander"),
                    )
                pending = None
        if pending is not None:
            pending["answer"].set_text("")
            pending["answer"].set_visible(False)
        last = history[-1]
        if (
            last.get("role") == "assistant"
            and str(last.get("content") or "").startswith("Do you want me to use deep thinking for this?")
            and isinstance(self._history_pending, dict)
        ):
            self._show_deep_confirm(self._history_pending)
        self._reveal_chat()

    def _new_conversation(self) -> None:
        self._end_conversation_mode()
        try:
            data = self.client.chat_session_create(
                restrict_path=self.ask_path_scope or None,
                assistant_name=self._wake_word(),
                mode=self._mode_value(self.ask_mode, ask=True),
                chat_model=str(self.cfg.get("chat_model") or "") or None,
            )
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Could not start a conversation: {exc}")
            return
        self.chat_session_id = str((data or {}).get("id") or "")
        self._chat_current = str((data or {}).get("chat_model") or "")
        self._show_deep_state(False)
        self.ask_history = []
        self.ask_paths = []
        self.ask_context = ""
        self.ask_view.get_buffer().set_text("")
        if getattr(self, "chat_entry", None) is not None:
            self.chat_entry.get_buffer().set_text("")
        self.search_again.set_active(False)
        self.ask_status.set_text("")
        self.ask_steps.set_visible(False)
        self.context_expander.set_visible(False)
        self.context_view.get_buffer().set_text("")
        self.sources_meta.set_text("")
        self._source_rows = []
        self._ask_pending = None
        self._clear_list(self.sources_box)
        self._clear_chat_widgets()
        self._fill_results([], "")
        self._refresh_history_list()
        self.notify("New conversation")

    def _delete_conversation(self, session_id: str) -> None:
        try:
            self.client.chat_session_delete(session_id)
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Could not delete conversation: {exc}")
            return
        if session_id == self.chat_session_id:
            self.chat_session_id = ""
            self._load_chat_sessions()
        else:
            self._refresh_history_list()
        self.notify("Conversation deleted")

    def _buffer_text(self, view: Gtk.TextView) -> str:
        buf = view.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()

    def _ask_buffer_text(self, *, from_voice: bool = False) -> str:
        if from_voice:
            return self._buffer_text(self.ask_view)
        typed = self._buffer_text(self.chat_entry) if getattr(self, "chat_entry", None) is not None else ""
        if typed:
            return typed
        return self._buffer_text(self.ask_view)

    def submit_ask(self, *, from_voice: bool | None = None) -> None:
        if self._ask_busy:
            return
        if from_voice is None:
            from_voice = bool(self._voice_input_pending)
        question = self._ask_buffer_text(from_voice=bool(from_voice))
        if not question:
            return
        self._voice_input_pending = False
        self._ask_from_voice = bool(from_voice)
        self._drop_deep_confirm()
        # A new question must cut off the previous answer, including speech that
        # is still being synthesized.
        self._stop_speech(deaf_seconds=0.0)
        if not from_voice:
            self._speaker_name = ""
        search_again = self.search_again.get_active()
        reuse_paths = [] if search_again else list(self.ask_paths)
        reuse_context = "" if search_again else self.ask_context
        history = [{"role": turn["role"], "content": turn["content"]} for turn in self.ask_history]
        session_id = self._ensure_chat_session()
        mode = self._mode_value(self.ask_mode, ask=True)
        diagnose_unit = self._host_diagnosis_unit
        if diagnose_unit is not None:
            mode = "host-diagnosis"
            self._host_diagnosis_unit = None
        scope = "fleet" if self.ask_scope.get_selected() == 1 else "local"
        self.ask_view.get_buffer().set_text("")
        if getattr(self, "chat_entry", None) is not None:
            self.chat_entry.get_buffer().set_text("")
        self.search_again.set_active(False)
        pending = self._append_exchange(question)
        self._ask_epoch += 1
        epoch = self._ask_epoch
        pending["epoch"] = epoch
        pending["cancelled"] = False
        self._ask_pending = pending
        self._ask_busy = True
        self._last_progress_phrase = ""
        self._ask_log(
            f"request question={question!r} from_voice={bool(from_voice)} scope={scope} "
            f"search_again={search_again} reuse_paths={len(reuse_paths)} "
            f"reuse_context_chars={len(reuse_context)} history_turns={len(history)}"
        )
        pending["status_events"] = []
        pending["ask_request"] = {
            "question": question,
            "mode": mode,
            "scope": scope,
            "limit": 12,
            "search_again": search_again,
            "reuse_paths": list(reuse_paths),
            "reuse_context_chars": len(reuse_context),
            "reuse_context_preview": reuse_context[:2000],
            "history": history,
            "assistant_name": self._wake_word(),
            "from_voice": bool(from_voice),
        }
        self._chat_transcript(
            "request",
            question=question,
            from_voice=bool(from_voice),
            scope=scope,
            mode=mode,
            search_again=search_again,
            reuse_paths=list(reuse_paths),
            reuse_context_chars=len(reuse_context),
            reuse_context_preview=reuse_context[:2000],
            history=history,
            history_turns=len(history),
            epoch=epoch,
            assistant_name=self._wake_word(),
        )
        self.ask_button.set_sensitive(False)
        self.ask_steps.set_visible(True)
        # Arm barge-in only after the triggering utterance has left the mic ring,
        # otherwise Whisper re-hears "Black Box, …" and cancels the Ask immediately.
        now = time.time()
        self._ask_started_at = now
        self._barge_armed_at = now + 2.5
        self._ignore_bursts_before = now
        self._ask_ack_phrase = ""
        self._set_step("search", "Understanding the request…")
        speak_now = bool(from_voice) or self.speak_answer.get_active()

        def work():
            nonlocal session_id
            final = None
            error = None
            prepared_plan = None
            try:
                turn_body = {
                    "question": question,
                    "mode": mode,
                    "scope": scope,
                    "limit": 12,
                    "search_again": search_again,
                    "assistant_name": self._wake_word(),
                    "speaker_name": self._speaker_name if from_voice else None,
                    "restrict_path": self.ask_path_scope or None,
                    "diagnose_unit": diagnose_unit or None,
                }
                prepare_path = (
                    f"/file-api/chat/sessions/{session_id}/prepare"
                    if session_id
                    else "/file-api/chat/prepare"
                )
                prep = self.client.request(
                    "POST",
                    prepare_path,
                    json_body=turn_body,
                    timeout=180,
                ) or {}
            except Exception as exc:  # noqa: BLE001
                prep = {"action": "search", "acknowledgment": ""}
                self._ask_log(f"ask-prepare failed err={exc}")
            if pending.get("cancelled") or epoch != self._ask_epoch:
                return
            action = str(prep.get("action") or "search")
            pending["prepare"] = prep
            resumed_id = str(prep.get("session_id") or session_id or "")
            if resumed_id:
                session_id = resumed_id
            GLib.idle_add(self._adopt_session_context, prep, question, pending, action == "clarify")
            prep_session = prep.get("session") if isinstance(prep.get("session"), dict) else None
            if prep_session is not None:
                GLib.idle_add(self._show_session_models, prep_session)
            if action == "clarify":
                clarify = str(prep.get("clarify_question") or "").strip() or (
                    "What specifically should I look up?"
                )
                GLib.idle_add(
                    self._finish_clarify,
                    question,
                    pending,
                    clarify,
                    epoch,
                    bool(from_voice),
                )
                return
            ack = str(prep.get("acknowledgment") or "").strip()
            if not ack:
                if mode == "web":
                    ack = f"I'll search the web for {question.rstrip('.?!')}."
                elif mode == "rag-web":
                    ack = f"I'll search your files and the web for {question.rstrip('.?!')}."
                else:
                    ack = f"I'll look through your files for {question.rstrip('.?!')}."
            self._ask_ack_phrase = ack
            prepared_plan = prep.get("retrieval_plan") if isinstance(prep.get("retrieval_plan"), dict) else None
            GLib.idle_add(self._show_ask_ack, ack, epoch)
            if speak_now:
                # Acknowledge first, then start retrieval.
                self._speak_blocking(ack)
            if pending.get("cancelled") or epoch != self._ask_epoch:
                return
            GLib.idle_add(self._start_ask_search, epoch)
            try:
                stream_body = {
                    "question": question,
                    "mode": mode,
                    "scope": scope,
                    "limit": 12,
                    "search_again": search_again,
                    "assistant_name": self._wake_word(),
                    "speaker_name": self._speaker_name if from_voice else None,
                    "restrict_path": self.ask_path_scope or None,
                    "diagnose_unit": diagnose_unit or None,
                }
                if prepared_plan:
                    stream_body["retrieval_plan"] = prepared_plan
                stream_path = (
                    f"/file-api/chat/sessions/{session_id}/ask/stream"
                    if session_id
                    else "/file-api/chat/ask/stream"
                )
                for line in self.client.iter_lines(
                    "POST",
                    stream_path,
                    json_body=stream_body,
                    timeout=900,
                    accept="application/x-ndjson",
                ):
                    if pending.get("cancelled") or epoch != self._ask_epoch:
                        self._stop_thinking_sound()
                        return
                    trimmed = line.strip()
                    if not trimmed:
                        continue
                    try:
                        event = json.loads(trimmed)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") == "status":
                        step = event.get("step") or "search"
                        label = event.get("label") or step
                        status_row = {
                            key: event.get(key)
                            for key in (
                                "step",
                                "label",
                                "mode",
                                "sources",
                                "hits",
                                "context_chars",
                                "reused_sources",
                                "reused_context",
                                "retrieval_query",
                                "question_for_retrieval",
                                "fts_tokens",
                                "subject_tokens",
                                "scope",
                            )
                            if event.get(key) is not None
                        }
                        pending.setdefault("status_events", []).append(status_row)
                        if event.get("retrieval_query"):
                            self._ask_log(
                                f"rag-search retrieval_query={event.get('retrieval_query')!r} "
                                f"subject_tokens={event.get('subject_tokens')!r} "
                                f"fts_tokens={event.get('fts_tokens')!r}"
                            )
                            self._chat_transcript(
                                "rag_search",
                                epoch=epoch,
                                question=question,
                                **status_row,
                            )
                        if event.get("tool") in {"deep_thinking", "office"}:
                            GLib.idle_add(self._show_deep_status, label, epoch)
                        else:
                            GLib.idle_add(self._set_step, step, label)
                    elif event.get("type") == "result":
                        if isinstance(event.get("data"), dict):
                            pending["result"] = event["data"]
                        final = event.get("data") or {}
                        # Kill the working bed as soon as RAG returns; do not wait
                        # for the current loop cycle or for answer speech to start.
                        self._stop_thinking_sound()
                    elif event.get("type") == "error":
                        error = event.get("detail") or "Ask failed"
                        self._stop_thinking_sound()
                        break
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
                self._stop_thinking_sound()
            if pending.get("cancelled") or epoch != self._ask_epoch:
                self._stop_thinking_sound()
                return
            if isinstance(final, dict) and str(final.get("local_intent") or "") == "clarify":
                clarify = str(final.get("answer") or "").strip() or (
                    "What specifically should I look up?"
                )
                GLib.idle_add(
                    self._finish_clarify,
                    question,
                    pending,
                    clarify,
                    epoch,
                    bool(from_voice),
                )
                return
            GLib.idle_add(self._finish_ask, question, pending, final, error, epoch)

        threading.Thread(target=work, daemon=True).start()

    def _marvinos_state_dir(self) -> Path:
        path = Path.home() / ".local" / "state" / "marvinos"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _ask_log(self, line: str) -> None:
        """Append one line to ~/.local/state/marvinos/ask.log (for diagnosing wrong answers)."""
        try:
            with open(self._marvinos_state_dir() / "ask.log", "a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        except OSError:
            pass

    def _chat_transcript(self, event: str, **fields) -> None:
        """Append one JSON object to chat-transcript.jsonl (full Q/A diagnostics)."""
        try:
            payload = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "event": event,
                **fields,
            }
            path = self._marvinos_state_dir() / "chat-transcript.jsonl"
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _write_rag_dump(self, *, epoch: int | None, question: str, data: dict, statuses: list) -> str | None:
        """Write a full RAG diagnostic JSON file; return its path."""
        try:
            folder = self._marvinos_state_dir() / "rag-dumps"
            folder.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = folder / f"{stamp}-epoch{epoch or 0}.json"
            results = data.get("results") or []
            selected = set(data.get("selected_paths") or [])
            hits = []
            for row in results:
                if not isinstance(row, dict):
                    continue
                hits.append(
                    {
                        "path": row.get("path"),
                        "filename": row.get("filename"),
                        "selected": bool(row.get("selected") or row.get("path") in selected),
                        "sources": row.get("sources") or [],
                        "fts_score": row.get("fts_score"),
                        "rag_score": row.get("rag_score"),
                        "relevance_score": row.get("relevance_score"),
                        "rationale": row.get("rationale"),
                        "summary": row.get("summary"),
                        "snippet": row.get("snippet"),
                        "mime_type": row.get("mime_type"),
                        "document_date": row.get("document_date"),
                        "modified_time": row.get("modified_time"),
                        "host_name": row.get("host_name"),
                    }
                )
            payload = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "epoch": epoch,
                "question": question,
                "question_for_retrieval": data.get("question_for_retrieval"),
                "retrieval_query": data.get("retrieval_query"),
                "fts_tokens": data.get("fts_tokens") or [],
                "subject_tokens": data.get("subject_tokens") or [],
                "mode": data.get("mode"),
                "scope": data.get("scope"),
                "search_again": data.get("search_again"),
                "local_intent": data.get("local_intent"),
                "reused_sources": data.get("reused_sources"),
                "reused_context": data.get("reused_context"),
                "grounded": data.get("grounded"),
                "answer_model": data.get("answer_model"),
                "citations": data.get("citations") or [],
                "selected_paths": data.get("selected_paths") or [],
                "context_chars": data.get("context_chars"),
                "assembled_context": data.get("assembled_context") or "",
                "answer": data.get("answer") or "",
                "status_events": statuses,
                "hits": hits,
                "hit_count": len(hits),
                "selected_count": len(selected),
            }
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            # Keep the newest dumps only so diagnostics cannot fill the disk.
            dumps = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime)
            for old in dumps[:-40]:
                try:
                    old.unlink()
                except OSError:
                    pass
            return str(path)
        except OSError:
            return None

    @staticmethod
    def _compact_hit(row: dict) -> dict:
        return {
            "path": row.get("path"),
            "filename": row.get("filename"),
            "selected": bool(row.get("selected")),
            "sources": row.get("sources") or [],
            "fts_score": row.get("fts_score"),
            "rag_score": row.get("rag_score"),
            "relevance_score": row.get("relevance_score"),
            "rationale": (row.get("rationale") or "")[:240] or None,
            "summary": (row.get("summary") or "")[:240] or None,
        }

    @staticmethod
    def _repetition_stats(text: str) -> dict:
        """Cheap signal for model answers that restate the same blocks many times."""
        parts = [p.strip() for p in re.split(r"\n{2,}|(?<=[.!?])\s+", text or "") if p.strip()]
        if not parts:
            return {"chunks": 0, "unique": 0, "max_dup": 0}
        counts: dict[str, int] = {}
        for part in parts:
            key = re.sub(r"\s+", " ", part.lower())[:160]
            counts[key] = counts.get(key, 0) + 1
        return {
            "chunks": len(parts),
            "unique": len(counts),
            "max_dup": max(counts.values()) if counts else 0,
        }

    @staticmethod
    def _wav_duration_seconds(path: str) -> float:
        try:
            with wave.open(path, "rb") as handle:
                rate = handle.getframerate() or 1
                return float(handle.getnframes()) / float(rate)
        except (OSError, wave.Error):
            return 0.0

    def _append_exchange(self, question: str) -> dict:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        you = ChatText()
        you.set_text(question)
        you.add_css_class("card")
        you.set_margin_top(6)
        you.set_margin_bottom(6)
        you.set_margin_start(8)
        you.set_margin_end(8)
        answer = ChatText()
        answer.set_text("Thinking…")
        box.append(Gtk.Label(label="You", xalign=0))
        box.append(you)
        role = Gtk.Label(label="Assistant", xalign=0)
        role.set_visible(False)
        box.append(role)
        box.append(answer)
        office_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        office_box.set_visible(False)
        box.append(office_box)
        # Collapsed by default so long source names don't widen the window;
        # expand to a vertical list of Open buttons.
        sources_expander = Gtk.Expander(label="Sources")
        sources_expander.set_hexpand(True)
        sources_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sources_list.set_hexpand(True)
        sources_expander.set_child(sources_list)
        sources_expander.set_visible(False)
        sources_expander.set_expanded(False)
        box.append(sources_expander)
        actions = Gtk.Box(spacing=8)
        view_ctx = Gtk.Button(label="View context")
        view_ctx.set_tooltip_text("Show the exact text passed into the model context window")
        view_ctx.set_sensitive(False)
        view_ctx.set_visible(self._diagnosis_visible())
        actions.append(view_ctx)
        box.append(actions)
        pending = {
            "answer": answer,
            "assistant_label": role,
            "files": sources_list,
            "office": office_box,
            "sources_expander": sources_expander,
            "view_context_btn": view_ctx,
            "actions": actions,
            "context": "",
            "live": True,
        }
        view_ctx.connect(
            "clicked",
            lambda *_a, p=pending: self._view_exchange_context(p),
        )
        if self.ask_placeholder.get_parent() is self.ask_chat:
            self.ask_chat.remove(self.ask_placeholder)
        self.ask_chat.append(box)
        self._reveal_chat()
        return pending

    def _reveal_assistant(self, pending: dict, *, text: str | None = None, markup: str | None = None) -> None:
        label = pending.get("assistant_label")
        if label is not None:
            label.set_visible(True)
        answer = pending.get("answer")
        if answer is None:
            return
        answer.set_visible(True)
        if markup:
            try:
                answer.set_use_markup(True)
                answer.set_markup(markup)
                return
            except GLib.Error:
                pass
        if text is not None:
            answer.set_use_markup(False)
            answer.set_text(text)

    def _set_step(self, step: str, label: str) -> bool:
        self.ask_steps.set_visible(True)
        current = ASK_STEPS.index(step) if step in ASK_STEPS else -1
        for index, name in enumerate(ASK_STEPS):
            widget = self.step_labels[name]
            widget.remove_css_class("accent")
            widget.remove_css_class("dim-label")
            if index == current:
                widget.add_css_class("accent")
            elif current >= 0 and index < current:
                pass
            else:
                widget.add_css_class("dim-label")
        self.ask_step_text.set_text(label)
        pending = self._ask_pending
        if pending and pending.get("live"):
            pending["answer"].set_use_markup(False)
            # Keep the intelligent acknowledgment visible while retrieval runs.
            shown = (getattr(self, "_ask_ack_phrase", "") or "").strip() or (label or "Thinking…")
            pending["answer"].set_text(shown)
        return False

    def _show_deep_status(self, label: str, epoch: int) -> bool:
        if epoch != self._ask_epoch or not self._ask_busy:
            return False
        self._ask_ack_phrase = label
        return self._set_step("answer", label)

    def _show_ask_ack(self, phrase: str, epoch: int) -> bool:
        """Show the intelligent acknowledgment before retrieval starts."""
        if epoch != self._ask_epoch or not self._ask_busy:
            return False
        self._ask_ack_phrase = phrase
        self._last_progress_phrase = phrase
        self._set_step("search", phrase or "Searching files…")
        pending = self._ask_pending
        if pending and pending.get("live") and phrase:
            pending["answer"].set_use_markup(False)
            pending["answer"].set_text(phrase)
        return False

    def _start_ask_search(self, epoch: int) -> bool:
        """Start the search bed only after the request has been acknowledged."""
        if epoch != self._ask_epoch or not self._ask_busy:
            return False
        self._start_thinking_sound()
        return False

    def _finish_clarify(
        self,
        question: str,
        pending: dict,
        clarify: str,
        epoch: int,
        from_voice: bool,
    ) -> bool:
        """Ask a question back and wait; do not start RAG yet."""
        if pending.get("cancelled") or epoch != self._ask_epoch:
            return False
        self._stop_thinking_sound()
        self._ask_busy = False
        self.ask_button.set_sensitive(True)
        pending["live"] = False
        self._reveal_assistant(pending, text=clarify)
        if isinstance(pending.get("prepare"), dict):
            self._apply_chat_session(pending.get("prepare"))
        for source in (pending.get("result"), pending.get("prepare")):
            tool_call = source.get("tool_call") if isinstance(source, dict) else None
            if isinstance(tool_call, dict) and tool_call.get("confirm"):
                self._show_deep_confirm(pending)
                break
        if not self.ask_history or self.ask_history[-1].get("content") != clarify:
            self.ask_history.append({"role": "user", "content": question})
            self.ask_history.append({"role": "assistant", "content": clarify})
            self.ask_paths = []
            self.ask_context = ""
        self.ask_status.set_text(clarify)
        self._ask_from_voice = False
        self._reveal_chat()
        self._ask_log(f"clarify question={question!r} follow_up={clarify!r}")
        if from_voice:
            threading.Thread(
                target=self._clarify_voice_followup,
                args=(clarify,),
                daemon=True,
            ).start()
        elif self.speak_answer.get_active():
            self._schedule_ask_received_ack(clarify)
        return False

    def _clarify_voice_followup(self, clarify: str) -> None:
        """Speak the clarifying question, then listen for the answer without a wake word."""
        self._wake_busy = True
        self._clarify_listen = True
        try:
            self._speak_blocking(clarify)
            self._mute_speakers()
            self._set_wake_status("Listening for the missing detail…")
            reply = self._capture_command_text(max_seconds=10.0, require_speech=True)
            reply = strip_any_wake_word(reply, self._wake_keywords()) if reply else ""
            if not content_words(reply):
                self._set_wake_status("Still need a clearer request")
                return
            deep_reply = "deep thinking" in clarify.lower() and parse_yes_no(reply) != ""
            if not deep_reply and self._judge_conversation_end(reply):
                self._conversation_open = False
                GLib.idle_add(self._show_closing_utterance, reply)
                self._set_wake_status("Conversation ended")
                self._restore_speakers()
                self._speak_blocking("Alright.")
                return
            GLib.idle_add(self._apply_wake_command, reply)
        finally:
            self._restore_speakers()
            self._clarify_listen = False
            if not self._ask_busy:
                self._wake_busy = False
                self._release_gpu_session_if_listening()

    def _speak_blocking(self, text: str) -> None:
        """Synthesize and play a short phrase, waiting until playback finishes."""
        spoken = speakable(text)
        if not spoken:
            return
        answer_still_playing = self._answer_playing()
        self._speaking = True
        try:
            audio = synthesize_pref(self.client, spoken, self.cfg)
            if not audio:
                return
            done = threading.Event()
            self._play_tts_audio(audio, role="status", on_done=done.set)
            done.wait(timeout=30)
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"speak-blocking failed err={exc}")
        finally:
            self._speaking = bool(answer_still_playing and self._answer_playing())
            self._deaf_wake_for(0.4)

    def _schedule_ask_received_ack(self, phrase: str | None = None) -> None:
        """Speak the prepared acknowledgment. The thinking bed may already be playing."""
        phrase = (phrase or self._ask_ack_phrase or "").strip()
        if not phrase:
            return
        self._last_progress_phrase = phrase
        epoch = self._ask_epoch

        def work():
            time.sleep(0.5)
            if (
                not self._ask_busy
                or epoch != self._ask_epoch
                or (self._ask_pending or {}).get("cancelled")
            ):
                return None
            try:
                return synthesize_pref(self.client, phrase, self.cfg)
            except Exception as exc:  # noqa: BLE001
                return exc

        def done(audio, err) -> bool:
            if (
                not self._ask_busy
                or epoch != self._ask_epoch
                or (self._ask_pending or {}).get("cancelled")
            ):
                return False
            if err or isinstance(audio, Exception) or not audio:
                detail = str(err or audio or "speech failed")
                self._speech_log("ask-ack", False, detail)
                return False
            opts = voice_options(self.cfg)
            self._speech_log(
                "ask-ack", True, f"{phrase!r} voice={opts.get('voice')!r} bytes={len(audio)}"
            )
            self._ask_log(f"ask-ack spoken phrase={phrase!r} voice={opts.get('voice')!r}")
            self._play_tts_audio(audio, role="status")
            return False

        run_bg(work, done)

    def _finish_ask(self, question, pending, data, error, epoch=None) -> bool:
        if pending.get("cancelled") or (
            epoch is not None and epoch != self._ask_epoch
        ):
            pending["live"] = False
            self._ask_log(f"ask superseded/cancelled question={question!r}")
            self._chat_transcript(
                "cancelled",
                question=question,
                epoch=epoch,
                pending_epoch=pending.get("epoch"),
            )
            return False
        if self._ask_pending is not pending:
            pending["live"] = False
            return False
        self._ask_busy = False
        self.ask_button.set_sensitive(True)
        pending["live"] = False
        # Keyword (voice) requests are always spoken; typed asks follow the Speak setting.
        was_voice = bool(self._ask_from_voice)
        speak_now = was_voice or self.speak_answer.get_active()
        self._ask_from_voice = False
        if error or not data:
            self._stop_thinking_sound()
            self._reveal_assistant(pending, text=f"Ask failed: {error or 'no result'}")
            self.ask_status.set_text(f"Ask failed: {error or 'no result'}")
            self._chat_transcript(
                "error",
                question=question,
                error=str(error or "no result"),
                epoch=epoch,
            )
            self._reveal_chat()
            return False
        if data.get("session_id") and str(data.get("session_id")) != self.chat_session_id:
            self._adopt_session_context(data, question, pending, stored=True)
        used = data.get("sources") if isinstance(data.get("sources"), list) else None
        if used is None:
            used = selected_sources(data)
            mentioned = filenames_in_text(answer := (data.get("answer") or "(empty answer)"), used)
            used = mentioned or used
        else:
            answer = data.get("answer") or "(empty answer)"
            used = [row for row in used if isinstance(row, dict)]
        self._reveal_assistant(pending, markup=to_pango(answer), text=answer)
        if isinstance(data.get("office"), dict):
            self._show_office_files(pending, data["office"], latest=True)
        if isinstance(data.get("generated"), dict):
            self._show_office_files(pending, data["generated"], latest=True)
        self._source_buttons(
            pending["files"],
            used,
            expander=pending.get("sources_expander"),
        )
        if data.get("session"):
            self._apply_chat_session(data)
        else:
            self.ask_history.append({"role": "user", "content": question})
            self.ask_history.append({"role": "assistant", "content": answer})
            intent = data.get("local_intent")
            # Only file answers carry sources/context into the next question. Health checks,
            # opened files and chit-chat must not leak their text into an unrelated question.
            if intent in ("health", "chat", "clarify", "show_all", "show_results", "office", "generate"):
                if intent in ("health", "chat", "clarify"):
                    self.ask_paths = []
                    self.ask_context = ""
            else:
                self.ask_paths = data.get("selected_paths") or [row.get("path") for row in used if row.get("path")]
                self.ask_context = data.get("assembled_context") or ""
        intent = data.get("local_intent")
        context = data.get("assembled_context") or ""
        chars = data.get("context_chars") if data.get("context_chars") is not None else len(context)
        pending["context"] = context
        view_btn = pending.get("view_context_btn")
        if view_btn is not None:
            view_btn.set_sensitive(True)  # always viewable; explains when no files were used
        self.context_expander.set_label(f"Context sent to model ({chars} chars)")
        self.context_expander.set_visible(self._diagnosis_visible())
        self.context_view.get_buffer().set_text(context or "(no file context for this answer)")
        rep = self._repetition_stats(answer)
        statuses = list(pending.get("status_events") or [])
        dump_path = self._write_rag_dump(
            epoch=epoch, question=question, data=data, statuses=statuses
        )
        retrieval_query = data.get("retrieval_query")
        self._ask_log(
            f"answer question={question!r} intent={intent or 'files'} "
            f"retrieval_query={retrieval_query!r} "
            f"reused_context={bool(data.get('reused_context'))} "
            f"sources={len(used)} context_chars={chars} answer_chars={len(answer)} "
            f"rep_chunks={rep['chunks']} rep_unique={rep['unique']} rep_max_dup={rep['max_dup']} "
            f"rag_dump={dump_path!r} answer={answer[:120]!r}"
        )
        all_hits = [self._compact_hit(row) for row in (data.get("results") or []) if isinstance(row, dict)]
        self._chat_transcript(
            "answer",
            question=question,
            answer=answer,
            intent=intent or "files",
            reused_context=bool(data.get("reused_context")),
            reused_sources=bool(data.get("reused_sources")),
            grounded=data.get("grounded"),
            sources=len(used),
            context_chars=chars,
            assembled_context=context,
            mode=data.get("mode"),
            scope=data.get("scope"),
            search_again=data.get("search_again"),
            answer_model=data.get("answer_model"),
            retrieval_query=retrieval_query,
            question_for_retrieval=data.get("question_for_retrieval"),
            fts_tokens=data.get("fts_tokens") or [],
            subject_tokens=data.get("subject_tokens") or [],
            citations=data.get("citations") or [],
            speak_now=bool(speak_now),
            from_voice=bool(was_voice),
            epoch=epoch,
            repetition=rep,
            selected_paths=list(data.get("selected_paths") or []),
            selected_hits=[self._compact_hit(row) for row in used],
            all_hits=all_hits,
            status_events=statuses,
            ask_request=pending.get("ask_request"),
            rag_dump_path=dump_path,
        )
        reuse = []
        if data.get("reused_context"):
            reuse.append("kept context")
        elif data.get("reused_sources"):
            reuse.append("reused sources")
        extra = f" · {', '.join(reuse)}" if reuse else ""
        if intent == "health":
            status_extra = " · health check"
        elif intent == "open":
            opened = data.get("opened_path") or (self.ask_paths[0] if self.ask_paths else "")
            status_extra = f" · opened {os.path.basename(opened)}" if opened else " · open request"
            if opened:
                self.notify(f"Opened {os.path.basename(opened)}")
        else:
            status_extra = ""
        self.ask_status.set_text(
            f"mode {data.get('mode')} · {len(used)} source(s) · {chars} context chars{extra}{status_extra}"
        )
        self._set_step("answer", f"Done · {len(self.ask_paths)} source(s) · {chars} chars")
        self._stop_thinking_sound()
        if speak_now:
            self._play_answer(answer, reason="keyword request" if was_voice else "reply")
        if was_voice and self.cfg.get("wake_listen", True):
            self._conversation_open = True
            self._set_wake_status("In conversation — speak anytime")
        self._refresh_history_list()
        self.sources_meta.set_text(f"{len(used)} source file(s) used for this answer")
        self._source_rows = used
        self._clear_list(self.sources_box)
        for item in used:
            self.sources_box.append(self._result_row(item))
        self._reveal_chat()
        hit_rows = all_hits or used
        self._fill_results(
            hit_rows,
            f"{len(hit_rows)} search hit(s) · ask mode {data.get('mode')}",
        )
        if intent in ("show_all", "show_results") and hit_rows:
            self.open_results_folder()
        return False

    def _show_office_files(self, pending: dict, office: dict, *, latest: bool = False) -> None:
        box = pending.get("office")
        if box is None:
            return
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        files = [f for f in office.get("files") or [] if isinstance(f, dict) and f.get("path")]
        for item in files:
            path = str(item["path"])
            name = str(item.get("name") or os.path.basename(path))
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.add_css_class("card")
            preview = str(item.get("preview") or "")
            if not preview and str(item.get("kind") or "") == "image":
                preview = path
            if preview and os.path.isfile(preview) and preview.lower().endswith((".png", ".jpg", ".jpeg")):
                picture = Gtk.Picture.new_for_filename(preview)
                picture.set_can_shrink(True)
                picture.set_size_request(-1, 260)
                picture.set_halign(Gtk.Align.START)
                picture.set_tooltip_text(f"Preview of {name}")
                click = Gtk.GestureClick()
                click.connect("released", lambda *_a, p=path: self.open_file({"path": p}))
                picture.add_controller(click)
                card.append(picture)
            row = Gtk.Box(spacing=8)
            open_btn = Gtk.Button(label=f"Open {name}")
            open_btn.add_css_class("suggested-action")
            open_btn.set_tooltip_text(path)
            open_btn.connect("clicked", lambda _b, p=path: self.open_file({"path": p}))
            row.append(open_btn)
            folder_btn = Gtk.Button(label="Open folder")
            folder_btn.connect("clicked", lambda _b, p=path: self._open_office_folder(p))
            row.append(folder_btn)
            card.append(row)
            box.append(card)
        reply = str(office.get("track_changes_reply") or "")
        if reply and latest and files:
            track = Gtk.Button(label="Redo with tracked changes")
            track.set_halign(Gtk.Align.START)

            def redo(button, text=reply):
                if self._ask_busy:
                    return
                button.set_sensitive(False)
                self._answer_deep_confirm(text)

            track.connect("clicked", redo)
            box.append(track)
        box.set_visible(bool(files))

    def _open_office_folder(self, path: str) -> None:
        folder = os.path.dirname(path)
        try:
            subprocess.Popen(["xdg-open", folder], start_new_session=True)
        except OSError as exc:
            self.notify(f"Open failed: {exc}")

    def _source_buttons(
        self,
        box: Gtk.Box,
        sources: list[dict],
        *,
        expander: Gtk.Expander | None = None,
    ) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        shown = sources[:8]
        if expander is not None:
            expander.set_label(
                f"Sources ({len(shown)})" if shown else "Sources"
            )
            expander.set_visible(bool(shown))
            expander.set_expanded(bool(shown))
        else:
            box.set_visible(bool(shown))
        for src in shown:
            name = str(src.get("filename") or src.get("title") or src.get("path") or "file")
            target = str(src.get("host_path") or src.get("path") or src.get("url") or "")
            button = Gtk.Button()
            button.set_halign(Gtk.Align.FILL)
            button.set_hexpand(True)
            label = Gtk.Label(
                label=f"Open {name}",
                xalign=0,
                hexpand=True,
                ellipsize=Pango.EllipsizeMode.MIDDLE,
            )
            label.set_max_width_chars(48)
            button.set_child(label)
            button.set_tooltip_text(target or name)
            button.connect("clicked", lambda _b, item=src: self.open_file(item))
            box.append(button)

    def _on_source_selected(self, _box, row) -> None:
        if row is None:
            return
        index = row.get_index()
        if index < 0 or index >= len(self._source_rows):
            return
        item = self._source_rows[index]
        self.render_detail(item)
        if item.get("id"):
            run_bg(
                lambda: self.client.request("GET", f"/file-api/files/{item['id']}", timeout=20),
                lambda data, err, item=item: self._merge_detail(item, data, err),
            )

    def _reveal_chat(self) -> None:
        def jump() -> bool:
            adj = self.ask_chat_scroll.get_vadjustment()
            adj.set_value(adj.get_upper())
            return False

        GLib.idle_add(jump)

    def _view_exchange_context(self, pending: dict) -> None:
        context = pending.get("context") or ""
        if not context:
            context = (
                "(No file context for this answer: it was answered without searching your files, "
                "for example a system status check or a general question.)"
            )
        show_context_dialog(
            self,
            context,
            title="Ask context window",
            subtitle=f"{len(context)} characters passed to the model",
        )

    def _copy_context(self, *_args) -> None:
        buf = self.context_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        if not text or text == "(empty context)":
            self.notify("No context to copy")
            return
        self.copy_text(text)
        self.notify("Context copied")

    def _dictation_in_progress(self) -> bool:
        return dictation_active()

    def _notify_dictation_busy(self) -> None:
        self.notify("MarvinOS Voice is dictating")

    def _on_voice_toggled(self, button) -> None:
        if self._voice_hold:
            return
        if button.get_active():
            if self._dictation_in_progress():
                self._voice_hold = True
                button.set_active(False)
                self._voice_hold = False
                button.set_label("Voice")
                self._notify_dictation_busy()
                return
            try:
                self._start_recording()
            except Exception as exc:  # noqa: BLE001 — mic/tool failures stay on screen
                self._voice_hold = True
                button.set_active(False)
                self._voice_hold = False
                button.set_label("Voice")
                self.notify(f"Microphone failed: {exc}")
                return
            button.set_label("Stop")
            self.notify("Listening… click Stop when you are done")
            return
        button.set_label("Voice")
        self._stop_recording()

    def _wake_word(self) -> str:
        return str(self.cfg.get("wake_word") or default_wake_word()).strip() or default_wake_word()

    def _wake_aliases(self) -> list[str]:
        aliases = self.cfg.get("wake_aliases") or []
        if not isinstance(aliases, list):
            return []
        return [str(item).strip() for item in aliases if str(item).strip()]

    def _wake_keywords(self) -> list[str]:
        primary = self._wake_word()
        return [primary, *[alias for alias in self._wake_aliases() if alias.lower() != primary.lower()]]

    def _normalize_alias_list(self, values: list[str], primary: str | None = None) -> list[str]:
        return normalize_aliases(values, primary or self._wake_word())

    def _set_speak_replies(self, on: bool) -> None:
        """Single source of truth for 'speak every reply': saved config, ☰ menu, Speak box."""
        on = bool(on)
        self.cfg["speak_replies"] = on
        save_config(self.cfg)
        if getattr(self, "_speak_action", None) is not None:
            self._speak_action.set_state(GLib.Variant.new_boolean(on))
        box = getattr(self, "speak_answer", None)
        if box is not None and box.get_active() != on:
            box.handler_block_by_func(self._on_speak_toggled)
            box.set_active(on)
            box.handler_unblock_by_func(self._on_speak_toggled)
        self.notify(f"Speak replies {'on' if on else 'off'}")

    def _on_speak_toggled(self, button) -> None:
        self._set_speak_replies(button.get_active())

    def _on_speak_menu(self, action, _param) -> None:
        current = bool(action.get_state().get_boolean())
        self._set_speak_replies(not current)

    def _speak_preview(
        self,
        voice: str | None,
        *,
        speed: int | None = None,
        pitch: int | None = None,
        speaker: int | None = None,
    ) -> None:
        """Speak a short sample with the given voice (Preferences → Test voice)."""
        sample = f"Hi, I'm {self._wake_word()}. This is how I sound."
        # Apply the dialog selection into live cfg so Test matches what Save would use.
        if voice is not None:
            self.cfg["voice_id"] = str(voice).strip()
        if speed is not None:
            self.cfg["voice_speed"] = int(speed)
        if pitch is not None:
            self.cfg["voice_pitch"] = int(pitch)
        if speaker is not None:
            self.cfg["voice_speaker"] = int(speaker)
        opts = voice_options(
            self.cfg, voice=voice, speed=speed, pitch=pitch, speaker=speaker, reload=False
        )

        def work():
            return synthesize_pref(
                self.client,
                sample,
                self.cfg,
                voice=voice,
                speed=speed,
                pitch=pitch,
                speaker=speaker,
                reload=False,
            )

        def done(audio, err):
            if err or not audio:
                self._speech_failed("voice test", str(err or "empty audio"))
                return False
            self._speech_log(
                "voice test", True, f"{len(audio)} bytes voice={opts.get('voice')!r}"
            )
            self._play_tts_audio(audio, role="answer")
            return False

        run_bg(work, done)

    def _on_wake_listen_toggled(self, button) -> None:
        self.cfg["wake_listen"] = button.get_active()
        if not str(self.cfg.get("wake_word") or "").strip():
            self.cfg["wake_word"] = default_wake_word()
        save_config(self.cfg)
        if self.cfg["wake_listen"]:
            self._start_wake_listen()
            self.notify(f"Always listening for “{self._wake_word()}”")
        else:
            self._end_conversation_mode()
            self._stop_wake_listen()
            self._refresh_wake_label()
            self.notify("Wake listening off")

    def _apply_wake_settings(self) -> None:
        wake = self.wake_word_entry.get_text().strip() or default_wake_word()
        self.wake_word_entry.set_text(wake)
        self.cfg["wake_word"] = wake
        # Explicit settings save — never treat this as a live hostname follow.
        self.cfg["wake_word_defaulted_from_hostname"] = False
        self.cfg["wake_listen"] = self.wake_listen_btn.get_active()
        save_config(self.cfg)
        self._wake_spotter.set_keywords(self._wake_keywords())
        if self.cfg["wake_listen"]:
            # Restart so a changed wake word / templates are picked up cleanly.
            self._stop_wake_listen()
            self._wake_thread = None
            self._start_wake_listen()
            self.notify(f"Listening for “{wake}”")
        else:
            self._end_conversation_mode()
            self._release_gpu_session()
            self._stop_wake_listen()
            self._refresh_wake_label()
            self.notify(f"Wake word saved as “{wake}” (listening off)")

    def _refresh_wake_label(self, detail: str | None = None) -> None:
        aliases = self._wake_aliases()
        if detail:
            text = detail
        elif not self.cfg.get("wake_listen", True) and not getattr(
            self, "_wake_listen_forced", False
        ):
            text = "Wake listen off"
        elif self._conversation_open:
            text = "In conversation — speak anytime"
        elif aliases:
            text = f"Listening for “{self._wake_word()}” (+{len(aliases)} alias{'es' if len(aliases) != 1 else ''})…"
        else:
            text = f"Listening for “{self._wake_word()}”…"
        self.wake_label.set_text(text)
        if getattr(self, "wake_status_main", None) is not None:
            self.wake_status_main.set_text(text)
        if getattr(self, "wake_aliases_label", None) is not None:
            templates = 0
            try:
                templates = int(self._wake_spotter.template_count)
            except Exception:
                templates = 0
            bits = []
            if templates:
                bits.append(
                    f"{templates} voice template{'s' if templates != 1 else ''} (primary)"
                )
            else:
                bits.append("No voice templates yet — use Train voice…")
            if aliases:
                bits.append("Whisper aliases: " + ", ".join(aliases))
            else:
                bits.append("Whisper fallback aliases: none")
            self.wake_aliases_label.set_text(" · ".join(bits))
        if getattr(self, "wake_listen_btn", None) is not None:
            desired = bool(self.cfg.get("wake_listen", True))
            if self.wake_listen_btn.get_active() != desired:
                self.wake_listen_btn.handler_block_by_func(self._on_wake_listen_toggled)
                self.wake_listen_btn.set_active(desired)
                self.wake_listen_btn.handler_unblock_by_func(self._on_wake_listen_toggled)
        if getattr(self, "wake_word_entry", None) is not None:
            current = self.wake_word_entry.get_text().strip()
            wanted = self._wake_word()
            if current != wanted and not self.wake_word_entry.has_focus():
                self.wake_word_entry.set_text(wanted)

    def _set_wake_status(self, detail: str) -> None:
        GLib.idle_add(self._refresh_wake_label, detail)

    def _start_wake_listen(self, force: bool = False) -> None:
        if not force and not self.cfg.get("wake_listen", True):
            self._stop_wake_listen()
            self._refresh_wake_label()
            return
        self._wake_listen_forced = bool(force and not self.cfg.get("wake_listen", True))
        if self._wake_thread is not None and self._wake_thread.is_alive() and not self._wake_stop.is_set():
            self._refresh_wake_label()
            return
        self._wake_stop.set()
        if self._wake_thread is not None and self._wake_thread.is_alive():
            self._wake_thread.join(timeout=1.5)
        if self._wake_ring is not None:
            self._wake_ring.stop()
            self._wake_ring = None
        kill_orphaned_recorders()
        self._wake_spotter.set_keywords(self._wake_keywords())
        self._wake_stop.clear()
        if self.cfg.get("echo_cancel", True):
            # Cancels our own speech from the mic. Follows the desktop's output; never changes it.
            try:
                echo_cancel_start()
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                echo_cancel_stop()
            except Exception:  # noqa: BLE001
                pass
        # The canceller makes speech much quieter; pick the burst gate to match.
        self._wake_abs_min = gate_abs_min(bool(echo_cancel_source()))
        self._wake_ring = MicRingBuffer(seconds=RING_SECONDS)
        self._wake_ring.start()
        self._wake_thread = threading.Thread(target=self._wake_loop, daemon=True)
        self._wake_thread.start()
        self._refresh_wake_label()
        if not self._echo_follow_id:
            self._echo_follow_id = GLib.timeout_add_seconds(2, self._echo_follow_tick)

    def _echo_follow_tick(self) -> bool:
        """Rebuild the canceller when the desktop's output or mic changes (e.g. HDMI <-> S/PDIF)."""
        alive = self._wake_thread is not None and self._wake_thread.is_alive() and not self._wake_stop.is_set()
        if not alive:
            self._echo_follow_id = 0
            return False
        if self.cfg.get("echo_cancel", True) and echo_cancel_routing_changed():
            forced = bool(getattr(self, "_wake_listen_forced", False))
            self._stop_wake_listen()
            self._wake_thread = None
            self._start_wake_listen(force=forced)
            self.notify("Output changed: echo cancellation now follows it")
        return True

    def _stop_wake_listen(self) -> None:
        self._wake_listen_forced = False
        self._wake_stop.set()
        self._restore_speakers()
        if self._wake_thread is not None and self._wake_thread.is_alive():
            self._wake_thread.join(timeout=2.0)
        if self._wake_ring is not None:
            self._wake_ring.stop()
            self._wake_ring = None
        kill_orphaned_recorders()
        try:
            echo_cancel_stop()  # restore the original default output, unload the canceller
        except Exception:  # noqa: BLE001
            pass

    def _on_close_request(self, *_args) -> bool:
        # Kill every mpv/espeak child we started — otherwise speech keeps
        # playing after the window is gone.
        self._release_gpu_session()
        self._end_conversation_mode()
        self._stop_speech(deaf_seconds=0.0)
        self._stop_thinking_sound()
        self._stop_wake_listen()
        kill_orphaned_tts_players()
        if self._record_proc is not None:
            _stop_process(self._record_proc, grace=0.5)
            self._record_proc = None
        return False

    def _mute_speakers(self) -> None:
        if echo_cancel_active():
            return  # the canceller removes our playback from the mic; no need to silence speakers
        if sink_is_muted():
            self._wake_muted_by_us = False
            return
        set_sink_mute(True)
        self._wake_muted_by_us = True
        self._stop_speech(deaf_seconds=0.0)

    def _restore_speakers(self) -> None:
        if self._wake_muted_by_us:
            set_sink_mute(False)
            self._wake_muted_by_us = False

    def _stop_speech(self, *, deaf_seconds: float = 0.4) -> None:
        """Hard-stop TTS so barge-in can take the mic immediately."""
        self._speech_id = int(getattr(self, "_speech_id", 0) or 0) + 1
        self._speech_pending = False
        self._held_tts = None
        proc = self._speech_proc
        self._speech_proc = None
        status = self._status_speech_proc
        self._status_speech_proc = None
        self._speaking = False
        paused = bool(getattr(self, "_speech_paused", False))
        self._speech_paused = False
        for item in (proc, status):
            if item is None:
                continue
            try:
                if paused or item.poll() is None:
                    set_player_silenced(item, False)
                    item.send_signal(signal.SIGCONT)
            except OSError:
                pass
            if item.poll() is None:
                try:
                    item.terminate()
                    item.wait(timeout=0.8)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        item.kill()
                    except OSError:
                        pass
        if deaf_seconds > 0:
            self._deaf_wake_for(deaf_seconds)

    def _answer_playing(self) -> bool:
        """True while the final answer is speaking or still being synthesized."""
        return bool(self._speaking) or bool(getattr(self, "_speech_pending", False)) or (
            self._speech_proc is not None and self._speech_proc.poll() is None
        )

    def _tts_playing(self) -> bool:
        return self._answer_playing() or (
            self._status_speech_proc is not None and self._status_speech_proc.poll() is None
        )

    def _own_audio_active(self) -> bool:
        """True while Chat is making sound the mic could hear as a wake word."""
        if self._tts_playing():
            return True
        if time.time() < self._wake_deaf_until:
            return True
        if self._thinking_proc is not None and self._thinking_proc.poll() is None:
            return True
        return False

    def _deaf_wake_for(self, seconds: float) -> None:
        until = time.time() + max(0.0, float(seconds))
        if until > self._wake_deaf_until:
            self._wake_deaf_until = until

    def _speech_in_ring(self, ring: MicRingBuffer) -> bool:
        try:
            samples = ring.snapshot(0.45)
            if samples is None or getattr(samples, "size", 0) < 800:
                return False
            energy = samples.astype("float64")
            rms = float((energy * energy).mean() ** 0.5)
            return rms >= 180.0
        except Exception:
            return False

    def _pause_answer_speech(self) -> bool:
        if getattr(self, "_speech_paused", False):
            return True
        proc = self._speech_proc
        pending = bool(getattr(self, "_speech_pending", False))
        if (proc is None or proc.poll() is not None) and not pending:
            return False
        if proc is not None and proc.poll() is None:
            # Mute first so the speakers stop immediately; SIGSTOP then holds the place.
            set_player_silenced(proc, True)
            try:
                proc.send_signal(signal.SIGSTOP)
            except OSError:
                set_player_silenced(proc, False)
                return False
        self._speech_paused = True
        self._set_wake_status("Paused — listening…")
        return True

    def _resume_answer_speech(self) -> None:
        was_paused = bool(getattr(self, "_speech_paused", False))
        self._speech_paused = False
        if not was_paused:
            return
        held = self._held_tts
        self._held_tts = None
        proc = self._speech_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGCONT)
            except OSError:
                proc = None
            else:
                set_player_silenced(proc, False)
        elif held is not None:
            audio, role = held
            self._play_tts_audio(audio, role=role)
            return
        else:
            return
        self._speaking = True
        self._barge_armed_at = max(float(getattr(self, "_barge_armed_at", 0.0) or 0.0), time.time() + 0.8)
        if self._conversation_open:
            self._set_wake_status("In conversation — speak anytime")
        else:
            self._set_wake_status(None)

    def _heard_own_answer(self, text: str) -> bool:
        heard = normalize_spoken(text)
        spoken = normalize_spoken(getattr(self, "_last_spoken_answer", "") or "")
        if len(heard) < 6 or not spoken:
            return False
        return heard in spoken

    def _transcribe_burst(self, seg) -> str:
        path = os.path.join(tempfile.gettempdir(), f"marvinos-barge-{uuid.uuid4().hex}.wav")
        try:
            write_wav_s16(path, seg)
            with open(path, "rb") as handle:
                return (self.client.transcribe(handle.read()) or "").strip()
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"barge-in whisper err={exc}")
            return ""
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _wait_finished_burst(self, timeout: float = 10.0):
        ring = self._wake_ring
        if ring is None:
            return None
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline and not self._wake_stop.is_set():
            burst = completed_burst(
                ring.snapshot(None),
                abs_min=getattr(self, "_wake_abs_min", gate_abs_min(False)),
                quiet_after=0.35,
                max_seconds=12.0,
            )
            if burst is not None:
                return burst[0]
            time.sleep(0.1)
        return None

    def _judge_barge_likelihood(self, utterance: str) -> float | None:
        if any_keyword_heard(utterance, self._wake_keywords()):
            return 1.0
        history = []
        for turn in list(self.ask_history)[-6:]:
            role = str(turn.get("role") or "")
            content = str(turn.get("content") or "").strip()
            if role and content:
                history.append(f"{role}: {content}")
        spoken = (getattr(self, "_last_spoken_answer", "") or "").strip()
        prompt = (
            "Conversation so far:\n"
            + ("\n".join(history) if history else "(none)")
            + f"\n\nAssistant is currently saying:\n{spoken or '(unknown)'}"
            + f"\n\nHeard while speaking:\n{utterance}"
        )
        try:
            reply = self.client.llm_chat(
                [
                    {"role": "system", "content": BARGE_RELEVANCE_SYSTEM},
                    {"role": "user", "content": prompt},
                ],
                options={"temperature": 0, "num_predict": 32},
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"barge relevance check failed err={exc}")
            return None
        return parse_barge_likelihood(reply)

    def _return_to_keyword_listen(self, utterance: str = "") -> None:
        """Stop the spoken turn and wait for the wake keyword again."""
        self._stop_speech(deaf_seconds=0.0)
        self._stop_thinking_sound()
        self._conversation_open = False
        if utterance:
            GLib.idle_add(self._show_closing_utterance, utterance)
        self._set_wake_status(self._idle_listen_status())

    def _listen_after_prompt(self, prompt: str) -> str:
        self._speak_blocking(prompt)
        self._mute_speakers()
        try:
            time.sleep(0.2)
            heard = self._capture_command_text(max_seconds=8.0, require_speech=True)
        finally:
            self._restore_speakers()
        return (heard or "").strip()

    def _check_barge_in(self) -> None:
        """Pause spoken answers when someone starts talking, then listen."""
        if self._dictation_in_progress() or self._ask_busy or not self._answer_playing():
            return
        if getattr(self, "_speech_paused", False):
            return
        now = time.time()
        if now < float(getattr(self, "_barge_armed_at", 0.0) or 0.0):
            return
        if now - float(getattr(self, "_last_barge_check", 0.0) or 0.0) < 0.25:
            return
        self._last_barge_check = now
        ring = self._wake_ring
        if ring is None:
            return
        live = self._speech_in_ring(ring)
        burst = completed_burst(
            ring.snapshot(None),
            abs_min=getattr(self, "_wake_abs_min", gate_abs_min(False)),
            quiet_after=0.35,
            max_seconds=12.0,
        )
        if not live and burst is None:
            return
        if burst is not None:
            seg, end_age = burst
            burst_ended_at = now - float(end_age)
            ask_started = float(getattr(self, "_ask_started_at", 0.0) or 0.0)
            if ask_started and burst_ended_at < ask_started + 0.8:
                return
            try:
                energy = seg.astype("float64")
                rms = float((energy * energy).mean() ** 0.5)
            except Exception:
                rms = 0.0
            if rms < 180.0 and not live:
                return
        self._handle_barge_in(burst[0] if burst is not None else None)

    def _handle_barge_in(self, first_seg=None) -> None:
        """Pause speech, hear the interruption, then answer or ask gently."""
        self._wake_busy = True
        self._acquire_gpu_session()
        queued = False
        try:
            if not self._pause_answer_speech() and not self._answer_playing():
                return
            if not getattr(self, "_speech_paused", False) and self._answer_playing():
                self._pause_answer_speech()
            self._set_wake_status("Paused — listening…")
            seg = first_seg
            if seg is None:
                seg = self._wait_finished_burst()
            text = self._transcribe_burst(seg) if seg is not None else ""
            if not text:
                self._resume_answer_speech()
                return
            if self._heard_own_answer(text):
                self._ask_log(f"barge-in ignored own speech text={text!r}")
                self._resume_answer_speech()
                return
            cleaned = strip_any_wake_word(text, self._wake_keywords()) or text
            if not content_words(cleaned):
                self._resume_answer_speech()
                return
            self._ask_log(f"barge-in heard text={text!r}")
            if looks_not_addressed(cleaned) or looks_not_addressed(text):
                self._ask_log("barge-in speaker said they were not talking to Chat")
                self._return_to_keyword_listen(cleaned)
                return
            likelihood = self._judge_barge_likelihood(cleaned)
            self._ask_log(f"barge-in addressed likelihood={likelihood!r}")
            likely_addressed = likelihood is not None and likelihood > 0.5
            if not likely_addressed:
                talking_text = self._listen_after_prompt("Sorry, were you talking to me?")
                if looks_not_addressed(talking_text) or parse_yes_no(talking_text) == "no":
                    self._return_to_keyword_listen(talking_text or cleaned)
                    return
                talking = parse_yes_no(talking_text)
                if talking != "yes":
                    keep_going = parse_yes_no(
                        self._listen_after_prompt("Should I continue speaking?")
                    )
                    if keep_going == "no":
                        self._stop_speech(deaf_seconds=0.0)
                    else:
                        self._resume_answer_speech()
                    return
            self._stop_speech(deaf_seconds=0.0)
            self._stop_thinking_sound()
            if self._conversation_open and self._judge_conversation_end(cleaned):
                self._conversation_open = False
                GLib.idle_add(self._show_closing_utterance, cleaned)
                self._set_wake_status("Conversation ended")
                self._speak_blocking("Alright.")
                return
            self._speaker_name = self._resolve_speaker(self._last_voice_audio)
            GLib.idle_add(self._apply_wake_command, cleaned)
            queued = True
        finally:
            self._restore_speakers()
            if not queued:
                self._wake_busy = False
                self._release_gpu_session_if_listening()
                self._deaf_wake_for(0.8)
                if not self._wake_stop.is_set() and not self._answer_playing():
                    self._set_wake_status(self._idle_listen_status())

    def _ensure_wake_templates(self) -> bool:
        """Enroll one template if none exist yet (one-shot capture, not always-on Whisper)."""
        self._wake_spotter.set_keywords(self._wake_keywords())
        if self._wake_spotter.template_count > 0:
            return True
        keyword = self._wake_word()
        self._set_wake_status(f"Enroll wake word — say “{keyword}” after the beep")
        play_wake_ack()
        time.sleep(0.45)
        path = os.path.join(tempfile.gettempdir(), f"marvinos-spot-enroll-{uuid.uuid4().hex}.wav")
        try:
            # Prefer the live ring if it already has speech; else a short dedicated capture.
            ring = self._wake_ring
            if ring is not None:
                time.sleep(1.6)
                samples = ring.snapshot(2.2)
                if samples.size >= 16000 // 5:
                    write_wav_s16(path, samples)
                else:
                    record_wav(2.4, path, stop_event=self._wake_stop)
            else:
                record_wav(2.4, path, stop_event=self._wake_stop)
            if self._wake_stop.is_set():
                return False
            if wav_rms(path) < 70:
                self._set_wake_status(f"Enrollment too quiet — try Train aliases for “{keyword}”")
                return False
            rate, samples = _read_wav_mono_s16(path)
            del rate
            self._wake_spotter.save_template(keyword, samples)
            self._set_wake_status(f"Wake template saved for “{keyword}”")
            return True
        except Exception as exc:  # noqa: BLE001
            self._set_wake_status(f"Wake enroll failed: {exc}")
            return False
        finally:
            try:
                os.remove(path)
            except OSError:
                pass

    def _wake_from_burst(self, seg) -> bool:
        """Transcribe one finished speech burst; wake if it contains the wake word."""
        if self._dictation_in_progress():
            return False
        path = os.path.join(tempfile.gettempdir(), f"marvinos-burst-{uuid.uuid4().hex}.wav")
        try:
            write_wav_s16(path, seg)
            with open(path, "rb") as handle:
                audio = handle.read()
                text = (self.client.transcribe(audio) or "").strip()
            self._last_voice_audio = audio
        except Exception as exc:  # noqa: BLE001
            self._set_wake_status(f"Whisper: {exc}")
            return False
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        letters = [c for c in text if c.isalpha()]
        ascii_ratio = (sum(c.isascii() for c in letters) / len(letters)) if letters else 0.0
        hallucination = normalize_spoken(text) in {
            "you",
            "thankyou",
            "thanksforwatching",
            "bye",
            "okay",
        }
        if not text or ascii_ratio < 0.8:
            return False
        # In conversation mode a short closer must reach the model check.
        # Outside that mode those phrases are treated as Whisper silence noise.
        if hallucination and not self._conversation_open:
            return False
        if self._dictation_in_progress():
            return False
        heard = any_keyword_heard(text, self._wake_keywords())
        if self._conversation_open:
            remainder = strip_any_wake_word(text, self._wake_keywords()) or text
            if not content_words(remainder):
                return False
            self._handle_followup(remainder)
            return True
        if not heard:
            if len(content_words(text)) >= 2:
                # Keep a request spoken just before the wake word.
                self._pending_prewake = text
                self._pending_prewake_at = time.time()
            self._set_wake_status(f"Heard “{text}”")
            return False
        self._handle_wake(text, heard)
        return True

    def _whisper_wake_fallback_once(self, ring: MicRingBuffer) -> bool:
        """Fallback: transcribe a short recent window and look for text aliases."""
        path = os.path.join(tempfile.gettempdir(), f"marvinos-wake-fb-{uuid.uuid4().hex}.wav")
        try:
            ring.write_snapshot_wav(path, 3.0)
            if wav_rms(path) < 70:
                return False
            with open(path, "rb") as handle:
                audio = handle.read()
                transcript = (self.client.transcribe(audio) or "").strip()
            self._last_voice_audio = audio
        except Exception as exc:  # noqa: BLE001
            self._set_wake_status(f"Whisper fallback: {exc}")
            return False
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        if not transcript:
            return False
        confirmed = any_keyword_heard(transcript, self._wake_keywords())
        if not confirmed:
            return False
        try:
            self._wake_spotter.save_template(confirmed, ring.snapshot(2.0))
        except Exception:
            pass
        self._set_wake_status(f"Whisper fallback heard “{confirmed}”")
        self._handle_wake(transcript, confirmed)
        return True

    def _wake_loop(self) -> None:
        """Finished speech bursts (above this room's noise floor) are transcribed by Whisper.

        The old spectral-template matcher could not tell the wake word from other
        speech or noise, so Whisper is now the detector; the energy gate keeps it from
        running on silence and steady hum.
        """
        ring = self._wake_ring
        if ring is None:
            GLib.idle_add(self._refresh_wake_label)
            return
        ring = self._ensure_wake_audio_flowing(ring)
        self._set_wake_status(self._idle_listen_status())
        cooldown_until = 0.0
        self._dictation_status_shown = False
        while not self._wake_stop.is_set():
            dictating = self._dictation_in_progress()
            # Barge-in only during the final answer — never during search or the ack cue.
            # Ack speech used to count as TTS and re-open barge-in on the original wake word.
            barge_window = (
                bool(self.cfg.get("voice_barge_in", True))
                and self._answer_playing()
                and not self._ask_busy
                and not dictating
            )
            if (
                dictating
                or self._wake_busy
                or self._wake_train
                or self._record_proc is not None
                or (
                    (self._tts_playing() or self._ask_busy or self._own_audio_active())
                    and not barge_window
                )
            ):
                # Anything that ended while we were busy (our own TTS, the user's command)
                # must never be re-heard as a new wake attempt. Skip this while barge-in
                # is actively listening for the wake keyword over answer audio.
                self._ignore_bursts_before = time.time()
            if dictating:
                if self._conversation_open:
                    self._conversation_open = False
                self._release_gpu_session()
                if not self._dictation_status_shown:
                    self._set_wake_status("Dictation in progress")
                    self._dictation_status_shown = True
                time.sleep(0.2)
                continue
            if self._dictation_status_shown:
                self._dictation_status_shown = False
                self._set_wake_status(self._idle_listen_status())
            if (
                self._wake_busy
                or self._wake_train
                or self._record_proc is not None
                or (
                    not self.cfg.get("wake_listen", True)
                    and not getattr(self, "_wake_listen_forced", False)
                )
            ):
                time.sleep(0.2)
                continue
            if barge_window:
                # Mid-answer speech pauses output, then Chat listens and judges it.
                self._check_barge_in()
                time.sleep(0.08)
                continue
            if self._tts_playing() or self._ask_busy or self._own_audio_active():
                time.sleep(0.25)
                continue
            if time.time() < cooldown_until:
                time.sleep(0.1)
                continue
            self._release_gpu_session_if_listening()
            if ring.error:
                self._set_wake_status(f"Wake mic error: {ring.error}")
                time.sleep(1.0)
                continue

            burst = completed_burst(
                ring.snapshot(None), abs_min=getattr(self, "_wake_abs_min", gate_abs_min(False))
            )
            if burst is None:
                time.sleep(0.12)
                continue
            seg, end_age = burst
            ended_at = time.time() - end_age
            if ended_at <= self._ignore_bursts_before or ended_at - self._last_burst_wall < 0.5:
                time.sleep(0.12)
                continue
            self._last_burst_wall = ended_at
            if self._wake_from_burst(seg):
                cooldown_until = time.time() + 1.2
                continue
        GLib.idle_add(self._refresh_wake_label)

    def _ensure_wake_audio_flowing(self, ring: MicRingBuffer) -> MicRingBuffer:
        """The echo canceller sometimes delivers no audio at all (wake hears silence forever).

        If the canceled source stays silent for a few seconds, drop the canceller and
        listen on the microphone directly, with the matching burst gate.
        """
        if not echo_cancel_source():
            return ring
        deadline = time.time() + 3.0
        while time.time() < deadline and not self._wake_stop.is_set():
            if ring.snapshot(0.3).size > 0:
                return ring
            time.sleep(0.1)
        if self._wake_stop.is_set():
            return ring
        ring.stop()
        try:
            echo_cancel_stop()
        except Exception:  # noqa: BLE001
            pass
        ring = MicRingBuffer(seconds=RING_SECONDS)
        ring.start()
        self._wake_ring = ring
        self._wake_abs_min = gate_abs_min(False)
        self._set_wake_status("Echo canceller was silent; listening on the microphone directly")
        return ring

    def _idle_listen_status(self) -> str:
        if self._conversation_open:
            return "In conversation — speak anytime"
        return f"Listening for “{self._wake_word()}” — speech is transcribed by Whisper"

    def _keyword_listening(self) -> bool:
        """True when Chat is idle and waiting for the wake keyword."""
        listening = bool(
            self.cfg.get("wake_listen", True)
            or getattr(self, "_wake_listen_forced", False)
        )
        return bool(
            listening
            and not self._conversation_open
            and not self._wake_busy
            and not self._ask_busy
            and not self._speaking
            and not getattr(self, "_speech_pending", False)
            and not getattr(self, "_clarify_listen", False)
            and not self._answer_playing()
        )

    def _gpu_session_needed(self) -> bool:
        """Hold the GPU from the wake keyword until Chat listens for the keyword again."""
        return bool(
            (self._gpu_lease_id or self._gpu_acquire_wanted) and not self._keyword_listening()
        )

    def _release_gpu_session_if_listening(self) -> None:
        """Drop the GPU lease once Chat is back to listening for the keyword."""
        if (self._gpu_lease_id or self._gpu_acquire_wanted) and self._keyword_listening():
            self._release_gpu_session()

    def _acquire_gpu_session(self) -> None:
        """Ask for this host's Ollama GPU and keep the spoken turn moving."""
        with self._gpu_acquire_lock:
            if self._gpu_lease_id:
                return
            self._gpu_acquire_wanted = True
            self.client.gpu_session_pending = True
            thread = self._gpu_acquire_thread
            if thread is not None and thread.is_alive():
                return
            thread = threading.Thread(
                target=self._gpu_session_acquire_worker,
                name="marvinos-chat-gpu-acquire",
                daemon=True,
            )
            self._gpu_acquire_thread = thread
            thread.start()

    def _gpu_session_acquire_worker(self) -> None:
        """Finish the GPU lease request in the background."""
        try:
            held = self.client.gpu_session(
                "acquire",
                owner="chat",
                reason="wake",
                ttl_sec=45,
                timeout=20,
            )
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"gpu session acquire failed: {exc}")
            with self._gpu_acquire_lock:
                if not self._gpu_lease_id:
                    self.client.gpu_session_pending = False
            return
        lease_id = str(held.get("lease_id") or "").strip()
        drop_lease = ""
        start_refresh = False
        with self._gpu_acquire_lock:
            if not lease_id:
                self.client.gpu_session_pending = False
                return
            if not self._gpu_acquire_wanted:
                drop_lease = lease_id
                self.client.gpu_session_pending = False
            else:
                self._gpu_lease_id = lease_id
                self.client.gpu_lease = lease_id
                self.client.gpu_session_pending = False
                start_refresh = True
        if drop_lease:
            try:
                self.client.gpu_session("release", lease_id=drop_lease, timeout=10)
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"gpu session release failed: {exc}")
            return
        if start_refresh:
            self._ensure_gpu_session_refresh()

    def _ensure_gpu_session_refresh(self) -> None:
        thread = self._gpu_lease_thread
        if thread is not None and thread.is_alive():
            return
        self._gpu_lease_stop.clear()
        thread = threading.Thread(
            target=self._gpu_session_refresh_loop,
            name="marvinos-chat-gpu-session",
            daemon=True,
        )
        self._gpu_lease_thread = thread
        thread.start()

    def _gpu_session_refresh_loop(self) -> None:
        next_refresh = time.time() + 12.0
        while not self._gpu_lease_stop.wait(2.0):
            lease_id = self._gpu_lease_id
            if not lease_id:
                return
            if not self._gpu_session_needed():
                self._release_gpu_session()
                return
            if time.time() < next_refresh:
                continue
            next_refresh = time.time() + 12.0
            try:
                self.client.gpu_session(
                    "refresh",
                    lease_id=lease_id,
                    ttl_sec=45,
                    timeout=10,
                )
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"gpu session refresh failed: {exc}")
                self._acquire_gpu_session()

    def _release_gpu_session(self) -> None:
        with self._gpu_acquire_lock:
            self._gpu_acquire_wanted = False
            lease_id = self._gpu_lease_id
            self._gpu_lease_id = ""
            self.client.gpu_lease = ""
            self.client.gpu_session_pending = False
            self._gpu_lease_stop.set()
        if not lease_id:
            return
        try:
            self.client.gpu_session("release", lease_id=lease_id, timeout=10)
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"gpu session release failed: {exc}")

    def _end_conversation_mode(self) -> None:
        self._conversation_open = False
        self._release_gpu_session_if_listening()

    def _judge_conversation_end(self, utterance: str) -> bool:
        try:
            reply = self.client.llm_chat(
                [
                    {"role": "system", "content": CONVERSATION_END_SYSTEM},
                    {"role": "user", "content": utterance},
                ],
                options={"temperature": 0, "num_predict": 32},
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"conversation-end check failed err={exc}")
            return False
        ended = parse_conversation_end(reply)
        self._ask_log(f"conversation-end utterance={utterance!r} ended={ended}")
        return ended

    def _show_closing_utterance(self, utterance: str) -> bool:
        text = (utterance or "").strip()
        if not text:
            return False
        pending = self._append_exchange(text)
        pending["live"] = False
        pending["answer"].set_text("")
        pending["answer"].set_visible(False)
        self.ask_history.append({"role": "user", "content": text})
        if self.chat_session_id:
            try:
                data = self.client.chat_session_utterance(self.chat_session_id, text)
                self._apply_chat_session(data)
                self._rebuild_chat_from_history()
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"closing utterance persist failed err={exc}")
        self._reveal_chat()
        return False

    def _handle_followup(self, utterance: str) -> None:
        self._wake_busy = True
        self._acquire_gpu_session()
        queued = False
        try:
            self._set_wake_status(f"Heard “{utterance}”")
            if looks_not_addressed(utterance):
                self._return_to_keyword_listen(utterance)
                return
            if self._judge_conversation_end(utterance):
                self._conversation_open = False
                GLib.idle_add(self._show_closing_utterance, utterance)
                self._set_wake_status("Conversation ended")
                self._speak_blocking("Alright.")
                return
            self._speaker_name = self._resolve_speaker(self._last_voice_audio)
            GLib.idle_add(self._apply_wake_command, utterance)
            queued = True
        finally:
            if not queued:
                self._wake_busy = False
                self._release_gpu_session_if_listening()
                if not self._wake_stop.is_set():
                    self._set_wake_status(self._idle_listen_status())

    def begin_keyword_listen(self) -> bool:
        """Present Chat and listen as if the wake keyword was just heard."""
        self.present()
        self._reveal_chat()
        if self._dictation_in_progress():
            self._set_wake_status("Dictation in progress")
            self.notify("MarvinOS Voice is dictating")
            return False
        if (
            self._wake_busy
            or self._ask_busy
            or self._speaking
            or getattr(self, "_clarify_listen", False)
            or self._answer_playing()
        ):
            return False
        if self._conversation_open:
            self._set_wake_status(self._idle_listen_status())
            return False
        self._wake_busy = True
        threading.Thread(
            target=self._run_keyword_listen,
            name="marvinos-chat-keyword-listen",
            daemon=True,
        ).start()
        return False

    def _run_keyword_listen(self) -> None:
        forced = False
        try:
            alive = (
                self._wake_thread is not None
                and self._wake_thread.is_alive()
                and not self._wake_stop.is_set()
            )
            if not alive:
                forced = not bool(self.cfg.get("wake_listen", True))
                self._start_wake_listen(force=True)
            keyword = self._wake_word()
            self._handle_wake(keyword, keyword)
        except Exception as exc:  # noqa: BLE001
            self._wake_busy = False
            self._set_wake_status(f"Listen failed: {exc}")
        finally:
            if (
                forced
                and not self._conversation_open
                and not self.cfg.get("wake_listen", True)
                and not self._ask_busy
                and not self._speaking
            ):
                GLib.idle_add(self._stop_forced_wake_listen)

    def _stop_forced_wake_listen(self) -> bool:
        if (
            getattr(self, "_wake_listen_forced", False)
            and not self.cfg.get("wake_listen", True)
            and not self._conversation_open
            and not self._wake_busy
            and not self._ask_busy
        ):
            self._stop_wake_listen()
            self._release_gpu_session()
            self._refresh_wake_label()
        return False

    def _handle_wake(self, transcript: str, matched: str | None = None) -> None:
        self._wake_busy = True
        self._acquire_gpu_session()
        keywords = self._wake_keywords()
        keyword = matched or any_keyword_heard(transcript, keywords) or self._wake_word()
        remainder = strip_any_wake_word(transcript, keywords)
        already = content_words(remainder)
        prior = self._take_pending_prewake()
        if prior and (not already or keyword_edge(transcript, keyword) == "end"):
            remainder = merge_spoken_commands(prior, remainder)
            already = content_words(remainder)
            transcript = merge_spoken_commands(prior, transcript)
        self._set_wake_status(f"Heard “{keyword}”…")
        self._mute_speakers()
        self._set_wake_status(f"Heard “{keyword}”… listening for the rest")
        queued = False
        try:
            edge = keyword_edge(transcript, keyword)
            # Keyword at the end already includes the request; only keep listening
            # after a leading/mid name so a trailing clause is not chopped.
            if already and edge != "end":
                trailing = self._capture_command_text(max_seconds=3.5, require_speech=False)
                command = merge_spoken_commands(transcript, trailing)
            elif already:
                command = remainder
            else:
                self._set_wake_status(f"Heard “{keyword}”… say your request")
                command = self._capture_command_text(max_seconds=10.0, require_speech=True)
                if command:
                    command = merge_spoken_commands(keyword, command)

            if not content_words(strip_any_wake_word(command, keywords)):
                # Name only — greet and keep listening for what they want.
                self._restore_speakers()
                prompt = f"Hey — I'm {keyword}. What do you need?"
                self._set_wake_status(prompt)
                GLib.idle_add(self._wake_greeting_prompt, prompt)
                self._speaking = True
                # Speak the greeting, then listen again without requiring the wake word.
                done = threading.Event()

                def _after_hello():
                    self._speaking = False
                    self._deaf_wake_for(0.6)
                    done.set()

                GLib.idle_add(self._play_answer_then, prompt, _after_hello)
                done.wait(timeout=90)
                self._mute_speakers()
                self._set_wake_status(f"{keyword} is listening…")
                command = self._capture_command_text(max_seconds=10.0, require_speech=True)
                if command:
                    command = merge_spoken_commands(keyword, command)

            if not content_words(strip_any_wake_word(command, keywords)):
                self._set_wake_status(f"Still here — say “{keyword}” when you need me")
                return
            self._speaker_name = self._resolve_speaker(self._last_voice_audio)
            # Keep _wake_busy set until Ask starts so the mic cannot re-arm mid-handoff.
            GLib.idle_add(self._apply_wake_command, command)
            queued = True
        finally:
            self._restore_speakers()
            if not queued:
                self._wake_busy = False
                self._release_gpu_session_if_listening()
                if not self._wake_stop.is_set():
                    self._set_wake_status(None)

    def _take_pending_prewake(self) -> str:
        text = (self._pending_prewake or "").strip()
        age = time.time() - float(self._pending_prewake_at or 0)
        self._pending_prewake = ""
        self._pending_prewake_at = 0.0
        if text and age <= 12.0:
            return text
        return ""

    def _wake_greeting_prompt(self, prompt: str) -> bool:
        """Show the wake greeting in the conversation pane."""
        pending = self._append_exchange(f"(wake) {self._wake_word()}")
        pending["live"] = False
        self._reveal_assistant(pending, text=prompt)
        self.ask_history.append({"role": "assistant", "content": prompt})
        self._reveal_chat()
        return False

    def _play_answer_then(self, text: str, done_cb) -> bool:
        spoken = speakable(text)
        if not spoken:
            done_cb()
            return False
        self._speaking = True

        def work():
            return synthesize_pref(self.client, spoken, self.cfg)

        def done(audio, err):
            if err or not audio:
                self._speaking = False
                self._speech_failed("wake greeting", err or "empty audio")
                done_cb()
                return False
            opts = voice_options(self.cfg)
            self._speech_log(
                "wake greeting",
                True,
                f"{len(audio)} bytes voice={opts.get('voice')!r}",
            )
            self._play_tts_audio(audio, role="answer", on_done=done_cb)
            return False

        run_bg(work, done)
        return False

    def _capture_command_text(self, max_seconds: float = 12.0, require_speech: bool = True) -> str:
        energy_floor = 160.0
        chunks: list[str] = []
        joined = None
        heard_speech = False
        silent = 0
        idle_chunks = 0
        deadline = time.time() + max(1.0, float(max_seconds))
        try:
            while time.time() < deadline and not self._wake_stop.is_set():
                if self._dictation_in_progress():
                    self._set_wake_status("Dictation in progress")
                    return ""
                path = os.path.join(tempfile.gettempdir(), f"marvinos-cmd-{uuid.uuid4().hex}.wav")
                try:
                    record_wav(0.85, path, stop_event=self._wake_stop)
                except Exception:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    break
                level = wav_rms(path)
                if level >= energy_floor:
                    heard_speech = True
                    silent = 0
                    idle_chunks = 0
                    chunks.append(path)
                    continue
                try:
                    os.remove(path)
                except OSError:
                    pass
                if heard_speech:
                    silent += 1
                    if silent >= 2:
                        break
                elif not require_speech:
                    # Quick trailing window: stop early if nothing follows the wake clip.
                    idle_chunks += 1
                    if idle_chunks >= 2:
                        break
            if not chunks:
                return ""
            joined = os.path.join(tempfile.gettempdir(), f"marvinos-cmd-join-{uuid.uuid4().hex}.wav")
            concat_wavs(chunks, joined)
            with open(joined, "rb") as handle:
                audio = handle.read()
                text = self.client.transcribe(audio)
            self._last_voice_audio = audio
            return strip_any_wake_word((text or "").strip(), self._wake_keywords())
        finally:
            for path in chunks:
                try:
                    os.remove(path)
                except OSError:
                    pass
            if joined:
                try:
                    os.remove(joined)
                except OSError:
                    pass

    def test_wake_once(self) -> None:
        if self._dictation_in_progress():
            self._notify_dictation_busy()
            return
        if self._wake_train or self._wake_busy:
            self.notify("Wait until training/wake handling finishes")
            return
        self._set_wake_status("Recording one sample…")

        def work():
            path = os.path.join(tempfile.gettempdir(), f"marvinos-test-{uuid.uuid4().hex}.wav")
            try:
                record_wav(3.0, path)
                level = wav_rms(path)
                with open(path, "rb") as handle:
                    text = (self.client.transcribe(handle.read()) or "").strip()
                return {"text": text, "level": level}
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass

        def done(data, err):
            if err or not data:
                self._refresh_wake_label(f"Hear once failed: {err or 'no audio'}")
                return False
            text = data.get("text") or ""
            level = data.get("level") or 0
            if not text:
                self._refresh_wake_label(f"Hear once: silence/empty (rms {level:.0f})")
                self.notify("Whisper returned no words")
                return False
            matched = any_keyword_heard(text, self._wake_keywords())
            if matched:
                self._refresh_wake_label(f"Hear once: “{text}” → matched “{matched}”")
                self.notify(f"Matched wake word/alias “{matched}”")
            else:
                self._refresh_wake_label(f"Hear once: “{text}” → no match")
                self.notify("No wake-word match for that sample")
            return False

        run_bg(work, done)

    def show_wake_train(self, parent=None, suggested_count: int | None = None) -> None:
        count = int(
            suggested_count
            if suggested_count is not None
            else self.cfg.get("wake_train_count") or 5
        )
        count = max(1, min(12, count))
        window = Adw.Window(
            transient_for=parent or self,
            modal=True,
            title="Train wake voice",
            default_width=620,
            default_height=520,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.append(Adw.HeaderBar())
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        form.set_margin_start(16)
        form.set_margin_end(16)
        form.set_margin_bottom(16)
        form.append(
            Gtk.Label(
                label=(
                    f"Say “{self._wake_word()}” in your normal voice. Each take is saved as a "
                    "fuzzy audio template (primary wake trigger). Whisper also lists what it "
                    "heard — check any mishearings you want as text fallback aliases, then save."
                ),
                xalign=0,
                wrap=True,
            )
        )
        count_row = Gtk.Box(spacing=8)
        count_row.append(Gtk.Label(label="Auto-record count", xalign=0))
        count_spin = Gtk.SpinButton.new_with_range(1, 12, 1)
        count_spin.set_value(float(count))
        count_row.append(count_spin)
        form.append(count_row)
        status = Gtk.Label(label="Ready. Use Record one sample or Auto-record.", xalign=0, wrap=True)
        status.add_css_class("dim-label")
        form.append(status)
        samples_box = Gtk.ListBox()
        samples_box.add_css_class("boxed-list")
        samples_box.set_selection_mode(Gtk.SelectionMode.NONE)
        samples_scroll = Gtk.ScrolledWindow(min_content_height=220, vexpand=True)
        samples_scroll.set_child(samples_box)
        form.append(samples_scroll)
        buttons = Gtk.Box(spacing=8)
        one_btn = Gtk.Button(label="Record one sample")
        one_btn.add_css_class("suggested-action")
        auto_btn = Gtk.Button(label="Auto-record")
        save_btn = Gtk.Button(label="Save checked as aliases")
        save_btn.set_sensitive(False)
        clear_btn = Gtk.Button(label="Clear saved aliases")
        buttons.append(one_btn)
        buttons.append(auto_btn)
        buttons.append(save_btn)
        buttons.append(clear_btn)
        form.append(buttons)
        root.append(form)
        window.set_content(root)

        rows: list[dict] = []

        def clear_rows() -> None:
            child = samples_box.get_first_child()
            while child is not None:
                nxt = child.get_next_sibling()
                samples_box.remove(child)
                child = nxt
            rows.clear()

        def add_sample(phrase: str) -> None:
            phrase = re.sub(r"\s+", " ", (phrase or "").strip(" \t\r\n,.;:\"'"))
            if not phrase:
                return
            primary = normalize_spoken(self._wake_word())
            same = normalize_spoken(phrase) == primary
            already = normalize_spoken(phrase) in {
                normalize_spoken(item) for item in self._wake_aliases()
            }
            row = Gtk.ListBoxRow()
            check = Gtk.CheckButton(
                label=phrase,
                active=(not same) and (not already),
            )
            check.set_tooltip_text(
                "Exact wake word (not needed as alias)"
                if same
                else ("Already saved" if already else "Check to accept this Whisper reading as a wake alias")
            )
            if same or already:
                note = "exact wake word" if same else "already saved"
                check.set_label(f"{phrase}  ({note})")
            row.set_child(check)
            samples_box.append(row)
            rows.append({"phrase": phrase, "check": check, "same": same})
            save_btn.set_sensitive(True)

        def selected_phrases() -> list[str]:
            return [item["phrase"] for item in rows if item["check"].get_active()]

        def on_clear(*_args):
            self.cfg["wake_aliases"] = []
            save_config(self.cfg)
            self._refresh_wake_label()
            clear_rows()
            save_btn.set_sensitive(False)
            status.set_text("Cleared saved aliases.")
            self.notify("Wake aliases cleared")

        def on_save(*_args):
            chosen = selected_phrases()
            if not chosen:
                status.set_text("Check at least one Whisper reading to save.")
                return
            merged = self._normalize_alias_list(
                [*self._wake_aliases(), *chosen],
                primary=self._wake_word(),
            )
            # Keep checked phrases even when they are near-exact spellings with spaces/punctuation.
            extras = []
            primary_key = normalize_spoken(self._wake_word())
            seen = {normalize_spoken(item) for item in merged}
            for phrase in chosen:
                key = normalize_spoken(phrase)
                if not key or key == primary_key or key in seen:
                    continue
                seen.add(key)
                extras.append(phrase)
            merged = [*merged, *extras]
            self.cfg["wake_aliases"] = merged
            self.cfg["wake_train_count"] = int(count_spin.get_value())
            save_config(self.cfg)
            self._refresh_wake_label()
            status.set_text(f"Saved {len(merged)} alias(es).")
            self.notify(f"Saved {len(merged)} wake alias(es)")
            window.close()

        def record_samples(total: int) -> None:
            if self._dictation_in_progress():
                self._notify_dictation_busy()
                return
            if self._wake_train:
                return
            one_btn.set_sensitive(False)
            auto_btn.set_sensitive(False)
            save_btn.set_sensitive(False)
            status.set_text("Recording…")

            def work():
                self._wake_train = True
                found: list[str] = []
                try:
                    for index in range(1, total + 1):
                        GLib.idle_add(
                            status.set_text,
                            f"Say “{self._wake_word()}” now ({index}/{total})…",
                        )
                        play_wake_ack()
                        time.sleep(0.45)
                        path = os.path.join(
                            tempfile.gettempdir(),
                            f"marvinos-train-{uuid.uuid4().hex}.wav",
                        )
                        try:
                            record_wav(2.6, path)
                            if wav_rms(path) < 70:
                                GLib.idle_add(
                                    status.set_text,
                                    f"Too quiet ({index}/{total}). Speak after the beep…",
                                )
                                play_wake_ack()
                                time.sleep(0.45)
                                record_wav(2.6, path)
                            with open(path, "rb") as handle:
                                text = (self.client.transcribe(handle.read()) or "").strip()
                            # Save audio as a low-energy spotter template for the wake word.
                            try:
                                _rate, samples = _read_wav_mono_s16(path)
                                del _rate
                                self._wake_spotter.save_template(self._wake_word(), samples)
                            except Exception:
                                pass
                        except Exception as exc:  # noqa: BLE001
                            GLib.idle_add(status.set_text, f"Record failed: {exc}")
                            return found
                        finally:
                            try:
                                os.remove(path)
                            except OSError:
                                pass
                        phrase = re.sub(r"\s+", " ", text).strip(" \t\r\n,.;:\"'")
                        if phrase:
                            found.append(phrase)
                            GLib.idle_add(add_sample, phrase)
                            GLib.idle_add(
                                status.set_text,
                                f"({index}/{total}) Whisper heard: “{phrase}”",
                            )
                        else:
                            GLib.idle_add(
                                status.set_text,
                                f"({index}/{total}) Whisper heard nothing",
                            )
                        time.sleep(0.25)
                finally:
                    self._wake_train = False
                return found

            def done(found, err):
                one_btn.set_sensitive(True)
                auto_btn.set_sensitive(True)
                save_btn.set_sensitive(bool(rows))
                if err:
                    status.set_text(f"Recording failed: {err}")
                    return False
                if found:
                    status.set_text(
                        f"Listed {len(found)} reading(s). Check the mishearings you want, then save."
                    )
                else:
                    status.set_text("No speech captured. Try Record one sample again.")
                return False

            run_bg(work, done)

        one_btn.connect("clicked", lambda *_: record_samples(1))
        auto_btn.connect("clicked", lambda *_: record_samples(int(count_spin.get_value())))
        save_btn.connect("clicked", on_save)
        clear_btn.connect("clicked", on_clear)

        # Seed with already-saved aliases so the user can review them.
        for alias in self._wake_aliases():
            add_sample(alias)
            if rows:
                rows[-1]["check"].set_active(True)
        if rows:
            status.set_text("Existing aliases are listed and checked. Record more samples if needed.")
        window.present()

    def _spoken_name(self, text: str) -> str:
        raw = re.sub(r"\s+", " ", (text or "").strip(" \t\r\n,.;:!?\"'"))
        raw = re.sub(
            r"^(?:(?:hi|hey|hello|okay|ok)[,.]?\s+)*(?:(?:my name is|i am|i'm|im|this is|it's|its|call me)\s+)",
            "",
            raw,
            flags=re.IGNORECASE,
        ).strip(" \t\r\n,.;:!?\"'")
        words = [word for word in raw.split() if word]
        if not words or len(words) > 3:
            return ""
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z'\-]*", word) for word in words):
            return ""
        blocked = {
            "no", "yes", "yeah", "yep", "nope", "what", "who", "why", "how",
            "hello", "hi", "hey", "okay", "ok", "thanks", "please", "nobody",
        }
        if any(word.casefold() in blocked for word in words):
            return ""
        return " ".join(word[:1].upper() + word[1:] for word in words)

    def _resolve_speaker(self, audio: bytes) -> str:
        """Match this utterance, or ask a new voice for a name and save a print."""
        if not audio:
            return ""
        try:
            result = self.client.identify_speaker(audio) or {}
        except Exception as exc:  # noqa: BLE001
            self._ask_log(f"speaker identify failed err={exc}")
            return ""
        self._ask_log(
            "speaker identify "
            f"known={result.get('known')} name={result.get('name')!r} "
            f"score={result.get('score')} reason={result.get('reason')!r}"
        )
        if not result.get("ready"):
            return ""
        if result.get("known") and str(result.get("name") or "").strip():
            name = str(result.get("name") or "").strip()
            self._set_wake_status(f"Speaking with {name}")
            return name
        if str(result.get("reason") or "") == "utterance too short":
            return ""
        self._restore_speakers()
        prompt = "I don't recognize this voice. Who am I speaking with?"
        self._set_wake_status(prompt)
        self._speak_blocking(prompt)
        self._mute_speakers()
        for _attempt in range(2):
            reply_text = self._capture_command_text(max_seconds=6.0, require_speech=True)
            name_audio = self._last_voice_audio
            name = self._spoken_name(reply_text)
            if name and normalize_spoken(name) in {normalize_spoken(item) for item in self._wake_keywords()}:
                name = ""
            if not name:
                self._restore_speakers()
                self._speak_blocking("Please say just your name.")
                self._mute_speakers()
                continue
            try:
                saved = self.client.enroll_speaker(name, audio) or {}
                if name_audio:
                    saved = self.client.enroll_speaker(saved.get("name") or name, name_audio) or saved
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"speaker enroll failed err={exc}")
                return ""
            saved_name = str(saved.get("name") or name).strip()
            if saved_name:
                self._restore_speakers()
                self._speak_blocking(f"Thanks, {saved_name}. I'll remember your voice.")
                return saved_name
        self._restore_speakers()
        return ""

    def _apply_wake_command(self, command: str) -> bool:
        try:
            command = strip_any_wake_word(command, self._wake_keywords()) or command
            self.ask_view.get_buffer().set_text(command)
            who = f"{self._speaker_name}: " if self._speaker_name else ""
            self.notify(f"Wake request: {who}{command}")
            self._refresh_wake_label()
            self.submit_ask(from_voice=True)
        finally:
            # Ask now owns the busy state (_ask_busy / thinking / speaking).
            self._wake_busy = False
            if not self._wake_stop.is_set() and not self._ask_busy and not self._own_audio_active():
                self._set_wake_status(None)
        return False

    def _start_thinking_sound(self) -> None:
        # Restart only the bed — never kill the ack cue that may be speaking over it.
        self._stop_thinking_sound(also_status=False)
        # Wake capture mutes the default sink; Ask must unmute before the bed plays.
        if getattr(self, "_wake_muted_by_us", False):
            self._restore_speakers()
        ensure_playback_audible()
        path = working_sound_path(self.cfg)
        volume = thinking_volume(self.cfg)
        if not path or not os.path.isfile(path) or os.path.getsize(path) < 1000:
            self._ask_log(f"thinking loop missing path={path!r}")
            return
        self._deaf_wake_for(0.5)
        # Prefer the default sink for the bed — EC-only routing was inaudible for
        # some HDMI setups even when Piper TTS on EC could be heard.
        proc = play_wav(path, loop=True, prefer_default=True, volume=volume)
        if proc is None:
            self._ask_log("thinking loop start failed: no player")
            return
        self._thinking_proc = proc
        self._ask_log(
            f"thinking loop started path={path} pid={proc.pid} "
            f"volume={volume} prefer_default=1 muted={sink_is_muted()}"
        )

    def _stop_thinking_sound(self, *, also_status: bool = True) -> None:
        proc = self._thinking_proc
        self._thinking_proc = None
        items = [proc]
        if also_status:
            status = self._status_speech_proc
            self._status_speech_proc = None
            items.append(status)
        for item in items:
            if item is None:
                continue
            if item.poll() is None:
                # Kill immediately so the working bed does not finish its current cycle.
                item.kill()
                try:
                    item.wait(timeout=0.3)
                except subprocess.TimeoutExpired:
                    item.kill()
        # Brief settle so the last computing chirp is not transcribed as speech.
        self._deaf_wake_for(0.8)

    def _start_recording(self) -> None:
        if self._dictation_in_progress():
            raise RuntimeError("MarvinOS Voice is dictating")
        kill_orphaned_recorders()
        path = os.path.join(tempfile.gettempdir(), f"marvinos-voice-{uuid.uuid4().hex}.wav")
        proc = subprocess.Popen(
            ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16",
             *(["--target", echo_cancel_source()] if echo_cancel_source() else []), path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._record_proc = proc
        self._record_path = path

    def _stop_recording(self) -> None:
        proc = self._record_proc
        path = self._record_path
        self._record_proc = None
        self._record_path = None
        _stop_process(proc, grace=1.0)
        if not path or not os.path.isfile(path) or os.path.getsize(path) < 8000:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            self.notify("No speech captured")
            return
        self.notify("Transcribing…")

        def work():
            with open(path, "rb") as handle:
                audio = handle.read()
            text = self.client.transcribe(audio)
            self._last_voice_audio = audio
            speaker = self._resolve_speaker(audio)
            return {"text": text, "speaker": speaker}

        def done(payload, err):
            try:
                os.remove(path)
            except OSError:
                pass
            if err:
                self.notify(f"Voice recognition failed: {err}")
                return False
            words = str((payload or {}).get("text") or "").strip()
            if not words:
                self.notify("No words recognized")
                return False
            self._speaker_name = str((payload or {}).get("speaker") or "").strip()
            self._voice_input_pending = True
            self._insert_ask_text(words)
            if self._speaker_name:
                self.notify(f"Added voice text from {self._speaker_name}")
            else:
                self.notify("Added voice text")
            return False

        run_bg(work, done)

    def search_from_voice(self) -> None:
        text = self._ask_buffer_text()
        if not text:
            self.notify("Nothing to search")
            return
        self.query.set_text(text)
        self.submit_search()

    def _insert_ask_text(self, text: str) -> None:
        buf = self.ask_view.get_buffer()
        end = buf.get_end_iter()
        existing = buf.get_text(buf.get_start_iter(), end, True)
        prefix = "" if not existing or existing.endswith((" ", "\n")) else " "
        buf.insert(end, prefix + text)

    def _voice_id(self) -> str | None:
        return str(voice_options(self.cfg).get("voice") or "").strip() or None

    def _speech_log(self, reason: str, ok: bool, detail: str) -> None:
        """Append one line per speech attempt to ~/.local/state/marvinos/speech.log."""
        try:
            folder = os.path.expanduser("~/.local/state/marvinos")
            os.makedirs(folder, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            status = "ok" if ok else "FAIL"
            line = f"{stamp} {status} reason={reason} voice={self._voice_id() or 'default'} {detail}\n"
            with open(os.path.join(folder, "speech.log"), "a", encoding="utf-8") as handle:
                handle.write(line)
        except OSError:
            pass

    def _speech_failed(self, reason: str, detail: str) -> None:
        self._speech_log(reason, False, detail)
        self.notify(f"Speech failed: {detail}")
        self.ask_status.set_text(f"Speech failed ({reason}): {detail}")

    def _play_answer(self, text: str, reason: str = "reply") -> None:
        spoken = speakable(text)
        if not spoken:
            self._stop_thinking_sound()
            self._speech_log(reason, False, "nothing speakable in the answer")
            self._chat_transcript("speech_skip", reason=reason, detail="nothing speakable")
            return
        self._last_spoken_answer = spoken
        self._speech_id = int(getattr(self, "_speech_id", 0) or 0) + 1
        speech_id = self._speech_id
        self._speech_pending = True
        self._speaking = True
        self._held_tts = None
        # Unified voice API — same Voice… path as acks / Test / wake.
        # Closing the chat window stops playback via _on_close_request → _stop_speech.
        # Re-merge disk prefs so a Save in Files (or a prior Test) is honored.
        try:
            disk = load_config()
            for key in ("voice_id", "voice_speed", "voice_pitch", "voice_speaker"):
                if key in disk:
                    self.cfg[key] = disk[key]
        except Exception:
            pass
        rep = self._repetition_stats(spoken)
        opts = voice_options(self.cfg, reload=False)
        self._ask_log(
            f"speech-render reason={reason!r} chars={len(spoken)} "
            f"voice={opts.get('voice')!r} speed={opts.get('speed')} "
            f"rep_max_dup={rep['max_dup']} text={spoken[:160]!r}"
        )
        self._chat_transcript(
            "speech_render",
            reason=reason,
            spoken=spoken,
            truncated=False,
            full_answer_chars=len(text or ""),
            repetition=rep,
            voice=opts.get("voice"),
            voice_speed=opts.get("speed"),
            voice_pitch=opts.get("pitch"),
            voice_speaker=opts.get("speaker"),
        )

        def work():
            return synthesize_pref(self.client, spoken, self.cfg, reload=True)

        def done(audio, err):
            if speech_id != int(getattr(self, "_speech_id", 0) or 0):
                return False
            if err or not audio:
                self._speech_pending = False
                self._speaking = False
                self._stop_thinking_sound()
                self._deaf_wake_for(0.5)
                self._speech_failed(reason, str(err or "speech failed"))
                self._chat_transcript(
                    "speech_error", reason=reason, detail=str(err or "speech failed")
                )
                return False
            self._speech_log(
                reason, True, f"tts bytes={len(audio)} voice={opts.get('voice')!r}"
            )
            if getattr(self, "_speech_paused", False):
                self._held_tts = (audio, "answer")
                return False
            self._speech_pending = False
            self._play_tts_audio(audio, role="answer")
            return False

        run_bg(work, done)

    def _play_tts_audio(
        self,
        audio: bytes,
        *,
        role: str = "answer",
        on_done=None,
    ) -> None:
        """Play TTS bytes from the unified voice API (answer or status/ack)."""
        if not audio:
            if on_done:
                on_done()
            return
        if getattr(self, "_wake_muted_by_us", False):
            self._restore_speakers()
        ensure_playback_audible()
        # Answer role stops the thinking bed and owns barge-in; status rides over the bed.
        if role == "answer":
            self._stop_thinking_sound()
            if self._status_speech_proc is not None and self._status_speech_proc.poll() is None:
                try:
                    self._status_speech_proc.terminate()
                except OSError:
                    pass
                self._status_speech_proc = None
            if self._speech_proc is not None and self._speech_proc.poll() is None:
                old = self._speech_proc
                try:
                    if getattr(self, "_speech_paused", False):
                        old.send_signal(signal.SIGCONT)
                    old.terminate()
                except OSError:
                    pass
            self._speech_pending = False
            self._speaking = True
            self._barge_armed_at = max(self._barge_armed_at, time.time() + 1.2)
        ext = "mp3" if audio[:3] == b"ID3" or audio[:2] == b"\xff\xfb" else "wav"
        path = os.path.join(
            tempfile.gettempdir(), f"marvinos-tts-{uuid.uuid4().hex}.{ext}"
        )
        with open(path, "wb") as handle:
            handle.write(audio)
        proc = None
        for extra in (echo_playback_args(), []):
            try:
                proc = subprocess.Popen(
                    [
                        "mpv",
                        "--no-video",
                        "--really-quiet",
                        "--volume=100",
                        "--audio-channels=stereo",
                        *extra,
                        path,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                break
            except OSError:
                proc = None
        if proc is None:
            try:
                os.remove(path)
            except OSError:
                pass
            if role == "answer":
                self._speaking = False
                self._speech_failed("playback", "mpv failed to start")
            if on_done:
                on_done()
            return
        force_sink_input_audible(proc)
        if role == "answer":
            self._speech_proc = proc
        else:
            self._status_speech_proc = proc

        def cleanup():
            try:
                proc.wait()
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
                self._deaf_wake_for(2.0 if role == "answer" else 0.5)
                if role == "answer":
                    self._speaking = False
                    if self._speech_proc is proc:
                        self._speech_proc = None
                elif self._status_speech_proc is proc:
                    self._status_speech_proc = None
                if on_done:
                    GLib.idle_add(lambda: (on_done(), False)[1])

        threading.Thread(target=cleanup, daemon=True).start()

    def _play_answer_wav(
        self, path: str, *, reason: str = "reply", duration_sec: float = 0.0
    ) -> None:
        """Play a pre-rendered answer WAV once; stop the computer bed as speech starts."""
        if self._speech_proc is not None and self._speech_proc.poll() is None:
            try:
                self._speech_proc.terminate()
            except OSError:
                pass
        if getattr(self, "_wake_muted_by_us", False):
            self._restore_speakers()
        ensure_playback_audible()
        self._speaking = True
        self._stop_thinking_sound()
        if self._status_speech_proc is not None and self._status_speech_proc.poll() is None:
            try:
                self._status_speech_proc.terminate()
            except OSError:
                pass
            self._status_speech_proc = None
        # Never loop spoken answers — bed uses loop=True on a separate process.
        proc = play_wav(path, loop=False, prefer_default=True)
        if proc is None:
            self._speaking = False
            try:
                os.remove(path)
            except OSError:
                pass
            self._speech_failed("playback", "mpv failed to start")
            self._chat_transcript("speech_error", reason=reason, detail="mpv failed to start")
            return
        self._speech_proc = proc
        started = time.time()
        self._ask_log(
            f"speech-start reason={reason!r} pid={proc.pid} duration_sec={duration_sec:.1f} loop=no"
        )
        self._chat_transcript(
            "speech_start",
            reason=reason,
            pid=proc.pid,
            duration_sec=duration_sec,
            loop=False,
            path=path,
        )
        self._barge_armed_at = max(self._barge_armed_at, time.time() + 1.2)

        def cleanup():
            rc = None
            try:
                rc = proc.wait()
            finally:
                elapsed = time.time() - started
                try:
                    os.remove(path)
                except OSError:
                    pass
                self._deaf_wake_for(2.0)
                self._speaking = False
                if self._speech_proc is proc:
                    self._speech_proc = None
                self._ask_log(
                    f"speech-end reason={reason!r} pid={proc.pid} rc={rc} "
                    f"elapsed_sec={elapsed:.1f} expected_sec={duration_sec:.1f}"
                )
                self._chat_transcript(
                    "speech_end",
                    reason=reason,
                    pid=proc.pid,
                    returncode=rc,
                    elapsed_sec=elapsed,
                    expected_sec=duration_sec,
                )

        threading.Thread(target=cleanup, daemon=True).start()

    def _play_mp3(self, audio: bytes) -> None:
        """Back-compat alias — all TTS playback goes through ``_play_tts_audio``."""
        self._play_tts_audio(audio, role="answer")

    def clear_ask(self) -> None:
        self._end_conversation_mode()
        if self.chat_session_id:
            try:
                self.client.chat_session_clear(self.chat_session_id)
            except Exception as exc:  # noqa: BLE001
                self._ask_log(f"chat-session clear failed err={exc}")
        self._show_deep_state(False)
        self.ask_history = []
        self.ask_paths = []
        self.ask_context = ""
        self.ask_view.get_buffer().set_text("")
        if getattr(self, "chat_entry", None) is not None:
            self.chat_entry.get_buffer().set_text("")
        self.search_again.set_active(False)
        self.ask_status.set_text("")
        self.ask_steps.set_visible(False)
        self.context_expander.set_visible(False)
        self.context_view.get_buffer().set_text("")
        self.sources_meta.set_text("")
        self._source_rows = []
        self._ask_pending = None
        self._clear_list(self.sources_box)
        self._clear_chat_widgets()
        self._fill_results([], "")
        self._refresh_history_list()
        self.notify("Ask context cleared")

    def _refresh_ask_path_scope(self) -> None:
        path = (self.ask_path_scope or "").strip()
        if path:
            self.ask_path_label.set_text(f"Questions are limited to {path}")
            self.ask_path_row.set_visible(True)
        else:
            self.ask_path_label.set_text("")
            self.ask_path_row.set_visible(False)

    def set_ask_path(self, path: str) -> None:
        cleaned = (path or "").strip()
        self.ask_path_scope = cleaned
        self.ask_paths = []
        self.ask_context = ""
        self._refresh_ask_path_scope()
        if cleaned:
            self.ask_view.grab_focus()
            self.notify(f"Ask is limited to {cleaned}")
        self.present()

    def start_host_diagnosis(self, unit: str = "") -> None:
        self._host_diagnosis_unit = unit or ""
        label = unit or "a failed MarvinOS service"
        question = f"What failed with {label}, and what should I check next?"
        self.ask_view.get_buffer().set_text(question)
        if getattr(self, "chat_entry", None) is not None:
            self.chat_entry.get_buffer().set_text(question)
        self.notify("Chat is using host diagnosis. This question does not search your files.")
        self.present()
        self.submit_ask()


class ChatApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.connect("activate", self.on_activate)
        self._pending_ask_path = ""
        self._pending_diagnose = ""
        self._pending_train_voice = False
        self._pending_ask = ""
        self._pending_listen = False

    def do_command_line(self, command_line):
        args = list(command_line.get_arguments() or [])
        path = ""
        if "--ask-path" in args:
            index = args.index("--ask-path")
            if index + 1 < len(args):
                path = args[index + 1]
        diagnose = ""
        if "--diagnose" in args:
            index = args.index("--diagnose")
            diagnose = args[index + 1] if index + 1 < len(args) and not args[index + 1].startswith("-") else "*"
        self._pending_ask_path = path
        self._pending_diagnose = diagnose
        self._pending_train_voice = "--train-voice" in args
        self._pending_listen = "--listen" in args
        ask = ""
        if "--ask" in args:
            index = args.index("--ask")
            if index + 1 < len(args):
                ask = args[index + 1]
        self._pending_ask = ask
        self.activate()
        return 0

    def on_activate(self, _app):
        win = self.props.active_window
        if not win:
            win = ChatWindow(self)
        win.present()
        path = self._pending_ask_path
        self._pending_ask_path = ""
        if path:
            win.set_ask_path(path)
        diagnose = self._pending_diagnose
        self._pending_diagnose = ""
        if diagnose:
            win.start_host_diagnosis("" if diagnose == "*" else diagnose)
        if self._pending_train_voice:
            self._pending_train_voice = False
            GLib.idle_add(win.show_wake_train)
        ask = self._pending_ask
        self._pending_ask = ""
        if ask:
            win.ask_view.get_buffer().set_text(ask)
            GLib.idle_add(win.submit_ask)
        listen = self._pending_listen
        self._pending_listen = False
        if listen:
            GLib.idle_add(win.begin_keyword_listen)


def main() -> None:
    Adw.init()
    raise SystemExit(ChatApp().run(sys.argv))


if __name__ == "__main__":
    main()
