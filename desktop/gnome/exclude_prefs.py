"""Prefs widgets for absolute directory path exclusions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from config import indexer_config_dir

EXCLUSIONS_NAME = "exclusions.json"


def exclusions_path() -> Path:
    return indexer_config_dir() / EXCLUSIONS_NAME


def load_exclusion_paths() -> list[str]:
    path = exclusions_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("paths") or []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        value = str(item).strip().rstrip("/")
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def save_exclusion_paths(paths: list[str]) -> list[str]:
    """Merge path list into exclusions.json, preserving name-based exclude entries."""
    path = exclusions_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if isinstance(data, list):
        data = {"exclude": data}
    if not isinstance(data, dict):
        data = {}
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in paths:
        value = str(item).strip()
        if not value:
            continue
        if value != "/":
            value = value.rstrip("/")
        if value in seen:
            continue
        seen.add(value)
        cleaned.append(value)
    data["paths"] = cleaned
    if "exclude" not in data or not isinstance(data.get("exclude"), list):
        data["exclude"] = [
            ".git",
            ".cache",
            "__pycache__",
            "node_modules",
            ".venv",
            "venv",
            "target",
            ".local",
            ".npm",
            ".cargo",
            "MarvinOS_Data",
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o660)
    except OSError:
        pass
    return cleaned


@dataclass
class ExcludePrefsWidgets:
    buffer: Gtk.TextBuffer
    hint: Gtk.Label


def append_exclude_path_prefs(form: Gtk.Box) -> ExcludePrefsWidgets:
    heading = Gtk.Label(label="Files and folders to exclude from indexing", xalign=0)
    heading.add_css_class("heading")
    form.append(heading)
    hint = Gtk.Label(
        label=(
            "One absolute path per line. Files and folders listed here are skipped "
            "by the filesystem indexer and dequeued from vision/RAG when you save. "
            "In GNOME Files, right-click a file or folder and choose Excluded in AIFS services. "
            f"Saved under {exclusions_path()}."
        ),
        xalign=0,
        wrap=True,
    )
    hint.add_css_class("dim-label")
    form.append(hint)

    scroll = Gtk.ScrolledWindow()
    scroll.set_min_content_height(120)
    scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    view = Gtk.TextView()
    view.set_wrap_mode(Gtk.WrapMode.NONE)
    view.set_monospace(True)
    buf = view.get_buffer()
    existing = load_exclusion_paths()
    buf.set_text("\n".join(existing))
    scroll.set_child(view)
    form.append(scroll)

    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    browse = Gtk.Button(label="Add folder…")
    browse.set_halign(Gtk.Align.START)

    def on_browse(*_args):
        dialog = Gtk.FileDialog(title="Exclude folder")
        parent = form.get_root()

        def _done(dlg, result):
            try:
                folder = dlg.select_folder_finish(result)
            except Exception:
                return
            if folder is None:
                return
            added = folder.get_path()
            if not added:
                return
            start, end = buf.get_bounds()
            text = buf.get_text(start, end, True)
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if added.rstrip("/") not in {ln.rstrip("/") for ln in lines}:
                lines.append(added.rstrip("/"))
            buf.set_text("\n".join(lines))

        dialog.select_folder(parent if isinstance(parent, Gtk.Window) else None, None, _done)

    browse.connect("clicked", on_browse)
    row.append(browse)
    form.append(row)
    return ExcludePrefsWidgets(buffer=buf, hint=hint)


def save_exclude_path_prefs(widgets: ExcludePrefsWidgets) -> list[str]:
    start, end = widgets.buffer.get_bounds()
    text = widgets.buffer.get_text(start, end, True)
    paths = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return save_exclusion_paths(paths)
