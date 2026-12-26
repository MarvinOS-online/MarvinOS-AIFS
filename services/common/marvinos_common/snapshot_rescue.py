"""Live-media rescue: unlock an installed MarvinOS disk and restore snapshots."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from marvinos_common.snapshots import (
    SnapshotError,
    _device_from_source,
    _findmnt,
    _lsblk_tree,
    _run,
    _walk_lsblk,
    _which,
    is_live_medium,
    list_generations,
    prepare_rescue_target,
    release_rescue_mounts,
    restore_snapshot,
    using_target,
)

PassphraseFn = Callable[[str], str]


def _is_luks(device: str) -> bool:
    if not device or not _which("cryptsetup"):
        return False
    proc = _run(["cryptsetup", "isLuks", device], timeout=10, check=False)
    return proc.returncode == 0


def _mapper_for_luks(device: str) -> str:
    for row in _walk_lsblk(_lsblk_tree()):
        path = str(row.get("path") or "")
        if path != device:
            continue
        children = row.get("children") if isinstance(row.get("children"), list) else []
        for child in children:
            if not isinstance(child, dict):
                continue
            child_path = str(child.get("path") or "")
            if child_path:
                return child_path
    name = Path(device).name
    guess = Path("/dev/mapper") / f"marvinos-rescue-{name}"
    if guess.exists():
        return str(guess)
    return ""


def discover_candidates() -> list[dict[str, Any]]:
    """Return MarvinOS install candidates visible from this environment."""
    live_root = _device_from_source(_findmnt("/", "SOURCE"))
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in _walk_lsblk(_lsblk_tree()):
        path = str(row.get("path") or "")
        fstype = str(row.get("fstype") or "")
        kind = str(row.get("type") or "")
        if not path or path in seen:
            continue
        if kind not in {"part", "disk", "crypt", "lvm"}:
            continue
        locked = fstype == "crypto_LUKS" or _is_luks(path)
        btrfs = fstype == "btrfs"
        if not locked and not btrfs:
            continue
        if path == live_root and not is_live_medium():
            # Running installed system: rescue is for offline/live media.
            continue
        mapper = _mapper_for_luks(path) if locked else ""
        unlocked_dev = mapper or (path if btrfs else "")
        item = {
            "device": path,
            "fstype": fstype or ("crypto_LUKS" if locked else ""),
            "locked": bool(locked and not mapper),
            "mapper": mapper or None,
            "btrfs_device": unlocked_dev or None,
            "label": f"{path} ({'LUKS' if locked else 'btrfs'}{', locked' if locked and not mapper else ''})",
        }
        found.append(item)
        seen.add(path)
        if mapper:
            seen.add(mapper)
    return found


def normalize_passphrase(passphrase: str) -> str:
    """Drop line endings only. A LUKS key must match the typed passphrase exactly."""
    return (passphrase or "").rstrip("\r\n")


def unlock_device(device: str, passphrase: str) -> str:
    device = str(device or "").strip()
    if not device:
        raise SnapshotError("Missing device to unlock.")
    if not _is_luks(device):
        return device
    existing = _mapper_for_luks(device)
    if existing:
        return existing
    cryptsetup = _which("cryptsetup")
    if not cryptsetup:
        raise SnapshotError("cryptsetup is required to unlock the installed disk.")
    secret = normalize_passphrase(passphrase)
    if not secret:
        raise SnapshotError("A LUKS passphrase is required.")
    mapper = f"marvinos-rescue-{Path(device).name}"
    # cryptsetup treats the whole key file as the passphrase. A trailing newline
    # is a different key and fails with "No key available" on Trixie.
    secret_bytes = secret.encode("utf-8")
    proc = subprocess.run(
        [
            cryptsetup,
            "luksOpen",
            "--key-file=-",
            f"--keyfile-size={len(secret_bytes)}",
            device,
            mapper,
        ],
        input=secret_bytes,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"unlock failed").decode("utf-8", "replace").strip()
        raise SnapshotError(f"Could not unlock {device}: {err}")
    opened = Path("/dev/mapper") / mapper
    if not opened.exists():
        raise SnapshotError(f"LUKS mapper {opened} did not appear after unlock.")
    return str(opened)


def close_mapper(mapper: str) -> None:
    name = Path(mapper).name
    if name.startswith("marvinos-rescue-") and _which("cryptsetup"):
        _run(["cryptsetup", "luksClose", name], timeout=30, check=False)


def _desktop_session() -> tuple[int, dict[str, str]] | None:
    """Return the logged-in graphical user and an environment that can show a dialog."""
    uids: list[int] = []
    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if sudo_user and sudo_user != "root":
        try:
            uids.append(pwd.getpwnam(sudo_user).pw_uid)
        except KeyError:
            pass
    pkexec_uid = (os.environ.get("PKEXEC_UID") or "").strip()
    if pkexec_uid.isdigit():
        uids.append(int(pkexec_uid))
    if os.geteuid() != 0:
        uids.append(os.geteuid())
    run_user = Path("/run/user")
    if run_user.is_dir():
        for entry in sorted(run_user.iterdir()):
            if entry.name.isdigit() and int(entry.name) >= 1000:
                uids.append(int(entry.name))
    seen: set[int] = set()
    for uid in uids:
        if uid in seen or uid < 1000:
            continue
        seen.add(uid)
        env = _session_env(uid)
        if env is not None:
            return uid, env
    return None


def _session_env(uid: int) -> dict[str, str] | None:
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return None
    runtime = Path(f"/run/user/{uid}")
    env = os.environ.copy()
    env["HOME"] = pw.pw_dir
    env["USER"] = pw.pw_name
    env["LOGNAME"] = pw.pw_name
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
        bus = runtime / "bus"
        if bus.exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
        wayland = ""
        try:
            runtime_entries = sorted(runtime.iterdir())
        except OSError:
            runtime_entries = []
        for path in runtime_entries:
            if path.name.startswith("wayland-") and not path.name.endswith(".lock"):
                wayland = path.name
                break
        if wayland:
            env["WAYLAND_DISPLAY"] = wayland
        for candidate in (
            runtime / "gdm" / "Xauthority",
            *sorted(runtime.glob(".mutter-Xwaylandauth*")),
            Path(pw.pw_dir) / ".Xauthority",
        ):
            if candidate.is_file():
                env["XAUTHORITY"] = str(candidate)
                break
    if not env.get("DISPLAY"):
        sockets = sorted(Path("/tmp/.X11-unix").glob("X*")) if Path("/tmp/.X11-unix").is_dir() else []
        if sockets:
            env["DISPLAY"] = ":" + sockets[0].name[1:]
    if env.get("WAYLAND_DISPLAY") or env.get("DISPLAY"):
        return env
    return None


def _have_zenity() -> bool:
    if not _which("zenity"):
        return False
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return True
    return _desktop_session() is not None


def _zenity_unusable(proc: subprocess.CompletedProcess[str]) -> bool:
    if proc.returncode == 0:
        return False
    err = (proc.stderr or "").lower()
    needles = (
        "cannot open display",
        "failed to open display",
        "no protocol specified",
        "unable to init server",
        "cannot connect to",
        "failed to initialize",
        "gtk-warning",
    )
    return any(needle in err for needle in needles)


def _run_zenity(args: list[str], *, timeout: float = 300) -> subprocess.CompletedProcess[str] | None:
    """Show zenity on the desktop session. None means the GUI could not be shown."""
    zenity = _which("zenity")
    if not zenity:
        return None
    cmd = [zenity, *args]
    session = _desktop_session()
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "check": False,
        "text": True,
        "capture_output": True,
    }
    try:
        if session is not None and os.geteuid() == 0:
            uid, env = session
            pw = pwd.getpwuid(uid)
            proc = subprocess.run(cmd, user=pw.pw_uid, group=pw.pw_gid, env=env, **kwargs)
        elif session is not None:
            _uid, env = session
            proc = subprocess.run(cmd, env=env, **kwargs)
        else:
            proc = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if _zenity_unusable(proc):
        return None
    return proc


def prompt_passphrase(device: str, *, passphrase_file: str | None = None) -> str:
    if passphrase_file:
        return normalize_passphrase(Path(passphrase_file).read_text(encoding="utf-8"))
    if _have_zenity():
        proc = _run_zenity(
            [
                "--password",
                "--title=MarvinOS snapshot rescue",
                f"--text=Passphrase for {device}",
            ]
        )
        if proc is not None:
            if proc.returncode != 0:
                raise SnapshotError("Passphrase prompt was cancelled.")
            return normalize_passphrase(proc.stdout or "")
    return getpass.getpass(f"Passphrase for {device}: ")


def pick_candidate(candidates: list[dict[str, Any]], device: str | None = None) -> dict[str, Any]:
    if device:
        for item in candidates:
            if device in {item.get("device"), item.get("mapper"), item.get("btrfs_device")}:
                return item
        return {
            "device": device,
            "locked": _is_luks(device),
            "mapper": _mapper_for_luks(device) or None,
            "btrfs_device": None if _is_luks(device) else device,
            "label": device,
        }
    if not candidates:
        raise SnapshotError("No MarvinOS LUKS or btrfs install was found.")
    if len(candidates) == 1:
        return candidates[0]
    if _have_zenity():
        args = [
            "--list",
            "--radiolist",
            "--title=MarvinOS snapshot rescue",
            "--text=Select the installed disk to rescue",
            "--column=Pick",
            "--column=Device",
            "--column=Details",
        ]
        for idx, item in enumerate(candidates):
            args.extend(["TRUE" if idx == 0 else "FALSE", str(item["device"]), str(item["label"])])
        proc = _run_zenity(args)
        if proc is not None:
            if proc.returncode != 0:
                raise SnapshotError("Disk selection was cancelled.")
            chosen = (proc.stdout or "").strip()
            for item in candidates:
                if item["device"] == chosen:
                    return item
            raise SnapshotError("No disk was selected.")
    print("MarvinOS installs:")
    for idx, item in enumerate(candidates, start=1):
        print(f"  {idx}) {item['label']}")
    raw = input("Select disk number: ").strip()
    try:
        index = int(raw)
    except ValueError as exc:
        raise SnapshotError("Invalid disk selection.") from exc
    if index < 1 or index > len(candidates):
        raise SnapshotError("Invalid disk selection.")
    return candidates[index - 1]


def pick_snapshot(generations: list[dict[str, Any]], snap_id: str | None = None) -> str:
    if snap_id:
        return snap_id
    if not generations:
        raise SnapshotError("No snapshots were found on the installed disk.")
    if _have_zenity():
        args = [
            "--list",
            "--radiolist",
            "--title=MarvinOS snapshot rescue",
            "--text=Select a snapshot to restore",
            "--column=Pick",
            "--column=ID",
            "--column=Details",
            "--width=720",
            "--height=400",
        ]
        for idx, item in enumerate(generations):
            detail = (
                f"{item.get('label') or item.get('created_at') or ''} "
                f"{item.get('kind') or ''} {item.get('comment') or ''}"
            ).strip()
            args.extend(["TRUE" if idx == 0 else "FALSE", str(item["id"]), detail])
        proc = _run_zenity(args)
        if proc is not None:
            if proc.returncode != 0:
                raise SnapshotError("Snapshot selection was cancelled.")
            chosen = (proc.stdout or "").strip()
            if not chosen:
                raise SnapshotError("No snapshot was selected.")
            return chosen
    print("Snapshots:")
    for idx, item in enumerate(generations, start=1):
        print(
            f"  {idx}) {item.get('label') or item.get('id')}  {item.get('id')}  "
            f"{item.get('kind') or ''}  {item.get('comment') or ''}"
        )
    raw = input("Select snapshot number: ").strip()
    try:
        index = int(raw)
    except ValueError as exc:
        raise SnapshotError("Invalid snapshot selection.") from exc
    if index < 1 or index > len(generations):
        raise SnapshotError("Invalid snapshot selection.")
    return str(generations[index - 1]["id"])


def confirm_restore(snap_id: str, *, assume_yes: bool = False) -> None:
    if assume_yes:
        return
    message = (
        f"Restore snapshot {snap_id}? This replaces the installed root and /home "
        "subvolumes, restores /boot and the EFI partition, and requires a reboot."
    )
    if _have_zenity():
        proc = _run_zenity(["--question", "--title=MarvinOS snapshot rescue", f"--text={message}"])
        if proc is not None:
            if proc.returncode != 0:
                raise SnapshotError("Restore cancelled.")
            return
    answer = input(message + " Type yes to continue: ").strip().lower()
    if answer not in {"y", "yes"}:
        raise SnapshotError("Restore cancelled.")


def open_btrfs_device(
    candidate: dict[str, Any],
    *,
    passphrase_file: str | None = None,
    passphrase_fn: PassphraseFn | None = None,
) -> tuple[str, str | None]:
    device = str(candidate.get("device") or "")
    mapper = str(candidate.get("mapper") or "") or None
    if candidate.get("locked") or _is_luks(device):
        if mapper:
            return mapper, None
        prompt = passphrase_fn or (lambda dev: prompt_passphrase(dev, passphrase_file=passphrase_file))
        opened = unlock_device(device, prompt(device))
        return opened, opened if opened != device else None
    return str(candidate.get("btrfs_device") or device), None


def list_target_snapshots(btrfs_device: str) -> list[dict[str, Any]]:
    target = prepare_rescue_target(btrfs_device)
    try:
        with using_target(target):
            return list_generations()
    finally:
        release_rescue_mounts()


def restore_target_snapshot(btrfs_device: str, snap_id: str) -> dict[str, Any]:
    target = prepare_rescue_target(btrfs_device)
    try:
        with using_target(target):
            return restore_snapshot(snap_id)
    finally:
        release_rescue_mounts()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="marvinos-snapshot-rescue",
        description="Restore a MarvinOS btrfs snapshot from live media or another rescue environment.",
    )
    parser.add_argument("--device", help="LUKS partition or unlocked btrfs device")
    parser.add_argument("--list", action="store_true", help="List snapshots on the selected disk")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--restore", metavar="ID", help="Restore this snapshot id")
    parser.add_argument("--yes", action="store_true", help="Do not ask for restore confirmation")
    parser.add_argument("--passphrase-file", help="Read the LUKS passphrase from this file")
    parser.add_argument("--discover", action="store_true", help="List candidate install disks and exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-snapshot-rescue", file=sys.stderr)
        return 1
    args = build_parser().parse_args(argv)
    mapper_to_close: str | None = None
    try:
        from marvinos_common.snapshot_firmware import repair_disks_for_rescue

        repair_notes = repair_disks_for_rescue()
        for note in repair_notes:
            print(note, file=sys.stderr)
        candidates = discover_candidates()
        if args.discover:
            payload = {"candidates": candidates}
            print(json.dumps(payload, indent=2) if args.json else "\n".join(c["label"] for c in candidates) or "None")
            return 0
        candidate = pick_candidate(candidates, args.device)
        btrfs_device, mapper_to_close = open_btrfs_device(
            candidate, passphrase_file=args.passphrase_file
        )
        generations = list_target_snapshots(btrfs_device)
        if args.list or (not args.restore and args.json):
            payload = {"device": btrfs_device, "snapshots": generations}
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                if not generations:
                    print("No snapshots found.")
                for item in generations:
                    print(
                        f"{item.get('label') or item.get('id')}  {item.get('id')}  "
                        f"{item.get('kind') or ''}  {item.get('comment') or ''}"
                    )
            if not args.restore:
                return 0
        snap_id = pick_snapshot(generations, args.restore)
        confirm_restore(snap_id, assume_yes=args.yes)
        result = restore_target_snapshot(btrfs_device, snap_id)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(result.get("operation", {}).get("summary") or f"Restored {snap_id}. Reboot to finish.")
            print("Reboot this machine to start the restored system. Rescue does not reboot automatically.")
        return 0
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        release_rescue_mounts()
        if mapper_to_close:
            close_mapper(mapper_to_close)


if __name__ == "__main__":
    raise SystemExit(main())
