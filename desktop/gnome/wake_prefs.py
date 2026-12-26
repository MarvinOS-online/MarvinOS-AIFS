"""Shared wake-word preference widgets and save helpers."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from config import default_wake_word
from config import save as save_config


def normalize_spoken(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def normalize_aliases(values: list[str], primary: str) -> list[str]:
    primary_key = normalize_spoken(primary)
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        text = re.sub(r"\s+", " ", str(raw or "").strip(" \t\r\n,.;:\"'"))
        if not text:
            continue
        key = normalize_spoken(text)
        if not key or key == primary_key or key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def wake_aliases(cfg: dict) -> list[str]:
    aliases = cfg.get("wake_aliases") or []
    if not isinstance(aliases, list):
        return []
    return [str(item).strip() for item in aliases if str(item).strip()]


@dataclass
class WakePrefsWidgets:
    wake_entry: Gtk.Entry
    wake_listen: Gtk.CheckButton
    aliases_view: Gtk.TextView
    train_count: Gtk.SpinButton


def append_wake_prefs(
    form: Gtk.Box,
    cfg: dict,
    *,
    on_train: Callable[[int], None] | None = None,
) -> WakePrefsWidgets:
    heading = Gtk.Label(label="Always listen / wake word", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    form.append(Gtk.Label(label="Wake word", xalign=0))
    wake_entry = Gtk.Entry(text=str(cfg.get("wake_word") or default_wake_word()))
    wake_entry.set_placeholder_text(default_wake_word())
    form.append(wake_entry)
    hint = Gtk.Label(
        label=(
            f"First-run default is this host’s name once ({default_wake_word()}); "
            "it does not follow later hostname changes. Default wake trigger is fuzzy "
            "matching against your trained voice samples; Whisper is the fallback."
        ),
        xalign=0,
        wrap=True,
    )
    hint.add_css_class("dim-label")
    form.append(hint)
    wake_listen = Gtk.CheckButton(
        label="Listen quietly for the wake word all the time",
        active=bool(cfg.get("wake_listen", True)),
    )
    form.append(wake_listen)
    form.append(Gtk.Label(label="Whisper fallback aliases (optional)", xalign=0))
    aliases_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR)
    aliases_view.set_left_margin(6)
    aliases_view.set_right_margin(6)
    aliases_view.set_top_margin(4)
    aliases_view.set_bottom_margin(4)
    aliases_view.get_buffer().set_text("\n".join(wake_aliases(cfg)))
    aliases_scroll = Gtk.ScrolledWindow(min_content_height=90, max_content_height=160)
    aliases_scroll.set_child(aliases_view)
    aliases_scroll.add_css_class("card")
    form.append(aliases_scroll)
    alias_hint = Gtk.Label(
        label="One phrase per line. Use Train voice… to enroll your voice (primary) and optional Whisper aliases.",
        xalign=0,
        wrap=True,
    )
    alias_hint.add_css_class("dim-label")
    form.append(alias_hint)
    train_row = Gtk.Box(spacing=8)
    train_row.append(Gtk.Label(label="Say it this many times", xalign=0))
    train_count = Gtk.SpinButton.new_with_range(3, 12, 1)
    train_count.set_value(float(cfg.get("wake_train_count") or 5))
    train_row.append(train_count)
    if on_train is not None:
        train_btn = Gtk.Button(label="Train voice…")
        train_btn.connect("clicked", lambda *_: on_train(int(train_count.get_value())))
        train_row.append(train_btn)
    form.append(train_row)
    return WakePrefsWidgets(
        wake_entry=wake_entry,
        wake_listen=wake_listen,
        aliases_view=aliases_view,
        train_count=train_count,
    )


def save_wake_prefs(cfg: dict, widgets: WakePrefsWidgets) -> dict:
    wake = widgets.wake_entry.get_text().strip() or default_wake_word()
    buf = widgets.aliases_view.get_buffer()
    raw = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
    aliases = normalize_aliases(raw.splitlines(), primary=wake)
    cfg["wake_word"] = wake
    cfg["wake_word_defaulted_from_hostname"] = False
    cfg["wake_listen"] = bool(widgets.wake_listen.get_active())
    cfg["wake_aliases"] = aliases
    cfg["wake_train_count"] = int(widgets.train_count.get_value())
    save_config(cfg)
    return cfg
