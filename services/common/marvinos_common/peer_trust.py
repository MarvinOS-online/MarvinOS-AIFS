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
import ipaddress
import os
import ssl
from pathlib import Path
from urllib.parse import urlparse

from marvinos_common import fleet_roster

PEER_CA_FILE = Path(os.environ.get("MARVINOS_PEER_CA_FILE", "/etc/marvinos/peer-ca.pem"))
OPENSSL_PQ_CONF = Path(os.environ.get("MARVINOS_OPENSSL_CONF", "/etc/marvinos/openssl-pq.cnf"))
# Hybrid ML-KEM groups (OpenSSL 3.5+). Classical-only KEX is refused unless
# MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1 for break-glass on ancient OpenSSL.
DEFAULT_PQ_TLS_GROUPS = "X25519MLKEM768:SecP256r1MLKEM768:MLKEM768"


class PeerTrustError(RuntimeError):
    pass


def pq_tls_groups() -> str:
    raw = (os.environ.get("MARVINOS_TLS_GROUPS") or "").strip()
    if raw:
        return raw
    if os.environ.get("MARVINOS_TLS_ALLOW_CLASSICAL_KEX", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return f"{DEFAULT_PQ_TLS_GROUPS}:X25519:P-256"
    return DEFAULT_PQ_TLS_GROUPS


def mlkem_groups_available() -> bool:
    """True when the host OpenSSL advertises an ML-KEM TLS 1.3 group."""
    try:
        out = __import__("subprocess").run(
            ["openssl", "list", "-tls-groups", "-tls1_3"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except (OSError, __import__("subprocess").TimeoutExpired):
        return False
    blob = f"{out.stdout}\n{out.stderr}".upper()
    return "MLKEM" in blob or "ML-KEM" in blob


def classical_kex_allowed() -> bool:
    """True when operator set break-glass ``MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1``."""
    return (os.environ.get("MARVINOS_TLS_ALLOW_CLASSICAL_KEX") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def require_mlkem_or_break_glass(*, role: str = "full") -> None:
    """Refuse startup/setup when hybrid ML-KEM is missing unless break-glass is set.

    ``role`` is informational (``full`` / ``gateway`` / ``web`` / ``thin``). Thin
    clients may call with ``role="thin"`` and only warn — they speak to a provider
    rather than terminating TLS for the fleet.
    """
    if mlkem_groups_available():
        return
    if classical_kex_allowed():
        return
    if (role or "").strip().lower() == "thin":
        return
    raise PeerTrustError(
        "OpenSSL on this host does not advertise ML-KEM TLS groups. "
        "Hybrid ML-KEM is required on full nodes. Upgrade to OpenSSL 3.5+ "
        "(Debian 13), or set MARVINOS_TLS_ALLOW_CLASSICAL_KEX=1 for break-glass "
        "classical key exchange."
    )


def apply_pq_tls_groups(ctx: ssl.SSLContext) -> bool:
    """Ensure PQ TLS defaults for ``ctx`` (TLS 1.3 floor + OPENSSL_CONF groups).

    Group lists are applied via ``OPENSSL_CONF`` (``openssl-pq.cnf``) because
    CPython's ``ssl.SSLContext`` does not expose ``SSL_CTX_set1_groups_list``.
    This helper still floors the client context at TLS 1.3 and points
    ``OPENSSL_CONF`` at the MarvinOS PQ config when present.
    """
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ensure_openssl_pq_conf_env()
    # Returning whether ML-KEM groups exist on this host (config is advisory until
    # a new SSL_CTX is created under OPENSSL_CONF — servers/units set it at start).
    return mlkem_groups_available()


def ensure_openssl_pq_conf_env() -> Path | None:
    """Point OPENSSL_CONF at MarvinOS PQ TLS defaults when the file exists."""
    path = OPENSSL_PQ_CONF
    if not path.is_file():
        return None
    # Do not clobber an operator-provided OPENSSL_CONF that already points elsewhere.
    current = (os.environ.get("OPENSSL_CONF") or "").strip()
    if current and Path(current).resolve() != path.resolve():
        return Path(current)
    os.environ["OPENSSL_CONF"] = str(path)
    return path


def server_tls_context(
    certfile: str | Path,
    keyfile: str | Path,
    *,
    require_mlkem: bool = True,
    role: str = "gateway",
) -> ssl.SSLContext:
    """TLS 1.3-only server context for uvicorn Peer Gateway / Web Console.

    Raises ``PeerTrustError`` when ML-KEM is unavailable and break-glass is not set
    (unless ``require_mlkem=False``).
    """
    ensure_openssl_pq_conf_env()
    if require_mlkem:
        require_mlkem_or_break_glass(role=role)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(certfile=str(certfile), keyfile=str(keyfile))
    return ctx


# Ensure conf is visible early for processes that import this module at startup.
ensure_openssl_pq_conf_env()


def _peer_port() -> int:
    try:
        return int(os.environ.get("MARVINOS_PEER_PORT", "8443") or "8443")
    except ValueError:
        return 8443


def _known_join_hosts() -> set[str]:
    """Hosts already present in the fleet roster or peer-links registry."""
    hosts: set[str] = set()
    try:
        for m in fleet_roster.load_members(active_only=False):
            for key in ("url", "name"):
                raw = str(m.get(key) or "").strip()
                if not raw:
                    continue
                parsed = urlparse(raw if "://" in raw else f"https://{raw}")
                host = (parsed.hostname or "").lower()
                if host:
                    hosts.add(host)
                elif key == "name" and "." in raw and " " not in raw:
                    hosts.add(raw.lower())
    except Exception:
        pass
    try:
        from marvinos_common import peer_links

        for link in peer_links.load_links(include_legacy=True):
            raw = str(link.get("url") or "").strip()
            if not raw:
                continue
            parsed = urlparse(raw if "://" in raw else f"https://{raw}")
            host = (parsed.hostname or "").lower()
            if host:
                hosts.add(host)
    except Exception:
        pass
    return hosts


def assert_join_target_allowed(url: str) -> str:
    """SSRF guard for peer/fleet join: https + peer port + private/fleet host.

    Allowed hosts: loopback, RFC1918/ULA private (not link-local/metadata),
    ``*.marvinos.online``, or a host already listed in the fleet roster /
    peer-links. Returns a normalized ``https://host:port`` base URL.
    """
    raw = (url or "").strip().rstrip("/")
    if not raw:
        raise PeerTrustError("join URL required")
    if "://" not in raw:
        raw = f"https://{raw}:{_peer_port()}"
    parsed = urlparse(raw)
    if (parsed.scheme or "").lower() != "https":
        raise PeerTrustError("join URL must use https")
    if parsed.username or parsed.password:
        raise PeerTrustError("join URL must not include credentials")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise PeerTrustError("join URL must be an origin only (no path/query)")
    host = (parsed.hostname or "").lower()
    if not host:
        raise PeerTrustError("join URL missing host")
    expect_port = _peer_port()
    port = parsed.port or 443
    if port != expect_port:
        raise PeerTrustError(f"join URL port must be {expect_port}")

    allowed = False
    if host in {"localhost", "127.0.0.1", "::1"}:
        allowed = True
    elif host.endswith(".marvinos.online"):
        allowed = True
    else:
        try:
            ip = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            ip = None
        if ip is not None:
            if ip.is_loopback:
                allowed = True
            elif ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                raise PeerTrustError(f"join host not allowed (link-local/metadata): {host}")
            elif ip.is_private:
                # RFC1918 / unique-local; excludes CGNAT-ish public and link-local.
                allowed = True
            else:
                raise PeerTrustError(f"join host not allowed (public IP): {host}")

    if not allowed and host in _known_join_hosts():
        allowed = True
    if not allowed:
        raise PeerTrustError(
            f"join host not allowed: {host} "
            "(need private/loopback, *.marvinos.online, or an existing fleet/peer link)"
        )
    # Prefer bracketed form for IPv6 literals in the returned URL.
    if ":" in host and not host.startswith("["):
        try:
            ipaddress.IPv6Address(host)
            host_out = f"[{host}]"
        except ValueError:
            host_out = host
    else:
        host_out = host
    return f"https://{host_out}:{port}"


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
    apply_pq_tls_groups(ctx)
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
