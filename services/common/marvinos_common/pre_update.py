"""Snapshot the system before apt unpacks a system or MarvinOS update."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from marvinos_common.snapshots import (
    SnapshotError,
    capability,
    create_snapshot,
    pin_snapshot,
    prune,
    space_status,
)

STAMP_PATH = Path("/run/marvinos/pre-update-snapshot.json")
STAMP_MAX_AGE_SEC = 45 * 60
STATE_PATH = Path("/var/lib/marvinos/snapshots/pre-update.json")


def _read_cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()


def _ppid(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("PPid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return 0
    return 0


def ancestor_commands(start_pid: int | None = None) -> list[str]:
    pid = int(start_pid or os.getpid())
    seen: set[int] = set()
    out: list[str] = []
    while pid > 1 and pid not in seen:
        seen.add(pid)
        cmd = _read_cmdline(pid)
        if cmd:
            out.append(cmd)
        pid = _ppid(pid)
    return out


def _apt_words(commands: list[str]) -> list[str]:
    words: list[str] = []
    for cmd in commands:
        parts = cmd.split()
        if not parts:
            continue
        base = Path(parts[0]).name
        if base in {"apt", "apt-get", "aptitude", "unattended-upgrade", "unattended-upgrades"}:
            words.extend(parts)
    return words


def transaction_needs_snapshot(
    packages: list[str],
    commands: list[str] | None = None,
) -> tuple[bool, str]:
    """Return whether this apt transaction should snapshot, and a short reason."""
    if os.environ.get("MARVINOS_PREUPDATE_FORCE") == "1":
        return True, "marvinos update"
    commands = commands if commands is not None else ancestor_commands()
    joined = " ".join(commands).lower()
    words = [w.lower() for w in _apt_words(commands)]
    if "unattended-upgrade" in joined or "unattended-upgrades" in joined:
        return True, "unattended upgrade"
    if any(token in words for token in ("upgrade", "full-upgrade", "dist-upgrade", "safe-upgrade")):
        return True, "system upgrade"
    pkgs = [p for p in packages if p and not p.startswith("-")]
    named = pkgs + [part for cmd in commands for part in cmd.split()]
    if any("marvinos-desktop" in Path(p).name for p in named):
        return True, "MarvinOS package update"
    # Explicit install list from the parent command, ignoring options.
    install_args: list[str] = []
    collecting = False
    for word in words:
        if word in {"install", "reinstall"}:
            collecting = True
            continue
        if collecting:
            if word.startswith("-"):
                continue
            install_args.append(word)
    if len(install_args) == 1 and install_args[0] != "marvinos-desktop":
        return False, "single unrelated package install"
    if install_args:
        return True, "multi-package install"
    if pkgs:
        return True, "package transaction"
    return False, "no package change"


def _stamp_fresh() -> dict[str, Any] | None:
    try:
        data = json.loads(STAMP_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    created = float(data.get("created_at") or 0)
    if created and (time.time() - created) <= STAMP_MAX_AGE_SEC and data.get("id"):
        return data
    return None


def write_stamp(snap_id: str, reason: str) -> None:
    STAMP_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"id": snap_id, "reason": reason, "created_at": time.time()}
    STAMP_PATH.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def last_pre_update() -> dict[str, Any]:
    for path in (STAMP_PATH, STATE_PATH):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("id"):
            return data
    return {}


def _confirm_without_snapshot(reason: str) -> bool:
    if os.environ.get("MARVINOS_PREUPDATE_YES") == "1":
        return False
    try:
        tty = open("/dev/tty", "r+", encoding="utf-8")
    except OSError:
        return False
    try:
        tty.write(
            "MarvinOS cannot take a rollback snapshot "
            f"({reason}). Continue this update with no snapshot? [y/N] "
        )
        tty.flush()
        answer = tty.readline().strip().lower()
    finally:
        tty.close()
    return answer in {"y", "yes"}


def ensure_pre_update_snapshot(
    *,
    packages: list[str] | None = None,
    commands: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Create and pin a pre-update snapshot, or raise SnapshotError to stop apt."""
    existing = _stamp_fresh()
    if existing and not force:
        return {"status": "skipped", "reason": "already snapshotted", **existing}
    needed, reason = transaction_needs_snapshot(packages or [], commands)
    if force:
        needed, reason = True, reason if needed else "marvinos update"
    if not needed:
        return {"status": "skipped", "reason": reason}
    cap = capability()
    if not cap.get("supported"):
        why = str(cap.get("reason") or "Snapshots are not supported.")
        if _confirm_without_snapshot(why):
            return {"status": "continued-without-snapshot", "reason": why}
        raise SnapshotError(f"Update stopped: {why}")
    try:
        prune()
    except SnapshotError as exc:
        # Prune failure is fatal only when the store is still over cap.
        space = space_status()
        if space.get("over_cap"):
            raise SnapshotError(f"Update stopped: {exc}") from exc
    space = space_status()
    if space.get("over_cap"):
        raise SnapshotError(
            "Update stopped: snapshot store is still over the space cap after pruning."
        )
    created = create_snapshot(
        comment=f"pre-update: {reason}",
        kind="pre-update",
        prune_after=True,
    )
    snap = created.get("snapshot") or {}
    snap_id = str(snap.get("id") or "")
    if not snap_id:
        raise SnapshotError("Update stopped: snapshot create did not return an id.")
    pin_snapshot(snap_id, reason="pre-update")
    write_stamp(snap_id, reason)
    print(f"MarvinOS pre-update snapshot {snap_id}", flush=True)
    return {"status": "created", "id": snap_id, "reason": reason, "snapshot": snap}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    packages = [a for a in args if a and not a.startswith("-")]
    try:
        result = ensure_pre_update_snapshot(packages=packages)
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if result.get("status") == "created":
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
