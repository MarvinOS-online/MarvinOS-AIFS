"""Grant / revoke desktop users access to the MarvinOS local API token.

ACL on token files + config dir, and membership in the ``marvinos`` group so
the user can connect to the File API Unix socket.

Users are resolved through NSS, so local accounts and directory accounts
published by a Debian identity stack both work. Setup still enrolls local
``/etc/passwd`` users. Directory users are granted on first interactive login
or with ``marvinos-peer allow-desktop-user``.

Enrollment paths:
  - ``marvinos-setup`` / ``install-systemd.sh`` (SUDO_USER, env list, or
    interactive UID≥1000 scan when unattended)
  - ``marvinos-peer allow-desktop-user``
  - PAM interactive login via ``grant-desktop-on-login.sh`` (new users created
    later are granted on first login)
"""

from __future__ import annotations

import grp
import os
import pwd
import subprocess
from pathlib import Path

from marvinos_common.local_auth import DEFAULT_TOKEN_PATHS, resolve_token_file
from marvinos_common.peercred import DEFAULT_SERVICE_USER, file_api_sock_path

_SYSTEM_NAMES = frozenset(
    {
        "root",
        "daemon",
        "bin",
        "sys",
        "sync",
        "games",
        "man",
        "lp",
        "mail",
        "news",
        "uucp",
        "proxy",
        "www-data",
        "backup",
        "list",
        "irc",
        "gnats",
        "nobody",
        "systemd-network",
        "systemd-resolve",
        "messagebus",
        "sshd",
        "_apt",
        "polkitd",
        "marvinos",
        DEFAULT_SERVICE_USER,
    }
)


def _data_root() -> Path:
    return Path(os.environ.get("MARVINOS_DATA_ROOT") or "/opt/MarvinOS_Data")


def token_paths_for_acl() -> list[Path]:
    paths: list[Path] = []
    seen: set[str] = set()
    for p in (
        Path("/etc/marvinos/local-api.token"),
        _data_root() / "indexer" / "config" / "local-api.token",
        *DEFAULT_TOKEN_PATHS,
    ):
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        paths.append(p)
    resolved = resolve_token_file()
    if resolved is not None and str(resolved) not in seen:
        paths.append(resolved)
    return paths


def config_dir_for_acl() -> Path:
    env = (os.environ.get("INDEXER_CONFIG_DIR") or "").strip()
    if env:
        return Path(env)
    return _data_root() / "indexer" / "config"


def logs_dir_for_acl() -> Path:
    env = (os.environ.get("INDEXER_LOGS_DIR") or "").strip()
    if env:
        return Path(env)
    return _data_root() / "indexer" / "logs"


def validate_desktop_username(name: str) -> str:
    user = (name or "").strip()
    if not user or user in _SYSTEM_NAMES or user.startswith("_"):
        raise ValueError(f"refusing desktop grant for system/invalid user: {name!r}")
    try:
        pw = pwd.getpwnam(user)
    except KeyError as exc:
        raise ValueError(f"no such user: {user}") from exc
    canonical = str(pw.pw_name or user).strip() or user
    if canonical in _SYSTEM_NAMES or canonical.startswith("_"):
        raise ValueError(f"refusing desktop grant for system/invalid user: {canonical!r}")
    # Debian regular users are typically uid >= 1000. Directory-mapped uids are higher.
    if pw.pw_uid < 1000:
        raise ValueError(f"refusing desktop grant for system uid {pw.pw_uid}: {canonical}")
    return canonical


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=10.0)


def _acl_subjects(username: str) -> list[str]:
    """ACL subject specs for a user: numeric uid first, then the NSS name."""
    subjects: list[str] = []
    try:
        uid = int(pwd.getpwnam(username).pw_uid)
        subjects.append(f"u:{uid}")
    except KeyError:
        uid = None
    name = (username or "").strip()
    if name and (uid is None or name != str(uid)):
        subjects.append(f"u:{name}")
    return subjects


def _set_user_acl(path: Path, username: str, perms: str, *, recursive: bool = False, default: bool = False) -> None:
    for subject in _acl_subjects(username):
        cmd = ["setfacl"]
        if recursive:
            cmd.append("-R")
        if default:
            cmd.append("-d")
        cmd.extend(["-m", f"{subject}:{perms}", str(path)])
        _run(cmd)


def _clear_user_acl(path: Path, username: str, *, recursive: bool = False, default: bool = False) -> None:
    for subject in _acl_subjects(username):
        cmd = ["setfacl"]
        if recursive:
            cmd.append("-R")
        if default:
            cmd.append("-d")
        cmd.extend(["-x", subject, str(path)])
        _run(cmd)


def _ensure_group_member(username: str, group: str = DEFAULT_SERVICE_USER) -> None:
    try:
        grp.getgrnam(group)
    except KeyError:
        _run(["groupadd", "--system", group])
    try:
        members = set(grp.getgrnam(group).gr_mem)
        if username in members:
            return
    except KeyError:
        pass
    # gpasswd can add NSS users to a local group. usermod often cannot.
    _run(["gpasswd", "-a", username, group])
    try:
        members = set(grp.getgrnam(group).gr_mem)
        if username in members:
            return
    except KeyError:
        pass
    _run(["usermod", "-aG", group, username])


def _remove_group_member(username: str, group: str = DEFAULT_SERVICE_USER) -> None:
    # Prefer gpasswd; ignore failure if not a member.
    _run(["gpasswd", "-d", username, group])


def grant_desktop_user(username: str) -> str:
    """Apply token/config ACLs and marvinos group membership. Returns canonical name."""
    if os.geteuid() != 0:
        raise PermissionError("grant_desktop_user requires root")
    user = validate_desktop_username(username)
    if not _have_setfacl():
        raise RuntimeError("setfacl is required for desktop user grants")

    cfg = config_dir_for_acl()
    cfg.mkdir(parents=True, exist_ok=True)
    _set_user_acl(cfg, user, "rwX", recursive=True)
    _set_user_acl(cfg, user, "rwX", recursive=True, default=True)
    logs = logs_dir_for_acl()
    if logs.is_dir():
        _set_user_acl(logs, user, "rX", recursive=True)

    for path in token_paths_for_acl():
        if path.is_file():
            _set_user_acl(path, user, "r")

    _ensure_group_member(user)
    sock = file_api_sock_path()
    if os.path.exists(sock):
        _set_user_acl(Path(sock), user, "rw")
        _set_user_acl(Path(sock).parent, user, "rwX")
    return user


def revoke_desktop_user(username: str, *, force: bool = False) -> str:
    """Remove token/config ACLs and marvinos group membership."""
    if os.geteuid() != 0:
        raise PermissionError("revoke_desktop_user requires root")
    user = (username or "").strip()
    if not user:
        raise ValueError("username required")
    try:
        pw = pwd.getpwnam(user)
    except KeyError as exc:
        raise ValueError(f"no such user: {user}") from exc
    user = str(pw.pw_name or user).strip() or user

    setup_user = (os.environ.get("MARVINOS_SETUP_USER") or "").strip()
    if not force and setup_user and user == setup_user:
        raise ValueError(
            f"refusing to revoke setup user {user!r} without --force "
            "(set MARVINOS_SETUP_USER / use force)"
        )

    if _have_setfacl():
        cfg = config_dir_for_acl()
        if cfg.exists():
            _clear_user_acl(cfg, user, recursive=True)
            _clear_user_acl(cfg, user, recursive=True, default=True)
        logs = logs_dir_for_acl()
        if logs.is_dir():
            _clear_user_acl(logs, user, recursive=True)
        for path in token_paths_for_acl():
            if path.is_file():
                _clear_user_acl(path, user)
        sock = file_api_sock_path()
        if os.path.exists(sock):
            _clear_user_acl(Path(sock), user)

    _remove_group_member(user)
    return user


def list_desktop_users() -> list[str]:
    """Return usernames with a read ACL on the local API token."""
    path = resolve_token_file()
    if path is None or not path.is_file():
        return []
    if not _have_setfacl():
        return []
    try:
        out = subprocess.run(
            ["getfacl", "-cp", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    names: list[str] = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line.startswith("user:") or line.startswith("user::"):
            continue
        # user:alice:r--
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        name = parts[1].strip()
        perms = parts[2].split("\t", 1)[0].strip()
        if not name or name in _SYSTEM_NAMES:
            continue
        if name.isdigit():
            try:
                name = pwd.getpwuid(int(name)).pw_name
            except (KeyError, ValueError):
                continue
        if not name or name in _SYSTEM_NAMES:
            continue
        if perms[:1] == "r" or "r" in perms[:3]:
            names.append(name)
    # stable unique
    seen: set[str] = set()
    out_names: list[str] = []
    for n in names:
        if n in seen:
            continue
        seen.add(n)
        out_names.append(n)
    return out_names


def parse_desktop_users_env(raw: str | None) -> list[str]:
    """Parse MARVINOS_DESKTOP_USERS=alice,bob into validated names (skip invalid)."""
    if not raw:
        return []
    result: list[str] = []
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.append(validate_desktop_username(part))
        except ValueError:
            continue
    return result


def _have_setfacl() -> bool:
    from shutil import which

    return which("setfacl") is not None
