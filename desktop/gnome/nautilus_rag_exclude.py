"""Nautilus menu and Properties page for AIFS indexing state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Nautilus", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib, GObject, Nautilus

_DESKTOP_LIB = "/usr/lib/marvinos-desktop"
if _DESKTOP_LIB not in sys.path:
    sys.path.insert(0, _DESKTOP_LIB)

from net import ApiError, Client  # noqa: E402

_CONFIG_CANDIDATES = (
    Path("/opt/MarvinOS_Data/indexer/config/exclusions.json"),
)


def _notify(title: str, body: str) -> None:
    try:
        subprocess.Popen(
            ["notify-send", "--app-name=MarvinOS", title, body],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def _local_path(info: Nautilus.FileInfo) -> str | None:
    try:
        location = info.get_location()
    except Exception:
        location = None
    if location is not None:
        path = location.get_path()
        if path:
            return path
    uri = ""
    try:
        uri = info.get_uri() or ""
    except Exception:
        uri = ""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path = unquote(parsed.path or "")
    return path or None


def _load_prefixes() -> list[str]:
    for candidate in _CONFIG_CANDIDATES:
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        raw = data.get("paths") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return []
        out: list[str] = []
        for item in raw:
            value = str(item).strip().rstrip("/")
            if value:
                out.append(value)
        return out
    return []


def _covered(path: str, prefixes: list[str]) -> bool:
    text = path.rstrip("/") or path
    for pref in prefixes:
        if text == pref or text.startswith(pref + "/"):
            return True
    return False


def _checked_label(label: str, checked: bool) -> str:
    return f"✓ {label}" if checked else label


def _rag_included(path: str, prefixes: list[str]) -> bool:
    """Ask File API whether this path is currently in RAG; fall back to the path list."""
    try:
        data = _client().request(
            "GET",
            "/file-api/ops/exclusions",
            query={"path": path},
            timeout=2,
        )
        if isinstance(data, dict) and "included" in data:
            return bool(data.get("included"))
    except Exception:
        pass
    return not _covered(path, prefixes)


def _client() -> Client:
    return Client()


def _apply(paths: list[str], excluded: bool) -> None:
    label = "Exclude from RAG" if excluded else "Include in RAG"
    try:
        result = _client().request(
            "POST",
            "/file-api/ops/exclusions/path",
            json_body={"paths": paths, "excluded": excluded, "restart_indexers": True},
            timeout=180,
        )
    except ApiError as exc:
        _notify(label, str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        _notify(label, str(exc))
        return
    changed = result.get("changed") if isinstance(result, dict) else None
    count = len(changed) if isinstance(changed, list) else len(paths)
    noun = "path" if count == 1 else "paths"
    if excluded:
        body = f"Excluded {count} {noun} from indexing and RAG."
    else:
        body = f"Included {count} {noun} in indexing and RAG."
    if isinstance(result, dict) and result.get("indexing_paused"):
        body += " Indexing is paused, so the change takes effect when indexing resumes."
    blocked = result.get("blocked") if isinstance(result, dict) else None
    if isinstance(blocked, list) and blocked:
        covers = ", ".join(
            str(item.get("covered_by") or "")
            for item in blocked
            if isinstance(item, dict) and item.get("covered_by")
        )
        if covers:
            body = f"Still excluded by {covers}."
    _notify(label, body)


def _activate(paths: list[str], excluded: bool) -> None:
    threading.Thread(target=_apply, args=(paths, excluded), daemon=True).start()


def _ask_path(path: str) -> None:
    try:
        subprocess.Popen(
            ["/usr/bin/marvinos-chat", "--ask-path", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        _notify("Ask this path", str(exc))


class MarvinOSRagExcludeExtension(GObject.GObject, Nautilus.MenuProvider):
    def __init__(self) -> None:
        super().__init__()
        # Nautilus builds a file/folder context menu by calling get_file_items
        # and then get_background_items for the open directory. Remember the
        # clicked selection so the background callback does not retarget Ask.
        self._menu_selection: list[str] = []
        self._menu_seq = 0

    def _items_for_paths(self, paths: list[str]) -> list[Any]:
        local = [path for path in paths if path and path != "/"]
        if not local:
            return []
        self._menu_seq += 1
        suffix = str(self._menu_seq)
        prefixes = _load_prefixes()
        states = [_rag_included(path, prefixes) for path in local]
        all_included = bool(states) and all(states)
        all_excluded = bool(states) and not any(states)
        exclude = Nautilus.MenuItem(
            name=f"MarvinOSRagExclude::Exclude::{suffix}",
            label=_checked_label("Excluded in AIFS services", all_excluded),
            tip="Skip the selected files or folders in indexing and RAG",
            sensitive=not all_excluded,
        )
        exclude.connect(
            "activate",
            lambda _menu, selected=list(local): _activate(selected, True),
        )
        include = Nautilus.MenuItem(
            name=f"MarvinOSRagExclude::Include::{suffix}",
            label=_checked_label("Included in AIFS services", all_included),
            tip="Allow the selected files or folders in indexing and RAG",
            sensitive=not all_included,
        )
        include.connect(
            "activate",
            lambda _menu, selected=list(local): _activate(selected, False),
        )
        items = [include, exclude]
        if len(local) == 1:
            target = local[0]
            folder = os.path.isdir(target)
            ask = Nautilus.MenuItem(
                name=f"MarvinOSRagExclude::Ask::{suffix}",
                label=(
                    "Ask this folder a question"
                    if folder
                    else "Ask this file a question"
                ),
                tip="Open MarvinOS Chat and limit Ask to this path",
            )
            ask.connect(
                "activate",
                lambda _menu, selected=target: _ask_path(selected),
            )
            items.insert(0, ask)
        return items

    def get_file_items(self, *args: Any) -> list[Any]:
        files = args[-1] if args else []
        paths = []
        for info in files or []:
            path = _local_path(info)
            if path:
                paths.append(path)
        self._menu_selection = paths
        return self._items_for_paths(paths)

    def get_background_items(self, *args: Any) -> list[Any]:
        # A right-click on a folder also asks for background items. Those items
        # belong to the open directory, which is the parent of the clicked folder.
        if self._menu_selection:
            self._menu_selection = []
            return []
        folder = args[-1] if args else None
        if folder is None:
            return []
        path = _local_path(folder)
        return self._items_for_paths([path] if path else [])


_VALUE_LIMIT = 2_000


def _display(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        text = "yes" if value else "no"
    elif isinstance(value, (list, tuple)):
        text = ", ".join(str(item) for item in value if str(item).strip())
    else:
        text = str(value).strip()
    if not text:
        return "—"
    # Properties rows parse values as markup, and very long labels stay blank.
    text = " ".join(text.split())
    if len(text) > _VALUE_LIMIT:
        text = text[:_VALUE_LIMIT].rstrip() + " …"
    return GLib.markup_escape_text(text)


_TEXT_LIMIT = 20_000


def _aifs_membership_label(path: str) -> str:
    included = _rag_included(path, _load_prefixes())
    return "Included" if included else "Excluded"


def _aifs_property_rows(path: str) -> list[tuple[str, str]]:
    """Database fields the stock Files Properties page does not show."""
    membership = _aifs_membership_label(path)
    try:
        rec = _client().request(
            "GET",
            "/file-api/files/by-path",
            query={
                "path": path,
                "include_deleted": "true",
                "include_text": "true",
                "max_chars": _TEXT_LIMIT,
            },
            timeout=2,
        )
    except ApiError as exc:
        if exc.status == 404:
            return [
                ("AIFS services", membership),
                ("Index record", "Not in the AIFS database"),
            ]
        return [("AIFS services", membership), ("Index record", str(exc))]
    except Exception as exc:  # noqa: BLE001
        return [("AIFS services", membership), ("Index record", str(exc))]
    if not isinstance(rec, dict):
        return [
            ("AIFS services", membership),
            ("Index record", "Not in the AIFS database"),
        ]

    tags = rec.get("tags")
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except json.JSONDecodeError:
            pass
    entities = []
    for ent in rec.get("visual_entities") or []:
        if not isinstance(ent, dict):
            continue
        label = ent.get("label") or ent.get("entity_id") or ent.get("kind")
        if label:
            entities.append(str(label))
    extracted = rec.get("extracted_text") or ""
    if rec.get("extracted_text_truncated"):
        extracted = f"{extracted}\n… truncated"
    # Stock Properties already shows name, MIME type, size, location, and dates.
    rows = [
        ("AIFS services", membership),
        ("Index id", rec.get("id")),
        ("Indexed path", rec.get("path")),
        ("Host path", rec.get("host_path")),
        ("Scan root", rec.get("root")),
        ("Extension", rec.get("extension")),
        ("Content type", rec.get("content_type")),
        ("SHA-256", rec.get("sha256")),
        ("Indexed created", rec.get("created_time")),
        ("Indexed modified", rec.get("modified_time")),
        ("Document date", rec.get("document_date")),
        ("Processing status", rec.get("processing_status")),
        ("Processing error", rec.get("processing_error")),
        ("RAG status", rec.get("rag_status")),
        ("Indexed at", rec.get("indexed_at")),
        ("Updated at", rec.get("updated_at")),
        ("Summary", rec.get("summary")),
        ("Tags", tags),
        ("Image description", rec.get("image_description")),
        ("Fact card", rec.get("fact_card")),
        ("Extracted text", extracted),
        ("Hidden duplicate", rec.get("hidden_duplicate")),
        ("Parent id", rec.get("parent_id")),
        ("Part index", rec.get("part_index")),
        ("Qdrant document id", rec.get("qdrant_document_id")),
        ("Summary prompt", rec.get("summary_prompt_version")),
        ("Vision prompt", rec.get("vision_prompt_version")),
        ("Record version", rec.get("record_version")),
        ("Deleted from index", rec.get("deleted")),
        ("Visual entities", entities),
    ]
    return [(name, _display(value)) for name, value in rows]


class MarvinOSAifsProperties(GObject.GObject, Nautilus.PropertiesModelProvider):
    def get_models(self, *args: Any) -> list[Any]:
        files = args[-1] if args else []
        if not files or len(files) != 1:
            return []
        path = _local_path(files[0])
        if not path:
            return []
        model = Gio.ListStore.new(item_type=Nautilus.PropertiesItem)
        for name, value in _aifs_property_rows(path):
            model.append(Nautilus.PropertiesItem(name=name, value=value))
        return [Nautilus.PropertiesModel(title="AIFS properties", model=model)]
