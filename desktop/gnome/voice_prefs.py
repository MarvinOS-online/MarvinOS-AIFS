"""Voice preferences dialog for MarvinOS desktop clients.

☰ menu → Voice… (separate from Connection…). Shared by Chat, Files, and
MarvinOS Settings so all three edit the same voice keys.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk

from config import save as save_config
from voice_tts import synthesize_pref


@dataclass
class VoicePrefsWidgets:
    voice_drop: Gtk.DropDown
    speed_spin: Gtk.SpinButton
    pitch_spin: Gtk.SpinButton
    speaker_spin: Gtk.SpinButton
    voice_ids: list[str]
    persist: Callable[[], str]


def append_voice_prefs(
    form: Gtk.Box,
    *,
    cfg: dict,
    client: Any,
    run_bg: Callable,
    notify: Callable[[str], None],
    play_audio: Callable[[bytes], None] | None = None,
    sample_text: str | None = None,
) -> VoicePrefsWidgets:
    heading = Gtk.Label(label="Text-to-speech", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    note = Gtk.Label(
        label=(
            "Replies use this voice when you ask by keyword, or always when "
            "“Speak replies” is on (☰ menu or the Speak box)."
        ),
        xalign=0,
        wrap=True,
    )
    note.add_css_class("caption")
    form.append(note)

    form.append(Gtk.Label(label="Voice", xalign=0))
    voice_ids: list[str] = []
    voice_meta: list[dict] = [{}]
    voice_drop = Gtk.DropDown.new(Gtk.StringList.new(["Loading voices…"]), None)
    voice_drop.set_sensitive(False)
    form.append(voice_drop)
    voice_status = Gtk.Label(xalign=0, wrap=True)
    voice_status.add_css_class("caption")
    voice_status.add_css_class("dim-label")
    form.append(voice_status)

    form.append(Gtk.Label(label="Speaking rate", xalign=0))
    speed_adj = Gtk.Adjustment(
        value=float(cfg.get("voice_speed") or 175),
        lower=80,
        upper=450,
        step_increment=5,
        page_increment=25,
    )
    speed_spin = Gtk.SpinButton(adjustment=speed_adj, climb_rate=1, digits=0)
    speed_spin.set_tooltip_text(
        "espeak-ng words-per-minute (default 175). Piper maps this to speaking length."
    )
    form.append(speed_spin)

    form.append(Gtk.Label(label="Pitch (espeak)", xalign=0))
    pitch_adj = Gtk.Adjustment(
        value=float(cfg.get("voice_pitch") or 50),
        lower=0,
        upper=99,
        step_increment=1,
        page_increment=10,
    )
    pitch_spin = Gtk.SpinButton(adjustment=pitch_adj, climb_rate=1, digits=0)
    pitch_spin.set_tooltip_text("espeak-ng pitch 0–99 (default 50). Ignored by Piper voices.")
    form.append(pitch_spin)

    form.append(Gtk.Label(label="Speaker (multi-voice Piper)", xalign=0))
    speaker_adj = Gtk.Adjustment(
        value=float(cfg.get("voice_speaker") or 0),
        lower=0,
        upper=903,
        step_increment=1,
        page_increment=10,
    )
    speaker_spin = Gtk.SpinButton(adjustment=speaker_adj, climb_rate=1, digits=0)
    speaker_spin.set_tooltip_text(
        "0-based speaker id for multi-speaker Piper models (e.g. libritts). "
        "Ignored by espeak and single-speaker voices."
    )
    form.append(speaker_spin)

    def _selected_voice_meta() -> dict:
        idx = voice_drop.get_selected()
        if 0 <= idx < len(voice_meta):
            return voice_meta[idx] if isinstance(voice_meta[idx], dict) else {}
        return {}

    def _sync_voice_option_sensitivity(*_a) -> None:
        meta = _selected_voice_meta()
        engine = str(meta.get("engine") or "")
        if not engine and not (voice_ids[voice_drop.get_selected()] if voice_ids else ""):
            engine = "piper"
        pitch_spin.set_sensitive(engine == "espeak" or meta.get("supports_pitch") is True)
        try:
            nspeak = int(meta.get("num_speakers") or 1)
        except (TypeError, ValueError):
            nspeak = 1
        speaker_spin.set_sensitive(engine == "piper" and nspeak > 1)
        if nspeak > 1:
            speaker_adj.set_upper(float(max(0, nspeak - 1)))

    voice_drop.connect("notify::selected", _sync_voice_option_sensitivity)

    def persist() -> str:
        idx = voice_drop.get_selected()
        chosen = voice_ids[idx] if 0 <= idx < len(voice_ids) else ""
        cfg["voice_id"] = chosen
        cfg["voice_speed"] = int(speed_spin.get_value())
        cfg["voice_pitch"] = int(pitch_spin.get_value())
        cfg["voice_speaker"] = int(speaker_spin.get_value())
        save_config(cfg)
        return chosen

    voice_test = Gtk.Button(label="Test voice")
    voice_test.set_tooltip_text("Speak a short sample with the selected voice and settings")
    voice_test.set_halign(Gtk.Align.START)
    form.append(voice_test)

    def _apply_voices(data, err) -> bool:
        if err or not isinstance(data, dict):
            voice_drop.set_model(Gtk.StringList.new(["(speech service unavailable)"]))
            voice_status.set_text(f"Could not load voices: {err or 'no response'}")
            return False
        items = [v for v in (data.get("voices") or []) if isinstance(v, dict)]
        default_id = str(data.get("default") or "")
        voice_ids[:] = ["", *[str(v.get("id") or "") for v in items]]
        voice_meta[:] = [
            {
                "engine": "piper" if str(default_id).startswith("piper:") else "espeak",
                "num_speakers": 1,
            },
            *items,
        ]
        labels = [f"Default ({default_id or 'espeak'})"]
        for v in items:
            label = str(v.get("label") or v.get("id") or "voice")
            if not v.get("available", True):
                label += " — not available"
            labels.append(label)
        voice_drop.set_model(Gtk.StringList.new(labels))
        current = str(cfg.get("voice_id") or "")
        voice_drop.set_selected(voice_ids.index(current) if current in voice_ids else 0)
        voice_drop.set_sensitive(True)
        piper_count = sum(1 for v in items if v.get("engine") == "piper")
        espeak_count = sum(1 for v in items if v.get("engine") == "espeak")
        voice_status.set_text(
            f"{len(items)} voice(s): {piper_count} high-quality Piper, {espeak_count} espeak. "
            "Pick a Piper voice for natural speech, or an espeak variant and tune rate/pitch."
        )
        _sync_voice_option_sensitivity()
        return False

    run_bg(lambda: client.list_voices(), _apply_voices)

    def on_test_voice(*_a):
        chosen = persist()
        spoken = (sample_text or "Hi, this is how I sound.").strip()
        speed = int(speed_spin.get_value())
        pitch = int(pitch_spin.get_value())
        speaker = int(speaker_spin.get_value())

        def work():
            return synthesize_pref(
                client,
                spoken,
                cfg,
                voice=chosen or None,
                speed=speed,
                pitch=pitch,
                speaker=speaker,
                reload=False,
            )

        def done(audio, err):
            if err or not audio:
                notify(f"Voice test failed: {err or 'empty audio'}")
                return False
            if play_audio is not None:
                play_audio(audio)
            else:
                notify("Voice test synthesized (no player wired)")
            return False

        run_bg(work, done)

    voice_test.connect("clicked", on_test_voice)
    return VoicePrefsWidgets(
        voice_drop=voice_drop,
        speed_spin=speed_spin,
        pitch_spin=pitch_spin,
        speaker_spin=speaker_spin,
        voice_ids=voice_ids,
        persist=persist,
    )


def show_voice_prefs(
    parent: Gtk.Window,
    *,
    cfg: dict,
    client: Any,
    run_bg: Callable,
    notify: Callable[[str], None],
    play_audio: Callable[[bytes], None] | None = None,
    sample_text: str | None = None,
) -> None:
    """Modal Voice dialog: picker, rate/pitch/speaker, Test, Save."""
    window = Adw.Window(
        transient_for=parent,
        modal=True,
        title="Voice",
        default_width=480,
        default_height=520,
    )
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.append(Adw.HeaderBar())
    scroll = Gtk.ScrolledWindow(vexpand=True)
    form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    form.set_margin_start(16)
    form.set_margin_end(16)
    form.set_margin_bottom(16)
    widgets = append_voice_prefs(
        form,
        cfg=cfg,
        client=client,
        run_bg=run_bg,
        notify=notify,
        play_audio=play_audio,
        sample_text=sample_text,
    )

    save = Gtk.Button(label="Save")
    save.add_css_class("suggested-action")
    save.set_halign(Gtk.Align.END)

    def on_save(*_a):
        widgets.persist()
        notify("Voice preferences saved")
        window.close()

    save.connect("clicked", on_save)
    form.append(save)
    scroll.set_child(form)
    box.append(scroll)
    window.set_content(box)
    window.present()
