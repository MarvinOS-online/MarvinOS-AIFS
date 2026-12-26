"""Shared local API token for loopback MarvinOS services.

file_api binds 127.0.0.1 and previously trusted caller-supplied
``X-MarvinOS-Uid`` / ``X-MarvinOS-User`` headers from any local process.
A single host-local token (created by ``marvinos-setup``) must accompany
those identity headers so unprivileged local users cannot spoof root or
invoke privileged ops without reading the token file.
"""

from __future__ import annotations

import hmac
import os
import pwd
import re
import secrets
import subprocess
from pathlib import Path

DEFAULT_TOKEN_PATHS = (
    Path("/etc/marvinos/local-api.token"),
    Path("/opt/MarvinOS_Data/indexer/config/local-api.token"),
)

TOKEN_HEADER = "x-marvinos-token"
TOKEN_QUERY = "marvinos_token"
ENV_TOKEN = "MARVINOS_LOCAL_API_TOKEN"
ENV_TOKEN_FILE = "MARVINOS_LOCAL_API_TOKEN_FILE"

# GET paths that may carry marvinos_token= for <img>/media that cannot set headers.
_QUERY_TOKEN_PATH_RE = re.compile(
    r"^/files/\d+/(content|text)$|^/files/by-path$"
)


def token_candidates() -> list[Path]:
    paths: list[Path] = []
    env_file = (os.environ.get(ENV_TOKEN_FILE) or "").strip()
    if env_file:
        paths.append(Path(env_file))
    cfg = (os.environ.get("INDEXER_CONFIG_DIR") or "").strip()
    if cfg:
        paths.append(Path(cfg) / "local-api.token")
    paths.extend(DEFAULT_TOKEN_PATHS)
    # Preserve order, drop duplicates.
    seen: set[str] = set()
    out: list[Path] = []
    for p in paths:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def load_local_api_token() -> str:
    """Return the configured local API token, or empty if none is available."""
    env = (os.environ.get(ENV_TOKEN) or "").strip()
    if env:
        return env
    for path in token_candidates():
        try:
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
        except OSError:
            continue
    return ""


def token_matches(provided: str | None, expected: str | None = None) -> bool:
    got = (provided or "").strip()
    want = (expected if expected is not None else load_local_api_token()).strip()
    if not got or not want:
        return False
    return hmac.compare_digest(got, want)


def ensure_local_api_token_file(
    path: Path | None = None,
    *,
    mode: int = 0o640,
) -> str:
    """Create a token file if missing; return the token value."""
    dest = path or DEFAULT_TOKEN_PATHS[0]
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        existing = dest.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    token = secrets.token_urlsafe(32)
    dest.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(dest, mode)
    except OSError:
        pass
    return token


def resolve_token_file() -> Path | None:
    """Return the first existing local API token path, if any."""
    for path in token_candidates():
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def token_readable_by_user(username: str) -> bool:
    """True when ``username`` owns the token file or has a POSIX ACL read grant.

    Used to bind ``/ops`` admin to users that setup actually authorized to hold
    the local API token (typically ``SUDO_USER`` via setfacl), not arbitrary
    header-spoofed identities.
    """
    name = (username or "").strip()
    if not name:
        return False
    path = resolve_token_file()
    if path is None:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        return False
    if st.st_uid == pw.pw_uid:
        return True
    # Root-owned token with ACL grant for the desktop user is the normal case.
    try:
        out = subprocess.run(
            ["getfacl", "-cp", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if out.returncode != 0:
        return False
    # Lines like: user:john:r--  user:john:rw-  or user:1000:r--
    from marvinos_common.access import acl_user_needles

    needles = acl_user_needles(name, int(pw.pw_uid))
    for line in out.stdout.splitlines():
        line = line.strip()
        for needle in needles:
            if not line.startswith(needle):
                continue
            perms = line[len(needle) :].split("\t", 1)[0].strip()
            if perms[:1] == "r" or "r" in perms[:3]:
                return True
    return False


def query_token_allowed(method: str, path: str) -> bool:
    """Whether ``marvinos_token`` may appear in the query string for this route."""
    if (method or "").upper() != "GET":
        return False
    clean = (path or "").split("?", 1)[0]
    return bool(_QUERY_TOKEN_PATH_RE.match(clean))
