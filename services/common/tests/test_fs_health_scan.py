"""Filesystem health scan helpers."""

from __future__ import annotations

import json

from marvinos_common import fs_health_scan
from marvinos_common.fs_health_scan import (
    SUPPORTED_FS_TYPES,
    _ext4_metadata_clean,
    _needs_reingest,
    check_filesystem,
    list_checkable_mounts,
)


def test_supported_types_start_at_ext4():
    assert "ext4" in SUPPORTED_FS_TYPES
    assert "btrfs" in SUPPORTED_FS_TYPES
    assert "ext3" not in SUPPORTED_FS_TYPES
    assert "vfat" not in SUPPORTED_FS_TYPES


def test_needs_reingest_missing_failed_and_ready():
    assert _needs_reingest(None) is True
    assert (
        _needs_reingest(
            {
                "deleted": 0,
                "processing_status": "error",
                "processing_failures": 9,
                "processing_permanent": 1,
                "rag_status": "error",
                "content_type": "text",
            }
        )
        is True
    )
    assert (
        _needs_reingest(
            {
                "deleted": 0,
                "processing_status": "indexed",
                "processing_failures": 0,
                "processing_permanent": 0,
                "rag_status": "indexed",
                "content_type": "text",
            }
        )
        is False
    )


def test_list_checkable_mounts_skips_virtual_filesystems():
    mounts = list_checkable_mounts()
    types = {m["fstype"] for m in mounts}
    assert "tmpfs" not in types
    assert "squashfs" not in types
    assert "proc" not in types
    for mount in mounts:
        assert mount["fstype"] in SUPPORTED_FS_TYPES
        assert mount["target"]


def test_list_checkable_mounts_prefers_root_over_bind(monkeypatch):
    payload = {
        "filesystems": [
            {
                "target": "/",
                "source": "/dev/mapper/vg-root",
                "fstype": "ext4",
                "children": [
                    {
                        "target": "/var/tmp/bind",
                        "source": "/dev/mapper/vg-root[/srv/bind]",
                        "fstype": "ext4",
                    }
                ],
            }
        ]
    }

    def fake_run(cmd, timeout=None):
        assert cmd[0] == "findmnt"
        return 0, json.dumps(payload)

    monkeypatch.setattr(fs_health_scan, "_run", fake_run)
    mounts = list_checkable_mounts()
    assert mounts == [
        {"target": "/", "source": "/dev/mapper/vg-root", "fstype": "ext4"}
    ]


def test_ext4_metadata_clean_ignores_errors_behavior_line():
    output = (
        "Filesystem state:         clean\n"
        "Errors behavior:          Continue\n"
        "FS Error count:           0\n"
    )
    assert _ext4_metadata_clean(output) is True
    assert _ext4_metadata_clean("Filesystem state:         clean with errors\n") is False


def test_ext4_check_falls_back_when_e2scrub_cannot_snapshot(monkeypatch):
    def fake_which(name):
        return f"/usr/sbin/{name}"

    def fake_run(cmd, timeout=None):
        if cmd[0].endswith("e2scrub"):
            return 1, "e2scrub: Insufficient free space in volume group"
        if cmd[0].endswith("dumpe2fs"):
            return 0, "Filesystem state:         clean\nErrors behavior:          Continue\n"
        raise AssertionError(cmd)

    monkeypatch.setattr(fs_health_scan, "_which", fake_which)
    monkeypatch.setattr(fs_health_scan, "_run", fake_run)
    result = check_filesystem(
        {"target": "/", "source": "/dev/mapper/vg-root", "fstype": "ext4"}
    )
    assert result["ok"] is True
    assert "dumpe2fs" in result["tool"]
    assert "online e2scrub was unavailable" in result["output"]
