"""Middleware identity rules: human peercred ignores headers; service proxy trusts them."""

from __future__ import annotations

import os
import pwd
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_COMMON = Path(__file__).resolve().parents[1]
_FILE_API = Path(__file__).resolve().parents[2] / "file_api"
for p in (_COMMON, _FILE_API):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


class FileApiParsePrincipalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Avoid touching real data dirs when importing file_api.main.
        os.environ.setdefault("MARVINOS_ENFORCE_USER_ACCESS", "true")
        os.environ.setdefault("INDEXER_DATA_DIR", "/tmp/marvinos-test-indexer")
        os.environ.setdefault("INDEXER_CONFIG_DIR", "/tmp/marvinos-test-indexer/config")
        os.environ.setdefault("INDEXER_LOGS_DIR", "/tmp/marvinos-test-indexer/logs")
        os.environ.setdefault("PROMPTS_DIR", "/tmp/marvinos-test-indexer/prompts")
        os.environ.setdefault("FSI_DB_PATH", "/tmp/marvinos-test-indexer/fsi.db")
        Path(os.environ["INDEXER_CONFIG_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["INDEXER_LOGS_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(os.environ["PROMPTS_DIR"]).mkdir(parents=True, exist_ok=True)

    def _req(self, *, headers: dict[str, str], peercred, client_host: str = "unix"):
        from marvinos_common.peercred import PEERCRED_SCOPE_KEY

        scope = {
            "type": "http",
            "client": (client_host, 0),
            "extensions": {},
            "state": {},
        }
        if peercred is not None:
            scope["extensions"][PEERCRED_SCOPE_KEY] = peercred
        return SimpleNamespace(scope=scope, headers=headers, client=SimpleNamespace(host=client_host))

    def test_human_peercred_forces_uid_ignores_header(self) -> None:
        from marvinos_common.peercred import PeerCred
        import main as file_api

        me = os.getuid()
        # Spoof a different uid in headers.
        spoof = me + 9999
        req = self._req(
            headers={
                "x-marvinos-uid": str(spoof),
                "x-marvinos-user": "spoofed",
            },
            peercred=PeerCred(pid=1, uid=me, gid=me),
        )
        principal = file_api._parse_principal(req)
        assert principal is not None
        self.assertEqual(principal.uid, me)
        self.assertNotEqual(principal.uid, spoof)

    def test_service_proxy_honors_pam_headers(self) -> None:
        from marvinos_common.peercred import PeerCred
        import main as file_api

        try:
            svc = pwd.getpwnam("marvinos")
        except KeyError:
            self.skipTest("no marvinos user")
        me = pwd.getpwuid(os.getuid())
        if me.pw_uid < 1000:
            self.skipTest("need a normal user for PAM header target")
        req = self._req(
            headers={
                "x-marvinos-uid": str(me.pw_uid),
                "x-marvinos-user": me.pw_name,
            },
            peercred=PeerCred(pid=1, uid=svc.pw_uid, gid=svc.pw_gid),
        )
        with mock.patch(
            "main.is_service_proxy",
            return_value=True,
        ):
            principal = file_api._parse_principal(req)
        assert principal is not None
        self.assertEqual(principal.uid, me.pw_uid)
        self.assertEqual(principal.username, me.pw_name)

    def test_tcp_without_peercred_rejects_identity(self) -> None:
        import main as file_api

        req = self._req(
            headers={
                "x-marvinos-uid": str(os.getuid()),
                "x-marvinos-user": pwd.getpwuid(os.getuid()).pw_name,
            },
            peercred=None,
            client_host="127.0.0.1",
        )
        self.assertIsNone(file_api._parse_principal(req))


if __name__ == "__main__":
    unittest.main()
