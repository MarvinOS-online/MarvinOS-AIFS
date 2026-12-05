"""peer_ssl_verify must never disable TLS verification for https:// URLs."""

from __future__ import annotations

import hashlib
import ssl
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from marvinos_common import fleet_roster as fr
from marvinos_common import peer_trust as pt


def _make_pq_cert(tmp_path: Path, cn: str = "10.9.0.200") -> tuple[str, str]:
    cert = tmp_path / "pq.crt"
    key = tmp_path / "pq.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "mldsa87",
            "-nodes",
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-subj",
            f"/CN={cn}",
            "-addext",
            f"subjectAltName=IP:{cn}",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pem = cert.read_text(encoding="utf-8")
    fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
    return pem, fp


def test_peer_ssl_verify_never_returns_false_for_https(tmp_path, monkeypatch):
    monkeypatch.setattr(fr, "load_members", lambda **_k: [])
    monkeypatch.setattr(fr, "peer_ca_bundle_file", lambda: tmp_path / "missing-peer-ca.pem")

    pinned = object()

    def _fake_pin(url, *, expected_sha256=None, enforce_expiry=False, refresh=False):
        assert url.startswith("https://")
        return pinned

    monkeypatch.setattr(
        "marvinos_common.ollama_client.lan_https_ssl_context",
        _fake_pin,
    )
    out = fr.peer_ssl_verify("https://10.9.0.200:8443/peer/ollama")
    assert out is pinned
    assert out is not False
    assert out is not True


def test_peer_ssl_verify_uses_bundle_for_roster_member(tmp_path, monkeypatch):
    pem, _fp = _make_pq_cert(tmp_path)
    bundle = tmp_path / "peer-ca.pem"
    bundle.write_text(pem + "\n", encoding="utf-8")
    monkeypatch.setattr(fr, "peer_ca_bundle_file", lambda: bundle)
    monkeypatch.setattr(
        fr,
        "load_members",
        lambda **_k: [
            {
                "role": "thick",
                "url": "https://10.9.0.200:8443",
                "cert_pem": pem,
                "status": "active",
            }
        ],
    )
    # Clear SSL ctx cache between tests
    fr._SSL_CTX_CACHE = None
    ctx = fr.peer_ssl_verify("https://10.9.0.200:8443")
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_mlkem_groups_helper_matches_openssl():
    # On Debian 13 / OpenSSL 3.5 this is True; skip soft if older builders.
    if not pt.mlkem_groups_available():
        pytest.skip("OpenSSL lacks ML-KEM TLS groups on this host")
    assert "MLKEM" in pt.pq_tls_groups().upper() or "ML-KEM" in pt.pq_tls_groups().upper()


def test_require_mlkem_raises_without_break_glass(monkeypatch):
    monkeypatch.setattr(pt, "mlkem_groups_available", lambda: False)
    monkeypatch.delenv("MARVINOS_TLS_ALLOW_CLASSICAL_KEX", raising=False)
    with pytest.raises(pt.PeerTrustError, match="ML-KEM"):
        pt.require_mlkem_or_break_glass(role="full")


def test_require_mlkem_allows_break_glass(monkeypatch):
    monkeypatch.setattr(pt, "mlkem_groups_available", lambda: False)
    monkeypatch.setenv("MARVINOS_TLS_ALLOW_CLASSICAL_KEX", "1")
    pt.require_mlkem_or_break_glass(role="gateway")  # does not raise


def test_require_mlkem_thin_warns_only(monkeypatch):
    monkeypatch.setattr(pt, "mlkem_groups_available", lambda: False)
    monkeypatch.delenv("MARVINOS_TLS_ALLOW_CLASSICAL_KEX", raising=False)
    pt.require_mlkem_or_break_glass(role="thin")  # thin may proceed


def test_server_tls_context_refuses_without_mlkem(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "mlkem_groups_available", lambda: False)
    monkeypatch.delenv("MARVINOS_TLS_ALLOW_CLASSICAL_KEX", raising=False)
    cert = tmp_path / "c.pem"
    key = tmp_path / "k.pem"
    cert.write_text("x", encoding="utf-8")
    key.write_text("y", encoding="utf-8")
    with pytest.raises(pt.PeerTrustError):
        pt.server_tls_context(cert, key, role="gateway")
