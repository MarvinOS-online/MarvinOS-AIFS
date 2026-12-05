"""Shared GNOME prefs widgets for local GPUs + supplemental Ollama servers."""

from __future__ import annotations

from dataclasses import dataclass, field

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from config import (
    MAX_EXTRA_OLLAMA_URLS,
    OLLAMA_ROLE_KEYS,
    indexer_config_dir,
    load_ollama_endpoints,
    load_ollama_gpus,
    normalize_ollama_url,
    save_ollama_endpoints,
    save_ollama_gpus,
)


ROLE_LABELS = {
    "text": "Text",
    "rag": "RAG",
    "vision": "Vision",
}


@dataclass
class OllamaRoleChecks:
    text: Gtk.CheckButton
    rag: Gtk.CheckButton
    vision: Gtk.CheckButton

    def roles(self) -> dict[str, bool]:
        return {
            "text": bool(self.text.get_active()),
            "rag": bool(self.rag.get_active()),
            "vision": bool(self.vision.get_active()),
        }


@dataclass
class GpuPrefRow:
    meta: dict
    enabled: Gtk.CheckButton
    label: Gtk.Entry
    roles: OllamaRoleChecks


@dataclass
class OllamaPrefsWidgets:
    local: OllamaRoleChecks | None
    local_name: Gtk.Entry | None
    gpu_rows: list[GpuPrefRow] = field(default_factory=list)
    entries: list[Gtk.Entry] = field(default_factory=list)
    name_entries: list[Gtk.Entry] = field(default_factory=list)
    extras: list[OllamaRoleChecks] = field(default_factory=list)
    mtls_checks: list[Gtk.CheckButton] = field(default_factory=list)
    attest_checks: list[Gtk.CheckButton] = field(default_factory=list)
    deploy_btn: Gtk.Button | None = None


def _role_checks(parent: Gtk.Box, *, roles: dict[str, bool]) -> OllamaRoleChecks:
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    checks: dict[str, Gtk.CheckButton] = {}
    for key in OLLAMA_ROLE_KEYS:
        check = Gtk.CheckButton(
            label=ROLE_LABELS[key],
            active=bool(roles.get(key, True)),
        )
        tip = {
            "text": "Use for filesystem text LLM (keywords / fact cards).",
            "rag": "Use for RAG embeddings.",
            "vision": "Use for vision (image description / tags / objects).",
        }[key]
        check.set_tooltip_text(tip)
        row.append(check)
        checks[key] = check
    parent.append(row)
    return OllamaRoleChecks(
        text=checks["text"],
        rag=checks["rag"],
        vision=checks["vision"],
    )


def _short_gpu_name(name: str) -> str:
    return (name or "").replace("NVIDIA ", "").replace("GeForce ", "").strip() or "GPU"


def append_ollama_server_prefs(form: Gtk.Box) -> OllamaPrefsWidgets:
    """Append local GPU multi-select (when present) + remote Ollama URL rows."""
    heading = Gtk.Label(label="Ollama workers (indexer)", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    hint = Gtk.Label(
        label=(
            "Select one or more local GPUs when installed. Each enabled card gets its own "
            "Ollama worker (primary on :11434, extras on :11435…). "
            "Remote URLs remain optional. "
            f"Saved under {indexer_config_dir()}."
        ),
        xalign=0,
        wrap=True,
    )
    hint.add_css_class("dim-label")
    form.append(hint)

    existing = load_ollama_endpoints()
    gpu_cfg = load_ollama_gpus()
    gpu_rows: list[GpuPrefRow] = []
    local_checks: OllamaRoleChecks | None = None
    local_name: Gtk.Entry | None = None

    gpus = list(gpu_cfg.get("gpus") or [])
    if gpus:
        form.append(Gtk.Label(label="Local NVIDIA GPUs", xalign=0))
        gpu_hint = Gtk.Label(
            label=(
                "Check every card MarvinOS should use. Typical split: larger card = Vision/Text, "
                "smaller card = RAG only. Uncheck a card to leave it free for the desktop."
            ),
            xalign=0,
            wrap=True,
        )
        gpu_hint.add_css_class("dim-label")
        form.append(gpu_hint)
        for gpu in gpus:
            mem = int(gpu.get("memory_mib") or 0)
            mem_label = f"{mem / 1024:.0f} GiB" if mem >= 1024 else f"{mem} MiB"
            short = _short_gpu_name(str(gpu.get("name") or ""))
            title = f"GPU {gpu.get('index')}: {short} ({mem_label})"
            # Per-card block: display name → Use GPU → Text/RAG/Vision
            card_label = Gtk.Label(label=title, xalign=0)
            card_label.add_css_class("dim-label")
            form.append(card_label)
            label_entry = Gtk.Entry(
                text=str(gpu.get("label") or ""),
                hexpand=True,
            )
            label_entry.set_placeholder_text(f"Display name (e.g. {short})")
            label_entry.set_tooltip_text(
                "Optional label shown in Files next to vision averages / workers."
            )
            form.append(label_entry)
            enabled = Gtk.CheckButton(
                label="Use GPU",
                active=bool(gpu.get("enabled", True)),
            )
            enabled.set_tooltip_text(
                f"Enable an Ollama worker pinned to {title}."
            )
            form.append(enabled)
            roles = _role_checks(
                form,
                roles={
                    "text": bool(gpu.get("text", True)),
                    "rag": bool(gpu.get("rag", True)),
                    "vision": bool(gpu.get("vision", True)),
                },
            )
            gpu_rows.append(
                GpuPrefRow(meta=gpu, enabled=enabled, label=label_entry, roles=roles)
            )
    else:
        form.append(Gtk.Label(label="Local GPU (built-in Ollama)", xalign=0))
        local_name = Gtk.Entry(
            text=str(existing["local"].get("name") or ""),
            hexpand=True,
        )
        local_name.set_placeholder_text("Display name (e.g. GTX 1080)")
        local_name.set_tooltip_text(
            "Optional label shown in Files next to vision averages / workers."
        )
        form.append(local_name)
        # No multi-GPU list: roles sit directly under the display name.
        local_checks = _role_checks(form, roles=existing["local"])

    form.append(Gtk.Label(label="Remote Ollama servers", xalign=0))
    deploy_btn = Gtk.Button(label="Download LLM worker deploy pack…")
    deploy_btn.set_tooltip_text(
        "Download a zip of the Docker LLMWorker (compose, nginx, scripts, "
        "fleet CA cert if present) to copy to another GPU host."
    )
    form.append(deploy_btn)
    entries: list[Gtk.Entry] = []
    name_entries: list[Gtk.Entry] = []
    extra_checks: list[OllamaRoleChecks] = []
    mtls_checks: list[Gtk.CheckButton] = []
    attest_checks: list[Gtk.CheckButton] = []
    # Skip managed local GPU extras (127.0.0.1) in the remote editor slots.
    extras = [
        item
        for item in existing["extras"]
        if not str(item.get("url") or "").startswith("http://127.0.0.1:")
        and not str(item.get("url") or "").startswith("https://127.0.0.1:")
    ]
    for index in range(MAX_EXTRA_OLLAMA_URLS):
        form.append(Gtk.Label(label=f"Remote server {index + 1}", xalign=0))
        prior = extras[index] if index < len(extras) else {}
        name_entry = Gtk.Entry(
            text=str(prior.get("name") or ""),
            hexpand=True,
        )
        name_entry.set_placeholder_text("Display name (optional)")
        name_entry.set_tooltip_text(
            "Optional label for this endpoint in Files (countdown + worker list)."
        )
        form.append(name_entry)
        name_entries.append(name_entry)
        entry = Gtk.Entry(
            text=str(prior.get("url") or ""),
            hexpand=True,
        )
        entry.set_placeholder_text("https://192.168.5.31:11443")
        entry.set_tooltip_text(
            "Leave blank to skip. LLMWorker HTTPS gateway is usually :11443. "
            "Use mTLS + attestation for fleet workers (issue-client on this host)."
        )
        form.append(entry)
        entries.append(entry)
        extra_checks.append(
            _role_checks(form, roles=prior or {"text": True, "rag": True, "vision": True})
        )
        url0 = str(prior.get("url") or "")
        default_mtls = bool(prior.get("mtls")) if "mtls" in prior else (
            url0.startswith("https://") and ":11443" in url0
        )
        default_att = bool(prior.get("require_attestation")) if "require_attestation" in prior else default_mtls
        mtls_cb = Gtk.CheckButton(label="mTLS (LLMWorker)", active=default_mtls)
        mtls_cb.set_tooltip_text(
            "Present /etc/marvinos/llmworker-client cert when calling this HTTPS worker."
        )
        att_cb = Gtk.CheckButton(label="Require attestation", active=default_att)
        att_cb.set_tooltip_text(
            "Skip this worker if GET /fleet/attestation is not status=ok."
        )
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.append(mtls_cb)
        row.append(att_cb)
        form.append(row)
        mtls_checks.append(mtls_cb)
        attest_checks.append(att_cb)

    return OllamaPrefsWidgets(
        local=local_checks,
        local_name=local_name,
        gpu_rows=gpu_rows,
        entries=entries,
        name_entries=name_entries,
        extras=extra_checks,
        mtls_checks=mtls_checks,
        attest_checks=attest_checks,
        deploy_btn=deploy_btn,
    )


def wire_llmworker_deploy_button(
    widgets: OllamaPrefsWidgets,
    *,
    parent: Gtk.Window,
    client,
) -> None:
    """Save File API /ops/llmworker/deploy.zip via a Gtk file chooser."""
    btn = widgets.deploy_btn
    if btn is None:
        return

    def _on_click(_button) -> None:
        dialog = Gtk.FileDialog(initial_name="marvinos-llmworker-deploy.zip")
        dialog.set_title("Save LLM worker deploy pack")

        def _save_finish(dlg, result) -> None:
            try:
                gfile = dlg.save_finish(result)
            except Exception:
                return
            if gfile is None:
                return
            path = gfile.get_path()
            if not path:
                return
            try:
                data, _ctype = client.bytes("/ops/llmworker/deploy.zip", timeout=120)
                with open(path, "wb") as fh:
                    fh.write(data)
                note = Gtk.AlertDialog()
                note.set_message("Deploy pack saved")
                note.set_detail(path)
                note.show(parent)
            except Exception as exc:
                err = Gtk.AlertDialog()
                err.set_message("Download failed")
                err.set_detail(str(exc))
                err.show(parent)

        dialog.save(parent, None, _save_finish)

    btn.connect("clicked", _on_click)


def save_ollama_server_prefs(widgets: OllamaPrefsWidgets | list) -> list[str]:
    """Validate and persist GPU + remote URL prefs. Raises ValueError on bad input."""
    # Compat if an older caller still passes bare entry widgets.
    if isinstance(widgets, list):
        urls: list[str] = []
        for entry in widgets:
            raw = entry.get_text().strip()
            if not raw:
                continue
            value = normalize_ollama_url(raw)
            if not value.startswith("http://") and not value.startswith("https://"):
                raise ValueError("External Ollama URLs must start with http:// or https://")
            urls.append(value)
        from config import save_ollama_extra_urls

        save_ollama_extra_urls(urls)
        return urls

    if widgets.gpu_rows:
        selected = [row for row in widgets.gpu_rows if row.enabled.get_active()]
        if not selected:
            raise ValueError("Select at least one local GPU, or leave one enabled.")
        for row in selected:
            roles = row.roles.roles()
            if not any(roles.values()):
                name = _short_gpu_name(str(row.meta.get("name") or "GPU"))
                raise ValueError(f"Enable Text, RAG, or Vision for {name}.")
        payload = []
        for row in widgets.gpu_rows:
            item = dict(row.meta)
            item["enabled"] = bool(row.enabled.get_active())
            item.update(row.roles.roles())
            item["label"] = row.label.get_text().strip()
            payload.append(item)
        save_ollama_gpus(payload)

    extras: list[dict] = []
    for idx, (entry, name_entry, checks) in enumerate(
        zip(widgets.entries, widgets.name_entries, widgets.extras)
    ):
        raw = entry.get_text().strip()
        if not raw:
            continue
        value = normalize_ollama_url(raw)
        if not value.startswith("http://") and not value.startswith("https://"):
            raise ValueError("External Ollama URLs must start with http:// or https://")
        if value.startswith("http://127.0.0.1:") or value.startswith("https://127.0.0.1:"):
            # Local multi-GPU workers are managed by the GPU checkboxes.
            continue
        item = {"url": value, **checks.roles()}
        label = name_entry.get_text().strip()
        if label:
            item["name"] = label
        if idx < len(widgets.mtls_checks):
            item["mtls"] = bool(widgets.mtls_checks[idx].get_active())
        if idx < len(widgets.attest_checks):
            item["require_attestation"] = bool(widgets.attest_checks[idx].get_active())
        extras.append(item)

    if widgets.gpu_rows:
        # Keep remote extras only; apply-ollama-gpus.sh rewrites local + managed ports.
        # Preserve current local roles temporarily until apply runs.
        existing = load_ollama_endpoints()
        save_ollama_endpoints(
            extras,
            local_roles={
                key: bool(existing["local"].get(key, True)) for key in OLLAMA_ROLE_KEYS
            },
            local_name=str(existing["local"].get("name") or ""),
        )
    else:
        if widgets.local is None or widgets.local_name is None:
            raise ValueError("Local Ollama prefs missing")
        save_ollama_endpoints(
            extras,
            local_roles=widgets.local.roles(),
            local_name=widgets.local_name.get_text().strip(),
        )
    return [str(item["url"]) for item in extras]
