"""Confirm a system update that takes a snapshot first."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from typing import Any

from gi.repository import Adw, Gtk


def _launch_update() -> str | None:
    command = ["sudo", "marvinos", "update"]
    for term, extra in (
        ("gnome-terminal", ["--"]),
        ("kgx", ["--"]),
        ("x-terminal-emulator", ["-e"]),
    ):
        if shutil.which(term):
            subprocess.Popen([term, *extra, *command])
            return None
    return "Open a terminal and run: sudo marvinos update"


def show_update_dialog(
    parent: Gtk.Window | None,
    status: dict[str, Any] | None,
    *,
    notify: Callable[[str], None] | None = None,
    open_snapshots: Callable[[], None] | None = None,
) -> Adw.Window:
    win = Adw.Window(title="Update", transient_for=parent, modal=True)
    win.set_default_size(520, 280)
    header = Adw.HeaderBar()
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    body.set_margin_start(16)
    body.set_margin_end(16)
    body.set_margin_top(12)
    body.set_margin_bottom(16)
    last = (status or {}).get("last_pre_update") or {}
    supported = bool((status or {}).get("snapshots_supported", True))
    text = (
        "MarvinOS takes a snapshot before package updates, then installs the updates. "
        "If the snapshot fails or the snapshot store is over its space cap, the update stops."
    )
    if not supported:
        text += " " + str((status or {}).get("reason") or "This host cannot take MarvinOS snapshots.")
    body.append(Gtk.Label(label=text, xalign=0, wrap=True))
    if last.get("id"):
        body.append(
            Gtk.Label(
                label=f"Last pre-update snapshot: {last.get('id')}. Restore it from Snapshots if an update goes wrong.",
                xalign=0,
                wrap=True,
            )
        )
    body.append(Gtk.Label(label="Command: sudo marvinos update", xalign=0))
    actions = Gtk.Box(spacing=8)
    start = Gtk.Button(label="Start update")
    start.add_css_class("suggested-action")
    snaps = Gtk.Button(label="Open Snapshots")
    actions.append(start)
    actions.append(snaps)
    body.append(actions)
    outer.append(body)
    win.set_content(outer)

    def on_start(*_a) -> None:
        err = _launch_update()
        if err and notify:
            notify(err)
        elif notify:
            notify("Update started in a terminal. A snapshot is taken first.")
        win.close()

    def on_snaps(*_a) -> None:
        win.close()
        if open_snapshots:
            open_snapshots()

    start.connect("clicked", on_start)
    snaps.connect("clicked", on_snaps)
    win.present()
    return win
