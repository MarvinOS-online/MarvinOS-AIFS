"""Cheap JPEG/PNG metadata must not count as completed vision."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from marvinos_common.db import FSIRepository, utc_now  # noqa: E402
from marvinos_common.sidecar import read_vision_sidecar, write_vision_sidecar  # noqa: E402
from marvinos_common.vision_text import is_real_vision_description  # noqa: E402


def test_media_stub_is_not_real_vision():
    assert is_real_vision_description("JPEG 1344x1344 RGB") is False
    assert is_real_vision_description("PNG 937x848 RGBA") is False
    assert is_real_vision_description("WEBP 800x600") is False
    assert is_real_vision_description("") is False
    assert is_real_vision_description(None) is False


def test_caption_is_real_vision():
    assert (
        is_real_vision_description(
            "The image shows a boy doll with curly hair and a red checkered shirt."
        )
        is True
    )


def test_document_caption_survives_finalize():
    from marvinos_common.vision_text import finalize_vision_description

    raw = (
        "This is a Combined Tax Statement for Forms 1098, 1099, 5498 for Tax Year 2022, "
        "issued by the Department of the Treasury."
    )
    kept = finalize_vision_description(raw)
    assert "Tax Year 2022" in kept
    assert is_real_vision_description(kept)


def test_photo_caption_with_structure_survives_finalize():
    from marvinos_common.vision_text import finalize_vision_description

    raw = (
        "A close-up view of rusted metal pipes forming a broken structure, "
        "surrounded by gravel on a sandy beach."
    )
    kept = finalize_vision_description(raw)
    assert "broken structure" in kept
    assert is_real_vision_description(kept)


def test_finalize_still_drops_chain_of_thought():
    from marvinos_common.vision_text import finalize_vision_description

    raw = "Okay, let's check the filename and mention readable text."
    assert finalize_vision_description(raw) == ""


def _insert_image(repo: FSIRepository, path: str, digest: str, description: str, status: str) -> int:
    now = utc_now()
    with repo.connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO files(
                path, root, filename, extension, mime_type, size,
                modified_time, sha256, content_type, image_description, summary,
                processing_status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path,
                "/home/test",
                Path(path).name,
                ".jpg",
                "image/jpeg",
                123,
                now,
                digest,
                "image",
                description,
                description,
                status,
                now,
            ),
        )
        return int(cur.lastrowid)


def test_stub_donor_is_ignored_and_requeued(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    digest = "ab" * 32
    stub_id = _insert_image(
        repo, "/home/test/stub.jpg", digest, "JPEG 1280x960 RGB", "indexed"
    )
    pending_id = _insert_image(
        repo, "/home/test/copy.jpg", digest, "JPEG 1280x960 RGB", "pending_vision"
    )
    assert repo.find_vision_donor_by_sha256(digest, exclude_id=pending_id) is None
    assert repo.propagate_vision_to_sha256_siblings(stub_id, digest) == 0
    assert repo.requeue_stub_vision() == 1
    rec = repo.get_by_id(stub_id)
    assert rec is not None
    assert rec.processing_status == "pending_vision"


def test_real_donor_is_reused(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    digest = "cd" * 32
    caption = "A red bicycle leaning against a brick wall in afternoon light."
    donor_id = _insert_image(repo, "/home/test/donor.jpg", digest, caption, "indexed")
    pending_id = _insert_image(
        repo, "/home/test/twin.jpg", digest, "JPEG 640x480 RGB", "pending_vision"
    )
    donor = repo.find_vision_donor_by_sha256(digest, exclude_id=pending_id)
    assert donor is not None
    assert donor.id == donor_id
    assert repo.propagate_vision_to_sha256_siblings(donor_id, digest) == 1
    twin = repo.get_by_id(pending_id)
    assert twin is not None
    assert twin.processing_status == "indexed"
    assert twin.image_description == caption


def test_vision_sidecar_rejects_stub(tmp_path):
    target = tmp_path / "photo.jpg"
    target.write_bytes(b"jpeg")
    try:
        write_vision_sidecar(
            target,
            sha256="ef" * 32,
            model="qwen3-vl:4b",
            image_description="JPEG 100x100 RGB",
            summary="JPEG 100x100 RGB",
            tags=[],
            fact_card="",
        )
        raise AssertionError("stub sidecar write should fail")
    except ValueError:
        pass
    sidecar = tmp_path / ".photo.jpg.marvinos.json"
    sidecar.write_text(
        '{"sha256":"%s","vision":{"image_description":"JPEG 100x100 RGB"}}' % ("ef" * 32),
        encoding="utf-8",
    )
    assert read_vision_sidecar(target, expected_sha256="ef" * 32) is None
