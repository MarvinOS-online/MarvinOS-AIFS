"""Browse installed Ollama models and assign them to Chat, RAG, and Vision."""

from __future__ import annotations

import subprocess
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

OLLAMA_LIBRARY_URL = "https://ollama.com/library"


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
    title = Gtk.Label(label="Ollama models", xalign=0)
    title.set_hexpand(True)
    heading.append(title)
    explore_btn = Gtk.Button(label="Explore models")
    explore_btn.set_tooltip_text("Open the Ollama model library")
    heading.append(explore_btn)
    form.append(heading)
    note = Gtk.Label(
        label=(
            "Models installed on this machine and on fleet GPUs. "
            "Explore models opens the Ollama library so you can look them over, "
            "then pull a name here. "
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

    save_btn = Gtk.Button(label="Save models")
    save_btn.add_css_class("suggested-action")
    save_btn.set_halign(Gtk.Align.END)
    form.append(save_btn)

    state: dict[str, object] = {"roles": [], "models": []}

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
        names = [str(row.get("name") or "") for row in models if row.get("name")]
        lines = []
        for row in models:
            bits = [str(row.get("name") or "")]
            size = _size_label(row.get("size"))
            if size:
                bits.append(size)
            hosts = row.get("hosts") or []
            if hosts:
                bits.append(", ".join(str(host) for host in hosts[:4]))
            lines.append(" · ".join(bits))
        catalog.set_text("\n".join(lines) if lines else "No Ollama models are installed yet.")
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

    def on_explore(*_args) -> None:
        try:
            subprocess.Popen(["xdg-open", OLLAMA_LIBRARY_URL], start_new_session=True)
        except OSError as exc:
            notify(f"Could not open the Ollama library: {exc}")

    save_btn.connect("clicked", on_save)
    pull_btn.connect("clicked", on_pull)
    explore_btn.connect("clicked", on_explore)
    reload()
