"""Phase-one helpers: pre-update policy, diagnose redaction, disk summary, CLI JSON."""

from __future__ import annotations

import json
from pathlib import Path

from marvinos_common import snapshots
from marvinos_common.cli import build_parser
from marvinos_common.diagnose import redact_text
from marvinos_common.disk_space import disk_space_summary, largest_indexed_directories
from marvinos_common.pre_update import transaction_needs_snapshot
from marvinos_common.snapshots import prune_locked


def test_single_unrelated_install_skips_snapshot():
    needed, reason = transaction_needs_snapshot(
        ["cowsay"],
        ["apt-get install cowsay"],
    )
    assert needed is False
    assert "unrelated" in reason


def test_marvinos_and_upgrade_need_snapshot():
    needed, reason = transaction_needs_snapshot(
        ["marvinos-desktop"],
        ["apt-get install /tmp/marvinos-desktop_2026.12.23.0356_amd64.deb"],
    )
    assert needed is True
    assert "MarvinOS" in reason
    needed, reason = transaction_needs_snapshot([], ["apt-get upgrade"])
    assert needed is True
    assert "upgrade" in reason
    needed, reason = transaction_needs_snapshot([], ["unattended-upgrade"])
    assert needed is True


def test_redaction_removes_secrets():
    raw = (
        "Authorization: Bearer super-secret-token\n"
        "invite_code=ABCD1234EFGH\n"
        "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"
        "LUKS passphrase: hunter2\n"
    )
    cleaned = redact_text(raw)
    assert "super-secret-token" not in cleaned
    assert "ABCD1234EFGH" not in cleaned
    assert "BEGIN PRIVATE KEY" not in cleaned
    assert "hunter2" not in cleaned
    assert "[redacted]" in cleaned


def test_cli_json_flag_and_no_deferred_commands():
    parser = build_parser()
    args = parser.parse_args(["health", "--json"])
    assert args.json is True
    help_text = parser.format_help()
    assert "ocr" not in help_text
    assert "share" not in help_text


def test_disk_summary_has_cap_and_skips_smart(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "marvinos_common.disk_space.capability",
        lambda: {"supported": True, "reason": ""},
    )
    monkeypatch.setattr(
        "marvinos_common.disk_space.overview",
        lambda: {
            "space": {
                "volume_bytes": 1000,
                "used_bytes": 100,
                "cap_percent": 25,
                "cap_bytes": 250,
                "over_cap": False,
            }
        },
    )
    summary = disk_space_summary(None)
    assert summary["snapshots"]["cap_percent"] == 25
    assert "smart" not in json.dumps(summary).lower()
    assert "directories" in summary


class _FakeRepo:
    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, _sql):
        return [
            {"path": "/home/me/docs/a.txt", "size": 10},
            {"path": "/home/me/docs/b.txt", "size": 30},
            {"path": "/var/lib/x", "size": 5},
        ]


def test_largest_indexed_directories_home_filter():
    rows = largest_indexed_directories(_FakeRepo(), home_only=True)
    assert rows[0]["path"] == "/home/me/docs"
    assert rows[0]["bytes"] == 40
    assert all(str(row["path"]).startswith("/home") for row in rows)


def test_prune_skips_pinned_pre_update(monkeypatch, tmp_path):
    gens = [
        {"id": "new", "kind": "manual"},
        {"id": "pinned", "kind": "pre-update"},
        {"id": "old", "kind": "scheduled"},
    ]
    wiped: list[str] = []

    def current():
        return [item for item in gens if item["id"] not in wiped]

    monkeypatch.setattr(snapshots, "list_generations", current)
    monkeypatch.setattr(snapshots, "_store_path", lambda: Path("/tmp/marvinos-snap-test"))
    monkeypatch.setattr(snapshots, "_wipe_generation", lambda path: wiped.append(path.name))
    monkeypatch.setattr(snapshots, "pinned_ids", lambda: {"pinned"})
    monkeypatch.setattr(snapshots, "expire_pins", lambda now=None: {"pinned": {}})
    monkeypatch.setattr(
        snapshots,
        "space_status",
        lambda cfg=None: {"cap_bytes": 1000, "used_bytes": 10, "over_cap": False},
    )
    result = prune_locked({"keep": 1, "space_cap_percent": 25})
    assert "pinned" not in wiped
    assert "old" in result["deleted"]
