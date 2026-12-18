"""Progress percent follows file status, not the job queue."""

from __future__ import annotations

from pathlib import Path

from marvinos_common.db import FSIRepository, FileRecord


def _file(path: str, status: str) -> FileRecord:
    name = Path(path).name
    return FileRecord(
        path=path,
        root="/tmp",
        filename=name,
        extension=Path(name).suffix,
        modified_time="2026-12-18T00:00:00+00:00",
        processing_status=status,
        rag_status="indexed" if status in {"indexed", "unchanged"} else "pending",
    )


def test_progress_ignores_pending_jobs(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    repo.upsert_file(_file("/tmp/done-a.txt", "indexed"))
    repo.upsert_file(_file("/tmp/done-b.txt", "unchanged"))
    repo.upsert_file(_file("/tmp/waiting.txt", "pending_vision"))
    for i in range(20):
        repo.enqueue_job("index", f"/tmp/job-{i}.txt", {})

    stats = repo.stats(vision_pipeline=True)

    assert stats["total_files"] == 3
    assert stats["files_done"] == 2
    assert stats["files_waiting"] == 1
    assert stats["pending_jobs"] == 20
    # indexed + unchanged = 1.0 each; pending_vision = 0.5 with vision pipeline
    assert stats["progress_earned"] == 2.5
    assert stats["progress_work_total"] == 3.0
    assert stats["progress_percent"] == 83.3
    assert stats["waiting_percent"] == 16.7
    assert stats["progress_stages"]["not_started"] == 0
    assert stats["progress_stages"]["index_complete"] == 1
