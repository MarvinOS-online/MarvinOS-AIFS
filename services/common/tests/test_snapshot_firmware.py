"""Boot-structure capture saved with each snapshot generation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from marvinos_common import snapshot_firmware, snapshots
from marvinos_common.snapshots import SnapshotError


def _disk(tmp_path: Path, size: int = 4 * 1024 * 1024) -> Path:
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"A" * 1024 * 1024 + b"B" * (size - 2 * 1024 * 1024) + b"C" * 1024 * 1024)
    return disk


def test_capture_and_restore_boot_sectors(tmp_path, monkeypatch):
    disk = _disk(tmp_path)
    boot = tmp_path / "boot"
    boot.mkdir()
    gen = tmp_path / "gen"
    gen.mkdir()
    header = tmp_path / "unused"

    monkeypatch.setattr(snapshot_firmware, "system_disk_for", lambda device: str(disk))
    monkeypatch.setattr(snapshot_firmware, "luks_partition_for", lambda device, disk_path: str(disk))
    monkeypatch.setattr(snapshot_firmware, "_partition_rows", lambda disk_path: [])
    monkeypatch.setattr(
        snapshot_firmware,
        "_sfdisk_dump",
        lambda disk_path: "label: gpt\n/dev/disk1 : start=2048, size=2048, type=L\n",
    )

    def fake_header(partition, dest):
        dest.write_bytes(b"LUKS-HEADER")
        return "luks-uuid"

    monkeypatch.setattr(snapshot_firmware, "_luks_header_backup", fake_header)
    monkeypatch.setattr(
        snapshot_firmware,
        "capture_nvram",
        lambda dest: {"firmware": "bios", "variables": []},
    )
    # capture_nvram normally writes nvram.json; the stub must do the same.
    def fake_nvram(dest: Path):
        payload = {"firmware": "bios", "variables": []}
        (dest / "nvram.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
        return payload

    monkeypatch.setattr(snapshot_firmware, "capture_nvram", fake_nvram)

    saved = snapshot_firmware.capture_firmware_bundle(gen, device=str(disk), boot_path=boot)
    assert saved["firmware"] is True
    assert saved["raw_image"]["saved"] is False
    bundle = gen / "firmware"
    assert (bundle / "gpt-head.bin").read_bytes()[:1] == b"A"
    assert (bundle / "gpt-tail.bin").read_bytes()[:1] == b"C"
    assert (boot / "marvinos-firmware" / "latest" / "luks-header.bin").read_bytes() == b"LUKS-HEADER"
    ok, detail = snapshot_firmware.firmware_complete(
        gen,
        {"firmware": True, "firmware_sha256": saved["firmware_sha256"]},
    )
    assert ok is True, detail

    disk.write_bytes(b"Z" * disk.stat().st_size)
    snapshot_firmware.restore_gpt_sectors(str(disk), bundle)
    restored = disk.read_bytes()
    assert restored[:1] == b"A"
    assert restored[-1:] == b"C"
    assert header.exists() is False


def test_restore_refuses_different_disk_size(tmp_path):
    disk = _disk(tmp_path)
    bundle = tmp_path / "firmware"
    bundle.mkdir()
    (bundle / "disk-identity.json").write_text(
        json.dumps({"size_bytes": disk.stat().st_size + 512}) + "\n",
        encoding="utf-8",
    )
    (bundle / "gpt-head.bin").write_bytes(b"A" * (1024 * 1024))
    (bundle / "gpt-tail.bin").write_bytes(b"C" * (1024 * 1024))
    with pytest.raises(SnapshotError, match="disk size"):
        snapshot_firmware.restore_gpt_sectors(str(disk), bundle)


def test_old_generation_without_firmware_still_valid(tmp_path):
    gen = tmp_path / "20261220-150000"
    gen.mkdir()
    (gen / "root").mkdir()
    boot = gen / "boot.tar.zst"
    esp = gen / "esp.tar.zst"
    boot.write_bytes(b"boot-bytes")
    esp.write_bytes(b"esp-bytes")
    boot_sha = snapshots._sha256_file(boot)
    esp_sha = snapshots._sha256_file(esp)
    (gen / "boot.tar.zst.sha256").write_text(boot_sha + "\n", encoding="utf-8")
    (gen / "esp.tar.zst.sha256").write_text(esp_sha + "\n", encoding="utf-8")
    ok, detail = snapshots._generation_ok(
        {"id": gen.name, "boot_sha256": boot_sha, "esp_sha256": esp_sha},
        gen,
    )
    assert ok is True, detail


def test_new_generation_requires_firmware_checksum(tmp_path, monkeypatch):
    disk = _disk(tmp_path)
    boot = tmp_path / "boot"
    boot.mkdir()
    gen = tmp_path / "gen"
    gen.mkdir()
    (gen / "root").mkdir()
    boot_archive = gen / "boot.tar.zst"
    esp_archive = gen / "esp.tar.zst"
    boot_archive.write_bytes(b"boot")
    esp_archive.write_bytes(b"esp")
    boot_sha = snapshots._sha256_file(boot_archive)
    esp_sha = snapshots._sha256_file(esp_archive)
    (gen / "boot.tar.zst.sha256").write_text(boot_sha + "\n", encoding="utf-8")
    (gen / "esp.tar.zst.sha256").write_text(esp_sha + "\n", encoding="utf-8")

    monkeypatch.setattr(snapshot_firmware, "system_disk_for", lambda device: str(disk))
    monkeypatch.setattr(snapshot_firmware, "luks_partition_for", lambda device, disk_path: str(disk))
    monkeypatch.setattr(snapshot_firmware, "_partition_rows", lambda disk_path: [])
    monkeypatch.setattr(snapshot_firmware, "_sfdisk_dump", lambda disk_path: "label: gpt\n")
    monkeypatch.setattr(
        snapshot_firmware,
        "_luks_header_backup",
        lambda partition, dest: dest.write_bytes(b"hdr") or "uuid",
    )

    def fake_nvram(dest: Path):
        (dest / "nvram.json").write_text('{"firmware":"bios","variables":[]}\n', encoding="utf-8")
        return {"firmware": "bios", "variables": []}

    monkeypatch.setattr(snapshot_firmware, "capture_nvram", fake_nvram)
    saved = snapshot_firmware.capture_firmware_bundle(gen, device=str(disk), boot_path=boot)
    manifest = {
        "boot_sha256": boot_sha,
        "esp_sha256": esp_sha,
        "firmware": True,
        "firmware_sha256": saved["firmware_sha256"],
    }
    ok, detail = snapshots._generation_ok(manifest, gen)
    assert ok is True, detail
    (gen / "firmware" / "gpt-head.bin").write_bytes(b"tampered")
    ok, detail = snapshots._generation_ok(manifest, gen)
    assert ok is False
    assert "firmware/gpt-head.bin" in detail


def test_rescue_scan_finds_boot_firmware_after_esp(tmp_path, monkeypatch):
    disk = tmp_path / "disk.img"
    disk.write_bytes(b"\0" * 4096)
    boot_offset = 513 * 1024 * 1024  # 1 MiB alignment + 512 MiB ESP
    mountpoint = tmp_path / "mnt"
    copied = tmp_path / "copied"
    seen: list[int] = []

    monkeypatch.setattr(snapshot_firmware, "_partition_rows", lambda disk_path: [])
    monkeypatch.setattr(snapshot_firmware, "disk_size_bytes", lambda path: 2 * 1024 * 1024 * 1024)
    monkeypatch.setattr(
        snapshot_firmware,
        "_ext4_magic_at",
        lambda path, offset: offset == boot_offset,
    )

    def fake_mount(disk_path, offset, dest):
        seen.append(offset)
        latest = dest / "marvinos-firmware" / "latest"
        latest.mkdir(parents=True)
        (latest / "disk-identity.json").write_text("{}\n", encoding="utf-8")
        return "loop-test"

    monkeypatch.setattr(snapshot_firmware, "_mount_offset_readonly", fake_mount)
    monkeypatch.setattr(snapshot_firmware, "_umount_loop", lambda mount, loop: None)

    found = snapshot_firmware.find_boot_firmware_bundle(
        str(disk),
        mountpoint=mountpoint,
        copied=copied,
    )
    assert found == copied
    assert seen == [boot_offset]
    assert (copied / "disk-identity.json").is_file()
