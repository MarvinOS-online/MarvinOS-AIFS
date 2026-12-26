"""Local btrfs snapshot management dialog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gi.repository import Adw, GLib, Gtk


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


def show_snapshots_dialog(
    parent: Gtk.Window | None,
    *,
    load: Callable[[Callable[[dict[str, Any] | None, str | None], None]], None],
    create: Callable[[str], None],
    delete: Callable[[str], None],
    prune: Callable[[], None],
    save_config: Callable[[dict[str, Any]], None],
    restore: Callable[[str], None],
    browse: Callable[[str, str, Callable[[dict[str, Any] | None, str | None], None]], None],
    restore_file: Callable[[str, str, str, bool, Callable[[dict[str, Any] | None, str | None], None]], None],
    send: Callable[[str, str, bool], None],
) -> Adw.Window:
    win = Adw.Window(
        title="Snapshots",
        transient_for=parent,
        modal=True,
    )
    win.set_default_size(1280, 720)

    header = Adw.HeaderBar()
    create_btn = Gtk.Button(label="Create now")
    create_btn.add_css_class("suggested-action")
    header.pack_start(create_btn)
    prune_btn = Gtk.Button(label="Prune")
    header.pack_start(prune_btn)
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
    summary.set_text("Loading snapshots…")

    progress = Gtk.ProgressBar()
    progress.set_margin_start(16)
    progress.set_margin_end(16)
    progress.set_margin_top(8)
    progress.set_show_text(True)

    cap_note = Gtk.Label(xalign=0, wrap=True)
    cap_note.add_css_class("dim-label")
    cap_note.set_margin_start(16)
    cap_note.set_margin_end(16)
    cap_note.set_margin_top(6)
    cap_note.set_text(
        "Space cap is for this machine, including received copies. A send uses the other machine's cap. The meter counts boot archives."
    )

    form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    form.set_margin_start(12)
    form.set_margin_end(12)
    form.set_margin_top(8)

    enabled = Gtk.CheckButton(label="Create snapshots on a schedule")
    schedule = Gtk.DropDown.new_from_strings(["hourly", "daily", "weekly"])
    hour = Gtk.SpinButton.new_with_range(0, 23, 1)
    keep = Gtk.SpinButton.new_with_range(1, 365, 1)
    keep_received = Gtk.SpinButton.new_with_range(1, 365, 1)
    cap = Gtk.SpinButton.new_with_range(1, 90, 1)
    send_enabled = Gtk.CheckButton(label="Also send each scheduled snapshot to another machine")
    schedule_peer = Gtk.DropDown.new_from_strings(["Do not send"])
    schedule_peer.set_hexpand(True)
    send_mode = Gtk.DropDown.new_from_strings(["Automatic", "Full", "Incremental"])
    comment = Gtk.Entry()
    comment.set_placeholder_text("Optional comment for Create now")
    comment.set_hexpand(True)
    save_btn = Gtk.Button(label="Save schedule")

    def _field(label: str, widget: Gtk.Widget) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        caption = Gtk.Label(label=label, xalign=0, wrap=True)
        caption.set_hexpand(True)
        widget.set_hexpand(False)
        row.append(caption)
        row.append(widget)
        return row

    form.append(enabled)
    form.append(_field("Schedule", schedule))
    form.append(_field("Hour (daily/weekly)", hour))
    form.append(_field("Keep last N snapshots from this machine", keep))
    form.append(_field("Keep last N copies received from other machines", keep_received))
    form.append(_field("Space cap % of this machine", cap))
    form.append(send_enabled)
    form.append(_field("Send scheduled snapshots to", schedule_peer))
    form.append(_field("Scheduled send", send_mode))

    def _section(title: str) -> Gtk.Label:
        lab = Gtk.Label(label=title, xalign=0)
        lab.add_css_class("heading")
        lab.set_margin_start(16)
        lab.set_margin_end(16)
        lab.set_margin_top(10)
        return lab

    local_heading = _section("Snapshots from this machine")
    local_list = Gtk.ListBox()
    local_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
    local_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    local_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    local_scroll.set_min_content_height(120)
    local_scroll.set_child(local_list)
    local_scroll.set_margin_start(16)
    local_scroll.set_margin_end(16)
    local_scroll.set_margin_top(6)

    received_heading = _section("Copies received from other machines")
    received_list = Gtk.ListBox()
    received_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
    received_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    received_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    received_scroll.set_min_content_height(100)
    received_scroll.set_child(received_list)
    received_scroll.set_margin_start(16)
    received_scroll.set_margin_end(16)
    received_scroll.set_margin_top(6)

    actions = Gtk.Box(spacing=8)
    actions.set_margin_start(16)
    actions.set_margin_end(16)
    actions.set_margin_top(8)
    actions.set_margin_bottom(8)
    delete_btn = Gtk.Button(label="Delete selected")
    delete_btn.add_css_class("destructive-action")
    browse_btn = Gtk.Button(label="Browse selected")
    restore_btn = Gtk.Button(label="Restore selected…")
    actions.append(delete_btn)
    actions.append(browse_btn)
    actions.append(restore_btn)

    peer_row = Gtk.Box(spacing=8)
    peer_row.set_margin_start(16)
    peer_row.set_margin_end(16)
    peer_row.set_margin_bottom(8)
    peer_drop = Gtk.DropDown.new_from_strings(["No fleet peer can receive snapshots"])
    peer_drop.set_hexpand(True)
    send_btn = Gtk.Button(label="Send selected full")
    send_inc_btn = Gtk.Button(label="Send selected incremental")
    peer_row.append(Gtk.Label(label="Send to", xalign=0))
    peer_row.append(peer_drop)
    peer_row.append(send_btn)
    peer_row.append(send_inc_btn)
    peer_ids: list[str] = []
    schedule_peer_ids: list[str] = [""]
    peer_copies = Gtk.Label(xalign=0, wrap=True)
    peer_copies.add_css_class("dim-label")
    peer_copies.set_margin_start(16)
    peer_copies.set_margin_end(16)
    peer_copies.set_text("Copies already stored on the selected machine appear here after a peer is chosen.")

    output = Gtk.TextView()
    output.set_editable(False)
    output.set_cursor_visible(False)
    output.set_monospace(True)
    output.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
    out_scroll = Gtk.ScrolledWindow()
    out_scroll.set_min_content_height(64)
    out_scroll.set_child(output)
    out_scroll.set_margin_start(16)
    out_scroll.set_margin_end(16)
    out_scroll.set_margin_bottom(12)

    left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    left.set_size_request(420, -1)
    left.append(summary)
    left.append(cap_note)
    left.append(progress)
    left_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=False)
    left_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    left_scroll.set_child(form)
    left.append(left_scroll)
    comment.set_margin_start(12)
    comment.set_margin_end(12)
    comment.set_margin_top(8)
    save_btn.set_margin_start(12)
    save_btn.set_margin_end(12)
    save_btn.set_margin_top(6)
    save_btn.set_margin_bottom(8)
    left.append(comment)
    left.append(save_btn)

    right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    right.set_hexpand(True)
    right.append(local_heading)
    right.append(local_scroll)
    right.append(received_heading)
    right.append(received_scroll)
    right.append(actions)
    right.append(peer_row)
    right.append(peer_copies)

    columns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    columns.set_vexpand(True)
    columns.append(left)
    columns.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
    columns.append(right)

    outer.append(columns)
    outer.append(out_scroll)
    win.set_content(outer)

    selected: dict[str, str | None] = {"id": None, "origin": None}
    applying = {"value": False}
    inflight = {"value": False}

    def selected_row():
        row = local_list.get_selected_row()
        if row is not None:
            return row
        return received_list.get_selected_row()

    def selected_id() -> str | None:
        row = selected_row()
        if row is None:
            return selected["id"]
        return getattr(row, "snap_id", None)

    def apply_data(data: dict[str, Any] | None, err: str | None) -> None:
        inflight["value"] = False
        if err:
            summary.set_text(f"Could not load snapshots: {err}")
            return
        if not isinstance(data, dict):
            return
        cap_info = data.get("capability") if isinstance(data.get("capability"), dict) else {}
        cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
        space = data.get("space") if isinstance(data.get("space"), dict) else {}
        op = data.get("operation") if isinstance(data.get("operation"), dict) else {}
        supported = bool(cap_info.get("supported"))
        if not supported:
            summary.set_text(str(cap_info.get("reason") or "Snapshots need a btrfs root filesystem."))
        else:
            used = _fmt_bytes(space.get("used_bytes"))
            cap_b = _fmt_bytes(space.get("cap_bytes"))
            local_n = sum(1 for item in (data.get("snapshots") or []) if isinstance(item, dict) and not item.get("received_from"))
            recv_n = sum(1 for item in (data.get("snapshots") or []) if isinstance(item, dict) and item.get("received_from"))
            summary.set_text(
                f"{local_n} from this machine · {recv_n} received · boot archives {used} / cap {cap_b}"
            )
        focused = win.get_focus()
        editing = focused in {
            enabled, schedule, hour, keep, keep_received, cap, send_enabled,
            schedule_peer, send_mode, comment, save_btn,
        }
        if not editing:
            applying["value"] = True
            enabled.set_active(bool(cfg.get("schedule_enabled")))
            kind = str(cfg.get("schedule") or "daily")
            schedule.set_selected({"hourly": 0, "daily": 1, "weekly": 2}.get(kind, 1))
            hour.set_value(int(cfg.get("hour") or 3))
            keep.set_value(int(cfg.get("keep") or 14))
            keep_received.set_value(int(cfg.get("keep_received") or 14))
            cap.set_value(int(cfg.get("space_cap_percent") or 25))
            send_enabled.set_active(bool(cfg.get("send_peer_id")))
            send_mode.set_selected({"auto": 0, "full": 1, "incremental": 2}.get(str(cfg.get("send_mode") or "auto"), 0))
            applying["value"] = False

        status = str(op.get("status") or "idle")
        try:
            frac = float(op.get("progress") or 0.0)
        except (TypeError, ValueError):
            frac = 0.0
        progress.set_fraction(max(0.0, min(1.0, frac)))
        progress.set_text(str(op.get("summary") or op.get("phase") or status))
        buf = output.get_buffer()
        buf.set_text(str(op.get("output") or op.get("error") or ""))

        busy = status == "running" or not supported
        create_btn.set_sensitive(not busy)
        prune_btn.set_sensitive(not busy)
        delete_btn.set_sensitive(not busy)
        browse_btn.set_sensitive(not busy)
        restore_btn.set_sensitive(not busy)
        save_btn.set_sensitive(supported)

        current = selected_id()
        current_origin = selected["origin"]

        def fill_list(box: Gtk.ListBox, items: list[dict[str, Any]], origin: str) -> None:
            while True:
                row = box.get_row_at_index(0)
                if row is None:
                    break
                box.remove(row)
            if not items:
                empty = Gtk.ListBoxRow()
                empty.set_selectable(False)
                empty.set_child(Gtk.Label(label="None yet.", xalign=0))
                box.append(empty)
                return
            for item in items:
                snap_id = str(item.get("id") or "")
                checksum = "checksum ok" if item.get("checksum_ok") else str(item.get("checksum_detail") or "checksum failed")
                home = "root+home" if item.get("home") else "root"
                structures = "boot structures saved" if item.get("firmware") else "boot files only"
                title = str(item.get("label") or snap_id)
                label = (
                    f"{title}  {item.get('kind') or ''}  "
                    f"{home}  {structures}  {_fmt_bytes(item.get('size_bytes'))}  {checksum}"
                )
                if item.get("transfer"):
                    label += f"  {item.get('transfer')}"
                if item.get("parent_id"):
                    label += f"  parent {item.get('parent_id')}"
                if item.get("firmware") and not item.get("raw_image_saved"):
                    note = str(item.get("raw_image_note") or "").strip()
                    if note:
                        label += f"  — {note}"
                if item.get("received_from"):
                    label += f"  — from {item.get('received_from')}"
                if item.get("comment"):
                    label += f"  — {item.get('comment')}"
                if item.get("pinned"):
                    label += "  — pinned for rollback"
                row = Gtk.ListBoxRow()
                row.snap_id = snap_id  # type: ignore[attr-defined]
                row.snap_label = title  # type: ignore[attr-defined]
                row.snap_origin = origin  # type: ignore[attr-defined]
                lab = Gtk.Label(label=label, xalign=0, wrap=True)
                lab.set_margin_start(8)
                lab.set_margin_end(8)
                lab.set_margin_top(6)
                lab.set_margin_bottom(6)
                row.set_child(lab)
                box.append(row)
                if current and snap_id == current and current_origin == origin:
                    box.select_row(row)

        snaps = [item for item in (data.get("snapshots") or []) if isinstance(item, dict)]
        fill_list(local_list, [item for item in snaps if not item.get("received_from")], "local")
        fill_list(received_list, [item for item in snaps if item.get("received_from")], "received")

        peers = [item for item in (data.get("peers") or []) if isinstance(item, dict)]
        labels = []
        peer_ids.clear()
        schedule_labels = ["Do not send"]
        schedule_peer_ids.clear()
        schedule_peer_ids.append("")
        previous_idx = int(peer_drop.get_selected() or 0)
        previous_send = peer_ids[previous_idx] if 0 <= previous_idx < len(peer_ids) else ""
        for peer in peers:
            peer_id = str(peer.get("id") or "")
            peer_ids.append(peer_id)
            state = "can receive" if peer.get("can_receive") else (peer.get("reason") or "cannot receive")
            labels.append(f"{peer.get('name') or peer_id} — {state}")
            schedule_labels.append(f"{peer.get('name') or peer_id} — {state}")
            schedule_peer_ids.append(peer_id)
        if not labels:
            labels = ["No fleet peer can receive snapshots"]
            peer_ids.append("")
        saved_peer = str(cfg.get("send_peer_id") or "")
        if not editing:
            schedule_peer.set_model(Gtk.StringList.new(schedule_labels))
            if saved_peer in schedule_peer_ids:
                schedule_peer.set_selected(schedule_peer_ids.index(saved_peer))
        peer_drop.set_model(Gtk.StringList.new(labels))
        if previous_send and previous_send in peer_ids:
            peer_drop.set_selected(peer_ids.index(previous_send))
        chosen = int(peer_drop.get_selected() or 0)
        chosen_id = peer_ids[chosen] if 0 <= chosen < len(peer_ids) else ""
        chosen_peer = next((peer for peer in peers if str(peer.get("id") or "") == chosen_id), None)
        copies = []
        if isinstance(chosen_peer, dict):
            for item in chosen_peer.get("snapshots") or []:
                if isinstance(item, dict) and item.get("id"):
                    copies.append(str(item.get("id")))
        if chosen_peer:
            peer_copies.set_text(
                f"Already stored on {chosen_peer.get('name') or chosen_id}: "
                + (", ".join(copies) if copies else "none")
            )
        else:
            peer_copies.set_text("Choose a fleet machine to see copies already stored there.")
        local_selected = selected["origin"] == "local" and bool(selected_id())
        can_send = not busy and local_selected and bool(peer_ids and peer_ids[0])
        send_btn.set_sensitive(can_send)
        send_inc_btn.set_sensitive(can_send)

        if op.get("reboot_required"):
            summary.set_text(str(op.get("summary") or "Restore finished. Reboot to complete."))

    def tick() -> bool:
        if not win.get_visible():
            return False
        if inflight["value"]:
            return True
        inflight["value"] = True
        load(apply_data)
        return True

    def on_create(*_args) -> None:
        create(comment.get_text().strip())
        GLib.timeout_add(400, lambda: (load(apply_data) or False))

    def on_delete(*_args) -> None:
        snap_id = selected_id()
        if snap_id:
            delete(snap_id)
            GLib.timeout_add(400, lambda: (load(apply_data) or False))

    def on_browse(*_args) -> None:
        snap_id = selected_id()
        if not snap_id:
            return
        row = selected_row()
        show_snapshot_browser(
            win,
            snap_id=snap_id,
            snap_label=str(getattr(row, "snap_label", "") or snap_id),
            browse=browse,
            restore_file=restore_file,
        )

    def on_restore(*_args) -> None:
        snap_id = selected_id()
        if not snap_id:
            return
        dialog = Adw.MessageDialog(
            transient_for=win,
            heading="Restore snapshot?",
            body=(
                f"Restore {getattr(selected_row(), 'snap_label', None) or snap_id}? This replaces the root and /home subvolumes "
                "for the next boot, restores /boot and the EFI partition, and "
                "requires a reboot. A safety snapshot of the current system is taken first. "
                "The partition table and firmware boot entries are checked and left unchanged; "
                "snapshot rescue repairs those if the disk no longer matches the saved copy."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("restore", "Restore")
        dialog.set_response_appearance("restore", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def chose(_dlg, response: str) -> None:
            if response == "restore":
                restore(snap_id)
                GLib.timeout_add(400, lambda: (load(apply_data) or False))

        dialog.connect("response", chose)
        dialog.present()

    def on_send(incremental: bool) -> None:
        snap_id = selected_id()
        idx = int(peer_drop.get_selected() or 0)
        peer_id = peer_ids[idx] if 0 <= idx < len(peer_ids) else ""
        if snap_id and peer_id and selected.get("origin") == "local":
            send(snap_id, peer_id, incremental)
            GLib.timeout_add(400, lambda: (load(apply_data) or False))

    def on_save(*_args) -> None:
        kinds = ["hourly", "daily", "weekly"]
        idx = int(schedule.get_selected() or 1)
        peer_idx = int(schedule_peer.get_selected() or 0)
        peer_id = schedule_peer_ids[peer_idx] if 0 <= peer_idx < len(schedule_peer_ids) else ""
        if not send_enabled.get_active():
            peer_id = ""
        modes = ["auto", "full", "incremental"]
        mode_idx = int(send_mode.get_selected() or 0)
        save_config(
            {
                "schedule_enabled": enabled.get_active(),
                "schedule": kinds[idx] if 0 <= idx < len(kinds) else "daily",
                "hour": int(hour.get_value()),
                "keep": int(keep.get_value()),
                "keep_received": int(keep_received.get_value()),
                "space_cap_percent": int(cap.get_value()),
                "send_peer_id": peer_id,
                "send_mode": modes[mode_idx] if 0 <= mode_idx < len(modes) else "auto",
            }
        )
        GLib.timeout_add(400, lambda: (load(apply_data) or False))

    def on_select(origin: str, other: Gtk.ListBox, row) -> None:
        if row is None:
            if selected.get("origin") == origin:
                selected["id"] = None
                selected["origin"] = None
            return
        other.unselect_all()
        selected["id"] = getattr(row, "snap_id", None)
        selected["origin"] = origin

    create_btn.connect("clicked", on_create)
    prune_btn.connect("clicked", lambda *_: (prune(), GLib.timeout_add(400, lambda: (load(apply_data) or False))))
    delete_btn.connect("clicked", on_delete)
    browse_btn.connect("clicked", on_browse)
    restore_btn.connect("clicked", on_restore)
    save_btn.connect("clicked", on_save)
    send_btn.connect("clicked", lambda *_: on_send(False))
    send_inc_btn.connect("clicked", lambda *_: on_send(True))
    local_list.connect("row-selected", lambda _box, row: on_select("local", received_list, row))
    received_list.connect("row-selected", lambda _box, row: on_select("received", local_list, row))
    inflight["value"] = True
    load(apply_data)
    GLib.timeout_add_seconds(1, tick)
    win.present()
    return win


def show_snapshot_browser(
    parent: Gtk.Window | None,
    *,
    snap_id: str,
    snap_label: str = "",
    browse: Callable[[str, str, Callable[[dict[str, Any] | None, str | None], None]], None],
    restore_file: Callable[[str, str, str, bool, Callable[[dict[str, Any] | None, str | None], None]], None],
) -> Adw.Window:
    win = Adw.Window(
        title=f"Browse {snap_label or snap_id}",
        transient_for=parent,
        modal=True,
    )
    win.set_default_size(860, 620)

    header = Adw.HeaderBar()
    up_btn = Gtk.Button(label="Up")
    header.pack_start(up_btn)
    restore_btn = Gtk.Button(label="Restore")
    restore_btn.add_css_class("suggested-action")
    header.pack_start(restore_btn)
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)

    path_label = Gtk.Label(xalign=0, wrap=True)
    path_label.add_css_class("heading")
    path_label.set_margin_start(16)
    path_label.set_margin_end(16)
    path_label.set_margin_top(12)
    path_label.set_text("/")

    status = Gtk.Label(xalign=0, wrap=True)
    status.add_css_class("dim-label")
    status.set_margin_start(16)
    status.set_margin_end(16)
    status.set_margin_top(4)
    status.set_text("Loading…")

    list_box = Gtk.ListBox()
    list_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    scroll.set_child(list_box)
    scroll.set_margin_start(16)
    scroll.set_margin_end(16)
    scroll.set_margin_top(8)
    scroll.set_margin_bottom(12)

    outer.append(path_label)
    outer.append(status)
    outer.append(scroll)
    win.set_content(outer)

    state: dict[str, Any] = {"path": "/", "parent": None, "selected": None}

    def selected_entry() -> dict[str, Any] | None:
        row = list_box.get_selected_row()
        if row is None:
            return None
        entry = getattr(row, "entry", None)
        return entry if isinstance(entry, dict) else None

    def apply_listing(data: dict[str, Any] | None, err: str | None) -> None:
        if err:
            status.set_text(f"Could not browse snapshot: {err}")
            return
        if not isinstance(data, dict):
            return
        state["path"] = str(data.get("path") or "/")
        state["parent"] = data.get("parent")
        path_label.set_text(state["path"])
        up_btn.set_sensitive(bool(state["parent"]))
        while True:
            row = list_box.get_row_at_index(0)
            if row is None:
                break
            list_box.remove(row)
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        for item in entries:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "file")
            extra = ""
            if kind == "symlink" and item.get("target"):
                extra = f" → {item.get('target')}"
            elif kind == "file":
                extra = f"  {_fmt_bytes(item.get('size_bytes'))}"
            label = f"{item.get('name') or ''}{extra}"
            row = Gtk.ListBoxRow()
            row.entry = item  # type: ignore[attr-defined]
            lab = Gtk.Label(label=label, xalign=0, wrap=True)
            lab.set_margin_start(8)
            lab.set_margin_end(8)
            lab.set_margin_top(6)
            lab.set_margin_bottom(6)
            row.set_child(lab)
            list_box.append(row)
        status.set_text(f"{len(entries)} item(s). Open a folder, or select a file or folder to restore.")
        restore_btn.set_sensitive(False)

    def load_path(path: str) -> None:
        status.set_text("Loading…")
        browse(snap_id, path, apply_listing)

    def open_entry(entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        if str(entry.get("kind") or "") == "dir":
            load_path(str(entry.get("path") or "/"))

    def on_row_activated(_box, row) -> None:
        open_entry(getattr(row, "entry", None))

    def on_select(_box, row) -> None:
        entry = getattr(row, "entry", None) if row is not None else None
        state["selected"] = entry
        restorable = bool(isinstance(entry, dict) and entry.get("restorable"))
        restore_btn.set_sensitive(restorable)

    def suggested_dest(path: str) -> str:
        trimmed = path.rstrip("/") or "/"
        parent, _, name = trimmed.rpartition("/")
        renamed = f"{name}.from-{snap_id}"
        return "/" + renamed if parent in {"", "/"} else parent + "/" + renamed

    def confirm_restore(path: str, dest: str, overwrite: bool) -> None:
        def done(data: dict[str, Any] | None, err: str | None) -> None:
            if err and "already exists" in err and not overwrite:
                dialog = Adw.MessageDialog(
                    transient_for=win,
                    heading="Replace existing item?",
                    body=f"{dest} already exists on this system. Replace it with the copy from snapshot {snap_id}?",
                )
                dialog.add_response("cancel", "Cancel")
                dialog.add_response("replace", "Replace")
                dialog.set_response_appearance("replace", Adw.ResponseAppearance.DESTRUCTIVE)
                dialog.set_default_response("cancel")
                dialog.set_close_response("cancel")

                def chose(_dlg, response: str) -> None:
                    if response == "replace":
                        confirm_restore(path, dest, True)

                dialog.connect("response", chose)
                dialog.present()
                return
            if err:
                status.set_text(f"Could not restore: {err}")
                return
            restored = dest
            if isinstance(data, dict):
                restored = str(data.get("dest") or dest)
            status.set_text(f"Restored {restored}")

        restore_file(snap_id, path, dest, overwrite, done)

    def on_restore(*_args) -> None:
        entry = selected_entry()
        if not entry or not entry.get("restorable"):
            return
        path = str(entry.get("path") or "")
        kind = str(entry.get("kind") or "file")
        dialog = Adw.Window(
            title="Restore from snapshot",
            transient_for=win,
            modal=True,
        )
        dialog.set_default_size(560, 240)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(16)
        box.set_margin_end(16)
        box.set_margin_top(16)
        box.set_margin_bottom(16)
        box.append(Gtk.Label(label=f"Restore {kind} {path} from snapshot {snap_id}.", xalign=0, wrap=True))
        dest_entry = Gtk.Entry()
        dest_entry.set_text(path)
        dest_entry.set_hexpand(True)
        box.append(Gtk.Label(label="Restore to", xalign=0))
        box.append(dest_entry)
        rename_btn = Gtk.Button(label="Keep original and restore as a new name")
        box.append(rename_btn)
        actions = Gtk.Box(spacing=8)
        cancel_btn = Gtk.Button(label="Cancel")
        go_btn = Gtk.Button(label="Restore")
        go_btn.add_css_class("suggested-action")
        actions.append(cancel_btn)
        actions.append(go_btn)
        box.append(actions)
        dialog.set_content(box)

        def use_rename(*_a) -> None:
            dest_entry.set_text(suggested_dest(path))

        def do_restore(*_a) -> None:
            dest = dest_entry.get_text().strip() or path
            dialog.close()
            confirm_restore(path, dest, False)

        rename_btn.connect("clicked", use_rename)
        cancel_btn.connect("clicked", lambda *_: dialog.close())
        go_btn.connect("clicked", do_restore)
        dialog.present()

    up_btn.connect("clicked", lambda *_: load_path(str(state.get("parent") or "/")))
    restore_btn.connect("clicked", on_restore)
    list_box.connect("row-activated", on_row_activated)
    list_box.connect("row-selected", on_select)
    restore_btn.set_sensitive(False)
    up_btn.set_sensitive(False)
    load_path("/")
    win.present()
    return win
