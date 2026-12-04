"""Trust a paired Provider's self-signed Peer Gateway certificate.

Thin clients send Qdrant/Whisper/TTS traffic to the Provider over HTTPS with a
self-signed post-quantum certificate. Standard clients (httpx, qdrant-client)
reject that unless the certificate is a trust anchor. We pin ONLY the Provider's
post-quantum certificate in ``peer-ca.pem`` (no legacy classical roots) and point
``SSL_CERT_FILE`` at it (via ``peer.env``).

The certificate is verified against the SHA-256 fingerprint the Provider reports
during pairing (or one given explicitly), and verified to use a post-quantum
signature key (ML-DSA / SLH-DSA), so swapped or classical certs are refused.
"""

from __future__ import annotations

import hashlib
import os
import ssl
from pathlib import Path
from urllib.parse import urlparse

from marvinos_common import fleet_roster

PEER_CA_FILE = Path(os.environ.get("MARVINOS_PEER_CA_FILE", "/etc/marvinos/peer-ca.pem"))


class PeerTrustError(RuntimeError):
    pass


def fetch_provider_pem(provider_url: str) -> tuple[str, str]:
    """Return (PEM, sha256-of-DER) for the Provider's TLS certificate (unverified fetch)."""
    parsed = urlparse(provider_url)
    host = parsed.hostname
    if not host:
        raise PeerTrustError(f"invalid provider URL: {provider_url}")
    port = parsed.port or 8443
    try:
        pem = ssl.get_server_certificate((host, port))
    except OSError as exc:
        raise PeerTrustError(f"could not fetch certificate from {host}:{port}: {exc}") from exc
    der = ssl.PEM_cert_to_DER_cert(pem)
    return pem, hashlib.sha256(der).hexdigest()


def tofu_pq_ssl_context(
    provider_url: str,
    *,
    expected_sha256: str | None = None,
    require_fingerprint: bool = True,
) -> ssl.SSLContext:
    """Build a TLS 1.3 SSLContext pinned to ``provider_url``'s PQ certificate for initial join/pairing.

    Refuses classical (RSA/ECDSA) servers even during TOFU bootstrap before ``peer-ca.pem`` exists.
    By default requires ``expected_sha256`` (printed by fleet invite / peer allow) so a MitM
    cannot silently substitute another PQ certificate during join.
    """
    want = (expected_sha256 or "").strip().lower().replace(":", "")
    if require_fingerprint and not want:
        raise PeerTrustError(
            "provider certificate fingerprint required "
            "(pass --fingerprint from the invite/allow output, or --trust-first-use to skip)"
        )
    pem, fp = fetch_provider_pem(provider_url)
    if not fleet_roster.is_pq_cert_pem(pem):
        raise PeerTrustError(
            f"refusing non-post-quantum certificate from {provider_url} (ML-DSA/SLH-DSA required)"
        )
    if want and want != fp:
        raise PeerTrustError(
            f"certificate fingerprint mismatch for {provider_url}: got {fp}, expected {want}"
        )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cadata=pem)
    return ctx


def pin_provider_ca(
    provider_url: str,
    expected_sha256: str | None = None,
    ca_file: Path | None = None,
) -> tuple[Path, str]:
    """Write the PQ-only trust bundle for ``provider_url``. Returns (path, fingerprint).

    Raises PeerTrustError if the presented certificate is not post-quantum or
    does not match ``expected_sha256``.
    """
    pem, fp = fetch_provider_pem(provider_url)
    if expected_sha256 and fp != expected_sha256.strip().lower().replace(":", ""):
        raise PeerTrustError(
            f"certificate fingerprint mismatch for {provider_url}: "
            f"got {fp}, expected {expected_sha256}"
        )
    if not fleet_roster.is_pq_cert_pem(pem):
        raise PeerTrustError(
            f"refusing non-post-quantum certificate from {provider_url} (ML-DSA/SLH-DSA required)"
        )
    target = ca_file or PEER_CA_FILE
    if not pem.endswith("\n"):
        pem += "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(pem, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    return target, fp


def trust_env_lines(ca_file: Path | None = None) -> list[str]:
    """peer.env lines that make httpx/qdrant-client trust the pinned Provider."""
    path = str(ca_file or PEER_CA_FILE)
    return [
        f"SSL_CERT_FILE={path}",
        f"REQUESTS_CA_BUNDLE={path}",
    ]
