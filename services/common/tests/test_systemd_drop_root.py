"""LAN HTTPS services must not run as root."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SYSTEMD = ROOT / "native" / "systemd"


def _unit_text(name: str) -> str:
    path = SYSTEMD / name
    assert path.is_file(), f"missing unit {path}"
    return path.read_text(encoding="utf-8")


def test_peer_gateway_runs_as_marvinos():
    text = _unit_text("marvinos-peer-gateway.service")
    assert "User=marvinos" in text
    assert "Group=marvinos" in text
    assert "User=root" not in text
    assert "NoNewPrivileges=true" in text
    assert "ProtectSystem=strict" in text


def test_web_runs_as_marvinos_with_shadow():
    text = _unit_text("marvinos-web.service")
    assert "User=marvinos" in text
    assert "Group=marvinos" in text
    assert "SupplementaryGroups=shadow" in text
    assert "User=root" not in text
    assert "NoNewPrivileges=true" in text


def test_file_api_stays_root_for_dac():
    """Loopback file API keeps root + CAP_DAC_READ_SEARCH — not a LAN TLS surface."""
    text = _unit_text("marvinos-file-api.service")
    assert "User=root" in text
    assert "Group=marvinos" in text
    assert "RuntimeDirectory=marvinos" in text
    assert "MARVINOS_FILE_API_SOCK=/run/marvinos/file-api.sock" in text
    assert "run-file-api.sh" in text
    assert "CAP_SYS_ADMIN" in text
    assert "CAP_SYS_MODULE" in text
    assert "CAP_CHOWN" in text
    assert "CAP_FOWNER" in text
    assert "CAP_MKNOD" in text
