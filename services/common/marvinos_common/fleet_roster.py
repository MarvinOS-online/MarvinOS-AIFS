"""Fleet Group CA, signed membership roster, and zero-parent discovery.

A MarvinOS Fleet Group replaces pairwise parent/child pairings with a peer-to-peer
group governed by a post-quantum ML-DSA cluster root (NIST FIPS 204):

  - ``ca.pub`` (cluster root public key) is pinned on every enrolled node.
  - The matching private root (``ca.key`` / ``MARVINOS_FLEET_ROOT_KEY``) is an
    **offline ceremony key**: it is required only to enroll, revoke, or re-bind
    membership. It must not be left on ordinary thick nodes after ``root seal``.
  - Thick and thin nodes do **not** receive the root private key on join.
  - Day-to-day serving (Ollama/Qdrant/Whisper/TTS, token auth, sync) needs only the
    last root-signed ``roster.json`` — a single surviving thick host stays up.
  - Each member has a bearer token (SHA-256 in the roster). Hot-path auth does not
    need the root private key.
  - Active thick ``cert_pem`` values from a root-signed roster rebuild ``peer-ca.pem``
    (TLS 1.3 clients; hybrid ML-KEM via OpenSSL ``OPENSSL_CONF`` / openssl-pq.cnf).
    Peer gossip cannot mint trust without a root signature.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_ROSTER_CACHE: tuple[float, tuple, dict[str, Any] | None] | None = None
_NODE_CACHE: tuple[float, tuple, dict[str, Any] | None] | None = None
_SSL_CTX_CACHE: tuple[tuple, ssl.SSLContext] | None = None
_CACHE_TTL = 2.0

PQ_CA_ALGORITHM = os.environ.get("MARVINOS_PQ_SIG_ALG", "ML-DSA-87").strip() or "ML-DSA-87"
# Membership documents signed under the offline-root model.
ROSTER_FORMAT = 2
# NIST FIPS 204 (ML-DSA: 0x11..0x13) and FIPS 205 (SLH-DSA: 0x14..0x1f) OID prefix.
_PQ_SIG_OID_PREFIX = b"\x06\x09\x60\x86\x48\x01\x65\x03\x04\x03"


class FleetRosterError(RuntimeError):
    """Raised when fleet CA/roster operations or verification fail."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fleet_dir() -> Path:
    return Path(os.environ.get("MARVINOS_FLEET_DIR", "/etc/marvinos/fleet"))


def ca_key_file() -> Path:
    """Path to the cluster root private key when present for a ceremony."""
    override = (os.environ.get("MARVINOS_FLEET_ROOT_KEY") or "").strip()
    if override:
        return Path(override)
    return fleet_dir() / "ca.key"


def ca_pub_file() -> Path:
    """Pinned cluster root public key (all enrolled nodes)."""
    return fleet_dir() / "ca.pub"


def node_file() -> Path:
    return fleet_dir() / "node.json"


def roster_file() -> Path:
    return fleet_dir() / "roster.json"


def blocked_peers_file() -> Path:
    """Local emergency untrust list (does not require root; not fleet-wide)."""
    return fleet_dir() / "blocked_peers.json"


def peer_ca_bundle_file() -> Path:
    return Path(os.environ.get("MARVINOS_PEER_CA_FILE", "/etc/marvinos/peer-ca.pem"))


def resolve_root_key_pem() -> str:
    """Return cluster root private key PEM if available for a membership ceremony."""
    path = ca_key_file()
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _norm_base(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    p = urlparse(raw)
    host = (p.hostname or "").lower()
    if not host:
        return ""
    port = p.port or (443 if p.scheme == "https" else 80)
    scheme = p.scheme or "https"
    return f"{scheme}://{host}:{port}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def canonical_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("utf-8")


def _atomic_write(path: Path, text: str, mode: int, *, marvinos_group: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    if marvinos_group:
        try:
            import grp

            gid = grp.getgrnam("marvinos").gr_gid
            os.chown(tmp, 0, gid)
        except Exception:
            pass
    os.replace(tmp, path)


def _invalidate_caches() -> None:
    global _ROSTER_CACHE, _NODE_CACHE, _SSL_CTX_CACHE
    with _CACHE_LOCK:
        _ROSTER_CACHE = None
        _NODE_CACHE = None
        _SSL_CTX_CACHE = None


def _file_stamp(path: Path) -> tuple:
    try:
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), 0, 0)


# ---------------------------------------------------------------------------
# Post-quantum ML-DSA Fleet CA via /usr/bin/openssl (zero extra Python deps)
# ---------------------------------------------------------------------------


def is_pq_pubkey_pem(pub_pem: str) -> bool:
    """True only if ``pub_pem`` encodes a NIST FIPS 204/205 (ML-DSA / SLH-DSA) key."""
    lines = [ln.strip() for ln in (pub_pem or "").splitlines() if ln.strip() and not ln.strip().startswith("-----")]
    if not lines:
        return False
    try:
        der = base64.b64decode("".join(lines), validate=True)
    except Exception:
        return False
    head = der[:32]
    pos = head.find(_PQ_SIG_OID_PREFIX)
    if pos < 0 or pos + len(_PQ_SIG_OID_PREFIX) >= len(head):
        return False
    suffix = head[pos + len(_PQ_SIG_OID_PREFIX)]
    return 0x11 <= suffix <= 0x1F


def is_pq_cert_pem(cert_pem: str) -> bool:
    """True only if ``cert_pem`` carries a post-quantum (ML-DSA / SLH-DSA) public key."""
    if not (cert_pem or "").strip():
        return False
    try:
        res = subprocess.run(
            ["openssl", "x509", "-noout", "-pubkey"],
            input=cert_pem,
            capture_output=True,
            text=True,
            check=True,
        )
        return is_pq_pubkey_pem(res.stdout)
    except (OSError, subprocess.CalledProcessError):
        return False


def generate_ca_keypair(algorithm: str | None = None) -> tuple[str, str]:
    """Generate a new post-quantum Fleet CA keypair, returning ``(priv_pem, pub_pem)``."""
    alg = (algorithm or PQ_CA_ALGORITHM).strip() or "ML-DSA-87"
    with tempfile.TemporaryDirectory(prefix="marvinos-ca-") as tmp:
        d = Path(tmp)
        key_p = d / "ca.key"
        pub_p = d / "ca.pub"
        try:
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", alg, "-out", str(key_p)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["openssl", "pkey", "-in", str(key_p), "-pubout", "-out", str(pub_p)],
                check=True,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise FleetRosterError(f"openssl {alg} keygen failed: {exc}") from exc
        pub_pem = pub_p.read_text(encoding="utf-8")
        if not is_pq_pubkey_pem(pub_pem):
            raise FleetRosterError(f"CA algorithm {alg!r} is not post-quantum (ML-DSA/SLH-DSA required)")
        return key_p.read_text(encoding="utf-8"), pub_pem


def sign_payload(payload: dict[str, Any], ca_key_pem: str) -> str:
    """Sign ``payload`` canonically with post-quantum ML-DSA private key PEM; returns base64."""
    if not ca_key_pem.strip():
        raise FleetRosterError("Missing Fleet CA private key")
    data = canonical_bytes(payload)
    with tempfile.TemporaryDirectory(prefix="marvinos-sign-") as tmp:
        d = Path(tmp)
        key_p = d / "ca.key"
        msg_p = d / "msg.bin"
        sig_p = d / "msg.sig"
        key_p.write_text(ca_key_pem, encoding="utf-8")
        os.chmod(key_p, 0o600)
        msg_p.write_bytes(data)
        try:
            subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-sign",
                    "-inkey",
                    str(key_p),
                    "-rawin",
                    "-in",
                    str(msg_p),
                    "-out",
                    str(sig_p),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise FleetRosterError(f"openssl ML-DSA sign failed: {exc}") from exc
        return base64.b64encode(sig_p.read_bytes()).decode("ascii")


def verify_payload(payload: dict[str, Any], signature_b64: str, ca_pub_pem: str) -> bool:
    """Verify a post-quantum ML-DSA base64 signature over ``payload`` using ``ca_pub_pem``."""
    if not signature_b64 or not ca_pub_pem.strip():
        return False
    if not is_pq_pubkey_pem(ca_pub_pem):
        return False
    try:
        sig_raw = base64.b64decode(signature_b64.encode("ascii"), validate=True)
    except Exception:
        return False
    if len(sig_raw) < 1000:
        return False
    data = canonical_bytes(payload)
    with tempfile.TemporaryDirectory(prefix="marvinos-verify-") as tmp:
        d = Path(tmp)
        pub_p = d / "ca.pub"
        msg_p = d / "msg.bin"
        sig_p = d / "msg.sig"
        pub_p.write_text(ca_pub_pem, encoding="utf-8")
        msg_p.write_bytes(data)
        sig_p.write_bytes(sig_raw)
        try:
            res = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-inkey",
                    str(pub_p),
                    "-rawin",
                    "-in",
                    str(msg_p),
                    "-sigfile",
                    str(sig_p),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            return res.returncode == 0
        except OSError:
            return False


def verify_signed_roster(
    signed_roster: dict[str, Any], ca_pub_pem: str | None = None
) -> bool:
    """Validate structure and post-quantum ML-DSA signature of a roster envelope."""
    if not isinstance(signed_roster, dict):
        return False
    payload = signed_roster.get("payload")
    sig = str(signed_roster.get("signature") or "")
    if not isinstance(payload, dict) or not sig:
        return False
    if not str(payload.get("fleet_id") or "").strip():
        return False
    try:
        ver = int(payload.get("version") or 0)
    except (TypeError, ValueError):
        return False
    if ver < 1 or not isinstance(payload.get("members"), list):
        return False
    pub = ca_pub_pem
    if pub is None:
        pf = ca_pub_file()
        if not pf.is_file():
            return False
        try:
            pub = pf.read_text(encoding="utf-8")
        except OSError:
            return False
    return verify_payload(payload, sig, pub)


def sign_roster_payload(payload: dict[str, Any], ca_key_pem: str | None = None) -> dict[str, Any]:
    key = ca_key_pem if ca_key_pem is not None else resolve_root_key_pem()
    if not (key or "").strip():
        raise FleetRosterError(
            "Cluster root private key required for membership changes "
            "(unlock with: sudo marvinos-peer fleet root unlock --key <backup>)"
        )
    payload = dict(payload)
    payload["format"] = ROSTER_FORMAT
    sig = sign_payload(payload, key)
    return {"payload": payload, "signature": sig}


# ---------------------------------------------------------------------------
# Fast cached readers
# ---------------------------------------------------------------------------


def _hydrate_node_token(node: dict[str, Any]) -> dict[str, Any]:
    """Load fleet bearer from secrets store; migrate legacy inline token if needed."""
    from marvinos_common import secrets_store

    out = dict(node)
    inline = str(out.get("token") or "").strip()
    try:
        token = secrets_store.resolve_token(
            inline=inline,
            token_file=out.get("token_file"),
            secret_name="fleet-node.token",
        )
    except OSError:
        token = inline
    if inline and token == inline:
        try:
            secrets_store.migrate_inline_token(secret_name="fleet-node.token", inline=inline)
            # Rewrite node.json without the plaintext token (keep a path hint).
            redacted = dict(out)
            redacted.pop("token", None)
            redacted["token_file"] = str(secrets_store.secret_path("fleet-node.token"))
            _atomic_write(node_file(), json.dumps(redacted, indent=2, sort_keys=True) + "\n", 0o640)
            out = redacted
        except Exception:
            pass
    if token:
        out["token"] = token
    return out


def _persist_node(node: dict[str, Any]) -> dict[str, Any]:
    """Write node.json with bearer moved into the secrets store."""
    from marvinos_common import secrets_store

    out = dict(node)
    token = str(out.get("token") or "").strip()
    if token:
        try:
            secrets_store.migrate_inline_token(secret_name="fleet-node.token", inline=token)
            out.pop("token", None)
            out["token_file"] = str(secrets_store.secret_path("fleet-node.token"))
        except Exception:
            pass
    _atomic_write(node_file(), json.dumps(out, indent=2, sort_keys=True) + "\n", 0o640)
    # Return in-memory form that still carries the token for the caller.
    if token:
        out["token"] = token
    return out


def load_node() -> dict[str, Any] | None:
    global _NODE_CACHE
    path = node_file()
    stamp = _file_stamp(path)
    now = time.monotonic()
    with _CACHE_LOCK:
        if _NODE_CACHE and _NODE_CACHE[1] == stamp and now - _NODE_CACHE[0] < _CACHE_TTL:
            return dict(_NODE_CACHE[2]) if _NODE_CACHE[2] else None
    data: dict[str, Any] | None = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("node_id") and raw.get("fleet_id"):
                data = _hydrate_node_token(raw)
        except (OSError, ValueError):
            data = None
    with _CACHE_LOCK:
        _NODE_CACHE = (now, stamp, dict(data) if data else None)
    return dict(data) if data else None


def load_roster() -> dict[str, Any] | None:
    """Load the on-disk roster only if its ML-DSA signature still verifies.

    Network ingest (``merge_signed_roster`` / ``install_joined_fleet``) already
    verifies before write. This closes the separate trust boundary at hot-path
    read / restart: a locally rewritten ``roster.json`` with a broken signature
    must not admit peers, seed ``peer-ca.pem``, or drive routing.
    """
    global _ROSTER_CACHE
    path = roster_file()
    stamp = _file_stamp(path)
    now = time.monotonic()
    with _CACHE_LOCK:
        if _ROSTER_CACHE and _ROSTER_CACHE[1] == stamp and now - _ROSTER_CACHE[0] < _CACHE_TTL:
            return json.loads(json.dumps(_ROSTER_CACHE[2])) if _ROSTER_CACHE[2] else None
    data: dict[str, Any] | None = None
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
                # Fail closed: missing/unreadable ca.pub or bad signature → no roster.
                if verify_signed_roster(raw):
                    data = raw
        except (OSError, ValueError):
            data = None
    with _CACHE_LOCK:
        _ROSTER_CACHE = (now, stamp, json.loads(json.dumps(data)) if data else None)
    return json.loads(json.dumps(data)) if data else None


def is_fleet_member() -> bool:
    return load_node() is not None and load_roster() is not None


def has_ca_key() -> bool:
    """True when the cluster root private key is available for a ceremony.

    After ``fleet root seal``, ordinary thick nodes return False and can still
    serve the fleet; they cannot enroll/revoke until the root is unlocked again.
    """
    return bool(resolve_root_key_pem().strip())


def has_root_key() -> bool:
    return has_ca_key()


def load_blocked_peers() -> set[str]:
    path = blocked_peers_file()
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw.get("blocked") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return set()
        return {str(x).strip().lower() for x in items if str(x).strip()}
    except (OSError, ValueError):
        return set()


def block_peer_locally(target: str) -> bool:
    """Emergency local untrust (no root). Survives until unblock or root revoke propagates."""
    t = (target or "").strip().lower()
    if not t:
        return False
    blocked = load_blocked_peers()
    if t in blocked:
        return False
    blocked.add(t)
    _atomic_write(
        blocked_peers_file(),
        json.dumps({"blocked": sorted(blocked), "updated_at": _utc_now()}, indent=2) + "\n",
        0o640,
    )
    _invalidate_caches()
    rebuild_fleet_ca_bundle()
    return True


def unblock_peer_locally(target: str) -> bool:
    t = (target or "").strip().lower()
    blocked = load_blocked_peers()
    if t not in blocked:
        return False
    blocked.discard(t)
    _atomic_write(
        blocked_peers_file(),
        json.dumps({"blocked": sorted(blocked), "updated_at": _utc_now()}, indent=2) + "\n",
        0o640,
    )
    _invalidate_caches()
    rebuild_fleet_ca_bundle()
    return True


def _member_is_locally_blocked(m: dict[str, Any]) -> bool:
    blocked = load_blocked_peers()
    if not blocked:
        return False
    keys = {
        str(m.get("node_id") or "").lower(),
        str(m.get("name") or "").lower(),
        str(m.get("url") or "").lower(),
        (urlparse(str(m.get("url") or "")).hostname or "").lower(),
    }
    return any(k and k in blocked for k in keys)


def my_node_id() -> str:
    node = load_node()
    return str(node.get("node_id") or "") if node else ""


def my_fleet_token() -> str:
    node = load_node()
    if not node:
        return ""
    tok = str(node.get("token") or "").strip()
    if tok:
        return tok
    from marvinos_common import secrets_store

    return secrets_store.read_secret("fleet-node.token")


def my_collection() -> str:
    node = load_node()
    return str(node.get("collection") or "") if node else ""


def load_members(*, role: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
    roster = load_roster()
    if not roster:
        return []
    members = (roster.get("payload") or {}).get("members") or []
    out: list[dict[str, Any]] = []
    for m in members:
        if not isinstance(m, dict):
            continue
        if active_only and str(m.get("status") or "active") != "active":
            continue
        if active_only and _member_is_locally_blocked(m):
            continue
        if role and str(m.get("role") or "") != role:
            continue
        out.append(dict(m))
    return out


def active_thick_members(*, exclude_self: bool = True) -> list[dict[str, Any]]:
    me = my_node_id()
    out: list[dict[str, Any]] = []
    for m in load_members(role="thick", active_only=True):
        if exclude_self and me and str(m.get("node_id") or "") == me:
            continue
        if str(m.get("url") or "").strip():
            out.append(m)
    return out


def authenticate_fleet_token(token: str) -> dict[str, Any] | None:
    """Fast hot-path authentication against the locally verified roster."""
    if not token:
        return None
    digest = hash_token(token)
    for m in load_members(active_only=True):
        expected = str(m.get("token_sha256") or "")
        if expected and secrets.compare_digest(expected, digest):
            out = dict(m)
            out["peer_id"] = str(m.get("node_id") or "")
            out["fleet_auth"] = True
            return out
    return None


def fleet_links_for_self() -> list[dict[str, Any]]:
    """Return outgoing peer_links-compatible dicts for every other active thick node."""
    node = load_node()
    if not node:
        return []
    my_tok = str(node.get("token") or "")
    my_col = str(node.get("collection") or "")
    if not my_tok:
        return []
    links: list[dict[str, Any]] = []
    for m in active_thick_members(exclude_self=True):
        url = _norm_base(str(m.get("url") or ""))
        if not url:
            continue
        links.append(
            {
                "peer_id": str(m.get("node_id") or ""),
                "name": str(m.get("name") or urlparse(url).hostname or url),
                "url": url,
                "token": my_tok,
                "collection": my_col,
                "cert_sha256": str(m.get("cert_sha256") or ""),
                "enabled": True,
                "use_gpu": True,
                "fleet": True,
                "role": "thick",
            }
        )
    return links


# ---------------------------------------------------------------------------
# Multi-provider TLS trust bundle
# ---------------------------------------------------------------------------


def cert_pem_and_fingerprint(cert_path: Path) -> tuple[str, str]:
    if not cert_path.is_file():
        return "", ""
    try:
        pem = cert_path.read_text(encoding="utf-8")
        der = ssl.PEM_cert_to_DER_cert(pem)
        return pem.strip() + "\n", hashlib.sha256(der).hexdigest()
    except Exception:
        return "", ""


def rebuild_fleet_ca_bundle(ca_bundle_path: Path | None = None) -> Path | None:
    """Write ONLY active thick nodes' post-quantum TLS certs into peer-ca.pem."""
    thick = load_members(role="thick", active_only=True)
    pems: list[str] = []
    seen_fps: set[str] = set()
    for m in thick:
        pem = str(m.get("cert_pem") or "").strip()
        if not pem:
            continue
        try:
            der = ssl.PEM_cert_to_DER_cert(pem)
            fp = hashlib.sha256(der).hexdigest()
            expected_fp = str(m.get("cert_sha256") or "").strip().lower()
            if expected_fp and fp != expected_fp:
                continue
            if not is_pq_cert_pem(pem):
                continue
            if fp not in seen_fps:
                seen_fps.add(fp)
                pems.append(pem + "\n")
        except Exception:
            continue
    target = ca_bundle_path or peer_ca_bundle_file()
    if not pems:
        return None
    _atomic_write(target, "\n".join(pems), 0o644, marvinos_group=False)
    _invalidate_caches()
    return target


def _link_cert_sha256(base_url: str) -> str:
    """Fingerprint from peer-links for a gateway base, if recorded."""
    try:
        from marvinos_common import peer_links

        want = _norm_base(base_url)
        for link in peer_links.load_links(include_legacy=True):
            if _norm_base(str(link.get("url") or "")) != want:
                continue
            fp = str(link.get("cert_sha256") or "").strip().lower().replace(":", "")
            if fp:
                return fp
    except Exception:
        pass
    return ""


def peer_ssl_verify(url: str = "") -> ssl.SSLContext | bool:
    """Return a strict TLS 1.3 verification context for Fleet / peer HTTPS.

    Never returns ``False`` (httpx verify-disabled) for ``https://`` URLs.
    Fleet thick members use ``peer-ca.pem`` (ML-DSA leaves + hostname check).
    All other HTTPS targets get a sticky leaf pin (optional peer-links fingerprint).
    """
    global _SSL_CTX_CACHE
    raw = (url or "").strip()
    if not raw.lower().startswith("https://"):
        return True

    from marvinos_common.peer_trust import apply_pq_tls_groups, ensure_openssl_pq_conf_env

    ensure_openssl_pq_conf_env()

    base = _norm_base(raw.split("/peer", 1)[0] if "/peer" in raw else raw)
    bundle = peer_ca_bundle_file()
    thick_urls = {
        _norm_base(str(m.get("url") or ""))
        for m in load_members(role="thick", active_only=True)
        if m.get("cert_pem") and m.get("url")
    }
    use_bundle = bool(bundle.is_file()) and (not thick_urls or base in thick_urls)

    if use_bundle:
        stamp = _file_stamp(bundle)
        with _CACHE_LOCK:
            if _SSL_CTX_CACHE and _SSL_CTX_CACHE[0] == stamp:
                return _SSL_CTX_CACHE[1]
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(cafile=str(bundle))
            apply_pq_tls_groups(ctx)
        except (OSError, ssl.SSLError):
            use_bundle = False
        else:
            with _CACHE_LOCK:
                _SSL_CTX_CACHE = (stamp, ctx)
            return ctx

    # Non-roster / missing bundle: sticky leaf pin — never verify=False.
    from marvinos_common.ollama_client import lan_https_ssl_context

    expected = _link_cert_sha256(base)
    try:
        return lan_https_ssl_context(
            raw if "://" in raw else base,
            expected_sha256=expected or None,
            enforce_expiry=False,
        )
    except (OSError, TimeoutError, ssl.SSLError, ValueError):
        # Host unreachable for TOFU (offline peer / test fake DNS). Return a
        # fail-closed TLS 1.3 context with no trust anchors — never verify=False.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        apply_pq_tls_groups(ctx)
        return ctx


# ---------------------------------------------------------------------------
# Mutations (init, add/update, revoke, join install, signed merge)
# ---------------------------------------------------------------------------


def _collection_for_node(node_id: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", node_id)[:32]
    return f"marvinos_{safe}"


def init_fleet(
    *,
    name: str,
    url: str,
    cert_pem: str = "",
    cert_sha256: str = "",
    node_id: str = "",
    collection: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Initialize a new Fleet Group on this thick node."""
    norm_url = _norm_base(url)
    if not norm_url:
        raise FleetRosterError("A reachable thick-node URL (e.g. https://host:8443) is required")
    if "BEGIN CERTIFICATE" in cert_pem and not is_pq_cert_pem(cert_pem):
        raise FleetRosterError("Thick node TLS certificate must use a post-quantum signature key (ML-DSA/SLH-DSA)")
    with _LOCK:
        if not force and roster_file().is_file():
            raise FleetRosterError(
                f"Fleet already initialized at {roster_file()}; pass force=True to re-initialize"
            )
        priv_pem, pub_pem = generate_ca_keypair()
        fleet_id = secrets.token_hex(8)
        nid = (node_id or "").strip() or secrets.token_hex(6)
        col = (collection or "").strip() or _collection_for_node(nid)
        token = secrets.token_urlsafe(32)
        now = _utc_now()

        member = {
            "node_id": nid,
            "name": (name or urlparse(norm_url).hostname or nid).strip(),
            "role": "thick",
            "url": norm_url,
            "collection": col,
            "cert_sha256": cert_sha256.strip().lower(),
            "cert_pem": cert_pem.strip() + "\n" if cert_pem.strip() else "",
            "token_sha256": hash_token(token),
            "status": "active",
            "added_at": now,
            "updated_at": now,
        }
        payload = {
            "fleet_id": fleet_id,
            "format": ROSTER_FORMAT,
            "version": 1,
            "updated_at": now,
            "members": [member],
        }
        signed = sign_roster_payload(payload, priv_pem)
        node = {
            "fleet_id": fleet_id,
            "node_id": nid,
            "name": member["name"],
            "role": "thick",
            "url": norm_url,
            "collection": col,
            "token": token,
            "cert_sha256": member["cert_sha256"],
            "created_at": now,
        }

        _atomic_write(ca_key_file(), priv_pem, 0o660)
        try:
            import grp

            gid = grp.getgrnam("marvinos").gr_gid
            os.chown(fleet_dir(), 0, gid)
            os.chmod(fleet_dir(), 0o2770)
        except OSError:
            pass
        _atomic_write(ca_pub_file(), pub_pem, 0o644)
        node = _persist_node(node)
        _atomic_write(roster_file(), json.dumps(signed, indent=2, sort_keys=True) + "\n", 0o640)
        _invalidate_caches()
        rebuild_fleet_ca_bundle()
        return {"node": node, "roster": signed}


def add_or_update_member(
    *,
    node_id: str,
    name: str,
    role: str,
    token_sha256: str,
    url: str = "",
    collection: str = "",
    cert_sha256: str = "",
    cert_pem: str = "",
) -> dict[str, Any]:
    """Add or update a member in the roster and re-sign (thick node only)."""
    role_clean = role.strip().lower()
    if role_clean not in {"thick", "thin"}:
        raise FleetRosterError(f"Invalid role: {role!r}")
    norm_url = _norm_base(url) if url else ""
    if role_clean == "thick" and not norm_url:
        raise FleetRosterError("Thick member requires a gateway URL")
    if "BEGIN CERTIFICATE" in cert_pem and not is_pq_cert_pem(cert_pem):
        raise FleetRosterError("Thick node TLS certificate must use a post-quantum signature key (ML-DSA/SLH-DSA)")
    with _LOCK:
        current = load_roster()
        if not current:
            raise FleetRosterError("Fleet not initialized on this node")
        payload = json.loads(json.dumps(current["payload"]))
        members: list[dict[str, Any]] = list(payload.get("members") or [])
        now = _utc_now()
        nid = node_id.strip()
        col = (collection or "").strip() or _collection_for_node(nid)

        updated = False
        for m in members:
            if str(m.get("node_id") or "") == nid:
                m.update(
                    {
                        "name": (name or m.get("name") or nid).strip(),
                        "role": role_clean,
                        "url": norm_url or m.get("url", ""),
                        "collection": col,
                        "cert_sha256": cert_sha256.strip().lower() or m.get("cert_sha256", ""),
                        "cert_pem": (
                            cert_pem.strip() + "\n"
                            if cert_pem.strip()
                            else m.get("cert_pem", "")
                        ),
                        "token_sha256": token_sha256 or m.get("token_sha256", ""),
                        "status": "active",
                        "updated_at": now,
                    }
                )
                updated = True
                break
        if not updated:
            members.append(
                {
                    "node_id": nid,
                    "name": (name or nid).strip(),
                    "role": role_clean,
                    "url": norm_url,
                    "collection": col,
                    "cert_sha256": cert_sha256.strip().lower(),
                    "cert_pem": cert_pem.strip() + "\n" if cert_pem.strip() else "",
                    "token_sha256": token_sha256,
                    "status": "active",
                    "added_at": now,
                    "updated_at": now,
                }
            )
        payload["members"] = members
        payload["version"] = int(payload.get("version") or 0) + 1
        payload["updated_at"] = now
        signed = sign_roster_payload(payload)
        _atomic_write(roster_file(), json.dumps(signed, indent=2, sort_keys=True) + "\n", 0o640)
        _invalidate_caches()
        rebuild_fleet_ca_bundle()
        return signed


def _member_matches(m: dict[str, Any], target: str) -> bool:
    t = (target or "").strip().lower()
    if not t:
        return False
    url = str(m.get("url") or "")
    return t in {
        str(m.get("node_id") or "").lower(),
        str(m.get("name") or "").lower(),
        url.lower(),
        (urlparse(url).hostname or "").lower(),
    }


def revoke_member(target: str) -> tuple[dict[str, Any] | None, int]:
    """Revoke matching member(s), bump & re-sign roster (thick node only)."""
    with _LOCK:
        current = load_roster()
        if not current:
            raise FleetRosterError("Fleet not initialized on this node")
        payload = json.loads(json.dumps(current["payload"]))
        members: list[dict[str, Any]] = list(payload.get("members") or [])
        now = _utc_now()
        matched = 0
        for m in members:
            if _member_matches(m, target) and str(m.get("status") or "active") != "revoked":
                m["status"] = "revoked"
                m["updated_at"] = now
                matched += 1
        if not matched:
            return None, 0
        payload["members"] = members
        payload["version"] = int(payload.get("version") or 0) + 1
        payload["updated_at"] = now
        signed = sign_roster_payload(payload)
        _atomic_write(roster_file(), json.dumps(signed, indent=2, sort_keys=True) + "\n", 0o640)
        _invalidate_caches()
        rebuild_fleet_ca_bundle()
        return signed, matched


def install_joined_fleet(
    *,
    node: dict[str, Any],
    ca_pub_pem: str,
    signed_roster: dict[str, Any],
    ca_key_pem: str = "",
) -> None:
    """Persist credentials and verified roster received from ``/peer/fleet/join``.

    The cluster root private key is never written here — even if a legacy server
    still sends ``ca_key``. Thick joiners pin ``ca.pub`` only.
    """
    if not verify_signed_roster(signed_roster, ca_pub_pem):
        raise FleetRosterError("Received fleet roster failed post-quantum ML-DSA signature verification")
    fleet_id = str((signed_roster.get("payload") or {}).get("fleet_id") or "")
    if fleet_id != str(node.get("fleet_id") or ""):
        raise FleetRosterError("Fleet ID mismatch between node identity and roster")
    del ca_key_pem  # intentionally ignored (offline-root model)
    with _LOCK:
        _atomic_write(ca_pub_file(), ca_pub_pem, 0o644)
        # Remove any leftover shared root key from older MarvinOS versions.
        legacy = fleet_dir() / "ca.key"
        if legacy.is_file() and not (os.environ.get("MARVINOS_FLEET_ROOT_KEY") or "").strip():
            try:
                legacy.unlink()
            except OSError:
                pass
        _persist_node(dict(node))
        _atomic_write(
            roster_file(), json.dumps(signed_roster, indent=2, sort_keys=True) + "\n", 0o640
        )
        _invalidate_caches()
        rebuild_fleet_ca_bundle()


def export_root_key(backup_path: Path) -> Path:
    """Copy the ceremony root key to ``backup_path`` (0600). Does not delete the local key."""
    pem = resolve_root_key_pem()
    if not pem.strip():
        raise FleetRosterError("No cluster root private key is available to export")
    backup_path = Path(backup_path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(pem, encoding="utf-8")
    os.chmod(backup_path, 0o600)
    return backup_path


def seal_root_key(*, require_backup: Path | None = None) -> None:
    """Remove the local cluster root private key after an optional backup.

    Ordinary thick nodes should run this after fleet init / migration so compromise
    of the host cannot forge membership.
    """
    local = fleet_dir() / "ca.key"
    if require_backup is not None:
        export_root_key(require_backup)
    if local.is_file():
        # Best-effort shred: overwrite then unlink.
        try:
            size = local.stat().st_size
            with local.open("wb") as fh:
                fh.write(b"\0" * size)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass
        local.unlink(missing_ok=True)
    _invalidate_caches()


def unlock_root_key(key_path: Path) -> Path:
    """Install a backup root key into ``/etc/marvinos/fleet/ca.key`` for a ceremony."""
    src = Path(key_path)
    if not src.is_file():
        raise FleetRosterError(f"Root key file not found: {src}")
    pem = src.read_text(encoding="utf-8")
    if "PRIVATE KEY" not in pem:
        raise FleetRosterError("File does not look like a private key PEM")
    dest = fleet_dir() / "ca.key"
    _atomic_write(dest, pem, 0o660)
    _invalidate_caches()
    return dest


def migrate_roster_to_offline_root_format() -> tuple[bool, str]:
    """Re-sign the local roster as format=2 when the root key is present.

    Safe no-op if already format 2, or if no root key is available (node stays
    read-only for membership until a ceremony unlock).
    """
    roster = load_roster()
    if not roster:
        return False, "no roster"
    payload = dict(roster.get("payload") or {})
    try:
        fmt = int(payload.get("format") or 1)
    except (TypeError, ValueError):
        fmt = 1
    if fmt >= ROSTER_FORMAT:
        return False, f"already format {fmt}"
    if not has_root_key():
        return False, "root key not present (unlock to migrate)"
    payload["format"] = ROSTER_FORMAT
    payload["version"] = int(payload.get("version") or 0) + 1
    payload["updated_at"] = _utc_now()
    signed = sign_roster_payload(payload)
    _atomic_write(roster_file(), json.dumps(signed, indent=2, sort_keys=True) + "\n", 0o640)
    _invalidate_caches()
    rebuild_fleet_ca_bundle()
    return True, f"migrated to format {ROSTER_FORMAT} (version {payload['version']})"


def merge_signed_roster(signed_roster: dict[str, Any]) -> tuple[bool, str]:
    """Verify and install a newer signed roster from a peer.

    Returns ``(updated, reason)``. Rejects bad signatures, foreign fleet IDs, and
    older/equal roster versions (replay/downgrade protection).
    """
    if not ca_pub_file().is_file():
        return False, "no local fleet CA public key"
    if not verify_signed_roster(signed_roster):
        return False, "invalid post-quantum ML-DSA signature"
    incoming_payload = signed_roster["payload"]
    incoming_fid = str(incoming_payload.get("fleet_id") or "")
    incoming_ver = int(incoming_payload.get("version") or 0)

    with _LOCK:
        local = load_roster()
        if local:
            local_payload = local.get("payload") or {}
            local_fid = str(local_payload.get("fleet_id") or "")
            local_ver = int(local_payload.get("version") or 0)
            if local_fid and incoming_fid != local_fid:
                return False, "fleet_id mismatch"
            if incoming_ver <= local_ver:
                return False, f"stale version ({incoming_ver} <= {local_ver})"
        _atomic_write(
            roster_file(), json.dumps(signed_roster, indent=2, sort_keys=True) + "\n", 0o640
        )
        _invalidate_caches()
        rebuild_fleet_ca_bundle()
        return True, f"updated to version {incoming_ver}"
