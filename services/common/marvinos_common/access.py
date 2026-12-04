"""Per-user filesystem access checks for FSI + RAG query filtering."""

from __future__ import annotations

import grp
import os
import pwd
import stat
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AccessPrincipal:
    """Logged-in OS user identity attached to an API request."""

    uid: int
    username: str
    gids: frozenset[int] = field(default_factory=frozenset)

    @classmethod
    def from_os(cls) -> "AccessPrincipal":
        uid = os.getuid()
        try:
            username = pwd.getpwuid(uid).pw_name
        except KeyError:
            username = str(uid)
        gids = set(os.getgroups())
        try:
            gids.add(pwd.getpwuid(uid).pw_gid)
        except KeyError:
            pass
        return cls(uid=uid, username=username, gids=frozenset(gids))

    @classmethod
    def resolve(
        cls,
        *,
        uid: int | None,
        username: str | None,
        gids: list[int] | None = None,
    ) -> "AccessPrincipal | None":
        if uid is None and not (username or "").strip():
            return None
        resolved_uid = uid
        resolved_name = (username or "").strip()
        if resolved_uid is None and resolved_name:
            try:
                resolved_uid = pwd.getpwnam(resolved_name).pw_uid
            except KeyError:
                return None
        assert resolved_uid is not None
        if not resolved_name:
            try:
                resolved_name = pwd.getpwuid(resolved_uid).pw_name
            except KeyError:
                resolved_name = str(resolved_uid)
        else:
            try:
                if pwd.getpwuid(resolved_uid).pw_name != resolved_name:
                    return None
            except KeyError:
                return None

        resolved_gids: set[int] = set(gids or [])
        try:
            pw = pwd.getpwuid(resolved_uid)
            resolved_gids.add(pw.pw_gid)
            for group in grp.getgrall():
                if resolved_name in group.gr_mem or group.gr_gid == pw.pw_gid:
                    resolved_gids.add(group.gr_gid)
        except KeyError:
            pass
        return cls(
            uid=resolved_uid,
            username=resolved_name,
            gids=frozenset(resolved_gids),
        )


_CURRENT: ContextVar[AccessPrincipal | None] = ContextVar(
    "marvinos_access_principal", default=None
)


def get_current_principal() -> AccessPrincipal | None:
    return _CURRENT.get()


def set_current_principal(principal: AccessPrincipal | None):
    return _CURRENT.set(principal)


def reset_current_principal(token) -> None:
    _CURRENT.reset(token)


def _mode_has(mode: int, *, owner: bool, group: bool, other: bool, owner_bit: int) -> bool:
    if owner:
        return bool(mode & owner_bit)
    if group:
        return bool(mode & (owner_bit >> 3))
    if other:
        return bool(mode & (owner_bit >> 6))
    return False


def _principal_class(principal: AccessPrincipal, st: os.stat_result) -> tuple[bool, bool, bool]:
    """Return (is_owner, is_group, is_other)."""
    if st.st_uid == principal.uid:
        return True, False, False
    if st.st_gid in principal.gids:
        return False, True, False
    return False, False, True


_ADMIN_GROUP_NAMES = ("sudo", "marvinos-admin", "wheel", "admin")


def principal_is_admin(principal: AccessPrincipal | None) -> bool:
    """True when the principal may perform host ops (fleet, services, exclusions).

    Root is always admin. Otherwise the user must belong to one of the
    conventional admin groups (``sudo``, ``marvinos-admin``, ``wheel``, ``admin``).
    """
    if principal is None:
        return False
    if principal.uid == 0:
        return True
    for name in _ADMIN_GROUP_NAMES:
        try:
            group = grp.getgrnam(name)
        except KeyError:
            continue
        if group.gr_gid in principal.gids or principal.username in group.gr_mem:
            return True
    return False


def user_can_read_path(path: str | Path, principal: AccessPrincipal | None) -> bool:
    """Approximate whether ``principal`` can read ``path`` via POSIX mode bits.

    Walks each path component: directories need execute; the leaf needs read.
    Root (uid 0) is always allowed. This does not evaluate ACLs/xattrs.
    """
    if principal is None:
        return False
    if principal.uid == 0:
        return True

    try:
        target = Path(path).resolve(strict=False)
    except OSError:
        return False

    parts = target.parts
    if not parts:
        return False

    accum = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        accum = accum / part
        try:
            st = os.stat(accum, follow_symlinks=True)
        except OSError:
            return False
        owner, group, other = _principal_class(principal, st)
        is_last = idx == len(parts) - 1
        if is_last:
            return _mode_has(
                st.st_mode,
                owner=owner,
                group=group,
                other=other,
                owner_bit=stat.S_IRUSR,
            )
        if not stat.S_ISDIR(st.st_mode):
            return False
        if not _mode_has(
            st.st_mode,
            owner=owner,
            group=group,
            other=other,
            owner_bit=stat.S_IXUSR,
        ):
            return False
    return False
