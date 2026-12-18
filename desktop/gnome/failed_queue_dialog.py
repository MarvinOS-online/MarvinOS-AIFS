"""Failed queue window: inspect failed jobs/files, acknowledge, and selectively reprocess."""

from __future__ import annotations

from typing import Callable, Literal

from gi.repository import Adw, Gdk, Gtk, Pango


def _item_key(item: dict) -> str:
    return (
        item.get("ack_key")
        or f"{item.get('source') or ''}|{item.get('job_id') or ''}|{item.get('file_id') or ''}|{item.get('path') or ''}|{item.get('job_type') or ''}"
    )


class FailedQueueDialog(Adw.Window):
    """Review failed queue items: reprocess, acknowledge, or show location."""

    def __init__(
        self,
        parent: Gtk.Window,
        *,
        on_reveal_path: Callable[[str, str], None],
    ) -> None:
        super().__init__(
            transient_for=parent,
            modal=False,
            title="Failed queue",
            default_width=960,
            default_height=660,
        )
        self._on_reveal_path = on_reveal_path
        self._all_items: list[dict] = []
        self._counts: dict = {}
        self._selected_keys: set[str] = set()
        self._visible_rows: list[tuple[str, Gtk.CheckButton]] = []
        self._syncing_checks = False
        self._view: Literal["active", "acked"] = "active"

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(root)

        header = Adw.HeaderBar()
        self.refresh_btn = Gtk.Button(label="Refresh")
        header.pack_end(self.refresh_btn)
        root.append(header)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.set_margin_start(14)
        body.set_margin_end(14)
        body.set_margin_top(10)
        body.set_margin_bottom(14)
        body.set_vexpand(True)
        root.append(body)

        self.summary_label = Gtk.Label(label="Loading failed queue…", xalign=0, wrap=True)
        self.summary_label.add_css_class("dim-label")
        body.append(self.summary_label)

        view_row = Gtk.Box(spacing=8)
        view_row.append(Gtk.Label(label="Show:", xalign=0))
        self.view_active_btn = Gtk.ToggleButton(label="Unacknowledged")
        self.view_acked_btn = Gtk.ToggleButton(label="Acknowledged")
        self.view_active_btn.set_active(True)
        self.view_acked_btn.set_group(self.view_active_btn)
        self.view_active_btn.connect("toggled", self._on_view_toggled)
        view_row.append(self.view_active_btn)
        view_row.append(self.view_acked_btn)
        body.append(view_row)

        controls = Gtk.Box(spacing=8)
        self.filter_entry = Gtk.SearchEntry()
        self.filter_entry.set_placeholder_text("Filter by file, path, type, or error…")
        self.filter_entry.set_hexpand(True)
        self.filter_entry.connect("search-changed", lambda *_: self._render_list())
        controls.append(self.filter_entry)

        self.select_all_btn = Gtk.Button(label="Select all")
        self.select_all_btn.connect("clicked", lambda *_: self._select_visible(True))
        controls.append(self.select_all_btn)

        self.select_none_btn = Gtk.Button(label="Select none")
        self.select_none_btn.connect("clicked", lambda *_: self._select_visible(False))
        controls.append(self.select_none_btn)

        self.reprocess_selected_btn = Gtk.Button(label="Reprocess selected")
        self.reprocess_selected_btn.add_css_class("suggested-action")
        self.reprocess_selected_btn.set_sensitive(False)
        controls.append(self.reprocess_selected_btn)

        self.reprocess_all_btn = Gtk.Button(label="Reprocess all")
        self.reprocess_all_btn.set_sensitive(False)
        controls.append(self.reprocess_all_btn)

        self.ack_selected_btn = Gtk.Button(label="Acknowledge selected")
        self.ack_selected_btn.set_tooltip_text(
            "Mark selected failures as acknowledged (hide from the active list; button goes green at zero)"
        )
        self.ack_selected_btn.set_sensitive(False)
        controls.append(self.ack_selected_btn)

        self.ack_all_btn = Gtk.Button(label="Acknowledge all")
        self.ack_all_btn.set_tooltip_text(
            "Acknowledge every unacknowledged failure currently in the queue"
        )
        self.ack_all_btn.set_sensitive(False)
        controls.append(self.ack_all_btn)

        self.unack_selected_btn = Gtk.Button(label="Unacknowledge selected")
        self.unack_selected_btn.set_tooltip_text(
            "Move selected acknowledged items back into the active failed queue"
        )
        self.unack_selected_btn.set_sensitive(False)
        self.unack_selected_btn.set_visible(False)
        controls.append(self.unack_selected_btn)

        self.unack_all_btn = Gtk.Button(label="Unacknowledge all")
        self.unack_all_btn.set_sensitive(False)
        self.unack_all_btn.set_visible(False)
        controls.append(self.unack_all_btn)
        body.append(controls)

        scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.listbox = Gtk.ListBox()
        self.listbox.add_css_class("boxed-list")
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        scroll.set_child(self.listbox)
        body.append(scroll)

        # Parent wires these.
        self.on_view_changed: Callable[[str], None] | None = None

    def _on_view_toggled(self, button: Gtk.ToggleButton) -> None:
        if not button.get_active():
            return
        self._view = "active" if button is self.view_active_btn else "acked"
        self._selected_keys.clear()
        self._sync_action_visibility()
        if self.on_view_changed:
            self.on_view_changed(self._view)

    def _sync_action_visibility(self) -> None:
        acked = self._view == "acked"
        self.ack_selected_btn.set_visible(not acked)
        self.ack_all_btn.set_visible(not acked)
        self.unack_selected_btn.set_visible(acked)
        self.unack_all_btn.set_visible(acked)
        self.reprocess_selected_btn.set_visible(True)
        self.reprocess_all_btn.set_visible(not acked)

    def set_busy(self, busy: bool) -> None:
        self.refresh_btn.set_sensitive(not busy)
        self.select_all_btn.set_sensitive(not busy and bool(self._visible_rows))
        self.select_none_btn.set_sensitive(not busy and bool(self._selected_keys))
        active = int(self._counts.get("active") or 0)
        acked = int(self._counts.get("acked") or 0)
        self.reprocess_all_btn.set_sensitive(
            not busy and self._view == "active" and (active > 0 or bool(self._all_items))
        )
        self.reprocess_selected_btn.set_sensitive(not busy and bool(self._selected_keys))
        self.ack_all_btn.set_sensitive(
            not busy and self._view == "active" and (active > 0 or bool(self._all_items))
        )
        self.ack_selected_btn.set_sensitive(not busy and bool(self._selected_keys) and self._view == "active")
        self.unack_all_btn.set_sensitive(
            not busy and self._view == "acked" and (acked > 0 or bool(self._all_items))
        )
        self.unack_selected_btn.set_sensitive(not busy and bool(self._selected_keys) and self._view == "acked")

    def apply_data(self, data: dict) -> None:
        items = list(data.get("items") or [])
        self._all_items = items
        self._counts = dict(data.get("counts") or {})
        valid_keys = {_item_key(it) for it in items}
        self._selected_keys &= valid_keys
        self._sync_action_visibility()
        self._render_list()

    def selected_items(self) -> list[dict]:
        return [it for it in self._all_items if _item_key(it) in self._selected_keys]

    def current_view(self) -> str:
        return self._view

    def _clear_listbox(self) -> None:
        child = self.listbox.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.listbox.remove(child)
            child = nxt
        self._visible_rows = []

    def _filtered_items(self) -> list[dict]:
        needle = (self.filter_entry.get_text() or "").strip().lower()
        if not needle:
            return self._all_items
        out: list[dict] = []
        for it in self._all_items:
            hay = " ".join(
                str(it.get(k) or "")
                for k in ("filename", "path", "job_type", "error", "source")
            ).lower()
            if needle in hay:
                out.append(it)
        return out

    def _update_summary_and_buttons(self) -> None:
        active = int(self._counts.get("active", len(self._all_items) if self._view == "active" else 0))
        acked = int(self._counts.get("acked", len(self._all_items) if self._view == "acked" else 0))
        shown = len(self._all_items)
        sel = len(self._selected_keys)
        truncated = bool(self._counts.get("truncated")) or (
            self._view == "active" and active > shown > 0
        ) or (self._view == "acked" and acked > shown > 0)
        if self._view == "acked":
            if shown == 0:
                self.summary_label.set_text(
                    f"No acknowledged failures · {active:,} still active"
                    if active
                    else "No acknowledged failures."
                )
            else:
                head = (
                    f"Showing {shown:,} of {acked:,} acknowledged"
                    if truncated and acked > shown
                    else f"{acked:,} acknowledged"
                )
                self.summary_label.set_text(
                    f"{head} · {sel:,} selected · {active:,} still active"
                )
        else:
            if shown == 0:
                self.summary_label.set_text(
                    f"No unacknowledged failures · {acked:,} acknowledged"
                    if acked
                    else "No failed items in the queue."
                )
            else:
                head = (
                    f"Showing {shown:,} of {active:,} unacknowledged"
                    if truncated and active > shown
                    else f"{active:,} unacknowledged"
                )
                bits = [head]
                if acked:
                    bits.append(f"{acked:,} acknowledged")
                bits.append(f"{sel:,} selected")
                self.summary_label.set_text(" · ".join(bits))
        self.reprocess_selected_btn.set_label(
            f"Reprocess selected ({sel})" if sel else "Reprocess selected"
        )
        self.ack_selected_btn.set_label(
            f"Acknowledge selected ({sel})" if sel else "Acknowledge selected"
        )
        self.unack_selected_btn.set_label(
            f"Unacknowledge selected ({sel})" if sel else "Unacknowledge selected"
        )
        self.set_busy(False)

    def _select_visible(self, checked: bool) -> None:
        self._syncing_checks = True
        try:
            for key, cb in self._visible_rows:
                if checked:
                    self._selected_keys.add(key)
                else:
                    self._selected_keys.discard(key)
                cb.set_active(checked)
            if not checked and not (self.filter_entry.get_text() or "").strip():
                self._selected_keys.clear()
        finally:
            self._syncing_checks = False
        self._update_summary_and_buttons()

    def _on_check_toggled(self, cb: Gtk.CheckButton, key: str) -> None:
        if self._syncing_checks:
            return
        if cb.get_active():
            self._selected_keys.add(key)
        else:
            self._selected_keys.discard(key)
        self._update_summary_and_buttons()

    def _render_list(self) -> None:
        self._clear_listbox()
        items = self._filtered_items()
        if not items:
            row = Gtk.ListBoxRow()
            if self._all_items:
                msg = "No failed items match the current filter."
            elif self._view == "acked":
                msg = "No acknowledged failures."
            else:
                msg = "No unacknowledged failed queue items."
            lbl = Gtk.Label(
                label=msg,
                xalign=0,
                margin_top=14,
                margin_bottom=14,
                margin_start=14,
                margin_end=14,
            )
            lbl.add_css_class("dim-label")
            row.set_child(lbl)
            self.listbox.append(row)
            self._update_summary_and_buttons()
            return

        for it in items:
            key = _item_key(it)
            row = Gtk.ListBoxRow()
            outer = Gtk.Box(spacing=10)
            outer.set_margin_top(8)
            outer.set_margin_bottom(8)
            outer.set_margin_start(10)
            outer.set_margin_end(10)

            cb = Gtk.CheckButton()
            cb.set_valign(Gtk.Align.START)
            cb.set_active(key in self._selected_keys)
            cb.connect("toggled", self._on_check_toggled, key)
            outer.append(cb)
            self._visible_rows.append((key, cb))

            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            top = Gtk.Box(spacing=8)
            filename = str(it.get("filename") or it.get("path") or "—")
            name_lbl = Gtk.Label(label=filename, xalign=0, hexpand=True)
            name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            name_lbl.add_css_class("heading")
            top.append(name_lbl)

            jt = str(it.get("job_type") or it.get("source") or "error")
            attempts = it.get("attempts")
            max_attempts = it.get("max_attempts")
            meta_bits = [jt]
            if it.get("acknowledged"):
                meta_bits.append("acknowledged")
            if attempts is not None and max_attempts is not None:
                meta_bits.append(f"attempts {attempts}/{max_attempts}")
            updated = str(it.get("updated_at") or "")
            if updated:
                meta_bits.append(updated.replace("T", " ").replace("+00:00", " UTC"))
            meta_lbl = Gtk.Label(label=" · ".join(meta_bits), xalign=1)
            meta_lbl.add_css_class("caption")
            meta_lbl.add_css_class("dim-label")
            top.append(meta_lbl)
            info.append(top)

            path_str = str(it.get("path") or "")
            if path_str:
                path_lbl = Gtk.Label(label=path_str, xalign=0)
                path_lbl.add_css_class("caption")
                path_lbl.add_css_class("dim-label")
                path_lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
                path_lbl.set_tooltip_text(f"Show location: {path_str}")
                path_lbl.set_cursor(Gdk.Cursor.new_from_name("pointer"))
                click = Gtk.GestureClick.new()
                click.set_button(1)
                click.connect(
                    "pressed",
                    lambda _g, _n, _x, _y, p=path_str, f=filename: self._on_reveal_path(p, f),
                )
                path_lbl.add_controller(click)
                info.append(path_lbl)

            err_str = str(it.get("error") or "").strip() or "No error detail recorded"
            err_lbl = Gtk.Label(label=err_str, xalign=0, wrap=True)
            err_lbl.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            err_lbl.add_css_class("caption")
            err_lbl.add_css_class("error")
            info.append(err_lbl)
            outer.append(info)

            if path_str:
                reveal_btn = Gtk.Button(label="Show location")
                reveal_btn.set_valign(Gtk.Align.CENTER)
                reveal_btn.set_tooltip_text("Open the containing folder in the file manager")
                reveal_btn.connect(
                    "clicked",
                    lambda _b, p=path_str, f=filename: self._on_reveal_path(p, f),
                )
                outer.append(reveal_btn)

            row.set_child(outer)
            self.listbox.append(row)

        self._update_summary_and_buttons()


def show_failed_queue_dialog(
    parent: Gtk.Window,
    *,
    on_reveal_path: Callable[[str, str], None],
) -> FailedQueueDialog:
    dialog = FailedQueueDialog(parent, on_reveal_path=on_reveal_path)
    dialog.present()
    return dialog
