#!/usr/bin/env python3
"""MarvinOS Fleet Controls — start, join, invite, and manage a Fleet Group.

Preference pages stay in MarvinOS Settings. This app owns fleet activities.
Files and Chat Connection open this app.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

from config import load as load_config
from net import Client
from peer_prefs import append_peer_sharing_prefs

APP_ID = "com.marvinos.FleetControls"


def run_bg(work: Callable, done: Callable) -> None:
    import threading

    def thread() -> None:
        try:
            data = work()
            err = None
        except Exception as exc:  # noqa: BLE001
            data = None
            err = str(exc)
        GLib.idle_add(done, data, err)

    threading.Thread(target=thread, daemon=True).start()


class FleetWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="Fleet Controls")
        self.set_default_size(720, 760)
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)

        self.toast = Adw.ToastOverlay()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(Adw.HeaderBar())
        scroll = Gtk.ScrolledWindow(vexpand=True)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        form.set_margin_start(16)
        form.set_margin_end(16)
        form.set_margin_top(8)
        form.set_margin_bottom(16)
        note = Gtk.Label(
            label=(
                "Start a fleet, join with a code, invite a machine, and manage members here. "
                "GPU use is also in MarvinOS Settings."
            ),
            xalign=0,
            wrap=True,
        )
        note.add_css_class("dim-label")
        form.append(note)
        append_peer_sharing_prefs(
            form,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
            copy_text=self.copy_text,
        )
        scroll.set_child(form)
        root.append(scroll)
        self.toast.set_child(root)
        self.set_content(self.toast)

    def notify(self, message: str) -> None:
        self.toast.add_toast(Adw.Toast(title=message, timeout=4))

    def copy_text(self, text: str) -> None:
        if not text:
            self.notify("Nothing to copy")
            return
        self.get_clipboard().set(text)
        self.notify("Copied")


class FleetApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.connect("activate", self.on_activate)

    def on_activate(self, _app) -> None:
        win = self.props.active_window
        if not win:
            win = FleetWindow(self)
        win.present()


def main() -> None:
    Adw.init()
    raise SystemExit(FleetApp().run(sys.argv))


if __name__ == "__main__":
    main()
