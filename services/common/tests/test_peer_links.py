import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import peer_links as pl  # noqa: E402


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("MARVINOS_PEER_LINKS", str(tmp_path / "peer-links.json"))
    monkeypatch.setenv("MARVINOS_PEER_ENV", str(tmp_path / "peer.env"))
    monkeypatch.delenv("MARVINOS_PEER_URL", raising=False)
    monkeypatch.delenv("MARVINOS_PEER_TOKEN", raising=False)
    pl._CACHE = None
    yield
    pl._CACHE = None


def test_empty():
    assert pl.load_links() == []
    assert pl.token_for_url("https://a:8443/peer/ollama") == ""
    assert pl.enabled_gpu_links() == []


def test_two_links_have_independent_tokens():
    pl.upsert_link(url="https://omen.marvinos.online:8443", token="tok-omen", peer_id="o1", name="omen")
    pl.upsert_link(url="https://p100.marvinos.online:8443/", token="tok-p100", peer_id="p1", name="p100")
    assert pl.token_for_url("https://omen.marvinos.online:8443/peer/ollama") == "tok-omen"
    assert pl.token_for_url("https://p100.marvinos.online:8443/peer/qdrant/collections") == "tok-p100"
    assert pl.token_for_url("https://elsewhere:8443/peer/ollama") == ""
    urls = [pl.ollama_url_for(x) for x in pl.enabled_gpu_links()]
    assert urls == [
        "https://omen.marvinos.online:8443/peer/ollama",
        "https://p100.marvinos.online:8443/peer/ollama",
    ]


def test_upsert_same_gateway_updates_token_not_duplicate():
    pl.upsert_link(url="https://HOST:8443", token="old", name="h")
    pl.upsert_link(url="https://host:8443/", token="new")
    links = pl.load_links()
    assert len(links) == 1
    assert links[0]["token"] == "new" and links[0]["name"] == "h"


def test_default_port_and_scheme_normalised():
    pl.upsert_link(url="box.example", token="t")
    assert pl.load_links()[0]["url"] == "https://box.example:443"
    assert pl.token_for_url("https://box.example:443/peer/ollama") == "t"


def test_use_gpu_toggle_and_remove():
    pl.upsert_link(url="https://a:8443", token="ta", name="a")
    pl.upsert_link(url="https://b:8443", token="tb", name="b")
    assert pl.update_link("a", use_gpu=False)["use_gpu"] is False
    assert [x["name"] for x in pl.enabled_gpu_links()] == ["b"]
    assert pl.update_link("b", enabled=False)["enabled"] is False
    assert pl.enabled_gpu_links() == []
    assert pl.remove_link("a") is True
    assert [x["name"] for x in pl.load_links()] == ["b"]
    assert pl.remove_link("nope") is False
    assert pl.update_link("nope", use_gpu=True) is None


def test_legacy_peer_env_is_surfaced_and_token_works(tmp_path):
    Path(os.environ["MARVINOS_PEER_ENV"]).write_text(
        "MARVINOS_PEER_ID=abc\nMARVINOS_PEER_URL=https://old:8443\nMARVINOS_PEER_TOKEN=legacy-tok\n"
        "QDRANT_COLLECTION=coll1\n",
        encoding="utf-8",
    )
    links = pl.load_links()
    assert len(links) == 1 and links[0]["legacy"] is True and links[0]["collection"] == "coll1"
    assert pl.token_for_url("https://old:8443/peer/ollama") == "legacy-tok"
    # A registry entry for the same gateway supersedes the legacy synthetic link.
    pl.upsert_link(url="https://old:8443", token="new-tok", name="old")
    links = pl.load_links()
    assert len(links) == 1 and not links[0].get("legacy")
    assert pl.token_for_url("https://old:8443/peer/x") == "new-tok"


def test_unlinking_legacy_pairing_hides_it():
    Path(os.environ["MARVINOS_PEER_ENV"]).write_text(
        "MARVINOS_PEER_URL=https://old:8443\nMARVINOS_PEER_TOKEN=t\n", encoding="utf-8"
    )
    assert [x["url"] for x in pl.enabled_gpu_links()] == ["https://old:8443"]
    assert pl.remove_link("old") is True
    assert pl.enabled_gpu_links() == []


def test_links_file_is_private_json(tmp_path):
    pl.upsert_link(url="https://a:8443", token="secret", name="a")
    p = Path(os.environ["MARVINOS_PEER_LINKS"])
    assert (p.stat().st_mode & 0o007) == 0  # not world readable
    assert json.loads(p.read_text())["links"][0]["token"] == "secret"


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
