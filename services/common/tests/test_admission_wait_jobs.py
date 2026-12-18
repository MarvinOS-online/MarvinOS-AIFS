"""Admission-control waits must not burn job attempts or permanent-error the queue."""

from __future__ import annotations

from pathlib import Path

from marvinos_common.db import (
    FSIRepository,
    is_admission_wait_error,
)


def test_is_admission_wait_error_markers():
    assert is_admission_wait_error("text concurrency wait on http://127.0.0.1:11435")
    assert is_admission_wait_error("vision exclusive wait on http://127.0.0.1:11434")
    assert is_admission_wait_error("fair-share wait on http://peer:8443")
    assert is_admission_wait_error("peer fair-share limit reached")
    assert not is_admission_wait_error("http://127.0.0.1:11435: timed out")
    assert not is_admission_wait_error(None)


def test_release_job_wait_undoes_claim_attempt(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.enqueue_job("index", "/tmp/a.txt", {})
    job = repo.claim_next_job(["index"])
    assert job is not None
    assert job.attempts == 1

    repo.release_job_wait(job.id, "text concurrency wait on http://x", delay_seconds=0.0)

    with repo.connect() as conn:
        row = conn.execute("SELECT status, attempts, last_error FROM jobs WHERE id = ?", (job.id,)).fetchone()
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 0
    assert "concurrency wait" in (row["last_error"] or "")


def test_release_job_wait_never_hits_error_after_many_waits(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.enqueue_job("index", "/tmp/b.txt", {}, max_attempts=3)
    for _ in range(10):
        job = repo.claim_next_job(["index"])
        assert job is not None
        repo.release_job_wait(job.id, "vision exclusive wait on http://x", delay_seconds=0.0)

    with repo.connect() as conn:
        row = conn.execute(
            "SELECT status, attempts FROM jobs WHERE path = ?", ("/tmp/b.txt",)
        ).fetchone()
    assert row["status"] == "pending"
    assert int(row["attempts"]) == 0


def test_requeue_admission_wait_errors(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    now = "2026-12-18T00:00:00+00:00"
    with repo.connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs(job_type, path, payload, status, attempts, max_attempts,
                             last_error, created_at, updated_at, available_at)
            VALUES ('index', '/tmp/wait.txt', '{}', 'error', 3, 3,
                    'text concurrency wait on http://127.0.0.1:11435', ?, ?, ?)
            """,
            (now, now, now),
        )
        conn.execute(
            """
            INSERT INTO jobs(job_type, path, payload, status, attempts, max_attempts,
                             last_error, created_at, updated_at, available_at)
            VALUES ('index', '/tmp/real.txt', '{}', 'error', 3, 3,
                    'http://127.0.0.1:11435: timed out', ?, ?, ?)
            """,
            (now, now, now),
        )

    out = repo.requeue_admission_wait_errors()
    assert out["requeued_jobs"] == 1

    with repo.connect() as conn:
        wait_row = conn.execute(
            "SELECT status, attempts, last_error FROM jobs WHERE path = ?",
            ("/tmp/wait.txt",),
        ).fetchone()
        real_row = conn.execute(
            "SELECT status, attempts FROM jobs WHERE path = ?",
            ("/tmp/real.txt",),
        ).fetchone()
    assert wait_row["status"] == "pending"
    assert int(wait_row["attempts"]) == 0
    assert wait_row["last_error"] is None
    assert real_row["status"] == "error"
    assert int(real_row["attempts"]) == 3
