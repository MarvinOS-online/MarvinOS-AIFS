"""Search/thinking sound preferences shared by Chat and MarvinOS Settings."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from config import save as save_config

DEFAULT_THINKING_VOLUME = 75


def thinking_volume(cfg: dict | None = None) -> int:
    try:
        return max(0, min(100, int((cfg or {}).get("thinking_sound_volume", DEFAULT_THINKING_VOLUME))))
    except (TypeError, ValueError):
        return DEFAULT_THINKING_VOLUME


def default_working_sound_path() -> str:
    """Return the shipped working.mp3 used while Ask/RAG is running."""
    here = Path(__file__).resolve().parent
    candidates = (
        here / "working.mp3",
        Path("/usr/lib/marvinos-desktop/working.mp3"),
        Path("/opt/marvinos/services/web_ui/static/working.mp3"),
    )
    for path in candidates:
        if path.is_file() and path.stat().st_size > 1000:
            return str(path)
    return str(candidates[0])


def working_sound_path(cfg: dict | None = None) -> str:
    """Custom search sound if the user chose one; otherwise the shipped default."""
    custom = str((cfg or {}).get("thinking_sound_path") or "").strip()
    if custom:
        path = Path(custom).expanduser()
        if path.is_file() and path.stat().st_size > 1000:
            return str(path)
    return default_working_sound_path()


def play_sound_preview(path: str, *, volume: int = 100) -> subprocess.Popen | None:
    if not path or not os.path.isfile(path):
        return None
    level = max(0, min(100, int(volume)))
    try:
        return subprocess.Popen(
            [
                "mpv",
                "--no-video",
                "--really-quiet",
                f"--volume={level}",
                "--loop-file=inf",
                path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None


def append_sound_prefs(
    form: Gtk.Box,
    *,
    parent: Gtk.Window,
    cfg: dict,
    notify: Callable[[str], None],
) -> dict:
    heading = Gtk.Label(label="Search sound effect", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    note = Gtk.Label(
        label="This sound loops while Chat searches, then stops as soon as the result returns.",
        xalign=0,
        wrap=True,
    )
    note.add_css_class("caption")
    form.append(note)

    state: dict = {
        "path": str(cfg.get("thinking_sound_path") or "").strip(),
        "preview": None,
        "volume": None,
    }
    path_label = Gtk.Label(xalign=0, wrap=True)
    path_label.add_css_class("caption")

    def refresh_path() -> None:
        current = working_sound_path({"thinking_sound_path": state["path"]})
        if state["path"]:
            path_label.set_text(f"Using {current}")
        else:
            path_label.set_text(f"Default: {current}")

    refresh_path()
    form.append(path_label)

    def stop_preview() -> None:
        proc = state.get("preview")
        state["preview"] = None
        if proc is not None and proc.poll() is None:
            proc.kill()

    def play_preview() -> None:
        stop_preview()
        path = working_sound_path({"thinking_sound_path": state["path"]})
        volume = state.get("volume")
        level = int(volume.get_value()) if volume is not None else thinking_volume(cfg)
        state["preview"] = play_sound_preview(path, volume=level)

    buttons = Gtk.Box(spacing=8)
    choose_btn = Gtk.Button(label="Choose sound…")
    reset_btn = Gtk.Button(label="Use default")
    test_btn = Gtk.Button(label="Test")
    buttons.append(choose_btn)
    buttons.append(reset_btn)
    buttons.append(test_btn)
    form.append(buttons)

    form.append(Gtk.Label(label="Volume", xalign=0))
    volume = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
    volume.set_value(float(thinking_volume(cfg)))
    volume.set_hexpand(True)
    volume.set_draw_value(True)
    volume.set_digits(0)
    form.append(volume)
    state["volume"] = volume
    state["stop_preview"] = stop_preview

    def on_choose(*_args) -> None:
        dialog = Gtk.FileDialog(title="Choose sound effect")
        filt = Gtk.FileFilter()
        filt.set_name("Audio")
        for pattern in ("*.mp3", "*.wav", "*.ogg", "*.flac", "*.m4a", "*.MP3", "*.WAV"):
            filt.add_pattern(pattern)
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(filt)
        dialog.set_filters(filters)

        def opened(dlg, result) -> None:
            try:
                gfile = dlg.open_finish(result)
            except GLib.Error:
                return
            if gfile is None:
                return
            src = gfile.get_path()
            if not src or not os.path.isfile(src):
                notify("That sound file could not be opened")
                return
            dest_dir = Path.home() / ".config" / "marvinos" / "sounds"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / f"search-sound{Path(src).suffix.lower() or '.mp3'}"
            try:
                shutil.copy2(src, dest)
            except OSError as exc:
                notify(f"Could not save that sound: {exc}")
                return
            state["path"] = str(dest)
            refresh_path()

        dialog.open(parent, None, opened)

    def on_reset(*_args) -> None:
        state["path"] = ""
        refresh_path()

    choose_btn.connect("clicked", on_choose)
    reset_btn.connect("clicked", on_reset)
    test_btn.connect("clicked", lambda *_: play_preview())
    return state


def save_sound_prefs(cfg: dict, state: dict) -> dict:
    stop = state.get("stop_preview")
    if callable(stop):
        stop()
    cfg["thinking_sound_path"] = str(state.get("path") or "")
    volume = state.get("volume")
    cfg["thinking_sound_volume"] = int(volume.get_value()) if volume is not None else thinking_volume(cfg)
    save_config(cfg)
    return cfg


def show_sound_prefs(
    parent: Gtk.Window,
    *,
    cfg: dict,
    notify: Callable[[str], None],
) -> None:
    window = Adw.Window(
        transient_for=parent,
        modal=True,
        title="Sound effects",
        default_width=520,
        default_height=360,
    )
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.append(Adw.HeaderBar())
    form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    form.set_margin_start(16)
    form.set_margin_end(16)
    form.set_margin_bottom(16)
    state = append_sound_prefs(form, parent=window, cfg=cfg, notify=notify)
    save = Gtk.Button(label="Save")
    save.add_css_class("suggested-action")
    save.set_halign(Gtk.Align.END)
    form.append(save)
    box.append(form)
    window.set_content(box)

    def on_save(*_args) -> None:
        save_sound_prefs(cfg, state)
        notify(f"Sound effects saved at {cfg['thinking_sound_volume']}% volume")
        window.close()

    save.connect("clicked", on_save)
    window.connect("close-request", lambda *_: state["stop_preview"]() or False)
    window.present()
