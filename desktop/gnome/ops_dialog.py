"""Ops insights dialog: queues, GPUs, endpoints, and service logs."""

from __future__ import annotations

from gi.repository import Adw, Gdk, Gtk, Pango


def _roles_bits(item: dict) -> str:
    bits = []
    if item.get("text"):
        bits.append("text")
    if item.get("rag"):
        bits.append("rag")
    if item.get("vision"):
        bits.append("vision")
    return ",".join(bits) or "—"


def format_log_health_report(data: dict) -> str:
    """Plain-text WARNING/ERROR summary for the Log health tab."""
    lines: list[str] = []
    assessment = str((data or {}).get("assessment") or "ok")
    lines.append(f"Assessment: {assessment}")
    lines.append(f"Scanned: {(data or {}).get('scanned_at') or '—'}")
    lines.append((data or {}).get("summary") or "")
    lines.append("")
    by_file = (data or {}).get("by_file") or []
    if by_file:
        lines.append("== By log file ==")
        for row in by_file:
            lines.append(
                f"  {row.get('name')}: "
                f"{int(row.get('errors') or 0)} error(s), "
                f"{int(row.get('warnings') or 0)} warning(s)"
            )
        lines.append("")
    samples = (data or {}).get("samples") or []
    if samples:
        lines.append("== Recent WARNING / ERROR lines ==")
        for item in samples:
            level = str(item.get("level") or "?").upper()
            log_name = item.get("log") or "?"
            text = item.get("line") or ""
            lines.append(f"[{level}] {log_name}")
            lines.append(f"  {text}")
    elif assessment == "ok":
        lines.append("No warning or error lines in the scanned log tails.")
    return "\n".join(lines).strip()


def format_ops_report(data: dict) -> str:
    """Plain-text snapshot for the Insights tab / clipboard."""
    lines: list[str] = []
    queues = data.get("queues") or {}
    lines.append(f"Generated: {data.get('generated_at') or '—'}")
    lines.append("")
    lines.append("== Queues ==")
    lines.append(f"Vision waiting: {int(queues.get('vision_waiting') or 0):,}")
    lines.append(f"RAG waiting: {int(queues.get('rag_waiting') or 0):,}")
    lines.append(f"Pending+processing jobs: {int(queues.get('pending_jobs') or 0):,}")
    lines.append(f"File errors: {int(queues.get('errors') or 0):,}")
    by_status = queues.get("files_by_status") or {}
    if isinstance(by_status, dict) and by_status:
        top = sorted(by_status.items(), key=lambda kv: int(kv[1] or 0), reverse=True)
        lines.append(
            "Files by status: "
            + ", ".join(f"{k}={int(v):,}" for k, v in top[:10])
        )
    jobs = queues.get("jobs_by_type") or []
    if jobs:
        lines.append("Jobs (active):")
        for row in jobs[:12]:
            lines.append(
                f"  {row.get('job_type')}/{row.get('status')}: {int(row.get('count') or 0):,}"
            )
    lines.append("")
    lines.append("== GPUs ==")
    for gpu in data.get("gpus") or []:
        name = gpu.get("name") or gpu.get("model") or f"GPU {gpu.get('index')}"
        lines.append(
            f"  [{gpu.get('index', '?')}] {name}: "
            f"{gpu.get('util_percent')}% util · "
            f"{gpu.get('mem_used_mib')}/{gpu.get('mem_total_mib')} MiB"
        )
    if not data.get("gpus"):
        lines.append("  (none reported)")
    lines.append("")
    lines.append("== Endpoints ==")
    for ep in data.get("endpoints") or []:
        state = "busy" if not ep.get("idle") else "idle"
        reach = "up" if ep.get("reachable") else "DOWN"
        busy = ",".join(ep.get("busy_roles") or []) or "—"
        probe = ep.get("probe") or {}
        lat = probe.get("latency_ms")
        lat_bit = f"{lat}ms" if lat is not None else "—"
        lines.append(
            f"  {ep.get('url')} [{_roles_bits(ep)}] {state}/{reach} "
            f"busy={busy} probe={lat_bit}"
        )
        if probe.get("error"):
            lines.append(f"    error: {probe.get('error')}")
    lines.append("")
    lines.append("== Hints ==")
    for hint in data.get("hints") or ["(none)"]:
        lines.append(f"- {hint}")
    return "\n".join(lines)


def show_ops_dialog(
    parent: Gtk.Window | None,
    *,
    fetch_insights,
    fetch_log,
    notify=None,
    ask_chat=None,
) -> Adw.Window:
    """Open the Ops Insights window.

    ``fetch_insights`` / ``fetch_log`` are callables that return dict payloads
    (or raise). The dialog runs them on demand via the provided helpers.
    """
    win = Adw.Window(title="Ops insights", transient_for=parent, modal=True)
    win.set_default_size(860, 640)

    header = Adw.HeaderBar()
    refresh_btn = Gtk.Button(label="Refresh")
    refresh_btn.add_css_class("suggested-action")
    header.pack_start(refresh_btn)
    clear_health_btn = Gtk.Button(label="Clear warnings / errors")
    clear_health_btn.set_tooltip_text(
        "Acknowledge current log issues. The Ops button stays green until new "
        "warnings or errors appear after this clear."
    )
    header.pack_start(clear_health_btn)
    copy_btn = Gtk.Button(label="Copy report")
    header.pack_start(copy_btn)
    ask_btn = Gtk.Button(label="Ask Chat about this failure")
    ask_btn.set_tooltip_text("Open Chat in host-diagnosis mode with a redacted service bundle")
    header.pack_start(ask_btn)
    if ask_chat:
        ask_btn.connect("clicked", lambda *_: ask_chat(""))
    else:
        ask_btn.set_sensitive(False)
    close_btn = Gtk.Button(label="Close")
    close_btn.connect("clicked", lambda *_: win.close())
    header.pack_end(close_btn)

    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    outer.append(header)

    stack = Adw.ViewStack()
    switcher = Adw.ViewSwitcher()
    switcher.set_stack(stack)
    switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
    switcher.set_margin_start(12)
    switcher.set_margin_end(12)
    switcher.set_margin_top(6)
    outer.append(switcher)

    # --- Log health tab (warning/error summary from service logs) ---
    health_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    health_box.set_margin_start(12)
    health_box.set_margin_end(12)
    health_box.set_margin_top(8)
    health_box.set_margin_bottom(12)
    health_heading = Gtk.Label(xalign=0, wrap=True, selectable=True)
    health_heading.add_css_class("heading")
    health_heading.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    health_heading.set_text("Log health")
    health_view = Gtk.TextView(
        editable=False,
        cursor_visible=False,
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        monospace=True,
        vexpand=True,
        hexpand=True,
    )
    health_view.set_left_margin(8)
    health_view.set_right_margin(8)
    health_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    health_scroll.set_child(health_view)
    health_box.append(health_heading)
    health_box.append(health_scroll)
    stack.add_titled(health_box, "log_health", "Log health")

    # --- Insights tab ---
    insights_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    insights_box.set_margin_start(12)
    insights_box.set_margin_end(12)
    insights_box.set_margin_top(8)
    insights_box.set_margin_bottom(12)
    hints_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
    hints_label.add_css_class("heading")
    hints_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    insights_view = Gtk.TextView(
        editable=False,
        cursor_visible=False,
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        monospace=True,
        vexpand=True,
        hexpand=True,
    )
    insights_view.set_left_margin(8)
    insights_view.set_right_margin(8)
    insights_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    insights_scroll.set_child(insights_view)
    insights_box.append(hints_label)
    insights_box.append(insights_scroll)
    stack.add_titled(insights_box, "insights", "Insights")

    # --- Logs tab ---
    logs_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    logs_box.set_margin_start(12)
    logs_box.set_margin_end(12)
    logs_box.set_margin_top(8)
    logs_box.set_margin_bottom(12)
    log_row = Gtk.Box(spacing=8)
    log_dropdown = Gtk.DropDown.new_from_strings(["vision_indexer"])
    log_dropdown.set_hexpand(True)
    load_log_btn = Gtk.Button(label="Load log")
    log_row.append(log_dropdown)
    log_row.append(load_log_btn)
    log_meta = Gtk.Label(label="Pick a log and Load", xalign=0)
    log_meta.add_css_class("dim-label")
    log_meta.add_css_class("caption")
    log_view = Gtk.TextView(
        editable=False,
        cursor_visible=False,
        wrap_mode=Gtk.WrapMode.CHAR,
        monospace=True,
        vexpand=True,
        hexpand=True,
    )
    log_view.set_left_margin(8)
    log_view.set_right_margin(8)
    log_scroll = Gtk.ScrolledWindow(vexpand=True, hexpand=True)
    log_scroll.set_child(log_view)
    logs_box.append(log_row)
    logs_box.append(log_meta)
    logs_box.append(log_scroll)
    stack.add_titled(logs_box, "logs", "Logs")

    outer.append(stack)
    win.set_content(outer)

    state: dict = {"report": "", "health_report": "", "log_names": ["vision_indexer"]}

    def _selected_log_name() -> str:
        model = log_dropdown.get_model()
        idx = log_dropdown.get_selected()
        if model is None or idx < 0:
            return "vision_indexer"
        item = model.get_string(idx)
        return (item or "vision_indexer").removesuffix(".log")

    def _set_log_names(names: list[str]) -> None:
        cleaned = []
        for name in names or []:
            base = str(name).removesuffix(".log")
            if base and base not in cleaned:
                cleaned.append(base)
        if not cleaned:
            cleaned = ["vision_indexer", "rag_indexer", "indexer", "file_api"]
        state["log_names"] = cleaned
        log_dropdown.set_model(Gtk.StringList.new(cleaned))
        # Prefer vision log when present.
        prefer = 0
        for i, name in enumerate(cleaned):
            if name == "vision_indexer":
                prefer = i
                break
        log_dropdown.set_selected(prefer)

    def apply_insights(data: dict) -> None:
        report = format_ops_report(data if isinstance(data, dict) else {})
        state["report"] = report
        hints = (data or {}).get("hints") or []
        hints_label.set_text(hints[0] if hints else "Ops snapshot")
        tips = "\n".join(f"• {h}" for h in hints[1:4])
        if tips:
            hints_label.set_tooltip_text(tips)
        insights_view.get_buffer().set_text(report)
        _set_log_names(list((data or {}).get("log_files") or []))

    def apply_log_health(data: dict, *, focus: bool = False) -> None:
        payload = data if isinstance(data, dict) else {}
        report = format_log_health_report(payload)
        state["health_report"] = report
        assessment = str(payload.get("assessment") or "ok")
        health_heading.set_text(payload.get("summary") or f"Log health: {assessment}")
        health_view.get_buffer().set_text(report or "(no log health data)")
        if focus and assessment in {"warning", "error"}:
            stack.set_visible_child_name("log_health")

    def apply_log(data: dict) -> None:
        content = (data or {}).get("content") or "(empty)"
        name = (data or {}).get("name") or _selected_log_name()
        chars = (data or {}).get("chars")
        log_meta.set_text(f"{name} · {chars or len(content)} chars (tail)")
        log_view.get_buffer().set_text(content)

    def on_copy(*_a) -> None:
        visible = stack.get_visible_child_name() or "insights"
        if visible == "log_health":
            text = state.get("health_report") or ""
        else:
            text = state.get("report") or ""
        display = Gdk.Display.get_default()
        if not text or display is None:
            if notify:
                notify("Nothing to copy")
            return
        display.get_clipboard().set(text)
        if notify:
            notify("Ops report copied")

    copy_btn.connect("clicked", on_copy)

    # Parent window wires refresh/load via these attributes.
    win.apply_insights = apply_insights  # type: ignore[attr-defined]
    win.apply_log_health = apply_log_health  # type: ignore[attr-defined]
    win.apply_log = apply_log  # type: ignore[attr-defined]
    win.refresh_btn = refresh_btn  # type: ignore[attr-defined]
    win.load_log_btn = load_log_btn  # type: ignore[attr-defined]
    win.clear_health_btn = clear_health_btn  # type: ignore[attr-defined]
    win.selected_log_name = _selected_log_name  # type: ignore[attr-defined]
    win._fetch_insights = fetch_insights  # type: ignore[attr-defined]
    win._fetch_log = fetch_log  # type: ignore[attr-defined]
    win.stack = stack  # type: ignore[attr-defined]

    win.present()
    return win
