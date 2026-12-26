"""Disk space window: root/home usage, indexed directories, snapshot cap."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from gi.repository import Adw, Gtk


def _fmt_bytes(n: Any) -> str:
    try:
        value = float(n or 0)
    except (TypeError, ValueError):
        value = 0.0
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(value)} {units[idx]}"
    return f"{value:.1f} {units[idx]}"


def show_disk_space_dialog(
    parent: Gtk.Window | None,
    *,
    load: Callable[[bool, Callable[[dict[str, Any] | None, str | None], None]], None],
    notify: Callable[[str], None] | None = None,
) -> Adw.Window:
    win = Adw.Window(title="Disk space", transient_for=parent, modal=True)
    win.set_default_size(720, 560)

    header = Adw.HeaderBar()
    refresh_btn = Gtk.Button(label="Refresh")
    refresh_btn.add_css_class("suggested-action")
    header.pack_start(refresh_btn)
    home_only = Gtk.CheckButton(label="Home only")
    header.pack_start(home_only)
    baobab_btn = Gtk.Button(label="Open GNOME disk usage")
    baobab_btn.set_visible(bool(shutil.which("baobab")))
    header.pack_start(baobab_btn)
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    body.set_margin_start(16)
    body.set_margin_end(16)
    body.set_margin_top(12)
    body.set_margin_bottom(16)
    summary = Gtk.Label(label="Loading…", xalign=0, wrap=True)
    body.append(summary)
    dirs = Gtk.Label(label="", xalign=0, wrap=True, selectable=True)
    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    scroll.set_child(dirs)
    body.append(scroll)
    outer.append(body)
    win.set_content(outer)

    def apply(data: dict[str, Any] | None, err: str | None) -> None:
        refresh_btn.set_sensitive(True)
        if err or not isinstance(data, dict):
            summary.set_text(err or "Disk space is unavailable.")
            dirs.set_text("")
            return
        root = data.get("root") or {}
        home = data.get("home") or {}
        snaps = data.get("snapshots") or {}
        lines = [
            f"Root: {_fmt_bytes(root.get('used_bytes'))} used, {_fmt_bytes(root.get('free_bytes'))} free of {_fmt_bytes(root.get('total_bytes'))}",
            f"Home: {_fmt_bytes(home.get('used_bytes'))} used, {_fmt_bytes(home.get('free_bytes'))} free of {_fmt_bytes(home.get('total_bytes'))}",
            (
                f"Snapshots: {_fmt_bytes(snaps.get('used_bytes'))} of "
                f"{_fmt_bytes(snaps.get('cap_bytes'))} cap ({snaps.get('cap_percent') or 25}%)"
            ),
        ]
        if snaps.get("over_cap"):
            lines.append("Snapshot store is over the space cap.")
        if snaps.get("supported") is False:
            lines.append(str(snaps.get("reason") or "Snapshots are not supported on this host."))
        summary.set_text("\n".join(lines))
        rows = data.get("directories") or []
        if not rows:
            dirs.set_text("No indexed directories yet.")
            return
        text = ["Largest indexed directories:"]
        for row in rows:
            text.append(f"{_fmt_bytes(row.get('bytes')):>10}  {row.get('path')}")
        dirs.set_text("\n".join(text))

    def reload(*_a) -> None:
        refresh_btn.set_sensitive(False)
        load(bool(home_only.get_active()), apply)

    refresh_btn.connect("clicked", reload)
    home_only.connect("toggled", reload)

    def open_baobab(*_a) -> None:
        try:
            subprocess.Popen(["baobab"])
        except OSError as exc:
            if notify:
                notify(f"Could not open GNOME disk usage: {exc}")

    baobab_btn.connect("clicked", open_baobab)
    reload()
    win.present()
    return win
