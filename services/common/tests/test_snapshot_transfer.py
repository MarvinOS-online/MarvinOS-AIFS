"""Fleet snapshot receive checks."""

from __future__ import annotations

from marvinos_common import snapshot_transfer


def test_receive_requires_luks(monkeypatch):
    monkeypatch.setattr(snapshot_transfer.fleet_roster, "is_fleet_member", lambda: True)
    monkeypatch.setattr(snapshot_transfer, "filesystem_is_luks", lambda path="/": False)
    monkeypatch.setattr(
        snapshot_transfer.snapshots,
        "capability",
        lambda: {"supported": False, "reason": ""},
    )
    cap = snapshot_transfer.receive_capability()
    assert cap["can_receive"] is False
    assert "LUKS" in cap["reason"]


def test_receive_requires_fleet(monkeypatch):
    monkeypatch.setattr(snapshot_transfer.fleet_roster, "is_fleet_member", lambda: False)
    monkeypatch.setattr(snapshot_transfer, "filesystem_is_luks", lambda path="/": True)
    monkeypatch.setattr(
        snapshot_transfer.snapshots,
        "capability",
        lambda: {"supported": False, "reason": "Root filesystem is ext4, not btrfs."},
    )
    cap = snapshot_transfer.receive_capability()
    assert cap["can_receive"] is False
    assert "Fleet" in cap["reason"]


def test_classical_tls_is_refused(monkeypatch):
    monkeypatch.setattr(snapshot_transfer, "classical_kex_allowed", lambda: True)
    monkeypatch.setattr(snapshot_transfer, "mlkem_groups_available", lambda: True)
    try:
        snapshot_transfer.require_pq_transport()
    except snapshot_transfer.SnapshotError as exc:
        assert "classical" in str(exc).lower()
    else:
        raise AssertionError("classical TLS fallback must be refused")


def test_incremental_parent_is_the_newest_older_copy():
    peer = {"snapshots": [{"id": "2026-12-20_01-00-00"}, {"id": "2026-12-21_01-00-00"}]}
    parent = snapshot_transfer._choose_parent("2026-12-22_01-00-00", peer)
    assert parent == "2026-12-21_01-00-00"
