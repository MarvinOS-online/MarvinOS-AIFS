"""Single voice API for MarvinOS desktop clients.

Every spoken phrase (answers, progress acks, wake greetings, Test voice) must go
through ``synthesize_pref`` so ☰ Voice… is the only voice source.
"""

from __future__ import annotations

from typing import Any

from config import load as load_config


def voice_options(
    cfg: dict | None = None,
    *,
    voice: str | None = None,
    speed: int | None = None,
    pitch: int | None = None,
    speaker: int | None = None,
    amplitude: int | None = None,
    reload: bool = True,
) -> dict[str, Any]:
    """Build Client.synthesize kwargs from saved prefs (+ optional overrides).

    When ``reload`` is True (default), re-read ``~/.config/marvinos/desktop.json``
    so Chat/Files/Web always share the last Saved voice even if another window
    wrote it. Live ``cfg`` overlays disk for same-session unsaved edits.
    """
    data: dict[str, Any] = {}
    if reload:
        try:
            data.update(load_config())
        except Exception:
            data = {}
    if isinstance(cfg, dict):
        data.update(cfg)

    def _int(key: str, default: int, lo: int, hi: int, override: int | None) -> int:
        if override is not None:
            try:
                return max(lo, min(hi, int(override)))
            except (TypeError, ValueError):
                return default
        try:
            return max(lo, min(hi, int(data.get(key) if data.get(key) is not None else default)))
        except (TypeError, ValueError):
            return default

    if voice is not None:
        chosen = str(voice).strip() or None
    else:
        chosen = str(data.get("voice_id") or "").strip() or None

    opts: dict[str, Any] = {
        "voice": chosen,
        "speed": _int("voice_speed", 175, 80, 450, speed),
        "pitch": _int("voice_pitch", 50, 0, 99, pitch),
        "speaker": _int("voice_speaker", 0, 0, 10_000, speaker),
    }
    if amplitude is not None:
        opts["amplitude"] = _int("voice_amplitude", 100, 0, 200, amplitude)
    return opts


def synthesize_pref(client: Any, text: str, cfg: dict | None = None, **overrides: Any) -> bytes:
    """Synthesize ``text`` with the user's preferred voice via the speech service."""
    spoken = (text or "").strip()
    if not spoken:
        raise ValueError("nothing to speak")
    opts = voice_options(cfg, **overrides)
    return client.synthesize(spoken, **opts)
