"""Send and receive snapshot generations between Fleet Group members."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import threading
from pathlib import Path
from typing import Any, Iterator

import httpx

from marvinos_common import fleet_roster, snapshots
from marvinos_common.peer_trust import classical_kex_allowed, mlkem_groups_available
from marvinos_common.snapshots import SnapshotError

INCOMING_DIR = Path("/var/lib/marvinos/snapshot-incoming")
SEND_DIR = Path("/var/lib/marvinos/snapshots/outgoing")
_peer_cache: dict[str, Any] = {"at": 0.0, "peers": []}
_peer_lock = threading.Lock()


def _run(args: list[str], *, timeout: float = 600.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=False, capture_output=True, text=True, timeout=timeout)


def filesystem_is_luks(path: str = "/") -> bool:
    """True when ``path`` sits on a LUKS-backed block device."""
    found = _run(["findmnt", "-n", "-o", "SOURCE", path], timeout=10)
    source = (found.stdout or "").strip()
    if not source:
        return False
    if "[" in source:
        source = source.split("[", 1)[0]
    tree = _run(["lsblk", "-srno", "FSTYPE", source], timeout=10)
    return any(line.strip() == "crypto_LUKS" for line in (tree.stdout or "").splitlines())


def require_pq_transport() -> None:
    if classical_kex_allowed():
        raise SnapshotError("Snapshot transfer refuses classical TLS key exchange.")
    if not mlkem_groups_available():
        raise SnapshotError("Snapshot transfer requires ML-KEM TLS key exchange.")


def receive_capability() -> dict[str, Any]:
    reasons: list[str] = []
    if not fleet_roster.is_fleet_member():
        reasons.append("This host is not a Fleet Group member.")
    luks = filesystem_is_luks("/")
    if not luks:
        reasons.append("Receiving a snapshot requires a local LUKS-encrypted filesystem.")
    cap = snapshots.capability()
    if not cap.get("supported"):
        reasons.append(str(cap.get("reason") or "Snapshots need a btrfs root filesystem."))
    space = {"volume_bytes": 0, "used_bytes": 0, "cap_bytes": 0, "free_bytes": 0}
    copies: list[dict[str, Any]] = []
    if cap.get("supported"):
        held = False
        try:
            snapshots._ensure_toplevel()
            held = True
            space = snapshots.space_status()
            copies = [
                {
                    "id": item.get("id"),
                    "kind": item.get("kind"),
                    "received_from": item.get("received_from") or "",
                    "transfer": item.get("transfer") or "",
                    "parent_id": item.get("parent_id") or "",
                }
                for item in snapshots.list_generations()
            ]
        except SnapshotError as exc:
            reasons.append(str(exc))
        finally:
            if held:
                snapshots._release_toplevel()
    try:
        usage = os.statvfs("/")
        free_bytes = int(usage.f_bavail * usage.f_frsize)
    except OSError:
        free_bytes = 0
    space["free_bytes"] = free_bytes
    if space.get("cap_bytes") and int(space.get("used_bytes") or 0) >= int(space.get("cap_bytes") or 0):
        reasons.append("The snapshot store is already at its space cap.")
    node = fleet_roster.load_node() or {}
    return {
        "can_receive": not reasons,
        "reason": " ".join(reasons),
        "luks": luks,
        "btrfs": bool(cap.get("supported")),
        "fleet_member": fleet_roster.is_fleet_member(),
        "node_id": str(node.get("node_id") or ""),
        "name": str(node.get("name") or ""),
        "space": space,
        "snapshots": copies,
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _generation_dir(snap_id: str) -> Path:
    snap_id = snapshots._validate_id(snap_id)
    gen = snapshots._store_path() / snap_id
    if not gen.is_dir():
        raise SnapshotError(f"Snapshot {snap_id} was not found.")
    return gen


def _send_stream(subvol: Path, dest: Path, parent: Path | None) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["btrfs", "send"]
    if parent is not None:
        cmd.extend(["-p", str(parent)])
    cmd.extend(["-f", str(dest), str(subvol)])
    proc = _run(cmd, timeout=24 * 3600)
    if proc.returncode != 0:
        raise SnapshotError(f"btrfs send failed: {(proc.stderr or proc.stdout or '').strip()}")
    return _sha256_file(dest)


def build_transfer(snap_id: str, *, parent_id: str | None = None) -> Path:
    """Write a tar of one generation and return its path."""
    require_pq_transport()
    held = False
    try:
        snapshots._ensure_toplevel()
        held = True
        gen = _generation_dir(snap_id)
        manifest = snapshots._read_manifest(gen) or {}
        parent_gen = None
        if parent_id:
            parent_gen = _generation_dir(parent_id)
        SEND_DIR.mkdir(parents=True, exist_ok=True)
        work = SEND_DIR / f"{snap_id}.work"
        if work.exists():
            shutil.rmtree(work)
        work.mkdir(parents=True)
        root_sha = _send_stream(gen / "root", work / "root.send", None if parent_gen is None else parent_gen / "root")
        home_sha = ""
        if (gen / "home").exists():
            home_parent = None if parent_gen is None else parent_gen / "home"
            if home_parent is not None and not home_parent.exists():
                raise SnapshotError(f"Parent snapshot {parent_id} has no home subvolume.")
            home_sha = _send_stream(gen / "home", work / "home.send", home_parent)
        for name in ("manifest.json", "boot.tar.zst", "boot.tar.zst.sha256", "esp.tar.zst", "esp.tar.zst.sha256"):
            src = gen / name
            if src.is_file():
                shutil.copy2(src, work / name)
        firmware = gen / "firmware"
        if firmware.is_dir():
            shutil.copytree(firmware, work / "firmware")
        node = fleet_roster.load_node() or {}
        transfer = {
            "id": snap_id,
            "mode": "incremental" if parent_id else "full",
            "parent_id": parent_id or "",
            "source_node": str(node.get("node_id") or ""),
            "source_name": str(node.get("name") or ""),
            "root_sha256": root_sha,
            "home_sha256": home_sha,
            "boot_sha256": str(manifest.get("boot_sha256") or ""),
            "esp_sha256": str(manifest.get("esp_sha256") or ""),
            "home": bool(manifest.get("home")),
        }
        (work / "transfer.json").write_text(json.dumps(transfer, indent=2) + "\n", encoding="utf-8")
        tar_path = SEND_DIR / f"{snap_id}.tar"
        if tar_path.exists():
            tar_path.unlink()
        with tarfile.open(tar_path, "w") as tar:
            tar.add(work, arcname=".")
        shutil.rmtree(work, ignore_errors=True)
        return tar_path
    finally:
        if held:
            snapshots._release_toplevel()


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for member in tar.getmembers():
        name = Path(member.name)
        if name.is_absolute() or ".." in name.parts:
            raise SnapshotError("Snapshot transfer contains an unsafe path.")
    tar.extractall(dest, filter="data")


def apply_received_tar(tar_path: Path) -> dict[str, Any]:
    cap = receive_capability()
    if not cap.get("can_receive"):
        raise SnapshotError(cap.get("reason") or "This host cannot receive snapshots.")
    tar_path = Path(tar_path)
    if not tar_path.is_file():
        raise SnapshotError("Snapshot transfer file is missing.")
    try:
        usage = os.statvfs("/")
        free_bytes = int(usage.f_bavail * usage.f_frsize)
    except OSError:
        free_bytes = 0
    if tar_path.stat().st_size > free_bytes:
        raise SnapshotError("Not enough free space to receive this snapshot.")
    staging = INCOMING_DIR / f"apply-{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)
    held = False
    gen: Path | None = None
    try:
        with tarfile.open(tar_path, "r") as tar:
            _safe_extract(tar, staging)
        transfer = json.loads((staging / "transfer.json").read_text(encoding="utf-8"))
        snap_id = snapshots._validate_id(str(transfer.get("id") or ""))
        mode = str(transfer.get("mode") or "")
        parent_id = str(transfer.get("parent_id") or "")
        if mode not in {"full", "incremental"}:
            raise SnapshotError("Snapshot transfer mode is invalid.")
        if mode == "incremental":
            snapshots._validate_id(parent_id)
        for name, key in (("root.send", "root_sha256"), ("home.send", "home_sha256")):
            expected = str(transfer.get(key) or "")
            path = staging / name
            if name == "home.send" and not transfer.get("home"):
                continue
            if not path.is_file():
                raise SnapshotError(f"Snapshot transfer is missing {name}.")
            if expected and _sha256_file(path) != expected:
                raise SnapshotError(f"Checksum mismatch for {name}.")
        snapshots._ensure_toplevel()
        held = True
        store = snapshots._store_path()
        gen = store / snap_id
        if gen.exists():
            raise SnapshotError(f"Snapshot {snap_id} already exists on this host.")
        if mode == "incremental":
            parent = store / parent_id
            if not (parent / "root").exists():
                raise SnapshotError(f"Incremental receive needs parent snapshot {parent_id}.")
        gen.mkdir(parents=True)
        proc = _run(["btrfs", "receive", "-f", str(staging / "root.send"), str(gen)], timeout=24 * 3600)
        if proc.returncode != 0 or not (gen / "root").exists():
            raise SnapshotError(f"btrfs receive failed: {(proc.stderr or proc.stdout or '').strip()}")
        if transfer.get("home"):
            proc = _run(["btrfs", "receive", "-f", str(staging / "home.send"), str(gen)], timeout=24 * 3600)
            if proc.returncode != 0 or not (gen / "home").exists():
                raise SnapshotError(f"btrfs receive of home failed: {(proc.stderr or proc.stdout or '').strip()}")
        for name in ("boot.tar.zst", "boot.tar.zst.sha256", "esp.tar.zst", "esp.tar.zst.sha256"):
            src = staging / name
            if src.is_file():
                shutil.copy2(src, gen / name)
        if (staging / "firmware").is_dir():
            shutil.copytree(staging / "firmware", gen / "firmware")
        manifest = snapshots._read_manifest(staging) or {"id": snap_id}
        manifest["id"] = snap_id
        manifest["kind"] = "received"
        manifest["received_from"] = str(transfer.get("source_name") or transfer.get("source_node") or "")
        manifest["source_node"] = str(transfer.get("source_node") or "")
        manifest["transfer"] = mode
        manifest["parent_id"] = parent_id
        snapshots._write_manifest(gen, manifest)
        ok, detail = snapshots._generation_ok(manifest, gen, verify_bytes=True)
        if not ok:
            raise SnapshotError(detail or "Received snapshot failed checksum verification.")
        return {"ok": True, "id": snap_id, "mode": mode, "parent_id": parent_id}
    except Exception:
        if gen is not None and gen.exists():
            snapshots._delete_subvol(gen / "root")
            snapshots._delete_subvol(gen / "home")
            shutil.rmtree(gen, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if held:
            snapshots._release_toplevel()


def _peer_headers() -> dict[str, str]:
    token = fleet_roster.my_fleet_token()
    if not token:
        raise SnapshotError("This host has no Fleet Group token.")
    return {"Authorization": f"Bearer {token}"}


def probe_peer(member: dict[str, Any]) -> dict[str, Any]:
    url = str(member.get("url") or "").rstrip("/")
    item = {
        "id": str(member.get("node_id") or ""),
        "name": str(member.get("name") or member.get("node_id") or ""),
        "url": url,
        "can_receive": False,
        "reason": "Peer URL is missing.",
        "snapshots": [],
    }
    if not url:
        return item
    try:
        require_pq_transport()
        with httpx.Client(timeout=8.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
            response = client.get(f"{url}/peer/snapshots/capability", headers=_peer_headers())
        if response.status_code != 200:
            item["reason"] = f"Peer returned HTTP {response.status_code}."
            return item
        payload = response.json()
        item["can_receive"] = bool(payload.get("can_receive"))
        item["reason"] = str(payload.get("reason") or "")
        item["snapshots"] = payload.get("snapshots") if isinstance(payload.get("snapshots"), list) else []
        item["luks"] = bool(payload.get("luks"))
        item["space"] = payload.get("space") if isinstance(payload.get("space"), dict) else {}
        return item
    except Exception as exc:  # noqa: BLE001
        item["reason"] = str(exc)
        return item


def list_receive_peers(*, refresh: bool = False) -> list[dict[str, Any]]:
    import time

    now = time.time()
    with _peer_lock:
        if not refresh and _peer_cache["peers"] and now - float(_peer_cache["at"]) < 15:
            return list(_peer_cache["peers"])
    if not fleet_roster.is_fleet_member():
        peers: list[dict[str, Any]] = []
    else:
        peers = [probe_peer(member) for member in fleet_roster.active_thick_members(exclude_self=True)]
    with _peer_lock:
        _peer_cache["at"] = now
        _peer_cache["peers"] = peers
    return list(peers)


def _choose_parent(snap_id: str, peer: dict[str, Any]) -> str | None:
    remote_ids = {str(item.get("id") or "") for item in peer.get("snapshots") or [] if isinstance(item, dict)}
    if snap_id in remote_ids:
        raise SnapshotError(f"{peer.get('name') or 'Peer'} already has snapshot {snap_id}.")
    candidates = sorted(remote_id for remote_id in remote_ids if remote_id and remote_id < snap_id)
    return candidates[-1] if candidates else None


def send_snapshot(snap_id: str, peer_id: str, *, incremental: bool = False) -> dict[str, Any]:
    require_pq_transport()
    if not fleet_roster.is_fleet_member():
        raise SnapshotError("Snapshot send requires Fleet Group membership.")
    peer_id = str(peer_id or "").strip()
    member = next(
        (item for item in fleet_roster.active_thick_members(exclude_self=True) if str(item.get("node_id") or "") == peer_id),
        None,
    )
    if member is None:
        raise SnapshotError("Choose a Fleet Group member to receive this snapshot.")
    peer = probe_peer(member)
    if not peer.get("can_receive"):
        raise SnapshotError(peer.get("reason") or "That peer cannot receive snapshots.")
    if not peer.get("luks"):
        raise SnapshotError("The receiving machine must have a local LUKS-encrypted filesystem.")
    parent_id = _choose_parent(snap_id, peer) if incremental else None
    if incremental and not parent_id:
        raise SnapshotError("Incremental send needs an older snapshot already stored on that peer.")
    snapshots._set_state(phase="prepare-send", progress=0.1, summary=f"Preparing snapshot {snap_id} for send…")
    tar_path = build_transfer(snap_id, parent_id=parent_id)
    try:
        size = tar_path.stat().st_size
        free = int((peer.get("space") or {}).get("free_bytes") or 0) if isinstance(peer.get("space"), dict) else 0
        # Capability from the last probe may omit space; the receiver checks again.
        snapshots._append_output(f"Sending {snap_id} ({size} bytes) to {peer.get('name')}")
        snapshots._set_state(phase="send", progress=0.4, summary=f"Sending {snap_id} to {peer.get('name')}…")
        url = str(peer.get("url") or "").rstrip("/")
        with tar_path.open("rb") as fh:
            with httpx.Client(timeout=None, verify=fleet_roster.peer_ssl_verify(url)) as client:
                response = client.post(
                    f"{url}/peer/snapshots/receive",
                    headers={**_peer_headers(), "Content-Type": "application/x-tar"},
                    content=fh,
                )
        if response.status_code != 200:
            detail = response.text.strip() or f"HTTP {response.status_code}"
            raise SnapshotError(f"Peer refused the snapshot: {detail}")
        payload = response.json()
        snapshots._append_output(f"Peer stored {payload.get('id') or snap_id}")
        return {"ok": True, "id": snap_id, "peer": peer.get("name"), "mode": "incremental" if parent_id else "full"}
    finally:
        tar_path.unlink(missing_ok=True)


def start_send_async(snap_id: str, peer_id: str, *, incremental: bool = False) -> dict[str, Any]:
    snap_id = snapshots._validate_id(snap_id)
    if snapshots._op_lock.locked() or snapshots.current_operation().get("status") == "running":
        return {"status": "running", "operation": snapshots.current_operation()}
    snapshots._set_state(
        status="running",
        phase="queued",
        progress=0.01,
        summary=f"Send of {snap_id} queued…",
        error=None,
        reboot_required=False,
        output="",
    )

    def worker() -> None:
        if not snapshots._op_lock.acquire(blocking=False):
            snapshots._set_state(status="error", phase="error", summary="A snapshot operation is already running.", error="busy")
            return
        try:
            result = send_snapshot(snap_id, peer_id, incremental=incremental)
            snapshots._set_state(
                status="done",
                phase="done",
                progress=1.0,
                summary=f"Sent {result['id']} to {result['peer']} ({result['mode']}).",
                error=None,
            )
        except SnapshotError as exc:
            snapshots._set_state(status="error", phase="error", summary=str(exc), error=str(exc))
        except Exception as exc:  # noqa: BLE001
            snapshots._set_state(status="error", phase="error", summary=str(exc), error=str(exc))
        finally:
            snapshots._op_lock.release()

    threading.Thread(target=worker, name="marvinos-snapshot-send", daemon=True).start()
    return {"status": "started", "id": snap_id, "operation": snapshots.current_operation()}


def iter_file(path: Path) -> Iterator[bytes]:
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            yield chunk
