"""NSS identity helpers used by search, ACLs, and desktop grants."""

from __future__ import annotations

import os
import pwd
import unittest
from types import SimpleNamespace
from unittest import mock

from marvinos_common.access import (
    AccessPrincipal,
    acl_user_needles,
    home_dir_for_username,
    nss_group_ids,
    path_is_foreign_home,
)
from marvinos_common.desktop_users import validate_desktop_username


def _passwd_map(name: str) -> SimpleNamespace:
    table = {
        "alice@ad.test": SimpleNamespace(
            pw_name="alice@ad.test",
            pw_dir="/home/alice@ad.test",
            pw_uid=200001,
            pw_gid=200000,
        ),
        "alice": SimpleNamespace(
            pw_name="alice",
            pw_dir="/home/alice@ad.test",
            pw_uid=200001,
            pw_gid=200000,
        ),
        "ann": SimpleNamespace(pw_name="ann", pw_dir="/home/ann", pw_uid=1001, pw_gid=1001),
    }
    if name not in table:
        raise KeyError(name)
    return table[name]


class NssIdentityTests(unittest.TestCase):
    def test_local_user_home_matches_passwd(self) -> None:
        me = pwd.getpwuid(os.getuid())
        self.assertEqual(home_dir_for_username(me.pw_name), me.pw_dir.rstrip("/"))
        self.assertFalse(path_is_foreign_home(f"{me.pw_dir.rstrip('/')}/docs/a.txt", me.pw_name))
        self.assertFalse(path_is_foreign_home("/opt/MarvinOS_Data/readme.txt", me.pw_name))

    def test_directory_home_uses_nss_path_not_short_name(self) -> None:
        with mock.patch("marvinos_common.access.pwd.getpwnam", side_effect=_passwd_map):
            self.assertEqual(home_dir_for_username("alice@ad.test"), "/home/alice@ad.test")
            self.assertFalse(path_is_foreign_home("/home/alice@ad.test/docs/a.txt", "alice@ad.test"))
            self.assertTrue(path_is_foreign_home("/home/bob@ad.test/docs/a.txt", "alice@ad.test"))
            self.assertFalse("/home/alice@ad.test/docs/a.txt".startswith("/home/alice/"))

    def test_short_name_with_qualified_home(self) -> None:
        with mock.patch("marvinos_common.access.pwd.getpwnam", side_effect=_passwd_map):
            self.assertFalse(path_is_foreign_home("/home/alice@ad.test/notes.txt", "alice"))
            self.assertTrue(path_is_foreign_home("/home/bob@ad.test/notes.txt", "alice"))

    def test_home_prefix_does_not_match_longer_username(self) -> None:
        with mock.patch("marvinos_common.access.pwd.getpwnam", side_effect=_passwd_map):
            self.assertTrue(path_is_foreign_home("/home/anna/notes.txt", "ann"))
            self.assertFalse(path_is_foreign_home("/home/ann/notes.txt", "ann"))

    def test_unknown_user_falls_back_to_constructed_home(self) -> None:
        with mock.patch("marvinos_common.access.pwd.getpwnam", side_effect=KeyError("missing")):
            self.assertEqual(home_dir_for_username("loki"), "/home/loki")
            self.assertFalse(path_is_foreign_home("/home/loki/a.txt", "loki"))
            self.assertTrue(path_is_foreign_home("/home/other/a.txt", "loki"))

    def test_nss_group_ids_uses_getgrouplist(self) -> None:
        me = pwd.getpwuid(os.getuid())
        gids = nss_group_ids(me.pw_name, me.pw_gid)
        self.assertIn(me.pw_gid, gids)
        principal = AccessPrincipal.resolve(uid=me.pw_uid, username=me.pw_name)
        self.assertIsNotNone(principal)
        assert principal is not None
        self.assertIn(me.pw_gid, principal.gids)

    def test_acl_needles_include_uid_and_qualified_name(self) -> None:
        self.assertEqual(
            acl_user_needles("alice@ad.test", 200001),
            ("user:alice@ad.test:", "user:200001:"),
        )

    def test_validate_desktop_username_returns_canonical_nss_name(self) -> None:
        pw = SimpleNamespace(pw_name="alice@ad.test", pw_uid=200001)
        with mock.patch("marvinos_common.desktop_users.pwd.getpwnam", return_value=pw):
            self.assertEqual(validate_desktop_username("alice@ad.test"), "alice@ad.test")


if __name__ == "__main__":
    unittest.main()
