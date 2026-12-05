import base64
import hashlib
import json
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import fleet_roster as fr  # noqa: E402
from marvinos_common import peer_links as pl  # noqa: E402
from marvinos_common import peer_trust as pt  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "fleet"))
    monkeypatch.setenv("MARVINOS_PEER_LINKS", str(tmp_path / "peer-links.json"))
    monkeypatch.setenv("MARVINOS_PEER_ENV", str(tmp_path / "peer.env"))
    monkeypatch.setenv("MARVINOS_PEER_CA_FILE", str(tmp_path / "peer-ca.pem"))
    monkeypatch.delenv("MARVINOS_PEER_URL", raising=False)
    monkeypatch.delenv("MARVINOS_PEER_TOKEN", raising=False)
    fr._invalidate_caches()
    pl._CACHE = None
    yield
    fr._invalidate_caches()
    pl._CACHE = None


def test_init_sign_verify_and_tamper_rejected():
    res = fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    node = res["node"]
    roster = res["roster"]

    assert fr.is_fleet_member()
    assert fr.has_ca_key()
    assert fr.verify_signed_roster(roster)
    assert roster["payload"]["version"] == 1
    assert roster["payload"]["format"] == fr.ROSTER_FORMAT
    assert len(roster["payload"]["members"]) == 1

    # Hot-path authentication works for own token, rejects wrong token
    auth = fr.authenticate_fleet_token(node["token"])
    assert auth is not None
    assert auth["node_id"] == node["node_id"]
    assert auth["fleet_auth"] is True
    assert fr.authenticate_fleet_token("wrong-token") is None

    # Tampering with payload invalidates ML-DSA signature
    tampered = json.loads(json.dumps(roster))
    tampered["payload"]["version"] = 99
    assert not fr.verify_signed_roster(tampered)
    assert fr.is_pq_pubkey_pem(fr.ca_pub_file().read_text(encoding="utf-8"))
    assert len(base64.b64decode(roster["signature"])) > 1000


def test_add_thick_and_thin_and_peer_links_integration():
    fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    omen_tok = "omen-secret-token"
    p100_tok = "p100-secret-token"
    mini_tok = "minibox-secret-token"

    fr.add_or_update_member(
        node_id="omen01",
        name="omen",
        role="thick",
        url="https://omen.marvinos.online:8443",
        token_sha256=fr.hash_token(omen_tok),
    )
    fr.add_or_update_member(
        node_id="p10001",
        name="p100",
        role="thick",
        url="https://p100.marvinos.online:8443",
        token_sha256=fr.hash_token(p100_tok),
    )
    signed = fr.add_or_update_member(
        node_id="mini01",
        name="minibox",
        role="thin",
        token_sha256=fr.hash_token(mini_tok),
    )
    assert signed["payload"]["version"] == 4
    assert fr.verify_signed_roster(signed)

    # All members authenticate against this thick host's roster
    assert fr.authenticate_fleet_token(omen_tok)["name"] == "omen"
    assert fr.authenticate_fleet_token(p100_tok)["name"] == "p100"
    assert fr.authenticate_fleet_token(mini_tok)["role"] == "thin"

    # peer_links automatically surfaces the OTHER two thick nodes (excludes self and thin)
    links = pl.load_links()
    urls = {l["url"] for l in links}
    assert urls == {
        "https://omen.marvinos.online:8443",
        "https://p100.marvinos.online:8443",
    }
    my_tok = fr.my_fleet_token()
    assert pl.token_for_url("https://omen.marvinos.online:8443/peer/ollama") == my_tok
    assert pl.token_for_url("https://p100.marvinos.online:8443/peer/qdrant") == my_tok

    # Local use_gpu toggle overrides fleet link cleanly
    pl.update_link("p100", use_gpu=False)
    gpu_urls = {l["url"] for l in pl.enabled_gpu_links()}
    assert gpu_urls == {"https://omen.marvinos.online:8443"}


def test_thin_join_merge_and_revocation(tmp_path, monkeypatch):
    # Initialize fleet on thick host A
    res = fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    ca_pub = fr.ca_pub_file().read_text(encoding="utf-8")
    mini_tok = "mini-fleet-token-123"
    r2 = fr.add_or_update_member(
        node_id="mini01",
        name="minibox",
        role="thin",
        token_sha256=fr.hash_token(mini_tok),
    )

    # Add a second thick node later (v3) and revoke minibox (v4)
    r3 = fr.add_or_update_member(
        node_id="omen01",
        name="omen",
        role="thick",
        url="https://omen.marvinos.online:8443",
        token_sha256=fr.hash_token("omen-tok"),
    )
    r4, count = fr.revoke_member("minibox")
    assert count == 1
    assert r4["payload"]["version"] == 4
    assert fr.authenticate_fleet_token(mini_tok) is None

    # Now switch to an isolated thin client directory and install r2
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "thin_fleet"))
    fr._invalidate_caches()
    pl._CACHE = None
    fr.install_joined_fleet(
        node={
            "fleet_id": res["node"]["fleet_id"],
            "node_id": "mini01",
            "name": "minibox",
            "role": "thin",
            "url": "",
            "collection": "marvinos_mini01",
            "token": mini_tok,
        },
        ca_pub_pem=ca_pub,
        signed_roster=r2,
    )
    assert fr.is_fleet_member()
    assert not fr.has_ca_key()  # join never installs cluster root private key
    assert not (Path(fr.fleet_dir()) / "ca.key").is_file()
    assert len(pl.load_links()) == 1

    # Merging stale version r2 is rejected
    ok, _ = fr.merge_signed_roster(r2)
    assert not ok

    # Merging newer validly signed r3 auto-discovers omen!
    ok, _ = fr.merge_signed_roster(r3)
    assert ok
    assert {l["url"] for l in pl.load_links()} == {
        "https://10.9.0.132:8443",
        "https://omen.marvinos.online:8443",
    }

    # Merging tampered r4 is rejected
    bad = json.loads(json.dumps(r4))
    bad["payload"]["members"] = []
    ok, reason = fr.merge_signed_roster(bad)
    assert not ok
    assert "signature" in reason


def test_pq_cert_enforcement_and_tls13_verify(tmp_path, monkeypatch):
    # Generate a classical Ed25519 key + RSA cert and confirm both are rejected.
    ed_priv = tmp_path / "ed.key"
    ed_pub = tmp_path / "ed.pub"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(ed_priv)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(ed_priv), "-pubout", "-out", str(ed_pub)], check=True)
    assert not fr.is_pq_pubkey_pem(ed_pub.read_text(encoding="utf-8"))

    rsa_cert = tmp_path / "rsa.crt"
    rsa_key = tmp_path / "rsa.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", str(rsa_key), "-out", str(rsa_cert), "-subj", "/CN=localhost",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    rsa_pem = rsa_cert.read_text(encoding="utf-8")
    rsa_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(rsa_pem)).hexdigest()
    assert not fr.is_pq_cert_pem(rsa_pem)
    with pytest.raises(fr.FleetRosterError):
        fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443", cert_pem=rsa_pem)
    monkeypatch.setattr(pt, "fetch_provider_pem", lambda _url: (rsa_pem, rsa_fp))
    with pytest.raises(pt.PeerTrustError):
        pt.pin_provider_ca("https://10.9.0.132:8443")
    with pytest.raises(pt.PeerTrustError):
        pt.tofu_pq_ssl_context("https://10.9.0.132:8443", require_fingerprint=False)

    # Generate an ML-DSA-87 cert and verify pinning + TLS 1.3 SSLContext
    pq_cert = tmp_path / "pq.crt"
    pq_key = tmp_path / "pq.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "mldsa87", "-nodes", "-days", "1",
            "-keyout", str(pq_key), "-out", str(pq_cert), "-subj", "/CN=10.9.0.132",
            "-addext", "subjectAltName=IP:10.9.0.132",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pq_pem = pq_cert.read_text(encoding="utf-8")
    pq_fp = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pq_pem)).hexdigest()
    assert fr.is_pq_cert_pem(pq_pem)
    monkeypatch.setattr(pt, "fetch_provider_pem", lambda _url: (pq_pem, pq_fp))
    with pytest.raises(pt.PeerTrustError):
        pt.tofu_pq_ssl_context("https://10.9.0.132:8443")
    tofu_ctx = pt.tofu_pq_ssl_context(
        "https://10.9.0.132:8443", expected_sha256=pq_fp
    )
    assert isinstance(tofu_ctx, ssl.SSLContext)
    assert tofu_ctx.minimum_version == ssl.TLSVersion.TLSv1_3
    assert tofu_ctx.verify_mode == ssl.CERT_REQUIRED

    fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443", cert_pem=pq_pem)
    bundle = fr.peer_ca_bundle_file().read_text(encoding="utf-8")
    assert pq_pem.strip() in bundle
    # Never includes classical system root CAs
    assert bundle.count("BEGIN CERTIFICATE") == 1

    ctx = fr.peer_ssl_verify("https://10.9.0.132:8443")
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    from marvinos_common import ollama_client as oc

    sticky = oc.make_sticky_ollama_clients(["https://10.9.0.132:8443/peer/ollama"])[0]
    oc_verify = sticky.preferred._verify()
    assert isinstance(oc_verify, ssl.SSLContext)
    assert oc_verify.minimum_version == ssl.TLSVersion.TLSv1_3
    assert oc_verify.verify_mode == ssl.CERT_REQUIRED


def test_offline_root_seal_keeps_solo_thick_serving(tmp_path):
    res = fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    token = res["node"]["token"]
    backup = tmp_path / "root.key"
    fr.export_root_key(backup)
    fr.seal_root_key()
    assert not fr.has_root_key()
    # Serving / auth still works with sealed root
    assert fr.authenticate_fleet_token(token) is not None
    assert fr.is_fleet_member()
    with pytest.raises(fr.FleetRosterError):
        fr.add_or_update_member(
            node_id="x",
            name="x",
            role="thin",
            token_sha256=fr.hash_token("t"),
        )
    # Unlock restores ceremony capability
    fr.unlock_root_key(backup)
    assert fr.has_root_key()
    signed = fr.add_or_update_member(
        node_id="mini",
        name="minibox",
        role="thin",
        token_sha256=fr.hash_token("mini-tok"),
    )
    assert signed["payload"]["format"] == fr.ROSTER_FORMAT


def test_join_ignores_distributed_ca_key_and_local_block(tmp_path, monkeypatch):
    res = fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    ca_pub = fr.ca_pub_file().read_text(encoding="utf-8")
    ca_key = fr.ca_key_file().read_text(encoding="utf-8")
    roster = res["roster"]
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "joiner"))
    fr._invalidate_caches()
    fr.install_joined_fleet(
        node={
            "fleet_id": res["node"]["fleet_id"],
            "node_id": "joiner1",
            "name": "joiner",
            "role": "thick",
            "url": "https://10.9.0.199:8443",
            "collection": "marvinos_joiner1",
            "token": "join-tok",
        },
        ca_pub_pem=ca_pub,
        ca_key_pem=ca_key,  # legacy servers may still send this; must be ignored
        signed_roster=roster,
    )
    assert not (fr.fleet_dir() / "ca.key").is_file()
    assert fr.authenticate_fleet_token(res["node"]["token"]) is not None
    assert fr.block_peer_locally("Blackbox")
    assert fr.authenticate_fleet_token(res["node"]["token"]) is None
    assert fr.unblock_peer_locally("Blackbox")
    assert fr.authenticate_fleet_token(res["node"]["token"]) is not None

