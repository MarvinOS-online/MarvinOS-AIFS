import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import fleet_roster as fr  # noqa: E402
from marvinos_common import peer_links as pl  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(tmp_path / "fleet"))
    monkeypatch.setenv("MARVINOS_PEER_LINKS", str(tmp_path / "peer-links.json"))
    monkeypatch.setenv("MARVINOS_PEER_ENV", str(tmp_path / "peer.env"))
    monkeypatch.setenv("MARVINOS_PEERS_FILE", str(tmp_path / "peers.json"))
    monkeypatch.setenv("MARVINOS_PEER_CA_FILE", str(tmp_path / "peer-ca.pem"))
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.delenv("MARVINOS_PEER_URL", raising=False)
    monkeypatch.delenv("MARVINOS_PEER_TOKEN", raising=False)
    fr._invalidate_caches()
    pl._CACHE = None
    yield
    fr._invalidate_caches()
    pl._CACHE = None


def _join_two_thick_hosts() -> None:
    res = fr.init_fleet(name="Blackbox", url="https://10.9.0.132:8443")
    fr.add_or_update_member(
        node_id="omen01",
        name="omen",
        role="thick",
        url="https://omen.marvinos.online:8443",
        token_sha256=fr.hash_token("omen-tok"),
    )
    fr.add_or_update_member(
        node_id="p10001",
        name="p100",
        role="thick",
        url="https://p100.marvinos.online:8443",
        token_sha256=fr.hash_token("p100-tok"),
    )
    assert res["node"]["role"] == "thick"
    pl._CACHE = None


def test_empty():
    assert pl.load_links() == []
    assert pl.token_for_url("https://a:8443/peer/ollama") == ""
    assert pl.enabled_gpu_links() == []


def test_fleet_links_share_member_token():
    _join_two_thick_hosts()
    my_tok = fr.my_fleet_token()
    assert pl.token_for_url("https://omen.marvinos.online:8443/peer/ollama") == my_tok
    assert pl.token_for_url("https://p100.marvinos.online:8443/peer/qdrant/collections") == my_tok
    assert pl.token_for_url("https://elsewhere:8443/peer/ollama") == ""
    urls = [pl.ollama_url_for(x) for x in pl.enabled_gpu_links()]
    assert set(urls) == {
        "https://omen.marvinos.online:8443/peer/ollama",
        "https://p100.marvinos.online:8443/peer/ollama",
    }


def test_use_gpu_toggle_and_unlink():
    _join_two_thick_hosts()
    assert pl.update_link("omen", use_gpu=False)["use_gpu"] is False
    assert {x["name"] for x in pl.enabled_gpu_links()} == {"p100"}
    assert pl.remove_link("p100") is True
    assert pl.enabled_gpu_links() == []
    assert pl.remove_link("nope") is False
    assert pl.update_link("nope", use_gpu=True) is None


def test_legacy_peer_env_is_ignored():
    Path(os.environ["MARVINOS_PEER_ENV"]).write_text(
        "MARVINOS_PEER_ID=abc\nMARVINOS_PEER_URL=https://old:8443\nMARVINOS_PEER_TOKEN=legacy-tok\n"
        "QDRANT_COLLECTION=coll1\n",
        encoding="utf-8",
    )
    assert pl.load_links() == []
    assert pl.token_for_url("https://old:8443/peer/ollama") == ""


def test_pairwise_peer_links_file_is_ignored():
    pl.upsert_link(url="https://old:8443", token="pair-tok", name="old")
    assert pl.load_links() == []
    assert pl.token_for_url("https://old:8443/peer/ollama") == ""


def test_purge_pairwise_leftovers(tmp_path):
    peers = Path(os.environ["MARVINOS_PEERS_FILE"])
    peers.write_text(
        json.dumps(
            {
                "pair_codes": {
                    "MVO-AAAA-BBBB": {"name": "old", "peer_id": "p1"},
                    "MVO-CCCC-DDDD": {"name": "join", "peer_id": "n1", "fleet_invite": True},
                },
                "peers": {"p1": {"name": "old", "revoked": False}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    pl.upsert_link(url="https://old:8443", token="pair-tok", name="old")
    Path(os.environ["MARVINOS_PEER_ENV"]).write_text(
        "MARVINOS_PEER_URL=https://old:8443\n", encoding="utf-8"
    )
    result = pl.purge_pairwise_leftovers()
    assert result["peers"] == 1
    data = json.loads(peers.read_text(encoding="utf-8"))
    assert data["peers"] == {}
    assert "MVO-AAAA-BBBB" not in data["pair_codes"]
    assert "MVO-CCCC-DDDD" in data["pair_codes"]
    assert pl._load_file() == []
    assert not Path(os.environ["MARVINOS_PEER_ENV"]).is_file()


def test_links_file_is_private_json():
    _join_two_thick_hosts()
    pl.update_link("omen", use_gpu=False)
    p = Path(os.environ["MARVINOS_PEER_LINKS"])
    assert (p.stat().st_mode & 0o007) == 0  # not world readable
    assert json.loads(p.read_text())["links"]


def test_purge_manual_endpoint_keeps_other_servers(tmp_path):
    cfg = tmp_path / "ollama_endpoints.json"
    cfg.write_text(
        json.dumps(
            {
                "extra_urls": ["https://omen:8443/peer/ollama", "http://10.0.0.5:11434"],
                "endpoints": [{"url": "https://omen:8443/peer/ollama"}, {"url": "http://10.0.0.5:11434"}],
                "roles": {"https://omen:8443/peer/ollama": {"text": True}},
            }
        )
    )
    assert pl.purge_manual_endpoint("https://omen:8443", tmp_path) is True
    data = json.loads(cfg.read_text())
    assert data["extra_urls"] == ["http://10.0.0.5:11434"]
    assert data["endpoints"] == [{"url": "http://10.0.0.5:11434"}]
    assert data["roles"] == {}
    assert pl.purge_manual_endpoint("https://omen:8443", tmp_path) is False
