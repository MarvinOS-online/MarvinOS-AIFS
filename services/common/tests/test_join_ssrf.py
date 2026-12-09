"""Tests for peer/fleet join SSRF allowlist."""

from __future__ import annotations

import unittest
from unittest import mock

from marvinos_common.peer_trust import PeerTrustError, assert_join_target_allowed


class JoinTargetAllowedTests(unittest.TestCase):
    def test_allows_marvinos_online_and_rfc1918(self) -> None:
        self.assertEqual(
            assert_join_target_allowed("https://omen.marvinos.online:8443"),
            "https://omen.marvinos.online:8443",
        )
        self.assertEqual(
            assert_join_target_allowed("https://10.9.0.132:8443"),
            "https://10.9.0.132:8443",
        )
        self.assertEqual(
            assert_join_target_allowed("10.9.0.129"),
            "https://10.9.0.129:8443",
        )
        self.assertEqual(
            assert_join_target_allowed("https://127.0.0.1:8443"),
            "https://127.0.0.1:8443",
        )

    def test_rejects_public_wrong_port_http_and_link_local(self) -> None:
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("https://evil.example:443")
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("https://evil.example.com:8443")
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("http://10.9.0.132:8443")
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("https://10.9.0.132:443")
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("https://169.254.169.254:8443")
        with self.assertRaises(PeerTrustError):
            assert_join_target_allowed("https://8.8.8.8:8443")

    def test_allows_known_peer_link_host(self) -> None:
        with mock.patch(
            "marvinos_common.peer_trust._known_join_hosts",
            return_value={"trusted.example"},
        ):
            self.assertEqual(
                assert_join_target_allowed("https://trusted.example:8443"),
                "https://trusted.example:8443",
            )


if __name__ == "__main__":
    unittest.main()
