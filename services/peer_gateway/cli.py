#!/usr/bin/env python3
"""marvinos-peer — manage trusted peer-to-peer GPU/Qdrant sharing."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))
from marvinos_common import desktop_users, fleetworker, fleet_roster, peer_links  # noqa: E402
from marvinos_common.peer_trust import (  # noqa: E402
    PeerTrustError,
    assert_join_target_allowed,
    pin_provider_ca,
    tofu_pq_ssl_context,
    trust_env_lines,
)

PEERS_FILE = Path(os.environ.get("MARVINOS_PEERS_FILE", "/etc/marvinos/peers.json"))
PEER_ENV_FILE = Path(os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env"))
SYSTEM_ENV_FILE = Path("/etc/marvinos/system.env")
TLS_CERT_FILE = Path(os.environ.get("MARVINOS_PEER_TLS_CERT", "/etc/marvinos/peer-tls/cert.pem"))
CONFIG_DIR = Path(os.environ.get("INDEXER_CONFIG_DIR", "/opt/MarvinOS_Data/indexer/config"))


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _load_state() -> dict[str, Any]:
    if not PEERS_FILE.is_file():
        return {"pair_codes": {}, "peers": {}}
    try:
        data = json.loads(PEERS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("pair_codes", {})
            data.setdefault("peers", {})
            return data
    except Exception:
        pass
    return {"pair_codes": {}, "peers": {}}


def _save_state(data: dict[str, Any]) -> None:
    PEERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = PEERS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(PEERS_FILE)


def _cert_fingerprint() -> str:
    if not TLS_CERT_FILE.is_file():
        return ""
    try:
        der = ssl.PEM_cert_to_DER_cert(TLS_CERT_FILE.read_text(encoding="utf-8"))
        return hashlib.sha256(der).hexdigest()
    except Exception:
        return ""


def _read_env_value(path: Path, key: str) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return ""


def cmd_allow(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer allow ...", file=sys.stderr)
        return 1
    state = _load_state()
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part1 = "".join(secrets.choice(alphabet) for _ in range(4))
    part2 = "".join(secrets.choice(alphabet) for _ in range(4))
    code = f"MVO-{part1}-{part2}"
    peer_id = secrets.token_hex(6)
    ttl = max(60, int(args.ttl))
    state.setdefault("pair_codes", {})[code] = {
        "name": args.name or f"peer-{peer_id[:6]}",
        "peer_id": peer_id,
        "created_at": _utc_now(),
        "expires_ts": time.time() + ttl,
    }
    _save_state(state)

    host = args.host or socket.getfqdn()
    port = int(args.port)
    fp = _cert_fingerprint()
    print(f"One-time pairing code (valid {ttl // 60} min): {code}")
    if fp:
        print(f"TLS SHA256: {fp}")
    print("")
    print("Run on the client machine:")
    if fp:
        print(f"  sudo marvinos-peer join https://{host}:{port} --code {code} --fingerprint {fp}")
    else:
        print(f"  sudo marvinos-peer join https://{host}:{port} --code {code}")
    return 0


def cmd_join(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer join ...", file=sys.stderr)
        return 1
    provider = args.provider.rstrip("/")
    if not provider.startswith("http://") and not provider.startswith("https://"):
        provider = f"https://{provider}:8443"
    try:
        provider = assert_join_target_allowed(provider)
    except PeerTrustError as exc:
        print(f"Pairing refused: {exc}", file=sys.stderr)
        return 1

    try:
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=getattr(args, "fingerprint", None),
            require_fingerprint=not bool(getattr(args, "trust_first_use", False)),
        )
    except PeerTrustError as exc:
        print(f"Pairing refused: {exc}", file=sys.stderr)
        return 1

    with httpx.Client(verify=tofu_ctx, timeout=20.0) as client:
        resp = client.post(
            f"{provider}/peer/pair",
            json={"code": args.code.strip().upper(), "client_hostname": socket.gethostname()},
        )
    if resp.status_code != 200:
        print(f"Pairing failed (HTTP {resp.status_code}): {resp.text}", file=sys.stderr)
        return 1
    data = resp.json()
    token = str(data["token"])
    collection = str(data["collection"])
    peer_id = str(data["peer_id"])
    prov_host = str(data.get("provider_hostname") or provider)

    ollama_url = f"{provider}/peer/ollama"
    qdrant_url = f"{provider}/peer/qdrant"
    whisper_url = f"{provider}/peer/whisper"
    tts_url = f"{provider}/peer/tts"
    mode = (_read_env_value(SYSTEM_ENV_FILE, "MARVINOS_MODE") or "full").strip().lower()
    thin = mode == "thin"

    # Every pairing becomes a link in peer-links.json (own token), so a host can use
    # the GPUs of any number of other hosts. peer.env keeps only the *primary*
    # provider: for a thin client the one that serves Qdrant/Whisper/TTS; for a full
    # host the first pairing (legacy compatibility). Extra pairings never overwrite it.
    gpu_only = bool(getattr(args, "gpu_only", False))
    primary = (thin and not gpu_only) or (not thin and not PEER_ENV_FILE.is_file())
    peer_links.upsert_link(
        url=provider,
        token=token,
        peer_id=peer_id,
        name=prov_host,
        collection=collection,
        cert_sha256=str(data.get("cert_sha256") or ""),
        use_gpu=True,
    )

    if primary:
        from marvinos_common import secrets_store

        header = [
            f"# Paired with {prov_host} ({provider}) at {_utc_now()}",
            f"MARVINOS_PEER_ID={peer_id}",
            f"MARVINOS_PEER_URL={provider}",
        ]
        extra: list[str] = []
        if thin:
            # Thin clients route all GPU/vector work through the primary provider.
            # Bearer lives in secrets store; QDRANT_API_KEY is hydrated at runtime.
            extra.extend(
                [
                    f"OLLAMA_BASE_URL={ollama_url}",
                    f"QDRANT_URI={qdrant_url}",
                    f"QDRANT_COLLECTION={collection}",
                    f"MARVINOS_WHISPER_URL={whisper_url}",
                    f"MARVINOS_TTS_URL={tts_url}",
                ]
            )
            # Provider uses a self-signed cert: pin it (fingerprint from the pairing response).
            try:
                ca_path, fp = pin_provider_ca(provider, data.get("cert_sha256"))
            except PeerTrustError as exc:
                print(f"Pairing aborted: {exc}", file=sys.stderr)
                return 1
            extra.extend(trust_env_lines(ca_path))
            print(f"Pinned provider certificate {fp[:16]}... -> {ca_path}")
        else:
            extra.extend(
                [
                    f"# Full mode: local GPU kept; peer Ollama available at {ollama_url}",
                    f"MARVINOS_PEER_OLLAMA_URL={ollama_url}",
                    f"MARVINOS_PEER_COLLECTION={collection}",
                ]
            )
        secrets_store.write_peer_env(
            PEER_ENV_FILE, header_lines=header, token=token, extra_lines=extra
        )
    # The peer's Ollama reaches the services through peer-links.json
    # (config.resolved_extra_ollama_urls); nothing is added to ollama_endpoints.json
    # so that "unlink" fully removes it.
    peer_links.purge_manual_endpoint(provider, CONFIG_DIR)

    # Restart lightweight local services so they pick up peer.env
    units = [
        "marvinos-file-api.service",
        "marvinos-ranker.service",
        "marvinos-context-builder.service",
        "marvinos-indexer.service",
        "marvinos-rag-indexer.service",
        "marvinos-vision-indexer.service",
    ]
    subprocess.run(["systemctl", "restart", *units], check=False)

    print(f"Paired with {prov_host} as peer_id={peer_id} (mode={mode})")
    if thin and primary:
        print(f"  Ollama:     {ollama_url}")
        print(f"  Qdrant:     {qdrant_url} (collection: {collection})")
        print(f"  Whisper:    {whisper_url}")
        print(f"  TTS:        {tts_url}")
    else:
        print(f"  GPU link (fleet extra): {ollama_url}")
        if not thin:
            print("  Local Ollama/Qdrant retained")
    print(f"  Links:      {peer_links.links_file()}  (see: marvinos-peer links)")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    state = _load_state()
    peers = state.get("peers") or {}
    if not peers:
        print("No paired peers.")
        return 0
    for pid, rec in peers.items():
        status = "REVOKED" if rec.get("revoked") else "active"
        print(
            f"{pid}  {rec.get('name', '?'):20s}  {status:7s}  "
            f"collection={rec.get('collection', '?')}  last_seen={rec.get('last_seen', '?')}"
        )
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer revoke ...", file=sys.stderr)
        return 1
    target = args.target.strip()
    state = _load_state()
    peers = state.get("peers") or {}
    matched = 0
    for pid, rec in peers.items():
        if pid == target or rec.get("name") == target:
            rec["revoked"] = True
            matched += 1
    if not matched:
        print(f"No peer matching '{target}'", file=sys.stderr)
        return 1
    _save_state(state)
    print(f"Revoked {matched} peer(s) matching '{target}'.")
    return 0


def cmd_secrets_migrate(_args: argparse.Namespace) -> int:
    """Move inline peer/fleet tokens into /etc/marvinos/secrets (0600)."""
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer secrets migrate", file=sys.stderr)
        return 1
    from marvinos_common import secrets_store

    changed = []
    if secrets_store.migrate_peer_env_file(PEER_ENV_FILE):
        changed.append(str(PEER_ENV_FILE))
    if secrets_store.migrate_system_env_file():
        changed.append(str(secrets_store.DEFAULT_SYSTEM_ENV))
    if secrets_store.migrate_native_env_file():
        changed.append(str(secrets_store.DEFAULT_NATIVE_ENV))
    # Force peer-links.json rewrite so inline tokens become token_file refs.
    try:
        links = peer_links._load_file()  # noqa: SLF001 — migrate stored links only
        if links:
            peer_links.save_links(links)  # save_links redacts tokens to secrets
            changed.append(str(peer_links.links_file()))
    except Exception as exc:
        print(f"peer-links migrate warning: {exc}", file=sys.stderr)
    try:
        node = fleet_roster.load_node() or {}
        tok = str(node.get("token") or "").strip()
        if tok:
            fleet_roster._persist_node(node)  # noqa: SLF001 — migrate path
            changed.append("fleet node.json")
    except Exception as exc:
        print(f"fleet node migrate warning: {exc}", file=sys.stderr)
    secrets_store.ensure_secrets_dir()
    if changed:
        print("Migrated secrets for:")
        for item in changed:
            print(f"  - {item}")
    else:
        print(f"Secrets already externalized under {secrets_store.secrets_dir()}")
    return 0


def cmd_rotate_token(args: argparse.Namespace) -> int:
    """Rotate a pairwise peer bearer (provider) or install a new outbound token (client)."""
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer rotate-token ...", file=sys.stderr)
        return 1
    from marvinos_common import secrets_store

    install = (getattr(args, "install", "") or "").strip()
    if install:
        secrets_store.persist_primary_peer_token(install)
        # Keep peer.env pointing at the secret file without embedding the bearer.
        if PEER_ENV_FILE.is_file():
            secrets_store.migrate_peer_env_file(PEER_ENV_FILE)
        else:
            secrets_store.write_peer_env(
                PEER_ENV_FILE,
                header_lines=[
                    f"# Token rotated at {_utc_now()}",
                    f"MARVINOS_PEER_URL={_read_env_value(PEER_ENV_FILE, 'MARVINOS_PEER_URL')}",
                ],
                token=install,
            )
        # Also update matching peer-links entry when URL is known.
        url = (
            os.environ.get("MARVINOS_PEER_URL")
            or _read_env_value(PEER_ENV_FILE, "MARVINOS_PEER_URL")
            or ""
        ).strip()
        if url:
            peer_links.upsert_link(url=url, token=install)
        print(f"Installed new primary peer token into {secrets_store.secret_path('peer-primary.token')}")
        print("Restart local services (or re-run marvinos-setup) so workers reload the secret.")
        return 0

    target = (getattr(args, "target", "") or "").strip()
    if not target:
        print("Provide a peer name/id to rotate, or --install <token> on the client.", file=sys.stderr)
        return 1
    state = _load_state()
    peers = state.get("peers") or {}
    matched_id = ""
    for pid, rec in peers.items():
        if rec.get("revoked"):
            continue
        if pid == target or rec.get("name") == target:
            matched_id = pid
            break
    if not matched_id:
        print(f"No active pairwise peer matching '{target}'", file=sys.stderr)
        return 1
    new_token = secrets.token_urlsafe(32)
    peers[matched_id]["token_sha256"] = hashlib.sha256(new_token.encode("utf-8")).hexdigest()
    peers[matched_id]["rotated_at"] = _utc_now()
    _save_state(state)
    print(f"Rotated pairwise token for {matched_id} ({peers[matched_id].get('name')}).")
    print("Give this one-time token to the peer host:")
    print(new_token)
    print("On that host: sudo marvinos-peer rotate-token --install '<token>'")
    return 0


def cmd_llmworker_init_ca(_args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer llmworker init-ca", file=sys.stderr)
        return 1
    try:
        crt = llmworker.init_ca()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"LLMWorker CA ready: {crt}")
    print("Export for workers: sudo marvinos-peer llmworker export-ca > certs/clients/ca.crt")
    return 0


def cmd_llmworker_export_ca(_args: argparse.Namespace) -> int:
    try:
        sys.stdout.buffer.write(llmworker.export_ca())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def cmd_llmworker_issue_client(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer llmworker issue-client --name <host>", file=sys.stderr)
        return 1
    try:
        crt = llmworker.issue_client(args.name)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Client certificate installed: {crt}")
    print(f"Key + CA: {llmworker.CLIENT_DIR}")
    return 0


def cmd_allow_desktop_user(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer allow-desktop-user <name>", file=sys.stderr)
        return 1
    try:
        name = desktop_users.grant_desktop_user(args.name)
    except (ValueError, PermissionError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Granted desktop API access to {name} (token ACL + marvinos group).")
    print("User may need to log out/in for group membership to apply.")
    return 0


def cmd_revoke_desktop_user(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer revoke-desktop-user <name>", file=sys.stderr)
        return 1
    setup_user = ""
    setup_path = Path("/etc/marvinos/setup-user")
    if setup_path.is_file():
        setup_user = setup_path.read_text(encoding="utf-8").strip()
    os.environ.setdefault("MARVINOS_SETUP_USER", setup_user)
    try:
        name = desktop_users.revoke_desktop_user(args.name, force=bool(args.force))
    except (ValueError, PermissionError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Revoked desktop API access for {name}.")
    return 0


def cmd_list_desktop_users(_args: argparse.Namespace) -> int:
    users = desktop_users.list_desktop_users()
    if not users:
        print("(no desktop users with token ACL)")
        return 0
    for name in users:
        print(name)
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    mode = _read_env_value(SYSTEM_ENV_FILE, "MARVINOS_MODE") or "full"
    print(f"Host mode: {mode}")
    gw = subprocess.run(
        ["systemctl", "is-active", "marvinos-peer-gateway.service"],
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"Peer gateway: {(gw.stdout or gw.stderr or 'inactive').strip()}")
    if PEER_ENV_FILE.is_file():
        print(f"Paired provider: {_read_env_value(PEER_ENV_FILE, 'MARVINOS_PEER_URL')}")
        collection = _read_env_value(PEER_ENV_FILE, "QDRANT_COLLECTION") or _read_env_value(
            PEER_ENV_FILE, "MARVINOS_PEER_COLLECTION"
        )
        print(f"Assigned collection: {collection}")
    else:
        print("Paired provider: (none)")
    links = peer_links.load_links()
    print(f"GPU links: {len(links)}")
    for link in links:
        on = link.get("enabled", True) and link.get("use_gpu", True)
        print(f"  [{'x' if on else ' '}] {link.get('name', '?')}  {link['url']}")
    return 0


def _upsert_env_lines(path: Path, updates: dict[str, str]) -> None:
    existing = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    out: list[str] = []
    seen: set[str] = set()
    for line in existing:
        key = line.split("=", 1)[0].strip()
        if key in updates:
            if key not in seen:
                out.append(f"{key}={updates[key]}")
                seen.add(key)
            continue
        out.append(line)
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(path, 0o640)


def cmd_links(_args: argparse.Namespace) -> int:
    links = peer_links.load_links()
    if not links:
        print("No outgoing links (this host uses only its own GPUs).")
        return 0
    for link in links:
        state = "on " if link.get("enabled", True) and link.get("use_gpu", True) else "off"
        tag = " (legacy)" if link.get("legacy") else ""
        print(f"{state}  {link.get('name', '?'):24s} {link['url']}{tag}")
    return 0


def cmd_use(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer use ...", file=sys.stderr)
        return 1
    rec = peer_links.update_link(args.target, use_gpu=(args.state == "on"))
    if rec is None:
        print(f"No link matching '{args.target}'", file=sys.stderr)
        return 1
    print(f"GPU use of {rec.get('name')} is now {args.state}.")
    print("Restart to apply: sudo systemctl restart marvinos.target")
    return 0


def cmd_unlink(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer unlink ...", file=sys.stderr)
        return 1
    link = next((x for x in peer_links.load_links() if peer_links._match(x, args.target)), None)
    if link is None or not peer_links.remove_link(args.target):
        print(f"No link matching '{args.target}'", file=sys.stderr)
        return 1
    peer_links.purge_manual_endpoint(link["url"], CONFIG_DIR)
    print(f"Unlinked {link.get('name')}. Its token stays valid until that host revokes this peer.")
    print("Restart to apply: sudo systemctl restart marvinos.target")
    return 0


def cmd_trust(args: argparse.Namespace) -> int:
    """Pin the paired Provider's certificate (thin clients). Re-pin without a new code."""
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer trust ...", file=sys.stderr)
        return 1
    provider = (_read_env_value(PEER_ENV_FILE, "MARVINOS_PEER_URL") or "").strip()
    if not provider:
        print("No paired provider in peer.env; run 'marvinos-peer join' first.", file=sys.stderr)
        return 1
    try:
        ca_path, fp = pin_provider_ca(provider, args.sha256)
    except PeerTrustError as exc:
        print(f"Trust failed: {exc}", file=sys.stderr)
        return 1
    updates = dict(item.split("=", 1) for item in trust_env_lines(ca_path))
    _upsert_env_lines(PEER_ENV_FILE, updates)
    print(f"Pinned provider certificate {fp} for {provider} -> {ca_path}")
    print("Restart MarvinOS services to pick it up: sudo systemctl restart marvinos.target")
    return 0


def cmd_fleet_init(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet init ...", file=sys.stderr)
        return 1
    mode = (_read_env_value(SYSTEM_ENV_FILE, "MARVINOS_MODE") or "full").strip().lower()
    if mode == "thin":
        print("Only thick (full/provider) hosts can initialize a Fleet Group.", file=sys.stderr)
        return 1
    host = (args.host or socket.getfqdn()).strip()
    url = (args.url or f"https://{host}:{int(args.port)}").strip()
    name = (args.name or socket.gethostname()).strip()
    cert_pem, cert_fp = fleet_roster.cert_pem_and_fingerprint(TLS_CERT_FILE)
    try:
        res = fleet_roster.init_fleet(
            name=name,
            url=url,
            cert_pem=cert_pem,
            cert_sha256=cert_fp,
            force=bool(args.force),
        )
    except fleet_roster.FleetRosterError as exc:
        print(f"Fleet init failed: {exc}", file=sys.stderr)
        return 1
    node = res["node"]
    subprocess.run(["systemctl", "restart", "marvinos-peer-gateway.service"], check=False)
    print(f"Initialized MarvinOS Fleet Group:")
    print(f"  Fleet ID:   {node['fleet_id']}")
    print(f"  Node ID:    {node['node_id']} ({node['name']}, role=thick)")
    print(f"  URL:        {node['url']}")
    print(f"  Collection: {node['collection']}")
    print("")
    print("IMPORTANT: back up then seal the cluster root key (do not leave ca.key on this host):")
    print("  sudo marvinos-peer fleet root export --to /root/marvinos-fleet-root.key")
    print("  sudo marvinos-peer fleet root seal")
    print("Unlock the backup only when inviting or revoking members.")
    print("")
    print("Next: invite other thick or thin hosts with:")
    print(f"  sudo marvinos-peer fleet invite --name <host> --role thick|thin --host {host}")
    return 0


def cmd_fleet_invite(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet invite ...", file=sys.stderr)
        return 1
    if not fleet_roster.is_fleet_member():
        print(
            "This host is not a Fleet Group member. Run 'sudo marvinos-peer fleet init' first.",
            file=sys.stderr,
        )
        return 1
    if not fleet_roster.has_root_key():
        print(
            "Cluster root key is sealed. Unlock before inviting:\n"
            "  sudo marvinos-peer fleet root unlock --key /path/to/marvinos-fleet-root.key",
            file=sys.stderr,
        )
        return 1
    state = _load_state()
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    part1 = "".join(secrets.choice(alphabet) for _ in range(4))
    part2 = "".join(secrets.choice(alphabet) for _ in range(4))
    code = f"MVO-{part1}-{part2}"
    peer_id = secrets.token_hex(6)
    ttl = max(60, int(args.ttl))
    role = (args.role or "thin").strip().lower()
    state.setdefault("pair_codes", {})[code] = {
        "name": args.name or f"node-{peer_id[:6]}",
        "peer_id": peer_id,
        "role": role,
        "fleet_invite": True,
        "created_at": _utc_now(),
        "expires_ts": time.time() + ttl,
    }
    _save_state(state)

    node = fleet_roster.load_node() or {}
    default_url = str(node.get("url") or f"https://{socket.getfqdn()}:{int(args.port)}")
    if args.host:
        join_url = f"https://{args.host}:{int(args.port)}"
    else:
        join_url = default_url
    fp = ""
    try:
        from marvinos_common.peer_trust import fetch_provider_pem

        _pem, fp = fetch_provider_pem(join_url)
    except Exception:
        fp = fleet_roster.cert_pem_and_fingerprint(TLS_CERT_FILE)[1]
    print(f"One-time Fleet Group invite code (role={role}, valid {ttl // 60} min): {code}")
    print(f"Fleet ID: {node.get('fleet_id', '?')}")
    print(f"Provider cert SHA-256: {fp}")
    print("")
    print("Run on the joining machine:")
    if role == "thick":
        print(
            f"  sudo marvinos-peer fleet join {join_url} --code {code} "
            f"--role thick --url https://<joining-host>:8443 --fingerprint {fp}"
        )
    else:
        print(
            f"  sudo marvinos-peer fleet join {join_url} --code {code} "
            f"--role thin --fingerprint {fp}"
        )
    return 0


def cmd_fleet_join(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet join ...", file=sys.stderr)
        return 1
    provider = args.provider.rstrip("/")
    if not provider.startswith("http://") and not provider.startswith("https://"):
        provider = f"https://{provider}:8443"
    try:
        provider = assert_join_target_allowed(provider)
    except PeerTrustError as exc:
        print(f"Fleet join refused: {exc}", file=sys.stderr)
        return 1
    mode = (_read_env_value(SYSTEM_ENV_FILE, "MARVINOS_MODE") or "full").strip().lower()
    role = (args.role or ("thin" if mode == "thin" else "thick")).strip().lower()
    my_url = (args.url or "").strip()
    cert_pem = ""
    cert_fp = ""
    if role == "thick":
        if not my_url:
            my_url = f"https://{socket.getfqdn()}:8443"
        elif "://" not in my_url:
            my_url = f"https://{my_url}:8443"
        cert_pem, cert_fp = fleet_roster.cert_pem_and_fingerprint(TLS_CERT_FILE)

    payload = {
        "code": args.code.strip().upper(),
        "client_hostname": (args.name or socket.gethostname()).strip(),
        "role": role,
        "url": my_url,
        "cert_pem": cert_pem,
        "cert_sha256": cert_fp,
    }
    try:
        tofu_ctx = tofu_pq_ssl_context(
            provider,
            expected_sha256=getattr(args, "fingerprint", None),
            require_fingerprint=not bool(getattr(args, "trust_first_use", False)),
        )
    except PeerTrustError as exc:
        print(f"Fleet join refused: {exc}", file=sys.stderr)
        return 1

    with httpx.Client(verify=tofu_ctx, timeout=25.0) as client:
        resp = client.post(f"{provider}/peer/fleet/join", json=payload)
    if resp.status_code != 200:
        print(f"Fleet join failed (HTTP {resp.status_code}): {resp.text}", file=sys.stderr)
        return 1
    data = resp.json()
    node = {
        "fleet_id": str(data["fleet_id"]),
        "node_id": str(data["node_id"]),
        "name": str(data["name"]),
        "role": str(data["role"]),
        "url": my_url if data["role"] == "thick" else "",
        "collection": str(data["collection"]),
        "token": str(data["token"]),
        "cert_sha256": cert_fp if data["role"] == "thick" else "",
        "created_at": _utc_now(),
    }
    try:
        fleet_roster.install_joined_fleet(
            node=node,
            ca_pub_pem=str(data["ca_pub"]),
            ca_key_pem=str(data.get("ca_key") or ""),
            signed_roster=data["roster"],
        )
    except fleet_roster.FleetRosterError as exc:
        print(f"Fleet join verification failed: {exc}", file=sys.stderr)
        return 1

    # Keep peer.env aligned for legacy/env-only readers and TLS trust.
    # Bearer tokens go to /etc/marvinos/secrets (0600), not peer.env.
    from marvinos_common import secrets_store

    ca_path = fleet_roster.peer_ca_bundle_file()
    token = node["token"]
    collection = node["collection"]
    header = [
        f"# Fleet Group {node['fleet_id']} member {node['node_id']} joined via {provider} at {_utc_now()}",
        f"MARVINOS_PEER_ID={node['node_id']}",
        f"MARVINOS_PEER_URL={provider}",
    ]
    extra: list[str] = []
    if node["role"] == "thin":
        extra.extend(
            [
                f"OLLAMA_BASE_URL={provider}/peer/ollama",
                f"QDRANT_URI={provider}/peer/qdrant",
                f"QDRANT_COLLECTION={collection}",
                f"MARVINOS_WHISPER_URL={provider}/peer/whisper",
                f"MARVINOS_TTS_URL={provider}/peer/tts",
            ]
        )
    else:
        extra.extend(
            [
                f"MARVINOS_PEER_OLLAMA_URL={provider}/peer/ollama",
                f"MARVINOS_PEER_COLLECTION={collection}",
            ]
        )
    if ca_path.is_file():
        extra.extend(trust_env_lines(ca_path))
    secrets_store.write_peer_env(
        PEER_ENV_FILE, header_lines=header, token=token, extra_lines=extra
    )

    units = [
        "marvinos-file-api.service",
        "marvinos-ranker.service",
        "marvinos-context-builder.service",
        "marvinos-indexer.service",
        "marvinos-rag-indexer.service",
        "marvinos-vision-indexer.service",
        "marvinos-web.service",
        "marvinos-fleet-sync.service",
    ]
    if node["role"] == "thick":
        units.insert(0, "marvinos-peer-gateway.service")
    subprocess.run(["systemctl", "restart", *units], check=False)

    thick_list = fleet_roster.active_thick_members(exclude_self=False)
    print(f"Joined Fleet Group {node['fleet_id']} as {node['name']} (node_id={node['node_id']}, role={node['role']})")
    print(f"  Collection: {collection}")
    print(f"  Active thick providers ({len(thick_list)}):")
    for m in thick_list:
        print(f"    - {m.get('name')}  {m.get('url')}")
    return 0


def cmd_fleet_status(_args: argparse.Namespace) -> int:
    node = fleet_roster.load_node()
    roster = fleet_roster.load_roster()
    if not node or not roster:
        print("Not a member of a MarvinOS Fleet Group.")
        print("Initialize on a thick host with: sudo marvinos-peer fleet init")
        return 0
    payload = roster.get("payload") or {}
    print(f"Fleet ID:       {node.get('fleet_id')}")
    print(f"This node:      {node.get('name')} ({node.get('node_id')}, role={node.get('role')})")
    print(f"Root unlocked:  {fleet_roster.has_root_key()} (ceremony only; seal after enroll/revoke)")
    print(f"Roster format:  {payload.get('format', 1)}")
    print(f"Roster version: {payload.get('version')} (updated {payload.get('updated_at')})")
    blocked = sorted(fleet_roster.load_blocked_peers())
    if blocked:
        print(f"Local blocks:   {', '.join(blocked)}")
    print("Members:")
    for m in payload.get("members") or []:
        st = m.get("status", "active")
        me = " *" if m.get("node_id") == node.get("node_id") else ""
        url = m.get("url") or "(thin)"
        print(f"  {m.get('node_id'):12s} {m.get('role', '?'):5s} {st:7s} {m.get('name', '?'):20s} {url}{me}")
    return 0


def cmd_fleet_sync(_args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet sync", file=sys.stderr)
        return 1
    if not fleet_roster.is_fleet_member():
        print("Not a member of a Fleet Group.", file=sys.stderr)
        return 1
    tok = fleet_roster.my_fleet_token()
    headers = {"Authorization": f"Bearer {tok}"}
    updated_any = False
    for m in fleet_roster.active_thick_members(exclude_self=True):
        url = str(m.get("url") or "").rstrip("/")
        if not url:
            continue
        try:
            with httpx.Client(timeout=8.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                r = client.get(f"{url}/peer/fleet/roster", headers=headers)
            if r.status_code == 200:
                ok, reason = fleet_roster.merge_signed_roster(r.json())
                print(f"  {m.get('name')}: {reason}")
                if ok:
                    updated_any = True
            else:
                print(f"  {m.get('name')}: HTTP {r.status_code}")
        except Exception as exc:
            print(f"  {m.get('name')}: unreachable ({exc})")
    if not updated_any:
        roster = fleet_roster.load_roster() or {}
        print(f"Roster already up to date (version {(roster.get('payload') or {}).get('version', '?')}).")
    return 0


def cmd_fleet_revoke(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet revoke <target>", file=sys.stderr)
        return 1
    if not fleet_roster.has_root_key():
        print(
            "Cluster root key is sealed. Unlock before revoking:\n"
            "  sudo marvinos-peer fleet root unlock --key /path/to/marvinos-fleet-root.key\n"
            "For an emergency local-only block without root:\n"
            "  sudo marvinos-peer fleet trust block <target>",
            file=sys.stderr,
        )
        return 1
    signed, count = fleet_roster.revoke_member(args.target)
    if not count or not signed:
        print(f"No active fleet member matching '{args.target}'", file=sys.stderr)
        return 1
    # Push revocation to all remaining active thick nodes.
    tok = fleet_roster.my_fleet_token()
    headers = {"Authorization": f"Bearer {tok}"}
    for m in fleet_roster.active_thick_members(exclude_self=True):
        url = str(m.get("url") or "").rstrip("/")
        if not url:
            continue
        try:
            with httpx.Client(timeout=5.0, verify=fleet_roster.peer_ssl_verify(url)) as client:
                client.post(f"{url}/peer/fleet/roster", headers=headers, json=signed)
        except Exception:
            pass
    ver = (signed.get("payload") or {}).get("version")
    print(f"Revoked {count} fleet member(s) matching '{args.target}' (roster version {ver}).")
    return 0


def cmd_fleet_root_status(_args: argparse.Namespace) -> int:
    print(f"Root public key:  {fleet_roster.ca_pub_file()} ({'present' if fleet_roster.ca_pub_file().is_file() else 'missing'})")
    print(f"Root private key: {'UNLOCKED (ceremony)' if fleet_roster.has_root_key() else 'sealed / absent'}")
    print(f"Key path:         {fleet_roster.ca_key_file()}")
    roster = fleet_roster.load_roster() or {}
    print(f"Roster format:    {(roster.get('payload') or {}).get('format', 1)}")
    return 0


def cmd_fleet_root_export(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet root export --to <path>", file=sys.stderr)
        return 1
    try:
        path = fleet_roster.export_root_key(Path(args.to))
    except fleet_roster.FleetRosterError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Exported cluster root key to {path} (mode 0600). Store offline, then seal.")
    return 0


def cmd_fleet_root_seal(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet root seal", file=sys.stderr)
        return 1
    backup = Path(args.backup) if args.backup else None
    try:
        if backup:
            fleet_roster.seal_root_key(require_backup=backup)
        else:
            if not fleet_roster.has_root_key():
                print("No local root key to seal.")
                return 0
            fleet_roster.seal_root_key()
    except fleet_roster.FleetRosterError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Cluster root private key removed from this host. Unlock from backup to enroll/revoke.")
    return 0


def cmd_fleet_root_unlock(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet root unlock --key <path>", file=sys.stderr)
        return 1
    try:
        dest = fleet_roster.unlock_root_key(Path(args.key))
        ok, reason = fleet_roster.migrate_roster_to_offline_root_format()
        if ok:
            print(f"Migrated roster: {reason}")
    except fleet_roster.FleetRosterError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Root key unlocked at {dest} for ceremony use. Seal when finished.")
    return 0


def cmd_fleet_root_migrate(_args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet root migrate", file=sys.stderr)
        return 1
    ok, reason = fleet_roster.migrate_roster_to_offline_root_format()
    print(("OK: " if ok else "") + reason)
    return 0 if ok or "already" in reason or "no roster" in reason else 1


def cmd_fleet_trust_block(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet trust block <target>", file=sys.stderr)
        return 1
    if fleet_roster.block_peer_locally(args.target):
        print(f"Locally blocked '{args.target}' (emergency; not a fleet-wide revoke).")
        return 0
    print(f"Already blocked or empty target: '{args.target}'", file=sys.stderr)
    return 1


def cmd_fleet_trust_unblock(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        print("Run as root: sudo marvinos-peer fleet trust unblock <target>", file=sys.stderr)
        return 1
    if fleet_roster.unblock_peer_locally(args.target):
        print(f"Removed local block for '{args.target}'.")
        return 0
    print(f"No local block for '{args.target}'", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="marvinos-peer", description="MarvinOS peer-to-peer pairing & Fleet Group")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_fleet = sub.add_parser("fleet", help="Manage the peer-to-peer Fleet Group (CA, roster, join, revoke)")
    fsub = p_fleet.add_subparsers(dest="fleet_cmd", required=True)

    pf_init = fsub.add_parser("init", help="Initialize a new Fleet Group on this thick host")
    pf_init.add_argument("--name", default="", help="Friendly host name (default: hostname)")
    pf_init.add_argument("--host", default="", help="Advertised DNS/IP hostname")
    pf_init.add_argument("--port", type=int, default=8443, help="Gateway port (default 8443)")
    pf_init.add_argument("--url", default="", help="Full advertised gateway URL (e.g. https://10.9.0.132:8443)")
    pf_init.add_argument("--force", action="store_true", help="Re-initialize even if fleet already exists")
    pf_init.set_defaults(func=cmd_fleet_init)

    pf_inv = fsub.add_parser("invite", help="Create a one-time invite code to admit a thick or thin host")
    pf_inv.add_argument("--name", default="", help="Friendly name for the joining host")
    pf_inv.add_argument("--role", choices=["thick", "thin"], default="thin", help="Role for joining host")
    pf_inv.add_argument("--host", default="", help="Override advertised hostname/IP for join command")
    pf_inv.add_argument("--port", type=int, default=8443, help="Gateway port (default 8443)")
    pf_inv.add_argument("--ttl", type=int, default=600, help="Invite TTL seconds (default 600)")
    pf_inv.set_defaults(func=cmd_fleet_invite)

    pf_join = fsub.add_parser("join", help="Join an existing Fleet Group via any thick member")
    pf_join.add_argument("provider", help="Any thick member URL or hostname")
    pf_join.add_argument("--code", required=True, help="One-time invite code")
    pf_join.add_argument("--role", choices=["thick", "thin"], default="", help="Role (default: auto from MARVINOS_MODE)")
    pf_join.add_argument("--url", default="", help="Thick host's own reachable gateway URL (e.g. https://omen.marvinos.online:8443)")
    pf_join.add_argument("--name", default="", help="Friendly host name")
    pf_join.add_argument(
        "--fingerprint",
        default="",
        help="Provider cert SHA-256 from 'fleet invite' (required unless --trust-first-use)",
    )
    pf_join.add_argument(
        "--trust-first-use",
        action="store_true",
        help="Dangerous: accept any PQ cert during join without fingerprint pin",
    )
    pf_join.set_defaults(func=cmd_fleet_join)

    pf_st = fsub.add_parser("status", help="Show Fleet Group roster and membership")
    pf_st.set_defaults(func=cmd_fleet_status)

    pf_sync = fsub.add_parser("sync", help="Force immediate signed roster sync from thick peers")
    pf_sync.set_defaults(func=cmd_fleet_sync)

    pf_rev = fsub.add_parser("revoke", help="Revoke a fleet member across all thick nodes (requires unlocked root)")
    pf_rev.add_argument("target", help="Node ID, name, or URL")
    pf_rev.set_defaults(func=cmd_fleet_revoke)

    pf_root = fsub.add_parser("root", help="Offline cluster root key ceremony (export / unlock / seal)")
    root_sub = pf_root.add_subparsers(dest="root_cmd", required=True)
    pr_st = root_sub.add_parser("status", help="Show whether the cluster root is unlocked on this host")
    pr_st.set_defaults(func=cmd_fleet_root_status)
    pr_ex = root_sub.add_parser("export", help="Copy the root private key to a backup path")
    pr_ex.add_argument("--to", required=True, help="Backup file path (mode 0600)")
    pr_ex.set_defaults(func=cmd_fleet_root_export)
    pr_seal = root_sub.add_parser("seal", help="Remove the local root private key after backup")
    pr_seal.add_argument("--backup", default="", help="Optional path to write a backup before sealing")
    pr_seal.set_defaults(func=cmd_fleet_root_seal)
    pr_un = root_sub.add_parser("unlock", help="Install a backup root key for enroll/revoke ceremony")
    pr_un.add_argument("--key", required=True, help="Path to offline root key backup")
    pr_un.set_defaults(func=cmd_fleet_root_unlock)
    pr_mig = root_sub.add_parser("migrate", help="Re-sign roster as format=2 when root is unlocked")
    pr_mig.set_defaults(func=cmd_fleet_root_migrate)

    pf_trust = fsub.add_parser("trust", help="Local emergency trust overrides (no root required)")
    trust_sub = pf_trust.add_subparsers(dest="trust_cmd", required=True)
    pt_block = trust_sub.add_parser("block", help="Locally untrust a peer until fleet revoke propagates")
    pt_block.add_argument("target", help="Node ID, name, or URL")
    pt_block.set_defaults(func=cmd_fleet_trust_block)
    pt_unb = trust_sub.add_parser("unblock", help="Remove a local emergency block")
    pt_unb.add_argument("target", help="Node ID, name, or URL")
    pt_unb.set_defaults(func=cmd_fleet_trust_unblock)

    p_allow = sub.add_parser("allow", help="Generate a one-time pairing code on a Provider host")
    p_allow.add_argument("--name", default="", help="Friendly name for the client machine")
    p_allow.add_argument("--ttl", type=int, default=600, help="Code lifetime in seconds (default 600)")
    p_allow.add_argument("--host", default="", help="Override advertised hostname/FQDN")
    p_allow.add_argument("--port", type=int, default=8443, help="Gateway port (default 8443)")
    p_allow.set_defaults(func=cmd_allow)

    p_lw = sub.add_parser("llmworker", help="LLMWorker fleet mTLS CA / client enrollment")
    lw_sub = p_lw.add_subparsers(dest="llmworker_cmd", required=True)
    pl_init = lw_sub.add_parser("init-ca", help="Create the ML-DSA LLMWorker CA on this host")
    pl_init.set_defaults(func=cmd_llmworker_init_ca)
    pl_ex = lw_sub.add_parser("export-ca", help="Print the CA certificate (PEM) to stdout")
    pl_ex.set_defaults(func=cmd_llmworker_export_ca)
    pl_iss = lw_sub.add_parser("issue-client", help="Issue a client cert for this MarvinOS host")
    pl_iss.add_argument("--name", required=True, help="Client CN (usually hostname -s)")
    pl_iss.set_defaults(func=cmd_llmworker_issue_client)

    p_adu = sub.add_parser(
        "allow-desktop-user",
        help="Grant a local login user the File API token ACL + marvinos group (UDS)",
    )
    p_adu.add_argument("name", help="Local Linux username")
    p_adu.set_defaults(func=cmd_allow_desktop_user)

    p_rdu = sub.add_parser(
        "revoke-desktop-user",
        help="Revoke a local login user's File API token ACL + marvinos group",
    )
    p_rdu.add_argument("name", help="Local Linux username")
    p_rdu.add_argument(
        "--force",
        action="store_true",
        help="Allow revoking the original setup user (/etc/marvinos/setup-user)",
    )
    p_rdu.set_defaults(func=cmd_revoke_desktop_user)

    p_ldu = sub.add_parser(
        "list-desktop-users",
        help="List local users with a read ACL on the local API token",
    )
    p_ldu.set_defaults(func=cmd_list_desktop_users)

    p_join = sub.add_parser("join", help="Pair this machine with a Provider host")
    p_join.add_argument("provider", help="Provider URL or hostname (e.g. https://omen.marvinos.online:8443)")
    p_join.add_argument("--code", required=True, help="One-time pairing code from provider")
    p_join.add_argument(
        "--fingerprint",
        default="",
        help="Provider cert SHA-256 from 'peer allow' (required unless --trust-first-use)",
    )
    p_join.add_argument(
        "--trust-first-use",
        action="store_true",
        help="Dangerous: accept any PQ cert during join without fingerprint pin",
    )
    p_join.add_argument(
        "--gpu-only",
        action="store_true",
        help="Thin client: add this host's GPUs as an extra link without making it the primary "
        "provider (Qdrant/Whisper/TTS stay with the current one). Full hosts always link GPU-only.",
    )
    p_join.set_defaults(func=cmd_join)

    p_list = sub.add_parser("list", help="List paired peers on this Provider")
    p_list.set_defaults(func=cmd_list)

    p_rev = sub.add_parser("revoke", help="Revoke a paired peer by name or peer_id")
    p_rev.add_argument("target", help="Peer name or peer_id")
    p_rev.set_defaults(func=cmd_revoke)

    p_secrets = sub.add_parser("secrets", help="Manage host-local peer/fleet secrets")
    sec_sub = p_secrets.add_subparsers(dest="secrets_cmd", required=True)
    p_sec_mig = sec_sub.add_parser(
        "migrate",
        help="Move inline tokens from peer.env / peer-links / node.json into /etc/marvinos/secrets",
    )
    p_sec_mig.set_defaults(func=cmd_secrets_migrate)

    p_rot = sub.add_parser(
        "rotate-token",
        help="Rotate a pairwise peer bearer (provider) or install a new token (client)",
    )
    p_rot.add_argument(
        "target",
        nargs="?",
        default="",
        help="Peer name or peer_id on this Provider (omit with --install)",
    )
    p_rot.add_argument(
        "--install",
        default="",
        help="Client: install this one-time token as the primary peer secret",
    )
    p_rot.set_defaults(func=cmd_rotate_token)

    p_links = sub.add_parser("links", help="List hosts whose GPUs this machine can use")
    p_links.set_defaults(func=cmd_links)

    p_use = sub.add_parser("use", help="Turn GPU use of a linked host on or off")
    p_use.add_argument("target", help="Link name, peer_id or URL")
    p_use.add_argument("state", choices=["on", "off"])
    p_use.set_defaults(func=cmd_use)

    p_unlink = sub.add_parser("unlink", help="Stop using another host's GPUs (forget the link)")
    p_unlink.add_argument("target", help="Link name, peer_id or URL")
    p_unlink.set_defaults(func=cmd_unlink)

    p_trust = sub.add_parser("trust", help="Pin the paired Provider's TLS certificate (thin clients)")
    p_trust.add_argument("--sha256", required=True, help="Expected certificate SHA-256 (from the Provider's /peer/health or pairing output)")
    p_trust.set_defaults(func=cmd_trust)

    p_st = sub.add_parser("status", help="Show local mode, gateway, and pairing status")
    p_st.set_defaults(func=cmd_status)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
