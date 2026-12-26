"""Tests for desktop user grant helpers (CLI option 1)."""

from __future__ import annotations

import os
import pwd
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from marvinos_common.desktop_users import (
    list_desktop_users,
    parse_desktop_users_env,
    validate_desktop_username,
)


class ValidateDesktopUsernameTests(unittest.TestCase):
    def test_rejects_system_names(self) -> None:
        with self.assertRaises(ValueError):
            validate_desktop_username("root")
        with self.assertRaises(ValueError):
            validate_desktop_username("marvinos")
        with self.assertRaises(ValueError):
            validate_desktop_username("")

    def test_rejects_missing_user(self) -> None:
        with self.assertRaises(ValueError):
            validate_desktop_username("no-such-user-marvinos-xyz")

    def test_accepts_current_user_if_uid_ge_1000(self) -> None:
        me = pwd.getpwuid(os.getuid())
        if me.pw_uid < 1000:
            self.skipTest("current uid < 1000")
        self.assertEqual(validate_desktop_username(me.pw_name), me.pw_name)

    def test_accepts_directory_style_name(self) -> None:
        fake = mock.Mock(pw_name="alice@ad.test", pw_uid=200001)
        with mock.patch("marvinos_common.desktop_users.pwd.getpwnam", return_value=fake):
            self.assertEqual(validate_desktop_username("alice@ad.test"), "alice@ad.test")


class ParseEnvTests(unittest.TestCase):
    def test_parse_comma_list(self) -> None:
        me = pwd.getpwuid(os.getuid())
        if me.pw_uid < 1000:
            self.skipTest("current uid < 1000")
        got = parse_desktop_users_env(f"root,{me.pw_name},marvinos, ")
        self.assertEqual(got, [me.pw_name])


class ListDesktopUsersTests(unittest.TestCase):
    def test_empty_without_token(self) -> None:
        with mock.patch(
            "marvinos_common.desktop_users.resolve_token_file",
            return_value=None,
        ):
            self.assertEqual(list_desktop_users(), [])

    def test_reads_acl_names(self) -> None:
        me = pwd.getpwuid(os.getuid()).pw_name
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local-api.token"
            path.write_text("tok\n", encoding="utf-8")
            # Simulate getfacl output.
            fake = (
                f"# file: {path}\n"
                "user::rw-\n"
                f"user:{me}:r--\n"
                "group::r--\n"
                "mask::r--\n"
                "other::---\n"
            )
            with mock.patch(
                "marvinos_common.desktop_users.resolve_token_file",
                return_value=path,
            ), mock.patch(
                "marvinos_common.desktop_users._have_setfacl",
                return_value=True,
            ), mock.patch(
                "subprocess.run",
                return_value=mock.Mock(returncode=0, stdout=fake, stderr=""),
            ):
                self.assertIn(me, list_desktop_users())

    def test_reads_numeric_acl_uid(self) -> None:
        me = pwd.getpwuid(os.getuid())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local-api.token"
            path.write_text("tok\n", encoding="utf-8")
            fake = (
                f"# file: {path}\n"
                "user::rw-\n"
                f"user:{me.pw_uid}:r--\n"
                "group::r--\n"
                "mask::r--\n"
                "other::---\n"
            )
            with mock.patch(
                "marvinos_common.desktop_users.resolve_token_file",
                return_value=path,
            ), mock.patch(
                "marvinos_common.desktop_users._have_setfacl",
                return_value=True,
            ), mock.patch(
                "subprocess.run",
                return_value=mock.Mock(returncode=0, stdout=fake, stderr=""),
            ):
                self.assertIn(me.pw_name, list_desktop_users())


if __name__ == "__main__":
    unittest.main()
