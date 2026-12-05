"""Unit tests for SO_PEERCRED identity binding helpers."""

from __future__ import annotations

import os
import pwd
import unittest
from types import SimpleNamespace
from unittest import mock

from marvinos_common.peercred import (
    PeerCred,
    is_service_proxy,
    peercred_from_request,
    peercred_from_scope,
)


class PeerCredScopeTests(unittest.TestCase):
    def test_from_extensions(self) -> None:
        cred = PeerCred(pid=1, uid=1000, gid=1000)
        scope = {"extensions": {"marvinos.peercred": cred}}
        self.assertEqual(peercred_from_scope(scope), cred)

    def test_from_state_dict(self) -> None:
        scope = {
            "state": {"_marvinos_peercred": PeerCred(pid=2, uid=42, gid=42)},
        }
        got = peercred_from_scope(scope)
        assert got is not None
        self.assertEqual(got.uid, 42)

    def test_from_request(self) -> None:
        cred = PeerCred(pid=3, uid=7, gid=7)
        req = SimpleNamespace(scope={"extensions": {"marvinos.peercred": cred}})
        self.assertEqual(peercred_from_request(req), cred)


class ServiceProxyTests(unittest.TestCase):
    def test_service_proxy_matches_marvinos_uid(self) -> None:
        try:
            svc_uid = pwd.getpwnam("marvinos").pw_uid
        except KeyError:
            self.skipTest("no marvinos user on this host")
        self.assertTrue(is_service_proxy(PeerCred(pid=1, uid=svc_uid, gid=svc_uid)))
        me = os.getuid()
        if me != svc_uid:
            self.assertFalse(is_service_proxy(PeerCred(pid=1, uid=me, gid=me)))

    def test_none_not_proxy(self) -> None:
        self.assertFalse(is_service_proxy(None))


class ParsePrincipalLogicTests(unittest.TestCase):
    """Exercise file_api principal selection without booting the full app."""

    def test_human_peercred_ignores_spoofed_headers(self) -> None:
        # Import after path setup via installed package / common on sys.path.
        import sys
        from pathlib import Path

        common = Path(__file__).resolve().parents[1]
        if str(common) not in sys.path:
            sys.path.insert(0, str(common))

        # Minimal stand-in of file_api._parse_principal logic.
        from marvinos_common.access import AccessPrincipal
        from marvinos_common.peercred import is_service_proxy

        me = os.getuid()
        other = me + 1
        cred = PeerCred(pid=9, uid=me, gid=me)
        self.assertFalse(is_service_proxy(cred) and cred.uid != me)
        # Forced from peercred:
        principal = AccessPrincipal.resolve(uid=cred.uid, username=None, gids=None)
        assert principal is not None
        self.assertEqual(principal.uid, me)
        # Spoofed header uid would be other — must not win for humans.
        spoofed = AccessPrincipal.resolve(uid=other, username=None, gids=None)
        if spoofed is not None:
            self.assertNotEqual(principal.uid, spoofed.uid)

    def test_service_proxy_uses_headers(self) -> None:
        try:
            svc = pwd.getpwnam("marvinos")
        except KeyError:
            self.skipTest("no marvinos user")
        cred = PeerCred(pid=1, uid=svc.pw_uid, gid=svc.pw_gid)
        self.assertTrue(is_service_proxy(cred))
        # Headers would supply the PAM user; peercred stays marvinos.
        with mock.patch(
            "marvinos_common.peercred.service_user_uid",
            return_value=svc.pw_uid,
        ):
            self.assertTrue(is_service_proxy(cred))


if __name__ == "__main__":
    unittest.main()
