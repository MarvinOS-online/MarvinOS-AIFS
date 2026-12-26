#!/usr/bin/env python3
"""MarvinOS Vision — name unknown people and objects from clustered crops."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from config import load as load_config
from net import Client

APP_ID = "com.marvinos.Vision"
PAGE_SIZE = 60
_THUMB_SLOTS = threading.Semaphore(6)


def run_bg(work: Callable, done: Callable) -> None:
    def thread() -> None:
        try:
            data = work()
            err = None
        except Exception as exc:  # noqa: BLE001
            data = None
            err = str(exc)
        GLib.idle_add(done, data, err)

    threading.Thread(target=thread, daemon=True).start()


class VisionWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="MarvinOS Vision")
        self.set_default_size(1080, 740)
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)
        self.view = "people"
        self.named = "all"
        self.offset = 0
        self.selected_ids: set[str] = set()
        self._reload_gen = 0
        self._merging = False
        self._source_popover: Gtk.Popover | None = None

        self.toast = Adw.ToastOverlay()
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        self.people_btn = Gtk.ToggleButton(label="People")
        self.objects_btn = Gtk.ToggleButton(label="Objects")
        self.overlaps_btn = Gtk.ToggleButton(label="Overlaps")
        self.people_btn.set_active(True)
        self.objects_btn.set_group(self.people_btn)
        self.overlaps_btn.set_group(self.people_btn)
        self.people_btn.connect("toggled", lambda *_: self._set_view("people"))
        self.objects_btn.connect("toggled", lambda *_: self._set_view("objects"))
        self.overlaps_btn.connect("toggled", lambda *_: self._set_view("overlaps"))
        switch = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        switch.add_css_class("linked")
        switch.append(self.people_btn)
        switch.append(self.objects_btn)
        switch.append(self.overlaps_btn)
        header.set_title_widget(switch)

        self.named_drop = Gtk.DropDown.new_from_strings(["Unknown", "Named", "All"])
        self.named_drop.set_selected(2)
        self.named_drop.connect("notify::selected", lambda *_: self._named_changed())
        header.pack_end(self.named_drop)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh.set_tooltip_text("Refresh")
        refresh.connect("clicked", lambda *_: self.reload())
        header.pack_end(refresh)
        self.merge_btn = Gtk.Button(label="Same identity")
        self.merge_btn.add_css_class("suggested-action")
        self.merge_btn.set_tooltip_text("Mark the checked IDs as the same identity")
        self.merge_btn.set_sensitive(False)
        self.merge_btn.connect("clicked", lambda *_: self._merge_selected())
        header.pack_start(self.merge_btn)
        root.append(header)

        self.status = Gtk.Label(label="Loading clusters…", xalign=0)
        self.status.add_css_class("dim-label")
        self.status.set_margin_start(16)
        self.status.set_margin_end(16)
        self.status.set_margin_top(8)
        root.append(self.status)

        self.flow = Gtk.FlowBox()
        self.flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.flow.set_homogeneous(False)
        self.flow.set_max_children_per_line(4)
        self.flow.set_min_children_per_line(2)
        self.flow.set_column_spacing(12)
        self.flow.set_row_spacing(12)
        self.flow.set_margin_start(16)
        self.flow.set_margin_end(16)
        self.flow.set_margin_bottom(16)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(self.flow)
        root.append(scroll)

        more = Gtk.Button(label="Load more")
        more.set_halign(Gtk.Align.CENTER)
        more.set_margin_bottom(12)
        more.connect("clicked", lambda *_: self.reload(more=True))
        self.more_btn = more
        root.append(more)

        self.toast.set_child(root)
        self.set_content(self.toast)
        self.reload()

    def notify(self, message: str) -> None:
        self.toast.add_toast(Adw.Toast(title=message, timeout=4))

    def _set_view(self, view: str) -> None:
        btn = {
            "people": self.people_btn,
            "objects": self.objects_btn,
            "overlaps": self.overlaps_btn,
        }[view]
        if not btn.get_active():
            return
        if self.view == view:
            return
        self.view = view
        self.selected_ids.clear()
        self._sync_merge_button()
        self.reload()

    def _named_changed(self) -> None:
        labels = ("unknown", "named", "all")
        self.named = labels[int(self.named_drop.get_selected())]
        self.selected_ids.clear()
        self._sync_merge_button()
        self.reload()

    def _show_named_groups(self) -> None:
        if self.named == "all":
            self.reload()
            return
        self.named_drop.set_selected(2)

    def _clear_flow(self) -> None:
        child = self.flow.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.flow.remove(child)
            child = nxt

    def reload(self, more: bool = False) -> None:
        if more:
            self.offset += PAGE_SIZE
        else:
            self.offset = 0
            self._reload_gen += 1
            self._clear_flow()
        gen = self._reload_gen
        self.status.set_text("Loading clusters…")
        view = self.view
        named = self.named
        offset = self.offset

        def work():
            if view == "overlaps":
                return self.client.vision_overlaps(named=named, limit=PAGE_SIZE, offset=offset)
            kind = "person" if view == "people" else "object"
            return self.client.vision_clusters(
                kind, named=named, limit=PAGE_SIZE, offset=offset
            )

        def done(data, err):
            if gen != self._reload_gen:
                return False
            if err:
                self.status.set_text(err)
                self.notify(err)
                return False
            if view == "overlaps":
                items = list((data or {}).get("overlaps") or [])
                total = int((data or {}).get("total") or 0)
                for item in items:
                    self.flow.append(self._overlap_card(item))
            else:
                items = list((data or {}).get("clusters") or [])
                total = int((data or {}).get("total") or 0)
                for item in items:
                    self.flow.append(self._cluster_card(item))
            shown = self.offset + len(items)
            self.status.set_text(f"{shown} of {total}")
            self.more_btn.set_visible(shown < total)
            if total == 0:
                empty = (
                    "No overlapping groups yet."
                    if view == "overlaps"
                    else "No clusters in this view yet. Vision indexing fills this in as photos finish."
                )
                self.status.set_text(empty)
            self._sync_merge_button()
            return False

        run_bg(work, done)

    def _thumb_button(
        self,
        detection_id: int,
        path: str,
        *,
        entity_id: str = "",
        entity_ids: list[str] | None = None,
    ) -> Gtk.Button:
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.COVER)
        picture.set_size_request(88, 88)
        btn = Gtk.Button()
        btn.set_child(picture)
        btn.set_tooltip_text("Review every photo for this ID. Right-click to open the identity, the photo, or its folder.")
        btn.connect(
            "clicked",
            lambda *_: self._open_cluster_review(entity_id=entity_id, entity_ids=entity_ids),
        )
        self._bind_source_menu(btn, path, entity_id=entity_id, entity_ids=entity_ids)
        self._bind_source_menu(picture, path, entity_id=entity_id, entity_ids=entity_ids)

        def work():
            with _THUMB_SLOTS:
                return self.client.vision_crop(int(detection_id), timeout=40)

        def done(data, err):
            if err or not data:
                return False
            try:
                picture.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
            except GLib.Error:
                pass
            return False

        run_bg(work, done)
        return btn

    def _local_photo_path(self, path: str) -> str:
        local = str(path or "").strip()
        if local.startswith("/host/"):
            local = local[6:]
        return local

    def open_source_folder(self, path: str) -> None:
        local = self._local_photo_path(path)
        if not local:
            self.notify("No path available for this photo")
            return
        if os.path.isfile(local):
            folder = os.path.dirname(local)
        elif os.path.isdir(local):
            folder = local
        else:
            folder = os.path.dirname(local)
        if folder and os.path.isdir(folder):
            subprocess.Popen(["xdg-open", folder], start_new_session=True)
            self.notify(f"Opened folder {folder}")
            return

        def work():
            return self.client.request(
                "POST", "/file-api/reveal", json_body={"path": path}, timeout=20
            )

        def done(data, err):
            if err:
                self.notify(f"Could not open folder: {err}")
            else:
                opened = (data or {}).get("path") or folder or path
                self.notify(f"Opened folder {opened}")
            return False

        run_bg(work, done)

    def open_original_photo(self, path: str) -> None:
        local = self._local_photo_path(path)
        if not local:
            self.notify("No path available for this photo")
            return
        if os.path.isfile(local):
            try:
                subprocess.Popen(["xdg-open", local], start_new_session=True)
                self.notify(f"Opening {os.path.basename(local)}")
                return
            except OSError as exc:
                self.notify(f"Open failed: {exc}")
                return

        def work():
            return self.client.request(
                "POST", "/file-api/open", json_body={"path": path}, timeout=20
            )

        def done(data, err):
            if err:
                self.notify(f"Open failed: {err}")
            else:
                opened = (data or {}).get("path") or local or path
                self.notify(f"Opened {os.path.basename(str(opened))}")
            return False

        run_bg(work, done)

    def _bind_source_menu(
        self,
        widget: Gtk.Widget,
        path: str,
        *,
        entity_id: str = "",
        entity_ids: list[str] | None = None,
    ) -> None:
        ids = [str(eid) for eid in (entity_ids or []) if str(eid).strip()]
        if not str(path or "").strip() and not str(entity_id or "").strip() and not ids:
            return
        click = Gtk.GestureClick.new()
        click.set_button(3)
        click.connect(
            "pressed",
            lambda _g, _n, x, y, w=widget, p=path, eid=entity_id, eids=ids: self._show_source_menu(
                w, p, x, y, entity_id=eid, entity_ids=eids
            ),
        )
        widget.add_controller(click)

    def _show_source_menu(
        self,
        widget: Gtk.Widget,
        path: str,
        x: float,
        y: float,
        *,
        entity_id: str = "",
        entity_ids: list[str] | None = None,
    ) -> None:
        old = self._source_popover
        if old is not None:
            old.popdown()
            try:
                old.unparent()
            except Exception:
                pass
        pop = Gtk.Popover()
        host = widget.get_root() or widget
        pop.set_parent(host)
        pop.set_has_arrow(False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        open_btn = Gtk.Button(label="Open photo")
        open_btn.set_size_request(180, -1)
        open_btn.connect(
            "clicked",
            lambda *_: (pop.popdown(), self.open_original_photo(path)),
        )
        folder_btn = Gtk.Button(label="Open source folder")
        folder_btn.set_size_request(180, -1)
        folder_btn.connect(
            "clicked",
            lambda *_: (pop.popdown(), self.open_source_folder(path)),
        )
        identity_btn = Gtk.Button(label="Open identity")
        identity_btn.set_size_request(180, -1)
        identity_btn.connect(
            "clicked",
            lambda *_: (
                pop.popdown(),
                self._open_cluster_review(entity_id=entity_id, entity_ids=entity_ids),
            ),
        )
        box.append(open_btn)
        box.append(folder_btn)
        box.append(identity_btn)
        pop.set_child(box)
        px, py = float(x), float(y)
        if host is not widget:
            translated = widget.translate_coordinates(host, x, y)
            if translated:
                if len(translated) == 3:
                    ok, tx, ty = translated
                    if ok:
                        px, py = tx, ty
                else:
                    px, py = translated
        rect = Gdk.Rectangle()
        rect.x = int(px)
        rect.y = int(py)
        rect.width = 1
        rect.height = 1
        pop.set_pointing_to(rect)
        pop.connect("closed", lambda p: p.unparent() if p.get_parent() else None)
        self._source_popover = pop
        pop.popup()

    def _open_cluster_review(
        self,
        *,
        entity_id: str = "",
        entity_ids: list[str] | None = None,
    ) -> None:
        review_id = entity_id
        if not review_id and entity_ids:
            people = [eid for eid in entity_ids if str(eid).startswith("person_")]
            review_id = people[0] if people else str(entity_ids[0])
        if not review_id:
            self.notify("No cluster selected")
            return

        def work():
            return self.client.vision_cluster(review_id)

        def done(data, err):
            if err or not data:
                self.notify(err or "Could not load those photos")
                return False
            self._present_review(data)
            return False

        run_bg(work, done)

    def _present_review(self, cluster: dict) -> None:
        entity_id = str(cluster.get("entity_id") or "")
        detections = list(cluster.get("detections") or [])
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title=str(cluster.get("label") or entity_id or "Photos"),
            default_width=920,
            default_height=680,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        split_btn = Gtk.Button(label="Remove mismatches")
        split_btn.add_css_class("suggested-action")
        split_btn.set_sensitive(False)
        header.pack_end(split_btn)
        delete_btn = Gtk.Button(label="Delete these photos")
        delete_btn.add_css_class("destructive-action")
        header.pack_start(delete_btn)
        root.append(header)
        status = Gtk.Label(
            label=f"{len(detections)} photos · {entity_id}. Check any that do not belong. Right-click a photo to open the identity, the photo, or its folder.",
            xalign=0,
        )
        status.add_css_class("dim-label")
        status.set_margin_start(16)
        status.set_margin_end(16)
        status.set_margin_top(8)
        status.set_wrap(True)
        root.append(status)
        flow = Gtk.FlowBox()
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_homogeneous(True)
        flow.set_max_children_per_line(5)
        flow.set_min_children_per_line(3)
        flow.set_column_spacing(10)
        flow.set_row_spacing(10)
        flow.set_margin_start(16)
        flow.set_margin_end(16)
        flow.set_margin_top(8)
        flow.set_margin_bottom(16)
        selected: set[int] = set()

        def sync_split() -> None:
            split_btn.set_sensitive(bool(selected))

        for det in detections:
            det_id = int(det["detection_id"])
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.set_size_request(148, -1)
            card.set_hexpand(False)
            card.set_halign(Gtk.Align.START)
            picture = Gtk.Picture(can_shrink=False, content_fit=Gtk.ContentFit.COVER)
            picture.set_size_request(140, 140)
            picture.set_hexpand(False)
            picture.set_vexpand(False)
            picture.set_halign(Gtk.Align.START)
            frame = Gtk.Frame()
            frame.set_size_request(140, 140)
            frame.set_hexpand(False)
            frame.set_child(picture)
            frame.set_tooltip_text("Right-click to open the identity, the photo, or its folder")
            self._bind_source_menu(frame, str(det.get("path") or ""), entity_id=entity_id)
            self._bind_source_menu(picture, str(det.get("path") or ""), entity_id=entity_id)
            card.append(frame)
            check = Gtk.CheckButton(label="Mismatch")
            check.set_tooltip_text(str(det.get("filename") or det.get("path") or ""))

            def toggled(btn, current=det_id) -> None:
                if btn.get_active():
                    selected.add(current)
                else:
                    selected.discard(current)
                sync_split()

            check.connect("toggled", toggled)
            card.append(check)
            name = Gtk.Label(label=str(det.get("filename") or ""), xalign=0)
            name.add_css_class("dim-label")
            name.set_wrap(True)
            name.set_max_width_chars(16)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            card.append(name)
            flow.append(card)

            def work(current=det_id):
                with _THUMB_SLOTS:
                    return self.client.vision_crop(int(current), timeout=40)

            def crop_done(data, err, target=picture):
                if err or not data:
                    return False
                try:
                    target.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
                except GLib.Error:
                    pass
                return False

            run_bg(work, crop_done)

        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(flow)
        root.append(scroll)
        window.set_content(root)

        def remove_mismatches(*_args) -> None:
            ids = sorted(selected)
            if not ids:
                return
            dialog = Adw.MessageDialog.new(
                window,
                "Remove mismatches?",
                f"Take {len(ids)} checked photos off this ID.",
            )
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("split", "Remove mismatches")
            dialog.set_response_appearance("split", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("split")
            dialog.set_close_response("cancel")

            def on_response(_dialog, response: str) -> None:
                if response != "split":
                    return

                def work():
                    return self.client.vision_split(entity_id, ids)

                def split_done(data, err):
                    if err:
                        self.notify(err)
                        return False
                    moved = len((data or {}).get("moved") or [])
                    self.notify(f"Removed {moved} mismatches")
                    window.close()
                    self.reload()
                    return False

                run_bg(work, split_done)

            dialog.connect("response", on_response)
            dialog.present()

        split_btn.connect("clicked", remove_mismatches)
        unique_files = len({str(det.get("path") or "") for det in detections if det.get("path")})
        delete_btn.connect(
            "clicked",
            lambda *_: self._confirm_trash(
                entity_id,
                str(cluster.get("label") or entity_id),
                unique_files or len(detections),
                parent=window,
            ),
        )
        window.present()

    def _confirm_trash(
        self,
        entity_id: str,
        label: str,
        count: int,
        *,
        parent: Gtk.Window | None = None,
    ) -> None:
        dialog = Adw.MessageDialog.new(
            parent or self,
            "Delete these photos?",
            f"Move {count} photos for {label} to Trash. Photos that also show other people or objects move too.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("trash", "Delete these photos")
        dialog.set_response_appearance("trash", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            if response != "trash":
                return

            def work():
                return self.client.vision_trash(entity_id)

            def done(data, err):
                if err:
                    self.notify(err)
                    return False
                moved = int((data or {}).get("trashed") or 0)
                failed = list((data or {}).get("failed") or [])
                if failed:
                    self.notify(f"Moved {moved} photos to Trash. {len(failed)} could not be moved.")
                else:
                    self.notify(f"Moved {moved} photos to Trash")
                if parent is not None and parent is not self:
                    parent.close()
                self.reload()
                return False

            run_bg(work, done)

        dialog.connect("response", on_response)
        dialog.present()

    def _sync_merge_button(self) -> None:
        people = self.view == "people"
        self.merge_btn.set_visible(people)
        self.merge_btn.set_sensitive(
            people and not self._merging and len(self.selected_ids) >= 2
        )

    def _merge_selected(self) -> None:
        ids = sorted(self.selected_ids)
        if len(ids) < 2:
            self.notify("Check at least two people first")
            return
        dialog = Adw.MessageDialog.new(
            self,
            "Same identity?",
            f"Treat these {len(ids)} IDs as one identity.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("merge", "Same identity")
        dialog.set_response_appearance("merge", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("merge")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            if response != "merge":
                return

            self._merging = True
            self._sync_merge_button()
            self.status.set_text("Merging…")

            def work():
                return self.client.vision_merge(ids)

            def done(data, err):
                self._merging = False
                if err:
                    self.notify(err)
                    self.reload()
                    return False
                kept = str((data or {}).get("entity_id") or "")
                self.selected_ids.clear()
                self.notify(f"Merged into {kept}" if kept else "Merged")
                self.reload()
                return False

            run_bg(work, done)

        dialog.connect("response", on_response)
        dialog.present()

    def _cluster_card(self, item: dict) -> Gtk.Widget:
        entity_id = str(item.get("entity_id") or "")
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.set_size_request(250, -1)
        card.set_hexpand(False)
        card.add_css_class("card")
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if str(item.get("kind") or "") == "person":
            check = Gtk.CheckButton()
            check.set_active(entity_id in self.selected_ids)
            check.set_tooltip_text("Select this ID")

            def toggled(btn, eid=entity_id) -> None:
                if btn.get_active():
                    self.selected_ids.add(eid)
                else:
                    self.selected_ids.discard(eid)
                self._sync_merge_button()

            check.connect("toggled", toggled)
            head.append(check)
        title = Gtk.Label(label=str(item.get("label") or entity_id), xalign=0)
        title.set_wrap(True)
        title.set_hexpand(True)
        head.append(title)
        card.append(head)
        meta = Gtk.Label(
            label=f"{item.get('count') or 0} photos · {entity_id}",
            xalign=0,
        )
        meta.add_css_class("dim-label")
        meta.set_wrap(True)
        card.append(meta)
        thumbs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        shown = list(item.get("thumbs") or [])
        if not shown:
            shown = [{"detection_id": item["detection_id"], "path": item.get("path")}]
        for thumb in shown[:4]:
            thumbs.append(
                self._thumb_button(
                    int(thumb["detection_id"]),
                    str(thumb.get("path") or ""),
                    entity_id=entity_id,
                )
            )
        card.append(thumbs)
        card.append(self._name_row(entity_id, str(item.get("name") or "")))
        delete = Gtk.Button(label="Delete these photos")
        delete.add_css_class("destructive-action")
        delete.set_halign(Gtk.Align.START)
        file_count = int(item.get("count") or 0)
        delete.connect(
            "clicked",
            lambda *_args, eid=entity_id, lab=str(item.get("label") or entity_id), n=file_count: self._confirm_trash(
                eid, lab, n
            ),
        )
        card.append(delete)
        frame = Gtk.Frame()
        frame.set_hexpand(False)
        frame.set_child(card)
        return frame

    def _name_row(self, entity_id: str, current: str) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        entry = Gtk.Entry()
        entry.set_placeholder_text("name one, name two, etc.")
        entry.set_tooltip_text("Separate several names with commas, then click Save")
        entry.set_text(current)
        entry.set_hexpand(True)
        entry.set_width_chars(22)
        save = Gtk.Button(label="Click Save")
        save.add_css_class("suggested-action")
        save.set_tooltip_text("Save this name")
        hint = Gtk.Label(label="Click Save to keep this name", xalign=0)
        hint.add_css_class("dim-label")

        def sync_hint(*_args) -> None:
            typed = entry.get_text().strip()
            hint.set_visible(bool(typed) and typed != current)

        def save_name(*_args) -> None:
            name = entry.get_text().strip()
            if not name:
                self.notify("Enter a name first")
                return

            def work():
                return self.client.vision_name(entity_id, name)

            def done(_data, err):
                if err:
                    self.notify(err)
                    return False
                self.notify(f"Saved {name}")
                self._show_named_groups()
                return False

            run_bg(work, done)

        save.connect("clicked", save_name)
        entry.connect("activate", save_name)
        entry.connect("changed", sync_hint)
        row.append(entry)
        row.append(save)
        if current:
            clear = Gtk.Button(label="Clear")

            def clear_name(*_args) -> None:
                def work():
                    return self.client.vision_clear_name(entity_id)

                def done(_data, err):
                    if err:
                        self.notify(err)
                        return False
                    self.notify("Name cleared")
                    self._show_named_groups()
                    return False

                run_bg(work, done)

            clear.connect("clicked", clear_name)
            row.append(clear)
        box.append(row)
        box.append(hint)
        sync_hint()
        return box

    def _overlap_card(self, item: dict) -> Gtk.Widget:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.set_size_request(280, -1)
        card.set_hexpand(False)
        title = Gtk.Label(label=str(item.get("label") or "Overlap"), xalign=0)
        title.set_wrap(True)
        card.append(title)
        meta = Gtk.Label(label=f"{item.get('count') or 0} photos together", xalign=0)
        meta.add_css_class("dim-label")
        card.append(meta)
        thumbs = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        overlap_ids = [str(eid) for eid in list(item.get("entity_ids") or []) if eid]
        for photo in list(item.get("photos") or [])[:4]:
            thumbs.append(
                self._thumb_button(
                    int(photo["detection_id"]),
                    str(photo.get("path") or ""),
                    entity_ids=overlap_ids,
                )
            )
        card.append(thumbs)
        for member in list(item.get("members") or []):
            kind = str(member.get("kind") or "")
            label = Gtk.Label(
                label=f"{kind}: {member.get('label') or member.get('entity_id')}",
                xalign=0,
            )
            card.append(label)
            card.append(
                self._name_row(
                    str(member.get("entity_id") or ""),
                    str(member.get("name") or ""),
                )
            )
        frame = Gtk.Frame()
        frame.set_hexpand(False)
        frame.set_child(card)
        return frame


class VisionApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.connect("activate", self.on_activate)

    def on_activate(self, _app) -> None:
        win = self.props.active_window
        if not win:
            win = VisionWindow(self)
        win.present()


def main() -> None:
    Adw.init()
    raise SystemExit(VisionApp().run(sys.argv))


if __name__ == "__main__":
    main()
