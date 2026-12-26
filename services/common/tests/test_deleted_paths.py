"""Deleted or trashed paths must leave the index, even after a self-write stamp."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.db import FSIRepository, utc_now  # noqa: E402


def _insert(repo: FSIRepository, path: str, status: str = "pending_vision") -> None:
    now = utc_now()
    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO files(
                path, root, filename, extension, mime_type, size,
                modified_time, sha256, content_type, processing_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path,
                "/home/test",
                Path(path).name,
                ".jpg",
                "image/jpeg",
                12,
                now,
                "ab" * 32,
                "image",
                status,
                now,
            ),
        )


def test_prefix_delete_drops_folder_rows(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    _insert(repo, "/home/test/pics/2020/02/a.jpg")
    _insert(repo, "/home/test/pics/2020/02/nested/b.jpg")
    _insert(repo, "/home/test/pics/2020/03/c.jpg", status="indexed")
    dropped = repo.mark_deleted_under_prefix("/home/test/pics/2020/02")
    assert dropped == 2
    gone = repo.get_by_path("/home/test/pics/2020/02/a.jpg", include_deleted=True)
    kept = repo.get_by_path("/home/test/pics/2020/03/c.jpg")
    assert gone is not None and gone.deleted == 1
    assert gone.processing_status == "deleted"
    assert kept is not None and kept.deleted == 0


def test_cancel_jobs_under_prefix(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.enqueue_job("index", "/home/test/pics/2020/02/a.jpg", {})
    repo.enqueue_job("index", "/home/test/pics/2020/03/c.jpg", {})
    cancelled = repo.cancel_jobs_under_prefix("/home/test/pics/2020/02")
    assert cancelled == 1
    with repo.connect() as conn:
        left = [
            row["path"]
            for row in conn.execute(
                "SELECT path FROM jobs WHERE status IN ('pending', 'processing')"
            ).fetchall()
        ]
    assert left == ["/home/test/pics/2020/03/c.jpg"]


def test_self_write_stamp_survives_missing_file(tmp_path):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"jpeg")
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.mark_self_write(str(target), ttl_seconds=120.0)
    target.unlink()
    assert repo.is_self_write(str(target)) is True
