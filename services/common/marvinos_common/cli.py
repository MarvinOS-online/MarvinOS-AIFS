"""``marvinos`` command center for health, snapshots, peers, disk, update, and diagnose."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from marvinos_common.diagnose import bundle_as_context, gather_bundle
from marvinos_common.disk_space import disk_space_summary
from marvinos_common.pre_update import ensure_pre_update_snapshot
from marvinos_common.snapshots import SnapshotError, overview


def _json_mode(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def _emit(args: argparse.Namespace, payload: dict[str, Any], text: str) -> int:
    if _json_mode(args):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(text.rstrip())
    return 0 if payload.get("ok", True) else 1


def _need_root(action: str) -> None:
    if os.geteuid() != 0:
        raise SystemExit(f"Run as root: sudo marvinos {action}")


def _file_api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Call the local File API when the desktop token is readable."""
    import http.client
    import socket

    sock = (os.environ.get("MARVINOS_FILE_API_SOCK") or "/run/marvinos/file-api.sock").strip()
    if not Path(sock).exists():
        return None
    token = ""
    for candidate in (
        os.environ.get("MARVINOS_LOCAL_API_TOKEN") or "",
        "/etc/marvinos/local-api.token",
        "/opt/MarvinOS_Data/indexer/config/local-api.token",
    ):
        raw = candidate.strip()
        if not raw:
            continue
        if raw.startswith("/"):
            try:
                token = Path(raw).read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
        else:
            token = raw
        if token:
            break
    if not token:
        return None

    class UnixHTTPConnection(http.client.HTTPConnection):
        def __init__(self) -> None:
            super().__init__("localhost", timeout=30)

        def connect(self) -> None:
            sock_obj = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock_obj.settimeout(30)
            sock_obj.connect(sock)
            self.sock = sock_obj

    headers = {
        "X-MarvinOS-Token": token,
        "X-MarvinOS-Uid": str(os.getuid()),
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        conn = UnixHTTPConnection()
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        conn.close()
    except OSError:
        return None
    if resp.status >= 400:
        return None
    try:
        payload = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _health_script() -> Path:
    for path in (
        Path("/opt/marvinos/native/bin/health-native.sh"),
        Path(__file__).resolve().parents[3] / "native" / "bin" / "health-native.sh",
    ):
        if path.is_file():
            return path
    return Path("/opt/marvinos/native/bin/health-native.sh")


def cmd_health(args: argparse.Namespace) -> int:
    script = _health_script()
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, check=False)
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    checks = []
    for line in lines:
        ok = line.startswith("OK")
        checks.append({"line": line, "ok": ok})
    payload = {
        "ok": proc.returncode == 0,
        "checks": checks,
        "output": proc.stdout or "",
    }
    return _emit(args, payload, proc.stdout or proc.stderr or "health check produced no output")


def cmd_snapshot(args: argparse.Namespace) -> int:
    action = args.snapshot_cmd
    if action == "list":
        data = _file_api("GET", "/ops/snapshots") or overview()
        snaps = data.get("snapshots") or []
        lines = []
        for item in snaps:
            pin = " pinned" if item.get("pinned") else ""
            origin = item.get("received_from") or "local"
            lines.append(
                f"{item.get('id')}  {item.get('kind') or ''}  {origin}{pin}  {item.get('comment') or ''}"
            )
        text = "\n".join(lines) if lines else "No snapshots."
        return _emit(args, {"ok": True, **data}, text)
    if action == "create":
        _need_root("snapshot create")
        from marvinos_common.snapshots import create_snapshot

        try:
            result = create_snapshot(comment=args.comment or "", kind="manual")
        except SnapshotError as exc:
            return _emit(args, {"ok": False, "error": str(exc)}, str(exc))
        snap = result.get("snapshot") or {}
        return _emit(args, {"ok": True, **result}, f"Created snapshot {snap.get('id')}")
    if action == "restore":
        _need_root("snapshot restore")
        from marvinos_common.snapshots import restore_snapshot

        if not args.id:
            raise SystemExit("marvinos snapshot restore needs a snapshot id")
        try:
            result = restore_snapshot(args.id)
        except SnapshotError as exc:
            return _emit(args, {"ok": False, "error": str(exc)}, str(exc))
        return _emit(args, {"ok": True, **result}, f"Restored snapshot {args.id}. Reboot to finish.")
    if action == "send":
        _need_root("snapshot send")
        from marvinos_common.snapshot_transfer import send_snapshot

        if not args.id or not args.peer:
            raise SystemExit("marvinos snapshot send needs a snapshot id and --peer")
        try:
            result = send_snapshot(args.id, args.peer, incremental=bool(args.incremental))
        except SnapshotError as exc:
            return _emit(args, {"ok": False, "error": str(exc)}, str(exc))
        return _emit(args, {"ok": True, **result}, f"Sent snapshot {args.id} to {args.peer}")
    raise SystemExit("usage: marvinos snapshot list|create|restore|send")


def _peer_cli() -> list[str]:
    return ["/usr/bin/marvinos-peer"] if Path("/usr/bin/marvinos-peer").exists() else [
        sys.executable,
        "/opt/marvinos/services/peer_gateway/cli.py",
    ]


def cmd_peer(args: argparse.Namespace) -> int:
    action = args.peer_cmd
    proc = subprocess.run(_peer_cli() + [action], capture_output=True, text=True, check=False)
    text = (proc.stdout or proc.stderr or "").strip()
    payload: dict[str, Any] = {"ok": proc.returncode == 0, "action": action, "output": text}
    if action == "status":
        for line in text.splitlines():
            if ":" in line:
                key, value = line.split(":", 1)
                payload[key.strip().lower().replace(" ", "_")] = value.strip()
    elif action == "list":
        peers = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0] != "No":
                peers.append({"id": parts[0], "name": parts[1], "status": parts[2], "line": line})
        payload["peers"] = peers
    return _emit(args, payload, text or "(no output)")


def cmd_disk(args: argparse.Namespace) -> int:
    repo = None
    try:
        from marvinos_common.config import get_settings
        from marvinos_common.db import FSIRepository

        settings = get_settings()
        if Path(settings.db_path).is_file():
            repo = FSIRepository(settings.db_path)
    except Exception:
        repo = None
    query = "/ops/disk-space?home=1" if args.home else "/ops/disk-space"
    summary = _file_api("GET", query) or disk_space_summary(repo, home_only=bool(args.home))
    root = summary["root"]
    snaps = summary["snapshots"]
    lines = [
        f"Root used {root['used_bytes']} / {root['total_bytes']} bytes, free {root['free_bytes']}",
        f"Home free {summary['home']['free_bytes']} bytes",
        (
            f"Snapshots {snaps.get('used_bytes', 0)} / cap {snaps.get('cap_bytes', 0)} "
            f"({snaps.get('cap_percent', 25)}%)"
        ),
        "Largest indexed directories:",
    ]
    for row in summary.get("directories") or []:
        lines.append(f"  {row['bytes']:>12}  {row['path']}")
    return _emit(args, {"ok": True, **summary}, "\n".join(lines))


def cmd_diagnose(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        # Journal access for system units usually needs root; still try.
        pass
    query = "/ops/diagnose"
    if args.unit:
        query += f"?unit={args.unit}"
    remote = _file_api("GET", query)
    bundle = remote.get("bundle") if isinstance(remote, dict) and remote.get("bundle") else gather_bundle(unit=args.unit)
    text = bundle_as_context(bundle)
    if not _json_mode(args):
        print(text)
        print("Open Chat with: marvinos-chat --diagnose" + (f" {args.unit}" if args.unit else ""))
        return 0
    print(json.dumps({"ok": True, "bundle": bundle}, indent=2))
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    _need_root("setup")
    setup = shutil.which("marvinos-setup") or "/usr/bin/marvinos-setup"
    os.execv(setup, [setup, *args.setup_args])
    return 1


def cmd_update(args: argparse.Namespace) -> int:
    _need_root("update")
    if not args.yes:
        print("A snapshot will be taken, then package updates will be installed.")
        try:
            answer = input("Continue? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Update cancelled.")
            return 1
    os.environ["MARVINOS_PREUPDATE_FORCE"] = "1"
    if args.yes:
        os.environ["MARVINOS_PREUPDATE_YES"] = "1"
    try:
        snap = ensure_pre_update_snapshot(force=True)
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if snap.get("id"):
        print(f"Rollback snapshot: {snap['id']}")
    update = subprocess.run(["apt-get", "update"], check=False)
    if update.returncode != 0:
        return update.returncode
    upgrade_cmd = ["apt-get", "upgrade"]
    if args.yes:
        upgrade_cmd.append("-y")
    upgrade = subprocess.run(upgrade_cmd, check=False)
    return upgrade.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="marvinos", description="MarvinOS command center")
    parser.add_argument("--json", action="store_true", help="Print one JSON object")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_health = sub.add_parser("health", help="Run the local health probe")
    p_health.add_argument("--json", action="store_true")
    p_health.set_defaults(func=cmd_health)

    p_snap = sub.add_parser("snapshot", help="List, create, restore, or send snapshots")
    snap_sub = p_snap.add_subparsers(dest="snapshot_cmd", required=True)
    p_list = snap_sub.add_parser("list")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_snapshot)
    p_create = snap_sub.add_parser("create")
    p_create.add_argument("--comment", default="")
    p_create.add_argument("--json", action="store_true")
    p_create.set_defaults(func=cmd_snapshot)
    p_restore = snap_sub.add_parser("restore")
    p_restore.add_argument("id")
    p_restore.add_argument("--json", action="store_true")
    p_restore.set_defaults(func=cmd_snapshot)
    p_send = snap_sub.add_parser("send")
    p_send.add_argument("id")
    p_send.add_argument("--peer", required=True)
    p_send.add_argument("--incremental", action="store_true")
    p_send.add_argument("--json", action="store_true")
    p_send.set_defaults(func=cmd_snapshot)

    p_peer = sub.add_parser("peer", help="Show Fleet Group status or members")
    peer_sub = p_peer.add_subparsers(dest="peer_cmd", required=True)
    for name in ("status", "list"):
        item = peer_sub.add_parser(name)
        item.add_argument("--json", action="store_true")
        item.set_defaults(func=cmd_peer)

    p_update = sub.add_parser("update", help="Snapshot, then install package updates")
    p_update.add_argument("--yes", action="store_true")
    p_update.add_argument("--json", action="store_true")
    p_update.set_defaults(func=cmd_update)

    p_disk = sub.add_parser("disk", help="Show disk and snapshot-store usage")
    p_disk.add_argument("--home", action="store_true", help="Limit indexed directories to /home")
    p_disk.add_argument("--json", action="store_true")
    p_disk.set_defaults(func=cmd_disk)

    p_diag = sub.add_parser("diagnose", help="Collect a redacted host-diagnosis bundle")
    p_diag.add_argument("--unit", default="")
    p_diag.add_argument("--json", action="store_true")
    p_diag.set_defaults(func=cmd_diagnose)

    p_setup = sub.add_parser("setup", help="Run marvinos-setup")
    p_setup.add_argument("setup_args", nargs=argparse.REMAINDER)
    p_setup.set_defaults(func=cmd_setup)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "json", False) is False and "--json" in (argv or sys.argv[1:]):
        args.json = True
    if args.cmd == "diagnose" and not getattr(args, "unit", None):
        args.unit = None
    elif args.cmd == "diagnose" and args.unit == "":
        args.unit = None
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
