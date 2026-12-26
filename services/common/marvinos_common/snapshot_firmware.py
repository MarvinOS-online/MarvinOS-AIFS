"""Save and restore the disk and firmware state a snapshot needs to boot."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from marvinos_common.snapshots import (
    SnapshotError,
    _parent_disk_path,
    _run,
    _sha256_file,
    _walk_lsblk,
    _lsblk_tree,
)

FIRMWARE_DIR = "firmware"
BOOT_FIRMWARE_REL = Path("marvinos-firmware") / "latest"
SECTOR_BYTES = 1024 * 1024
EFI_GLOBAL = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
BIOS_BOOT_GUID = "21686148-6449-6e6f-744e-656564454649"
RAW_IMAGE_REASON = (
    "A raw disk image is saved only when the destination is off this disk."
)
REQUIRED_FIRMWARE_FILES = (
    "disk-identity.json",
    "gpt-head.bin",
    "gpt-tail.bin",
    "partitions.sfdisk",
    "nvram.json",
    "luks-header.bin",
    "SHA256SUMS",
)


def tool_path(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/usr/sbin", "/sbin", "/usr/bin", "/bin"):
        candidate = Path(prefix) / name
        if candidate.exists():
            return str(candidate)
    return None


def firmware_dir(gen_dir: Path) -> Path:
    return gen_dir / FIRMWARE_DIR


def raw_image_record() -> dict[str, Any]:
    return {"saved": False, "reason": RAW_IMAGE_REASON}


def _read_exact(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(size)
    if len(data) != size:
        raise SnapshotError(f"Could not read {size} bytes at offset {offset} from {path}.")
    return data


def _write_exact(path: Path, offset: int, data: bytes) -> None:
    with path.open("r+b") as handle:
        handle.seek(offset)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def disk_size_bytes(disk: Path) -> int:
    blockdev = tool_path("blockdev")
    if blockdev and str(disk).startswith("/dev/"):
        proc = _run([blockdev, "--getsize64", str(disk)], timeout=10, check=False)
        if proc.returncode == 0 and (proc.stdout or "").strip().isdigit():
            return int(proc.stdout.strip())
    return disk.stat().st_size


def _lsblk_rows() -> list[dict[str, Any]]:
    lsblk = tool_path("lsblk")
    if not lsblk:
        return list(_walk_lsblk(_lsblk_tree()))
    proc = _run(
        [
            lsblk,
            "-J",
            "-b",
            "-o",
            "NAME,PATH,TYPE,FSTYPE,PKNAME,MOUNTPOINT,UUID,PARTUUID,PARTTYPE,START,SIZE",
        ],
        timeout=20,
        check=False,
    )
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return []
    rows = data.get("blockdevices") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return list(_walk_lsblk(rows))


def system_disk_for(device: str) -> str:
    disk = _parent_disk_path(device)
    if disk:
        return disk
    if device.startswith("/dev/") and Path(device).exists():
        return device
    raise SnapshotError("Could not find the system disk for this snapshot.")


def luks_partition_for(device: str, disk: str) -> str:
    rows = _lsblk_rows()
    by_path = {str(row.get("path") or ""): row for row in rows}
    current = by_path.get(device)
    seen: set[str] = set()
    while current:
        path = str(current.get("path") or "")
        if path in seen:
            break
        seen.add(path)
        fstype = str(current.get("fstype") or "").lower()
        if fstype == "crypto_luks":
            return path
        parent_name = str(current.get("pkname") or "")
        if not parent_name:
            break
        current = next((row for row in rows if str(row.get("name") or "") == parent_name), None)
    for row in rows:
        path = str(row.get("path") or "")
        if str(row.get("fstype") or "").lower() == "crypto_luks" and _parent_disk_path(path) == disk:
            return path
    raise SnapshotError("Could not find the LUKS partition for this snapshot.")


def _partition_rows(disk: str) -> list[dict[str, Any]]:
    rows = []
    for row in _lsblk_rows():
        path = str(row.get("path") or "")
        if str(row.get("type") or "") != "part":
            continue
        if _parent_disk_path(path) != disk and str(row.get("pkname") or "") != Path(disk).name:
            continue
        rows.append(
            {
                "path": path,
                "fstype": row.get("fstype"),
                "partuuid": row.get("partuuid"),
                "parttype": row.get("parttype"),
                "uuid": row.get("uuid"),
                "start": row.get("start"),
                "size": row.get("size"),
            }
        )
    return rows


def _sfdisk_dump(disk: str) -> str:
    sfdisk = tool_path("sfdisk")
    if not sfdisk:
        raise SnapshotError("sfdisk is required to save the partition table.")
    proc = _run([sfdisk, "-d", disk], timeout=20, check=False)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        err = (proc.stderr or proc.stdout or "sfdisk failed").strip()
        raise SnapshotError(f"Could not save the partition table: {err}")
    return proc.stdout


def _luks_header_backup(partition: str, dest: Path) -> str:
    cryptsetup = tool_path("cryptsetup")
    if not cryptsetup:
        raise SnapshotError("cryptsetup is required to save the LUKS header.")
    if dest.exists():
        dest.unlink()
    proc = _run(
        [cryptsetup, "luksHeaderBackup", partition, "--header-backup-file", str(dest)],
        timeout=60,
        check=False,
    )
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size <= 0:
        err = (proc.stderr or proc.stdout or "LUKS header backup failed").strip()
        raise SnapshotError(f"Could not save the LUKS header: {err}")
    os.chmod(dest, 0o600)
    uuid_proc = _run([cryptsetup, "luksUUID", partition], timeout=10, check=False)
    return (uuid_proc.stdout or "").strip()


def _efi_present() -> bool:
    return Path("/sys/firmware/efi").is_dir()


def _efivar_path(name: str) -> Path:
    return Path("/sys/firmware/efi/efivars") / f"{name}-{EFI_GLOBAL}"


def _boot_variable_names() -> list[str]:
    names = ["BootOrder", "BootCurrent", "BootNext", "Timeout"]
    order = _efivar_path("BootOrder")
    if order.is_file():
        raw = order.read_bytes()
        payload = raw[4:] if len(raw) >= 4 else b""
        for index in range(0, len(payload) - 1, 2):
            number = int.from_bytes(payload[index : index + 2], "little")
            names.append(f"Boot{number:04X}")
    efivar_root = Path("/sys/firmware/efi/efivars")
    if efivar_root.is_dir():
        for path in sorted(efivar_root.glob(f"Boot[0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f][0-9A-Fa-f]-{EFI_GLOBAL}")):
            short = path.name.split("-", 1)[0]
            if short not in names:
                names.append(short)
    return names


def capture_nvram(dest: Path) -> dict[str, Any]:
    dest.mkdir(parents=True, exist_ok=True)
    if not _efi_present():
        payload = {"firmware": "bios", "variables": []}
        (dest / "nvram.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return payload
    efivar_root = Path("/sys/firmware/efi/efivars")
    if not efivar_root.is_dir():
        raise SnapshotError("EFI firmware variables are not available to save.")
    saved: list[str] = []
    var_dir = dest / "nvram"
    var_dir.mkdir(parents=True, exist_ok=True)
    for name in _boot_variable_names():
        source = _efivar_path(name)
        if not source.is_file():
            continue
        target = var_dir / f"{name}.bin"
        target.write_bytes(source.read_bytes())
        os.chmod(target, 0o600)
        saved.append(name)
    if "BootOrder" not in saved:
        raise SnapshotError("EFI BootOrder was not saved.")
    dump = ""
    efibootmgr = tool_path("efibootmgr")
    if efibootmgr:
        proc = _run([efibootmgr, "-v"], timeout=20, check=False)
        dump = proc.stdout or ""
        (var_dir / "efibootmgr.txt").write_text(dump, encoding="utf-8")
    payload = {"firmware": "uefi", "variables": saved, "efibootmgr": bool(dump)}
    (dest / "nvram.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def _write_sums(bundle: Path) -> str:
    lines: list[str] = []
    for path in sorted(bundle.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS":
            continue
        rel = path.relative_to(bundle).as_posix()
        lines.append(f"{_sha256_file(path)}  {rel}")
    sums = bundle / "SHA256SUMS"
    sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return _sha256_file(sums)


def capture_firmware_bundle(gen_dir: Path, *, device: str, boot_path: Path) -> dict[str, Any]:
    """Save GPT, boot sectors, NVRAM, disk identity, and the LUKS header."""
    disk = system_disk_for(device)
    disk_path = Path(disk)
    size = disk_size_bytes(disk_path)
    if size < SECTOR_BYTES * 2:
        raise SnapshotError(f"System disk {disk} is too small to save its boot sectors.")
    bundle = firmware_dir(gen_dir)
    if bundle.exists():
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)
    head = _read_exact(disk_path, 0, SECTOR_BYTES)
    tail = _read_exact(disk_path, size - SECTOR_BYTES, SECTOR_BYTES)
    (bundle / "gpt-head.bin").write_bytes(head)
    (bundle / "gpt-tail.bin").write_bytes(tail)
    dump = _sfdisk_dump(disk)
    (bundle / "partitions.sfdisk").write_text(dump, encoding="utf-8")
    luks_part = luks_partition_for(device, disk)
    luks_uuid = _luks_header_backup(luks_part, bundle / "luks-header.bin")
    nvram = capture_nvram(bundle)
    bios_saved = False
    for part in _partition_rows(disk):
        parttype = str(part.get("parttype") or "").lower()
        if parttype != BIOS_BOOT_GUID:
            continue
        part_path = Path(str(part.get("path") or ""))
        part_size = int(part.get("size") or 0)
        if not part_path.exists() or part_size <= 0:
            continue
        (bundle / "bios-boot.bin").write_bytes(_read_exact(part_path, 0, part_size))
        bios_saved = True
        break
    identity = {
        "disk": disk,
        "size_bytes": size,
        "luks_partition": luks_part,
        "luks_uuid": luks_uuid,
        "firmware": nvram.get("firmware"),
        "bios_boot_saved": bios_saved,
        "partitions": _partition_rows(disk),
        "gpt_head_sha256": _sha256_file(bundle / "gpt-head.bin"),
        "gpt_tail_sha256": _sha256_file(bundle / "gpt-tail.bin"),
    }
    (bundle / "disk-identity.json").write_text(json.dumps(identity, indent=2) + "\n", encoding="utf-8")
    firmware_sha = _write_sums(bundle)
    publish_boot_firmware(bundle, boot_path)
    return {
        "firmware": True,
        "firmware_sha256": firmware_sha,
        "disk": disk,
        "disk_size_bytes": size,
        "luks_uuid": luks_uuid,
        "nvram_firmware": nvram.get("firmware"),
        "raw_image": raw_image_record(),
    }


def publish_boot_firmware(bundle: Path, boot_path: Path) -> None:
    """Keep the newest boot-structure bundle on unencrypted /boot for rescue."""
    if not boot_path.is_dir():
        raise SnapshotError(f"Cannot publish boot structures; {boot_path} is not mounted.")
    latest = boot_path / BOOT_FIRMWARE_REL
    staging = latest.parent / "latest.new"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(bundle, staging)
    if latest.exists():
        shutil.rmtree(latest)
    staging.rename(latest)


def firmware_complete(gen_dir: Path, manifest: dict[str, Any], *, verify_bytes: bool = True) -> tuple[bool, str]:
    if not manifest.get("firmware"):
        return True, "ok"
    bundle = firmware_dir(gen_dir)
    for name in REQUIRED_FIRMWARE_FILES:
        if not (bundle / name).is_file():
            return False, f"Missing firmware/{name}"
    if not verify_bytes:
        expected = str(manifest.get("firmware_sha256") or "")
        actual = _sha256_file(bundle / "SHA256SUMS")
        if expected and actual != expected:
            return False, "Checksum mismatch for firmware/SHA256SUMS"
        return True, "ok"
    for line in (bundle / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, rel = line.partition("  ")
        path = bundle / rel
        if not path.is_file():
            return False, f"Missing firmware/{rel}"
        if _sha256_file(path) != digest:
            return False, f"Checksum mismatch for firmware/{rel}"
    expected = str(manifest.get("firmware_sha256") or "")
    if expected and _sha256_file(bundle / "SHA256SUMS") != expected:
        return False, "Checksum mismatch for firmware/SHA256SUMS"
    return True, "ok"


def load_identity(bundle: Path) -> dict[str, Any]:
    path = bundle / "disk-identity.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SnapshotError(f"Saved disk identity is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise SnapshotError("Saved disk identity is unreadable.")
    return data


def compare_live_structures(gen_dir: Path, *, device: str) -> dict[str, Any]:
    bundle = firmware_dir(gen_dir)
    if not (bundle / "disk-identity.json").is_file():
        return {"saved": False, "gpt_matches": None, "nvram_matches": None}
    identity = load_identity(bundle)
    disk = system_disk_for(device)
    size = disk_size_bytes(Path(disk))
    head = _read_exact(Path(disk), 0, SECTOR_BYTES)
    tail = _read_exact(Path(disk), size - SECTOR_BYTES, SECTOR_BYTES) if size >= SECTOR_BYTES * 2 else b""
    gpt_matches = (
        size == int(identity.get("size_bytes") or 0)
        and hashlib_sha(head) == identity.get("gpt_head_sha256")
        and hashlib_sha(tail) == identity.get("gpt_tail_sha256")
    )
    nvram_matches = _nvram_matches(bundle)
    return {
        "saved": True,
        "gpt_matches": gpt_matches,
        "nvram_matches": nvram_matches,
        "disk": disk,
    }


def hashlib_sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _nvram_matches(bundle: Path) -> bool | None:
    meta_path = bundle / "nvram.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(meta, dict) or meta.get("firmware") != "uefi":
        return None
    if not _efi_present():
        return False
    for name in meta.get("variables") or []:
        saved = bundle / "nvram" / f"{name}.bin"
        live = _efivar_path(str(name))
        if not saved.is_file() or not live.is_file() or saved.read_bytes() != live.read_bytes():
            return False
    return True


def restore_gpt_sectors(disk: str, bundle: Path) -> None:
    identity = load_identity(bundle)
    disk_path = Path(disk)
    size = disk_size_bytes(disk_path)
    expected = int(identity.get("size_bytes") or 0)
    if size != expected:
        raise SnapshotError(
            f"Refusing to restore the partition table: disk size {size} does not match saved size {expected}."
        )
    head = (bundle / "gpt-head.bin").read_bytes()
    tail = (bundle / "gpt-tail.bin").read_bytes()
    if len(head) != SECTOR_BYTES or len(tail) != SECTOR_BYTES:
        raise SnapshotError("Saved boot sectors are incomplete.")
    _write_exact(disk_path, 0, head)
    _write_exact(disk_path, size - SECTOR_BYTES, tail)
    bios = bundle / "bios-boot.bin"
    if bios.is_file():
        for part in identity.get("partitions") or []:
            if str(part.get("parttype") or "").lower() != BIOS_BOOT_GUID:
                continue
            start = int(part.get("start") or 0)
            # lsblk START is in 512-byte sectors when -b is not applied to START.
            # Identity saved START from lsblk -b, so START is already bytes.
            if start <= 0:
                break
            _write_exact(disk_path, start, bios.read_bytes())
            break
    partprobe = tool_path("partprobe")
    if partprobe and disk.startswith("/dev/"):
        _run([partprobe, disk], timeout=20, check=False)


def restore_luks_header(partition: str, bundle: Path) -> None:
    header = bundle / "luks-header.bin"
    if not header.is_file():
        raise SnapshotError("Saved LUKS header is missing.")
    cryptsetup = tool_path("cryptsetup")
    if not cryptsetup:
        raise SnapshotError("cryptsetup is required to restore the LUKS header.")
    proc = _run(
        [cryptsetup, "luksHeaderRestore", partition, "--header-backup-file", str(header), "--batch-mode"],
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "LUKS header restore failed").strip()
        raise SnapshotError(f"Could not restore the LUKS header: {err}")


def restore_nvram(bundle: Path) -> str:
    meta_path = bundle / "nvram.json"
    if not meta_path.is_file():
        return "missing"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict) or meta.get("firmware") != "uefi":
        return "not-uefi"
    if not _efi_present():
        return "firmware-unavailable"
    restored = 0
    for name in meta.get("variables") or []:
        saved = bundle / "nvram" / f"{name}.bin"
        live = _efivar_path(str(name))
        if not saved.is_file():
            continue
        if live.is_file() and live.read_bytes() == saved.read_bytes():
            restored += 1
            continue
        try:
            if live.exists():
                subprocess.run(["chattr", "-i", str(live)], check=False, capture_output=True)
            live.write_bytes(saved.read_bytes())
            restored += 1
        except OSError:
            continue
    if restored:
        return f"restored-{restored}"
    return "unchanged"


def boot_firmware_bundle(boot_path: Path) -> Path | None:
    latest = boot_path / BOOT_FIRMWARE_REL
    if (latest / "disk-identity.json").is_file():
        return latest
    return None


def gpt_looks_readable(disk: str) -> bool:
    sfdisk = tool_path("sfdisk")
    if not sfdisk:
        return False
    proc = _run([sfdisk, "-d", disk], timeout=20, check=False)
    text = proc.stdout or ""
    return proc.returncode == 0 and "start=" in text


def luks_header_readable(partition: str) -> bool:
    cryptsetup = tool_path("cryptsetup")
    if not cryptsetup:
        return False
    proc = _run([cryptsetup, "isLuks", partition], timeout=10, check=False)
    return proc.returncode == 0


def _ext4_magic_at(disk: Path, offset: int) -> bool:
    try:
        magic = _read_exact(disk, offset + 1080, 2)
    except SnapshotError:
        return False
    return magic == b"\x53\xef"


def _luks_magic_at(disk: Path, offset: int) -> bool:
    try:
        magic = _read_exact(disk, offset, 6)
    except SnapshotError:
        return False
    return magic == b"LUKS\xba\xbe"


def _mount_offset_readonly(disk: str, offset: int, mountpoint: Path) -> str | None:
    losetup = tool_path("losetup")
    mount = tool_path("mount")
    if not losetup or not mount:
        return None
    proc = _run([losetup, "-r", "-o", str(offset), "-f", "--show", disk], timeout=20, check=False)
    loop = (proc.stdout or "").strip()
    if proc.returncode != 0 or not loop:
        return None
    mountpoint.mkdir(parents=True, exist_ok=True)
    mounted = _run([mount, "-t", "ext4", "-o", "ro", loop, str(mountpoint)], timeout=20, check=False)
    if mounted.returncode != 0:
        _run([losetup, "-d", loop], timeout=10, check=False)
        return None
    return loop


def _umount_loop(mountpoint: Path, loop: str | None) -> None:
    umount = tool_path("umount")
    losetup = tool_path("losetup")
    if umount:
        _run([umount, str(mountpoint)], timeout=20, check=False)
    if loop and losetup:
        _run([losetup, "-d", loop], timeout=10, check=False)


def find_boot_firmware_bundle(
    disk: str,
    *,
    mountpoint: Path | None = None,
    copied: Path | None = None,
) -> Path | None:
    """Find the rescue firmware bundle on the unencrypted /boot filesystem."""
    mountpoint = mountpoint or Path("/run/marvinos/rescue/firmware-boot")
    copied = copied or Path("/run/marvinos/rescue/firmware-latest")
    for row in _partition_rows(disk):
        if str(row.get("fstype") or "").lower() not in {"ext4", "ext3"}:
            continue
        part = str(row.get("path") or "")
        if not part:
            continue
        mountpoint.mkdir(parents=True, exist_ok=True)
        mount = tool_path("mount")
        if not mount:
            return None
        proc = _run([mount, "-t", "ext4", "-o", "ro", part, str(mountpoint)], timeout=20, check=False)
        if proc.returncode != 0:
            continue
        try:
            found = boot_firmware_bundle(mountpoint)
            if found is not None:
                if copied.exists():
                    shutil.rmtree(copied)
                shutil.copytree(found, copied)
                return copied
        finally:
            _umount_loop(mountpoint, None)
    disk_path = Path(disk)
    size = disk_size_bytes(disk_path)
    # MarvinOS puts a 512 MiB ESP first, so /boot starts past the first 512 MiB.
    # A damaged GPT leaves no partition nodes, so scan the whole disk.
    offset = SECTOR_BYTES
    while offset + 2048 < size:
        if _ext4_magic_at(disk_path, offset):
            loop = _mount_offset_readonly(disk, offset, mountpoint)
            if loop:
                try:
                    found = boot_firmware_bundle(mountpoint)
                    if found is not None:
                        if copied.exists():
                            shutil.rmtree(copied)
                        shutil.copytree(found, copied)
                        return copied
                finally:
                    _umount_loop(mountpoint, loop)
        offset += SECTOR_BYTES
    return None


def _saved_luks_part(bundle: Path) -> dict[str, Any] | None:
    identity = load_identity(bundle)
    saved = str(identity.get("luks_partition") or "")
    for part in identity.get("partitions") or []:
        if not isinstance(part, dict):
            continue
        if str(part.get("path") or "") == saved or str(part.get("fstype") or "").lower() == "crypto_luks":
            return part
    return None


def _luks_partition_offset(disk: str, bundle: Path) -> tuple[str, int] | None:
    saved = _saved_luks_part(bundle) or {}
    saved_uuid = str(saved.get("partuuid") or "")
    saved_start = int(saved.get("start") or 0)
    for row in _partition_rows(disk):
        partuuid = str(row.get("partuuid") or "")
        fstype = str(row.get("fstype") or "").lower()
        if saved_uuid and partuuid == saved_uuid:
            return str(row.get("path") or ""), int(row.get("start") or 0)
        if fstype == "crypto_luks":
            return str(row.get("path") or ""), int(row.get("start") or 0)
    if saved_start > 0:
        return "", saved_start
    return None


def repair_disk_for_rescue(disk: str) -> list[str]:
    """Restore GPT and an unreadable LUKS header from the /boot firmware bundle."""
    notes: list[str] = []
    bundle = find_boot_firmware_bundle(disk)
    if bundle is None:
        return notes
    identity = load_identity(bundle)
    if int(identity.get("size_bytes") or 0) != disk_size_bytes(Path(disk)):
        notes.append(f"Saved boot structures do not match disk size for {disk}.")
        return notes
    if not gpt_looks_readable(disk):
        restore_gpt_sectors(disk, bundle)
        notes.append(f"Restored partition table on {disk}.")
    located = _luks_partition_offset(disk, bundle)
    if located is None:
        return notes
    partition, start = located
    if partition and luks_header_readable(partition):
        return notes
    if not partition and start > 0 and _luks_magic_at(Path(disk), start):
        return notes
    if not partition:
        notes.append("LUKS partition device is still missing after partition-table repair.")
        return notes
    restore_luks_header(partition, bundle)
    notes.append(f"Restored LUKS header on {partition}.")
    return notes


def repair_disks_for_rescue() -> list[str]:
    notes: list[str] = []
    for row in _lsblk_rows():
        if str(row.get("type") or "") != "disk":
            continue
        disk = str(row.get("path") or "")
        if not disk or Path(disk).name.startswith(("loop", "ram", "zram", "sr")):
            continue
        try:
            notes.extend(repair_disk_for_rescue(disk))
        except SnapshotError as exc:
            notes.append(str(exc))
    return notes
