#!/usr/bin/env python3
"""MarvinOS Files — GNOME client for File Intelligence search and management."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import uuid
from urllib.parse import quote

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from config import ALL_RESULTS_LIMIT
from config import DEFAULT_SEARCH_RESULT_LIMIT
from config import load as load_config
from config import ollama_endpoint_display_names
from config import save as save_config
from context_dialog import show_context_dialog
from markdown import to_pango
from net import Client
from exclude_prefs import append_exclude_path_prefs, save_exclude_path_prefs
from drive_health_dialog import show_drive_health_dialog
from fs_health_dialog import show_fs_health_dialog
from snapshots_dialog import show_snapshots_dialog
from disk_space_dialog import show_disk_space_dialog
from update_dialog import show_update_dialog
from failed_queue_dialog import show_failed_queue_dialog
from model_prefs import append_model_prefs
from ollama_prefs import (
    append_ollama_server_prefs,
    save_ollama_server_prefs,
    wire_llmworker_deploy_button,
)
from ops_dialog import show_ops_dialog
from peer_prefs import append_open_fleet_controls
from dictation_flag import dictation_active
from voice_prefs import show_voice_prefs

APP_ID = "com.marvinos.Files"
MODES = ("filesystem", "rag", "both")
ASK_STEPS = ("search", "select", "context", "answer")
# Keep full hit list for “Open results folder”, but don't freeze GTK building 10k+ rows
# (and don't fire thousands of thumbnail fetches).
UI_RESULTS_DISPLAY_CAP = 100

_DRIVE_HEALTH_CSS = b"""
button.drive-health-ok {
  background: #1b5e20;
  color: #e8f5e9;
  border-color: #2e7d32;
  font-weight: 600;
}
button.drive-health-warn {
  background: #f9a825;
  color: #1a1200;
  border-color: #f57f17;
  font-weight: 600;
}
button.drive-health-fail {
  background: #c62828;
  color: #ffebee;
  border-color: #b71c1c;
  font-weight: 600;
}
button.pause-indexing-run {
  background: #1b5e20;
  color: #e8f5e9;
  border-color: #2e7d32;
  font-weight: 600;
}
button.pause-indexing-paused {
  background: #c62828;
  color: #ffebee;
  border-color: #b71c1c;
  font-weight: 600;
}
button.pause-indexing-busy {
  background: #f9a825;
  color: #1a1200;
  border-color: #f57f17;
  font-weight: 600;
}
button.ops-health-ok {
  background: #1b5e20;
  color: #e8f5e9;
  border-color: #2e7d32;
  font-weight: 600;
}
button.ops-health-warn {
  background: #f9a825;
  color: #1a1200;
  border-color: #f57f17;
  font-weight: 600;
}
button.ops-health-fail {
  background: #c62828;
  color: #ffebee;
  border-color: #b71c1c;
  font-weight: 600;
}
button.failed-queue-ok {
  background: #1b5e20;
  color: #e8f5e9;
  border-color: #2e7d32;
  font-weight: 600;
}
button.failed-queue-fail {
  background: #c62828;
  color: #ffebee;
  border-color: #b71c1c;
  font-weight: 600;
}
"""
_drive_health_css_loaded = False


def _ensure_drive_health_css() -> None:
    global _drive_health_css_loaded
    if _drive_health_css_loaded:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(_DRIVE_HEALTH_CSS)
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
    _drive_health_css_loaded = True


def format_bytes(n) -> str:
    if n is None:
        return "—"
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def format_eta(seconds) -> str | None:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    if seconds < 45:
        return "under a minute"
    if seconds < 3600:
        return f"~{max(1, round(seconds / 60))} min"
    if seconds < 86400:
        hours = int(seconds // 3600)
        minutes = round((seconds % 3600) / 60)
        return f"~{hours}h {minutes}m" if minutes else f"~{hours}h"
    days = int(seconds // 86400)
    hours = round((seconds % 86400) / 3600)
    return f"~{days}d {hours}h" if hours else f"~{days}d"


def format_eta_finish(seconds) -> str | None:
    """Wall-clock finish hint from ETA seconds, local 12-hour time."""
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    from datetime import datetime, timedelta

    finish = datetime.now() + timedelta(seconds=seconds)
    clock = finish.strftime("%-I:%M %p")
    if seconds < 86400:
        stamp = clock
    elif seconds < 86400 * 7:
        stamp = f"{finish.strftime('%a')} {clock}"
    else:
        stamp = finish.strftime("%b %-d")
    return f"estimated completion time ~{stamp}"


def short_gpu(name: str) -> str:
    text = (name or "").replace("NVIDIA ", "").replace("GeForce ", "").strip()
    return text or "GPU"


def format_gib(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    return f"{number:.0f}G" if number >= 10 else f"{number:.1f}G"


def format_elapsed(seconds) -> str:
    try:
        total = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def short_endpoint(url: str) -> str:
    value = (url or "").strip()
    for prefix in ("http://", "https://"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    return value.rstrip("/") or "—"


def endpoint_label(url: str, names: dict[str, str] | None = None) -> str:
    """User display name if set, otherwise host:port."""
    value = (url or "").strip().rstrip("/")
    if names:
        label = names.get(value) or names.get(value.lower())
        if label:
            return label
    return short_endpoint(value)


def format_avg_seconds(seconds) -> str | None:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    if seconds < 90:
        return f"~{max(1, round(seconds))}s"
    if seconds < 3600:
        return f"~{seconds / 60:.1f}m".replace(".0m", "m")
    hours = int(seconds // 3600)
    minutes = round((seconds % 3600) / 60)
    return f"~{hours}h {minutes}m" if minutes else f"~{hours}h"


def format_endpoint_avgs(
    rows: list | None,
    names: dict[str, str] | None = None,
) -> str:
    """Compact 'Name ~2.4m · Other ~7m' line for the countdown area."""
    bits: list[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "")
        avg = format_avg_seconds(row.get("avg_seconds"))
        if not url or not avg:
            continue
        bits.append(f"{endpoint_label(url, names)} {avg}")
    return " · ".join(bits)


def format_qdrant_status(qd: dict | None) -> str:
    """One-line Qdrant state for the Files progress strip."""
    if not isinstance(qd, dict) or not qd:
        return "Qdrant · unknown"
    state = str(qd.get("state") or "unknown")
    collection = str(qd.get("collection") or "marvinos_files")
    if state == "ready" or qd.get("ok"):
        bits = ["Qdrant · ready", collection]
        points = qd.get("points_count")
        if points is not None:
            try:
                bits.append(f"{int(points):,} points")
            except (TypeError, ValueError):
                bits.append(f"{points} points")
        status = qd.get("status")
        if status and str(status).lower() not in {"green", "ok", "ready"}:
            bits.append(str(status))
        opt = qd.get("optimizer_status")
        if opt and str(opt).lower() not in {"ok", "green", "none"}:
            bits.append(f"optimizer {opt}")
        return " · ".join(bits)
    if state == "recovering":
        recover = qd.get("recover") or {}
        bits = ["Qdrant · recovering"]
        try:
            cur = int(recover.get("current"))
            total = int(recover.get("total"))
            pct = recover.get("percent")
            if total > 0:
                pct_bit = f"{float(pct):.1f}%" if pct is not None else f"{100.0 * cur / total:.1f}%"
                bits.append(f"{cur:,}/{total:,} ({pct_bit})")
                # Rough ETA from ~60 pts/min observed on this host during cold load.
                remaining = max(0, total - cur)
                # Cold load on this host is ~60 points/min while HTTP is offline.
                eta = format_eta(remaining / 60.0 * 60.0)
                if eta:
                    bits.append(f"~{eta} left")
        except (TypeError, ValueError):
            detail = str(qd.get("detail") or "").strip()
            if detail:
                bits.append(detail)
        bits.append("RAG paused until ready")
        return " · ".join(bits)
    if state == "starting":
        return f"Qdrant · starting · {collection}"
    detail = str(qd.get("detail") or state).strip()
    return f"Qdrant · {state}" + (f" · {detail}" if detail and detail != state else "")


def format_host_load(data: dict) -> str:
    cpu = data.get("cpu_model") or "CPU"
    cpu_pct = data.get("cpu_percent")
    cpu_bit = f"{float(cpu_pct):.0f}%" if cpu_pct is not None else "—"
    ram = "—"
    if data.get("ram_used_gib") is not None and data.get("ram_total_gib") is not None:
        ram = f"{format_gib(data['ram_used_gib'])}/{format_gib(data['ram_total_gib'])} RAM"
    gpus = data.get("gpus") if isinstance(data.get("gpus"), list) else None
    if not gpus:
        gpu = data.get("gpu") or {}
        gpus = [gpu] if gpu.get("available") else []
    gpu_bits: list[str] = []
    for gpu in gpus:
        if not isinstance(gpu, dict) or not gpu.get("available"):
            continue
        model = short_gpu(gpu.get("model") or gpu.get("name") or "")
        util = f"{float(gpu.get('util_percent') or 0):.0f}%"
        used = gpu.get("mem_used_mib")
        total = gpu.get("mem_total_mib")
        vram = "—"
        if used is not None and total is not None:
            vram = f"{float(used) / 1024:.1f}/{float(total) / 1024:.1f}G"
        gpu_bits.append(f"{model} {util} {vram}")
    gpu_bit = " · ".join(gpu_bits) if gpu_bits else "GPU —"
    power = data.get("power") if isinstance(data.get("power"), dict) else {}
    watts = power.get("watts") if isinstance(power, dict) else None
    power_bit = ""
    if watts is not None:
        try:
            # Mix of measured (GPU/CPU) + class estimates (RAM/storage).
            power_bit = f" · Est. Power Consumption ~{float(watts):.0f} watts"
        except (TypeError, ValueError):
            power_bit = ""
    return f"{cpu} · {cpu_bit} · {ram} · {gpu_bit}{power_bit}"


def is_image(item: dict) -> bool:
    mime = str(item.get("mime_type") or "").lower()
    return str(item.get("content_type") or "").lower() == "image" or mime.startswith("image/")


def visible_tags(tags) -> list[str]:
    if not isinstance(tags, list):
        return []
    return [tag for tag in tags if isinstance(tag, str) and not tag.startswith("meta:")]


def access_bits(fs: dict) -> str:
    bits = []
    if fs.get("exists") is False:
        bits.append("missing")
    if fs.get("readable") is True:
        bits.append("readable")
    elif fs.get("readable") is False:
        bits.append("not-readable")
    if fs.get("mode_writable") is True:
        bits.append("mode-writable")
    elif fs.get("mode_writable") is False:
        bits.append("mode-read-only")
    if fs.get("writable") is True:
        bits.append("container-writable")
    elif fs.get("writable") is False:
        bits.append("container-read-only")
    text = ", ".join(bits) or "—"
    if fs.get("error"):
        text = f"{text} · {fs['error']}" if bits else str(fs["error"])
    return text


_COPY_FILENAME_RE = re.compile(
    r" \(\d+\)(?=\.[^.]+$)|(?: - copy| copy)(?=\.[^.]+$)",
    re.IGNORECASE,
)


def citation_filename(name: str) -> str:
    """Drop download/copy suffixes so 'Profile (1).pdf' still matches 'Profile.pdf'."""
    return _COPY_FILENAME_RE.sub("", (name or "").strip())


def _filename_mentioned(blob: str, name: str) -> bool:
    if not name:
        return False
    return bool(
        re.search(rf"(?:^|[^\w.-]){re.escape(name)}(?=$|[^\w.-])", blob, re.IGNORECASE)
    )


def filenames_in_text(text: str, sources: list[dict]) -> list[dict]:
    blob = text or ""
    ranked = sorted(
        [row for row in sources if row.get("filename") and row.get("path")],
        key=lambda row: len(str(row.get("filename"))),
        reverse=True,
    )
    hits: list[dict] = []
    seen_paths: set[str] = set()
    exact_names: set[str] = set()
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        if _filename_mentioned(blob, name):
            seen_paths.add(path)
            exact_names.add(name.lower())
            hits.append(src)
    for src in ranked:
        name = str(src["filename"])
        path = str(src["path"])
        if path in seen_paths:
            continue
        cited = citation_filename(name)
        # Answers often drop " (1)" from the real filename. Attach that file
        # unless the unsuffixed name already matched a different source.
        if (
            cited
            and cited.lower() != name.lower()
            and cited.lower() not in exact_names
            and _filename_mentioned(blob, cited)
        ):
            seen_paths.add(path)
            hits.append(src)

    def appear_at(src: dict) -> int:
        name = str(src.get("filename") or "")
        positions = [
            match.start()
            for candidate in (name, citation_filename(name))
            if candidate
            for match in [
                re.search(
                    rf"(?:^|[^\w.-]){re.escape(candidate)}(?=$|[^\w.-])",
                    blob,
                    re.IGNORECASE,
                )
            ]
            if match
        ]
        return min(positions) if positions else 10**9

    hits.sort(key=appear_at)
    return hits


def selected_sources(data: dict) -> list[dict]:
    results = data.get("results") or []
    chosen = set(data.get("selected_paths") or [])
    used = [row for row in results if row.get("path") in chosen or row.get("selected")]
    if not used:
        used = results[:5]
    return [{**row, "selected": True} for row in used]


def run_bg(work, done):
    def worker():
        try:
            result = work()
        except Exception as exc:  # noqa: BLE001 — surface any API/network failure
            GLib.idle_add(done, None, exc)
            return
        GLib.idle_add(done, result, None)

    threading.Thread(target=worker, daemon=True).start()


class FilesWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="MarvinOS Files")
        self.set_default_size(1180, 780)
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)
        self.results: list[dict] = []
        self.ask_history: list[dict] = []
        self.ask_paths: list[str] = []
        self.ask_path_scope = ""
        self.ask_context = ""
        self.search_context = ""
        self._last_search_query = ""
        self._ask_busy = False
        self._voice_hold = False
        self._record_proc = None
        self._record_path = None
        self._speech_proc = None
        self._ask_pending = None
        self._source_rows: list[dict] = []

        self.toast = Adw.ToastOverlay()
        self.set_content(self.toast)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast.set_child(root)

        header = Adw.HeaderBar()
        self.status_label = Gtk.Label(label="checking…")
        self.status_label.add_css_class("dim-label")
        header.pack_start(self.status_label)
        self._indexing_paused = False
        self._pause_busy = False
        self._pause_target: bool | None = None
        _ensure_drive_health_css()
        self.pause_btn = Gtk.Button(label="Pause indexing")
        self.pause_btn.set_tooltip_text(
            "Pause stops the FS / RAG / vision indexer services. "
            "Resume starts them again (clears hung workers). "
            "The queue can still fill while paused."
        )
        self.pause_btn.connect("clicked", self._on_pause_clicked)
        header.pack_end(self.pause_btn)
        self._apply_pause_button(False)
        self.ops_btn = Gtk.Button(label="Ops insights")
        self.ops_btn.set_tooltip_text(
            "Queues, GPUs, Ollama endpoints, bottlenecks, and service logs"
        )
        self.ops_btn.connect("clicked", lambda *_: self.show_ops_insights())
        header.pack_end(self.ops_btn)
        self._ops_log_health: dict = {"assessment": "ok"}
        self._apply_ops_health_button("ok")
        self.drives_btn = Gtk.Button(label="Drive health")
        self.drives_btn.set_tooltip_text(
            "SMART health and errors for every drive on this machine"
        )
        self.drives_btn.connect("clicked", lambda *_: self.show_drive_health())
        header.pack_end(self.drives_btn)
        self.disk_btn = Gtk.Button(label="Disk space")
        self.disk_btn.set_tooltip_text(
            "Root and home free space, largest indexed directories, and snapshot-store usage"
        )
        self.disk_btn.connect("clicked", lambda *_: self.show_disk_space())
        header.pack_end(self.disk_btn)
        self.fs_health_btn = Gtk.Button(label="Check file system health")
        self.fs_health_btn.set_tooltip_text(
            "Check ext4 and newer filesystems, then requeue /home files missing from RAG"
        )
        self.fs_health_btn.connect("clicked", lambda *_: self.show_fs_health())
        header.pack_end(self.fs_health_btn)
        self._drive_health_assessment = "passed"
        self._apply_drive_health_button("passed")
        self.failed_queue_btn = Gtk.Button(label="Failed queue")
        self.failed_queue_btn.set_tooltip_text(
            "Inspect unacknowledged failed queue items; acknowledge ones that cannot be reprocessed"
        )
        self.failed_queue_btn.connect("clicked", lambda *_: self.show_failed_queue())
        header.pack_end(self.failed_queue_btn)
        self._apply_failed_queue_button(0, 0)
        self.snapshots_btn = Gtk.Button(label="Snapshots")
        self.snapshots_btn.set_tooltip_text(
            "Create, delete, restore, and schedule btrfs snapshots of this system"
        )
        self.snapshots_btn.connect("clicked", lambda *_: self.show_snapshots())
        header.pack_end(self.snapshots_btn)
        self.update_btn = Gtk.Button(label="Update")
        self.update_btn.set_tooltip_text(
            "Take a snapshot, then install package updates"
        )
        self.update_btn.connect("clicked", lambda *_: self.show_update())
        header.pack_end(self.update_btn)
        self._snapshots_supported = True
        menu = Gio.Menu()
        menu.append("Failed queue…", "win.failed_queue")
        menu.append("Snapshots…", "win.snapshots")
        menu.append("Update…", "win.update")
        menu.append("Ops insights…", "win.ops_insights")
        menu.append("Drive health…", "win.drive_health")
        menu.append("Disk space…", "win.disk_space")
        menu.append("Check file system health…", "win.fs_health")
        menu.append("Rebuild filesystem index", "win.rebuild::fsi")
        menu.append("Rebuild RAG embeddings", "win.rebuild::rag")
        menu.append("Rebuild both", "win.rebuild::both")
        menu.append("Find duplicates", "win.duplicates")
        menu.append("Directory setup…", "win.directory_setup")
        menu.append("Connection…", "win.prefs")
        menu.append("Fleet controls…", "win.fleet")
        menu.append("Voice…", "win.voice")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic")
        menu_btn.set_menu_model(menu)
        header.pack_end(menu_btn)
        root.append(header)

        progress_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        progress_box.set_margin_start(16)
        progress_box.set_margin_end(16)
        progress_box.set_margin_top(8)
        meta = Gtk.Box(spacing=12)
        self.progress_label = Gtk.Label(label="Indexing…", xalign=0, hexpand=True)
        self.host_label = Gtk.Label(label="CPU — · GPU — · RAM —", xalign=1)
        self.host_label.add_css_class("caption")
        self.host_label.add_css_class("dim-label")
        meta.append(self.progress_label)
        meta.append(self.host_label)
        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress_detail = Gtk.Label(xalign=0)
        self.progress_detail.add_css_class("caption")
        self.progress_detail.add_css_class("dim-label")
        self.progress_detail.set_wrap(True)
        self.progress_avgs = Gtk.Label(xalign=0)
        self.progress_avgs.add_css_class("caption")
        self.progress_avgs.add_css_class("dim-label")
        self.progress_avgs.set_wrap(True)
        self.progress_avgs.set_text("")
        self.qdrant_label = Gtk.Label(xalign=0)
        self.qdrant_label.add_css_class("caption")
        self.qdrant_label.add_css_class("dim-label")
        self.qdrant_label.set_wrap(True)
        self.qdrant_label.set_text("Qdrant · checking…")
        self.qdrant_label.set_tooltip_text(
            "Vector DB for RAG. While recovering, HTTP stays offline and embeds wait."
        )
        self.queue_insights = Gtk.Label(xalign=0)
        self.queue_insights.add_css_class("caption")
        self.queue_insights.add_css_class("dim-label")
        self.queue_insights.set_wrap(True)
        self.queue_insights.set_text("Queues · checking…")
        self.queue_insights.set_tooltip_text(
            "Live queue breakdown. Open Ops insights for GPUs, idle endpoints, and logs."
        )
        progress_box.append(meta)
        progress_box.append(self.progress)
        progress_box.append(self.progress_detail)
        progress_box.append(self.progress_avgs)
        progress_box.append(self.qdrant_label)
        progress_box.append(self.queue_insights)
        root.append(progress_box)

        workers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        workers_box.set_margin_start(16)
        workers_box.set_margin_end(16)
        workers_box.set_margin_top(6)
        workers_heading = Gtk.Label(label="Ollama workers", xalign=0)
        workers_heading.add_css_class("caption")
        workers_heading.add_css_class("dim-label")
        self.workers_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        workers_box.append(workers_heading)
        workers_box.append(self.workers_list)
        root.append(workers_box)
        self._workers_rows: dict[str, dict] = {}
        self._worker_activity: dict | None = None
        self._endpoint_names: dict[str, str] = {}
        self._vision_endpoint_avgs: dict[str, float] = {}
        self._rag_endpoint_avgs: dict[str, float] = {}
        self._vision_endpoint_last: dict[str, float] = {}
        self._rag_endpoint_last: dict[str, float] = {}

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL, hexpand=True, vexpand=True)
        paned.set_position(720)
        root.append(paned)

        left_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.left_scroll = left_scroll
        left_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        left.set_margin_start(16)
        left.set_margin_end(12)
        left.set_margin_top(12)
        left.set_margin_bottom(16)
        left_scroll.set_child(left)
        paned.set_start_child(left_scroll)
        paned.set_shrink_start_child(False)

        left.append(self._build_ask())
        results_header = Gtk.Box(spacing=8)
        self.results_meta = Gtk.Label(xalign=0, hexpand=True)
        self.results_meta.add_css_class("dim-label")
        self.open_results_btn = Gtk.Button(label="Open results folder")
        self.open_results_btn.set_tooltip_text(
            "Create symlinks for the current results in a temp folder and open it"
        )
        self.open_results_btn.set_sensitive(False)
        self.open_results_btn.connect("clicked", lambda *_: self.open_results_folder())
        results_header.append(self.results_meta)
        results_header.append(self.open_results_btn)
        left.append(results_header)
        self.results_box = Gtk.ListBox()
        self.results_box.add_css_class("boxed-list")
        self.results_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.results_box.connect("row-selected", self._on_result_selected)
        left.append(self.results_box)

        self.detail_scroll = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        self.detail_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.detail.set_margin_start(12)
        self.detail.set_margin_end(16)
        self.detail.set_margin_top(12)
        self.detail.set_margin_bottom(16)
        self.detail_scroll.set_child(self.detail)
        paned.set_end_child(self.detail_scroll)
        self._show_empty_detail()

        for name in (
            "rebuild",
            "duplicates",
            "directory_setup",
            "prefs",
            "fleet",
            "voice",
            "ops_insights",
            "failed_queue",
            "drive_health",
            "fs_health",
            "snapshots",
            "disk_space",
            "update",
        ):
            action = Gio.SimpleAction.new(
                name, GLib.VariantType.new("s") if name == "rebuild" else None
            )
            if name == "rebuild":
                action.connect("activate", self._on_rebuild_action)
            elif name == "duplicates":
                action.connect("activate", lambda *_: self.show_duplicates())
            elif name == "directory_setup":
                action.connect("activate", lambda *_: self.show_directory_setup())
            elif name == "ops_insights":
                action.connect("activate", lambda *_: self.show_ops_insights())
            elif name == "failed_queue":
                action.connect("activate", lambda *_: self.show_failed_queue())
            elif name == "drive_health":
                action.connect("activate", lambda *_: self.show_drive_health())
            elif name == "fs_health":
                action.connect("activate", lambda *_: self.show_fs_health())
            elif name == "snapshots":
                action.connect("activate", lambda *_: self.show_snapshots())
            elif name == "disk_space":
                action.connect("activate", lambda *_: self.show_disk_space())
            elif name == "update":
                action.connect("activate", lambda *_: self.show_update())
            elif name == "voice":
                action.connect("activate", lambda *_: self.show_voice_prefs())
            elif name == "fleet":
                action.connect("activate", lambda *_: self.show_fleet_controls())
            else:
                action.connect("activate", lambda *_: self.show_prefs())
            self.add_action(action)

        GLib.timeout_add_seconds(5, self._poll_status)
        GLib.timeout_add_seconds(1, self._poll_load)
        GLib.timeout_add_seconds(1, self._poll_workers)
        GLib.timeout_add_seconds(60, self._poll_drive_health)
        GLib.timeout_add_seconds(15 * 60, self._poll_ops_log_health)
        GLib.timeout_add_seconds(60, self._poll_snapshots_cap)
        self._poll_status()
        self._poll_snapshots_cap()
        self._poll_load()
        self._poll_workers()
        self._poll_drive_health()
        self._poll_ops_log_health()

    def _build_ask(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        title = Gtk.Label(label="Ask your files", xalign=0)
        title.add_css_class("heading")
        box.append(title)
        scope_row = Gtk.Box(spacing=8)
        self.ask_path_label = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.ask_path_label.add_css_class("caption")
        self.ask_path_clear = Gtk.Button(label="Ask all files")
        self.ask_path_clear.connect("clicked", lambda *_: self.set_ask_path(""))
        scope_row.append(self.ask_path_label)
        scope_row.append(self.ask_path_clear)
        self.ask_path_row = scope_row
        box.append(scope_row)
        self._refresh_ask_path_scope()
        hint = Gtk.Label(
            label="Type or dictate what to find, then Search (natural-language file search).",
            xalign=0,
            wrap=True,
        )
        hint.add_css_class("caption")
        hint.add_css_class("dim-label")
        box.append(hint)

        self.ask_view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.ask_view.set_left_margin(8)
        self.ask_view.set_right_margin(8)
        self.ask_view.set_top_margin(6)
        self.ask_view.set_bottom_margin(6)
        ask_scroll = Gtk.ScrolledWindow(min_content_height=72, max_content_height=120)
        ask_scroll.set_child(self.ask_view)
        ask_scroll.set_hexpand(True)
        ask_scroll.add_css_class("card")
        box.append(ask_scroll)
        actions = Gtk.Box(spacing=8)
        self.voice_button = Gtk.ToggleButton(label="Voice")
        self.voice_button.set_tooltip_text("Record speech and put the words in this box")
        self.voice_button.connect("toggled", self._on_voice_toggled)
        self.voice_search = Gtk.Button(label="Search")
        self.voice_search.add_css_class("suggested-action")
        self.voice_search.set_tooltip_text("Search files for the text in this box")
        self.voice_search.connect("clicked", lambda *_: self.search_from_voice())
        actions.append(self.voice_button)
        actions.append(self.voice_search)
        box.append(actions)

        controls = Gtk.Box(spacing=8)
        # Same order/default as the old Search row: Filesystem first (RAG/Both are slower).
        self.ask_mode = Gtk.DropDown.new_from_strings(["Filesystem", "RAG", "Both"])
        self.ask_mode.set_selected(0)
        self.ask_scope = Gtk.DropDown.new_from_strings(["This machine", "All fleet hosts"])
        self.ask_scope.set_selected(0)
        self.rank = Gtk.CheckButton(label="Rank", active=True)
        self.use_result_cap = Gtk.CheckButton(label="Use result cap", active=False)
        self.use_result_cap.set_tooltip_text(
            "When checked, limit results to the Search result cap in Preferences. "
            "When unchecked, return up to all matching results."
        )
        self.search_again = Gtk.CheckButton(label="Search again")
        clear_btn = Gtk.Button(label="Clear context")
        clear_btn.connect("clicked", lambda *_: self.clear_ask())
        self.view_search_context_btn = Gtk.Button(label="View context")
        self.view_search_context_btn.set_tooltip_text(
            "Show the exact context text that would be packed for this search"
        )
        self.view_search_context_btn.set_sensitive(False)
        self.view_search_context_btn.connect("clicked", lambda *_: self.view_search_context())
        controls.append(self.ask_mode)
        controls.append(self.ask_scope)
        controls.append(self.rank)
        controls.append(self.use_result_cap)
        controls.append(self.search_again)
        controls.append(clear_btn)
        controls.append(self.view_search_context_btn)
        box.append(controls)

        self.ask_steps = Gtk.Box(spacing=8)
        self.step_labels = {}
        for step in ASK_STEPS:
            label = Gtk.Label(label=step.capitalize())
            label.add_css_class("caption")
            label.add_css_class("dim-label")
            self.step_labels[step] = label
            self.ask_steps.append(label)
        self.ask_step_text = Gtk.Label(xalign=0, hexpand=True)
        self.ask_step_text.add_css_class("caption")
        self.ask_steps.append(self.ask_step_text)
        self.ask_steps.set_visible(False)
        box.append(self.ask_steps)

        self.ask_status = Gtk.Label(xalign=0)
        self.ask_status.add_css_class("dim-label")
        self.ask_status.set_wrap(True)
        box.append(self.ask_status)

        self.context_expander = Gtk.Expander(label="Context sent to model (0 chars)")
        self.context_view = Gtk.TextView(
            editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True
        )
        ctx_scroll = Gtk.ScrolledWindow(min_content_height=120, max_content_height=220)
        ctx_scroll.set_child(self.context_view)
        ctx_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        copy_btn = Gtk.Button(label="Copy context")
        copy_btn.set_halign(Gtk.Align.START)
        copy_btn.connect("clicked", self._copy_context)
        ctx_box.append(copy_btn)
        ctx_box.append(ctx_scroll)
        self.context_expander.set_child(ctx_box)
        self.context_expander.set_visible(False)
        box.append(self.context_expander)

        self.sources_meta = Gtk.Label(xalign=0)
        self.sources_meta.add_css_class("dim-label")
        self.sources_box = Gtk.ListBox()
        self.sources_box.add_css_class("boxed-list")
        self.sources_box.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.sources_box.connect("row-selected", self._on_source_selected)
        box.append(self.sources_meta)
        box.append(self.sources_box)
        return box

    def notify(self, message: str) -> None:
        self.toast.add_toast(Adw.Toast.new(message))

    def _mode_value(self, dropdown: Gtk.DropDown, ask: bool) -> str:
        labels = ["both", "filesystem", "rag"] if ask else ["filesystem", "rag", "both"]
        return labels[dropdown.get_selected()]

    def _poll_status(self) -> bool:
        run_bg(lambda: self.client.request("GET", "/file-api/status", timeout=20), self._apply_status)
        return True

    def _poll_load(self) -> bool:
        run_bg(lambda: self.client.request("GET", "/file-api/system/load", timeout=4), self._apply_load)
        # GLib.timeout_add_seconds stops unless we return True (chat_app already does).
        return True

    def _poll_workers(self) -> bool:
        run_bg(self._fetch_worker_activity, self._apply_workers)
        # Refresh elapsed timers from the last snapshot even if the request is in flight.
        self._refresh_worker_timers()
        return True

    def _fetch_worker_activity(self) -> dict:
        try:
            return self.client.request("GET", "/file-api/system/worker-activity", timeout=4)
        except Exception:
            # File API may not be restarted yet — read the shared worker map directly.
            return self._read_local_worker_activity()

    def _read_local_worker_activity(self) -> dict:
        from datetime import datetime, timezone
        from pathlib import Path

        path = Path("/opt/MarvinOS_Data/indexer/config/worker_activity.json")
        endpoints_path = Path("/opt/MarvinOS_Data/indexer/config/ollama_endpoints.json")
        urls: list[str] = ["http://127.0.0.1:11434"]
        try:
            raw = json.loads(endpoints_path.read_text())
            for item in raw.get("endpoints") or []:
                if isinstance(item, dict) and item.get("url"):
                    urls.append(str(item["url"]).rstrip("/"))
                elif isinstance(item, str):
                    urls.append(item.rstrip("/"))
            for u in raw.get("extra_urls") or []:
                if isinstance(u, str):
                    urls.append(u.rstrip("/"))
        except Exception:
            pass
        # dedupe
        seen, ordered = set(), []
        for u in urls:
            if u and u not in seen:
                seen.add(u)
                ordered.append(u)
        workers = {}
        try:
            data = json.loads(path.read_text())
            workers = data.get("workers") or {}
        except Exception:
            workers = {}
        now = datetime.now(timezone.utc)
        by_ep: dict[str, list] = {}
        for item in workers.values():
            if not isinstance(item, dict):
                continue
            url = str(item.get("endpoint") or "").rstrip("/")
            if not url:
                continue
            started = item.get("started_at")
            elapsed = None
            try:
                ts = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
                elapsed = max(0.0, (now - ts.astimezone(timezone.utc)).total_seconds())
            except Exception:
                pass
            by_ep.setdefault(url, []).append(
                {
                    "role": item.get("role"),
                    "path": item.get("path"),
                    "filename": item.get("filename") or Path(str(item.get("path") or "")).name,
                    "started_at": started,
                    "elapsed_sec": None if elapsed is None else round(elapsed, 1),
                }
            )
            if url not in seen:
                seen.add(url)
                ordered.append(url)
        return {
            "source": "local_file",
            "endpoints": [
                {"url": u, "busy": bool(by_ep.get(u)), "jobs": by_ep.get(u, [])}
                for u in ordered
            ],
        }

    def _apply_workers(self, data, err) -> bool:
        if err or not isinstance(data, dict):
            # Final fallback if the background helper raised before returning a dict.
            try:
                data = self._read_local_worker_activity()
                err = None
            except Exception:
                data = None
        if err or not isinstance(data, dict):
            self._worker_activity = None
            self._render_workers([])
            return False
        self._worker_activity = data
        self._render_workers(list(data.get("endpoints") or []))
        return False

    def _refresh_worker_timers(self) -> None:
        data = self._worker_activity
        if not isinstance(data, dict):
            return
        now = GLib.get_real_time() / 1_000_000.0  # unused; prefer started_at wall clock
        del now
        import time as _time

        wall = _time.time()
        for key, row in self._workers_rows.items():
            started = row.get("started_at")
            timer = row.get("timer")
            if not timer:
                continue
            if not started:
                timer.set_text("")
                continue
            try:
                # started_at is UTC ISO from workers
                from datetime import datetime, timezone

                ts = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
                elapsed = max(0, int(wall - ts.timestamp()))
            except Exception:
                elapsed = row.get("elapsed_sec")
            timer.set_text(format_elapsed(elapsed))

    def _clear_workers_list(self) -> None:
        child = self.workers_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.workers_list.remove(child)
            child = nxt
        self._workers_rows = {}

    def _lookup_endpoint_stat(
        self, store: dict[str, float], url: str
    ) -> float | None:
        key = (url or "").rstrip("/")
        if key in store:
            return store[key]
        return store.get(key.lower())

    def _endpoint_avg_label(self, url: str, role: str | None = None) -> str:
        role_l = (role or "").strip().lower()
        avg = None
        if role_l == "rag":
            avg = self._lookup_endpoint_stat(self._rag_endpoint_avgs, url)
        elif role_l == "vision":
            avg = self._lookup_endpoint_stat(self._vision_endpoint_avgs, url)
        else:
            # Idle / unknown: prefer RAG then vision so the 970 shows its embed EMA.
            avg = self._lookup_endpoint_stat(self._rag_endpoint_avgs, url)
            if avg is None:
                avg = self._lookup_endpoint_stat(self._vision_endpoint_avgs, url)
        text = format_avg_seconds(avg)
        return text or "—"

    def _endpoint_last_label(self, url: str, role: str | None = None) -> str:
        role_l = (role or "").strip().lower()
        last = None
        if role_l == "rag":
            last = self._lookup_endpoint_stat(self._rag_endpoint_last, url)
        elif role_l == "vision":
            last = self._lookup_endpoint_stat(self._vision_endpoint_last, url)
        else:
            last = self._lookup_endpoint_stat(self._rag_endpoint_last, url)
            if last is None:
                last = self._lookup_endpoint_stat(self._vision_endpoint_last, url)
        text = format_avg_seconds(last)
        return text or ""

    def _avg_tooltip(self, role: str | None = None) -> str:
        role_l = (role or "").strip().lower()
        if role_l == "rag":
            return "RAG embed avg (EMA) for this endpoint"
        if role_l == "vision":
            return "Vision avg (EMA) for this endpoint"
        return "Endpoint avg (EMA): RAG if present, else vision"

    def _render_workers(self, endpoints: list) -> None:
        self._clear_workers_list()
        try:
            self._endpoint_names = ollama_endpoint_display_names()
        except Exception:
            self._endpoint_names = {}
        if not endpoints:
            idle = Gtk.Label(label="No Ollama endpoints configured", xalign=0)
            idle.add_css_class("caption")
            idle.add_css_class("dim-label")
            self.workers_list.append(idle)
            return
        for ep in endpoints:
            url = str((ep or {}).get("url") or "")
            jobs = list((ep or {}).get("jobs") or [])
            host_text = endpoint_label(url, self._endpoint_names)
            if not jobs:
                row = Gtk.Box(spacing=10)
                host = Gtk.Label(label=host_text, xalign=0)
                host.add_css_class("caption")
                host.set_width_chars(18)
                host.set_hexpand(False)
                host.set_tooltip_text(url or host_text)
                role = Gtk.Label(label="idle", xalign=0)
                role.add_css_class("caption")
                role.add_css_class("dim-label")
                role.set_width_chars(7)
                idle_note = "idle"
                # Hint when queues exist but this endpoint sits unused.
                try:
                    vision_q = int(getattr(self, "_last_vision_waiting", 0) or 0)
                    rag_q = int(getattr(self, "_last_rag_waiting", 0) or 0)
                except Exception:
                    vision_q = rag_q = 0
                if vision_q >= 50 or rag_q >= 50:
                    idle_note = "idle (queue waiting)"
                file_l = Gtk.Label(label=idle_note, xalign=0, hexpand=True)
                file_l.add_css_class("caption")
                file_l.add_css_class("dim-label")
                file_l.set_ellipsize(Pango.EllipsizeMode.END)
                avg_l = Gtk.Label(label=self._endpoint_avg_label(url), xalign=1)
                avg_l.add_css_class("caption")
                avg_l.add_css_class("dim-label")
                avg_l.set_width_chars(8)
                avg_l.set_tooltip_text(self._avg_tooltip())
                # When idle, show last completed job duration in the timer column.
                last_txt = self._endpoint_last_label(url)
                timer = Gtk.Label(
                    label=last_txt if last_txt else "",
                    xalign=1,
                )
                timer.add_css_class("caption")
                timer.add_css_class("dim-label")
                timer.set_width_chars(8)
                if last_txt:
                    timer.set_tooltip_text("Last completed job on this endpoint")
                row.append(host)
                row.append(role)
                row.append(file_l)
                row.append(avg_l)
                row.append(timer)
                self.workers_list.append(row)
                continue
            for job in jobs:
                role_name = str(job.get("role") or "?")
                key = f"{url}|{role_name}|{job.get('path')}"
                row = Gtk.Box(spacing=10)
                host = Gtk.Label(label=host_text, xalign=0)
                host.add_css_class("caption")
                host.set_width_chars(18)
                host.set_tooltip_text(url or host_text)
                role = Gtk.Label(label=role_name, xalign=0)
                role.add_css_class("caption")
                role.set_width_chars(7)
                name = str(job.get("filename") or job.get("path") or "—")
                job_path = str(job.get("path") or "").strip()
                file_l = Gtk.Label(label=name, xalign=0, hexpand=True)
                file_l.add_css_class("caption")
                file_l.set_ellipsize(Pango.EllipsizeMode.END)
                if job_path:
                    file_l.add_css_class("accent")
                    file_l.set_tooltip_text(f"Click to show location: {job_path}")
                    file_l.set_cursor(Gdk.Cursor.new_from_name("pointer"))
                    click = Gtk.GestureClick.new()
                    click.set_button(1)
                    click.connect(
                        "pressed",
                        lambda _g, _n, _x, _y, p=job_path, f=name: self.reveal(
                            {"path": p, "filename": f}
                        ),
                    )
                    file_l.add_controller(click)
                else:
                    file_l.set_tooltip_text(name)
                avg_l = Gtk.Label(
                    label=self._endpoint_avg_label(url, role_name), xalign=1
                )
                avg_l.add_css_class("caption")
                avg_l.add_css_class("dim-label")
                avg_l.set_width_chars(8)
                avg_l.set_tooltip_text(self._avg_tooltip(role_name))
                timer = Gtk.Label(label=format_elapsed(job.get("elapsed_sec")), xalign=1)
                timer.add_css_class("caption")
                timer.set_width_chars(8)
                row.append(host)
                row.append(role)
                row.append(file_l)
                row.append(avg_l)
                row.append(timer)
                self.workers_list.append(row)
                self._workers_rows[key] = {
                    "timer": timer,
                    "started_at": job.get("started_at"),
                    "elapsed_sec": job.get("elapsed_sec"),
                }
        return True

    def _apply_load(self, data, err) -> bool:
        self.host_label.set_text("CPU — · GPU —" if err or not data else format_host_load(data))
        return False

    def _apply_status(self, status, err) -> bool:
        if err or not status:
            self.status_label.set_text("API offline")
            self.progress_label.set_text("Status unavailable")
            self.progress.set_fraction(0)
            self.progress_detail.set_text(str(err) if err else "")
            self.progress_avgs.set_text("")
            self.qdrant_label.set_text("Qdrant · unavailable")
            self.pause_btn.set_sensitive(False)
            return False
        self.pause_btn.set_sensitive(True)
        self.qdrant_label.set_text(format_qdrant_status(status.get("qdrant")))
        qd = status.get("qdrant") if isinstance(status.get("qdrant"), dict) else {}
        tip_bits = [
            "Vector DB for RAG embeddings.",
            f"State: {qd.get('state') or 'unknown'}.",
        ]
        if qd.get("uri"):
            tip_bits.append(f"URI {qd.get('uri')}.")
        if qd.get("detail"):
            tip_bits.append(str(qd.get("detail")))
        if qd.get("started_at"):
            tip_bits.append(f"Unit since {qd.get('started_at')}.")
        self.qdrant_label.set_tooltip_text(" ".join(tip_bits))
        paused = bool(status.get("indexing_paused"))
        if self._pause_target is not None:
            if paused == self._pause_target:
                self._indexing_paused = paused
                self._pause_target = None
                self._apply_pause_button(paused, busy=False)
            else:
                # Still transitioning — keep yellow Starting…/Stopping… label.
                self._apply_pause_button(self._pause_target, busy=True)
        else:
            # Status can confirm the new pause state while the stop/start
            # request is still finishing. If that request later marks the
            # button busy again, the target is already clear. Settle from
            # the live flag so the control cannot stay on Stopping….
            self._indexing_paused = paused
            self._apply_pause_button(paused, busy=False)
        waiting = int(status.get("files_waiting") or 0)
        done = int(status.get("files_done") or 0)
        total = int(status.get("total_files") or 0)
        progress = float(status.get("progress_percent") or (100 if waiting == 0 else 0))
        rag_waiting = int(status.get("rag_waiting") or 0)
        vision_waiting = int(status.get("vision_waiting") or 0)
        monitor = status.get("monitor_status") or "?"
        pause_bit = " · PAUSED" if paused else ""
        self.status_label.set_text(
            f"{total} files · {waiting} waiting · monitor {monitor}{pause_bit}"
        )
        by_status = status.get("by_status") if isinstance(status.get("by_status"), dict) else {}
        pending_vision = int(by_status.get("pending_vision") or 0)
        processing_vision = int(by_status.get("processing_vision") or 0)
        file_errors = int(status.get("errors") or by_status.get("error") or 0)
        queue_bits = [
            f"Vision {vision_waiting:,}"
            + (f" ({processing_vision} active)" if processing_vision else ""),
            f"RAG {rag_waiting:,}",
            f"Jobs {int(status.get('pending_jobs') or 0):,}",
        ]
        # 0 is a valid unacked count (green). Do not fall back to raw errors.
        if status.get("failed_queue_unacked") is not None:
            unacked = int(status.get("failed_queue_unacked") or 0)
        else:
            unacked = int(file_errors or 0)
        acked = int(status.get("failed_queue_acked") or 0)
        if unacked:
            queue_bits.append(f"Errors {unacked:,}")
        self._apply_failed_queue_button(unacked, acked)
        if pending_vision and processing_vision <= 1 and vision_waiting >= 100:
            queue_bits.append("vision under-parallelized?")
        self.queue_insights.set_text("Queues · " + " · ".join(queue_bits))
        self.queue_insights.set_tooltip_text(
            "Vision/RAG/job backlog from /status. "
            "Open Ops insights for idle endpoints, GPU util, and logs."
        )
        self._last_vision_waiting = vision_waiting
        self._last_rag_waiting = rag_waiting
        self.progress.set_fraction(max(0.0, min(1.0, progress / 100.0)))
        eta_seconds = status.get("eta_seconds")
        eta = format_eta(eta_seconds)
        eta_finish = format_eta_finish(eta_seconds)
        eta_vision = format_eta(status.get("eta_vision_seconds"))
        eta_rag = format_eta(status.get("eta_rag_seconds"))
        waiting_pct = float(status.get("waiting_percent") or 0)
        pending_jobs = int(status.get("pending_jobs") or 0)
        stages = status.get("progress_stages") or {}
        eta_short = f"{eta} left" if eta else "estimating ETA…"
        if eta and eta_finish:
            eta_short = f"{eta} left · {eta_finish}"

        try:
            self._endpoint_names = ollama_endpoint_display_names()
        except Exception:
            self._endpoint_names = {}

        def _ingest_endpoint_avgs(
            rows: list | None,
        ) -> tuple[dict[str, float], dict[str, float]]:
            avg_map: dict[str, float] = {}
            last_map: dict[str, float] = {}
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                url = str(row.get("url") or "").rstrip("/")
                if not url:
                    continue
                try:
                    avg_map[url] = float(row.get("avg_seconds"))
                except (TypeError, ValueError):
                    pass
                try:
                    if row.get("last_seconds") is not None:
                        last_map[url] = float(row.get("last_seconds"))
                except (TypeError, ValueError):
                    pass
            return avg_map, last_map

        vision_avgs = status.get("vision_endpoint_avgs") or []
        rag_avgs = status.get("rag_endpoint_avgs") or []
        self._vision_endpoint_avgs, self._vision_endpoint_last = _ingest_endpoint_avgs(
            vision_avgs
        )
        self._rag_endpoint_avgs, self._rag_endpoint_last = _ingest_endpoint_avgs(
            rag_avgs
        )
        avg_parts: list[str] = []
        vision_line = format_endpoint_avgs(vision_avgs, self._endpoint_names)
        if vision_line:
            avg_parts.append(f"Vision avg · {vision_line}")
        else:
            global_vision = format_avg_seconds(status.get("vision_avg_seconds"))
            if global_vision and (vision_waiting > 0 or waiting > 0):
                avg_parts.append(f"Vision avg · all {global_vision}")
        rag_line = format_endpoint_avgs(rag_avgs, self._endpoint_names)
        if rag_line:
            avg_parts.append(f"RAG avg · {rag_line}")
        else:
            global_rag = format_avg_seconds(status.get("rag_avg_seconds"))
            if global_rag and rag_waiting > 0:
                avg_parts.append(f"RAG avg · all {global_rag}")
        if avg_parts:
            self.progress_avgs.set_text("  ·  ".join(avg_parts))
            self.progress_avgs.set_tooltip_text(
                "Per-endpoint completion averages (EMA). "
                "Worker rows use vision or RAG averages based on the active role."
            )
        else:
            self.progress_avgs.set_text("")
        # Refresh worker avg/last columns now that endpoint EMAs are loaded.
        if isinstance(self._worker_activity, dict):
            self._render_workers(list(self._worker_activity.get("endpoints") or []))

        def _with_eta(label: str) -> str:
            return f"{label} · {eta_short}" if (waiting > 0 or rag_waiting > 0 or vision_waiting > 0) else label

        def _eta_bits() -> list[str]:
            bits: list[str] = []
            if eta_vision and vision_waiting:
                bits.append(f"vision ~{eta_vision}")
            if eta_rag and rag_waiting:
                bits.append(f"RAG ~{eta_rag}")
            if eta:
                bits.append(f"ETA {eta}")
            if eta_finish:
                bits.append(eta_finish)
            return bits

        if paused:
            self.progress_label.set_text(
                f"Indexing paused · {eta} when resumed" if eta else "Indexing paused"
            )
            self.progress.set_text(f"{progress:.1f}% · paused")
            bits = [
                f"{waiting} waiting",
                f"{done} complete",
                f"{total} in index",
            ]
            if vision_waiting:
                bits.append(f"{vision_waiting} vision")
            if rag_waiting:
                bits.append(f"{rag_waiting} RAG")
            bits.extend(_eta_bits())
            self.progress_detail.set_text(" · ".join(bits) + " · workers idle")
        elif waiting > 0:
            started = int(stages.get("index_started") or 0)
            vision_started = int(stages.get("vision_started") or 0)
            if vision_started > 0:
                phase = "Vision in progress"
            elif started > 0:
                phase = "Indexing in progress"
            elif vision_waiting > 0:
                phase = "Waiting for vision"
            else:
                phase = "Indexing in progress"
            self.progress_label.set_text(_with_eta(phase))
            self.progress.set_text(f"{progress:.1f}% · {eta_short}")
            bits = [
                f"{waiting} waiting ({waiting_pct:.1f}%)",
                f"{done} complete",
                f"{total} in index",
            ]
            if started + vision_started:
                bits.append(f"{started + vision_started} started")
            if vision_waiting:
                bits.append(f"{vision_waiting} vision")
            if rag_waiting:
                bits.append(f"{rag_waiting} RAG")
            if pending_jobs:
                bits.append(f"{pending_jobs} jobs")
            bits.extend(_eta_bits())
            self.progress_detail.set_text(" · ".join(bits))
        elif rag_waiting > 0:
            qd_state = str((status.get("qdrant") or {}).get("state") or "")
            if qd_state == "recovering":
                self.progress_label.set_text("RAG waiting on Qdrant recovery")
                self.progress.set_text(
                    f"{progress:.1f}% indexed · {rag_waiting} RAG queued"
                )
                detail = (
                    f"0 file waiting · {done} processed · {total} in index · "
                    f"{rag_waiting} RAG queued · Qdrant recovering"
                )
            else:
                self.progress_label.set_text(_with_eta("RAG embedding in progress"))
                self.progress.set_text(
                    f"{progress:.1f}% indexed · {rag_waiting} RAG left"
                    + (f" · {eta_short}" if eta else "")
                )
                detail = (
                    f"0 file waiting · {done} processed · {total} in index · "
                    f"{rag_waiting} RAG embedding (GPU)"
                )
                eta_extra = _eta_bits()
                if eta_extra:
                    detail += " · " + " · ".join(eta_extra)
            self.progress_detail.set_text(detail)
        else:
            self.progress_label.set_text("Index idle")
            self.progress.set_text(f"{progress:.1f}% done")
            self.progress_detail.set_text(f"0 waiting · {done} processed · {total} in index")
        return False

    def _on_pause_clicked(self, *_args) -> None:
        if self._pause_busy or self._pause_target is not None:
            return
        want_paused = not self._indexing_paused
        label = "Pause" if want_paused else "Resume"
        # Hold the yellow transitional label until status confirms the new state.
        self._pause_target = want_paused
        self._apply_pause_button(want_paused, busy=True)

        def done(data, err) -> bool:
            if err:
                self._pause_target = None
                self._apply_pause_button(self._indexing_paused, busy=False)
                self.notify(f"{label} indexing failed: {err}")
            else:
                units = (data or {}).get("units") or {}
                active = sum(1 for state in units.values() if state == "active")
                if self._pause_target is None:
                    # /status already confirmed while systemctl was finishing.
                    self._apply_pause_button(self._indexing_paused, busy=False)
                else:
                    # Keep Starting…/Stopping… until /status agrees.
                    self._apply_pause_button(want_paused, busy=True)
                if want_paused:
                    self.notify(
                        f"Indexing paused · stopped {len(units) or 3} indexer service(s)"
                    )
                else:
                    self.notify(
                        f"Indexing resumed · {active}/{len(units) or 3} indexer(s) active"
                    )
                self._poll_status()
                self._poll_workers()
            return False

        run_bg(
            lambda: self.client.request(
                "POST",
                "/file-api/ops/indexing",
                json_body={"paused": want_paused},
                timeout=200,
            ),
            done,
        )

    def _search_limit(self) -> int:
        if self.use_result_cap.get_active():
            try:
                limit = int(self.cfg.get("search_result_limit") or DEFAULT_SEARCH_RESULT_LIMIT)
            except (TypeError, ValueError):
                limit = DEFAULT_SEARCH_RESULT_LIMIT
            return max(1, min(ALL_RESULTS_LIMIT, limit))
        return ALL_RESULTS_LIMIT

    def submit_search(self) -> None:
        query = self._ask_buffer_text()
        if not query:
            self.notify("Nothing to search")
            return
        self.results_meta.set_text("Searching…")
        self.open_results_btn.set_sensitive(False)
        self.view_search_context_btn.set_sensitive(False)
        self.search_context = ""
        self._last_search_query = query
        mode = self._mode_value(self.ask_mode, ask=False)
        scope = "fleet" if self.ask_scope.get_selected() == 1 else "local"
        rank = self.rank.get_active()
        limit = self._search_limit()

        def work():
            return self.client.request(
                "GET",
                "/file-api/search",
                query={
                    "q": query,
                    "mode": mode,
                    "scope": scope,
                    "rank": str(rank).lower(),
                    "limit": limit,
                    # Context is built on demand via View context (keeps search snappy).
                    "build_context": "false",
                    "restrict_path": self.ask_path_scope or None,
                },
                timeout=900 if limit > 1000 else (180 if limit > 100 else 90),
            )

        run_bg(work, self._show_search)

    def _show_search(self, data, err) -> bool:
        if err or not data:
            self.results_meta.set_text(f"Search failed: {err}")
            self.open_results_btn.set_sensitive(False)
            self.view_search_context_btn.set_sensitive(False)
            return False
        rows = data.get("results") or []
        self.search_context = data.get("context") or data.get("assembled_context") or ""
        capped = "capped" if self.use_result_cap.get_active() else "all"
        ctx_note = f" · {len(self.search_context)} context chars" if self.search_context else ""
        self._fill_results(
            rows,
            f"{len(rows)} results · mode {data.get('mode')} · {capped}{ctx_note}",
        )
        self.view_search_context_btn.set_sensitive(bool(self.search_context) or bool(rows))
        return False

    def view_search_context(self, *_args) -> None:
        if self.search_context:
            show_context_dialog(
                self,
                self.search_context,
                title="Search context window",
                subtitle=f"Query: {self._last_search_query or '(none)'} · {len(self.search_context)} characters",
            )
            return
        query = self._ask_buffer_text() or self._last_search_query
        if not query:
            self.notify("Run a search first")
            return
        self.notify("Building context…")
        mode = self._mode_value(self.ask_mode, ask=False)
        rank = self.rank.get_active()
        limit = min(self._search_limit(), 50)

        def work():
            return self.client.request(
                "GET",
                "/file-api/search",
                query={
                    "q": query,
                    "mode": mode,
                    "rank": str(rank).lower(),
                    "limit": limit,
                    "build_context": "true",
                    "restrict_path": self.ask_path_scope or None,
                },
                timeout=180,
            )

        def done(data, err) -> bool:
            if err or not data:
                self.notify(f"Context failed: {err or 'no result'}")
                return False
            context = data.get("context") or data.get("assembled_context") or ""
            self.search_context = context
            self.view_search_context_btn.set_sensitive(True)
            show_context_dialog(
                self,
                context,
                title="Search context window",
                subtitle=f"Query: {query} · {len(context)} characters",
            )
            return False

        run_bg(work, done)

    def _fill_results(self, rows: list[dict], meta: str) -> None:
        self.results = rows
        shown = rows[:UI_RESULTS_DISPLAY_CAP]
        if rows and len(rows) > UI_RESULTS_DISPLAY_CAP:
            meta = (
                f"{meta} · showing first {UI_RESULTS_DISPLAY_CAP} "
                f"(Open results folder has all {len(rows)})"
            )
        self.results_meta.set_text(meta)
        self.open_results_btn.set_sensitive(bool(rows))
        if hasattr(self, "view_search_context_btn"):
            self.view_search_context_btn.set_sensitive(
                bool(self.search_context) or bool(rows)
            )
        self._clear_list(self.results_box)
        if not rows:
            if meta:
                self.results_box.append(self._plain_row("No matches."))
            self._show_empty_detail()
            return
        for item in shown:
            self.results_box.append(self._result_row(item))

    def _plain_row(self, text: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow(selectable=False)
        label = Gtk.Label(label=text, xalign=0, margin_top=8, margin_bottom=8, margin_start=12, margin_end=12)
        row.set_child(label)
        return row

    def _result_row(self, item: dict) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(8)
        box.set_margin_bottom(8)
        box.set_margin_start(12)
        box.set_margin_end(12)
        host_tag = f"[{item['host_name']}] " if item.get("host_name") else ""
        name = Gtk.Label(label=host_tag + (item.get("filename") or "(unnamed)"), xalign=0)
        name.add_css_class("heading")
        path = Gtk.Label(label=item.get("path") or "", xalign=0, wrap=True, selectable=True)
        path.add_css_class("caption")
        path.add_css_class("dim-label")
        summary = Gtk.Label(
            label=item.get("summary") or item.get("snippet") or "No summary yet.",
            xalign=0,
            wrap=True,
        )
        chips = Gtk.Box(spacing=6)
        for source in item.get("sources") or []:
            chips.append(self._chip(str(source)))
        if item.get("content_type"):
            chips.append(self._chip(str(item["content_type"])))
        if item.get("modified_time"):
            chips.append(self._chip(str(item["modified_time"])))
        if item.get("selected"):
            chips.append(self._chip("selected"))
        box.append(name)
        box.append(path)
        box.append(summary)
        box.append(chips)
        if item.get("path") or item.get("host_path"):
            open_btn = Gtk.Button(label="Open on host")
            open_btn.set_halign(Gtk.Align.START)
            open_btn.connect("clicked", lambda _b, current=item: self.open_file(current))
            box.append(open_btn)
        # Skip list thumbs when the full hit set is large (Open results folder still
        # has everything; detail pane loads a thumb on select).
        if (
            is_image(item)
            and item.get("id")
            and len(self.results) <= UI_RESULTS_DISPLAY_CAP
        ):
            picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
            picture.set_size_request(-1, 96)
            thumb = Gtk.Button()
            thumb.set_child(picture)
            thumb.set_tooltip_text("Open on host")
            thumb.connect("clicked", lambda _b, current=item: self.open_file(current))
            box.prepend(thumb)
            self._load_thumb(item["id"], picture)
        row.set_child(box)
        return row

    def _chip(self, text: str) -> Gtk.Widget:
        label = Gtk.Label(label=text)
        label.add_css_class("caption")
        label.add_css_class("chip")
        return label

    def _load_thumb(self, file_id, picture: Gtk.Picture) -> None:
        def work():
            data, _ctype = self.client.bytes(f"/file-api/files/{quote(str(file_id))}/content", timeout=20)
            return data

        def done(data, err):
            if err or not data:
                return False
            try:
                picture.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
            except GLib.Error:
                pass
            return False

        run_bg(work, done)

    def _clear_list(self, box: Gtk.ListBox) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _on_result_selected(self, _box, row) -> None:
        if row is None:
            return
        index = row.get_index()
        if index < 0 or index >= len(self.results):
            return
        item = self.results[index]
        self.render_detail(item)
        if item.get("id"):
            run_bg(
                lambda: self.client.request("GET", f"/file-api/files/{item['id']}", timeout=20),
                lambda data, err, item=item: self._merge_detail(item, data, err),
            )

    def _merge_detail(self, item, data, err) -> bool:
        if err or not data:
            return False
        item.update(data)
        self.render_detail(item)
        return False

    def _show_empty_detail(self) -> None:
        child = self.detail.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.detail.remove(child)
            child = nxt
        label = Gtk.Label(label="Select a result to inspect metadata.", xalign=0)
        label.add_css_class("dim-label")
        self.detail.append(label)

    def render_detail(self, item: dict) -> None:
        child = self.detail.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.detail.remove(child)
            child = nxt
        title = Gtk.Label(label=item.get("filename") or "(unnamed)", xalign=0, wrap=True)
        title.add_css_class("title-2")
        self.detail.append(title)
        if is_image(item) and item.get("id"):
            picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, can_shrink=True)
            picture.set_size_request(-1, 180)
            thumb = Gtk.Button()
            thumb.set_child(picture)
            thumb.set_halign(Gtk.Align.START)
            thumb.set_tooltip_text("Open on host")
            thumb.connect("clicked", lambda *_: self.open_file(item))
            self.detail.append(thumb)
            self._load_thumb(item["id"], picture)
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        fs = item.get("fs") or {}
        owner = "—"
        if fs.get("owner") is not None:
            owner = str(fs.get("owner"))
            if fs.get("uid") is not None:
                owner += f" (uid {fs['uid']})"
        group = "—"
        if fs.get("group") is not None:
            group = str(fs.get("group"))
            if fs.get("gid") is not None:
                group += f" (gid {fs['gid']})"
        perms = f"{fs.get('permissions') or '—'} {fs.get('mode_octal') or ''}".strip()
        size_label = format_bytes(item.get("size"))
        disk_size = fs.get("size_bytes")
        if disk_size is not None and disk_size != item.get("size"):
            size_label += f" · disk {format_bytes(disk_size)}"
        rag = item.get("rag_status") or "—"
        qdrant_id = item.get("qdrant_document_id")
        if qdrant_id:
            rag = f"{rag} · {str(qdrant_id)[:24]}…"
        prompts = (
            f"summary {item.get('summary_prompt_version') or '—'} · "
            f"vision {item.get('vision_prompt_version') or '—'}"
        )
        entities = item.get("visual_entities") or []
        entity_text = (
            "\n".join(
                f"{ent.get('entity_id') or '?'} ({ent.get('kind') or '?'})"
                + (f" — {ent['label']}" if ent.get("label") else "")
                for ent in entities
            )
            or "—"
        )
        rows = [
            ("Path", item.get("path") or "—"),
            ("Host path", item.get("host_path") or "—"),
            ("Type", item.get("content_type") or item.get("mime_type") or "—"),
            ("Size", size_label),
            ("Owner", owner),
            ("Group", group),
            ("Rights", perms or "—"),
            ("Access", access_bits(fs)),
            ("Disk mtime", fs.get("mtime") or "—"),
            ("Indexed mtime", item.get("modified_time") or "—"),
            ("Document date", item.get("document_date") or "—"),
            ("Status", item.get("processing_status") or "—"),
            ("Error", item.get("processing_error") or "—"),
            ("RAG", rag),
            ("Sources", ", ".join(item.get("sources") or []) or "—"),
            ("Relevance", item.get("relevance_score")),
            ("SHA-256", item.get("sha256") or "—"),
            ("Indexed at", item.get("indexed_at") or "—"),
            ("Updated at", item.get("updated_at") or "—"),
            ("Prompts", prompts),
            ("Tags", ", ".join(visible_tags(item.get("tags"))) or "—"),
            ("Entities", entity_text),
        ]
        for index, (key, value) in enumerate(rows):
            key_label = Gtk.Label(label=key, xalign=0)
            key_label.add_css_class("dim-label")
            val = Gtk.Label(label=str(value if value is not None else "—"), xalign=0, wrap=True, selectable=True)
            val.set_hexpand(True)
            grid.attach(key_label, 0, index, 1, 1)
            grid.attach(val, 1, index, 1, 1)
        self.detail.append(grid)
        summary = Gtk.Label(
            label=item.get("summary") or item.get("image_description") or "No summary.",
            xalign=0,
            wrap=True,
            selectable=True,
        )
        self.detail.append(summary)
        fact_title = Gtk.Label(label="Fact card", xalign=0)
        fact_title.add_css_class("heading")
        fact = Gtk.Label(
            label=(item.get("fact_card") or "").strip() or "(no fact card)",
            xalign=0,
            wrap=True,
            selectable=True,
        )
        self.detail.append(fact_title)
        self.detail.append(fact)
        actions = Gtk.Box(spacing=8)
        actions.set_margin_top(8)
        for label, handler in (
            ("Open on host", lambda: self.open_file(item)),
            ("Show in folder", lambda: self.reveal(item)),
            ("Copy path", lambda: self.copy_text(item.get("host_path") or item.get("path") or "")),
            ("Refresh metadata", lambda: self.refresh_meta(item)),
            ("Reprocess", lambda: self.reprocess(item)),
            ("Similar files", lambda: self.similar(item)),
            ("Extracted text", lambda: self.show_text(item)),
        ):
            button = Gtk.Button(label=label)
            button.connect("clicked", lambda _b, fn=handler: fn())
            actions.append(button)
        rag_path = str(item.get("host_path") or item.get("path") or "").strip()
        include_btn = Gtk.Button(label="Included in AIFS services")
        exclude_btn = Gtk.Button(label="Excluded in AIFS services")
        include_btn.connect(
            "clicked",
            lambda _b, path=rag_path, inc=include_btn, exc=exclude_btn: self.set_rag_exclusion(
                path, False, inc, exc
            ),
        )
        exclude_btn.connect(
            "clicked",
            lambda _b, path=rag_path, inc=include_btn, exc=exclude_btn: self.set_rag_exclusion(
                path, True, inc, exc
            ),
        )
        actions.append(include_btn)
        actions.append(exclude_btn)
        self.detail.append(actions)
        if rag_path:
            self._refresh_rag_exclusion_buttons(rag_path, include_btn, exclude_btn)

    def open_file(self, item: dict) -> None:
        candidates = []
        for key in ("host_path", "path"):
            value = str(item.get(key) or "").strip()
            if value and value not in candidates:
                candidates.append(value)
        if not candidates:
            self.notify("No path available for this result")
            return

        # Prefer opening from this desktop session — the systemd desktop-agent
        # historically used DISPLAY=:0 / root and returned "opened" while nothing
        # appeared on the user's :1 session.
        for path in candidates:
            local = path[6:] if path.startswith("/host/") else path
            if os.path.isfile(local):
                try:
                    subprocess.Popen(["xdg-open", local], start_new_session=True)
                    self.notify(f"Opening {os.path.basename(local)}")
                    return
                except OSError as exc:
                    self.notify(f"Open failed: {exc}")
                    return

        path = candidates[0]

        def work():
            return self.client.request("POST", "/file-api/open", json_body={"path": path}, timeout=20)

        def done(data, err):
            if err:
                self.notify(f"Open failed: {err}")
            else:
                self.notify(f"Opened on host: {(data or {}).get('path') or item.get('filename') or 'file'}")
            return False

        run_bg(work, done)

    def reveal(self, item: dict) -> None:
        candidates: list[str] = []
        for key in ("host_path", "path"):
            value = str(item.get(key) or "").strip()
            if value and value not in candidates:
                candidates.append(value)
        for path in candidates:
            local = path[6:] if path.startswith("/host/") else path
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
        self.notify("Host folder is not available on this machine")

    def _apply_failed_queue_button(self, unacked: int, acked: int = 0) -> None:
        unacked = max(0, int(unacked or 0))
        acked = max(0, int(acked or 0))
        for cls in ("failed-queue-ok", "failed-queue-fail"):
            self.failed_queue_btn.remove_css_class(cls)
        if unacked:
            self.failed_queue_btn.set_label(f"Failed queue ({unacked:,})")
            self.failed_queue_btn.add_css_class("failed-queue-fail")
            tip = f"{unacked:,} unacknowledged failure(s)"
        else:
            self.failed_queue_btn.set_label("Failed queue")
            self.failed_queue_btn.add_css_class("failed-queue-ok")
            tip = "No unacknowledged failures"
        if acked:
            tip = f"{tip} · {acked:,} acknowledged"
        tip = (
            f"{tip}. Open to reprocess, acknowledge items that cannot be fixed, "
            "or show file locations."
        )
        self.failed_queue_btn.set_tooltip_text(tip)

    @staticmethod
    def _unique_symlink_name(dest_dir: str, filename: str, used: set[str]) -> str:
        base = os.path.basename(filename) or "file"
        name, ext = os.path.splitext(base)
        candidate = base
        n = 2
        while candidate.lower() in used or os.path.lexists(os.path.join(dest_dir, candidate)):
            candidate = f"{name}__{n}{ext}"
            n += 1
        used.add(candidate.lower())
        return candidate

    def open_results_folder(self) -> None:
        rows = list(self.results or [])
        if not rows:
            self.notify("No search results to open")
            return

        def work():
            dest = tempfile.mkdtemp(prefix="marvinos-search-")
            used: set[str] = set()
            linked = 0
            skipped = 0
            for item in rows:
                target = (item.get("host_path") or item.get("path") or "").strip()
                if not target or not os.path.lexists(target):
                    skipped += 1
                    continue
                name = self._unique_symlink_name(
                    dest,
                    item.get("filename") or os.path.basename(target) or "file",
                    used,
                )
                try:
                    os.symlink(target, os.path.join(dest, name))
                    linked += 1
                except OSError:
                    skipped += 1
            return {"dir": dest, "linked": linked, "skipped": skipped}

        def done(data, err) -> bool:
            if err or not data:
                self.notify(f"Open results folder failed: {err}")
                return False
            dest = data.get("dir") or ""
            linked = int(data.get("linked") or 0)
            skipped = int(data.get("skipped") or 0)
            if linked <= 0:
                self.notify("No reachable local paths to link")
                return False
            try:
                subprocess.Popen(["xdg-open", dest], start_new_session=True)
            except OSError as exc:
                self.notify(f"Linked {linked} files in {dest}, but open failed: {exc}")
                return False
            note = f"Opened {linked} linked results"
            if skipped:
                note += f" ({skipped} skipped)"
            self.notify(f"{note} · {dest}")
            return False

        run_bg(work, done)

    def copy_text(self, text: str) -> None:
        if not text:
            self.notify("Nothing to copy")
            return
        self.get_clipboard().set(text)
        self.notify("Copied")

    def refresh_meta(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return
        run_bg(
            lambda: self.client.request("GET", f"/file-api/files/{item['id']}"),
            lambda data, err: self._refreshed(item, data, err),
        )

    def _refreshed(self, item, data, err) -> bool:
        if err or not data:
            self.notify(f"Metadata failed: {err}")
            return False
        item.update(data)
        self.render_detail(item)
        self.notify("Metadata refreshed")
        return False

    def _apply_rag_membership(
        self, included: bool, include_btn: Gtk.Button, exclude_btn: Gtk.Button
    ) -> None:
        include_btn.set_label("✓ Included in AIFS services" if included else "Included in AIFS services")
        exclude_btn.set_label("Excluded in AIFS services" if included else "✓ Excluded in AIFS services")
        include_btn.set_sensitive(not included)
        exclude_btn.set_sensitive(included)

    def _refresh_rag_exclusion_buttons(
        self, path: str, include_btn: Gtk.Button, exclude_btn: Gtk.Button
    ) -> None:
        def done(data, err) -> bool:
            if err or not isinstance(data, dict):
                include_btn.set_sensitive(True)
                exclude_btn.set_sensitive(True)
                return False
            self._apply_rag_membership(bool(data.get("included")), include_btn, exclude_btn)
            return False

        include_btn.set_sensitive(False)
        exclude_btn.set_sensitive(False)
        run_bg(
            lambda: self.client.request(
                "GET",
                "/file-api/ops/exclusions",
                query={"path": path},
                timeout=20,
            ),
            done,
        )

    def set_rag_exclusion(
        self,
        path: str,
        exclude: bool,
        include_btn: Gtk.Button,
        exclude_btn: Gtk.Button,
    ) -> None:
        if not path:
            self.notify("No path available for this result")
            return
        include_btn.set_sensitive(False)
        exclude_btn.set_sensitive(False)

        def done(data, err) -> bool:
            if err or not isinstance(data, dict):
                self.notify(f"RAG exclusion failed: {err or 'no data'}")
                self._refresh_rag_exclusion_buttons(path, include_btn, exclude_btn)
                return False
            blocked = data.get("blocked") or []
            cover = ""
            if blocked and isinstance(blocked[0], dict):
                cover = str(blocked[0].get("covered_by") or "")
            changed = data.get("changed") or []
            if exclude:
                self.notify(
                    "Excluded from RAG"
                    + (" · indexing is paused" if data.get("indexing_paused") else "")
                )
            elif cover:
                self.notify(f"Still excluded by {cover}")
            elif changed:
                self.notify(
                    "Included in RAG"
                    + (" · indexing is paused" if data.get("indexing_paused") else "")
                )
            else:
                self.notify("Already included in RAG")
            self._refresh_rag_exclusion_buttons(path, include_btn, exclude_btn)
            return False

        run_bg(
            lambda: self.client.request(
                "POST",
                "/file-api/ops/exclusions/path",
                json_body={"path": path, "excluded": exclude, "restart_indexers": True},
                timeout=180,
            ),
            done,
        )

    def reprocess(self, item: dict) -> None:
        path = item.get("path")
        if not path:
            self.notify("No path to reprocess")
            return
        run_bg(
            lambda: self.client.request("POST", "/file-api/ops/reprocess", json_body={"path": path}),
            lambda data, err: self._queued("Reprocess", data, err),
        )

    def similar(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return
        run_bg(
            lambda: self.client.request("GET", f"/file-api/files/{item['id']}/similar-entities", query={"limit": 25}),
            self._show_similar,
        )

    def _show_similar(self, data, err) -> bool:
        if err or not data:
            self.notify(f"Similar files failed: {err}")
            return False
        rows = data.get("results") or []
        self._fill_results(rows, f"{len(rows)} files sharing visual entities")
        return False

    def show_text(self, item: dict) -> None:
        if not item.get("id"):
            self.notify("No indexed id for this result")
            return

        def done(data, err):
            if err or not data:
                self.notify(f"Text failed: {err}")
                return False
            self._text_dialog(item.get("filename") or "Extracted text", data.get("text") or "")
            return False

        run_bg(lambda: self.client.request("GET", f"/file-api/files/{item['id']}/text"), done)

    def _text_dialog(self, title: str, text: str) -> None:
        window = Adw.Window(transient_for=self, modal=True, title=title, default_width=720, default_height=520)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Adw.HeaderBar())
        view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True)
        view.get_buffer().set_text(text or "(no extracted text)")
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(view)
        box.append(scroll)
        window.set_content(box)
        window.present()

    def _queued(self, label, data, err) -> bool:
        if err:
            self.notify(f"{label} failed: {err}")
        else:
            self.notify(f"{label} queued")
        return False

    def _on_rebuild_action(self, _action, param) -> None:
        mode = param.get_string() if param else "fsi"
        dialog = Adw.MessageDialog.new(
            self,
            f"Rebuild {mode}?",
            "Queues indexer work. Existing files stay on disk.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", "Rebuild")
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def responded(_dlg, response):
            if response == "ok":
                run_bg(
                    lambda: self.client.request("POST", "/file-api/ops/rebuild", json_body={"mode": mode}),
                    lambda data, err: self._queued(f"Rebuild ({mode})", data, err),
                )

        dialog.connect("response", responded)
        dialog.present()

    def _apply_pause_button(self, paused: bool, *, busy: bool | None = None) -> None:
        if busy is None:
            busy = bool(getattr(self, "_pause_busy", False))
        self._pause_busy = bool(busy)
        for cls in (
            "pause-indexing-run",
            "pause-indexing-paused",
            "pause-indexing-busy",
        ):
            self.pause_btn.remove_css_class(cls)
        if self._pause_busy:
            # paused=True means we are stopping; False means we are starting.
            self.pause_btn.set_label(
                "Stopping indexing…" if paused else "Starting indexing…"
            )
            self.pause_btn.set_sensitive(False)
            self.pause_btn.add_css_class("pause-indexing-busy")
            self.pause_btn.set_tooltip_text(
                "Stopping indexer services…"
                if paused
                else "Starting indexer services…"
            )
            return
        self.pause_btn.set_sensitive(True)
        self.pause_btn.set_label("Resume indexing" if paused else "Pause indexing")
        if paused:
            self.pause_btn.add_css_class("pause-indexing-paused")
            tip = (
                "Indexing is paused (red). Click to resume FS / RAG / vision indexers."
            )
        else:
            self.pause_btn.add_css_class("pause-indexing-run")
            tip = (
                "Indexing is running (green). Click to pause FS / RAG / vision indexers."
            )
        self.pause_btn.set_tooltip_text(tip)

    def _apply_ops_health_button(self, assessment: str) -> None:
        assessment = str(assessment or "ok")
        for cls in ("ops-health-ok", "ops-health-warn", "ops-health-fail"):
            self.ops_btn.remove_css_class(cls)
        if assessment == "ok":
            self.ops_btn.add_css_class("ops-health-ok")
            tip = "Service logs look healthy (no recent warnings/errors)"
        elif assessment == "warning":
            self.ops_btn.add_css_class("ops-health-warn")
            tip = "Warnings found in service logs — click for a summary"
        else:
            self.ops_btn.add_css_class("ops-health-fail")
            tip = "Errors found in service logs — click for a summary"
        summary = ""
        if isinstance(self._ops_log_health, dict):
            summary = str(self._ops_log_health.get("summary") or "").strip()
        if summary:
            tip = f"{tip}. {summary}"
        self.ops_btn.set_tooltip_text(tip)

    def _poll_ops_log_health(self) -> bool:
        def work():
            return self.client.request(
                "GET", "/file-api/system/ops-log-health", timeout=60
            )

        def done(data, err) -> bool:
            if err or not isinstance(data, dict):
                self._ops_log_health = {
                    "assessment": "error",
                    "summary": f"Log health scan failed: {err or 'no data'}",
                    "samples": [],
                }
                self._apply_ops_health_button("error")
                return False
            self._ops_log_health = data
            self._apply_ops_health_button(str(data.get("assessment") or "ok"))
            return False

        run_bg(work, done)
        return True

    def show_ops_insights(self) -> None:
        def fetch_insights() -> dict:
            return self.client.request("GET", "/file-api/system/ops-insights", timeout=45)

        def fetch_log_health() -> dict:
            return self.client.request(
                "GET", "/file-api/system/ops-log-health", timeout=60
            )

        def fetch_log(name: str) -> dict:
            return self.client.request(
                "GET",
                "/file-api/system/logs",
                query={"name": name, "lines": "300"},
                timeout=30,
            )

        dialog = show_ops_dialog(
            self,
            fetch_insights=fetch_insights,
            fetch_log=fetch_log,
            notify=self.notify,
            ask_chat=self.ask_chat_about_failure,
        )
        focus_health = str(
            (self._ops_log_health or {}).get("assessment") or "ok"
        ) in {"warning", "error"}
        if isinstance(self._ops_log_health, dict) and self._ops_log_health:
            dialog.apply_log_health(self._ops_log_health, focus=focus_health)

        def on_refresh(*_a) -> None:
            dialog.refresh_btn.set_sensitive(False)

            def done(data, err) -> bool:
                dialog.refresh_btn.set_sensitive(True)
                if err or not data:
                    self.notify(f"Ops insights failed: {err or 'no data'}")
                    return False
                dialog.apply_insights(data)
                return False

            def health_done(data, err) -> bool:
                if err or not isinstance(data, dict):
                    return False
                self._ops_log_health = data
                self._apply_ops_health_button(str(data.get("assessment") or "ok"))
                dialog.apply_log_health(
                    data,
                    focus=str(data.get("assessment") or "ok") in {"warning", "error"},
                )
                return False

            run_bg(fetch_insights, done)
            run_bg(fetch_log_health, health_done)

        def on_load_log(*_a) -> None:
            name = dialog.selected_log_name()
            dialog.load_log_btn.set_sensitive(False)

            def done(data, err) -> bool:
                dialog.load_log_btn.set_sensitive(True)
                if err or not data:
                    self.notify(f"Log load failed: {err or 'no data'}")
                    return False
                dialog.apply_log(data)
                return False

            run_bg(lambda: fetch_log(name), done)

        def on_clear_health(*_a) -> None:
            dialog.clear_health_btn.set_sensitive(False)

            def work():
                return self.client.request(
                    "POST", "/file-api/system/ops-log-health/clear", timeout=60
                )

            def done(data, err) -> bool:
                dialog.clear_health_btn.set_sensitive(True)
                if err or not isinstance(data, dict):
                    self.notify(f"Clear ops log health failed: {err or 'no data'}")
                    return False
                self._ops_log_health = data
                self._apply_ops_health_button(str(data.get("assessment") or "ok"))
                dialog.apply_log_health(data, focus=True)
                self.notify(
                    data.get("summary")
                    or "Ops warnings/errors cleared; only new ones will re-arm"
                )
                return False

            run_bg(work, done)

        dialog.refresh_btn.connect("clicked", on_refresh)
        dialog.load_log_btn.connect("clicked", on_load_log)
        dialog.clear_health_btn.connect("clicked", on_clear_health)
        on_refresh()

    def _apply_drive_health_button(self, assessment: str) -> None:
        assessment = str(assessment or "unavailable")
        self._drive_health_assessment = assessment
        for cls in ("drive-health-ok", "drive-health-warn", "drive-health-fail"):
            self.drives_btn.remove_css_class(cls)
        if assessment == "passed":
            self.drives_btn.add_css_class("drive-health-ok")
            tip = "All drives look healthy"
        elif assessment == "warning":
            self.drives_btn.add_css_class("drive-health-warn")
            tip = "At least one drive has a non-critical SMART warning"
        else:
            self.drives_btn.add_css_class("drive-health-fail")
            tip = "Drive health problem or SMART unavailable"
        self.drives_btn.set_tooltip_text(tip)

    def _poll_drive_health(self) -> bool:
        def work():
            return self.client.request(
                "GET", "/file-api/system/drive-health", timeout=60
            )

        def done(data, err) -> bool:
            if err or not isinstance(data, dict):
                self._apply_drive_health_button("unavailable")
                return False
            worst = str(data.get("worst_assessment") or "passed")
            self._apply_drive_health_button(worst)
            return False

        run_bg(work, done)
        return True

    def show_fs_health(self) -> None:
        def poll(done) -> None:
            def work():
                return self.client.request(
                    "GET", "/file-api/ops/fs-health-scan", timeout=30
                )

            run_bg(work, lambda data, err: done(data, err) or False)

        def start() -> None:
            def work():
                return self.client.request(
                    "POST", "/file-api/ops/fs-health-scan", timeout=30
                )

            def started(data, err) -> bool:
                if err:
                    self.notify(f"Could not start file system health scan: {err}")
                return False

            run_bg(work, started)

        show_fs_health_dialog(self, on_start=start, poll=poll)

    def _apply_snapshots_button(self, supported: bool, reason: str = "") -> None:
        self._snapshots_supported = bool(supported)
        self.snapshots_btn.set_sensitive(True)
        if supported:
            self.snapshots_btn.set_tooltip_text(
                "Create, browse, restore, and schedule btrfs snapshots of this system"
            )
            self.snapshots_btn.remove_css_class("dim-label")
        else:
            self.snapshots_btn.set_tooltip_text(
                reason or "Snapshots need a btrfs root filesystem."
            )
            self.snapshots_btn.add_css_class("dim-label")

    def _poll_snapshots_cap(self) -> bool:
        def work():
            return self.client.request("GET", "/file-api/ops/snapshots", timeout=20)

        def done(data, err) -> bool:
            if isinstance(data, dict):
                cap = data.get("capability") if isinstance(data.get("capability"), dict) else {}
                self._apply_snapshots_button(
                    bool(cap.get("supported")),
                    str(cap.get("reason") or ""),
                )
            return False

        run_bg(work, done)
        return True

    def ask_chat_about_failure(self, unit: str = "") -> None:
        cmd = ["marvinos-chat", "--diagnose"]
        if unit:
            cmd.append(unit)
        try:
            subprocess.Popen(cmd)
        except OSError as exc:
            self.notify(f"Could not open Chat: {exc}")

    def show_disk_space(self) -> None:
        def load(home_only: bool, done) -> None:
            def work():
                return self.client.request(
                    "GET",
                    "/file-api/ops/disk-space",
                    query={"home": "1" if home_only else "0"},
                    timeout=45,
                )

            def finished(data, err) -> bool:
                done(data, err)
                return False

            run_bg(work, finished)

        show_disk_space_dialog(self, load=load, notify=self.notify)

    def show_update(self) -> None:
        def work():
            return self.client.request("GET", "/file-api/ops/update/status", timeout=20)

        def done(data, err) -> bool:
            status = data if isinstance(data, dict) else {}
            if err:
                self.notify(f"Update status unavailable: {err}")
            show_update_dialog(
                self,
                status,
                notify=self.notify,
                open_snapshots=self.show_snapshots,
            )
            return False

        run_bg(work, done)

    def show_snapshots(self) -> None:
        def load(done) -> None:
            def work():
                return self.client.request("GET", "/file-api/ops/snapshots", timeout=30)

            def finished(data, err) -> bool:
                if isinstance(data, dict):
                    cap = data.get("capability") if isinstance(data.get("capability"), dict) else {}
                    self._apply_snapshots_button(
                        bool(cap.get("supported")),
                        str(cap.get("reason") or ""),
                    )
                done(data, err)
                return False

            run_bg(work, finished)

        def create(comment: str) -> None:
            def work():
                return self.client.request(
                    "POST",
                    "/file-api/ops/snapshots",
                    json_body={"comment": comment},
                    timeout=30,
                )

            def started(data, err) -> bool:
                if err:
                    self.notify(f"Could not create snapshot: {err}")
                return False

            run_bg(work, started)

        def delete(snap_id: str) -> None:
            def work():
                return self.client.request(
                    "DELETE",
                    f"/file-api/ops/snapshots/{snap_id}",
                    timeout=60,
                )

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not delete snapshot: {err}")
                return False

            run_bg(work, done)

        def prune() -> None:
            def work():
                return self.client.request(
                    "POST", "/file-api/ops/snapshots/prune", timeout=60
                )

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not prune snapshots: {err}")
                return False

            run_bg(work, done)

        def save_config(payload: dict) -> None:
            def work():
                return self.client.request(
                    "POST",
                    "/file-api/ops/snapshots/config",
                    json_body=payload,
                    timeout=30,
                )

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not save snapshot schedule: {err}")
                else:
                    self.notify("Snapshot schedule saved")
                return False

            run_bg(work, done)

        def restore(snap_id: str) -> None:
            def work():
                return self.client.request(
                    "POST",
                    f"/file-api/ops/snapshots/{snap_id}/restore",
                    timeout=30,
                )

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not restore snapshot: {err}")
                else:
                    self.notify("Restore started. Reboot when the dialog says it is ready.")
                return False

            run_bg(work, done)

        def browse(snap_id: str, path: str, done) -> None:
            def work():
                return self.client.request(
                    "GET",
                    f"/file-api/ops/snapshots/{snap_id}/browse",
                    query={"path": path},
                    timeout=30,
                )

            def finished(data, err) -> bool:
                done(data, str(err) if err else None)
                return False

            run_bg(work, finished)

        def restore_file(snap_id: str, path: str, dest: str, overwrite: bool, done) -> None:
            def work():
                return self.client.request(
                    "POST",
                    f"/file-api/ops/snapshots/{snap_id}/restore-file",
                    json_body={"path": path, "dest": dest, "overwrite": bool(overwrite)},
                    timeout=300,
                )

            def finished(data, err) -> bool:
                done(data, str(err) if err else None)
                return False

            run_bg(work, finished)

        def send(snap_id: str, peer_id: str, incremental: bool) -> None:
            def work():
                return self.client.request(
                    "POST",
                    f"/file-api/ops/snapshots/{snap_id}/send",
                    json_body={"peer_id": peer_id, "incremental": bool(incremental)},
                    timeout=30,
                )

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not send snapshot: {err}")
                else:
                    self.notify("Snapshot send started")
                return False

            run_bg(work, done)

        show_snapshots_dialog(
            self,
            load=load,
            create=create,
            delete=delete,
            prune=prune,
            save_config=save_config,
            restore=restore,
            browse=browse,
            restore_file=restore_file,
            send=send,
        )

    def show_drive_health(self) -> None:
        def silence_warning(drive: dict, problem: dict) -> None:
            body = {
                "serial": drive.get("serial") or "",
                "name": drive.get("name") or "",
                "model": drive.get("model") or "",
                "problem_id": problem.get("problem_id") or "",
                "count": int(problem.get("count") or 0),
            }

            def work():
                return self.client.request(
                    "POST",
                    "/file-api/system/drive-health/silence",
                    json_body=body,
                    timeout=60,
                )

            def done(data, err) -> bool:
                if err or not isinstance(data, dict):
                    self.notify(f"Could not silence warning: {err or 'no data'}")
                    return False
                self.notify("Warning silenced until its counter rises")
                health = data.get("drive_health") if isinstance(data.get("drive_health"), dict) else None
                if health:
                    dialog.apply_data(health)
                    self._apply_drive_health_button(
                        str(health.get("worst_assessment") or "passed")
                    )
                else:
                    on_refresh()
                return False

            run_bg(work, done)

        dialog = show_drive_health_dialog(self, on_silence=silence_warning)

        def fetch() -> dict:
            return self.client.request(
                "GET",
                "/file-api/system/drive-health",
                query={"refresh": "1"},
                timeout=60,
            )

        def on_refresh(*_a) -> None:
            dialog.set_busy(True)

            def done(data, err) -> bool:
                dialog.set_busy(False)
                if err or not isinstance(data, dict):
                    message = err or "no data"
                    self.notify(f"Drive health failed: {message}")
                    dialog.apply_error(message)
                    self._apply_drive_health_button("unavailable")
                    return False
                dialog.apply_data(data)
                self._apply_drive_health_button(
                    str(data.get("worst_assessment") or "passed")
                )
                return False

            run_bg(fetch, done)

        def on_clear_warnings(*_a) -> None:
            dialog.clear_warnings_btn.set_sensitive(False)

            def work():
                return self.client.request(
                    "POST",
                    "/file-api/system/drive-health/silence-all",
                    timeout=60,
                )

            def done(data, err) -> bool:
                dialog.clear_warnings_btn.set_sensitive(True)
                if err or not isinstance(data, dict):
                    self.notify(f"Clear drive warnings failed: {err or 'no data'}")
                    return False
                self.notify(
                    str(data.get("summary") or "Drive warnings cleared")
                )
                health = (
                    data.get("drive_health")
                    if isinstance(data.get("drive_health"), dict)
                    else None
                )
                if health:
                    dialog.apply_data(health)
                    self._apply_drive_health_button(
                        str(health.get("worst_assessment") or "passed")
                    )
                else:
                    on_refresh()
                return False

            run_bg(work, done)

        dialog.refresh_btn.connect("clicked", on_refresh)
        dialog.clear_warnings_btn.connect("clicked", on_clear_warnings)
        on_refresh()

    def show_failed_queue(self) -> None:
        dialog = show_failed_queue_dialog(
            self,
            on_reveal_path=lambda p, f: self.reveal({"path": p, "filename": f}),
        )

        def _item_refs(items: list[dict]) -> list[dict]:
            return [
                {
                    "source": it.get("source"),
                    "job_id": it.get("job_id"),
                    "file_id": it.get("file_id"),
                    "path": it.get("path"),
                }
                for it in items
            ]

        def fetch_failed() -> dict:
            view = dialog.current_view()
            # Page size for the list; counts.active/acked are full-universe.
            query: dict[str, str] = {"limit": "2000"}
            if view == "acked":
                query["only_acked"] = "true"
            return self.client.request(
                "GET", "/file-api/ops/failed-queue", query=query, timeout=60
            )

        def on_refresh(*_a) -> None:
            dialog.set_busy(True)

            def done(data, err) -> bool:
                dialog.set_busy(False)
                if err or not isinstance(data, dict):
                    self.notify(f"Failed queue load error: {err or 'no data'}")
                    return False
                dialog.apply_data(data)
                counts = data.get("counts") or {}
                self._apply_failed_queue_button(
                    int(counts.get("active") or 0),
                    int(counts.get("acked") or 0),
                )
                return False

            run_bg(fetch_failed, done)

        def _run_reprocess(*, all_failed: bool) -> None:
            selected = [] if all_failed else dialog.selected_items()
            if not all_failed and not selected:
                return
            payload = {"all": all_failed, "items": _item_refs(selected)}
            dialog.set_busy(True)

            def work() -> dict:
                return self.client.request(
                    "POST",
                    "/file-api/ops/failed-queue/reprocess",
                    json_body=payload,
                    timeout=30,
                )

            def done(data, err) -> bool:
                dialog.set_busy(False)
                if err or not isinstance(data, dict):
                    self.notify(f"Reprocess failed: {err or 'no data'}")
                    return False
                rj = int(data.get("requeued_jobs") or 0)
                rf = int(data.get("requeued_files") or 0)
                self.notify(f"Requeued {rj} jobs and {rf} files for reprocessing")
                on_refresh()
                self._poll_status()
                return False

            run_bg(work, done)

        def _run_ack(*, all_items: bool, acknowledge: bool) -> None:
            selected = [] if all_items else dialog.selected_items()
            if not all_items and not selected:
                return
            endpoint = (
                "/file-api/ops/failed-queue/acknowledge"
                if acknowledge
                else "/file-api/ops/failed-queue/unacknowledge"
            )
            payload = {"all": all_items, "items": _item_refs(selected)}
            dialog.set_busy(True)

            def work() -> dict:
                # Ack-all may walk the full failed set; allow a longer timeout.
                return self.client.request(
                    "POST",
                    endpoint,
                    json_body=payload,
                    timeout=180 if all_items else 60,
                )

            def done(data, err) -> bool:
                dialog.set_busy(False)
                if err or not isinstance(data, dict):
                    verb = "Acknowledge" if acknowledge else "Unacknowledge"
                    self.notify(f"{verb} failed: {err or 'no data'}")
                    return False
                self.notify(str(data.get("summary") or "Updated acknowledgements"))
                # Prefer server counts from the ack response when present.
                fq = data.get("failed_queue") if isinstance(data.get("failed_queue"), dict) else None
                if fq:
                    dialog.apply_data(fq)
                    counts = fq.get("counts") or {}
                    self._apply_failed_queue_button(
                        int(counts.get("active") or 0),
                        int(counts.get("acked") or 0),
                    )
                on_refresh()
                self._poll_status()
                return False

            run_bg(work, done)

        dialog.on_view_changed = lambda _view: on_refresh()
        dialog.refresh_btn.connect("clicked", on_refresh)
        dialog.reprocess_selected_btn.connect(
            "clicked", lambda *_: _run_reprocess(all_failed=False)
        )
        dialog.reprocess_all_btn.connect(
            "clicked", lambda *_: _run_reprocess(all_failed=True)
        )
        dialog.ack_selected_btn.connect(
            "clicked", lambda *_: _run_ack(all_items=False, acknowledge=True)
        )
        dialog.ack_all_btn.connect(
            "clicked", lambda *_: _run_ack(all_items=True, acknowledge=True)
        )
        dialog.unack_selected_btn.connect(
            "clicked", lambda *_: _run_ack(all_items=False, acknowledge=False)
        )
        dialog.unack_all_btn.connect(
            "clicked", lambda *_: _run_ack(all_items=True, acknowledge=False)
        )
        on_refresh()

    def show_duplicates(self) -> None:
        run_bg(
            lambda: self.client.request("GET", "/file-api/duplicates", query={"limit": 100}, timeout=60),
            self._duplicates_ready,
        )

    def _duplicates_ready(self, data, err) -> bool:
        if err or not data:
            self.notify(f"Duplicates failed: {err}")
            return False
        groups = data.get("groups") or []
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title=f"Duplicates ({len(groups)})",
            default_width=640,
            default_height=520,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(Adw.HeaderBar())
        listing = Gtk.ListBox()
        listing.add_css_class("boxed-list")
        if not groups:
            listing.append(self._plain_row("No duplicate groups."))
        for group in groups:
            names = ", ".join(member.get("filename") or member.get("path") or "?" for member in group.get("files") or [])
            row = Gtk.ListBoxRow()
            label = Gtk.Label(
                label=f"{group.get('count')} copies · {(group.get('sha256') or '')[:12]}…\n{names}",
                xalign=0,
                wrap=True,
                margin_top=8,
                margin_bottom=8,
                margin_start=12,
                margin_end=12,
            )
            row.set_child(label)
            listing.append(row)
        def open_group(_listing, row):
            index = row.get_index()
            if index < 0 or index >= len(groups):
                return
            files = groups[index].get("files") or []
            self._fill_results(files, f"{len(files)} copies of the same content")
            window.close()

        listing.connect("row-activated", open_group)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(listing)
        box.append(scroll)
        window.set_content(box)
        window.present()
        return False

    def show_directory_setup(self) -> None:
        """Exclude directory paths from indexing; show largest vision queues."""
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title="Directory setup",
            default_width=560,
            default_height=560,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(Adw.HeaderBar())
        scroll = Gtk.ScrolledWindow(vexpand=True)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        form.set_margin_start(16)
        form.set_margin_end(16)
        form.set_margin_bottom(16)

        exclude_widgets = append_exclude_path_prefs(form)
        vision_queue_label = Gtk.Label(
            label="Largest vision queues: loading…",
            xalign=0,
            wrap=True,
        )
        vision_queue_label.add_css_class("dim-label")
        form.append(vision_queue_label)

        def vision_queue_done(data, err) -> bool:
            if err or not isinstance(data, dict):
                vision_queue_label.set_text("Largest vision queues: unavailable")
                return False
            dirs = data.get("directories") or []
            if not dirs:
                vision_queue_label.set_text("Largest vision queues: (none pending)")
                return False
            lines = [
                f"{int(item.get('count') or 0):,}  {item.get('path')}"
                for item in dirs[:12]
                if isinstance(item, dict)
            ]
            vision_queue_label.set_text(
                "Largest vision queues (pending/processing):\n" + "\n".join(lines)
            )
            return False

        run_bg(
            lambda: self.client.request(
                "GET",
                "/file-api/ops/vision-queue-dirs",
                query={"depth": 5, "limit": 12},
                timeout=60,
            ),
            vision_queue_done,
        )

        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.set_halign(Gtk.Align.END)

        def on_save(*_args):
            try:
                excluded_paths = save_exclude_path_prefs(exclude_widgets)
            except (OSError, ValueError) as exc:
                self.notify(f"Directory setup not saved: {exc}")
                return
            n = len(excluded_paths)
            self.notify(
                f"Saved {n} excluded path{'s' if n != 1 else ''} · restarting indexers…"
            )
            window.close()

            def restart_done(data, err) -> bool:
                if err:
                    self.notify(f"Paths saved, but indexer restart failed: {err}")
                else:
                    units = (data or {}).get("units") or {}
                    active = sum(1 for state in units.values() if state == "active")
                    self.notify(f"Indexers restarted ({active}/{len(units)} active)")
                self._poll_status()
                return False

            run_bg(
                lambda: self.client.request(
                    "POST",
                    "/file-api/ops/indexer-services",
                    json_body={"action": "restart", "unpause": True},
                    timeout=180,
                ),
                restart_done,
            )

        save.connect("clicked", on_save)
        form.append(save)
        scroll.set_child(form)
        box.append(scroll)
        window.set_content(box)
        window.present()

    def show_fleet_controls(self) -> None:
        subprocess.Popen(["marvinos-fleet-controls"], start_new_session=True)

    def show_prefs(self) -> None:
        window = Adw.Window(
            transient_for=self,
            modal=True,
            title="Connection",
            default_width=600,
            default_height=660,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.append(Adw.HeaderBar())
        scroll = Gtk.ScrolledWindow(vexpand=True)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        form.set_margin_start(16)
        form.set_margin_end(16)
        form.set_margin_bottom(16)
        form.append(Gtk.Label(label="File-api URL", xalign=0))
        file_api_entry = Gtk.Entry(text=self.cfg.get("file_api_url") or "unix:///run/marvinos/file-api.sock")
        form.append(file_api_entry)
        form.append(Gtk.Label(label="Whisper URL", xalign=0))
        whisper_entry = Gtk.Entry(text=self.cfg.get("whisper_url") or "http://127.0.0.1:9000")
        form.append(whisper_entry)
        form.append(Gtk.Label(label="Speech URL", xalign=0))
        speech_entry = Gtk.Entry(text=self.cfg.get("speech_url") or "http://127.0.0.1:8000")
        form.append(speech_entry)
        form.append(Gtk.Label(label="Search result cap", xalign=0))
        try:
            cap_default = int(self.cfg.get("search_result_limit") or DEFAULT_SEARCH_RESULT_LIMIT)
        except (TypeError, ValueError):
            cap_default = DEFAULT_SEARCH_RESULT_LIMIT
        cap_default = max(1, min(ALL_RESULTS_LIMIT, cap_default))
        cap_adj = Gtk.Adjustment(
            value=cap_default,
            lower=1,
            upper=ALL_RESULTS_LIMIT,
            step_increment=5,
            page_increment=25,
        )
        cap_spin = Gtk.SpinButton(adjustment=cap_adj, climb_rate=1, digits=0)
        cap_spin.set_tooltip_text(
            f"Used when “Use result cap” is checked (1–{ALL_RESULTS_LIMIT})."
        )
        form.append(cap_spin)
        ollama_entries = append_ollama_server_prefs(form)
        wire_llmworker_deploy_button(
            ollama_entries, parent=self, client=self.client
        )
        append_open_fleet_controls(form, launch=self.show_fleet_controls)
        append_model_prefs(
            form,
            parent=window,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
        )

        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.set_halign(Gtk.Align.END)

        def on_save(*_args):
            file_api = file_api_entry.get_text().strip().rstrip("/")
            whisper = whisper_entry.get_text().strip().rstrip("/")
            speech = speech_entry.get_text().strip().rstrip("/")
            check = file_api
            if not check.startswith("https://") and not check.startswith("http://") and not check.startswith("unix://"):
                self.notify("URL must start with http://, https://, or unix://")
                return
            try:
                search_cap = int(cap_spin.get_value())
            except (TypeError, ValueError):
                search_cap = DEFAULT_SEARCH_RESULT_LIMIT
            search_cap = max(1, min(ALL_RESULTS_LIMIT, search_cap))
            try:
                ollama_urls = save_ollama_server_prefs(ollama_entries)
            except (OSError, ValueError) as exc:
                self.notify(f"Ollama servers not saved: {exc}")
                return
            self.cfg["api_mode"] = "native"
            self.cfg["file_api_url"] = file_api or "unix:///run/marvinos/file-api.sock"
            self.cfg["whisper_url"] = whisper or "http://127.0.0.1:9000"
            self.cfg["speech_url"] = speech or "http://127.0.0.1:8000"
            self.cfg["search_result_limit"] = search_cap
            save_config(self.cfg)
            self.client = Client.from_config(self.cfg)
            shown = self.cfg["file_api_url"]
            gpu_n = len(getattr(ollama_entries, "gpu_rows", None) or [])
            extra = f" · {len(ollama_urls)} remote Ollama" if ollama_urls else ""
            if gpu_n:
                extra = f" · {gpu_n} local GPU(s)" + extra
            self.notify(f"Using {shown}{extra} · applying GPUs / restarting…")
            window.close()

            def restart_done(data, err) -> bool:
                if err:
                    self.notify(f"Prefs saved, but GPU/indexer apply failed: {err}")
                else:
                    ollama_units = (data or {}).get("ollama_units") or {}
                    indexers = (data or {}).get("indexer_units") or (data or {}).get("units") or {}
                    active = sum(1 for state in indexers.values() if state == "active")
                    gpu_active = sum(1 for state in ollama_units.values() if state == "active")
                    self.notify(
                        f"Applied ({gpu_active} Ollama worker(s), {active}/{len(indexers)} indexers)"
                    )
                self._poll_status()
                return False

            def apply_work():
                # Multi-GPU apply also restarts indexers; fall back to indexer-only restart.
                try:
                    return self.client.request(
                        "POST",
                        "/file-api/ops/ollama-gpus",
                        json_body={"restart_indexers": True},
                        timeout=180,
                    )
                except Exception:
                    return self.client.request(
                        "POST",
                        "/file-api/ops/indexer-services",
                        json_body={"action": "restart", "unpause": True},
                        timeout=180,
                    )

            run_bg(apply_work, restart_done)

        save.connect("clicked", on_save)
        form.append(save)
        scroll.set_child(form)
        box.append(scroll)
        window.set_content(box)
        window.present()

    def show_voice_prefs(self) -> None:
        show_voice_prefs(
            self,
            cfg=self.cfg,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
            play_audio=self._play_mp3,
            sample_text="Hi, this is how I sound.",
        )

    def _ask_buffer_text(self) -> str:
        buf = self.ask_view.get_buffer()
        return buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True).strip()

    def submit_ask(self) -> None:
        if self._ask_busy:
            return
        question = self._ask_buffer_text()
        if not question:
            return
        search_again = self.search_again.get_active()
        reuse_paths = [] if search_again else list(self.ask_paths)
        reuse_context = "" if search_again else self.ask_context
        history = [{"role": turn["role"], "content": turn["content"]} for turn in self.ask_history]
        mode = self._mode_value(self.ask_mode, ask=False)
        scope = "fleet" if self.ask_scope.get_selected() == 1 else "local"
        self.ask_view.get_buffer().set_text("")
        self.search_again.set_active(False)
        pending = self._append_exchange(question)
        self._ask_pending = pending
        self._ask_busy = True
        self.ask_steps.set_visible(True)
        self._set_step("search", "Searching files…")

        def work():
            final = None
            error = None
            try:
                for line in self.client.iter_lines(
                    "POST",
                    "/file-api/ask/stream",
                    json_body={
                        "question": question,
                        "mode": mode,
                        "scope": scope,
                        "limit": 12,
                        "reuse_paths": reuse_paths,
                        "reuse_context": reuse_context,
                        "history": history,
                        "search_again": search_again,
                        "assistant_name": str(self.cfg.get("wake_word") or "").strip() or None,
                        "restrict_path": self.ask_path_scope or None,
                    },
                    timeout=900,
                    accept="application/x-ndjson",
                ):
                    trimmed = line.strip()
                    if not trimmed:
                        continue
                    try:
                        event = json.loads(trimmed)
                    except json.JSONDecodeError:
                        continue
                    if event.get("type") == "status":
                        step = event.get("step") or "search"
                        label = event.get("label") or step
                        GLib.idle_add(self._set_step, step, label)
                    elif event.get("type") == "result":
                        final = event.get("data") or {}
                    elif event.get("type") == "error":
                        error = event.get("detail") or "Ask failed"
                        break
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            GLib.idle_add(self._finish_ask, question, pending, final, error)

        threading.Thread(target=work, daemon=True).start()

    def _append_exchange(self, question: str) -> dict:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        you = Gtk.Label(label=question, xalign=0, wrap=True, selectable=True, hexpand=True)
        you.set_max_width_chars(72)
        you.add_css_class("card")
        you.set_margin_top(6)
        you.set_margin_bottom(6)
        you.set_margin_start(8)
        you.set_margin_end(8)
        answer = Gtk.Label(label="Thinking…", xalign=0, wrap=True, selectable=True, use_markup=True, hexpand=True)
        answer.set_max_width_chars(72)
        answer.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        box.append(Gtk.Label(label="You", xalign=0))
        box.append(you)
        role = Gtk.Label(label="Assistant", xalign=0)
        box.append(role)
        box.append(answer)
        sources_expander = Gtk.Expander(label="Sources")
        sources_expander.set_hexpand(True)
        sources_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sources_list.set_hexpand(True)
        sources_expander.set_child(sources_list)
        sources_expander.set_visible(False)
        sources_expander.set_expanded(False)
        box.append(sources_expander)
        actions = Gtk.Box(spacing=8)
        view_ctx = Gtk.Button(label="View context")
        view_ctx.set_tooltip_text("Show the exact text passed into the model context window")
        view_ctx.set_sensitive(False)
        actions.append(view_ctx)
        box.append(actions)
        pending = {
            "answer": answer,
            "files": sources_list,
            "sources_expander": sources_expander,
            "view_context_btn": view_ctx,
            "context": "",
            "live": True,
        }
        view_ctx.connect(
            "clicked",
            lambda *_a, p=pending: self._view_exchange_context(p),
        )
        # Conversation pane removed from Files; pending widgets stay off-screen for stream status.
        return pending

    def _set_step(self, step: str, label: str) -> bool:
        self.ask_steps.set_visible(True)
        current = ASK_STEPS.index(step) if step in ASK_STEPS else -1
        for index, name in enumerate(ASK_STEPS):
            widget = self.step_labels[name]
            widget.remove_css_class("accent")
            widget.remove_css_class("dim-label")
            if index == current:
                widget.add_css_class("accent")
            elif current >= 0 and index < current:
                pass
            else:
                widget.add_css_class("dim-label")
        self.ask_step_text.set_text(label)
        pending = self._ask_pending
        if pending and pending.get("live"):
            pending["answer"].set_use_markup(False)
            pending["answer"].set_text(label or "Thinking…")
        return False

    def _finish_ask(self, question, pending, data, error) -> bool:
        self._ask_busy = False
        pending["live"] = False
        if error or not data:
            pending["answer"].set_use_markup(False)
            pending["answer"].set_text(f"Ask failed: {error or 'no result'}")
            self.ask_status.set_text(f"Ask failed: {error or 'no result'}")
            return False
        used = selected_sources(data)
        answer = data.get("answer") or "(empty answer)"
        try:
            pending["answer"].set_use_markup(True)
            pending["answer"].set_markup(to_pango(answer))
        except GLib.Error:
            pending["answer"].set_use_markup(False)
            pending["answer"].set_text(answer)
        mentioned = filenames_in_text(answer, used)
        self._source_buttons(
            pending["files"],
            mentioned or used,
            expander=pending.get("sources_expander"),
        )
        self.ask_history.append({"role": "user", "content": question})
        self.ask_history.append({"role": "assistant", "content": answer})
        self.ask_paths = data.get("selected_paths") or [row.get("path") for row in used if row.get("path")]
        if data.get("assembled_context"):
            self.ask_context = data["assembled_context"]
        context = data.get("assembled_context") or self.ask_context or ""
        chars = data.get("context_chars") if data.get("context_chars") is not None else len(context)
        pending["context"] = context
        view_btn = pending.get("view_context_btn")
        if view_btn is not None:
            view_btn.set_sensitive(bool(context))
        self.context_expander.set_label(f"Context sent to model ({chars} chars)")
        self.context_expander.set_visible(True)
        self.context_view.get_buffer().set_text(context or "(empty context)")
        reuse = []
        if data.get("reused_context"):
            reuse.append("kept context")
        elif data.get("reused_sources"):
            reuse.append("reused sources")
        extra = f" · {', '.join(reuse)}" if reuse else ""
        self.ask_status.set_text(f"mode {data.get('mode')} · {len(used)} source(s) · {chars} context chars{extra}")
        self._set_step("answer", f"Done · {len(self.ask_paths)} source(s) · {chars} chars")
        self.sources_meta.set_text(f"{len(used)} source file(s) used for this answer")
        self._source_rows = used
        self._clear_list(self.sources_box)
        for item in used:
            self.sources_box.append(self._result_row(item))
        self._fill_results(used, f"{len(used)} source file(s) used · ask mode {data.get('mode')}")
        return False

    def _source_buttons(
        self,
        box: Gtk.Box,
        sources: list[dict],
        *,
        expander: Gtk.Expander | None = None,
    ) -> None:
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        shown = sources[:8]
        if expander is not None:
            expander.set_label(
                f"Sources ({len(shown)})" if shown else "Sources"
            )
            expander.set_visible(bool(shown))
            expander.set_expanded(False)
        else:
            box.set_visible(bool(shown))
        for src in shown:
            name = str(src.get("filename") or "file")
            button = Gtk.Button()
            button.set_halign(Gtk.Align.FILL)
            button.set_hexpand(True)
            label = Gtk.Label(
                label=f"Open {name}",
                xalign=0,
                hexpand=True,
                ellipsize=Pango.EllipsizeMode.MIDDLE,
            )
            label.set_max_width_chars(48)
            button.set_child(label)
            button.set_tooltip_text(name)
            button.connect("clicked", lambda _b, item=src: self.open_file(item))
            box.append(button)

    def _on_source_selected(self, _box, row) -> None:
        if row is None:
            return
        index = row.get_index()
        if index < 0 or index >= len(self._source_rows):
            return
        item = self._source_rows[index]
        self.render_detail(item)
        if item.get("id"):
            run_bg(
                lambda: self.client.request("GET", f"/file-api/files/{item['id']}", timeout=20),
                lambda data, err, item=item: self._merge_detail(item, data, err),
            )

    def _view_exchange_context(self, pending: dict) -> None:
        context = pending.get("context") or self.ask_context or ""
        if not context:
            self.notify("No context for this answer yet")
            return
        show_context_dialog(
            self,
            context,
            title="Ask context window",
            subtitle=f"{len(context)} characters passed to the model",
        )

    def _copy_context(self, *_args) -> None:
        buf = self.context_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        if not text or text == "(empty context)":
            self.notify("No context to copy")
            return
        self.copy_text(text)
        self.notify("Context copied")

    def _on_voice_toggled(self, button) -> None:
        if self._voice_hold:
            return
        if button.get_active():
            if dictation_active():
                self._voice_hold = True
                button.set_active(False)
                self._voice_hold = False
                button.set_label("Voice")
                self.notify("MarvinOS Voice is dictating")
                return
            try:
                self._start_recording()
            except Exception as exc:  # noqa: BLE001 — mic/tool failures stay on screen
                self._voice_hold = True
                button.set_active(False)
                self._voice_hold = False
                button.set_label("Voice")
                self.notify(f"Microphone failed: {exc}")
                return
            button.set_label("Stop")
            self.notify("Listening… click Stop when you are done")
            return
        button.set_label("Voice")
        self._stop_recording()

    def _start_recording(self) -> None:
        if dictation_active():
            raise RuntimeError("MarvinOS Voice is dictating")
        path = os.path.join(tempfile.gettempdir(), f"marvinos-voice-{uuid.uuid4().hex}.wav")
        proc = subprocess.Popen(
            ["pw-record", "--rate", "16000", "--channels", "1", "--format", "s16", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self._record_proc = proc
        self._record_path = path

    def _stop_recording(self) -> None:
        proc = self._record_proc
        path = self._record_path
        self._record_proc = None
        self._record_path = None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        if not path or not os.path.isfile(path) or os.path.getsize(path) < 8000:
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
            detail = ""
            if proc is not None and proc.stderr is not None:
                err = proc.stderr.read().decode("utf-8", "replace").strip()
                if err:
                    detail = f": {err.splitlines()[-1]}"
            self.notify(f"No speech captured{detail}")
            return
        self.notify("Transcribing…")

        def work():
            with open(path, "rb") as handle:
                return self.client.transcribe(handle.read())

        def done(text, err):
            try:
                os.remove(path)
            except OSError:
                pass
            if err:
                self.notify(f"Voice recognition failed: {err}")
                return False
            words = (text or "").strip()
            if not words:
                self.notify("No words recognized")
                return False
            self._insert_ask_text(words)
            self.notify("Added voice text")
            return False

        run_bg(work, done)

    def search_from_voice(self) -> None:
        self.submit_search()

    def _insert_ask_text(self, text: str) -> None:
        buf = self.ask_view.get_buffer()
        end = buf.get_end_iter()
        existing = buf.get_text(buf.get_start_iter(), end, True)
        prefix = "" if not existing or existing.endswith((" ", "\n")) else " "
        buf.insert(end, prefix + text)

    def _play_mp3(self, audio: bytes) -> None:
        if self._speech_proc is not None and self._speech_proc.poll() is None:
            self._speech_proc.terminate()
        path = os.path.join(tempfile.gettempdir(), f"marvinos-tts-{uuid.uuid4().hex}.mp3")
        with open(path, "wb") as handle:
            handle.write(audio)
        proc = subprocess.Popen(
            ["mpv", "--no-video", "--really-quiet", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._speech_proc = proc

        def cleanup():
            proc.wait()
            try:
                os.remove(path)
            except OSError:
                pass

        threading.Thread(target=cleanup, daemon=True).start()

    def clear_ask(self) -> None:
        self.ask_history = []
        self.ask_paths = []
        self.ask_context = ""
        self.ask_view.get_buffer().set_text("")
        self.search_again.set_active(False)
        self.ask_status.set_text("")
        self.ask_steps.set_visible(False)
        self.context_expander.set_visible(False)
        self.context_view.get_buffer().set_text("")
        self.sources_meta.set_text("")
        self._source_rows = []
        self._ask_pending = None
        self._clear_list(self.sources_box)
        self._fill_results([], "")
        self.notify("Search context cleared")

    def _refresh_ask_path_scope(self) -> None:
        path = (self.ask_path_scope or "").strip()
        if path:
            self.ask_path_label.set_text(f"Questions are limited to {path}")
            self.ask_path_row.set_visible(True)
        else:
            self.ask_path_label.set_text("")
            self.ask_path_row.set_visible(False)

    def set_ask_path(self, path: str) -> None:
        self.ask_path_scope = (path or "").strip()
        self.ask_paths = []
        self.ask_context = ""
        self._refresh_ask_path_scope()


class FilesApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.connect("activate", self.on_activate)
        self._pending_connection = False
        self._pending_snapshots = False

    def do_command_line(self, command_line):
        args = list(command_line.get_arguments() or [])
        self._pending_connection = "--connection" in args
        self._pending_snapshots = "--snapshots" in args
        self.activate()
        return 0

    def on_activate(self, _app):
        win = self.props.active_window
        if not win:
            win = FilesWindow(self)
        win.present()
        if self._pending_connection:
            self._pending_connection = False
            GLib.idle_add(win.show_prefs)
        if self._pending_snapshots:
            self._pending_snapshots = False
            GLib.idle_add(win.show_snapshots)


def main() -> None:
    Adw.init()
    raise SystemExit(FilesApp().run(sys.argv))


if __name__ == "__main__":
    main()
