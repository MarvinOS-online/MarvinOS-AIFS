"""Local btrfs snapshot generations for MarvinOS Files and the Web Console."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

CONFIG_DIR = Path("/var/lib/marvinos/snapshots")
CONFIG_PATH = CONFIG_DIR / "config.json"
STATE_PATH = CONFIG_DIR / "state.json"
PINS_PATH = CONFIG_DIR / "pins.json"
LOCK_PATH = Path("/run/marvinos/snapshot.lock")
PIN_DAYS = 7
TOPLEVEL_MOUNT = Path("/run/marvinos/btrfs-root")
RESCUE_ROOT = Path("/run/marvinos/rescue")
RESCUE_TOPLEVEL = RESCUE_ROOT / "btrfs"
RESCUE_ROOTFS = RESCUE_ROOT / "rootfs"
RESCUE_BOOT = RESCUE_ROOT / "boot"
RESCUE_ESP = RESCUE_ROOT / "efi"
STORE_NAME = "@marvinos-snapshots"
TIMER_UNIT = "marvinos-snapshot.timer"
TIMER_DROPIN_DIR = Path("/etc/systemd/system/marvinos-snapshot.timer.d")
ID_RE = re.compile(
    r"^(?:[0-9]{8}-[0-9]{6}|[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2})(?:-[0-9]+)?$"
)
LIVE_BOOT_PATHS = {Path("/boot"), Path("/boot/efi"), Path("/efi")}

DEFAULT_CONFIG: dict[str, Any] = {
    "schedule_enabled": False,
    "schedule": "daily",
    "hour": 3,
    "keep": 14,
    "keep_received": 14,
    "space_cap_percent": 25,
    "send_peer_id": "",
    "send_mode": "auto",
}

_lock = threading.Lock()
_op_lock = threading.Lock()
_file_lock_fd: int | None = None
_mount_lock = threading.Lock()
_mount_refs = 0
_state: dict[str, Any] = {
    "status": "idle",
    "phase": "",
    "progress": 0.0,
    "summary": "",
    "output": "",
    "error": None,
    "reboot_required": False,
}

RunFn = Callable[..., subprocess.CompletedProcess[str]]


class SnapshotError(RuntimeError):
    """User-facing snapshot engine error."""


@dataclass
class SnapshotTarget:
    """Disk the snapshot engine should read or restore."""

    device: str
    toplevel_mount: Path
    boot_path: Path
    esp_path: Path
    root_subvol: str = "@"
    home_subvol: str | None = "@home"
    rescue: bool = False


_target_override: SnapshotTarget | None = None


def live_target() -> SnapshotTarget:
    cap = capability()
    boot, esp = _live_boot_paths()
    return SnapshotTarget(
        device=str(cap.get("root_device") or ""),
        toplevel_mount=TOPLEVEL_MOUNT,
        boot_path=boot,
        esp_path=esp,
        root_subvol=str(cap.get("root_subvol") or "@"),
        home_subvol=cap.get("home_subvol"),
        rescue=False,
    )


def current_target() -> SnapshotTarget:
    if _target_override is not None:
        return _target_override
    return live_target()


@contextmanager
def using_target(target: SnapshotTarget) -> Iterator[SnapshotTarget]:
    global _target_override
    previous = _target_override
    _target_override = target
    try:
        yield target
    finally:
        _target_override = previous


def _run(
    args: list[str],
    *,
    timeout: float = 600.0,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=check,
        timeout=timeout,
        text=True,
        input=input_text,
        capture_output=True,
    )


def _which(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        candidate = Path(prefix) / name
        if candidate.is_file():
            return str(candidate)
    return None


def _now() -> datetime:
    return datetime.now().astimezone()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _set_state(**kwargs: Any) -> None:
    with _lock:
        _state.update(kwargs)
        _persist_state_unlocked()


def _persist_state_unlocked() -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(_state, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def current_operation() -> dict[str, Any]:
    with _lock:
        if STATE_PATH.is_file() and _state.get("status") == "idle":
            try:
                saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and saved.get("status") in {"done", "error"}:
                    return dict(saved)
            except (OSError, json.JSONDecodeError):
                pass
        return dict(_state)


def _append_output(line: str) -> None:
    with _lock:
        prev = str(_state.get("output") or "")
        _state["output"] = (prev + line.rstrip() + "\n")[-20000:]
        _persist_state_unlocked()


def default_config() -> dict[str, Any]:
    return dict(DEFAULT_CONFIG)


def load_config() -> dict[str, Any]:
    cfg = default_config()
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    cfg.update({k: raw[k] for k in DEFAULT_CONFIG if k in raw})
    return normalize_config(cfg)


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw or {}
    schedule = str(src.get("schedule") or "daily").strip().lower()
    if schedule not in {"hourly", "daily", "weekly"}:
        schedule = "daily"
    try:
        hour = int(src.get("hour", 3))
    except (TypeError, ValueError):
        hour = 3
    hour = max(0, min(23, hour))
    try:
        keep = int(src.get("keep", 14))
    except (TypeError, ValueError):
        keep = 14
    keep = max(1, min(365, keep))
    try:
        keep_received = int(src.get("keep_received", 14))
    except (TypeError, ValueError):
        keep_received = 14
    keep_received = max(1, min(365, keep_received))
    try:
        cap = int(src.get("space_cap_percent", 25))
    except (TypeError, ValueError):
        cap = 25
    cap = max(1, min(90, cap))
    send_mode = str(src.get("send_mode") or "auto").strip().lower()
    if send_mode not in {"auto", "full", "incremental"}:
        send_mode = "auto"
    return {
        "schedule_enabled": bool(src.get("schedule_enabled")),
        "schedule": schedule,
        "hour": hour,
        "keep": keep,
        "keep_received": keep_received,
        "space_cap_percent": cap,
        "send_peer_id": str(src.get("send_peer_id") or "").strip(),
        "send_mode": send_mode,
    }


def _restrict_config_perms() -> None:
    try:
        os.chmod(CONFIG_DIR, 0o750)
    except OSError:
        pass
    try:
        import grp

        gid = grp.getgrnam("marvinos").gr_gid
        os.chown(CONFIG_DIR, 0, gid)
        if CONFIG_PATH.is_file():
            os.chown(CONFIG_PATH, 0, gid)
    except (KeyError, OSError, ImportError):
        pass
    try:
        if CONFIG_PATH.is_file():
            os.chmod(CONFIG_PATH, 0o640)
    except OSError:
        pass


def save_config(raw: dict[str, Any]) -> dict[str, Any]:
    cfg = normalize_config({**load_config(), **(raw or {})})
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    _restrict_config_perms()
    apply_timer(cfg)
    return cfg


def calendar_spec(cfg: dict[str, Any]) -> str:
    kind = str(cfg.get("schedule") or "daily")
    hour = int(cfg.get("hour") or 3)
    if kind == "hourly":
        return "hourly"
    if kind == "weekly":
        return f"Sun *-*-* {hour:02d}:00:00"
    return f"*-*-* {hour:02d}:00:00"


def apply_timer(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = normalize_config(cfg or load_config())
    spec = calendar_spec(cfg)
    try:
        TIMER_DROPIN_DIR.mkdir(parents=True, exist_ok=True)
        dropin = TIMER_DROPIN_DIR / "schedule.conf"
        dropin.write_text(
            "[Timer]\nOnCalendar=\nOnCalendar=" + spec + "\nPersistent=true\n",
            encoding="utf-8",
        )
        _run(["systemctl", "daemon-reload"], timeout=30, check=False)
        if cfg["schedule_enabled"]:
            _run(["systemctl", "enable", "--now", TIMER_UNIT], timeout=30, check=False)
        else:
            _run(["systemctl", "disable", "--now", TIMER_UNIT], timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        pass
    return {"timer": TIMER_UNIT, "calendar": spec, "enabled": bool(cfg["schedule_enabled"])}


def _findmnt(target: str, key: str) -> str:
    if not _which("findmnt"):
        return ""
    try:
        proc = _run(["findmnt", "-no", key, "-T", target], timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip().splitlines()[0].strip() if proc.stdout else ""


def _device_from_source(source: str) -> str:
    return (source or "").split("[", 1)[0].strip()


def _subvol_from_source(source: str) -> str:
    if "[" in source and source.endswith("]"):
        inner = source[source.find("[") + 1 : -1]
        return inner.lstrip("/")
    return ""


def capability() -> dict[str, Any]:
    fstype = _findmnt("/", "FSTYPE").lower()
    source = _findmnt("/", "SOURCE")
    tools = {
        "btrfs": bool(_which("btrfs")),
        "zstd": bool(_which("zstd")),
        "tar": bool(_which("tar")),
        "findmnt": bool(_which("findmnt")),
    }
    supported = fstype == "btrfs" and all(tools.values())
    reason = ""
    if fstype != "btrfs":
        reason = f"Root filesystem is {fstype or 'unknown'}, not btrfs."
    elif not all(tools.values()):
        missing = [name for name, ok in tools.items() if not ok]
        reason = "Missing tools: " + ", ".join(missing)
    root_subvol = _subvol_from_source(source) or "@"
    home_target = _findmnt("/home", "TARGET")
    home_fs = _findmnt("/home", "FSTYPE").lower()
    home_src = _findmnt("/home", "SOURCE")
    home_subvol = None
    if home_target == "/home" and home_fs == "btrfs":
        candidate = _subvol_from_source(home_src)
        if candidate and candidate != root_subvol:
            home_subvol = candidate
    return {
        "supported": supported,
        "reason": reason,
        "root_fstype": fstype or None,
        "root_source": source or None,
        "root_device": _device_from_source(source) or None,
        "root_subvol": root_subvol,
        "home_fstype": home_fs or None,
        "home_subvol": home_subvol,
        "tools": tools,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _fast_tree_bytes(path: Path) -> int:
    """Count archive/manifest bytes and skip snapshot subvolume trees.

    Walking `@` / `@home` snapshots stats the whole OS and can stall File API
    for minutes. Apparent snapshot size is also the wrong space-cap input.
    """
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name not in {"root", "home"}]
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _volume_bytes(device: str) -> int:
    try:
        st = os.statvfs("/")
        return int(st.f_frsize * st.f_blocks)
    except OSError:
        pass
    if device and _which("btrfs"):
        try:
            proc = _run(["btrfs", "filesystem", "usage", "-b", "/"], timeout=30, check=False)
            for line in (proc.stdout or "").splitlines():
                if "Device size:" in line:
                    nums = re.findall(r"[0-9]+", line)
                    if nums:
                        return int(nums[0])
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return 0


def space_status(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = normalize_config(cfg or load_config())
    target = current_target()
    if target.rescue:
        volume = 0
        try:
            st = os.statvfs(str(target.toplevel_mount))
            volume = int(st.f_frsize * st.f_blocks)
        except OSError:
            volume = _volume_bytes(target.device)
    else:
        cap_info = capability()
        volume = _volume_bytes(str(cap_info.get("root_device") or ""))
    store = _store_path()
    used = _fast_tree_bytes(store) if store.exists() else 0
    cap_bytes = int(volume * (int(cfg["space_cap_percent"]) / 100.0)) if volume else 0
    return {
        "volume_bytes": volume,
        "used_bytes": used,
        "cap_percent": int(cfg["space_cap_percent"]),
        "cap_bytes": cap_bytes,
        "over_cap": bool(cap_bytes and used > cap_bytes),
    }


def _store_path() -> Path:
    return current_target().toplevel_mount / STORE_NAME


def _ensure_toplevel() -> Path:
    global _mount_refs
    target = current_target()
    if not target.rescue:
        cap = capability()
        if not cap["supported"]:
            raise SnapshotError(cap["reason"] or "Snapshots are not supported on this host.")
        if not target.device:
            target.device = str(cap.get("root_device") or "")
    device = str(target.device or "")
    if not device:
        raise SnapshotError("Could not resolve the btrfs device for the snapshot target.")
    mountpoint = target.toplevel_mount
    with _mount_lock:
        mountpoint.mkdir(parents=True, exist_ok=True)
        mounted = _findmnt(str(mountpoint), "TARGET")
        if mounted != str(mountpoint):
            proc = _run(
                ["mount", "-o", "subvolid=5", device, str(mountpoint)],
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or "mount failed").strip()
                raise SnapshotError(f"Could not mount btrfs top-level: {err}")
        store = _store_path()
        if not store.exists():
            proc = _run(["btrfs", "subvolume", "create", str(store)], timeout=30, check=False)
            if proc.returncode != 0:
                store.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(store, 0o750)
        except OSError:
            pass
        _mount_refs += 1
        return mountpoint


def _umount_path(path: Path) -> None:
    mounted = _findmnt(str(path), "TARGET")
    if mounted == str(path):
        _run(["umount", str(path)], timeout=30, check=False)


def _release_toplevel() -> None:
    global _mount_refs
    with _mount_lock:
        if _mount_refs > 0:
            _mount_refs -= 1
        if _mount_refs == 0:
            _umount_path(current_target().toplevel_mount)


def release_rescue_mounts() -> None:
    for path in (RESCUE_ESP, RESCUE_BOOT, RESCUE_ROOTFS, RESCUE_TOPLEVEL):
        _umount_path(path)


def _new_id(store: Path) -> str:
    base = _now().strftime("%Y-%m-%d_%H-%M-%S")
    candidate = base
    n = 2
    while (store / candidate).exists():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def display_snapshot_id(snap_id: str, created_at: str | None = None) -> str:
    """Return a local, human-readable snapshot label."""
    stamp = str(created_at or "").strip()
    parsed: datetime | None = None
    if stamp:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone()
        except ValueError:
            parsed = None
    if parsed is None:
        value = str(snap_id or "")
        for fmt in ("%Y-%m-%d_%H-%M-%S", "%Y%m%d-%H%M%S"):
            try:
                parsed = datetime.strptime(value[:19] if fmt.startswith("%Y-%") else value[:15], fmt).replace(
                    tzinfo=_now().tzinfo
                )
                break
            except ValueError:
                continue
    if parsed is None:
        return str(snap_id or "")
    hour = parsed.strftime("%I").lstrip("0") or "12"
    return parsed.strftime(f"%b %-d, %Y, {hour}:%M:%S %p")


def _validate_id(snap_id: str) -> str:
    value = str(snap_id or "").strip()
    if not ID_RE.match(value):
        raise SnapshotError("Invalid snapshot id.")
    return value


def _read_manifest(gen_dir: Path) -> dict[str, Any] | None:
    path = gen_dir / "manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_manifest(gen_dir: Path, data: dict[str, Any]) -> None:
    path = gen_dir / "manifest.json"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o640)
    except OSError:
        pass


def _generation_ok(
    manifest: dict[str, Any],
    gen_dir: Path,
    *,
    verify_bytes: bool = True,
) -> tuple[bool, str]:
    for key, filename in (("boot_sha256", "boot.tar.zst"), ("esp_sha256", "esp.tar.zst")):
        expected = str(manifest.get(key) or "")
        archive = gen_dir / filename
        if not archive.is_file():
            return False, f"Missing {filename}"
        sidecar = gen_dir / f"{filename}.sha256"
        side = ""
        if sidecar.is_file():
            side = sidecar.read_text(encoding="utf-8").strip().split()[0]
        if verify_bytes:
            actual = _sha256_file(archive)
            if expected and actual != expected:
                return False, f"Checksum mismatch for {filename}"
            if side and side != actual:
                return False, f"Checksum sidecar mismatch for {filename}"
        else:
            if expected and side and side != expected:
                return False, f"Checksum sidecar mismatch for {filename}"
            if expected and not side:
                return False, f"Missing checksum sidecar for {filename}"
    if not (gen_dir / "root").exists():
        return False, "Missing root snapshot"
    if manifest.get("home") and not (gen_dir / "home").exists():
        return False, "Missing home snapshot"
    from marvinos_common.snapshot_firmware import firmware_complete

    return firmware_complete(manifest=manifest, gen_dir=gen_dir, verify_bytes=verify_bytes)


def list_generations() -> list[dict[str, Any]]:
    target = current_target()
    if not target.rescue:
        cap = capability()
        if not cap["supported"]:
            return []
    held = False
    try:
        _ensure_toplevel()
        held = True
    except SnapshotError:
        return []
    try:
        store = _store_path()
        items: list[dict[str, Any]] = []
        if not store.is_dir():
            return items
        for child in sorted(store.iterdir(), reverse=True):
            if not child.is_dir() or not ID_RE.match(child.name):
                continue
            manifest = _read_manifest(child) or {"id": child.name}
            ok, detail = _generation_ok(manifest, child, verify_bytes=False)
            items.append(
                {
                    "id": child.name,
                    "label": display_snapshot_id(child.name, manifest.get("created_at")),
                    "created_at": manifest.get("created_at"),
                    "comment": manifest.get("comment") or "",
                    "kind": manifest.get("kind") or "manual",
                    "home": bool(manifest.get("home")),
                    "boot_sha256": manifest.get("boot_sha256"),
                    "esp_sha256": manifest.get("esp_sha256"),
                    "firmware": bool(manifest.get("firmware")),
                    "raw_image_saved": bool((manifest.get("raw_image") or {}).get("saved"))
                    if isinstance(manifest.get("raw_image"), dict)
                    else False,
                    "raw_image_note": (
                        str((manifest.get("raw_image") or {}).get("reason") or "")
                        if isinstance(manifest.get("raw_image"), dict)
                        else ""
                    ),
                    "size_bytes": _fast_tree_bytes(child),
                    "checksum_ok": ok,
                    "checksum_detail": detail,
                    "received_from": manifest.get("received_from") or "",
                    "transfer": manifest.get("transfer") or "",
                    "parent_id": manifest.get("parent_id") or "",
                    "pinned": child.name in pinned_ids(),
                }
            )
        items.sort(
            key=lambda row: (str(row.get("created_at") or ""), str(row.get("id") or "")),
            reverse=True,
        )
        return items
    finally:
        if held:
            _release_toplevel()


def _archive_tree(src: Path, dest: Path, *, exclude: str | None = None) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tar_cmd = ["tar", "--numeric-owner", "-C", str(src), "-cf", "-"]
    if exclude:
        tar_cmd.extend(["--exclude", exclude])
    tar_cmd.append(".")
    tar = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert tar.stdout is not None
    zstd = subprocess.Popen(
        ["zstd", "-T0", "-q", "-o", str(dest)],
        stdin=tar.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    tar.stdout.close()
    _z_out, z_err = zstd.communicate(timeout=600)
    _t_out, t_err = tar.communicate(timeout=30)
    if tar.returncode not in (0, None) or zstd.returncode != 0:
        raise SnapshotError(
            f"Archive of {src} failed: {(t_err or b'').decode() or (z_err or b'').decode()}".strip()
        )
    if not dest.is_file() or dest.stat().st_size <= 0:
        raise SnapshotError(f"Archive of {src} was not saved.")
    digest = _sha256_file(dest)
    sidecar = dest.parent / f"{dest.name}.sha256"
    sidecar.write_text(digest + "\n", encoding="utf-8")
    try:
        with dest.open("rb") as fh:
            os.fsync(fh.fileno())
        dir_fd = os.open(str(dest.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    if not dest.is_file():
        raise SnapshotError(f"Archive of {src} disappeared before it could be kept.")
    return digest


def _snapshot_subvol(src: Path, dest: Path) -> None:
    if dest.exists():
        raise SnapshotError(f"Snapshot path already exists: {dest}")
    proc = _run(
        ["btrfs", "subvolume", "snapshot", "-r", str(src), str(dest)],
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise SnapshotError(
            f"btrfs snapshot failed: {(proc.stderr or proc.stdout or '').strip()}"
        )


def _delete_subvol(path: Path) -> None:
    if not path.exists():
        return
    proc = _run(["btrfs", "subvolume", "delete", str(path)], timeout=120, check=False)
    if proc.returncode != 0 and path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _wipe_generation(gen_dir: Path) -> None:
    _delete_subvol(gen_dir / "root")
    _delete_subvol(gen_dir / "home")
    shutil.rmtree(gen_dir, ignore_errors=True)


def _live_boot_paths() -> tuple[Path, Path]:
    boot = Path("/boot")
    esp = Path(_findmnt("/boot/efi", "TARGET") or "/boot/efi")
    return boot, esp


def _boot_paths() -> tuple[Path, Path]:
    target = current_target()
    boot, esp = target.boot_path, target.esp_path
    if target.rescue:
        _assert_rescue_boot_paths(boot, esp)
    return boot, esp


def is_live_medium() -> bool:
    try:
        cmdline = Path("/proc/cmdline").read_text(encoding="utf-8")
    except OSError:
        cmdline = ""
    if "boot=live" in cmdline:
        return True
    return Path("/run/live/medium").exists() or Path("/lib/live/mount").exists()


def _assert_rescue_boot_paths(boot: Path, esp: Path) -> None:
    for path in (boot, esp):
        resolved = path.resolve() if path.exists() else path
        if resolved in LIVE_BOOT_PATHS or path in LIVE_BOOT_PATHS:
            raise SnapshotError(
                f"Rescue restore refuses live boot path {path}. "
                "Mount the installed /boot and ESP first."
            )
        try:
            resolved.relative_to(RESCUE_ROOT)
        except ValueError as exc:
            raise SnapshotError(
                f"Rescue boot path {path} is not under {RESCUE_ROOT}."
            ) from exc


def _parse_fstab_boot_specs(text: str) -> tuple[str | None, str | None]:
    boot_spec = None
    esp_spec = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        spec, mount = parts[0], parts[1]
        if mount == "/boot":
            boot_spec = spec
        elif mount in {"/boot/efi", "/efi"}:
            esp_spec = spec
    return boot_spec, esp_spec


def _resolve_spec(spec: str | None) -> str:
    value = str(spec or "").strip()
    if not value:
        return ""
    if value.startswith("UUID="):
        uuid = value.split("=", 1)[1]
        if _which("blkid"):
            proc = _run(["blkid", "-U", uuid], timeout=10, check=False)
            found = (proc.stdout or "").strip()
            if found:
                return found
        if _which("findfs"):
            proc = _run(["findfs", f"UUID={uuid}"], timeout=10, check=False)
            found = (proc.stdout or "").strip()
            if found:
                return found
        return ""
    if value.startswith("PARTUUID=") and _which("findfs"):
        proc = _run(["findfs", value], timeout=10, check=False)
        return (proc.stdout or "").strip()
    if value.startswith("/dev/"):
        return value
    return ""


def _lsblk_tree() -> list[dict[str, Any]]:
    if not _which("lsblk"):
        return []
    proc = _run(
        ["lsblk", "-J", "-o", "NAME,PATH,TYPE,FSTYPE,PKNAME,MOUNTPOINT,UUID,PARTTYPE"],
        timeout=20,
        check=False,
    )
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return []
    rows = data.get("blockdevices") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def _walk_lsblk(nodes: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for node in nodes:
        if not isinstance(node, dict):
            continue
        yield node
        children = node.get("children")
        if isinstance(children, list):
            yield from _walk_lsblk(children)


def _parent_disk_path(device: str) -> str:
    device = (device or "").strip()
    if not device:
        return ""
    rows = list(_walk_lsblk(_lsblk_tree()))
    by_path = {str(row.get("path") or ""): row for row in rows}
    current = by_path.get(device)
    seen: set[str] = set()
    while current:
        path = str(current.get("path") or "")
        if path in seen:
            break
        seen.add(path)
        if str(current.get("type") or "") == "disk":
            return path
        parent_name = str(current.get("pkname") or "")
        if not parent_name:
            break
        current = next(
            (row for row in rows if str(row.get("name") or "") == parent_name),
            None,
        )
    if device.startswith("/dev/mapper/"):
        cryptsetup = _which("cryptsetup") or "cryptsetup"
        proc = _run([cryptsetup, "status", Path(device).name], timeout=10, check=False)
        for line in (proc.stdout or "").splitlines():
            if "device:" in line.lower():
                holder = line.split(":", 1)[1].strip()
                return _parent_disk_path(holder) or holder
    return ""


def _fallback_boot_devices(root_device: str) -> tuple[str, str]:
    disk = _parent_disk_path(root_device)
    boot_dev = ""
    esp_dev = ""
    for row in _walk_lsblk(_lsblk_tree()):
        path = str(row.get("path") or "")
        fstype = str(row.get("fstype") or "").lower()
        if not path or path == root_device:
            continue
        if disk and _parent_disk_path(path) not in {disk, ""} and path != disk:
            parent = _parent_disk_path(path)
            if parent != disk:
                continue
        if not boot_dev and fstype in {"ext4", "ext3", "xfs"}:
            boot_dev = path
        if not esp_dev and fstype in {"vfat", "fat32", "fat16", "msdos"}:
            esp_dev = path
    return boot_dev, esp_dev


def _mount_dev(device: str, mountpoint: Path, *, fstype: str | None = None, options: str | None = None) -> None:
    mountpoint.mkdir(parents=True, exist_ok=True)
    if _findmnt(str(mountpoint), "TARGET") == str(mountpoint):
        return
    cmd = ["mount"]
    if fstype:
        cmd.extend(["-t", fstype])
    if options:
        cmd.extend(["-o", options])
    cmd.extend([device, str(mountpoint)])
    proc = _run(cmd, timeout=30, check=False)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "mount failed").strip()
        raise SnapshotError(f"Could not mount {device} at {mountpoint}: {err}")


def prepare_rescue_target(device: str) -> SnapshotTarget:
    device = str(device or "").strip()
    if not device:
        raise SnapshotError("Missing rescue device.")
    live_dev = _device_from_source(_findmnt("/", "SOURCE"))
    if live_dev and live_dev == device and not is_live_medium():
        raise SnapshotError(
            "This disk is the running system. Use Files or Web Console Snapshots restore instead."
        )
    target = SnapshotTarget(
        device=device,
        toplevel_mount=RESCUE_TOPLEVEL,
        boot_path=RESCUE_BOOT,
        esp_path=RESCUE_ESP,
        rescue=True,
    )
    with using_target(target):
        top = _ensure_toplevel()
        if not (top / "@").exists():
            raise SnapshotError(f"{device} does not look like a MarvinOS btrfs root (missing @).")
        target.root_subvol = "@"
        target.home_subvol = "@home" if (top / "@home").exists() else None
        try:
            _mount_dev(device, RESCUE_ROOTFS, options="subvol=@,ro")
            fstab = RESCUE_ROOTFS / "etc" / "fstab"
            boot_spec = esp_spec = None
            if fstab.is_file():
                boot_spec, esp_spec = _parse_fstab_boot_specs(fstab.read_text(encoding="utf-8"))
        finally:
            _umount_path(RESCUE_ROOTFS)
        boot_dev = _resolve_spec(boot_spec)
        esp_dev = _resolve_spec(esp_spec)
        if not boot_dev or not esp_dev:
            fb_boot, fb_esp = _fallback_boot_devices(device)
            boot_dev = boot_dev or fb_boot
            esp_dev = esp_dev or fb_esp
        if not boot_dev:
            raise SnapshotError("Could not find the installed /boot partition.")
        if not esp_dev:
            raise SnapshotError("Could not find the installed EFI system partition.")
        _mount_dev(boot_dev, RESCUE_BOOT)
        _mount_dev(esp_dev, RESCUE_ESP)
        _assert_rescue_boot_paths(RESCUE_BOOT, RESCUE_ESP)
        _release_toplevel()
    return target


def _bootloader_present(boot: Path, esp: Path) -> bool:
    boot_ok = (boot / "grub" / "grub.cfg").is_file() or any(boot.glob("vmlinuz*"))
    esp_ok = (esp / "EFI").is_dir()
    return bool(boot_ok and esp_ok)


def maybe_refresh_bootloader(boot: Path, esp: Path) -> str:
    if _bootloader_present(boot, esp):
        return "present"
    if not _which("grub-install"):
        raise SnapshotError(
            "Restored boot partitions are missing bootloader files, and grub-install is not available."
        )
    proc = _run(
        [
            "grub-install",
            "--target=x86_64-efi",
            f"--efi-directory={esp}",
            f"--boot-directory={boot}",
            "--removable",
        ],
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "grub-install failed").strip()
        raise SnapshotError(f"Bootloader files were missing and grub-install failed: {err}")
    return "reinstalled"


def _estimate_archive_bytes() -> int:
    boot, esp = _boot_paths()
    # GPT, boot sectors, NVRAM, and a LUKS2 header fit well under this budget.
    firmware_budget = 48 * 1024 * 1024
    return _dir_size(boot) + _dir_size(esp) + firmware_budget


def _acquire_file_lock() -> None:
    global _file_lock_fd
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_RDWR, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise SnapshotError("A snapshot operation is already running.") from exc
    _file_lock_fd = fd


def _release_file_lock() -> None:
    global _file_lock_fd
    fd = _file_lock_fd
    _file_lock_fd = None
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def load_pins() -> dict[str, Any]:
    try:
        raw = json.loads(PINS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_pins(pins: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PINS_PATH.write_text(json.dumps(pins, indent=2) + "\n", encoding="utf-8")


def expire_pins(now: float | None = None) -> dict[str, Any]:
    pins = load_pins()
    cutoff = float(now if now is not None else time.time())
    kept: dict[str, Any] = {}
    for snap_id, meta in pins.items():
        if not isinstance(meta, dict):
            continue
        until = float(meta.get("until") or 0)
        if until and until < cutoff:
            continue
        kept[str(snap_id)] = meta
    if kept != pins:
        try:
            save_pins(kept)
        except OSError:
            pass
    return kept


def pinned_ids() -> set[str]:
    return set(expire_pins())


def pin_snapshot(snap_id: str, *, reason: str = "pre-update", days: int = PIN_DAYS) -> dict[str, Any]:
    pins = expire_pins()
    pins[str(snap_id)] = {
        "reason": reason,
        "pinned_at": time.time(),
        "until": time.time() + max(1, int(days)) * 86400,
    }
    save_pins(pins)
    return pins[str(snap_id)]


def unpin_snapshot(snap_id: str) -> dict[str, Any]:
    pins = expire_pins()
    pins.pop(str(snap_id), None)
    save_pins(pins)
    return {"status": "unpinned", "id": snap_id}


def create_snapshot(*, comment: str = "", kind: str = "manual", prune_after: bool = True) -> dict[str, Any]:
    if not _op_lock.acquire(blocking=False):
        raise SnapshotError("A snapshot operation is already running.")
    try:
        _acquire_file_lock()
        try:
            return _create_snapshot_locked(comment=comment, kind=kind, prune_after=prune_after)
        finally:
            _release_file_lock()
    finally:
        _op_lock.release()


def _create_snapshot_locked(*, comment: str, kind: str, prune_after: bool = True) -> dict[str, Any]:
    _set_state(
        status="running",
        phase="prepare",
        progress=0.05,
        summary="Preparing snapshot…",
        output="",
        error=None,
        reboot_required=False,
    )
    cfg = load_config()
    target = current_target()
    if target.rescue:
        cap = {
            "supported": True,
            "reason": "",
            "root_subvol": target.root_subvol or "@",
            "home_subvol": target.home_subvol,
            "root_device": target.device,
        }
    else:
        cap = capability()
        if not cap["supported"]:
            err = cap["reason"] or "Snapshots are not supported."
            _set_state(status="error", phase="error", summary=err, error=err)
            raise SnapshotError(err)
    gen_dir: Path | None = None
    created_ok = False
    try:
        top = _ensure_toplevel()
        store = _store_path()
        space = space_status(cfg)
        estimate = _estimate_archive_bytes()
        if space["cap_bytes"] and (space["used_bytes"] + estimate) > space["cap_bytes"]:
            prune_locked(cfg, keep_newest=True)
            space = space_status(cfg)
            if space["cap_bytes"] and (space["used_bytes"] + estimate) > space["cap_bytes"]:
                raise SnapshotError(
                    "Snapshot store is over the space cap. Delete older snapshots or raise the cap."
                )
        snap_id = _new_id(store)
        gen_dir = store / snap_id
        gen_dir.mkdir(parents=True, exist_ok=False)
        _append_output(f"Creating generation {snap_id}")
        boot, esp = _boot_paths()
        _set_state(phase="boot", progress=0.2, summary="Archiving /boot…")
        boot_sha = _archive_tree(boot, gen_dir / "boot.tar.zst", exclude="efi" if (boot / "efi").exists() else None)
        _append_output(f"/boot archive sha256 {boot_sha}")
        _set_state(phase="esp", progress=0.4, summary="Archiving EFI system partition…")
        if not esp.exists():
            raise SnapshotError(f"ESP path {esp} is missing.")
        esp_sha = _archive_tree(esp, gen_dir / "esp.tar.zst")
        _append_output(f"ESP archive sha256 {esp_sha}")
        from marvinos_common.snapshot_firmware import capture_firmware_bundle

        _set_state(phase="firmware", progress=0.5, summary="Saving partition table, boot sectors, and firmware boot entries…")
        firmware = capture_firmware_bundle(
            gen_dir,
            device=str(target.device or cap.get("root_device") or ""),
            boot_path=boot,
        )
        _append_output(f"Firmware bundle sha256 {firmware.get('firmware_sha256')}")
        raw_note = ""
        raw_image = firmware.get("raw_image") if isinstance(firmware.get("raw_image"), dict) else {}
        if not raw_image.get("saved"):
            raw_note = str(raw_image.get("reason") or "A raw disk image was not saved.")
            _append_output(raw_note)
        root_sub = str(cap.get("root_subvol") or target.root_subvol or "@")
        home_sub = cap.get("home_subvol") if not target.rescue else target.home_subvol
        _set_state(phase="root", progress=0.6, summary="Snapshotting root subvolume…")
        root_src = top / root_sub
        if not root_src.exists():
            if target.rescue:
                raise SnapshotError(f"Installed root subvolume {root_sub} is missing.")
            root_src = Path("/")
        _snapshot_subvol(root_src, gen_dir / "root")
        home_taken = False
        if home_sub:
            _set_state(phase="home", progress=0.75, summary="Snapshotting /home subvolume…")
            home_src = top / str(home_sub)
            if home_src.exists():
                _snapshot_subvol(home_src, gen_dir / "home")
                home_taken = True
        manifest = {
            "id": snap_id,
            "created_at": _utc_stamp(),
            "comment": (comment or "").strip()[:200],
            "kind": kind,
            "root_subvol": root_sub,
            "home_subvol": home_sub if home_taken else None,
            "home": home_taken,
            "boot_sha256": boot_sha,
            "esp_sha256": esp_sha,
            "firmware": True,
            "firmware_sha256": firmware.get("firmware_sha256"),
            "disk": firmware.get("disk"),
            "disk_size_bytes": firmware.get("disk_size_bytes"),
            "luks_uuid": firmware.get("luks_uuid"),
            "raw_image": firmware.get("raw_image"),
            "size_bytes": _fast_tree_bytes(gen_dir),
        }
        target_now = current_target()
        if not target_now.rescue:
            mounted = _findmnt(str(target_now.toplevel_mount), "TARGET")
            if mounted != str(target_now.toplevel_mount):
                raise SnapshotError("Snapshot store was unmounted before the generation was saved.")
        if not (gen_dir / "boot.tar.zst").is_file() or not (gen_dir / "esp.tar.zst").is_file():
            raise SnapshotError("Snapshot archives were not saved. The generation was discarded.")
        if not (gen_dir / "firmware" / "SHA256SUMS").is_file():
            raise SnapshotError("Boot structures were not saved. The generation was discarded.")
        _write_manifest(gen_dir, manifest)
        created_ok = True
        if prune_after:
            prune_locked(cfg, keep_newest=True)
        label = display_snapshot_id(snap_id, manifest.get("created_at"))
        _set_state(
            status="done",
            phase="done",
            progress=1.0,
            summary=f"Created snapshot {label}",
            error=None,
        )
        return {"status": "ok", "snapshot": manifest, "operation": current_operation()}
    except Exception as exc:
        if not created_ok:
            try:
                if isinstance(gen_dir, Path):
                    _wipe_generation(gen_dir)
            except Exception:
                pass
        _set_state(
            status="error",
            phase="error",
            summary=str(exc),
            error=str(exc),
        )
        if isinstance(exc, SnapshotError):
            raise
        raise SnapshotError(str(exc)) from exc
    finally:
        _release_toplevel()


def delete_snapshot(snap_id: str) -> dict[str, Any]:
    snap_id = _validate_id(snap_id)
    if not _op_lock.acquire(blocking=False):
        raise SnapshotError("A snapshot operation is already running.")
    try:
        _acquire_file_lock()
        try:
            _ensure_toplevel()
            gen_dir = _store_path() / snap_id
            if not gen_dir.is_dir():
                raise SnapshotError(f"Snapshot {snap_id} was not found.")
            _wipe_generation(gen_dir)
            try:
                unpin_snapshot(snap_id)
            except OSError:
                pass
            return {"status": "deleted", "id": snap_id}
        finally:
            _release_toplevel()
            _release_file_lock()
    finally:
        _op_lock.release()


def _is_received(item: dict[str, Any]) -> bool:
    return bool(item.get("received_from")) or str(item.get("kind") or "") == "received"


def _trim_group(items: list[dict[str, Any]], keep: int, deleted: list[str], *, keep_newest: bool) -> None:
    survivors = list(items)
    pinned = pinned_ids()
    while len(survivors) > keep:
        victim = None
        for item in reversed(survivors):
            if str(item.get("id") or "") not in pinned:
                victim = item
                break
        if victim is None:
            break
        survivors.remove(victim)
        if keep_newest and not survivors:
            break
        _wipe_generation(_store_path() / str(victim["id"]))
        deleted.append(str(victim["id"]))


def prune_locked(cfg: dict[str, Any] | None = None, *, keep_newest: bool = True) -> dict[str, Any]:
    cfg = normalize_config(cfg or load_config())
    expire_pins()
    deleted: list[str] = []
    gens = list_generations()
    local = [item for item in gens if not _is_received(item)]
    received = [item for item in gens if _is_received(item)]
    _trim_group(local, int(cfg["keep"]), deleted, keep_newest=keep_newest)
    _trim_group(received, int(cfg["keep_received"]), deleted, keep_newest=False)
    space = space_status(cfg)
    survivors = list_generations()
    pinned = pinned_ids()
    while space["cap_bytes"] and space["used_bytes"] > space["cap_bytes"] and len(survivors) > 1:
        received_left = [
            item for item in survivors if _is_received(item) and str(item.get("id") or "") not in pinned
        ]
        local_left = [
            item for item in survivors if not _is_received(item) and str(item.get("id") or "") not in pinned
        ]
        if received_left:
            victim = received_left[-1]
        elif local_left:
            victim = local_left[-1]
        else:
            break
        _wipe_generation(_store_path() / str(victim["id"]))
        deleted.append(str(victim["id"]))
        survivors = list_generations()
        space = space_status(cfg)
        pinned = pinned_ids()
    if space["cap_bytes"] and space["used_bytes"] > space["cap_bytes"]:
        raise SnapshotError(
            "Snapshot store is still over the space cap after pruning every older generation."
        )
    return {"status": "ok", "deleted": deleted, "space": space}


def prune() -> dict[str, Any]:
    if not _op_lock.acquire(blocking=False):
        raise SnapshotError("A snapshot operation is already running.")
    try:
        _acquire_file_lock()
        try:
            _ensure_toplevel()
            return prune_locked()
        finally:
            _release_toplevel()
            _release_file_lock()
    finally:
        _op_lock.release()


def _extract_archive(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    zstd = subprocess.Popen(
        ["zstd", "-d", "-q", "-c", str(archive)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert zstd.stdout is not None
    tar = subprocess.Popen(
        ["tar", "--numeric-owner", "-C", str(dest), "-xf", "-"],
        stdin=zstd.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    zstd.stdout.close()
    _t_out, t_err = tar.communicate(timeout=600)
    _z_out, z_err = zstd.communicate(timeout=30)
    if tar.returncode != 0 or zstd.returncode not in (0, None):
        raise SnapshotError(
            f"Extract of {archive.name} failed: {(t_err or b'').decode() or (z_err or b'').decode()}".strip()
        )


def restore_snapshot(snap_id: str) -> dict[str, Any]:
    snap_id = _validate_id(snap_id)
    if not _op_lock.acquire(blocking=False):
        raise SnapshotError("A snapshot operation is already running.")
    try:
        _set_state(
            status="running",
            phase="restore",
            progress=0.05,
            summary=f"Restoring snapshot {snap_id}…",
            output="",
            error=None,
            reboot_required=False,
        )
        target = current_target()
        if target.rescue:
            _assert_rescue_boot_paths(target.boot_path, target.esp_path)
            cap = {
                "supported": True,
                "root_subvol": target.root_subvol or "@",
                "home_subvol": target.home_subvol,
            }
        else:
            cap = capability()
            if not cap["supported"]:
                raise SnapshotError(cap["reason"] or "Snapshots are not supported.")
        top = _ensure_toplevel()
        gen_dir = _store_path() / snap_id
        manifest = _read_manifest(gen_dir)
        if not manifest:
            raise SnapshotError(f"Snapshot {snap_id} was not found.")
        ok, detail = _generation_ok(manifest, gen_dir)
        if not ok:
            raise SnapshotError(detail)
        _append_output("Checksums verified")
        _set_state(phase="safety", progress=0.15, summary="Taking a safety snapshot of the current system…")
        # Nested create would deadlock on _op_lock; call the unlocked helper.
        safety = _create_snapshot_locked(comment=f"pre-restore safety before {snap_id}", kind="safety")
        safety_id = str((safety.get("snapshot") or {}).get("id") or "")
        _append_output(f"Safety snapshot {safety_id}")
        # Nested create releases only its own mount hold.
        gen_dir = _store_path() / snap_id
        boot, esp = _boot_paths()
        _set_state(phase="boot", progress=0.45, summary="Restoring /boot archive…")
        _extract_archive(gen_dir / "boot.tar.zst", boot)
        _set_state(phase="esp", progress=0.6, summary="Restoring EFI system partition…")
        _extract_archive(gen_dir / "esp.tar.zst", esp)
        from marvinos_common.snapshot_firmware import (
            compare_live_structures,
            firmware_dir,
            publish_boot_firmware,
            restore_nvram,
        )

        if (firmware_dir(gen_dir) / "disk-identity.json").is_file():
            publish_boot_firmware(firmware_dir(gen_dir), boot)
            structures = compare_live_structures(
                gen_dir,
                device=str(target.device or ""),
            )
            if structures.get("gpt_matches") is False:
                _append_output(
                    "Saved partition table differs from the current disk. "
                    "Live restore leaves the partition table unchanged; use snapshot rescue to repair it."
                )
            elif structures.get("gpt_matches") is True:
                _append_output("Saved partition table matches the current disk.")
            if structures.get("nvram_matches") is False:
                _append_output("Saved firmware boot entries differ from the current firmware.")
            elif structures.get("nvram_matches") is True:
                _append_output("Saved firmware boot entries match the current firmware.")
            if target.rescue:
                nvram_status = restore_nvram(firmware_dir(gen_dir))
                _append_output(f"Firmware boot entries: {nvram_status}")
        if target.rescue:
            bootloader = maybe_refresh_bootloader(boot, esp)
            _append_output(f"Bootloader status: {bootloader}")
        root_name = str(manifest.get("root_subvol") or cap.get("root_subvol") or "@")
        home_name = manifest.get("home_subvol") or cap.get("home_subvol")
        _set_state(phase="swap", progress=0.75, summary="Replacing root subvolume for next boot…")
        live_root = top / root_name
        parked_root = top / f"{root_name}.marvinos-prerestore-{snap_id}"
        if parked_root.exists():
            raise SnapshotError(f"Parked subvolume already exists: {parked_root.name}")
        live_root.rename(parked_root)
        proc = _run(
            ["btrfs", "subvolume", "snapshot", str(gen_dir / "root"), str(live_root)],
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            parked_root.rename(live_root)
            raise SnapshotError(
                f"Could not restore root snapshot: {(proc.stderr or proc.stdout or '').strip()}"
            )
        if home_name and (gen_dir / "home").exists():
            live_home = top / str(home_name)
            parked_home = top / f"{home_name}.marvinos-prerestore-{snap_id}"
            if live_home.exists():
                if parked_home.exists():
                    raise SnapshotError(f"Parked subvolume already exists: {parked_home.name}")
                live_home.rename(parked_home)
                proc = _run(
                    ["btrfs", "subvolume", "snapshot", str(gen_dir / "home"), str(live_home)],
                    timeout=120,
                    check=False,
                )
                if proc.returncode != 0:
                    parked_home.rename(live_home)
                    raise SnapshotError(
                        f"Could not restore home snapshot: {(proc.stderr or proc.stdout or '').strip()}"
                    )
        _set_state(
            status="done",
            phase="done",
            progress=1.0,
            summary=f"Restored snapshot {snap_id}. Reboot to finish.",
            reboot_required=True,
        )
        return {
            "status": "restored",
            "id": snap_id,
            "safety_id": safety_id,
            "reboot_required": True,
            "parked_root": parked_root.name,
            "operation": current_operation(),
        }
    except Exception as exc:
        _set_state(status="error", phase="error", summary=str(exc), error=str(exc), reboot_required=False)
        if isinstance(exc, SnapshotError):
            raise
        raise SnapshotError(str(exc)) from exc
    finally:
        _release_toplevel()
        _op_lock.release()


def normalize_logical_path(path: str | None) -> str:
    raw = str(path or "/").strip() or "/"
    if not raw.startswith("/"):
        raise SnapshotError("Path must be absolute.")
    if "\x00" in raw:
        raise SnapshotError("Invalid path.")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise SnapshotError("Path must not contain '..'.")
        parts.append(part)
    return "/" + "/".join(parts) if parts else "/"


def _parent_logical(path: str) -> str | None:
    if path == "/":
        return None
    parent = str(Path(path).parent)
    return parent if parent != path else "/"


def _generation_dir(snap_id: str) -> tuple[Path, dict[str, Any]]:
    snap_id = _validate_id(snap_id)
    gen_dir = _store_path() / snap_id
    manifest = _read_manifest(gen_dir)
    if not manifest:
        raise SnapshotError(f"Snapshot {snap_id} was not found.")
    ok, detail = _generation_ok(manifest, gen_dir, verify_bytes=False)
    if not ok:
        raise SnapshotError(detail)
    return gen_dir, manifest


def _has_home_snapshot(gen_dir: Path, manifest: dict[str, Any]) -> bool:
    return bool(manifest.get("home")) and (gen_dir / "home").is_dir()


def _archive_member_name(name: str) -> str:
    value = str(name or "").replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    value = value.strip("/")
    if value in {"", "."}:
        return ""
    return value


def _open_archive(archive: Path) -> tarfile.TarFile:
    if not archive.is_file():
        raise SnapshotError(f"Missing {archive.name}")
    proc = subprocess.Popen(
        ["zstd", "-dc", str(archive)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    raw, err = proc.communicate(timeout=120)
    if proc.returncode != 0:
        raise SnapshotError(f"Could not read {archive.name}: {(err or b'').decode().strip()}")
    return tarfile.open(fileobj=io.BytesIO(raw or b""), mode="r:")


def _archive_entries(archive: Path) -> dict[str, tarfile.TarInfo]:
    entries: dict[str, tarfile.TarInfo] = {}
    with _open_archive(archive) as tf:
        for member in tf.getmembers():
            name = _archive_member_name(member.name)
            if not name or ".." in Path(name).parts:
                continue
            entries[name] = member
    return entries


def _archive_kind(member: tarfile.TarInfo) -> str:
    if member.isdir():
        return "dir"
    if member.issym() or member.islnk():
        return "symlink"
    if member.isfile():
        return "file"
    return "other"


def _entry_payload(
    *,
    name: str,
    path: str,
    kind: str,
    size: int = 0,
    mtime: float | None = None,
    mode: int | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    stamp = None
    if mtime:
        stamp = datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "name": name,
        "path": path,
        "kind": kind,
        "size_bytes": int(size or 0),
        "mtime": stamp,
        "mode": int(mode) if mode is not None else None,
        "target": target,
        "restorable": kind in {"file", "symlink", "dir"},
    }


def _list_archive_dir(
    archive: Path,
    rel: str,
    logical_dir: str,
    *,
    extra_dirs: list[str] | None = None,
) -> list[dict[str, Any]]:
    entries = _archive_entries(archive)
    prefix = rel.strip("/")
    children: dict[str, dict[str, Any]] = {}
    if prefix and prefix not in entries and not any(
        name == prefix or name.startswith(prefix + "/") for name in entries
    ):
        raise SnapshotError(f"{logical_dir} was not found in this snapshot.")
    if prefix and prefix in entries and not entries[prefix].isdir():
        raise SnapshotError(f"{logical_dir} is not a directory.")
    for name, member in entries.items():
        if prefix:
            if name == prefix or not name.startswith(prefix + "/"):
                continue
            rest = name[len(prefix) + 1 :]
        else:
            rest = name
        if not rest or "/" in rest:
            continue
        child_logical = logical_dir.rstrip("/") + "/" + rest
        children[rest] = _entry_payload(
            name=rest,
            path=child_logical,
            kind=_archive_kind(member),
            size=int(member.size or 0),
            mtime=float(member.mtime or 0) or None,
            mode=int(member.mode) if member.mode is not None else None,
            target=member.linkname if member.issym() or member.islnk() else None,
        )
    for extra in extra_dirs or []:
        if extra not in children:
            children[extra] = _entry_payload(
                name=extra,
                path=logical_dir.rstrip("/") + "/" + extra,
                kind="dir",
            )
    return sorted(children.values(), key=lambda row: (row["kind"] != "dir", row["name"].lower()))


def _fs_kind(path: Path) -> str:
    try:
        mode = path.lstat().st_mode
    except OSError as exc:
        raise SnapshotError(f"Could not read {path.name}: {exc}") from exc
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def _list_fs_dir(directory: Path, logical_dir: str) -> list[dict[str, Any]]:
    if not directory.exists() and not directory.is_symlink():
        raise SnapshotError(f"{logical_dir} was not found in this snapshot.")
    if _fs_kind(directory) != "dir":
        raise SnapshotError(f"{logical_dir} is not a directory.")
    rows: list[dict[str, Any]] = []
    try:
        iterator = os.scandir(directory)
    except OSError as exc:
        raise SnapshotError(f"Could not list {logical_dir}: {exc}") from exc
    with iterator:
        for item in iterator:
            child = Path(item.path)
            try:
                st = child.lstat()
            except OSError:
                continue
            kind = "other"
            if stat.S_ISLNK(st.st_mode):
                kind = "symlink"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            target = None
            if kind == "symlink":
                try:
                    target = os.readlink(child)
                except OSError:
                    target = None
            child_logical = logical_dir.rstrip("/") + "/" + item.name
            rows.append(
                _entry_payload(
                    name=item.name,
                    path=child_logical,
                    kind=kind,
                    size=int(st.st_size),
                    mtime=float(st.st_mtime),
                    mode=int(stat.S_IMODE(st.st_mode)),
                    target=target,
                )
            )
    rows.sort(key=lambda row: (row["kind"] != "dir", row["name"].lower()))
    return rows


def _resolve_browse_location(
    gen_dir: Path,
    manifest: dict[str, Any],
    logical: str,
) -> tuple[str, Path | None, Path | None, str]:
    """Return (kind, fs_path, archive_path, archive_rel) for a logical path."""
    if logical == "/boot" or logical.startswith("/boot/"):
        if logical == "/boot/efi" or logical.startswith("/boot/efi/"):
            rel = "" if logical == "/boot/efi" else logical[len("/boot/efi/") :]
            return "archive", None, gen_dir / "esp.tar.zst", rel
        rel = "" if logical == "/boot" else logical[len("/boot/") :]
        return "archive", None, gen_dir / "boot.tar.zst", rel
    if _has_home_snapshot(gen_dir, manifest) and (logical == "/home" or logical.startswith("/home/")):
        rel = "" if logical == "/home" else logical[len("/home/") :]
        return "fs", (gen_dir / "home" / rel) if rel else (gen_dir / "home"), None, ""
    rel = logical.lstrip("/")
    root = gen_dir / "root"
    return "fs", (root / rel) if rel else root, None, ""


def browse_snapshot(snap_id: str, path: str = "/") -> dict[str, Any]:
    """List one directory inside a snapshot. Does not walk snapshot trees."""
    logical = normalize_logical_path(path)
    held = False
    try:
        _ensure_toplevel()
        held = True
        gen_dir, manifest = _generation_dir(snap_id)
        kind, fs_path, archive, rel = _resolve_browse_location(gen_dir, manifest, logical)
        if kind == "archive":
            extra = ["efi"] if logical == "/boot" and (gen_dir / "esp.tar.zst").is_file() else None
            entries = _list_archive_dir(archive, rel, logical, extra_dirs=extra)
        else:
            assert fs_path is not None
            entries = _list_fs_dir(fs_path, logical)
            if logical == "/":
                names = {row["name"] for row in entries}
                if "boot" not in names and (gen_dir / "boot.tar.zst").is_file():
                    entries.append(_entry_payload(name="boot", path="/boot", kind="dir"))
                if _has_home_snapshot(gen_dir, manifest) and "home" not in names:
                    entries.append(_entry_payload(name="home", path="/home", kind="dir"))
                entries.sort(key=lambda row: (row["kind"] != "dir", row["name"].lower()))
        return {
            "id": snap_id,
            "path": logical,
            "parent": _parent_logical(logical),
            "entries": entries,
        }
    finally:
        if held:
            _release_toplevel()


_BLOCKED_RESTORE_PREFIXES = ("/proc", "/sys", "/dev", "/run")


def suggested_restore_dest(path: str, snap_id: str) -> str:
    logical = normalize_logical_path(path)
    snap_id = _validate_id(snap_id)
    if logical == "/":
        raise SnapshotError("Select a file or folder to restore.")
    parent = str(Path(logical).parent)
    name = Path(logical).name
    renamed = f"{name}.from-{snap_id}"
    if parent == "/":
        return "/" + renamed
    return parent.rstrip("/") + "/" + renamed


def _assert_restore_logical(logical: str) -> None:
    if logical == "/":
        raise SnapshotError(
            "Select a file or folder. Use Restore selected to roll back the whole system."
        )
    for prefix in _BLOCKED_RESTORE_PREFIXES:
        if logical == prefix or logical.startswith(prefix + "/"):
            raise SnapshotError(f"Refusing to restore {logical}.")


def _live_dest_path(logical: str, dest: str | None) -> Path:
    target = normalize_logical_path(dest or logical)
    _assert_restore_logical(target)
    live = Path(target)
    try:
        resolved = live.resolve(strict=False)
    except OSError:
        resolved = live
    for root in (TOPLEVEL_MOUNT, RESCUE_ROOT, Path("/run/marvinos")):
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        raise SnapshotError("Refusing to restore onto a MarvinOS runtime mount.")
    return live


def _apply_owner_mode(path: Path, *, uid: int, gid: int, mode: int | None, symlink: bool) -> None:
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except OSError:
        pass
    if not symlink and mode is not None:
        try:
            os.chmod(path, stat.S_IMODE(mode))
        except OSError:
            pass


def _prepare_leaf_dest(dest: Path, *, overwrite: bool) -> None:
    if dest.exists() or dest.is_symlink():
        if dest.is_dir() and not dest.is_symlink():
            raise SnapshotError(f"{dest} is a directory.")
        if not overwrite:
            raise SnapshotError(f"{dest} already exists. Confirm overwrite to replace it.")
        dest.unlink()
    dest.parent.mkdir(parents=True, exist_ok=True)


def _prepare_dir_dest(dest: Path, *, overwrite: bool) -> None:
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or not dest.is_dir():
            if not overwrite:
                raise SnapshotError(f"{dest} already exists. Confirm overwrite to replace it.")
            dest.unlink()
        elif not overwrite:
            raise SnapshotError(f"{dest} already exists. Confirm overwrite to replace it.")
    dest.mkdir(parents=True, exist_ok=True)


def _copy_fs_node(src: Path, dest: Path, *, overwrite: bool) -> None:
    kind = _fs_kind(src)
    if kind == "other":
        raise SnapshotError(f"Cannot restore special file {src.name}.")
    st = src.lstat()
    if kind in {"file", "symlink"}:
        _prepare_leaf_dest(dest, overwrite=overwrite)
        if kind == "symlink":
            os.symlink(os.readlink(src), dest)
        else:
            shutil.copy2(src, dest, follow_symlinks=False)
        _apply_owner_mode(
            dest,
            uid=st.st_uid,
            gid=st.st_gid,
            mode=st.st_mode,
            symlink=(kind == "symlink"),
        )
        return
    _prepare_dir_dest(dest, overwrite=overwrite)
    _apply_owner_mode(dest, uid=st.st_uid, gid=st.st_gid, mode=st.st_mode, symlink=False)
    try:
        children = list(os.scandir(src))
    except OSError as exc:
        raise SnapshotError(f"Could not read folder {src}: {exc}") from exc
    for child in children:
        child_src = Path(child.path)
        try:
            child_kind = _fs_kind(child_src)
        except SnapshotError:
            continue
        if child_kind == "other":
            continue
        _copy_fs_node(child_src, dest / child.name, overwrite=True)


def _archive_rel_out(name: str, prefix: str) -> str | None:
    if not prefix:
        return name
    if name == prefix:
        return ""
    if name.startswith(prefix + "/"):
        return name[len(prefix) + 1 :]
    return None


def _safe_archive_target(dest: Path, rel_out: str) -> Path:
    if not rel_out:
        return dest
    parts = Path(rel_out).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise SnapshotError("Snapshot archive contains an invalid path.")
    return dest.joinpath(*parts)


def _write_archive_member(tf: tarfile.TarFile, member: tarfile.TarInfo, dest: Path, *, overwrite: bool) -> None:
    kind = _archive_kind(member)
    if member.islnk():
        kind = "file"
    if kind == "dir":
        _prepare_dir_dest(dest, overwrite=overwrite)
        _apply_owner_mode(dest, uid=int(member.uid), gid=int(member.gid), mode=member.mode, symlink=False)
        return
    if kind not in {"file", "symlink"}:
        return
    _prepare_leaf_dest(dest, overwrite=overwrite)
    if kind == "symlink":
        os.symlink(member.linkname, dest)
    else:
        extracted = tf.extractfile(member)
        if extracted is None:
            raise SnapshotError(f"Could not read {member.name} from the snapshot archive.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as out:
            shutil.copyfileobj(extracted, out)
    _apply_owner_mode(
        dest,
        uid=int(member.uid),
        gid=int(member.gid),
        mode=member.mode,
        symlink=(kind == "symlink"),
    )


def _copy_archive_tree(archive: Path, rel: str, dest: Path, *, overwrite: bool) -> None:
    prefix = rel.strip("/")
    with _open_archive(archive) as tf:
        members: list[tuple[str, tarfile.TarInfo]] = []
        root_member = None
        for item in tf.getmembers():
            name = _archive_member_name(item.name)
            rel_out = _archive_rel_out(name, prefix)
            if rel_out is None:
                continue
            if rel_out == "":
                root_member = item
            members.append((rel_out, item))
        if prefix and root_member is None and not members:
            raise SnapshotError(f"{prefix} was not found in this snapshot.")
        if root_member is not None and not root_member.isdir():
            _write_archive_member(tf, root_member, dest, overwrite=overwrite)
            return
        _prepare_dir_dest(dest, overwrite=overwrite)
        if root_member is not None:
            _apply_owner_mode(
                dest,
                uid=int(root_member.uid),
                gid=int(root_member.gid),
                mode=root_member.mode,
                symlink=False,
            )
        for rel_out, member in sorted(members, key=lambda row: row[0]):
            if not rel_out:
                continue
            target = _safe_archive_target(dest, rel_out)
            if member.isdir():
                _write_archive_member(tf, member, target, overwrite=True)
            elif target.exists() or target.is_symlink():
                _write_archive_member(tf, member, target, overwrite=True)
            else:
                _write_archive_member(tf, member, target, overwrite=True)


def restore_snapshot_file(
    snap_id: str,
    path: str,
    *,
    dest: str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Copy a file, symlink, or folder from a snapshot back onto the live system."""
    if current_target().rescue:
        raise SnapshotError("File restore from rescue media is not supported.")
    if _op_lock.locked() or current_operation().get("status") == "running":
        raise SnapshotError("A snapshot operation is already running.")
    logical = normalize_logical_path(path)
    _assert_restore_logical(logical)
    live = _live_dest_path(logical, dest)
    held = False
    try:
        _ensure_toplevel()
        held = True
        gen_dir, manifest = _generation_dir(snap_id)
        kind, fs_path, archive, rel = _resolve_browse_location(gen_dir, manifest, logical)
        restored_kind = "file"
        if kind == "archive":
            assert archive is not None
            entries = _archive_entries(archive)
            prefix = rel.strip("/")
            member = entries.get(prefix) if prefix else None
            if prefix and member is None and not any(
                name == prefix or name.startswith(prefix + "/") for name in entries
            ):
                raise SnapshotError(f"{logical} was not found in this snapshot.")
            if (not prefix) or (member is not None and member.isdir()) or (
                member is None and any(name.startswith(prefix + "/") for name in entries)
            ):
                restored_kind = "dir"
                _copy_archive_tree(archive, rel, live, overwrite=overwrite)
                if logical == "/boot" and (gen_dir / "esp.tar.zst").is_file():
                    _copy_archive_tree(gen_dir / "esp.tar.zst", "", live / "efi", overwrite=True)
            else:
                restored_kind = _archive_kind(member) if member is not None else "file"
                _copy_archive_tree(archive, rel, live, overwrite=overwrite)
        else:
            assert fs_path is not None
            if not fs_path.exists() and not fs_path.is_symlink():
                raise SnapshotError(f"{logical} was not found in this snapshot.")
            restored_kind = _fs_kind(fs_path)
            _copy_fs_node(fs_path, live, overwrite=overwrite)
        return {
            "status": "restored",
            "id": snap_id,
            "path": logical,
            "dest": str(live),
            "kind": restored_kind,
            "overwrite": bool(overwrite),
            "renamed": str(live) != logical,
        }
    finally:
        if held:
            _release_toplevel()


def overview() -> dict[str, Any]:
    cap = capability()
    cfg = load_config()
    generations: list[dict[str, Any]] = []
    space = {
        "volume_bytes": 0,
        "used_bytes": 0,
        "cap_percent": cfg["space_cap_percent"],
        "cap_bytes": 0,
        "over_cap": False,
    }
    if cap["supported"]:
        held = False
        try:
            _ensure_toplevel()
            held = True
            generations = list_generations()
            space = space_status(cfg)
        except SnapshotError:
            generations = []
        finally:
            if held:
                _release_toplevel()
    return {
        "capability": cap,
        "config": cfg,
        "space": space,
        "snapshots": generations,
        "operation": current_operation(),
        "peers": _overview_peers(),
        "pins": expire_pins(),
    }


def _overview_peers() -> list[dict[str, Any]]:
    try:
        from marvinos_common.snapshot_transfer import list_receive_peers

        return list_receive_peers()
    except Exception:
        return []


def _send_scheduled(snap_id: str, cfg: dict[str, Any]) -> dict[str, Any]:
    peer_id = str(cfg.get("send_peer_id") or "").strip()
    if not peer_id:
        return {"status": "skipped", "reason": "no destination"}
    from marvinos_common.snapshot_transfer import send_snapshot

    mode = str(cfg.get("send_mode") or "auto")
    incremental = mode != "full"
    try:
        sent = send_snapshot(snap_id, peer_id, incremental=incremental)
    except SnapshotError as exc:
        if mode == "auto" and incremental and "Incremental send needs" in str(exc):
            sent = send_snapshot(snap_id, peer_id, incremental=False)
        else:
            raise
    return {"status": "sent", **sent}


def run_scheduled() -> dict[str, Any]:
    cfg = load_config()
    if not cfg.get("schedule_enabled"):
        return {"status": "skipped", "reason": "schedule disabled"}
    cap = capability()
    if not cap["supported"]:
        return {"status": "skipped", "reason": cap.get("reason") or "unsupported"}
    send_after = bool(cfg.get("send_peer_id"))
    created = create_snapshot(comment="scheduled", kind="scheduled", prune_after=not send_after)
    snap_id = str((created.get("snapshot") or {}).get("id") or "")
    send_result: dict[str, Any] = {"status": "skipped", "reason": "no destination"}
    if snap_id and send_after:
        try:
            send_result = _send_scheduled(snap_id, cfg)
            peer = send_result.get("peer") or cfg.get("send_peer_id")
            _set_state(
                status="done",
                phase="done",
                progress=1.0,
                summary=f"Created snapshot {snap_id} and sent it to {peer}.",
                error=None,
            )
        except SnapshotError as exc:
            send_result = {"status": "error", "error": str(exc)}
            _set_state(
                status="error",
                phase="error",
                summary=f"Created snapshot {snap_id}, but the send failed: {exc}",
                error=str(exc),
            )
            try:
                prune()
            except SnapshotError:
                pass
            created["send"] = send_result
            created["operation"] = current_operation()
            raise SnapshotError(f"Created snapshot {snap_id}, but the send failed: {exc}") from exc
        try:
            prune()
        except SnapshotError as exc:
            send_result = {**send_result, "prune_error": str(exc)}
    created["send"] = send_result
    created["operation"] = current_operation()
    return created


def start_create_async(*, comment: str = "", kind: str = "manual") -> dict[str, Any]:
    if _op_lock.locked() or current_operation().get("status") == "running":
        return {"status": "running", "operation": current_operation()}
    _set_state(
        status="running",
        phase="queued",
        progress=0.01,
        summary="Snapshot queued…",
        error=None,
        reboot_required=False,
    )

    def worker() -> None:
        try:
            create_snapshot(comment=comment, kind=kind)
        except SnapshotError:
            pass

    threading.Thread(target=worker, name="marvinos-snapshot-create", daemon=True).start()
    return {"status": "started", "operation": current_operation()}


def start_restore_async(snap_id: str) -> dict[str, Any]:
    snap_id = _validate_id(snap_id)
    if _op_lock.locked() or current_operation().get("status") == "running":
        return {"status": "running", "operation": current_operation()}
    _set_state(
        status="running",
        phase="queued",
        progress=0.01,
        summary=f"Restore of {snap_id} queued…",
        error=None,
        reboot_required=False,
    )

    def worker() -> None:
        try:
            restore_snapshot(snap_id)
        except SnapshotError:
            pass

    threading.Thread(target=worker, name="marvinos-snapshot-restore", daemon=True).start()
    return {"status": "started", "id": snap_id, "operation": current_operation()}


def main(argv: list[str] | None = None) -> int:
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    cmd = (args[0] if args else "scheduled").strip().lower()
    try:
        if cmd == "scheduled":
            result = run_scheduled()
        elif cmd == "create":
            comment = args[1] if len(args) > 1 else ""
            result = create_snapshot(comment=comment, kind="manual")
        elif cmd == "prune":
            result = prune()
        else:
            print("usage: snapshots.py [scheduled|create|prune]", file=sys.stderr)
            return 2
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
