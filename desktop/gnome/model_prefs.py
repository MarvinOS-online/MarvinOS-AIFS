"""Manage standard Ollama models and DeepThink models."""

from __future__ import annotations

from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk


def _size_label(size: object) -> str:
    try:
        value = int(size or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    gib = value / (1024 ** 3)
    if gib >= 1:
        return f"{gib:.1f} GiB"
    return f"{value / (1024 ** 2):.0f} MiB"


def append_model_prefs(
    form: Gtk.Box,
    *,
    parent: Gtk.Window,
    client,
    run_bg: Callable,
    notify: Callable[[str], None],
) -> None:
    heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    title = Gtk.Label(label="Standard models", xalign=0)
    title.add_css_class("heading")
    title.set_hexpand(True)
    heading.append(title)
    explore_btn = Gtk.Button(label="Explore models")
    explore_btn.set_tooltip_text("Query the model library and install a model from the list")
    heading.append(explore_btn)
    form.append(heading)
    note = Gtk.Label(
        label=(
            "Ollama models that fit on the GPU, installed on this machine and on fleet GPUs. "
            "Explore models lists more models that fit so you can install one. "
            "Chat, summary, and ranking can change immediately. "
            "RAG and vision ask before a full reindex."
        ),
        xalign=0,
        wrap=True,
    )
    note.add_css_class("dim-label")
    form.append(note)

    status = Gtk.Label(label="Loading models…", xalign=0, wrap=True)
    status.add_css_class("caption")
    form.append(status)

    catalog = Gtk.Label(label="", xalign=0, wrap=True)
    catalog.add_css_class("caption")
    form.append(catalog)

    role_rows: dict[str, Gtk.DropDown] = {}
    role_models: dict[str, list[str]] = {}
    roles_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    form.append(roles_box)

    pull_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    pull_entry = Gtk.Entry()
    pull_entry.set_hexpand(True)
    pull_entry.set_placeholder_text("Model name to pull, for example qwen2.5:7b")
    pull_btn = Gtk.Button(label="Pull model")
    pull_row.append(pull_entry)
    pull_row.append(pull_btn)
    form.append(pull_row)

    library_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    library_box.set_visible(False)
    library_search = Gtk.SearchEntry()
    library_search.set_placeholder_text("Search the model library")
    library_box.append(library_search)
    library_status = Gtk.Label(label="", xalign=0, wrap=True)
    library_status.add_css_class("caption")
    library_box.append(library_status)
    library_scroll = Gtk.ScrolledWindow()
    library_scroll.set_min_content_height(220)
    library_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    library_list = Gtk.ListBox()
    library_list.set_selection_mode(Gtk.SelectionMode.NONE)
    library_scroll.set_child(library_list)
    library_box.append(library_scroll)
    form.append(library_box)

    save_btn = Gtk.Button(label="Save models")
    save_btn.add_css_class("suggested-action")
    save_btn.set_halign(Gtk.Align.END)
    form.append(save_btn)

    deep_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12)
    deep_box.append(Gtk.Separator())
    deep_heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    deep_title = Gtk.Label(label="DeepThink models", xalign=0, hexpand=True)
    deep_title.add_css_class("heading")
    deep_heading.append(deep_title)
    deep_btn = Gtk.Button(label="Choose DeepThink models")
    deep_btn.set_tooltip_text("Choose and download the Magnitude models on the DeepThink list")
    deep_heading.append(deep_btn)
    deep_box.append(deep_heading)
    deep_note = Gtk.Label(
        label=(
            "Magnitude models that are too large to fit on the GPU. "
            "Chat uses one of these when Deep thinking is on."
        ),
        xalign=0,
        wrap=True,
    )
    deep_note.add_css_class("dim-label")
    deep_box.append(deep_note)
    deep_status = Gtk.Label(label="", xalign=0, wrap=True)
    deep_status.add_css_class("caption")
    deep_box.append(deep_status)
    deep_catalog = Gtk.Label(label="", xalign=0, wrap=True)
    deep_catalog.add_css_class("caption")
    deep_box.append(deep_catalog)
    deep_default_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    deep_default_box.append(Gtk.Label(label="Default DeepThink model", xalign=0))
    deep_default = Gtk.DropDown.new_from_strings([])
    deep_default_box.append(deep_default)
    deep_save = Gtk.Button(label="Save DeepThink default", halign=Gtk.Align.END)
    deep_save.add_css_class("suggested-action")
    deep_default_box.append(deep_save)
    deep_box.append(deep_default_box)
    deep_box.set_visible(False)
    form.append(deep_box)

    state: dict[str, object] = {"roles": [], "models": [], "library": [], "deep": [], "chooser": None}

    def fill_deep(deep: dict) -> None:
        rows = [row for row in deep.get("models") or [] if isinstance(row, dict) and row.get("id")]
        supported = bool(deep.get("supported"))
        state["deep"] = rows
        deep_box.set_visible(True)
        deep_btn.set_visible(supported)
        deep_btn.set_label("View download" if deep.get("installing") else "Choose DeepThink models")
        if not supported:
            deep_status.set_text(
                "DeepThink models run on a fleet peer." if rows else "DeepThink models need a GPU on this computer."
            )
        elif deep.get("installing"):
            deep_status.set_text("DeepThink models are downloading.")
        elif not deep.get("engine_installed"):
            deep_status.set_text("Magnitude isn't installed yet. Choose DeepThink models to install it.")
        elif not rows:
            deep_status.set_text("No DeepThink models are installed yet.")
        elif not deep.get("configured"):
            deep_status.set_text(f"{len(rows)} DeepThink model(s) installed. Choose which ones to keep on the list.")
        else:
            deep_status.set_text(f"{len(rows)} DeepThink model(s) on the list.")
        lines = []
        for row in rows:
            size = _size_label(row.get("size"))
            lines.append(" · ".join(b for b in (str(row.get("label") or row["id"]), size) if b))
        deep_catalog.set_text("\n".join(lines))
        deep_catalog.set_visible(bool(lines))
        deep_default_box.set_visible(bool(rows))
        deep_default.set_model(Gtk.StringList.new([str(row.get("label") or row["id"]) for row in rows]))
        ids = [str(row["id"]) for row in rows]
        current = str(deep.get("default") or "")
        if current in ids:
            deep_default.set_selected(ids.index(current))

    def reload_deep() -> None:
        def done(data, err) -> bool:
            if not err and isinstance(data, dict) and isinstance(data.get("deepthink"), dict):
                fill_deep(data["deepthink"])
            return False

        run_bg(lambda: client.request("GET", "/file-api/ops/models", timeout=30), done)

    def on_deep_choose(*_args) -> None:
        if state.get("chooser") is not None:
            state["chooser"].present()
            return
        state["chooser"] = show_deep_chooser(
            parent,
            client=client,
            run_bg=run_bg,
            on_done=reload_deep,
            on_change=reload_deep,
            on_close=lambda: state.update(chooser=None),
        )

    def on_deep_save(*_args) -> None:
        rows = state.get("deep") or []
        index = int(deep_default.get_selected())
        if not 0 <= index < len(rows):
            return
        row = rows[index]
        label = str(row.get("label") or row["id"])

        def done(data, err) -> bool:
            if err or not isinstance(data, dict):
                deep_status.set_text(f"Could not save the DeepThink default: {err or 'no result'}")
                notify(str(err or "Could not save the DeepThink default"))
                return False
            fill_deep(data)
            notify(f"Deep thinking now defaults to {label}")
            return False

        run_bg(
            lambda: client.request(
                "POST", "/file-api/ops/models/deepthink-default", json_body={"model": row["id"]}, timeout=60
            ),
            done,
        )

    deep_btn.connect("clicked", on_deep_choose)
    deep_save.connect("clicked", on_deep_save)

    def selected_model(role: str) -> str:
        drop = role_rows.get(role)
        names = role_models.get(role) or []
        if drop is None or not names:
            return ""
        index = int(drop.get_selected())
        if index < 0 or index >= len(names):
            return ""
        return names[index]

    def fill(data: dict | None, err: str | None) -> bool:
        if err or not isinstance(data, dict):
            status.set_text(f"Could not load models: {err or 'no result'}")
            return False
        roles = [row for row in (data.get("roles") or []) if isinstance(row, dict)]
        models = [row for row in (data.get("models") or []) if isinstance(row, dict)]
        state["roles"] = roles
        state["models"] = models
        fill_deep(data.get("deepthink") if isinstance(data.get("deepthink"), dict) else {})
        names = [str(row.get("name") or "") for row in models if row.get("name") and not row.get("too_large")]
        lines = []
        for row in models:
            bits = [str(row.get("name") or "")]
            size = _size_label(row.get("size"))
            if size:
                bits.append(size)
            hosts = row.get("hosts") or []
            if hosts:
                bits.append(", ".join(str(host) for host in hosts[:4]))
            if row.get("too_large"):
                bits.append("Too large for this GPU")
            lines.append(" · ".join(bits))
        catalog.set_text("\n".join(lines) if lines else "No models are installed yet.")
        child = roles_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            roles_box.remove(child)
            child = nxt
        role_rows.clear()
        role_models.clear()
        for role in roles:
            role_id = str(role.get("id") or "")
            current = str(role.get("model") or "")
            choices = list(names)
            if current and current not in choices:
                choices.insert(0, current)
            if not choices:
                choices = [current or ""]
            row_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            row_box.append(Gtk.Label(label=str(role.get("label") or role_id), xalign=0))
            drop = Gtk.DropDown.new_from_strings(choices)
            if current in choices:
                drop.set_selected(choices.index(current))
            role_rows[role_id] = drop
            role_models[role_id] = choices
            row_box.append(drop)
            roles_box.append(row_box)
        fleet = " Fleet members are included." if data.get("fleet") else ""
        status.set_text(f"{len(models)} model(s) available.{fleet}")
        return False

    def reload() -> None:
        status.set_text("Loading models…")
        run_bg(lambda: client.request("GET", "/file-api/ops/models", timeout=30), fill)

    def confirm_rebuild(message: str, on_yes: Callable[[], None]) -> None:
        dialog = Adw.MessageDialog(
            transient_for=parent,
            heading="Reindex required",
            body=message,
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("rebuild", "Reindex")
        dialog.set_response_appearance("rebuild", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def chosen(_dialog, response: str) -> None:
            if response == "rebuild":
                on_yes()

        dialog.connect("response", chosen)
        dialog.present()

    def apply_role(role: dict, model: str, *, confirm: bool, after: Callable[[], None]) -> None:
        role_id = str(role.get("id") or "")
        status.set_text(f"Saving {role.get('label') or role_id}…")

        def work():
            return client.request(
                "POST",
                "/file-api/ops/models/apply",
                json_body={
                    "role": role_id,
                    "model": model,
                    "confirm_rebuild": confirm,
                    "fleet": True,
                },
                timeout=900,
            )

        def done(data, err) -> bool:
            if err:
                status.set_text(f"Could not save {role.get('label') or role_id}: {err}")
                notify(str(err))
                return False
            failed = (data or {}).get("fleet_failed") or []
            if failed:
                notify("Saved here, but these fleet machines did not update: " + ", ".join(failed))
            else:
                notify(f"{role.get('label') or role_id} now uses {model}")
            after()
            return False

        run_bg(work, done)

    def save_next(pending: list[tuple[dict, str]]) -> None:
        if not pending:
            reload()
            return
        role, model = pending[0]
        rest = pending[1:]
        warning = str(role.get("warning") or "")
        current = str(role.get("model") or "")
        if model == current:
            save_next(rest)
            return
        if warning:
            confirm_rebuild(
                warning,
                lambda: apply_role(role, model, confirm=True, after=lambda: save_next(rest)),
            )
            return
        apply_role(role, model, confirm=False, after=lambda: save_next(rest))

    def on_save(*_args) -> None:
        pending = []
        for role in state.get("roles") or []:
            if not isinstance(role, dict):
                continue
            model = selected_model(str(role.get("id") or ""))
            if model:
                pending.append((role, model))
        save_next(pending)

    def on_pull(*_args) -> None:
        name = pull_entry.get_text().strip()
        if not name:
            notify("Enter a model name to pull")
            return
        status.set_text(f"Pulling {name}…")

        def work():
            return client.request(
                "POST",
                "/file-api/ops/models/pull",
                json_body={"model": name, "fleet": True},
                timeout=900,
            )

        def done(data, err) -> bool:
            if err:
                status.set_text(f"Pull failed: {err}")
                notify(str(err))
                return False
            notify(f"Pulled {name}")
            pull_entry.set_text("")
            reload()
            return False

        run_bg(work, done)

    def clear_library() -> None:
        child = library_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            library_list.remove(child)
            child = nxt

    def render_library() -> None:
        clear_library()
        query = library_search.get_text().strip().lower()
        rows = [row for row in (state.get("library") or []) if isinstance(row, dict)]
        shown = 0
        for row in rows:
            title = str(row.get("title") or row.get("name") or "")
            name = str(row.get("name") or "")
            hay = f"{title} {name}".lower()
            if query and query not in hay:
                continue
            shown += 1
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            bits = [title]
            size = str(row.get("size_label") or "") or _size_label(row.get("size"))
            if size:
                bits.append(size)
            if row.get("installed"):
                bits.append("Installed")
            label = Gtk.Label(label=" · ".join(bits), xalign=0, wrap=True)
            label.set_hexpand(True)
            line.append(label)
            install_btn = Gtk.Button(label="Installed" if row.get("installed") else "Install")
            install_btn.set_sensitive(not bool(row.get("installed")))

            def on_install(_btn, model=name) -> None:
                library_status.set_text(f"Installing {model}…")
                status.set_text(f"Installing {model}…")

                def work():
                    return client.request(
                        "POST",
                        "/file-api/ops/models/library/install",
                        json_body={"model": model, "engine": "ollama", "fleet": True},
                        timeout=3600,
                    )

                def done(data, err) -> bool:
                    if err:
                        library_status.set_text(f"Install failed: {err}")
                        status.set_text(f"Install failed: {err}")
                        notify(str(err))
                        return False
                    notify(f"Installed {model}")
                    library_status.set_text(f"Installed {model}")
                    reload()
                    load_library(refresh=False)
                    return False

                run_bg(work, done)

            install_btn.connect("clicked", on_install)
            line.append(install_btn)
            library_list.append(line)
        library_status.set_text(f"{shown} model(s) in the library.")

    def fill_library(data: dict | None, err: str | None) -> bool:
        if err or not isinstance(data, dict):
            library_status.set_text(f"Could not query the model library: {err or 'no result'}")
            return False
        state["library"] = [row for row in (data.get("models") or []) if isinstance(row, dict)]
        render_library()
        return False

    def load_library(*, refresh: bool) -> None:
        library_box.set_visible(True)
        library_status.set_text("Querying the model library…")
        query = {"refresh": "true"} if refresh else None
        run_bg(
            lambda: client.request(
                "GET",
                "/file-api/ops/models/library",
                query=query,
                timeout=120,
            ),
            fill_library,
        )

    def on_explore(*_args) -> None:
        load_library(refresh=False)

    def on_library_search(*_args) -> None:
        if state.get("library"):
            render_library()

    save_btn.connect("clicked", on_save)
    pull_btn.connect("clicked", on_pull)
    explore_btn.connect("clicked", on_explore)
    library_search.connect("search-changed", on_library_search)
    reload()


def show_deep_chooser(
    parent: Gtk.Window,
    *,
    client,
    run_bg: Callable,
    on_done: Callable[[], None],
    on_change: Callable[[], None],
    on_close: Callable[[], None],
) -> Adw.Window:
    """Pick the Magnitude models on the DeepThink list and download them."""
    window = Adw.Window(transient_for=parent, modal=True, title="DeepThink models",
                        default_width=620, default_height=640)
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    outer.append(Adw.HeaderBar())
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, vexpand=True)
    for side in ("start", "end", "bottom"):
        getattr(body, f"set_margin_{side}")(16)
    intro = Gtk.Label(xalign=0, wrap=True, label="Looking for DeepThink models…")
    body.append(intro)
    search = Gtk.SearchEntry(placeholder_text="Filter models")
    search.set_visible(False)
    body.append(search)
    scroll = Gtk.ScrolledWindow(vexpand=True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    listing = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    listing.add_css_class("boxed-list")
    listing.set_valign(Gtk.Align.START)
    scroll.set_child(listing)
    body.append(scroll)
    progress = Gtk.ProgressBar(show_text=True)
    progress.set_visible(False)
    body.append(progress)
    status = Gtk.Label(xalign=0, wrap=True)
    status.add_css_class("dim-label")
    body.append(status)
    actions = Gtk.Box(spacing=8, halign=Gtk.Align.END)
    cancel = Gtk.Button(label="Cancel")
    engine = Gtk.Button(label="Install Magnitude")
    engine.add_css_class("suggested-action")
    engine.set_visible(False)
    install = Gtk.Button(label="Download and install")
    install.add_css_class("suggested-action")
    install.set_sensitive(False)
    for button in (cancel, engine, install):
        actions.append(button)
    body.append(actions)
    outer.append(body)
    window.set_content(outer)

    rows: list[tuple[dict, Gtk.CheckButton, Gtk.ListBoxRow]] = []
    state = {"closed": False, "busy": False, "configured": False}

    def picked() -> list[dict]:
        return [row for row, check, _ in rows if check.get_active()]

    def refresh(*_args) -> None:
        if state["busy"]:
            return
        chosen = picked()
        need = sum(int(r.get("size") or 0) for r in chosen if not r.get("installed"))
        install.set_label("Download and install" if need else "Save")
        install.set_sensitive(bool(chosen))
        if rows:
            text = f"{len(chosen)} selected"
            if need:
                text += f" · {need / 1024 ** 3:.1f} GB to download"
            status.set_text(text)

    def apply_filter(*_args) -> None:
        needle = search.get_text().strip().lower()
        for row, _check, item in rows:
            hay = f"{row.get('label', '')} {row.get('name', '')} {row.get('description', '')}".lower()
            item.set_visible(not needle or needle in hay)

    def finish() -> None:
        window.close()
        on_done()


    def set_busy(busy: bool) -> None:
        state["busy"] = busy
        listing.set_sensitive(not busy)
        install.set_sensitive(not busy)
        cancel.set_label("Hide" if busy else "Cancel")
        progress.set_visible(busy)

    def show_job(job: dict) -> None:
        items = [i for i in job.get("items") or [] if isinstance(i, dict)]
        if job.get("state") == "running":
            set_busy(True)
            total = max(1, len(items))
            done_n = sum(1 for i in items if i.get("state") in {"done", "failed"})
            current = next((i for i in items if i.get("state") == "downloading"), None)
            part = float((current or {}).get("progress") or 0)
            progress.set_fraction(min(1.0, (done_n + part) / total))
            name = (current or {}).get("label") or (current or {}).get("name") or ""
            progress.set_text(f"{name} {int(part * 100)}%" if name else "Preparing…")
            status.set_text(f"Installing {min(done_n + 1, total)} of {total}. "
                            "You can hide this window and the download continues.")
            GLib.timeout_add(1000, poll)
            return
        set_busy(False)
        failed = [i for i in items if i.get("state") == "failed"]
        if job.get("state") == "failed":
            detail = "; ".join(f"{i.get('label') or i.get('name')}: {i.get('error')}" for i in failed)
            status.set_text(f"Could not install {detail or 'the DeepThink models'}")
            on_change()
            install.set_sensitive(True)
            return
        finish()

    def poll() -> bool:
        if state["closed"]:
            return False

        def got(job, err) -> bool:
            if state["closed"]:
                return False
            if err:
                GLib.timeout_add(2000, poll)
            else:
                show_job(job or {})
            return False

        run_bg(client.chat_deep_install_status, got)
        return False

    def start(names: list[str]) -> None:
        set_busy(True)
        progress.set_fraction(0)
        progress.set_text("Starting…")

        def started(job, err) -> bool:
            if state["closed"]:
                return False
            if err:
                set_busy(False)
                refresh()
                status.set_text(str(err))
                return False
            show_job(job or {})
            return False

        run_bg(lambda: client.chat_deep_install(names), started)

    def loaded(data, err) -> bool:
        if state["closed"]:
            return False
        if err:
            intro.set_text(f"Could not load DeepThink models: {err}")
            return False
        data = data or {}
        state["configured"] = bool(data.get("configured"))
        models = [r for r in data.get("models") or [] if isinstance(r, dict) and r.get("name")]
        vram = int(data.get("vram_bytes") or 0)
        if data.get("engine_installed") is False:
            intro.set_text(
                "Deep thinking runs on Magnitude, which isn't installed on this computer yet. "
                "Install it to see the DeepThink models this computer can run."
            )
            engine.set_visible(True)
            engine.set_sensitive(True)
            install.set_visible(False)
            return False
        engine.set_visible(False)
        install.set_visible(True)
        if not models:
            intro.set_text("No DeepThink models can run on this computer.")
            return False
        intro.set_text(
            "Check the models to add to the DeepThink list. These models are too large to fit on "
            f"this computer's {vram / 1024 ** 3:.0f} GB GPU and run on Magnitude."
        )
        search.set_visible(True)
        for row in models:
            bits = [str(row.get("label") or row["name"]), str(row.get("size_label") or "")]
            if row.get("tokens_per_second"):
                bits.append(f"about {int(float(row['tokens_per_second']) + 0.5)} tokens/s")
            if row.get("installed"):
                bits.append("Installed")
            check = Gtk.CheckButton(label=" · ".join(b for b in bits if b), active=bool(row.get("selected")))
            check.connect("toggled", refresh)
            cell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            cell.set_margin_top(6)
            cell.set_margin_bottom(6)
            cell.set_margin_start(10)
            cell.set_margin_end(10)
            cell.append(check)
            if row.get("description"):
                desc = Gtk.Label(label=str(row["description"]), xalign=0, wrap=True)
                desc.add_css_class("dim-label")
                desc.add_css_class("caption")
                desc.set_margin_start(26)
                cell.append(desc)
            item = Gtk.ListBoxRow(child=cell, activatable=False)
            listing.append(item)
            rows.append((row, check, item))
        refresh()
        if data.get("installing"):
            set_busy(True)
            poll()
        return False

    def closed(*_args) -> bool:
        state["closed"] = True
        on_close()
        if state["busy"]:
            on_change()
        return False

    search.connect("search-changed", apply_filter)
    cancel.connect("clicked", lambda *_: window.close())
    def install_engine(*_args) -> None:
        engine.set_sensitive(False)
        status.set_text("Installing Magnitude…")

        def installed(_data, err) -> bool:
            if state["closed"]:
                return False
            if err:
                engine.set_sensitive(True)
                status.set_text(str(err))
                return False
            engine.set_visible(False)
            status.set_text("")
            intro.set_text("Looking for DeepThink models…")
            run_bg(client.chat_deep_catalog, loaded)
            return False

        run_bg(client.chat_deep_engine_install, installed)

    engine.connect("clicked", install_engine)
    install.connect("clicked", lambda *_: start([str(r["name"]) for r in picked()]))
    window.connect("close-request", closed)
    window.present()
    run_bg(client.chat_deep_catalog, loaded)
    return window
