"""Peer-status cache keeps ranking from waiting on a down fleet host every call."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common import fleet, fleet_roster  # noqa: E402


class _BoomClient:
    calls = 0

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, *args, **kwargs):
        type(self).calls += 1
        raise RuntimeError("peer down")


def test_failed_peer_status_is_negatively_cached(monkeypatch):
    fleet._STATUS_CACHE.clear()
    _BoomClient.calls = 0
    monkeypatch.setattr(fleet.httpx, "Client", _BoomClient)
    monkeypatch.setattr(fleet_roster, "peer_ssl_verify", lambda base: True)
    url = "https://peer.example:8443/peer/ollama"
    assert fleet.fetch_peer_status(url, timeout=0.2) is None
    assert fleet.fetch_peer_status(url, timeout=0.2) is None
    assert _BoomClient.calls == 1


def test_prefetch_probes_peers_in_parallel(monkeypatch):
    fleet._STATUS_CACHE.clear()

    def slow_fetch(url, timeout=3.0):
        time.sleep(0.25)
        return None

    monkeypatch.setattr(fleet, "fetch_peer_status", slow_fetch)
    started = time.monotonic()
    fleet.prefetch_peer_statuses(
        [
            "https://a.example:8443/peer/ollama",
            "https://b.example:8443/peer/ollama",
        ],
        timeout=0.2,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.45
