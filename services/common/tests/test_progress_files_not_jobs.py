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


def test_stub_image_stays_in_waiting_count(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    done = _file("/tmp/photo-real.jpg", "indexed")
    done.content_type = "image"
    done.image_description = "A red bicycle leaning against a brick wall."
    done.size = 1200
    stub = _file("/tmp/photo-stub.jpg", "indexed")
    stub.content_type = "image"
    stub.image_description = "JPEG 1280x960 RGB"
    stub.size = 1200
    huge = _file("/tmp/photo-huge.jpg", "indexed")
    huge.content_type = "image"
    huge.image_description = "JPEG 4000x3000 RGB"
    huge.size = 20 * 1024 * 1024
    repo.upsert_file(done)
    repo.upsert_file(stub)
    repo.upsert_file(huge)

    stats = repo.stats(vision_pipeline=True, vision_max_image_bytes=12 * 1024 * 1024)

    assert stats["files_done"] == 2
    assert stats["files_waiting"] == 1
    assert stats["vision_waiting"] == 1
    assert stats["progress_percent"] < 100.0
    assert repo.requeue_stub_vision(max_bytes=12 * 1024 * 1024) == 1
    assert repo.get_by_path("/tmp/photo-stub.jpg").processing_status == "pending_vision"
    assert repo.get_by_path("/tmp/photo-huge.jpg").processing_status == "indexed"


def test_caption_error_stub_stays_in_waiting_count(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    failed = _file("/tmp/photo-failed.jpg", "error")
    failed.content_type = "image"
    failed.image_description = "JPEG 1280x960 RGB"
    failed.size = 1200
    failed.processing_error = "vision: caption was empty"
    repo.upsert_file(failed)

    stats = repo.stats(vision_pipeline=True, vision_max_image_bytes=12 * 1024 * 1024)

    assert stats["files_done"] == 0
    assert stats["files_waiting"] == 1
    assert stats["vision_waiting"] == 1
    assert stats["progress_percent"] < 100.0
    assert repo.requeue_stub_vision(max_bytes=12 * 1024 * 1024) == 1
    assert repo.get_by_path("/tmp/photo-failed.jpg").processing_status == "pending_vision"


def test_progress_stays_below_100_while_vision_is_waiting(tmp_path: Path):
    repo = FSIRepository(tmp_path / "fsi.db")
    for i in range(2000):
        done = _file(f"/tmp/done-{i}.txt", "indexed")
        repo.upsert_file(done)
    waiting = _file("/tmp/still-looking.jpg", "pending_vision")
    waiting.content_type = "image"
    repo.upsert_file(waiting)

    stats = repo.stats(vision_pipeline=True)

    assert stats["files_waiting"] == 1
    assert stats["progress_percent"] < 100.0
