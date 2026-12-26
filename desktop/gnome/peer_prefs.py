"""Fleet Group controls for MarvinOS Fleet Controls, Settings, Files, and Chat.

Fleet Group is the only way to add a machine. GPU Use switches stay available in
Settings after a host is a member.
"""

from __future__ import annotations

from typing import Callable

from gi.repository import Gtk


def append_open_fleet_controls(
    form: Gtk.Box,
    *,
    launch: Callable[[], None],
) -> None:
    """Connection launcher: fleet work lives in Fleet Controls."""
    form.append(Gtk.Separator(margin_top=8, margin_bottom=4))
    heading = Gtk.Label(label="Fleet Group", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    hint = Gtk.Label(
        label="Start, join, invite, and manage fleet machines in Fleet Controls.",
        xalign=0,
        wrap=True,
    )
    hint.add_css_class("dim-label")
    form.append(hint)
    open_btn = Gtk.Button(label="Open Fleet Controls")
    open_btn.set_halign(Gtk.Align.START)
    open_btn.connect("clicked", lambda *_: launch())
    form.append(open_btn)


def append_fleet_use_prefs(
    form: Gtk.Box,
    *,
    client,
    run_bg: Callable,
    notify: Callable[[str], None],
) -> None:
    """Preference-only GPU link switches for MarvinOS Settings."""
    heading = Gtk.Label(label="GPUs this host can use", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    hint = Gtk.Label(
        label="Turn a fleet host on or off. Start, join, invite, and remove stay in Fleet Controls.",
        xalign=0,
        wrap=True,
    )
    hint.add_css_class("dim-label")
    form.append(hint)
    links_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    form.append(links_box)
    status = Gtk.Label(label="Loading fleet hosts…", xalign=0, wrap=True)
    status.add_css_class("caption")
    status.add_css_class("dim-label")
    form.append(status)
    busy = {"value": False}

    def _clear() -> None:
        child = links_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            links_box.remove(child)
            child = nxt

    def _set_use(target: str, on: bool) -> None:
        if busy["value"]:
            return

        def done(data, err) -> bool:
            if err:
                notify(f"Could not change GPU use: {err}")
            else:
                notify(f"{'Using' if on else 'Not using'} GPUs of {target} · services restarting")
            _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST",
                "/file-api/ops/peer/link/use",
                json_body={"target": target, "use_gpu": on},
                timeout=15,
            ),
            done,
        )

    def _refresh(*_a) -> None:
        def done(data, err) -> bool:
            busy["value"] = True
            try:
                _clear()
                if err or not isinstance(data, dict):
                    status.set_text(f"Could not read fleet links: {err or 'no data'}")
                    return False
                links = [x for x in (data.get("links") or []) if isinstance(x, dict)]
                if not links:
                    status.set_text("This host is not using another fleet machine's GPUs.")
                    return False
                status.set_text(f"{len(links)} fleet host(s)")
                for link in links:
                    target = str(link.get("peer_id") or link.get("name") or link.get("url") or "")
                    row = Gtk.Box(spacing=8)
                    use_chk = Gtk.CheckButton(label="Use")
                    use_chk.set_active(bool(link.get("use_gpu", True)) and bool(link.get("enabled", True)))
                    use_chk.connect("toggled", lambda b, t=target: _set_use(t, b.get_active()))
                    name = str(link.get("name") or link.get("url") or target)
                    info = Gtk.Label(label=name, xalign=0, hexpand=True, wrap=True)
                    info.add_css_class("caption")
                    row.append(use_chk)
                    row.append(info)
                    links_box.append(row)
            finally:
                busy["value"] = False
            return False

        run_bg(lambda: client.request("GET", "/file-api/ops/peer/status", timeout=15), done)

    _refresh()


def append_peer_sharing_prefs(
    form: Gtk.Box,
    *,
    client,
    run_bg: Callable,
    notify: Callable[[str], None],
    copy_text: Callable[[str], None],
) -> None:
    """Simple Fleet Group console: start, join, members, invite, remove."""
    heading_row = Gtk.Box(spacing=8)
    title = Gtk.Label(label="Fleet Group", xalign=0, hexpand=True)
    title.add_css_class("heading")
    refresh_btn = Gtk.Button(label="Refresh")
    heading_row.append(title)
    heading_row.append(refresh_btn)
    form.append(heading_row)

    status_lbl = Gtk.Label(label="Checking fleet status…", xalign=0, wrap=True)
    status_lbl.add_css_class("caption")
    status_lbl.add_css_class("dim-label")
    form.append(status_lbl)

    start_btn = Gtk.Button(label="Start a fleet")
    start_btn.add_css_class("suggested-action")
    start_btn.set_halign(Gtk.Align.START)
    start_btn.set_visible(False)
    form.append(start_btn)

    join_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    join_box.set_visible(False)
    join_title = Gtk.Label(label="Join a fleet", xalign=0)
    join_title.add_css_class("caption")
    join_box.append(join_title)
    join_row = Gtk.Box(spacing=6)
    join_host = Gtk.Entry()
    join_host.set_placeholder_text("Other machine name or address")
    join_host.set_hexpand(True)
    join_code = Gtk.Entry()
    join_code.set_placeholder_text("Invite code")
    join_code.set_width_chars(16)
    join_btn = Gtk.Button(label="Join")
    join_btn.add_css_class("suggested-action")
    join_row.append(join_host)
    join_row.append(join_code)
    join_row.append(join_btn)
    join_box.append(join_row)
    form.append(join_box)

    members_title = Gtk.Label(label="This fleet", xalign=0)
    members_title.add_css_class("caption")
    members_title.set_visible(False)
    form.append(members_title)
    members_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    form.append(members_box)

    invite_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    invite_box.set_visible(False)
    invite_title = Gtk.Label(label="Invite a machine", xalign=0)
    invite_title.add_css_class("caption")
    invite_box.append(invite_title)
    invite_row = Gtk.Box(spacing=6)
    invite_name = Gtk.Entry()
    invite_name.set_placeholder_text("Name (optional)")
    invite_name.set_hexpand(True)
    invite_btn = Gtk.Button(label="Invite")
    invite_row.append(invite_name)
    invite_row.append(invite_btn)
    invite_box.append(invite_row)
    code_row = Gtk.Box(spacing=6)
    code_row.set_visible(False)
    code_lbl = Gtk.Label(xalign=0, hexpand=True, selectable=True, wrap=True)
    code_lbl.add_css_class("caption")
    copy_btn = Gtk.Button(label="Copy code")
    code_row.append(code_lbl)
    code_row.append(copy_btn)
    invite_box.append(code_row)
    form.append(invite_box)
    last_code = {"value": ""}
    copy_btn.connect("clicked", lambda *_: copy_text(last_code["value"]))

    advanced = Gtk.Expander(label="Advanced")
    adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    adv_box.set_margin_top(6)
    fp_lbl = Gtk.Label(label="Fingerprint appears after Join looks up the other machine.", xalign=0, wrap=True)
    fp_lbl.add_css_class("caption")
    fp_lbl.add_css_class("dim-label")
    adv_box.append(fp_lbl)
    tofu = Gtk.CheckButton(label="Trust first use (unsafe)")
    tofu.add_css_class("caption")
    adv_box.append(tofu)
    sync_btn = Gtk.Button(label="Sync roster")
    sync_btn.set_halign(Gtk.Align.START)
    sync_btn.set_visible(False)
    adv_box.append(sync_btn)
    sealed_lbl = Gtk.Label(xalign=0, wrap=True)
    sealed_lbl.add_css_class("caption")
    sealed_lbl.add_css_class("dim-label")
    adv_box.append(sealed_lbl)
    advanced.set_child(adv_box)
    form.append(advanced)

    preview_fp = {"value": ""}
    link_state = {"busy": False}

    def _clear_members() -> None:
        child = members_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            members_box.remove(child)
            child = nxt

    def _parent_window() -> Gtk.Window | None:
        widget: Gtk.Widget | None = form
        while widget is not None:
            if isinstance(widget, Gtk.Window):
                return widget
            widget = widget.get_parent()
        return None

    def _set_use(target: str, on: bool) -> None:
        if link_state["busy"]:
            return

        def done(data, err) -> bool:
            if err:
                notify(f"Could not change GPU use: {err}")
            else:
                notify(f"{'Using' if on else 'Not using'} GPUs of {target} · services restarting")
            _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST",
                "/file-api/ops/peer/link/use",
                json_body={"target": target, "use_gpu": on},
                timeout=15,
            ),
            done,
        )

    def _refresh(*_a) -> None:
        refresh_btn.set_sensitive(False)

        def done(data, err) -> bool:
            refresh_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                status_lbl.set_text(f"Fleet status unavailable: {err or 'no data'}")
                return False
            mode = str(data.get("mode") or "full")
            fg = data.get("fleet") if isinstance(data.get("fleet"), dict) else {}
            in_group = bool(fg.get("initialized"))
            can_invite = in_group and bool(fg.get("has_ca_key"))
            start_btn.set_visible(mode != "thin" and not in_group)
            join_box.set_visible(not in_group)
            members_title.set_visible(in_group)
            invite_box.set_visible(in_group)
            sync_btn.set_visible(in_group)
            if in_group:
                status_lbl.set_text(
                    f"{fg.get('name') or 'This host'} · {fg.get('role') or mode} · "
                    f"Fleet Group {fg.get('fleet_id')}"
                )
            elif mode == "thin":
                status_lbl.set_text("Join a fleet with an invite code from a thick host.")
            else:
                status_lbl.set_text("Start a fleet on this host, or join an existing fleet.")
            if in_group and not can_invite:
                sealed_lbl.set_text("Unlock the fleet root to invite or remove a machine.")
            else:
                sealed_lbl.set_text("")

            links_by_id = {}
            for link in data.get("links") or []:
                if isinstance(link, dict):
                    links_by_id[str(link.get("peer_id") or "")] = link
                    links_by_id[str(link.get("name") or "")] = link

            _clear_members()
            if in_group:
                for member in fg.get("members") or []:
                    if not isinstance(member, dict):
                        continue
                    st = str(member.get("status") or "active")
                    bits = [
                        str(member.get("name") or member.get("node_id") or "host"),
                        str(member.get("role") or "thin"),
                    ]
                    if member.get("is_self"):
                        bits.append("this host")
                    bits.append("online" if st == "active" else st)
                    row = Gtk.Box(spacing=8)
                    lbl = Gtk.Label(label=" · ".join(bits), xalign=0, hexpand=True, wrap=True)
                    lbl.add_css_class("caption")
                    if st != "active":
                        lbl.add_css_class("dim-label")
                    row.append(lbl)
                    if (
                        str(member.get("role") or "") == "thick"
                        and not member.get("is_self")
                        and st == "active"
                    ):
                        link = links_by_id.get(str(member.get("node_id") or "")) or links_by_id.get(
                            str(member.get("name") or "")
                        )
                        target = str(
                            (link or {}).get("peer_id")
                            or member.get("node_id")
                            or member.get("name")
                            or ""
                        )
                        use_chk = Gtk.CheckButton(label="Use GPUs")
                        on = True
                        if isinstance(link, dict):
                            on = bool(link.get("use_gpu", True)) and bool(link.get("enabled", True))
                        use_chk.set_active(on)
                        use_chk.connect("toggled", lambda b, t=target: _set_use(t, b.get_active()))
                        row.append(use_chk)
                    if can_invite and st == "active" and not member.get("is_self"):
                        remove_btn = Gtk.Button(label="Remove")
                        tid = str(member.get("node_id") or member.get("name") or "")
                        remove_btn.connect("clicked", lambda _b, t=tid: _revoke(t))
                        row.append(remove_btn)
                    members_box.append(row)
            return False

        run_bg(lambda: client.request("GET", "/file-api/ops/peer/status", timeout=15), done)

    def _start(*_a) -> None:
        start_btn.set_sensitive(False)

        def done(data, err) -> bool:
            start_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Could not start a fleet: {err or 'no data'}")
                return False
            notify("Fleet started · services restarting")
            _refresh()
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/init", json_body={}, timeout=20),
            done,
        )

    def _invite(*_a) -> None:
        invite_btn.set_sensitive(False)
        payload = {"name": invite_name.get_text().strip(), "ttl": 600}

        def done(data, err) -> bool:
            invite_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                detail = err or "no data"
                if "sealed" in str(detail).lower() or "unlock" in str(detail).lower():
                    notify("Unlock the fleet root to invite")
                else:
                    notify(f"Invite failed: {detail}")
                return False
            code = str(data.get("code") or "")
            last_code["value"] = code
            code_lbl.set_text(f"Invite code (10 min): {code}")
            code_row.set_visible(True)
            notify(f"Invite code {code}")
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/invite", json_body=payload, timeout=15),
            done,
        )

    def _do_join(provider: str, code: str, fingerprint: str) -> None:
        join_btn.set_sensitive(False)
        payload = {
            "provider": provider,
            "code": code,
            "fingerprint": fingerprint,
            "trust_first_use": bool(tofu.get_active()),
        }

        def done(data, err) -> bool:
            join_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Join failed: {err or 'no data'}")
                return False
            notify(f"Joined Fleet Group {data.get('fleet_id')} ({data.get('role')}) · services restarting")
            join_code.set_text("")
            _refresh()
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/join", json_body=payload, timeout=30),
            done,
        )

    def _join(*_a) -> None:
        provider = join_host.get_text().strip()
        code = join_code.get_text().strip()
        if not provider or not code:
            notify("Enter the other machine and the invite code")
            return
        join_btn.set_sensitive(False)

        def preview_done(data, err) -> bool:
            join_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Could not reach {provider}: {err or 'no data'}")
                return False
            hostname = str(data.get("hostname") or data.get("fqdn") or provider)
            fingerprint = str(data.get("cert_sha256") or "")
            preview_fp["value"] = fingerprint
            fp_lbl.set_text(f"Fingerprint for {hostname}: {fingerprint or 'unavailable'}")
            parent = _parent_window()
            dialog = Gtk.AlertDialog()
            dialog.set_message(f"Join {hostname}?")
            dialog.set_detail(
                "This enrolls this machine in that Fleet Group."
                + (f"\nCertificate: {fingerprint}" if fingerprint else "")
            )
            dialog.set_buttons(["Cancel", "Join"])
            dialog.set_cancel_button(0)
            dialog.set_default_button(1)

            def chosen(dlg, result) -> None:
                try:
                    idx = dlg.choose_finish(result)
                except Exception:
                    return
                if idx == 1:
                    _do_join(provider, code, fingerprint)

            dialog.choose(parent, None, chosen)
            return False

        run_bg(
            lambda: client.request(
                "POST",
                "/file-api/ops/fleet/join/preview",
                json_body={"provider": provider},
                timeout=15,
            ),
            preview_done,
        )

    def _sync(*_a) -> None:
        def done(data, err) -> bool:
            if err:
                notify(f"Roster sync failed: {err}")
            else:
                notify(f"Roster v{(data or {}).get('version', '?')} synced")
                _refresh()
            return False

        run_bg(lambda: client.request("POST", "/file-api/ops/fleet/sync", timeout=15), done)

    def _revoke(target: str) -> None:
        def done(data, err) -> bool:
            if err:
                detail = err or "no data"
                if "sealed" in str(detail).lower() or "unlock" in str(detail).lower():
                    notify("Unlock the fleet root to invite")
                else:
                    notify(f"Remove failed: {detail}")
            else:
                notify(f"Removed {target}")
                _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST", "/file-api/ops/fleet/revoke", json_body={"target": target}, timeout=15
            ),
            done,
        )

    refresh_btn.connect("clicked", _refresh)
    start_btn.connect("clicked", _start)
    invite_btn.connect("clicked", _invite)
    join_btn.connect("clicked", _join)
    sync_btn.connect("clicked", _sync)
    _refresh()
