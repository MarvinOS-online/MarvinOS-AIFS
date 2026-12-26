"""Peer gateway sync routes require a fleet host token."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_COMMON = Path(__file__).resolve().parents[1]
_GATEWAY = Path(__file__).resolve().parents[2] / "peer_gateway"
sys.path.insert(0, str(_COMMON))
sys.path.insert(0, str(_GATEWAY))

from marvinos_common import fleet_roster as fr  # noqa: E402
from marvinos_common.db import FSIRepository, utc_now  # noqa: E402

import main as gw  # noqa: E402


THIN_NID = "mini01"
OTHER_NID = "omen01"
THIN_TOK = "thin-fleet-token"
THICK_TOK = "thick-fleet-token"
PAIR_TOK = "pairwise-only-token"
LOCAL_TOK = "local-api-token-for-sync-tests"

SYNC_GETS = (
    "/peer/sync/watermarks",
    f"/peer/sync/sql/{OTHER_NID}/delta",
    f"/peer/sync/sql/{OTHER_NID}/snapshot",
    "/peer/sync/rag/marvinos_omen01/deltas",
    "/peer/sync/rag/marvinos_omen01/scroll",
    "/peer/sync/rag/marvinos_omen01/snapshot",
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _insert_file(repo: FSIRepository, path: str) -> None:
    now = utc_now()
    name = Path(path).name
    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO files(
                path, root, filename, extension, mime_type, size,
                modified_time, sha256, content_type, summary,
                processing_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path,
                "/home/test",
                name,
                ".txt",
                "text/plain",
                12,
                now,
                "b" * 64,
                "text",
                "sync auth fixture",
                "indexed",
                now,
            ),
        )


def _push_row(tmp_path: Path) -> dict[str, object]:
    src = FSIRepository(tmp_path / "thin-src.db")
    src.init_db()
    _insert_file(src, "/home/test/thin.txt")
    rows = src.export_delta_rows(since_seq=0, after_id=0, limit=10)
    assert rows
    return rows[0]


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    fleet_dir = tmp_path / "fleet"
    indexer = tmp_path / "indexer"
    replicas = indexer / "replicas"
    peers_file = tmp_path / "peers.json"
    indexer.mkdir()
    replicas.mkdir()

    monkeypatch.setenv("MARVINOS_FLEET_DIR", str(fleet_dir))
    monkeypatch.setenv("MARVINOS_SECRETS_DIR", str(tmp_path / "secrets"))
    monkeypatch.setenv("INDEXER_DATA_DIR", str(indexer))
    monkeypatch.setenv("MARVINOS_REPLICAS_DIR", str(replicas))
    monkeypatch.setenv("MARVINOS_SYNC_STATE_DB", str(indexer / "sync_state.db"))
    monkeypatch.setenv("MARVINOS_LOCAL_API_TOKEN", LOCAL_TOK)
    monkeypatch.setenv("FSI_DB_PATH", str(indexer / "fsi.db"))
    fr._invalidate_caches()

    local = FSIRepository(indexer / "fsi.db")
    local.init_db()
    _insert_file(local, "/home/test/local.txt")

    other = FSIRepository(replicas / f"{OTHER_NID}.db")
    other.init_db()
    other.mark_as_replica(OTHER_NID)
    _insert_file(other, "/home/test/omen.txt")

    thin = FSIRepository(replicas / f"{THIN_NID}.db")
    thin.init_db()
    thin.mark_as_replica(THIN_NID)
    _insert_file(thin, "/home/test/mini.txt")

    fr.init_fleet(name="receiver", url="https://receiver.example:8443")
    fr.add_or_update_member(
        node_id=THIN_NID,
        name="minibox",
        role="thin",
        token_sha256=fr.hash_token(THIN_TOK),
    )
    fr.add_or_update_member(
        node_id=OTHER_NID,
        name="omen",
        role="thick",
        url="https://omen.example:8443",
        token_sha256=fr.hash_token(THICK_TOK),
    )

    peers_file.write_text(
        json.dumps(
            {
                "peers": {
                    "pair01": {
                        "name": "legacy",
                        "token_sha256": hashlib.sha256(PAIR_TOK.encode("utf-8")).hexdigest(),
                        "revoked": False,
                    }
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(gw, "PEERS_FILE", peers_file)
    monkeypatch.setattr(gw, "LOCAL_FSI_DB", indexer / "fsi.db")
    monkeypatch.setattr(gw, "_is_loopback_client", lambda _request: False)

    client = TestClient(gw.app)
    yield client
    fr._invalidate_caches()


def test_missing_token_rejected_on_sync_routes(gateway):
    for path in SYNC_GETS:
        assert gateway.get(path).status_code == 401
    pushed = gateway.post("/peer/sync/sql/push", json={"node_id": THIN_NID, "rows": []})
    assert pushed.status_code == 401


def test_pairwise_token_rejected_on_every_sync_route(gateway, tmp_path):
    """Leftover pairwise tokens are refused on sync and proxy routes."""
    headers = _auth(PAIR_TOK)
    for path in SYNC_GETS:
        assert gateway.get(path, headers=headers).status_code == 403
    pushed = gateway.post(
        "/peer/sync/sql/push",
        headers=headers,
        json={"node_id": THIN_NID, "rows": [_push_row(tmp_path)]},
    )
    assert pushed.status_code == 403
    status = gateway.get("/peer/status", headers=headers)
    assert status.status_code == 403
    ollama = gateway.get("/peer/ollama/api/tags", headers=headers)
    assert ollama.status_code == 403
    qdrant = gateway.get("/peer/qdrant/collections", headers=headers)
    assert qdrant.status_code == 403
    whisper = gateway.get("/peer/whisper/health", headers=headers)
    assert whisper.status_code == 403
    tts = gateway.get("/peer/tts/health", headers=headers)
    assert tts.status_code == 403
    hashed = gateway.get("/peer/hash/" + ("a" * 64), headers=headers)
    assert hashed.status_code == 403
    search = gateway.get("/peer/fleet/search", headers=headers)
    assert search.status_code == 403


def test_thin_and_thick_watermark_responses_differ(gateway):
    thin = gateway.get("/peer/sync/watermarks", headers=_auth(THIN_TOK))
    thick = gateway.get("/peer/sync/watermarks", headers=_auth(THICK_TOK))
    assert thin.status_code == 200
    assert thick.status_code == 200

    thin_body = thin.json()
    thick_body = thick.json()
    assert set(thin_body.get("sql") or {}) == {THIN_NID}
    assert "seq" in thin_body["sql"][THIN_NID]
    assert "after_id" in thin_body["sql"][THIN_NID]
    assert "rag" not in thin_body
    assert OTHER_NID not in (thin_body.get("sql") or {})

    thick_sql = thick_body.get("sql") or {}
    assert OTHER_NID in thick_sql
    assert THIN_NID in thick_sql
    assert "rag" in thick_body
    me = thick_body.get("node_id")
    assert me in thick_sql


def test_thin_fleet_token_push_and_pull_rules(gateway, tmp_path):
    headers = _auth(THIN_TOK)
    row = _push_row(tmp_path)
    own = gateway.post(
        "/peer/sync/sql/push",
        headers=headers,
        json={"node_id": THIN_NID, "rows": [row]},
    )
    assert own.status_code == 200
    assert own.json()["applied"] == 1

    other = gateway.post(
        "/peer/sync/sql/push",
        headers=headers,
        json={"node_id": OTHER_NID, "rows": [row]},
    )
    assert other.status_code == 403

    for path in SYNC_GETS[1:]:
        assert gateway.get(path, headers=headers).status_code == 403


def test_thick_fleet_token_pull_and_push_rules(gateway, tmp_path):
    headers = _auth(THICK_TOK)
    delta = gateway.get(f"/peer/sync/sql/{OTHER_NID}/delta", headers=headers)
    assert delta.status_code == 200
    assert delta.json()["rows"]

    snap = gateway.get(f"/peer/sync/sql/{OTHER_NID}/snapshot", headers=headers)
    assert snap.status_code == 200

    rag = gateway.get("/peer/sync/rag/marvinos_omen01/deltas", headers=headers)
    assert rag.status_code == 200

    pushed = gateway.post(
        "/peer/sync/sql/push",
        headers=headers,
        json={"node_id": OTHER_NID, "rows": [_push_row(tmp_path)]},
    )
    assert pushed.status_code == 403


def test_loopback_local_api_token_reads_full_watermarks(gateway, monkeypatch):
    monkeypatch.setattr(gw, "_is_loopback_client", lambda _request: True)
    missing = gateway.get("/peer/sync/watermarks")
    assert missing.status_code == 401

    full = gateway.get(
        "/peer/sync/watermarks",
        headers={"x-marvinos-token": LOCAL_TOK},
    )
    assert full.status_code == 200
    body = full.json()
    assert OTHER_NID in (body.get("sql") or {})
    assert "rag" in body
