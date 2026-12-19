"""Filesystem health and RAG catch-up scan dialog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gi.repository import Adw, GLib, Gtk


def show_fs_health_dialog(
    parent: Gtk.Window | None,
    *,
    on_start: Callable[[], None],
    poll: Callable[[Callable[[dict[str, Any] | None, str | None], None]], None],
) -> Adw.Window:
    win = Adw.Window(
        title="Check file system health",
        transient_for=parent,
        modal=True,
    )
    win.set_default_size(760, 580)

    header = Adw.HeaderBar()
    start_btn = Gtk.Button(label="Start scan")
    start_btn.add_css_class("suggested-action")
    header.pack_start(start_btn)
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)

    summary = Gtk.Label(xalign=0, wrap=True)
    summary.add_css_class("heading")
    summary.set_margin_start(16)
    summary.set_margin_end(16)
    summary.set_margin_top(12)
    summary.set_text("Checks ext4 and newer filesystems, then requeues /home files missing from RAG.")

    progress = Gtk.ProgressBar()
    progress.set_margin_start(16)
    progress.set_margin_end(16)
    progress.set_margin_top(8)
    progress.set_show_text(True)

    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    output = Gtk.TextView()
    output.set_editable(False)
    output.set_cursor_visible(False)
    output.set_monospace(True)
    output.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    output.set_margin_start(12)
    output.set_margin_end(12)
    output.set_margin_top(8)
    output.set_margin_bottom(12)
    scroll.set_child(output)

    outer.append(summary)
    outer.append(progress)
    outer.append(scroll)
    win.set_content(outer)

    running = {"value": False}

    def apply_state(data: dict[str, Any] | None, err: str | None) -> None:
        if err:
            summary.set_text(f"Scan status failed: {err}")
            return
        if not isinstance(data, dict):
            return
        status = str(data.get("status") or "idle")
        summary.set_text(str(data.get("summary") or status))
        try:
            frac = float(data.get("progress") or 0.0)
        except (TypeError, ValueError):
            frac = 0.0
        progress.set_fraction(max(0.0, min(1.0, frac)))
        progress.set_text(str(data.get("phase") or status))
        text = str(data.get("output") or "")
        buf = output.get_buffer()
        buf.set_text(text)
        end = buf.get_end_iter()
        output.scroll_to_iter(end, 0.0, False, 0.0, 1.0)
        running["value"] = status == "running"
        start_btn.set_sensitive(status != "running")
        if status == "running":
            start_btn.set_label("Scanning…")
        else:
            start_btn.set_label("Start scan")

    def tick() -> bool:
        if not win.get_visible():
            return False
        poll(apply_state)
        return True

    def start_clicked(*_args) -> None:
        on_start()
        GLib.timeout_add(400, lambda: (poll(apply_state) or False))

    start_btn.connect("clicked", start_clicked)
    poll(apply_state)
    GLib.timeout_add_seconds(1, tick)
    win.present()
    return win
