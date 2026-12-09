"""Dialog to inspect assembled Ask/search context text."""

from __future__ import annotations

from gi.repository import Adw, Gdk, Gtk


def show_context_dialog(
    parent: Gtk.Window | None,
    text: str,
    *,
    title: str = "Context window",
    subtitle: str | None = None,
) -> Adw.Window:
    """Show the exact text that was (or would be) passed into the model context."""
    body = (text or "").strip() or "(empty context)"
    win = Adw.Window(title=title, transient_for=parent, modal=True)
    win.set_default_size(720, 560)

    header = Adw.HeaderBar()
    copy_btn = Gtk.Button(label="Copy")
    copy_btn.add_css_class("suggested-action")
    header.pack_start(copy_btn)
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)

    meta = Gtk.Label(
        label=subtitle or f"{len(body)} characters",
        xalign=0,
        wrap=True,
    )
    meta.add_css_class("dim-label")
    meta.add_css_class("caption")
    meta.set_margin_start(12)
    meta.set_margin_end(12)
    meta.set_margin_top(8)
    meta.set_margin_bottom(4)
    outer.append(meta)

    view = Gtk.TextView(
        editable=False,
        cursor_visible=False,
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        monospace=True,
    )
    view.set_left_margin(10)
    view.set_right_margin(10)
    view.set_top_margin(8)
    view.set_bottom_margin(8)
    view.get_buffer().set_text(body)
    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    scroll.set_child(view)
    outer.append(scroll)

    def _copy(*_args) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            return
        display.get_clipboard().set(body)

    copy_btn.connect("clicked", _copy)
    win.set_content(outer)
    win.present()
    return win
