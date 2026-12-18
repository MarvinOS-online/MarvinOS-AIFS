"""Registry of outgoing fleet links: the remote hosts whose GPUs this host may use.

Before this module a host could be paired with exactly one provider (a single
``MARVINOS_PEER_URL`` / ``MARVINOS_PEER_TOKEN`` in peer.env). Now each pairing is a
*link* in ``/etc/marvinos/peer-links.json`` carrying its own bearer token, so a host
can use the GPUs of any number of other hosts, and any pair of hosts can link both
ways (A->B and B->A are independent links).

Backward compatible: a legacy peer.env pairing is surfaced as a synthetic link
(``legacy=True``) until it is replaced by a real registry entry.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_LOCK = threading.Lock()


def links_file() -> Path:
    return Path(os.environ.get("MARVINOS_PEER_LINKS", "/etc/marvinos/peer-links.json"))


def peer_env_file() -> Path:
    return Path(os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env"))


def _norm_base(url: str) -> str:
    """Canonical gateway base: scheme://host:port, no path, lower-case host."""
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


def gateway_base(url: str) -> str:
    """Gateway base for any URL under a peer gateway (``.../peer/ollama`` etc.)."""
    raw = (url or "").strip()
    for marker in ("/peer/", "/peer"):
        if marker in raw:
            raw = raw.split(marker, 1)[0]
            break
    return _norm_base(raw)


def _read_env_values(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _legacy_link() -> dict[str, Any] | None:
    from marvinos_common import secrets_store

    env = _read_env_values(peer_env_file()) if peer_env_file().is_file() else {}
    url = (os.environ.get("MARVINOS_PEER_URL") or env.get("MARVINOS_PEER_URL") or "").strip()
    if not url:
        return None
    token_file = (
        os.environ.get("MARVINOS_PEER_TOKEN_FILE")
        or env.get("MARVINOS_PEER_TOKEN_FILE")
        or ""
    ).strip()
    inline = (os.environ.get("MARVINOS_PEER_TOKEN") or env.get("MARVINOS_PEER_TOKEN") or "").strip()
    token = secrets_store.resolve_token(
        inline=inline,
        token_file=token_file or None,
        secret_name="peer-primary.token",
    )
    if inline and token == inline:
        try:
            secrets_store.migrate_inline_token(secret_name="peer-primary.token", inline=inline)
        except Exception:
            pass
    return {
        "peer_id": (env.get("MARVINOS_PEER_ID") or "legacy").strip(),
        "name": urlparse(url if "://" in url else f"https://{url}").hostname or "legacy",
        "url": _norm_base(url),
        "token": token,
        "collection": env.get("QDRANT_COLLECTION") or env.get("MARVINOS_PEER_COLLECTION") or "",
        "cert_sha256": "",
        "enabled": True,
        "use_gpu": True,
        "legacy": True,
    }


def _hydrate_link_token(link: dict[str, Any]) -> dict[str, Any]:
    """Resolve bearer from secrets; migrate legacy inline token out of JSON."""
    from marvinos_common import secrets_store

    out = dict(link)
    url = str(out.get("url") or "")
    secret_name = secrets_store.link_secret_name(url) if url else ""
    inline = str(out.get("token") or "").strip()
    token = secrets_store.resolve_token(
        inline=inline,
        token_file=out.get("token_file"),
        secret_name=secret_name or None,
    )
    if inline and secret_name and token == inline:
        try:
            secrets_store.migrate_inline_token(secret_name=secret_name, inline=inline)
        except Exception:
            pass
    if token:
        out["token"] = token
    return out


def _redact_link_for_disk(link: dict[str, Any]) -> dict[str, Any]:
    from marvinos_common import secrets_store

    out = {k: v for k, v in link.items() if k != "legacy"}
    url = str(out.get("url") or "")
    token = str(out.get("token") or "").strip()
    if token and url:
        try:
            name = secrets_store.link_secret_name(url)
            secrets_store.migrate_inline_token(secret_name=name, inline=token)
            out.pop("token", None)
            out["token_file"] = str(secrets_store.secret_path(name))
        except Exception:
            pass
    return out


def _load_file() -> list[dict[str, Any]]:
    path = links_file()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("links") if isinstance(data, dict) else data
    out: list[dict[str, Any]] = []
    dirty = False
    for item in items or []:
        if isinstance(item, dict) and item.get("url"):
            link = dict(item)
            link["url"] = _norm_base(str(link["url"]))
            if link["url"]:
                link.setdefault("enabled", True)
                link.setdefault("use_gpu", True)
                if link.get("token"):
                    dirty = True
                out.append(_hydrate_link_token(link))
    if dirty:
        try:
            save_links(out)
        except Exception:
            pass
    return out


_CACHE: tuple[float, tuple, list[dict[str, Any]]] | None = None
_CACHE_TTL = 2.0


def _stamp() -> tuple:
    from marvinos_common import fleet_roster

    out = []
    for p in (
        links_file(),
        peer_env_file(),
        fleet_roster.roster_file(),
        fleet_roster.node_file(),
    ):
        try:
            st = p.stat()
            out.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((str(p), 0, 0))
    out.append((os.environ.get("MARVINOS_PEER_URL", ""), os.environ.get("MARVINOS_PEER_TOKEN", "")))
    return tuple(out)


def load_links(*, include_legacy: bool = True) -> list[dict[str, Any]]:
    """All outgoing links (fleet group thick nodes + explicit peer-links + legacy peer.env)."""
    global _CACHE
    from marvinos_common import fleet_roster

    stamp = (_stamp(), include_legacy)
    now = time.monotonic()
    cached = _CACHE
    if cached and cached[1] == stamp and now - cached[0] < _CACHE_TTL:
        return [dict(x) for x in cached[2]]
    manual = _load_file()
    manual_by_url = {x["url"]: x for x in manual}
    links: list[dict[str, Any]] = []
    seen: set[str] = set()

    # Fleet group thick members come first; respect local use_gpu/enabled overrides if any.
    for fl in fleet_roster.fleet_links_for_self():
        url = fl["url"]
        override = manual_by_url.get(url)
        if override:
            merged = dict(fl)
            merged["enabled"] = bool(override.get("enabled", True))
            merged["use_gpu"] = bool(override.get("use_gpu", True))
            links.append(merged)
        else:
            links.append(fl)
        seen.add(url)

    for m in manual:
        if m["url"] not in seen:
            links.append(m)
            seen.add(m["url"])

    if include_legacy:
        legacy = _legacy_link()
        if legacy and legacy["url"] not in seen:
            links.append(legacy)
    _CACHE = (now, stamp, [dict(x) for x in links])
    return links


def save_links(links: list[dict[str, Any]]) -> None:
    path = links_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = [_redact_link_for_disk(link) for link in links]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"version": 1, "links": clean}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(tmp, 0o640)
    try:
        import grp

        os.chown(tmp, 0, grp.getgrnam("marvinos").gr_gid)
    except Exception:
        pass
    tmp.replace(path)
    global _CACHE
    _CACHE = None


def upsert_link(
    *,
    url: str,
    token: str,
    peer_id: str = "",
    name: str = "",
    collection: str = "",
    cert_sha256: str = "",
    use_gpu: bool = True,
) -> dict[str, Any]:
    """Add or update the link for ``url`` (matched by gateway base)."""
    base = _norm_base(url)
    if not base or not token:
        raise ValueError("link needs a provider URL and token")
    with _LOCK:
        links = _load_file()
        for link in links:
            if link["url"] == base:
                link.update(
                    {
                        "token": token,
                        "peer_id": peer_id or link.get("peer_id", ""),
                        "name": name or link.get("name", ""),
                        "collection": collection or link.get("collection", ""),
                        "cert_sha256": cert_sha256 or link.get("cert_sha256", ""),
                        "enabled": True,
                    }
                )
                rec = link
                break
        else:
            rec = {
                "url": base,
                "token": token,
                "peer_id": peer_id,
                "name": name or (urlparse(base).hostname or base),
                "collection": collection,
                "cert_sha256": cert_sha256,
                "enabled": True,
                "use_gpu": bool(use_gpu),
                "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            links.append(rec)
        save_links(links)
        return rec


def _match(link: dict[str, Any], target: str) -> bool:
    t = (target or "").strip().lower()
    return bool(t) and t in {
        str(link.get("peer_id", "")).lower(),
        str(link.get("name", "")).lower(),
        str(link.get("url", "")).lower(),
        (urlparse(link.get("url", "")).hostname or "").lower(),
    }


def update_link(target: str, **changes: Any) -> dict[str, Any] | None:
    """Update ``enabled`` / ``use_gpu`` on a link (manual, fleet-derived, or legacy)."""
    from marvinos_common import fleet_roster

    allowed = {k: bool(v) for k, v in changes.items() if k in ("enabled", "use_gpu") and v is not None}
    with _LOCK:
        links = _load_file()
        hit = next((x for x in links if _match(x, target)), None)
        if hit is None:
            fl = next((x for x in fleet_roster.fleet_links_for_self() if _match(x, target)), None)
            if fl is not None:
                fl.pop("fleet", None)
                links.append(fl)
                hit = fl
        if hit is None:
            legacy = _legacy_link()
            if legacy and _match(legacy, target):
                legacy.pop("legacy", None)
                links.append(legacy)
                hit = legacy
        if hit is None:
            return None
        hit.update(allowed)
        save_links(links)
        return hit


def remove_link(target: str) -> bool:
    """Forget a link.

    Manual ``peer-links.json`` entries are deleted. Fleet-roster and legacy
    peer.env pairings are not stored as real links until touched — materialize a
    disabled override so Unlink stops GPU use instead of 404'ing (the UI lists
    those synthetic links too).
    """
    from marvinos_common import fleet_roster

    with _LOCK:
        links = _load_file()
        kept = [x for x in links if not _match(x, target)]
        removed = len(kept) != len(links)
        if removed:
            save_links(kept)
            return True

        fl = next((x for x in fleet_roster.fleet_links_for_self() if _match(x, target)), None)
        if fl is not None:
            fl = dict(fl)
            fl.pop("fleet", None)
            fl["enabled"] = False
            fl["use_gpu"] = False
            kept.append(fl)
            save_links(kept)
            return True

        legacy = _legacy_link()
        if legacy and _match(legacy, target):
            legacy = dict(legacy)
            legacy.pop("legacy", None)
            legacy["enabled"] = False
            legacy["use_gpu"] = False
            kept.append(legacy)
            save_links(kept)
            return True
        return False


def purge_manual_endpoint(url: str, config_dir: str | Path | None = None) -> bool:
    """Drop a peer's Ollama URLs from ollama_endpoints.json + related status state.

    Older joins persisted the peer as a plain "manual" Ollama server; unlinking must
    remove that too or the host would keep sending work to the peer. Also prunes
    ``rag-concurrency.json`` and per-endpoint EMA maps so Files status stops
    reporting GPUs that are no longer in the fleet.
    """
    from marvinos_common.rag_concurrency import (
        drop_urls_from_bench,
        related_endpoint_urls,
    )

    base = _norm_base(url)
    if not base:
        return False
    related = related_endpoint_urls(url) | related_endpoint_urls(base)
    cdir = Path(config_dir or os.environ.get("INDEXER_CONFIG_DIR", "/opt/MarvinOS_Data/indexer/config"))
    path = cdir / "ollama_endpoints.json"
    changed = False
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):

            def is_gone(u: str) -> bool:
                nu = (u or "").strip().rstrip("/")
                if not nu:
                    return False
                if nu in related:
                    return True
                return gateway_base(nu) == base

            for key in ("extra_urls", "urls"):
                vals = data.get(key)
                if isinstance(vals, list):
                    kept = [v for v in vals if not (isinstance(v, str) and is_gone(v))]
                    if len(kept) != len(vals):
                        data[key] = kept
                        changed = True
            eps = data.get("endpoints")
            if isinstance(eps, list):
                kept_eps = []
                for item in eps:
                    u = item if isinstance(item, str) else (item or {}).get("url", "")
                    if isinstance(u, str) and is_gone(u):
                        changed = True
                        continue
                    kept_eps.append(item)
                data["endpoints"] = kept_eps
            roles = data.get("roles")
            if isinstance(roles, dict):
                for k in [k for k in roles if is_gone(str(k))]:
                    roles.pop(k)
                    changed = True
            if changed:
                st = path.stat()
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                try:
                    os.chmod(tmp, st.st_mode & 0o777)
                    os.chown(tmp, st.st_uid, st.st_gid)
                except OSError:
                    pass
                tmp.replace(path)

    try:
        if drop_urls_from_bench(related):
            changed = True
    except Exception:
        pass

    # Best-effort prune of Files status EMA rows for this host.
    try:
        db_path = Path(
            os.environ.get("FSI_DB_PATH")
            or os.environ.get("MARVINOS_DB_PATH")
            or "/var/lib/marvinos/indexer/fsi.db"
        )
        if db_path.is_file():
            from marvinos_common.db import FSIRepository

            if FSIRepository(db_path).prune_endpoint_averages(drop_urls=related):
                changed = True
    except Exception:
        pass
    return changed


def token_for_url(url: str) -> str:
    """Bearer token for whichever linked gateway ``url`` belongs to ('' if none)."""
    from marvinos_common import secrets_store

    base = gateway_base(url) if "/peer" in (url or "") else _norm_base(url)
    if not base:
        return ""
    for link in load_links():
        if link.get("url") == base:
            tok = str(link.get("token") or "").strip()
            if tok:
                return tok
            return secrets_store.resolve_token(
                token_file=link.get("token_file"),
                secret_name=secrets_store.link_secret_name(base),
            )
    return ""


def enabled_gpu_links() -> list[dict[str, Any]]:
    return [x for x in load_links() if x.get("enabled", True) and x.get("use_gpu", True)]


def ollama_url_for(link: dict[str, Any]) -> str:
    return f"{link['url'].rstrip('/')}/peer/ollama"
