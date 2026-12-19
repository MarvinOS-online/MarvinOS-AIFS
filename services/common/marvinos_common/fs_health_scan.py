"""Filesystem health checks and /home RAG catch-up for the Files app."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from marvinos_common.config import Settings
from marvinos_common.db import PROCESSING_FAILURE_LIMIT, FSIRepository
from marvinos_common.util import is_indexable, iter_scannable_files

# ext4 and later Linux filesystems that ship an online or read-only checker.
SUPPORTED_FS_TYPES = frozenset(
    {
        "ext4",
        "btrfs",
        "xfs",
        "f2fs",
        "bcachefs",
    }
)
SKIP_FS_TYPES = frozenset(
    {
        "tmpfs",
        "devtmpfs",
        "proc",
        "sysfs",
        "devpts",
        "cgroup",
        "cgroup2",
        "overlay",
        "squashfs",
        "iso9660",
        "udf",
        "vfat",
        "msdos",
        "efivarfs",
        "autofs",
        "fusectl",
        "debugfs",
        "tracefs",
        "securityfs",
        "pstore",
        "bpf",
        "configfs",
        "hugetlbfs",
        "mqueue",
        "binfmt_misc",
        "rpc_pipefs",
        "nsfs",
        "ramfs",
    }
)

# File API runs as root without CAP_DAC_OVERRIDE, so it can write only
# root-owned state dirs such as the indexer directory.
RESULT_PATH = Path("/var/lib/marvinos/indexer/fs-health-scan.json")
RESULT_FALLBACK_PATH = Path("/run/marvinos/fs-health-scan.json")
RAG_READY = frozenset({"indexed", "skipped"})
PROC_OK = frozenset({"indexed", "unchanged", "pending_vision", "processing_vision"})

_lock = threading.Lock()
_state: dict[str, Any] = {
    "status": "idle",
    "phase": "",
    "progress": 0.0,
    "started_at": None,
    "finished_at": None,
    "output": "",
    "summary": "",
}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _which(name: str) -> str | None:
    search = os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin"
    return shutil.which(name, path=search)


def _run(cmd: list[str], timeout: float | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError:
        return 127, f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") + (exc.stderr or "")
        return 124, (out + f"\ntimeout after {timeout}s").strip()
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, text


def _device_key(source: str, fstype: str) -> tuple[str, str]:
    return (source.split("[", 1)[0], fstype)


def _mount_rank(mount: dict[str, str]) -> tuple[int, int, int, str]:
    """Prefer the real filesystem root over bind mounts of the same device."""
    target = mount["target"]
    source = mount["source"]
    bind = 1 if "[" in source else 0
    if target == "/":
        special = 0
    elif target == "/home":
        special = 1
    elif target == "/boot":
        special = 2
    else:
        special = 3
    return (bind, special, len(target), target)


def list_checkable_mounts() -> list[dict[str, str]]:
    """Return unique mounted filesystems that are ext4 or newer and checkable."""
    code, raw = _run(["findmnt", "-J", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"], timeout=15)
    filesystems: list[dict[str, Any]] = []
    if code == 0 and raw:
        try:
            filesystems = json.loads(raw).get("filesystems") or []
        except json.JSONDecodeError:
            filesystems = []

    best: dict[tuple[str, str], dict[str, str]] = {}

    def _walk(nodes: list[dict[str, Any]]) -> None:
        for node in nodes:
            fstype = str(node.get("fstype") or "")
            target = str(node.get("target") or "")
            source = str(node.get("source") or "")
            children = node.get("children") or []
            if children:
                _walk(children)
            if not target or fstype in SKIP_FS_TYPES:
                continue
            if fstype not in SUPPORTED_FS_TYPES:
                continue
            mount = {"target": target, "source": source, "fstype": fstype}
            key = _device_key(source, fstype)
            current = best.get(key)
            if current is None or _mount_rank(mount) < _mount_rank(current):
                best[key] = mount

    _walk(filesystems)
    mounts = list(best.values())
    mounts.sort(key=lambda m: (m["target"] != "/", m["target"]))
    return mounts


def _e2scrub_needs_fallback(output: str) -> bool:
    """True when e2scrub could not run, so a metadata check is still useful."""
    text = output.lower()
    needles = (
        "lvm",
        "logical volume",
        "not an ext",
        "not a block device",
        "no free",
        "insufficient",
        "snapshot",
        "permission denied",
        "operation not permitted",
        "must be on an lvm",
    )
    return any(needle in text for needle in needles)


def _ext4_metadata_clean(output: str) -> bool:
    """Read dumpe2fs superblock state without treating 'Errors behavior' as a fault."""
    state = ""
    error_count = None
    for raw in output.splitlines():
        line = raw.strip()
        lower = line.lower()
        if lower.startswith("filesystem state:"):
            state = line.split(":", 1)[1].strip().lower()
        elif lower.startswith("fs error count:"):
            try:
                error_count = int(line.split(":", 1)[1].strip().split()[0])
            except (IndexError, ValueError):
                error_count = None
    if error_count not in (None, 0):
        return False
    return state == "clean"


def check_filesystem(mount: dict[str, str]) -> dict[str, Any]:
    """Run the native health checker for one mounted filesystem."""
    fstype = mount["fstype"]
    target = mount["target"]
    source = mount["source"]
    result: dict[str, Any] = {
        "target": target,
        "source": source,
        "fstype": fstype,
        "tool": "",
        "ok": False,
        "output": "",
    }
    if fstype == "btrfs":
        tool = _which("btrfs")
        if not tool:
            result["output"] = "btrfs tool is not installed"
            return result
        result["tool"] = "btrfs scrub start -Br"
        # Read-only scrub verifies checksums without rewriting data.
        code, output = _run([tool, "scrub", "start", "-Br", target])
        stats_code, stats = _run([tool, "device", "stats", target], timeout=30)
        result["output"] = "\n".join(part for part in (output, stats) if part)
        result["ok"] = code == 0 and stats_code == 0
        return result
    if fstype == "ext4":
        device = source.split("[", 1)[0]
        # Bind-mount paths are not valid e2scrub targets; use the real mount.
        check_target = target if "[" not in source else device
        e2scrub = _which("e2scrub")
        e2scrub_ok = False
        if e2scrub:
            result["tool"] = "e2scrub"
            code, output = _run([e2scrub, check_target])
            result["output"] = output
            if code == 0:
                result["ok"] = True
                e2scrub_ok = True
            elif not _e2scrub_needs_fallback(output):
                result["ok"] = False
                return result
        dumpe2fs = _which("dumpe2fs")
        if dumpe2fs:
            result["tool"] = (result["tool"] + "+dumpe2fs").strip("+")
            code, output = _run([dumpe2fs, "-h", device], timeout=30)
            result["output"] = "\n".join(
                part for part in (result["output"], output) if part
            )
            if e2scrub_ok:
                result["ok"] = True
                return result
            result["ok"] = code == 0 and _ext4_metadata_clean(output)
            if result["ok"] and e2scrub and not e2scrub_ok:
                result["output"] = (
                    result["output"]
                    + "\nonline e2scrub was unavailable; dumpe2fs reports a clean filesystem"
                ).strip()
            return result
        if e2scrub_ok:
            result["ok"] = True
            return result
        result["output"] = result["output"] or "no ext4 checker available"
        return result
    if fstype == "xfs":
        scrub = _which("xfs_scrub")
        if scrub:
            result["tool"] = "xfs_scrub -n"
            code, output = _run([scrub, "-n", "-v", target])
            result["output"] = output
            result["ok"] = code == 0
            return result
        result["output"] = "xfs_scrub is not installed"
        return result
    if fstype == "f2fs":
        tool = _which("fsck.f2fs") or _which("fsck")
        if not tool:
            result["output"] = "fsck.f2fs is not installed"
            return result
        result["tool"] = f"{Path(tool).name} -n"
        cmd = [tool, "-n", source.split("[", 1)[0]] if tool.endswith("fsck.f2fs") else [
            tool,
            "-n",
            "-t",
            "f2fs",
            source.split("[", 1)[0],
        ]
        code, output = _run(cmd, timeout=120)
        result["output"] = output
        result["ok"] = code == 0
        return result
    if fstype == "bcachefs":
        tool = _which("bcachefs")
        if not tool:
            result["output"] = "bcachefs tool is not installed"
            return result
        result["tool"] = "bcachefs fsck -n"
        code, output = _run([tool, "fsck", "-n", source.split("[", 1)[0]])
        result["output"] = output
        result["ok"] = code == 0
        return result
    result["output"] = f"no checker mapped for {fstype}"
    return result


def _needs_reingest(row: dict[str, Any] | None) -> bool:
    if row is None:
        return True
    if int(row.get("deleted") or 0):
        return True
    status = str(row.get("processing_status") or "")
    rag = str(row.get("rag_status") or "")
    failures = int(row.get("processing_failures") or 0)
    permanent = int(row.get("processing_permanent") or 0)
    if status == "error" or permanent or failures >= PROCESSING_FAILURE_LIMIT:
        return True
    if status not in PROC_OK:
        return True
    content = str(row.get("content_type") or "")
    if content in {"text", "document"} and rag not in RAG_READY:
        return True
    if rag == "error":
        return True
    return False


def catchup_home_rag(
    settings: Settings,
    repo: FSIRepository,
    *,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """Find /home files missing from RAG or previously ignored and requeue them."""
    exclusions = settings.resolved_exclusions()
    path_prefixes = settings.resolved_exclusion_paths()
    exclude_hidden = settings.exclude_hidden
    indexable = settings.resolved_indexable_types()
    roots = [Path("/home")]
    known = repo.index_rows_for_catchup()
    missing = 0
    retried = 0
    skipped = 0
    scanned = 0
    queued_paths: list[str] = []

    for root in roots:
        if not root.exists():
            continue
        for path in iter_scannable_files(
            root,
            exclusions,
            exclude_hidden=exclude_hidden,
            path_prefixes=path_prefixes,
        ):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                if not is_indexable(path, indexable):
                    continue
            except OSError:
                continue
            scanned += 1
            path_str = str(path)
            row = known.get(path_str)
            if not _needs_reingest(row):
                skipped += 1
                continue
            if row is None or int(row.get("deleted") or 0):
                missing += 1
            else:
                retried += 1
            repo.reset_file_for_reingest(path_str)
            queued_paths.append(path_str)
            if progress and scanned % 250 == 0:
                progress(f"Scanning /home ({scanned} files)…", 0.55)

    queued = 0
    if queued_paths:
        queued = repo.enqueue_jobs_batch(
            "index",
            queued_paths,
            {"reason": "fs_health_catchup"},
        )
        # Files already extracted but missing RAG still need an embed pass.
        rag_paths = []
        refreshed = repo.index_rows_for_catchup()
        for path_str in queued_paths:
            row = refreshed.get(path_str) or {}
            if str(row.get("content_type") or "") in {"text", "document"} and str(
                row.get("rag_status") or ""
            ) not in RAG_READY:
                rag_paths.append(path_str)
        if rag_paths:
            repo.enqueue_jobs_batch(
                "rag_index",
                rag_paths,
                {"reason": "fs_health_catchup"},
            )
    return {
        "scanned": scanned,
        "already_in_rag": skipped,
        "missing": missing,
        "retried_failed": retried,
        "queued": queued,
    }


def _append(lines: list[str], text: str) -> None:
    if text:
        lines.append(text)


def _write_result(snapshot: dict[str, Any]) -> None:
    payload = json.dumps(snapshot, indent=2) + "\n"
    for path in (RESULT_PATH, RESULT_FALLBACK_PATH):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
            return
        except OSError:
            continue


def _read_result() -> dict[str, Any] | None:
    for path in (RESULT_PATH, RESULT_FALLBACK_PATH):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _publish(update: dict[str, Any]) -> None:
    with _lock:
        _state.update(update)
        snapshot = dict(_state)
    _write_result(snapshot)


def current_scan_state() -> dict[str, Any]:
    with _lock:
        if _state.get("status") != "idle" or _state.get("output"):
            return dict(_state)
    stored = _read_result()
    if stored is not None:
        return stored
    with _lock:
        return dict(_state)


def _run_scan(settings: Settings, repo: FSIRepository) -> None:
    lines: list[str] = [f"Filesystem health scan started {_now()}"]
    _publish(
        {
            "status": "running",
            "phase": "filesystems",
            "progress": 0.05,
            "started_at": _now(),
            "finished_at": None,
            "output": "\n".join(lines),
            "summary": "Checking filesystems…",
        }
    )
    mounts = list_checkable_mounts()
    fs_results: list[dict[str, Any]] = []
    if not mounts:
        _append(lines, "No ext4-or-newer mounted filesystems found to check.")
    for idx, mount in enumerate(mounts, start=1):
        _publish(
            {
                "phase": "filesystems",
                "progress": 0.05 + 0.45 * ((idx - 1) / max(1, len(mounts))),
                "summary": f"Checking {mount['fstype']} on {mount['target']}…",
                "output": "\n".join(lines),
            }
        )
        _append(
            lines,
            f"\n== {mount['fstype']} {mount['target']} ({mount['source']}) ==",
        )
        checked = check_filesystem(mount)
        fs_results.append(checked)
        _append(lines, f"tool: {checked.get('tool') or 'none'}")
        _append(lines, checked.get("output") or "(no output)")
        _append(lines, "result: ok" if checked.get("ok") else "result: PROBLEM")

    def _home_progress(msg: str, frac: float) -> None:
        _publish(
            {
                "phase": "home-rag",
                "progress": frac,
                "summary": msg,
                "output": "\n".join(lines),
            }
        )

    _publish(
        {
            "phase": "home-rag",
            "progress": 0.55,
            "summary": "Scanning /home for files missing from RAG…",
            "output": "\n".join(lines),
        }
    )
    _append(lines, "\n== /home RAG catch-up ==")
    catchup = catchup_home_rag(settings, repo, progress=_home_progress)
    _append(
        lines,
        (
            f"scanned={catchup['scanned']} already_ok={catchup['already_in_rag']} "
            f"missing={catchup['missing']} retried_failed={catchup['retried_failed']} "
            f"queued={catchup['queued']}"
        ),
    )
    problems = [r for r in fs_results if not r.get("ok")]
    summary = (
        f"{len(fs_results)} filesystem(s) checked, {len(problems)} problem(s); "
        f"{catchup['queued']} file(s) queued for RAG"
    )
    _append(lines, f"\n{summary}")
    _append(lines, f"Finished {_now()}")
    _publish(
        {
            "status": "done",
            "phase": "done",
            "progress": 1.0,
            "finished_at": _now(),
            "output": "\n".join(lines),
            "summary": summary,
            "filesystems": fs_results,
            "catchup": catchup,
        }
    )


def start_scan(settings: Settings, repo: FSIRepository) -> dict[str, Any]:
    with _lock:
        if _state.get("status") == "running":
            return dict(_state)
        _state.update(
            {
                "status": "running",
                "phase": "starting",
                "progress": 0.0,
                "started_at": _now(),
                "finished_at": None,
                "output": "Starting filesystem health scan…",
                "summary": "Starting…",
            }
        )
    thread = threading.Thread(
        target=_run_scan,
        args=(settings, repo),
        daemon=True,
        name="fs-health-scan",
    )
    thread.start()
    return current_scan_state()
