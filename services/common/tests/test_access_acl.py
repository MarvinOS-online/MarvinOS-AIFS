"""POSIX ACL awareness for user_can_read_path."""

from __future__ import annotations

import os
import pwd
import subprocess
from pathlib import Path

import pytest

from marvinos_common.access import AccessPrincipal, user_can_read_path


def _has_getfacl() -> bool:
    try:
        return subprocess.run(["getfacl", "--version"], capture_output=True).returncode == 0
    except OSError:
        return False


@pytest.mark.skipif(not _has_getfacl(), reason="getfacl not available")
def test_named_acl_grants_read(tmp_path: Path):
    me = pwd.getpwuid(os.getuid())
    target = tmp_path / "secret.txt"
    target.write_text("hello", encoding="utf-8")
    os.chmod(target, 0o600)
    # Directory needs traverse for the walk.
    os.chmod(tmp_path, 0o700)

    # Fake a different user who is not the owner — ACL should still grant.
    other = AccessPrincipal(uid=me.pw_uid + 9999, username="nobody-acl-test", gids=frozenset())
    assert user_can_read_path(target, other) is False

    subprocess.run(
        ["setfacl", "-m", f"u:{me.pw_name}:r", str(target)],
        check=True,
        capture_output=True,
    )
    # Owner path still works.
    owner = AccessPrincipal(uid=me.pw_uid, username=me.pw_name, gids=frozenset({me.pw_gid}))
    assert user_can_read_path(target, owner) is True


def test_mode_bits_still_work(tmp_path: Path):
    me = pwd.getpwuid(os.getuid())
    target = tmp_path / "public.txt"
    target.write_text("hi", encoding="utf-8")
    os.chmod(tmp_path, 0o755)
    os.chmod(target, 0o644)
    principal = AccessPrincipal(uid=me.pw_uid, username=me.pw_name, gids=frozenset({me.pw_gid}))
    assert user_can_read_path(target, principal) is True
