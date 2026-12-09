"""Fleet controls (peer-to-peer GPU & Qdrant sharing) for MarvinOS Files and Chat preferences.

A host can link to any number of other hosts and use all of their GPUs; every link has
its own token and can be switched off or forgotten independently.
"""

from __future__ import annotations

from typing import Callable

from gi.repository import Gtk


def append_peer_sharing_prefs(
    form: Gtk.Box,
    *,
    client,
    run_bg: Callable,
    notify: Callable[[str], None],
    copy_text: Callable[[str], None],
) -> None:
    """Append Peer-to-peer sharing (allow/join/list/revoke) widgets to Preferences."""
    form.append(Gtk.Separator(margin_top=8, margin_bottom=4))
    heading_row = Gtk.Box(spacing=8)
    title = Gtk.Label(label="Fleet: peer-to-peer GPU & Qdrant sharing", xalign=0, hexpand=True)
    title.add_css_class("heading")
    refresh_btn = Gtk.Button(label="Refresh")
    heading_row.append(title)
    heading_row.append(refresh_btn)
    form.append(heading_row)

    status_lbl = Gtk.Label(label="Checking fleet status…", xalign=0, wrap=True)
    status_lbl.add_css_class("caption")
    status_lbl.add_css_class("dim-label")
    form.append(status_lbl)

    # --- Fleet Group (Peer-to-peer Cluster: CA + Signed Roster + SQL/RAG Sync) ---
    fg_header = Gtk.Box(spacing=6)
    fg_header.set_margin_top(4)
    fg_title = Gtk.Label(label="Fleet Group (shared GPUs, RAG & replicated SQL across thick hosts)", xalign=0, hexpand=True)
    fg_title.add_css_class("caption")
    fg_init_btn = Gtk.Button(label="Initialize group")
    fg_init_btn.set_visible(False)
    fg_sync_btn = Gtk.Button(label="Sync roster")
    fg_sync_btn.set_visible(False)
    fg_header.append(fg_title)
    fg_header.append(fg_init_btn)
    fg_header.append(fg_sync_btn)
    form.append(fg_header)

    fg_status_lbl = Gtk.Label(label="Fleet Group: checking…", xalign=0, wrap=True)
    fg_status_lbl.add_css_class("caption")
    fg_status_lbl.add_css_class("dim-label")
    form.append(fg_status_lbl)

    fg_inv_row = Gtk.Box(spacing=6)
    fg_inv_row.set_visible(False)
    fg_inv_name = Gtk.Entry()
    fg_inv_name.set_placeholder_text("Joining host name (e.g. omen)")
    fg_inv_name.set_hexpand(True)
    fg_inv_role = Gtk.DropDown.new_from_strings(["Thin client", "Thick provider"])
    fg_inv_role.set_selected(0)
    fg_inv_host = Gtk.Entry()
    fg_inv_host.set_placeholder_text("My host/IP (optional)")
    fg_inv_host.set_width_chars(18)
    fg_inv_btn = Gtk.Button(label="Invite to group")
    fg_inv_row.append(fg_inv_name)
    fg_inv_row.append(fg_inv_role)
    fg_inv_row.append(fg_inv_host)
    fg_inv_row.append(fg_inv_btn)
    form.append(fg_inv_row)

    fg_join_row = Gtk.Box(spacing=6)
    fg_join_prov = Gtk.Entry()
    fg_join_prov.set_placeholder_text("Any thick host (e.g. 192.168.1.10)")
    fg_join_prov.set_hexpand(True)
    fg_join_code = Gtk.Entry()
    fg_join_code.set_placeholder_text("Group invite code")
    fg_join_code.set_width_chars(16)
    fg_join_my_url = Gtk.Entry()
    fg_join_my_url.set_placeholder_text("My thick URL (if thick)")
    fg_join_my_url.set_width_chars(20)
    fg_join_btn = Gtk.Button(label="Join group")
    fg_join_btn.add_css_class("suggested-action")
    fg_join_row.append(fg_join_prov)
    fg_join_row.append(fg_join_code)
    fg_join_row.append(fg_join_my_url)
    fg_join_row.append(fg_join_btn)
    form.append(fg_join_row)

    fg_join_fp_row = Gtk.Box(spacing=6)
    fg_join_fp = Gtk.Entry()
    fg_join_fp.set_placeholder_text("Host cert SHA-256 fingerprint (from invite)")
    fg_join_fp.set_hexpand(True)
    fg_join_tofu = Gtk.CheckButton(label="Trust first use (unsafe)")
    fg_join_tofu.add_css_class("caption")
    fg_join_fp_row.append(fg_join_fp)
    fg_join_fp_row.append(fg_join_tofu)
    form.append(fg_join_fp_row)

    fg_members_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    form.append(fg_members_box)

    form.append(Gtk.Separator(margin_top=6, margin_bottom=4))

    # --- Share this machine (Provider) ---
    allow_title = Gtk.Label(label="Let another host use this host's GPUs (generate a pairing code)", xalign=0)
    allow_title.add_css_class("caption")
    form.append(allow_title)

    allow_row = Gtk.Box(spacing=6)
    client_name_entry = Gtk.Entry()
    client_name_entry.set_placeholder_text("Client name (e.g. kitchen-pc)")
    client_name_entry.set_hexpand(True)
    host_override_entry = Gtk.Entry()
    host_override_entry.set_placeholder_text("Hostname / DNS (optional)")
    host_override_entry.set_hexpand(True)
    allow_btn = Gtk.Button(label="Generate code")
    allow_row.append(client_name_entry)
    allow_row.append(host_override_entry)
    allow_row.append(allow_btn)
    form.append(allow_row)

    code_box = Gtk.Box(spacing=6)
    code_box.set_visible(False)
    code_lbl = Gtk.Label(xalign=0, hexpand=True, selectable=True, wrap=True)
    code_lbl.add_css_class("caption")
    copy_cmd_btn = Gtk.Button(label="Copy command")
    code_box.append(code_lbl)
    code_box.append(copy_cmd_btn)
    form.append(code_box)
    last_cmd = {"value": ""}

    copy_cmd_btn.connect("clicked", lambda *_: copy_text(last_cmd["value"]))

    peers_title = Gtk.Label(label="Paired clients", xalign=0)
    peers_title.add_css_class("caption")
    peers_title.add_css_class("dim-label")
    form.append(peers_title)

    peers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    form.append(peers_box)

    # --- Join a Provider (Client) ---
    join_title = Gtk.Label(label="Use another host's GPUs (enter its pairing code)", xalign=0)
    join_title.add_css_class("caption")
    join_title.set_margin_top(6)
    form.append(join_title)

    join_row = Gtk.Box(spacing=6)
    provider_entry = Gtk.Entry()
    provider_entry.set_placeholder_text("Provider host (e.g. provider.example.lan)")
    provider_entry.set_hexpand(True)
    code_entry = Gtk.Entry()
    code_entry.set_placeholder_text("Pairing code (MVO-XXXX-XXXX)")
    code_entry.set_width_chars(18)
    join_btn = Gtk.Button(label="Join")
    join_btn.add_css_class("suggested-action")
    join_row.append(provider_entry)
    join_row.append(code_entry)
    join_row.append(join_btn)
    form.append(join_row)

    join_fp_row = Gtk.Box(spacing=6)
    fingerprint_entry = Gtk.Entry()
    fingerprint_entry.set_placeholder_text("Provider cert SHA-256 fingerprint (from pairing code)")
    fingerprint_entry.set_hexpand(True)
    trust_first_chk = Gtk.CheckButton(label="Trust first use (unsafe)")
    trust_first_chk.add_css_class("caption")
    join_fp_row.append(fingerprint_entry)
    join_fp_row.append(trust_first_chk)
    form.append(join_fp_row)

    gpu_only_chk = Gtk.CheckButton(
        label="Add GPUs only (keep the current primary provider for Qdrant, Whisper and TTS)"
    )
    gpu_only_chk.add_css_class("caption")
    gpu_only_chk.set_visible(False)  # shown on thin clients, which have a primary provider
    form.append(gpu_only_chk)

    # --- Hosts whose GPUs this machine uses (outgoing links) ---
    links_title = Gtk.Label(label="GPUs this host can use (linked hosts)", xalign=0)
    links_title.add_css_class("caption")
    links_title.set_margin_top(6)
    form.append(links_title)
    links_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    form.append(links_box)
    link_state = {"busy": False}

    def _clear_peers() -> None:
        child = peers_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            peers_box.remove(child)
            child = nxt

    def _clear_links() -> None:
        child = links_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            links_box.remove(child)
            child = nxt

    def _clear_fg_members() -> None:
        child = fg_members_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            fg_members_box.remove(child)
            child = nxt

    def _link_summary(link: dict) -> str:
        if not link.get("reachable"):
            return f"unreachable ({link.get('error') or 'no answer'})"
        gpus = link.get("gpus") or []
        names = ", ".join(str(g.get("name") or "GPU") for g in gpus) or "no GPU reported"
        free = link.get("slots_free") or {}
        slots = " · free slots " + ", ".join(f"{k} {v}" for k, v in free.items()) if free else ""
        return f"online · {names}{slots}"

    def _render_links(links: list) -> None:
        _clear_links()
        if not links:
            empty = Gtk.Label(
                label="Not linked to any other host: only this host's own GPUs are used.",
                xalign=0,
            )
            empty.add_css_class("caption")
            empty.add_css_class("dim-label")
            links_box.append(empty)
            return
        for link in links:
            row = Gtk.Box(spacing=8)
            target = str(link.get("peer_id") or link.get("name") or link.get("url") or "")
            use_chk = Gtk.CheckButton(label="Use")
            use_chk.set_active(bool(link.get("use_gpu", True)) and bool(link.get("enabled", True)))
            use_chk.connect("toggled", lambda b, t=target: _set_use(t, b.get_active()))
            fleet_tag = " · fleet" if link.get("fleet") else (" · legacy" if link.get("legacy") else "")
            info = Gtk.Label(
                label=(
                    f"{link.get('name') or link.get('url')}  ({link.get('url')})"
                    f"{fleet_tag}\n{_link_summary(link)}"
                ),
                xalign=0,
                hexpand=True,
                wrap=True,
            )
            info.add_css_class("caption")
            if not link.get("reachable"):
                info.add_css_class("dim-label")
            unlink_btn = Gtk.Button(label="Unlink")
            unlink_btn.set_tooltip_text(
                "Stop using this host's GPUs. Fleet members stay in the group until Revoke."
                if link.get("fleet")
                else "Forget this GPU link."
            )
            unlink_btn.connect("clicked", lambda _b, t=target: _unlink(t))
            row.append(use_chk)
            row.append(info)
            row.append(unlink_btn)
            links_box.append(row)

    def _set_use(target: str, on: bool) -> None:
        if link_state["busy"]:
            return

        def done(data, err) -> bool:
            if err:
                notify(f"Could not change link: {err}")
            else:
                notify(f"{'Using' if on else 'Not using'} GPUs of {target} · services restarting")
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

    def _unlink(target: str) -> None:
        def done(data, err) -> bool:
            if err:
                notify(f"Unlink failed: {err}")
            else:
                note = ""
                if isinstance(data, dict) and data.get("note"):
                    note = f" · {data['note']}"
                name = (data or {}).get("name") if isinstance(data, dict) else None
                notify(f"Unlinked {name or target}{note} · services restarting")
                _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST", "/file-api/ops/peer/unlink", json_body={"target": target}, timeout=15
            ),
            done,
        )

    def _refresh(*_a) -> None:
        refresh_btn.set_sensitive(False)

        def done(data, err) -> bool:
            refresh_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                status_lbl.set_text(f"Peer status unavailable: {err or 'no data'}")
                return False
            mode = data.get("mode") or "full"
            gw = "active" if data.get("gateway_active") else str(data.get("gateway_state") or "inactive")
            prov = data.get("paired_provider") or "none"
            col = data.get("paired_collection") or ""
            prov_str = f"{prov} ({col})" if col else prov
            fair_bits = []
            fs = data.get("fair_share") if isinstance(data.get("fair_share"), dict) else None
            roles = (fs or {}).get("fair_share", {}).get("roles") if fs else None
            if not roles and isinstance(fs, dict):
                roles = (fs.get("fair_share") or {}).get("roles") or fs.get("roles")
            if isinstance(roles, dict) and roles:
                for role_name in ("vision", "rag", "text"):
                    info = roles.get(role_name) or {}
                    if not info:
                        continue
                    fair_bits.append(
                        f"{role_name} {info.get('slots_used', 0)}/{info.get('slots_total', 0)}"
                    )
            fair_str = (" · Fair-share: " + ", ".join(fair_bits)) if fair_bits else ""
            status_lbl.set_text(
                f"Mode: {mode} · Peer gateway: {gw} · Primary provider: {prov_str}{fair_str}"
            )
            if not host_override_entry.get_text().strip():
                fqdn = str(data.get("fqdn") or data.get("hostname") or "").strip()
                if fqdn:
                    host_override_entry.set_placeholder_text(f"Host (default: {fqdn})")

            link_state["busy"] = True
            try:
                _render_links(list(data.get("links") or []))
            finally:
                link_state["busy"] = False
            gpu_only_chk.set_visible(mode == "thin")

            # --- Render Fleet Group state ---
            fg = data.get("fleet") if isinstance(data.get("fleet"), dict) else {}
            fg_init = bool(fg.get("initialized"))
            fg_ca = bool(fg.get("has_ca_key"))
            sync_st = str(fg.get("sync_service_state") or "inactive")
            fg_init_btn.set_visible(mode != "thin" and not fg_init)
            fg_sync_btn.set_visible(fg_init)
            fg_inv_row.set_visible(fg_init and fg_ca)
            fg_join_my_url.set_visible(mode != "thin")
            if fg_init:
                fg_status_lbl.set_text(
                    f"Group {fg.get('fleet_id')} · role={fg.get('role')} · roster v{fg.get('roster_version')} "
                    f"· fleet-sync: {sync_st} · local replicas: {fg.get('replica_count', 0)}"
                )
            else:
                fg_status_lbl.set_text(
                    f"Not in a Fleet Group yet (fleet-sync: {sync_st}). "
                    + ("Click 'Initialize group' or join an existing group." if mode != "thin" else "Enter an invite code from any thick host to join.")
                )
            _clear_fg_members()
            for m in fg.get("members") or []:
                mrow = Gtk.Box(spacing=8)
                st = str(m.get("status") or "active")
                bits = [f"{m.get('name') or m.get('node_id')} ({m.get('role')})"]
                if m.get("is_self"):
                    bits.append("this host")
                bits.append(st)
                if m.get("sql_rows") is not None:
                    bits.append(f"SQL {m['sql_rows']} rows")
                if m.get("rag_seq") is not None:
                    bits.append(f"RAG seq {m['rag_seq']}")
                mlbl = Gtk.Label(label=" · ".join(bits), xalign=0, hexpand=True, wrap=True)
                mlbl.add_css_class("caption")
                if st != "active":
                    mlbl.add_css_class("dim-label")
                mrow.append(mlbl)
                if fg_ca and st == "active" and not m.get("is_self"):
                    rbtn = Gtk.Button(label="Revoke")
                    tid = str(m.get("node_id") or m.get("name") or "")
                    rbtn.connect("clicked", lambda _b, t=tid: _fg_revoke(t))
                    mrow.append(rbtn)
                fg_members_box.append(mrow)

            _clear_peers()
            peers = list(data.get("peers") or [])
            if not peers:
                empty = Gtk.Label(label="No paired clients yet.", xalign=0)
                empty.add_css_class("caption")
                empty.add_css_class("dim-label")
                peers_box.append(empty)
            else:
                for p in peers:
                    row = Gtk.Box(spacing=8)
                    revoked = bool(p.get("revoked"))
                    st = "REVOKED" if revoked else "active"
                    lbl = Gtk.Label(
                        label=f"{p.get('name') or p.get('peer_id')} · {st} · {p.get('collection') or ''}",
                        xalign=0,
                        hexpand=True,
                    )
                    lbl.add_css_class("caption")
                    if revoked:
                        lbl.add_css_class("dim-label")
                    row.append(lbl)
                    if not revoked:
                        rev_btn = Gtk.Button(label="Revoke")
                        pid = str(p.get("peer_id") or p.get("name") or "")
                        rev_btn.connect("clicked", lambda _b, t=pid: _revoke(t))
                        row.append(rev_btn)
                    peers_box.append(row)
            return False

        run_bg(
            lambda: client.request("GET", "/file-api/ops/peer/status", timeout=15),
            done,
        )

    def _allow(*_a) -> None:
        allow_btn.set_sensitive(False)
        payload = {
            "name": client_name_entry.get_text().strip(),
            "host": host_override_entry.get_text().strip(),
            "ttl": 600,
        }

        def done(data, err) -> bool:
            allow_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Generate pairing code failed: {err or 'no data'}")
                return False
            code = str(data.get("code") or "")
            cmd = str(data.get("join_command") or "")
            last_cmd["value"] = cmd
            code_lbl.set_text(f"Code (10 min): {code}\n{cmd}")
            code_box.set_visible(True)
            notify(f"Pairing code {code} generated")
            return False

        run_bg(
            lambda: client.request(
                "POST", "/file-api/ops/peer/allow", json_body=payload, timeout=15
            ),
            done,
        )

    def _join(*_a) -> None:
        prov = provider_entry.get_text().strip()
        code = code_entry.get_text().strip()
        if not prov or not code:
            notify("Enter both Provider host and pairing code")
            return
        join_btn.set_sensitive(False)

        def done(data, err) -> bool:
            join_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Join failed: {err or 'no data'}")
                return False
            notify(
                f"Linked to {data.get('provider_hostname') or prov} "
                f"({'primary provider' if data.get('primary') else 'GPU link'}) · services restarting"
            )
            code_entry.set_text("")
            _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST",
                "/file-api/ops/peer/join",
                json_body={
                    "provider": prov,
                    "code": code,
                    "gpu_only": bool(gpu_only_chk.get_active()),
                    "fingerprint": fingerprint_entry.get_text().strip(),
                    "trust_first_use": bool(trust_first_chk.get_active()),
                },
                timeout=30,
            ),
            done,
        )

    def _revoke(target: str) -> None:
        def done(data, err) -> bool:
            if err:
                notify(f"Revoke failed: {err}")
            else:
                notify(f"Revoked peer {target}")
                _refresh()
            return False

        run_bg(
            lambda: client.request(
                "POST",
                "/file-api/ops/peer/revoke",
                json_body={"target": target},
                timeout=15,
            ),
            done,
        )

    def _fg_init(*_a) -> None:
        fg_init_btn.set_sensitive(False)
        payload = {"host": host_override_entry.get_text().strip()}

        def done(data, err) -> bool:
            fg_init_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Fleet init failed: {err or 'no data'}")
                return False
            notify("Fleet Group initialized · services restarting")
            _refresh()
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/init", json_body=payload, timeout=20),
            done,
        )

    def _fg_sync(*_a) -> None:
        def done(data, err) -> bool:
            if err:
                notify(f"Roster sync failed: {err}")
            else:
                notify(f"Roster v{(data or {}).get('version', '?')} synced")
                _refresh()
            return False

        run_bg(lambda: client.request("POST", "/file-api/ops/fleet/sync", timeout=15), done)

    def _fg_invite(*_a) -> None:
        fg_inv_btn.set_sensitive(False)
        role = "thick" if fg_inv_role.get_selected() == 1 else "thin"
        payload = {
            "name": fg_inv_name.get_text().strip(),
            "role": role,
            "host": fg_inv_host.get_text().strip(),
            "ttl": 600,
        }

        def done(data, err) -> bool:
            fg_inv_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Group invite failed: {err or 'no data'}")
                return False
            code = str(data.get("code") or "")
            cmd = str(data.get("command") or "")
            last_cmd["value"] = cmd
            code_lbl.set_text(f"Fleet Group invite ({role}, 10 min): {code}\n{cmd}")
            code_box.set_visible(True)
            notify(f"Fleet Group invite code {code} generated")
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/invite", json_body=payload, timeout=15),
            done,
        )

    def _fg_join(*_a) -> None:
        prov = fg_join_prov.get_text().strip()
        code = fg_join_code.get_text().strip()
        if not prov or not code:
            notify("Enter any thick host and the Fleet Group invite code")
            return
        fg_join_btn.set_sensitive(False)
        payload = {
            "provider": prov,
            "code": code,
            "url": fg_join_my_url.get_text().strip(),
            "fingerprint": fg_join_fp.get_text().strip(),
            "trust_first_use": bool(fg_join_tofu.get_active()),
        }

        def done(data, err) -> bool:
            fg_join_btn.set_sensitive(True)
            if err or not isinstance(data, dict):
                notify(f"Fleet Group join failed: {err or 'no data'}")
                return False
            notify(f"Joined Fleet Group {data.get('fleet_id')} ({data.get('role')}) · services restarting")
            fg_join_code.set_text("")
            _refresh()
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/join", json_body=payload, timeout=30),
            done,
        )

    def _fg_revoke(target: str) -> None:
        def done(data, err) -> bool:
            if err:
                notify(f"Fleet revoke failed: {err}")
            else:
                notify(f"Revoked {target} across the Fleet Group")
                _refresh()
            return False

        run_bg(
            lambda: client.request("POST", "/file-api/ops/fleet/revoke", json_body={"target": target}, timeout=15),
            done,
        )

    refresh_btn.connect("clicked", _refresh)
    allow_btn.connect("clicked", _allow)
    join_btn.connect("clicked", _join)
    fg_init_btn.connect("clicked", _fg_init)
    fg_sync_btn.connect("clicked", _fg_sync)
    fg_inv_btn.connect("clicked", _fg_invite)
    fg_join_btn.connect("clicked", _fg_join)
    _refresh()
