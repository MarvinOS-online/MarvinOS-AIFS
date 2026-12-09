"""Cross-peer SHA-256 metadata & embedding reuse.

When a host (thin client or full peer) indexes a file whose 256-bit SHA-256 hash
already exists on any linked peer (across any user on that peer), we can reuse the
peer's derived embeddings, text summary/fact-card, or vision description directly
instead of spending GPU time recomputing them.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from marvinos_common import fleet_roster
from marvinos_common.peer_links import load_links

logger = logging.getLogger(__name__)


def lookup_peer_hash(
    sha256: str,
    *,
    parts: str = "text,rag,vision",
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    """Query enabled peer links for cached text/rag/vision data for ``sha256``.

    Returns the first peer response dict where ``found`` is True, or None.
    Never raises — network errors or older peers without ``/peer/hash`` simply
    return None so indexing falls back to local/remote GPU computation.
    """
    digest = (sha256 or "").strip().lower()
    if len(digest) != 64:
        return None
    links = [x for x in load_links() if x.get("enabled", True)]
    if not links:
        return None

    for link in links:
        base = str(link.get("url") or "").rstrip("/")
        token = str(link.get("token") or "").strip()
        if not base or not token:
            continue
        url = f"{base}/peer/hash/{digest}"
        try:
            with httpx.Client(verify=fleet_roster.peer_ssl_verify(base), timeout=timeout) as client:
                resp = client.get(
                    url,
                    params={"parts": parts},
                    headers={"Authorization": f"Bearer {token}"},
                )
            if resp.status_code != 200:
                continue
            data = resp.json()
            if isinstance(data, dict) and data.get("found"):
                data["_peer_url"] = base
                return data
        except Exception as exc:  # noqa: BLE001
            logger.debug("peer hash lookup failed url=%s err=%s", base, exc)
            continue
    return None
