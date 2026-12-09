"""Drive health window: SMART status and errors for every disk."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gi.repository import Adw, Gtk


def _fmt_bytes(n) -> str:
    try:
        value = float(n or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1000 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1000
    return "—"


def _assessment_class(assessment: str) -> str:
    if assessment == "passed":
        return "success"
    if assessment == "warning":
        return "warning"
    return "error"


def show_drive_health_dialog(
    parent: Gtk.Window | None,
    *,
    on_silence: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> Adw.Window:
    win = Adw.Window(title="Drive health", transient_for=parent, modal=True)
    win.set_default_size(720, 560)

    header = Adw.HeaderBar()
    refresh_btn = Gtk.Button(label="Refresh")
    refresh_btn.add_css_class("suggested-action")
    header.pack_start(refresh_btn)
    clear_warnings_btn = Gtk.Button(label="Clear warnings")
    clear_warnings_btn.set_tooltip_text(
        "Silence all current non-critical SMART warnings. "
        "The Drive health button stays green until a silenced counter rises "
        "or a new warning appears."
    )
    header.pack_start(clear_warnings_btn)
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
    summary.set_text("Checking drives…")

    scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    body.set_margin_start(16)
    body.set_margin_end(16)
    body.set_margin_top(8)
    body.set_margin_bottom(16)
    scroll.set_child(body)

    outer.append(summary)
    outer.append(scroll)
    win.set_content(outer)

    def clear() -> None:
        child = body.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            body.remove(child)
            child = nxt

    def apply_error(message: str) -> None:
        clear()
        summary.set_text("Drive health unavailable")
        label = Gtk.Label(label=message, xalign=0, wrap=True, selectable=True)
        label.add_css_class("error")
        body.append(label)

    def apply_data(data: dict) -> None:
        clear()
        drives = data.get("drives") or []
        failing = sum(1 for d in drives if d.get("assessment") == "failing")
        warning = sum(1 for d in drives if d.get("assessment") == "warning")
        unavailable = sum(1 for d in drives if d.get("assessment") == "unavailable")
        bits = [f"{len(drives)} drive{'s' if len(drives) != 1 else ''}"]
        if failing:
            bits.append(f"{failing} failing")
        if warning:
            bits.append(f"{warning} warning")
        if unavailable:
            bits.append(f"{unavailable} unavailable")
        if not (failing or warning or unavailable) and drives:
            bits.append("no SMART errors")
        if data.get("smartctl") is False:
            bits.append("smartctl is not installed")
        summary.set_text(" · ".join(bits))
        if not drives:
            note = Gtk.Label(
                label=data.get("error") or "No disks reported.",
                xalign=0,
                wrap=True,
            )
            body.append(note)
            return
        for drive in drives:
            frame = Gtk.Frame()
            pad = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            pad.set_margin_start(10)
            pad.set_margin_end(10)
            pad.set_margin_top(8)
            pad.set_margin_bottom(8)
            frame.set_child(pad)
            body.append(frame)

            model = (drive.get("model") or "Unknown disk").strip()
            title = Gtk.Label(
                label=f"{drive.get('name')}  ·  {model}  ·  {_fmt_bytes(drive.get('size_bytes'))}",
                xalign=0,
                wrap=True,
                selectable=True,
            )
            title.add_css_class("heading")
            pad.append(title)

            assessment = str(drive.get("assessment") or "unavailable")
            status = Gtk.Label(
                label=str(drive.get("summary") or assessment.upper()),
                xalign=0,
                wrap=True,
                selectable=True,
            )
            status.add_css_class(_assessment_class(assessment))
            pad.append(status)

            meta_bits = []
            if drive.get("serial"):
                meta_bits.append(f"serial {drive.get('serial')}")
            if drive.get("transport"):
                meta_bits.append(str(drive.get("transport")))
            if drive.get("rotational"):
                meta_bits.append("HDD")
            elif drive.get("transport") == "nvme" or str(drive.get("name") or "").startswith("nvme"):
                meta_bits.append("SSD")
            if meta_bits:
                meta = Gtk.Label(label=" · ".join(meta_bits), xalign=0, wrap=True, selectable=True)
                meta.add_css_class("dim-label")
                meta.add_css_class("caption")
                pad.append(meta)

            for problem in drive.get("problems") or []:
                row = Gtk.Box(spacing=8)
                line = Gtk.Label(
                    label=str(problem.get("text") or ""),
                    xalign=0,
                    wrap=True,
                    selectable=True,
                    hexpand=True,
                )
                if problem.get("silenced"):
                    line.add_css_class("dim-label")
                elif problem.get("severity") == "failing" or problem.get("retriggered"):
                    line.add_css_class("error")
                else:
                    line.add_css_class("warning")
                row.append(line)
                can_silence = (
                    on_silence is not None
                    and problem.get("silenceable")
                    and problem.get("severity") == "warning"
                    and not problem.get("silenced")
                    and problem.get("count") is not None
                )
                if can_silence:
                    silence_btn = Gtk.Button(label="Silence")
                    silence_btn.set_tooltip_text(
                        "Hide this warning until its counter rises above the current value"
                    )
                    silence_btn.connect(
                        "clicked",
                        lambda *_a, d=drive, p=problem: on_silence(d, p),
                    )
                    row.append(silence_btn)
                pad.append(row)

            for attr in drive.get("attributes") or []:
                line = Gtk.Label(
                    label=f"{attr.get('label')}: {attr.get('raw')}",
                    xalign=0,
                    selectable=True,
                )
                line.add_css_class("caption")
                pad.append(line)

            error_count = drive.get("error_count")
            if error_count == 0:
                clean = Gtk.Label(label="SMART error log: none", xalign=0, selectable=True)
                clean.add_css_class("caption")
                pad.append(clean)
            for err_line in drive.get("recent_errors") or []:
                line = Gtk.Label(label=str(err_line), xalign=0, wrap=True, selectable=True)
                line.add_css_class("caption")
                pad.append(line)
            if drive.get("self_test"):
                line = Gtk.Label(
                    label=f"Last self-test: {drive.get('self_test')}",
                    xalign=0,
                    wrap=True,
                    selectable=True,
                )
                line.add_css_class("caption")
                pad.append(line)

    def set_busy(busy: bool) -> None:
        refresh_btn.set_sensitive(not busy)
        clear_warnings_btn.set_sensitive(not busy)
        if busy:
            summary.set_text("Checking drives…")

    win.refresh_btn = refresh_btn
    win.clear_warnings_btn = clear_warnings_btn
    win.apply_data = apply_data
    win.apply_error = apply_error
    win.set_busy = set_busy
    win.present()
    return win
