"""Host-local secret files for MarvinOS peer/fleet tokens.

Bearer tokens used to be stored inline in ``node.json``, ``peer-links.json``, and
``peer.env`` (mode 0640). Compromise of the ``marvinos`` group then exposed live
credentials. This module keeps secrets under ``/etc/marvinos/secrets`` as
individual ``0640`` files (root:marvinos) so User=marvinos services can read
them without running as root. On LUKS-encrypted root that is the primary
at-rest control; optional AES wrapping uses a sibling master key file.

Public JSON/env files should store only a reference (``token_file`` / path) or
omit the secret entirely — loaders call ``resolve_token`` / ``read_secret``.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import subprocess
from pathlib import Path

DEFAULT_SECRETS_DIR = Path("/etc/marvinos/secrets")
ENV_SECRETS_DIR = "MARVINOS_SECRETS_DIR"
ENV_ENCRYPT = "MARVINOS_SECRETS_ENCRYPT"
MASTER_KEY_NAME = ".master.key"
QDRANT_SECRET_NAME = "qdrant.api-key"
DEFAULT_SYSTEM_ENV = Path("/etc/marvinos/system.env")
DEFAULT_NATIVE_ENV = Path("/opt/marvinos/native/env/native.env")

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._@+-]+$")


def secrets_dir() -> Path:
    raw = (os.environ.get(ENV_SECRETS_DIR) or "").strip()
    return Path(raw) if raw else DEFAULT_SECRETS_DIR


def encrypt_enabled() -> bool:
    return (os.environ.get(ENV_ENCRYPT) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def ensure_secrets_dir(*, mode: int = 0o750) -> Path:
    path = secrets_dir()
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass
    try:
        import grp

        os.chown(path, 0, grp.getgrnam("marvinos").gr_gid)
    except Exception:
        pass
    return path


def _safe(name: str) -> str:
    cleaned = (name or "").strip().replace("/", "_")
    if not cleaned or not _SAFE_NAME.match(cleaned) or cleaned.startswith("."):
        raise ValueError(f"invalid secret name: {name!r}")
    return cleaned


def link_secret_name(url: str) -> str:
    """Stable secret filename for a peer-link gateway URL."""
    base = (url or "").strip().rstrip("/").lower()
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:24]
    return f"peer-link.{digest}.token"


def _master_key_path() -> Path:
    return secrets_dir() / MASTER_KEY_NAME


def ensure_master_key() -> Path:
    """Create a 0600 master key used when ``MARVINOS_SECRETS_ENCRYPT=1``."""
    ensure_secrets_dir()
    path = _master_key_path()
    if path.is_file():
        return path
    path.write_bytes(secrets.token_bytes(32))
    os.chmod(path, 0o600)
    try:
        os.chown(path, 0, -1)
    except OSError:
        pass
    return path


def _encrypt_bytes(plain: bytes) -> bytes:
    key = ensure_master_key()
    proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-aes-256-cbc",
            "-pbkdf2",
            "-salt",
            "-pass",
            f"file:{key}",
        ],
        input=plain,
        check=True,
        capture_output=True,
    )
    return proc.stdout


def _decrypt_bytes(blob: bytes) -> bytes:
    key = _master_key_path()
    if not key.is_file():
        raise RuntimeError("secrets master key missing")
    proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-pbkdf2",
            "-pass",
            f"file:{key}",
        ],
        input=blob,
        check=True,
        capture_output=True,
    )
    return proc.stdout


def secret_path(name: str) -> Path:
    return secrets_dir() / _safe(name)


def write_secret(name: str, value: str, *, encrypt: bool | None = None) -> Path:
    """Write ``value`` to the secrets dir; return the path."""
    ensure_secrets_dir()
    path = secret_path(name)
    raw = (value or "").strip().encode("utf-8")
    if not raw:
        raise ValueError("refusing to store empty secret")
    use_enc = encrypt_enabled() if encrypt is None else bool(encrypt)
    payload = _encrypt_bytes(raw) if use_enc else raw + b"\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(payload)
    # 0640 root:marvinos — peer-gateway/web run as User=marvinos and must read secrets.
    os.chmod(tmp, 0o640)
    try:
        import grp

        os.chown(tmp, 0, grp.getgrnam("marvinos").gr_gid)
    except Exception:
        try:
            os.chown(tmp, 0, -1)
        except OSError:
            pass
    tmp.replace(path)
    if use_enc:
        # Marker so readers know to decrypt.
        path.with_suffix(path.suffix + ".enc").write_text("1\n", encoding="utf-8")
        try:
            os.chmod(path.with_suffix(path.suffix + ".enc"), 0o600)
        except OSError:
            pass
    else:
        path.with_suffix(path.suffix + ".enc").unlink(missing_ok=True)
    return path


def read_secret(name: str) -> str:
    path = secret_path(name)
    try:
        if not path.is_file():
            return ""
        data = path.read_bytes()
    except OSError:
        # Unreadable secrets dir (e.g. tests / non-root vs 0750 root:marvinos).
        return ""
    enc_marker = path.with_suffix(path.suffix + ".enc")
    try:
        encrypted = enc_marker.is_file() or data[:8] == b"Salted__"
    except OSError:
        encrypted = data[:8] == b"Salted__"
    if encrypted:
        try:
            data = _decrypt_bytes(data)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise RuntimeError(f"failed to decrypt secret {name}: {exc}") from exc
    return data.decode("utf-8", errors="replace").strip()


def delete_secret(name: str) -> None:
    path = secret_path(name)
    path.unlink(missing_ok=True)
    path.with_suffix(path.suffix + ".enc").unlink(missing_ok=True)


def resolve_token(
    *,
    inline: str | None = None,
    token_file: str | Path | None = None,
    secret_name: str | None = None,
) -> str:
    """Resolve a bearer token from secret name, explicit file, or legacy inline."""
    if secret_name:
        got = read_secret(secret_name)
        if got:
            return got
    if token_file:
        path = Path(str(token_file))
        try:
            if path.is_file():
                # Absolute path outside secrets dir (legacy) or secrets path.
                text = path.read_text(encoding="utf-8").strip()
                if text:
                    if path.with_suffix(path.suffix + ".enc").is_file() or text.startswith("Salted__"):
                        return _decrypt_bytes(path.read_bytes()).decode("utf-8").strip()
                    return text
        except OSError:
            pass
    return (inline or "").strip()


def migrate_inline_token(
    *,
    secret_name: str,
    inline: str,
    encrypt: bool | None = None,
) -> str:
    """Persist inline token into the secrets store; return the stored value."""
    value = (inline or "").strip()
    if not value:
        return read_secret(secret_name)
    existing = read_secret(secret_name)
    if existing == value:
        return existing
    write_secret(secret_name, value, encrypt=encrypt)
    return value


def rotate_secret(name: str, *, encrypt: bool | None = None) -> str:
    """Replace ``name`` with a fresh url-safe token; return the new value."""
    value = secrets.token_urlsafe(32)
    write_secret(name, value, encrypt=encrypt)
    return value


def persist_primary_peer_token(token: str, *, encrypt: bool | None = None) -> Path:
    """Store the primary pairwise/fleet peer bearer under a fixed secret name."""
    return write_secret("peer-primary.token", token, encrypt=encrypt)


def persist_qdrant_api_key(key: str, *, encrypt: bool | None = None) -> Path:
    """Store the local Qdrant API key under ``qdrant.api-key`` (0600)."""
    return write_secret(QDRANT_SECRET_NAME, key, encrypt=encrypt)


def qdrant_key_file_ref() -> str:
    """Env line pointing at the Qdrant API key secret (never embed the key)."""
    return f"QDRANT_API_KEY_FILE={secret_path(QDRANT_SECRET_NAME)}"


def resolve_qdrant_api_key(
    *,
    inline: str | None = None,
    key_file: str | Path | None = None,
) -> str:
    """Resolve Qdrant API key: secrets store, then ``*_FILE``, then inline env."""
    return resolve_token(
        inline=inline,
        token_file=key_file or os.environ.get("QDRANT_API_KEY_FILE"),
        secret_name=QDRANT_SECRET_NAME,
    )


def peer_env_token_refs() -> list[str]:
    """peer.env lines that point at the secrets store (never embed the bearer)."""
    path = secret_path("peer-primary.token")
    return [
        f"MARVINOS_PEER_TOKEN_FILE={path}",
    ]


def write_peer_env(
    path: Path,
    *,
    header_lines: list[str],
    token: str,
    extra_lines: list[str] | None = None,
) -> Path:
    """Atomically write peer.env with URLs/flags only; token goes to secrets."""
    persist_primary_peer_token(token)
    lines = list(header_lines) + peer_env_token_refs()
    if extra_lines:
        lines.extend(extra_lines)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o640)
    try:
        import grp

        os.chown(tmp, 0, grp.getgrnam("marvinos").gr_gid)
    except Exception:
        pass
    tmp.replace(path)
    return path


def migrate_peer_env_file(path: Path | None = None) -> bool:
    """Move inline MARVINOS_PEER_TOKEN / QDRANT_API_KEY out of peer.env if present."""
    env_path = Path(path) if path else Path(
        os.environ.get("MARVINOS_PEER_ENV", "/etc/marvinos/peer.env")
    )
    if not env_path.is_file():
        return False
    raw = env_path.read_text(encoding="utf-8")
    kept: list[str] = []
    token = ""
    qdrant_key = ""
    changed = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("MARVINOS_PEER_TOKEN=") and not stripped.startswith(
            "MARVINOS_PEER_TOKEN_FILE="
        ):
            token = stripped.split("=", 1)[1].strip().strip("'\"")
            changed = True
            continue
        if stripped.startswith("QDRANT_API_KEY=") and not stripped.startswith(
            "QDRANT_API_KEY_FILE="
        ):
            qdrant_key = stripped.split("=", 1)[1].strip().strip("'\"")
            changed = True
            continue
        if stripped.startswith("MARVINOS_PEER_TOKEN_FILE=") or stripped.startswith(
            "QDRANT_API_KEY_FILE="
        ):
            kept.append(line)
            continue
        kept.append(line)
    if token:
        persist_primary_peer_token(token)
    if qdrant_key:
        persist_qdrant_api_key(qdrant_key)
    if not any("MARVINOS_PEER_TOKEN_FILE=" in ln for ln in kept) and (
        token or secret_path("peer-primary.token").is_file()
    ):
        kept.extend(peer_env_token_refs())
        changed = True
    if qdrant_key and not any("QDRANT_API_KEY_FILE=" in ln for ln in kept):
        kept.append(qdrant_key_file_ref())
        changed = True
    if not changed:
        return False
    env_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o640)
    except OSError:
        pass
    return True


def migrate_system_env_file(path: Path | None = None) -> bool:
    """Move Qdrant/local-API tokens out of system.env into secrets / token files."""
    env_path = Path(path) if path else Path(
        os.environ.get("MARVINOS_SYSTEM_ENV", str(DEFAULT_SYSTEM_ENV))
    )
    if not env_path.is_file():
        return False
    raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    qdrant_key = ""
    changed = False
    has_qdrant_file = False
    for line in raw_lines:
        stripped = line.strip()
        if stripped.startswith("QDRANT_API_KEY_FILE="):
            has_qdrant_file = True
            kept.append(line)
            continue
        if stripped.startswith("QDRANT_API_KEY="):
            qdrant_key = stripped.split("=", 1)[1].strip().strip("'\"")
            changed = True
            continue
        if stripped.startswith("QDRANT__SERVICE__API_KEY="):
            if not qdrant_key:
                qdrant_key = stripped.split("=", 1)[1].strip().strip("'\"")
            changed = True
            continue
        if stripped.startswith("MARVINOS_LOCAL_API_TOKEN=") and not stripped.startswith(
            "MARVINOS_LOCAL_API_TOKEN_FILE="
        ):
            # Token stays in /etc/marvinos/local-api.token; do not keep env copy.
            changed = True
            continue
        kept.append(line)
    if qdrant_key:
        persist_qdrant_api_key(qdrant_key)
    if not has_qdrant_file and (
        qdrant_key or secret_path(QDRANT_SECRET_NAME).is_file()
    ):
        kept.append(qdrant_key_file_ref())
        changed = True
    if not changed:
        return False
    env_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o640)
    except OSError:
        pass
    return True


def migrate_native_env_file(path: Path | None = None) -> bool:
    """Strip inline Qdrant/local-API secrets from native.env; leave FILE refs."""
    env_path = Path(path) if path else Path(
        os.environ.get("MARVINOS_NATIVE_ENV", str(DEFAULT_NATIVE_ENV))
    )
    if not env_path.is_file():
        return False
    raw_lines = env_path.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    qdrant_key = ""
    changed = False
    has_qdrant_file = False
    has_local_file = False
    for line in raw_lines:
        stripped = line.strip()
        if stripped.startswith("QDRANT_API_KEY_FILE="):
            has_qdrant_file = True
            kept.append(line)
            continue
        if stripped.startswith("MARVINOS_LOCAL_API_TOKEN_FILE="):
            has_local_file = True
            kept.append(line)
            continue
        if stripped.startswith("QDRANT_API_KEY="):
            qdrant_key = stripped.split("=", 1)[1].strip().strip("'\"")
            changed = True
            continue
        if stripped.startswith("MARVINOS_LOCAL_API_TOKEN="):
            changed = True
            continue
        kept.append(line)
    if qdrant_key:
        persist_qdrant_api_key(qdrant_key)
    if not has_qdrant_file and (
        qdrant_key or secret_path(QDRANT_SECRET_NAME).is_file()
    ):
        kept.append(qdrant_key_file_ref())
        changed = True
    if not has_local_file:
        kept.append("MARVINOS_LOCAL_API_TOKEN_FILE=/etc/marvinos/local-api.token")
        changed = True
    if not changed:
        return False
    env_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    try:
        os.chmod(env_path, 0o640)
    except OSError:
        pass
    return True
