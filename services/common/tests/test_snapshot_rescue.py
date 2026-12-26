"""Live-media snapshot rescue helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from marvinos_common import snapshot_firmware, snapshot_rescue, snapshots
from marvinos_common.snapshots import SnapshotError, SnapshotTarget


LSBLK_LUKS = [
    {
        "name": "sda",
        "path": "/dev/sda",
        "type": "disk",
        "fstype": None,
        "pkname": None,
        "children": [
            {
                "name": "sda1",
                "path": "/dev/sda1",
                "type": "part",
                "fstype": "vfat",
                "pkname": "sda",
            },
            {
                "name": "sda2",
                "path": "/dev/sda2",
                "type": "part",
                "fstype": "ext4",
                "pkname": "sda",
            },
            {
                "name": "sda3",
                "path": "/dev/sda3",
                "type": "part",
                "fstype": "crypto_LUKS",
                "pkname": "sda",
            },
        ],
    }
]


def test_discover_luks_candidate(monkeypatch):
    monkeypatch.setattr(snapshot_rescue, "_lsblk_tree", lambda: LSBLK_LUKS)
    monkeypatch.setattr(snapshots, "_lsblk_tree", lambda: LSBLK_LUKS)
    monkeypatch.setattr(snapshot_rescue, "_is_luks", lambda device: device == "/dev/sda3")
    monkeypatch.setattr(snapshot_rescue, "_mapper_for_luks", lambda device: "")
    monkeypatch.setattr(snapshot_rescue, "_findmnt", lambda target, key: "/dev/mapper/live" if key == "SOURCE" else "")
    monkeypatch.setattr(snapshot_rescue, "is_live_medium", lambda: True)
    found = snapshot_rescue.discover_candidates()
    devices = {item["device"] for item in found}
    assert "/dev/sda3" in devices
    luks = next(item for item in found if item["device"] == "/dev/sda3")
    assert luks["locked"] is True


def test_unlock_device_opens_mapper(monkeypatch, tmp_path):
    mapper = tmp_path / "marvinos-rescue-sda3"
    mapper.write_text("", encoding="utf-8")
    monkeypatch.setattr(snapshot_rescue, "_is_luks", lambda device: True)
    monkeypatch.setattr(snapshot_rescue, "_mapper_for_luks", lambda device: "")
    monkeypatch.setattr(snapshot_rescue, "_which", lambda name: f"/usr/bin/{name}")

    def fake_run(args, input=None, capture_output=True, timeout=60, check=False):
        class Proc:
            returncode = 0
            stdout = b""
            stderr = b""

        assert args[0] == "/usr/bin/cryptsetup"
        assert args[1:4] == ["luksOpen", "--key-file=-", "--keyfile-size=6"]
        assert input == b"secret"
        assert b"\n" not in input
        return Proc()

    monkeypatch.setattr(snapshot_rescue.subprocess, "run", fake_run)
    real_exists = Path.exists

    def fake_exists(self):
        if str(self).endswith("marvinos-rescue-sda3"):
            return True
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    opened = snapshot_rescue.unlock_device("/dev/sda3", "secret\n")
    assert opened.endswith("marvinos-rescue-sda3")
    assert snapshot_rescue.normalize_passphrase("secret\r\n") == "secret"
    assert snapshot_rescue.normalize_passphrase("sec ret") == "sec ret"


def test_rescue_boot_paths_refuse_live_boot():
    with pytest.raises(SnapshotError, match="live boot path"):
        snapshots._assert_rescue_boot_paths(Path("/boot"), Path("/boot/efi"))


def test_list_generations_uses_rescue_target(tmp_path, monkeypatch):
    store = tmp_path / "@marvinos-snapshots"
    gen = store / "20261220-160000"
    gen.mkdir(parents=True)
    (gen / "root").mkdir()
    boot = gen / "boot.tar.zst"
    esp = gen / "esp.tar.zst"
    boot.write_bytes(b"boot")
    esp.write_bytes(b"esp")
    boot_sha = snapshots._sha256_file(boot)
    esp_sha = snapshots._sha256_file(esp)
    (gen / "boot.tar.zst.sha256").write_text(boot_sha + "\n", encoding="utf-8")
    (gen / "esp.tar.zst.sha256").write_text(esp_sha + "\n", encoding="utf-8")
    snapshots._write_manifest(
        gen,
        {
            "id": gen.name,
            "home": False,
            "boot_sha256": boot_sha,
            "esp_sha256": esp_sha,
        },
    )
    target = SnapshotTarget(
        device="/dev/mapper/rescue",
        toplevel_mount=tmp_path,
        boot_path=tmp_path / "boot",
        esp_path=tmp_path / "efi",
        rescue=True,
    )
    monkeypatch.setattr(snapshots, "_ensure_toplevel", lambda: tmp_path)
    monkeypatch.setattr(snapshots, "capability", lambda: {"supported": False, "reason": "live overlay"})
    with snapshots.using_target(target):
        items = snapshots.list_generations()
    assert [row["id"] for row in items] == ["20261220-160000"]
    assert items[0]["checksum_ok"] is True


def test_restore_checksum_mismatch_aborts_before_swap(tmp_path, monkeypatch):
    gen = tmp_path / "@marvinos-snapshots" / "20261220-160000"
    gen.mkdir(parents=True)
    (gen / "root").mkdir()
    boot = gen / "boot.tar.zst"
    esp = gen / "esp.tar.zst"
    boot.write_bytes(b"boot")
    esp.write_bytes(b"esp")
    snapshots._write_manifest(
        gen,
        {
            "id": gen.name,
            "boot_sha256": "deadbeef",
            "esp_sha256": snapshots._sha256_file(esp),
        },
    )
    boot_dir = tmp_path / "boot"
    esp_dir = tmp_path / "efi"
    boot_dir.mkdir()
    esp_dir.mkdir()
    target = SnapshotTarget(
        device="/dev/mapper/rescue",
        toplevel_mount=tmp_path,
        boot_path=boot_dir,
        esp_path=esp_dir,
        rescue=True,
    )
    swapped = {"value": False}

    def boom(*_args, **_kwargs):
        swapped["value"] = True
        raise AssertionError("restore swapped subvolumes after checksum failure")

    monkeypatch.setattr(snapshots, "_ensure_toplevel", lambda: tmp_path)
    monkeypatch.setattr(snapshots, "_release_toplevel", lambda: None)
    monkeypatch.setattr(snapshots, "_extract_archive", boom)
    monkeypatch.setattr(snapshots, "_assert_rescue_boot_paths", lambda boot, esp: None)
    with snapshots.using_target(target):
        with pytest.raises(SnapshotError, match="Checksum mismatch"):
            snapshots.restore_snapshot("20261220-160000")
    assert swapped["value"] is False


def test_safety_snapshot_archives_rescue_boot_mounts(tmp_path, monkeypatch):
    boot_dir = tmp_path / "installed-boot"
    esp_dir = tmp_path / "installed-efi"
    boot_dir.mkdir()
    esp_dir.mkdir()
    (boot_dir / "grub.cfg").write_text("menuentry test\n", encoding="utf-8")
    archived: list[str] = []

    def fake_archive(src, dest, exclude=None):
        archived.append(str(src))
        dest.write_bytes(b"archive")
        digest = snapshots._sha256_file(dest)
        (dest.parent / f"{dest.name}.sha256").write_text(digest + "\n", encoding="utf-8")
        return digest

    target = SnapshotTarget(
        device="/dev/mapper/rescue",
        toplevel_mount=tmp_path,
        boot_path=boot_dir,
        esp_path=esp_dir,
        root_subvol="@",
        home_subvol="@home",
        rescue=True,
    )
    (tmp_path / "@").mkdir()
    (tmp_path / "@home").mkdir()
    monkeypatch.setattr(snapshots, "_ensure_toplevel", lambda: tmp_path)
    monkeypatch.setattr(snapshots, "_release_toplevel", lambda: None)
    monkeypatch.setattr(snapshots, "_archive_tree", fake_archive)
    monkeypatch.setattr(snapshots, "_snapshot_subvol", lambda src, dest: dest.mkdir())
    monkeypatch.setattr(snapshots, "prune_locked", lambda cfg, keep_newest=True: {"deleted": []})
    monkeypatch.setattr(snapshots, "space_status", lambda cfg=None: {"cap_bytes": 0, "used_bytes": 0})
    monkeypatch.setattr(snapshots, "_estimate_archive_bytes", lambda: 0)
    monkeypatch.setattr(snapshots, "load_config", lambda: snapshots.default_config())
    monkeypatch.setattr(snapshots, "_assert_rescue_boot_paths", lambda boot, esp: None)

    def fake_firmware(gen_dir, device, boot_path):
        bundle = gen_dir / "firmware"
        bundle.mkdir()
        (bundle / "SHA256SUMS").write_text("firmware\n", encoding="utf-8")
        return {
            "firmware_sha256": "firmware",
            "raw_image": {"saved": False, "reason": "off-disk only"},
        }

    monkeypatch.setattr(snapshot_firmware, "capture_firmware_bundle", fake_firmware)
    with snapshots.using_target(target):
        snapshots._create_snapshot_locked(comment="safety", kind="safety")
    assert str(boot_dir) in archived
    assert str(esp_dir) in archived
    assert "/boot" not in archived
