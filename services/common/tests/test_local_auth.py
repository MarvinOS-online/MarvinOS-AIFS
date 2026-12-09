"""Tests for local API token ACL binding and query-token allowlist."""

from __future__ import annotations

import os
import pwd
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from marvinos_common.local_auth import (
    query_token_allowed,
    token_readable_by_user,
)


class QueryTokenAllowedTests(unittest.TestCase):
    def test_allows_get_content_and_text(self) -> None:
        self.assertTrue(query_token_allowed("GET", "/files/42/content"))
        self.assertTrue(query_token_allowed("GET", "/files/7/text"))
        self.assertTrue(query_token_allowed("GET", "/files/by-path"))

    def test_rejects_ops_and_mutations(self) -> None:
        self.assertFalse(query_token_allowed("GET", "/ops/peer/status"))
        self.assertFalse(query_token_allowed("POST", "/files/42/content"))
        self.assertFalse(query_token_allowed("GET", "/files"))
        self.assertFalse(query_token_allowed("GET", "/search"))


class TokenReadableByUserTests(unittest.TestCase):
    def test_owner_is_readable(self) -> None:
        me = pwd.getpwuid(os.getuid()).pw_name
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local-api.token"
            path.write_text("secret-token\n", encoding="utf-8")
            os.chmod(path, 0o600)
            with mock.patch(
                "marvinos_common.local_auth.resolve_token_file",
                return_value=path,
            ):
                self.assertTrue(token_readable_by_user(me))
                self.assertFalse(token_readable_by_user(""))
                self.assertFalse(token_readable_by_user("no-such-user-xyz"))

    def test_non_owner_without_acl_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "local-api.token"
            path.write_text("secret-token\n", encoding="utf-8")
            os.chmod(path, 0o600)
            # Resolve as owned by root-like uid that is not current user when possible.
            # If we are root, skip (CI/dev often not root).
            if os.getuid() == 0:
                self.skipTest("running as root; non-owner check not meaningful")
            # File is owned by current user; claim a different real user if available.
            others = [p.pw_name for p in pwd.getpwall() if p.pw_uid not in (0, os.getuid())]
            if not others:
                self.skipTest("no alternate local user")
            with mock.patch(
                "marvinos_common.local_auth.resolve_token_file",
                return_value=path,
            ):
                # getfacl may grant nothing; owner-only → denied for other user
                self.assertFalse(token_readable_by_user(others[0]))


if __name__ == "__main__":
    unittest.main()
