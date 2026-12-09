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


def _acl_allows(
    path: Path,
    principal: AccessPrincipal,
    *,
    need_read: bool,
    need_exec: bool,
) -> bool | None:
    """Return True/False from POSIX ACL when present; None if ACL unavailable."""
    import subprocess

    try:
        out = subprocess.run(
            ["getfacl", "-cp", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    # No ACL mask line → classical mode bits only (caller decides).
    lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    if not any(ln.startswith("mask::") or ln.startswith("user:") for ln in lines):
        return None

    def _perms_ok(perms: str) -> bool:
        # perms like rwx / r-x / r--
        p = (perms or "")[:3].ljust(3, "-")
        if need_read and p[0] != "r":
            return False
        if need_exec and p[2] != "x":
            return False
        return True

    # Named user entry wins when present.
    needle = f"user:{principal.username}:"
    for ln in lines:
        if ln.startswith(needle):
            return _perms_ok(ln[len(needle) :])
    # Owning-user ACL entry (user::) when the principal owns the inode.
    try:
        st = os.stat(path, follow_symlinks=True)
        if st.st_uid == principal.uid:
            for ln in lines:
                if ln.startswith("user::"):
                    return _perms_ok(ln[len("user::") :])
    except OSError:
        pass
    # Group ACL entries for any of the principal's groups.
    try:
        import grp as _grp

        names = set()
        for gid in principal.gids:
            try:
                names.add(_grp.getgrgid(gid).gr_name)
            except KeyError:
                continue
    except Exception:
        names = set()
    for ln in lines:
        if not ln.startswith("group:") or ln.startswith("group::"):
            continue
        # group:name:perms
        rest = ln[len("group:") :]
        if ":" not in rest:
            continue
        gname, perms = rest.split(":", 1)
        if gname in names and _perms_ok(perms):
            return True
    # Fall through: ACL present but no matching allow → deny named access unless other::
    for ln in lines:
        if ln.startswith("other::"):
            return _perms_ok(ln[len("other::") :])
    return False


def user_can_read_path(path: str | Path, principal: AccessPrincipal | None) -> bool:
    """Whether ``principal`` can read ``path`` via POSIX mode bits and ACLs.

    Walks each path component: directories need execute; the leaf needs read.
    Root (uid 0) is always allowed. When a POSIX ACL is present, named user /
    group grants are honored (via ``getfacl``).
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
        is_last = idx == len(parts) - 1
        need_read = is_last
        need_exec = not is_last
        if not is_last and not stat.S_ISDIR(st.st_mode):
            return False

        acl = _acl_allows(
            accum, principal, need_read=need_read, need_exec=need_exec
        )
        if acl is True:
            continue
        if acl is False:
            # ACL present and no grant — still allow if classical owner bits say so
            # for the file owner (ACL user:: mirrors owner).
            owner, group, other = _principal_class(principal, st)
            if is_last:
                if not _mode_has(
                    st.st_mode,
                    owner=owner,
                    group=group,
                    other=other,
                    owner_bit=stat.S_IRUSR,
                ):
                    return False
            else:
                if not _mode_has(
                    st.st_mode,
                    owner=owner,
                    group=group,
                    other=other,
                    owner_bit=stat.S_IXUSR,
                ):
                    return False
            continue

        owner, group, other = _principal_class(principal, st)
        if is_last:
            if not _mode_has(
                st.st_mode,
                owner=owner,
                group=group,
                other=other,
                owner_bit=stat.S_IRUSR,
            ):
                return False
        else:
            if not _mode_has(
                st.st_mode,
                owner=owner,
                group=group,
                other=other,
                owner_bit=stat.S_IXUSR,
            ):
                return False
    return True
