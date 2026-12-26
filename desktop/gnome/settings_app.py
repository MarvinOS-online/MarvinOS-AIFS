#!/usr/bin/env python3
"""MarvinOS Settings — GNOME preference mirror for Files and Chat.

In-app preference dialogs stay. This app edits the same desktop.json,
indexer config, and snapshot schedule stores.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gio, GLib, Gtk

from config import ALL_RESULTS_LIMIT
from config import DEFAULT_SEARCH_RESULT_LIMIT
from config import load as load_config
from config import save as save_config
from exclude_prefs import append_exclude_path_prefs, save_exclude_path_prefs
from net import Client
from model_prefs import append_model_prefs
from ollama_prefs import (
    append_ollama_server_prefs,
    save_ollama_server_prefs,
    wire_llmworker_deploy_button,
)
from peer_prefs import append_fleet_use_prefs
from sound_prefs import append_sound_prefs, save_sound_prefs
from voice_prefs import append_voice_prefs
from wake_prefs import append_wake_prefs, save_wake_prefs

APP_ID = "com.marvinos.Settings"

PAGES = (
    ("voice", "Voice"),
    ("sound", "Sound"),
    ("wake", "Wake word"),
    ("search", "Search"),
    ("indexing", "Indexing"),
    ("gpus", "GPUs"),
    ("models", "Models"),
    ("snapshots", "Snapshots"),
    ("advanced", "Advanced"),
    ("fleet", "Fleet"),
)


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


def launch(argv: list[str]) -> None:
    subprocess.Popen(argv, start_new_session=True)


class SettingsWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="MarvinOS Settings")
        self.set_default_size(960, 680)
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)
        self._speech_proc: subprocess.Popen | None = None
        self._page_builders = {
            "voice": self._build_voice,
            "sound": self._build_sound,
            "wake": self._build_wake,
            "search": self._build_search,
            "indexing": self._build_indexing,
            "gpus": self._build_gpus,
            "models": self._build_models,
            "snapshots": self._build_snapshots,
            "advanced": self._build_advanced,
            "fleet": self._build_fleet,
        }
        self._built: dict[str, Gtk.Widget] = {}

        self.toast = Adw.ToastOverlay()
        split = Adw.NavigationSplitView()
        split.set_min_sidebar_width(200)
        split.set_max_sidebar_width(260)

        sidebar = Adw.NavigationPage(title="MarvinOS Settings")
        side_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        side_header = Adw.HeaderBar()
        side_box.append(side_header)
        self.page_list = Gtk.ListBox()
        self.page_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.page_list.add_css_class("navigation-sidebar")
        for page_id, title in PAGES:
            row = Gtk.ListBoxRow()
            row.page_id = page_id  # type: ignore[attr-defined]
            label = Gtk.Label(label=title, xalign=0)
            label.set_margin_start(12)
            label.set_margin_end(12)
            label.set_margin_top(8)
            label.set_margin_bottom(8)
            row.set_child(label)
            self.page_list.append(row)
        side_scroll = Gtk.ScrolledWindow(vexpand=True)
        side_scroll.set_child(self.page_list)
        side_box.append(side_scroll)
        sidebar.set_child(side_box)

        self.content_page = Adw.NavigationPage(title="Voice")
        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content_box.append(Adw.HeaderBar())
        self.stack = Gtk.Stack()
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)
        content_box.append(self.stack)
        self.content_page.set_child(content_box)

        split.set_sidebar(sidebar)
        split.set_content(self.content_page)
        self.toast.set_child(split)
        self.set_content(self.toast)

        self.page_list.connect("row-selected", self._on_page_selected)
        self.show_page("voice")

    def show_page(self, page_id: str) -> None:
        wanted = page_id if page_id in dict(PAGES) else "voice"
        for index, (item_id, _title) in enumerate(PAGES):
            if item_id == wanted:
                row = self.page_list.get_row_at_index(index)
                if row is not None:
                    self.page_list.select_row(row)
                return

    def notify(self, message: str) -> None:
        self.toast.add_toast(Adw.Toast(title=message, timeout=4))

    def reload_cfg(self) -> None:
        self.cfg = load_config()
        self.client = Client.from_config(self.cfg)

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

        def cleanup() -> None:
            proc.wait()
            try:
                os.remove(path)
            except OSError:
                pass

        threading.Thread(target=cleanup, daemon=True).start()

    def _on_page_selected(self, _list: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        page_id = str(getattr(row, "page_id", "") or "")
        title = dict(PAGES).get(page_id, "MarvinOS Settings")
        self.content_page.set_title(title)
        if page_id not in self._built:
            self._built[page_id] = self._page_builders[page_id]()
            self.stack.add_named(self._built[page_id], page_id)
        elif page_id in {"indexing", "gpus", "models", "snapshots", "fleet", "voice", "wake", "sound", "search", "advanced"}:
            # Rebuild host/user pages so they show values saved in Files or Chat.
            old = self._built[page_id]
            self.stack.remove(old)
            self.reload_cfg()
            self._built[page_id] = self._page_builders[page_id]()
            self.stack.add_named(self._built[page_id], page_id)
        self.stack.set_visible_child_name(page_id)

    def _page_shell(self, note: str) -> tuple[Gtk.Box, Gtk.Box, Gtk.Box]:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, vexpand=True)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        form.set_margin_start(18)
        form.set_margin_end(18)
        form.set_margin_top(12)
        form.set_margin_bottom(12)
        caption = Gtk.Label(label=note, xalign=0, wrap=True)
        caption.add_css_class("dim-label")
        form.append(caption)
        scroll.set_child(form)
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        actions.set_margin_start(18)
        actions.set_margin_end(18)
        actions.set_margin_bottom(14)
        actions.set_halign(Gtk.Align.END)
        outer.append(scroll)
        outer.append(actions)
        return outer, form, actions

    def _save_button(self, actions: Gtk.Box, on_save: Callable) -> None:
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.connect("clicked", on_save)
        actions.append(save)

    def _build_voice(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "Desktop apps use this page. The Web Console keeps its own browser settings. "
            "Chat and Files still have ☰ Voice…."
        )
        speak = Gtk.CheckButton(
            label="Speak replies",
            active=bool(self.cfg.get("speak_replies")),
        )
        form.append(speak)
        widgets = append_voice_prefs(
            form,
            cfg=self.cfg,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
            play_audio=self._play_mp3,
            sample_text="Hi, this is how I sound.",
        )

        def on_save(*_args) -> None:
            widgets.persist()
            self.cfg["speak_replies"] = bool(speak.get_active())
            save_config(self.cfg)
            self.notify("Voice preferences saved")

        self._save_button(actions, on_save)
        return page

    def _build_sound(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "Desktop apps use this page. The Web Console keeps its own browser settings. "
            "Chat still has ☰ Sound effects…."
        )
        state = append_sound_prefs(form, parent=self, cfg=self.cfg, notify=self.notify)

        def on_save(*_args) -> None:
            save_sound_prefs(self.cfg, state)
            self.notify(f"Sound effects saved at {self.cfg['thinking_sound_volume']}% volume")

        self._save_button(actions, on_save)
        return page

    def _build_wake(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "Desktop apps use this page. The Web Console keeps its own browser settings. "
            "Chat still edits the wake word on its main window and in Connection."
        )

        def train(count: int) -> None:
            self.cfg["wake_train_count"] = count
            save_config(self.cfg)
            launch(["marvinos-chat", "--train-voice"])
            self.notify("Opening Chat to train the wake voice")

        widgets = append_wake_prefs(form, self.cfg, on_train=train)

        def on_save(*_args) -> None:
            save_wake_prefs(self.cfg, widgets)
            self.notify(f"Wake word saved as “{self.cfg.get('wake_word')}”")

        self._save_button(actions, on_save)
        return page

    def _build_search(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "Desktop apps use this page. The Web Console keeps its own browser settings. "
            "Files still has this cap in Connection…."
        )
        form.append(Gtk.Label(label="Search result cap", xalign=0))
        try:
            cap_default = int(self.cfg.get("search_result_limit") or DEFAULT_SEARCH_RESULT_LIMIT)
        except (TypeError, ValueError):
            cap_default = DEFAULT_SEARCH_RESULT_LIMIT
        cap_default = max(1, min(ALL_RESULTS_LIMIT, cap_default))
        cap_spin = Gtk.SpinButton.new_with_range(1, ALL_RESULTS_LIMIT, 5)
        cap_spin.set_value(cap_default)
        cap_spin.set_tooltip_text(
            f"Used when “Use result cap” is checked (1–{ALL_RESULTS_LIMIT})."
        )
        form.append(cap_spin)

        def on_save(*_args) -> None:
            try:
                search_cap = int(cap_spin.get_value())
            except (TypeError, ValueError):
                search_cap = DEFAULT_SEARCH_RESULT_LIMIT
            self.cfg["search_result_limit"] = max(1, min(ALL_RESULTS_LIMIT, search_cap))
            save_config(self.cfg)
            self.notify(f"Search result cap saved as {self.cfg['search_result_limit']}")

        self._save_button(actions, on_save)
        return page

    def _build_indexing(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "The same exclusion list is in Files ☰ Directory setup… and the Web Console."
        )
        widgets = append_exclude_path_prefs(form)

        def on_save(*_args) -> None:
            try:
                excluded = save_exclude_path_prefs(widgets)
            except (OSError, ValueError) as exc:
                self.notify(f"Indexing exclusions not saved: {exc}")
                return
            n = len(excluded)
            self.notify(f"Saved {n} excluded path{'s' if n != 1 else ''} · restarting indexers…")

            def restart_done(data, err) -> bool:
                if err:
                    self.notify(f"Paths saved, but indexer restart failed: {err}")
                else:
                    units = (data or {}).get("units") or {}
                    active = sum(1 for state in units.values() if state == "active")
                    self.notify(f"Indexers restarted ({active}/{len(units)} active)")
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

        self._save_button(actions, on_save)
        return page

    def _apply_gpus(self) -> None:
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
            return False

        def apply_work():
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

    def _build_gpus(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "The same GPU and remote Ollama controls are in Files and Chat Connection…."
        )
        widgets = append_ollama_server_prefs(form)
        wire_llmworker_deploy_button(widgets, parent=self, client=self.client)

        def on_save(*_args) -> None:
            try:
                save_ollama_server_prefs(widgets)
            except (OSError, ValueError) as exc:
                self.notify(f"Ollama servers not saved: {exc}")
                return
            self.notify("GPU and Ollama settings saved · applying…")
            self._apply_gpus()

        self._save_button(actions, on_save)
        return page

    def _build_models(self) -> Gtk.Widget:
        page, form, _actions = self._page_shell(
            "The same model choices are in Files and Chat Connection… and the Web Console."
        )
        append_model_prefs(
            form,
            parent=self,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
        )
        return page

    def _build_snapshots(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "Schedule, retention, and the space cap are also in Files Snapshots. "
            "Create, restore, delete, and send stay in that dialog."
        )
        enabled = Gtk.CheckButton(label="Create snapshots on a schedule")
        schedule = Gtk.DropDown.new_from_strings(["hourly", "daily", "weekly"])
        hour = Gtk.SpinButton.new_with_range(0, 23, 1)
        keep = Gtk.SpinButton.new_with_range(1, 365, 1)
        keep_received = Gtk.SpinButton.new_with_range(1, 365, 1)
        cap = Gtk.SpinButton.new_with_range(1, 90, 1)
        send_enabled = Gtk.CheckButton(label="Also send each scheduled snapshot to another machine")
        schedule_peer = Gtk.DropDown.new_from_strings(["Do not send"])
        send_mode = Gtk.DropDown.new_from_strings(["Automatic", "Full", "Incremental"])
        status = Gtk.Label(label="Loading snapshot schedule…", xalign=0, wrap=True)
        status.add_css_class("dim-label")
        peer_ids: list[str] = [""]

        def field(label: str, widget: Gtk.Widget) -> Gtk.Box:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            caption = Gtk.Label(label=label, xalign=0, wrap=True)
            caption.set_hexpand(True)
            row.append(caption)
            row.append(widget)
            return row

        form.append(status)
        form.append(enabled)
        form.append(field("Schedule", schedule))
        form.append(field("Hour (daily/weekly)", hour))
        form.append(field("Keep last N snapshots from this machine", keep))
        form.append(field("Keep last N copies received from other machines", keep_received))
        form.append(field("Space cap % of this machine", cap))
        form.append(send_enabled)
        form.append(field("Send scheduled snapshots to", schedule_peer))
        form.append(field("Scheduled send", send_mode))

        open_btn = Gtk.Button(label="Open Snapshots in Files")
        open_btn.set_halign(Gtk.Align.START)
        open_btn.connect("clicked", lambda *_: launch(["marvinos-files", "--snapshots"]))
        form.append(open_btn)

        def apply_loaded(data, err) -> bool:
            if err or not isinstance(data, dict):
                status.set_text(f"Could not load snapshot schedule: {err or 'no data'}")
                return False
            cap_info = data.get("capability") if isinstance(data.get("capability"), dict) else {}
            cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
            if not cap_info.get("supported"):
                status.set_text(str(cap_info.get("reason") or "Snapshots need a btrfs root filesystem."))
            else:
                status.set_text("Snapshot schedule for this machine.")
            enabled.set_active(bool(cfg.get("schedule_enabled")))
            kind = str(cfg.get("schedule") or "daily")
            schedule.set_selected({"hourly": 0, "daily": 1, "weekly": 2}.get(kind, 1))
            hour.set_value(int(cfg.get("hour") or 3))
            keep.set_value(int(cfg.get("keep") or 14))
            keep_received.set_value(int(cfg.get("keep_received") or 14))
            cap.set_value(int(cfg.get("space_cap_percent") or 25))
            send_enabled.set_active(bool(cfg.get("send_peer_id")))
            send_mode.set_selected({"auto": 0, "full": 1, "incremental": 2}.get(str(cfg.get("send_mode") or "auto"), 0))
            labels = ["Do not send"]
            peer_ids[:] = [""]
            for peer in data.get("peers") or []:
                if not isinstance(peer, dict):
                    continue
                peer_id = str(peer.get("id") or "")
                state = "can receive" if peer.get("can_receive") else (peer.get("reason") or "cannot receive")
                labels.append(f"{peer.get('name') or peer_id} — {state}")
                peer_ids.append(peer_id)
            schedule_peer.set_model(Gtk.StringList.new(labels))
            saved = str(cfg.get("send_peer_id") or "")
            if saved in peer_ids:
                schedule_peer.set_selected(peer_ids.index(saved))
            return False

        run_bg(lambda: self.client.request("GET", "/file-api/ops/snapshots", timeout=30), apply_loaded)

        def on_save(*_args) -> None:
            kinds = ["hourly", "daily", "weekly"]
            idx = int(schedule.get_selected() or 1)
            peer_idx = int(schedule_peer.get_selected() or 0)
            peer_id = peer_ids[peer_idx] if 0 <= peer_idx < len(peer_ids) else ""
            if not send_enabled.get_active():
                peer_id = ""
            modes = ["auto", "full", "incremental"]
            mode_idx = int(send_mode.get_selected() or 0)
            payload = {
                "schedule_enabled": enabled.get_active(),
                "schedule": kinds[idx] if 0 <= idx < len(kinds) else "daily",
                "hour": int(hour.get_value()),
                "keep": int(keep.get_value()),
                "keep_received": int(keep_received.get_value()),
                "space_cap_percent": int(cap.get_value()),
                "send_peer_id": peer_id,
                "send_mode": modes[mode_idx] if 0 <= mode_idx < len(modes) else "auto",
            }

            def done(data, err) -> bool:
                if err:
                    self.notify(f"Could not save snapshot schedule: {err}")
                else:
                    self.notify("Snapshot schedule saved")
                return False

            run_bg(
                lambda: self.client.request(
                    "POST",
                    "/file-api/ops/snapshots/config",
                    json_body=payload,
                    timeout=30,
                ),
                done,
            )

        self._save_button(actions, on_save)
        return page

    def _build_advanced(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "These endpoints are also in Files and Chat Connection…. A bad value stops Chat and Files from reaching the stack."
        )
        form.append(Gtk.Label(label="File-api URL", xalign=0))
        file_api_entry = Gtk.Entry(text=self.cfg.get("file_api_url") or "unix:///run/marvinos/file-api.sock")
        form.append(file_api_entry)
        form.append(Gtk.Label(label="Whisper URL", xalign=0))
        whisper_entry = Gtk.Entry(text=self.cfg.get("whisper_url") or "http://127.0.0.1:9000")
        form.append(whisper_entry)
        form.append(Gtk.Label(label="Speech URL", xalign=0))
        speech_entry = Gtk.Entry(text=self.cfg.get("speech_url") or "http://127.0.0.1:8000")
        form.append(speech_entry)

        def on_save(*_args) -> None:
            file_api = file_api_entry.get_text().strip().rstrip("/")
            whisper = whisper_entry.get_text().strip().rstrip("/")
            speech = speech_entry.get_text().strip().rstrip("/")
            if (
                not file_api.startswith("https://")
                and not file_api.startswith("http://")
                and not file_api.startswith("unix://")
            ):
                self.notify("URL must start with http://, https://, or unix://")
                return
            self.cfg["api_mode"] = "native"
            self.cfg["file_api_url"] = file_api or "unix:///run/marvinos/file-api.sock"
            self.cfg["whisper_url"] = whisper or "http://127.0.0.1:9000"
            self.cfg["speech_url"] = speech or "http://127.0.0.1:8000"
            save_config(self.cfg)
            self.client = Client.from_config(self.cfg)
            self.notify(f"Using {self.cfg['file_api_url']}")

        self._save_button(actions, on_save)
        return page

    def _build_fleet(self) -> Gtk.Widget:
        page, form, actions = self._page_shell(
            "This page keeps fleet status and which fleet hosts' GPUs to use. "
            "Start, join, invite, and remove are in Fleet Controls."
        )
        status = Gtk.Label(label="Checking fleet status…", xalign=0, wrap=True)
        form.append(status)
        members = Gtk.Label(xalign=0, wrap=True)
        members.add_css_class("caption")
        form.append(members)
        append_fleet_use_prefs(
            form,
            client=self.client,
            run_bg=run_bg,
            notify=self.notify,
        )
        open_btn = Gtk.Button(label="Open Fleet Controls")
        open_btn.set_halign(Gtk.Align.START)
        open_btn.connect("clicked", lambda *_: launch(["marvinos-fleet-controls"]))
        form.append(open_btn)

        def apply_status(data, err) -> bool:
            if err or not isinstance(data, dict):
                status.set_text(f"Could not read fleet status: {err or 'no data'}")
                members.set_text("")
                return False
            mode = str(data.get("mode") or "unknown")
            gateway = "active" if data.get("gateway_active") else str(data.get("gateway_state") or "inactive")
            fg = data.get("fleet") if isinstance(data.get("fleet"), dict) else {}
            if fg.get("initialized"):
                status.set_text(
                    f"Mode: {mode} · Peer gateway: {gateway} · Fleet Group {fg.get('fleet_id')} · "
                    f"role {fg.get('role')} · roster v{fg.get('roster_version')}"
                )
            else:
                status.set_text(f"Mode: {mode} · Peer gateway: {gateway} · Not in a Fleet Group yet")
            lines: list[str] = []
            for item in fg.get("members") or []:
                if not isinstance(item, dict):
                    continue
                bits = [f"{item.get('name') or item.get('node_id')} ({item.get('role')})"]
                if item.get("is_self"):
                    bits.append("this host")
                bits.append(str(item.get("status") or "active"))
                lines.append(" · ".join(bits))
            links = data.get("links") or []
            if isinstance(links, list) and links:
                lines.append(f"{len(links)} GPU link(s)")
            members.set_text("\n".join(lines) if lines else "No fleet members to show.")
            return False

        run_bg(lambda: self.client.request("GET", "/file-api/ops/peer/status", timeout=15), apply_status)
        actions.set_visible(False)
        return page


class SettingsApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self.connect("activate", self.on_activate)
        self._pending_page = ""

    def do_command_line(self, command_line):
        args = list(command_line.get_arguments() or [])
        page = ""
        if "--page" in args:
            index = args.index("--page")
            if index + 1 < len(args):
                page = args[index + 1]
        self._pending_page = page
        self.activate()
        return 0

    def on_activate(self, _app) -> None:
        win = self.props.active_window
        if not win:
            win = SettingsWindow(self)
        win.present()
        page = self._pending_page
        self._pending_page = ""
        if page:
            win.show_page(page)


def main() -> None:
    Adw.init()
    raise SystemExit(SettingsApp().run(sys.argv))


if __name__ == "__main__":
    main()
