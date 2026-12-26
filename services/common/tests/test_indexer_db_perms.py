"""Indexer databases stay group-readable and grant write to user marvinos."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MIGRATE = ROOT / "native" / "bin" / "migrate-db-to-varlib.sh"
POSTINST = ROOT / "packaging" / "marvinos-desktop" / "build-deb.sh"
GATEWAY_UNIT = ROOT / "native" / "systemd" / "marvinos-peer-gateway.service"


def test_migrate_grants_marvinos_write_acl_without_group_write():
    text = MIGRATE.read_text(encoding="utf-8")
    assert "chmod 0750" in text
    assert "chmod 0640" in text
    assert "setfacl -m u:marvinos:rwx" in text
    assert "setfacl -m u:marvinos:rw" in text
    assert "--perms-only" in text
    assert "chmod 0660" not in text
    assert "chmod 0770" not in text


def test_package_upgrade_reapplies_indexer_permissions():
    text = POSTINST.read_text(encoding="utf-8")
    assert "migrate-db-to-varlib.sh --perms-only" in text


def test_peer_gateway_umask_keeps_new_replica_files_private():
    text = GATEWAY_UNIT.read_text(encoding="utf-8")
    assert "User=marvinos" in text
    assert "UMask=0007" in text
