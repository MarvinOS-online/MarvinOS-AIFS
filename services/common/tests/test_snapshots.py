"""Local btrfs snapshot engine helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from marvinos_common import snapshots
from marvinos_common.snapshots import (
    SnapshotError,
    calendar_spec,
    capability,
    normalize_config,
    prune_locked,
)


def test_normalize_config_defaults_and_clamps():
    cfg = normalize_config({})
    assert cfg["schedule_enabled"] is False
    assert cfg["schedule"] == "daily"
    assert cfg["keep"] == 14
    assert cfg["keep_received"] == 14
    assert cfg["space_cap_percent"] == 25
    assert cfg["send_peer_id"] == ""
    assert cfg["send_mode"] == "auto"
    clamped = normalize_config(
        {
            "schedule": "yearly",
            "hour": 99,
            "keep": 0,
            "keep_received": 0,
            "space_cap_percent": 0,
            "schedule_enabled": 1,
            "send_mode": "delta",
            "send_peer_id": "  peer-1  ",
        }
    )
    assert clamped["schedule"] == "daily"
    assert clamped["hour"] == 23
    assert clamped["keep"] == 1
    assert clamped["keep_received"] == 1
    assert clamped["space_cap_percent"] == 1
    assert clamped["send_mode"] == "auto"
    assert clamped["send_peer_id"] == "peer-1"
    assert clamped["schedule_enabled"] is True


def test_calendar_spec_hourly_daily_weekly():
    assert calendar_spec({"schedule": "hourly", "hour": 3}) == "hourly"
    assert calendar_spec({"schedule": "daily", "hour": 4}) == "*-*-* 04:00:00"
    assert calendar_spec({"schedule": "weekly", "hour": 5}) == "Sun *-*-* 05:00:00"


def test_capability_requires_btrfs_and_tools(monkeypatch):
    monkeypatch.setattr(snapshots, "_findmnt", lambda target, key: "ext4" if key == "FSTYPE" else "/dev/sda1")
    monkeypatch.setattr(snapshots, "_which", lambda name: f"/usr/bin/{name}")
    cap = capability()
    assert cap["supported"] is False
    assert "not btrfs" in cap["reason"]

    monkeypatch.setattr(
        snapshots,
        "_findmnt",
        lambda target, key: {
            ("/", "FSTYPE"): "btrfs",
            ("/", "SOURCE"): "/dev/mapper/luks-root[/@]",
            ("/home", "TARGET"): "/home",
            ("/home", "FSTYPE"): "btrfs",
            ("/home", "SOURCE"): "/dev/mapper/luks-root[/@home]",
        }.get((target, key), ""),
    )
    cap = capability()
    assert cap["supported"] is True
    assert cap["root_subvol"] == "@"
    assert cap["home_subvol"] == "@home"
    assert cap["root_device"] == "/dev/mapper/luks-root"


def test_generation_pairing_and_checksum(tmp_path, monkeypatch):
    gen = tmp_path / "20261220-150000"
    gen.mkdir()
    (gen / "root").mkdir()
    (gen / "home").mkdir()
    boot = gen / "boot.tar.zst"
    esp = gen / "esp.tar.zst"
    boot.write_bytes(b"boot-bytes")
    esp.write_bytes(b"esp-bytes")
    boot_sha = snapshots._sha256_file(boot)
    esp_sha = snapshots._sha256_file(esp)
    (gen / "boot.tar.zst.sha256").write_text(boot_sha + "\n", encoding="utf-8")
    (gen / "esp.tar.zst.sha256").write_text(esp_sha + "\n", encoding="utf-8")
    manifest = {
        "id": gen.name,
        "home": True,
        "boot_sha256": boot_sha,
        "esp_sha256": esp_sha,
    }
    ok, detail = snapshots._generation_ok(manifest, gen)
    assert ok is True
    assert detail == "ok"
    boot.write_bytes(b"tampered")
    ok, detail = snapshots._generation_ok(manifest, gen)
    assert ok is False
    assert "Checksum mismatch" in detail


def test_prune_keeps_newest_when_over_retention(monkeypatch):
    gens = [
        {"id": "20261220-150003"},
        {"id": "20261220-150002"},
        {"id": "20261220-150001"},
    ]
    wiped: list[str] = []

    monkeypatch.setattr(snapshots, "list_generations", lambda: list(gens))
    monkeypatch.setattr(snapshots, "_store_path", lambda: Path("/tmp/marvinos-snap-test"))
    monkeypatch.setattr(
        snapshots,
        "_wipe_generation",
        lambda path: wiped.append(path.name) or gens.pop(),
    )
    monkeypatch.setattr(
        snapshots,
        "space_status",
        lambda cfg=None: {"cap_bytes": 1000, "used_bytes": 10, "over_cap": False},
    )
    result = prune_locked({"keep": 2, "space_cap_percent": 25})
    assert wiped == ["20261220-150001"]
    assert result["deleted"] == ["20261220-150001"]


def test_prune_counts_local_and_received_separately(monkeypatch):
    gens = [
        {"id": "local-new", "kind": "manual"},
        {"id": "recv-new", "kind": "received", "received_from": "omen"},
        {"id": "local-old", "kind": "scheduled"},
        {"id": "recv-old", "kind": "received", "received_from": "omen"},
    ]
    wiped: list[str] = []

    def current() -> list[dict]:
        return [item for item in gens if item["id"] not in wiped]

    monkeypatch.setattr(snapshots, "list_generations", current)
    monkeypatch.setattr(snapshots, "_store_path", lambda: Path("/tmp/marvinos-snap-test"))
    monkeypatch.setattr(snapshots, "_wipe_generation", lambda path: wiped.append(path.name))
    monkeypatch.setattr(
        snapshots,
        "space_status",
        lambda cfg=None: {"cap_bytes": 1000, "used_bytes": 10, "over_cap": False},
    )
    result = prune_locked({"keep": 1, "keep_received": 1, "space_cap_percent": 25})
    assert wiped == ["local-old", "recv-old"]
    assert result["deleted"] == ["local-old", "recv-old"]


def test_space_cap_refuses_create(monkeypatch):
    monkeypatch.setattr(
        snapshots,
        "capability",
        lambda: {
            "supported": True,
            "reason": "",
            "root_subvol": "@",
            "home_subvol": "@home",
            "root_device": "/dev/mapper/luks-root",
        },
    )
    monkeypatch.setattr(snapshots, "_ensure_toplevel", lambda: Path("/run/marvinos/btrfs-root"))
    monkeypatch.setattr(snapshots, "_release_toplevel", lambda: None)
    monkeypatch.setattr(snapshots, "_store_path", lambda: Path("/tmp/marvinos-snap-missing"))
    monkeypatch.setattr(snapshots, "_estimate_archive_bytes", lambda: 50)
    monkeypatch.setattr(
        snapshots,
        "space_status",
        lambda cfg=None: {"cap_bytes": 100, "used_bytes": 80, "over_cap": False},
    )
    monkeypatch.setattr(snapshots, "prune_locked", lambda cfg, keep_newest=True: {"deleted": []})
    monkeypatch.setattr(snapshots, "load_config", lambda: snapshots.default_config())
    with pytest.raises(SnapshotError, match="space cap"):
        snapshots._create_snapshot_locked(comment="", kind="manual")


def test_home_subvol_ignored_when_not_a_separate_mount(monkeypatch):
    monkeypatch.setattr(snapshots, "_which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        snapshots,
        "_findmnt",
        lambda target, key: {
            ("/", "FSTYPE"): "btrfs",
            ("/", "SOURCE"): "/dev/mapper/luks-root[/@]",
            ("/home", "TARGET"): "/",
            ("/home", "FSTYPE"): "btrfs",
            ("/home", "SOURCE"): "/dev/mapper/luks-root[/@]",
        }.get((target, key), ""),
    )
    cap = capability()
    assert cap["supported"] is True
    assert cap["root_subvol"] == "@"
    assert cap["home_subvol"] is None


def test_invalid_snapshot_id():
    with pytest.raises(SnapshotError, match="Invalid snapshot id"):
        snapshots._validate_id("../etc")
    assert snapshots._validate_id("20261220-150000") == "20261220-150000"
    assert snapshots._validate_id("2026-12-20_16-05-46") == "2026-12-20_16-05-46"
    assert snapshots._validate_id("2026-12-20_16-05-46-2") == "2026-12-20_16-05-46-2"
    label = snapshots.display_snapshot_id("20261220-160546", "2026-12-20T21:05:46Z")
    assert "Dec" in label and "2026" in label
    assert snapshots.display_snapshot_id("2026-12-20_16-05-46").startswith("Dec")


def test_fast_tree_bytes_skips_snapshot_subvolumes(tmp_path):
    gen = tmp_path / "20261220-155251"
    (gen / "root" / "usr").mkdir(parents=True)
    (gen / "home" / "loki").mkdir(parents=True)
    (gen / "root" / "usr" / "huge.bin").write_bytes(b"x" * 10000)
    (gen / "home" / "loki" / "huge.bin").write_bytes(b"y" * 10000)
    (gen / "boot.tar.zst").write_bytes(b"boot-archive")
    (gen / "esp.tar.zst").write_bytes(b"esp")
    (gen / "manifest.json").write_text("{}\n", encoding="utf-8")
    size = snapshots._fast_tree_bytes(tmp_path)
    assert size == len(b"boot-archive") + len(b"esp") + len("{}\n")
    assert snapshots._dir_size(tmp_path) > size


def _write_zst_tar(src_dir, dest):
    import subprocess

    tar = subprocess.run(
        ["tar", "-C", str(src_dir), "-cf", "-", "."],
        check=True,
        capture_output=True,
    )
    subprocess.run(["zstd", "-q", "-o", str(dest)], input=tar.stdout, check=True)


def _fake_generation(tmp_path):
    snap_id = "20261220-160338"
    gen = tmp_path / "store" / snap_id
    (gen / "root" / "etc").mkdir(parents=True)
    (gen / "root" / "home").mkdir()
    (gen / "root" / "etc" / "hostname").write_text("marvin\n", encoding="utf-8")
    (gen / "home" / "loki").mkdir(parents=True)
    (gen / "home" / "loki" / "notes.txt").write_text("from snapshot\n", encoding="utf-8")
    boot = tmp_path / "boot-src"
    esp = tmp_path / "esp-src"
    boot.mkdir()
    (boot / "grub").mkdir()
    (boot / "grub" / "grub.cfg").write_text("linux /vmlinuz\n", encoding="utf-8")
    esp.mkdir()
    (esp / "EFI").mkdir()
    (esp / "EFI" / "BOOTX64.EFI").write_bytes(b"efi")
    _write_zst_tar(boot, gen / "boot.tar.zst")
    _write_zst_tar(esp, gen / "esp.tar.zst")
    (gen / "manifest.json").write_text(
        json.dumps({"id": snap_id, "home": True}) + "\n",
        encoding="utf-8",
    )
    return snap_id, gen


def test_normalize_logical_path_rejects_escape():
    with pytest.raises(SnapshotError, match="\\.\\."):
        snapshots.normalize_logical_path("/home/../etc/passwd")
    with pytest.raises(SnapshotError, match="absolute"):
        snapshots.normalize_logical_path("home/loki")
    assert snapshots.normalize_logical_path("/home/loki/") == "/home/loki"


def test_browse_and_restore_snapshot_file(tmp_path, monkeypatch):
    snap_id, gen = _fake_generation(tmp_path)
    store = tmp_path / "store"
    live = tmp_path / "live"
    live.mkdir()
    monkeypatch.setattr(snapshots, "_ensure_toplevel", lambda: tmp_path)
    monkeypatch.setattr(snapshots, "_release_toplevel", lambda: None)
    monkeypatch.setattr(snapshots, "_store_path", lambda: store)
    monkeypatch.setattr(
        snapshots,
        "current_target",
        lambda: snapshots.SnapshotTarget(
            device="/dev/test",
            toplevel_mount=tmp_path,
            boot_path=live / "boot",
            esp_path=live / "boot" / "efi",
            rescue=False,
        ),
    )

    root = snapshots.browse_snapshot(snap_id, "/")
    names = {row["name"] for row in root["entries"]}
    assert "etc" in names
    assert "home" in names
    assert "boot" in names

    home = snapshots.browse_snapshot(snap_id, "/home/loki")
    assert [row["name"] for row in home["entries"]] == ["notes.txt"]
    assert home["entries"][0]["restorable"] is True
    loki_parent = snapshots.browse_snapshot(snap_id, "/home")
    assert any(row["name"] == "loki" and row["kind"] == "dir" and row["restorable"] for row in loki_parent["entries"])

    boot = snapshots.browse_snapshot(snap_id, "/boot")
    boot_names = {row["name"] for row in boot["entries"]}
    assert "grub" in boot_names
    assert "efi" in boot_names
    assert "." not in boot_names

    dest = live / "notes.txt"
    result = snapshots.restore_snapshot_file(
        snap_id,
        "/home/loki/notes.txt",
        dest=str(dest),
    )
    assert result["status"] == "restored"
    assert dest.read_text(encoding="utf-8") == "from snapshot\n"
    with pytest.raises(SnapshotError, match="already exists"):
        snapshots.restore_snapshot_file(snap_id, "/home/loki/notes.txt", dest=str(dest))
    dest.write_text("stale\n", encoding="utf-8")
    snapshots.restore_snapshot_file(
        snap_id,
        "/home/loki/notes.txt",
        dest=str(dest),
        overwrite=True,
    )
    assert dest.read_text(encoding="utf-8") == "from snapshot\n"

    boot_dest = live / "grub.cfg"
    snapshots.restore_snapshot_file(snap_id, "/boot/grub/grub.cfg", dest=str(boot_dest))
    assert boot_dest.read_text(encoding="utf-8") == "linux /vmlinuz\n"
    efi_dest = live / "BOOTX64.EFI"
    snapshots.restore_snapshot_file(snap_id, "/boot/efi/EFI/BOOTX64.EFI", dest=str(efi_dest))
    assert efi_dest.read_bytes() == b"efi"

    folder_dest = live / "loki-copy"
    snapshots.restore_snapshot_file(snap_id, "/home/loki", dest=str(folder_dest))
    assert (folder_dest / "notes.txt").read_text(encoding="utf-8") == "from snapshot\n"
    renamed = live / "notes.from-snapshot.txt"
    original = live / "notes-original.txt"
    original.write_text("keep me\n", encoding="utf-8")
    snapshots.restore_snapshot_file(
        snap_id,
        "/home/loki/notes.txt",
        dest=str(renamed),
    )
    assert renamed.read_text(encoding="utf-8") == "from snapshot\n"
    assert original.read_text(encoding="utf-8") == "keep me\n"
    grub_dest = live / "grub-copy"
    snapshots.restore_snapshot_file(snap_id, "/boot/grub", dest=str(grub_dest))
    assert (grub_dest / "grub.cfg").read_text(encoding="utf-8") == "linux /vmlinuz\n"
    with pytest.raises(SnapshotError, match="whole system"):
        snapshots.restore_snapshot_file(snap_id, "/", dest=str(live / "root-copy"))
    assert snapshots.suggested_restore_dest("/home/loki/notes.txt", snap_id) == (
        f"/home/loki/notes.txt.from-{snap_id}"
    )
    assert gen.exists()


def test_load_config_from_disk(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"keep": 7, "schedule_enabled": True}), encoding="utf-8")
    monkeypatch.setattr(snapshots, "CONFIG_PATH", cfg_path)
    cfg = snapshots.load_config()
    assert cfg["keep"] == 7
    assert cfg["schedule_enabled"] is True
    assert cfg["space_cap_percent"] == 25
