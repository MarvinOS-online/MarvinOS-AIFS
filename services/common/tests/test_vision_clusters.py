"""Vision clusters keep user names across rename and re-apply."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "file_api"))

from marvinos_common.db import FSIRepository, SCHEMA_VERSION, utc_now  # noqa: E402
from marvinos_common.vision_names import (  # noqa: E402
    apply_stored_names_to_file,
    rewrite_merged_entity_ids,
    rewrite_split_entity_ids,
)
from vision_api import (  # noqa: E402
    _bbox_xywh,
    crop_detection_jpeg,
    sort_clusters_identified_then_similarity,
    stage_symlink_folder,
)


def _insert_image(repo: FSIRepository, path: str) -> int:
    now = utc_now()
    digest = (path.encode().hex() + "00" * 32)[:64]
    with repo.connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO files(
                path, root, filename, extension, mime_type, size,
                modified_time, sha256, content_type, processing_status,
                fact_card, tags, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                path,
                "/home/test",
                Path(path).name,
                ".jpg",
                "image/jpeg",
                12,
                now,
                digest,
                "image",
                "indexed",
                "subjects: [person_abc]\n",
                "[]",
                now,
            ),
        )
        return int(cur.lastrowid)


def test_schema_includes_entity_names(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    assert SCHEMA_VERSION == 11
    with repo.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert "visual_entity_names" in tables
    assert "visual_entity_aliases" in tables
    assert "visual_entity_rejects" in tables


def test_name_roundtrip_and_stamp(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    file_id = _insert_image(repo, "/home/test/pics/a.jpg")
    repo.replace_visual_entities(
        file_id,
        [
            {
                "entity_id": "person_abc",
                "kind": "person",
                "label": "unidentified person",
                "bbox": [0.1, 0.1, 0.2, 0.3],
                "embedding": [0.1, 0.2, 0.3],
                "quality": 0.9,
            }
        ],
    )
    repo.set_visual_entity_name("person_abc", "Ada")
    assert repo.get_visual_entity_name("person_abc") == "Ada"
    assert apply_stored_names_to_file(repo, file_id) is True
    rec = repo.get_by_id(file_id)
    assert rec is not None
    assert "vision_name: Ada" in (rec.fact_card or "")
    assert "Ada" in json.loads(rec.tags or "[]")
    repo.clear_visual_entity_name("person_abc")
    apply_stored_names_to_file(repo, file_id)
    rec = repo.get_by_id(file_id)
    assert rec is not None
    assert "vision_name: Ada" not in (rec.fact_card or "")
    detections = repo.list_visual_detections("person")
    assert len(detections) == 1
    assert detections[0]["entity_id"] == "person_abc"


def test_bbox_and_crop(tmp_path):
    from PIL import Image

    assert _bbox_xywh([0.1, 0.2, 0.3, 0.4]) == (0.1, 0.2, 0.3, 0.4)
    photo = tmp_path / "face.jpg"
    Image.new("RGB", (100, 80), (20, 40, 60)).save(photo, "JPEG")
    data = crop_detection_jpeg(photo, [0.2, 0.2, 0.3, 0.4])
    assert data[:2] == b"\xff\xd8"


def _person(entity_id: str, quality: float = 0.8) -> dict:
    return {
        "entity_id": entity_id,
        "kind": "person",
        "label": "unidentified person",
        "bbox": [0.1, 0.1, 0.2, 0.3],
        "embedding": [0.1, 0.2, 0.3],
        "quality": quality,
    }


def test_merge_same_person_keeps_canonical_id(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    first = _insert_image(repo, "/home/test/pics/a.jpg")
    second = _insert_image(repo, "/home/test/pics/b.jpg")
    third = _insert_image(repo, "/home/test/pics/c.jpg")
    repo.replace_visual_entities(first, [_person("person_keep", 0.9)])
    repo.replace_visual_entities(second, [_person("person_keep", 0.8)])
    repo.replace_visual_entities(third, [_person("person_other", 0.7)])
    repo.set_visual_entity_name("person_other", "Ada")
    merged = repo.merge_visual_entity_ids(["person_keep", "person_other"])
    assert merged["canonical_id"] == "person_keep"
    assert merged["merged_ids"] == ["person_other"]
    assert repo.resolve_visual_entity_id("person_other") == "person_keep"
    assert repo.get_visual_entity_name("person_keep") == "Ada"
    assert repo.get_visual_entity_name("person_other") is None
    detections = repo.list_visual_detections("person")
    assert {row["entity_id"] for row in detections} == {"person_keep"}
    rec = repo.get_by_id(third)
    rec.fact_card = "subjects: [person_other]\n"
    rec.tags = '["person_other"]'
    repo.upsert_file(rec)
    rewrite_merged_entity_ids(
        repo,
        canonical_id="person_keep",
        merged_ids=["person_other"],
        file_ids=[third],
    )
    rec = repo.get_by_id(third)
    assert rec is not None
    assert "person_other" not in (rec.fact_card or "")
    assert "person_keep" in (rec.fact_card or "")
    assert "vision_name: Ada" in (rec.fact_card or "")
    repo.replace_visual_entities(third, [_person("person_other", 0.6)])
    again = repo.list_visual_detections("person")
    assert {row["entity_id"] for row in again} == {"person_keep"}
    assert repo.visual_entity_kind("person_other") == "person"
    assert repo.resolve_visual_entity_id("person_other") == "person_keep"


def test_list_visual_detections_follows_merged_alias(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    first = _insert_image(repo, "/home/test/pics/a.jpg")
    second = _insert_image(repo, "/home/test/pics/b.jpg")
    repo.replace_visual_entities(first, [_person("person_keep", 0.9)])
    repo.replace_visual_entities(second, [_person("person_other", 0.7)])
    repo.merge_visual_entity_ids(["person_keep", "person_other"])
    with repo.connect() as conn:
        conn.execute(
            "UPDATE visual_entities SET entity_id = ? WHERE file_id = ?",
            ("person_other", second),
        )
    detections = repo.list_visual_detections("person")
    assert {row["entity_id"] for row in detections} == {"person_keep"}
    assert repo.visual_entity_alias_map()["person_other"] == "person_keep"


def test_stage_symlink_folder_links_every_photo(tmp_path):
    photos = []
    for name in ("one.jpg", "two.jpg", "three.jpg", "four.jpg", "five.jpg"):
        path = tmp_path / name
        path.write_bytes(b"jpeg")
        photos.append((str(path), name))
    staged = stage_symlink_folder(photos, prefix="marvinos-vision-test-")
    dest = staged["dir"]
    try:
        assert dest.startswith("/tmp/marvinos-vision-test-")
        assert staged["linked"] == 5
        names = sorted(os.listdir(dest))
        assert names == ["five.jpg", "four.jpg", "one.jpg", "three.jpg", "two.jpg"]
        for name in names:
            assert os.path.islink(os.path.join(dest, name))
    finally:
        for name in os.listdir(dest):
            os.unlink(os.path.join(dest, name))
        os.rmdir(dest)


def test_split_mismatch_stays_off_cluster(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    first = _insert_image(repo, "/home/test/pics/a.jpg")
    second = _insert_image(repo, "/home/test/pics/b.jpg")
    repo.replace_visual_entities(first, [_person("person_keep", 0.9)])
    repo.replace_visual_entities(
        second,
        [
            {
                **_person("person_keep", 0.4),
                "bbox": [0.4, 0.4, 0.2, 0.2],
                "embedding": [0.9, 0.1, 0.0],
            }
        ],
    )
    detections = repo.list_visual_detections("person")
    mismatch = next(row for row in detections if int(row["file_id"]) == second)
    split = repo.split_visual_detections(
        "person_keep",
        [int(mismatch["id"])],
        threshold=0.99,
    )
    assert len(split["moved"]) == 1
    new_id = split["moved"][0]["entity_id"]
    assert new_id != "person_keep"
    rewrite_split_entity_ids(repo, from_id="person_keep", moved=split["moved"])
    remaining = repo.list_visual_detections("person")
    by_file = {int(row["file_id"]): row["entity_id"] for row in remaining}
    assert by_file[first] == "person_keep"
    assert by_file[second] == new_id
    repo.replace_visual_entities(
        second,
        [
            {
                **_person("person_keep", 0.4),
                "bbox": [0.4, 0.4, 0.2, 0.2],
                "embedding": [0.9, 0.1, 0.0],
            }
        ],
    )
    again = {
        int(row["file_id"]): row["entity_id"]
        for row in repo.list_visual_detections("person")
    }
    assert again[second] == new_id


def test_detection_embeddings_roundtrip(tmp_path):
    repo = FSIRepository(tmp_path / "fsi.db")
    file_id = _insert_image(repo, "/home/test/pics/embed.jpg")
    repo.replace_visual_entities(file_id, [_person("person_abc", 0.9)])
    rows = repo.list_visual_detections("person")
    embeddings = repo.list_visual_detection_embeddings("person")
    assert int(rows[0]["id"]) in embeddings
    got = embeddings[int(rows[0]["id"])]
    assert len(got) == 3
    assert all(abs(a - b) < 1e-6 for a, b in zip(got, [0.1, 0.2, 0.3]))


def test_named_clusters_sort_before_similarity():
    clusters = [
        {"entity_id": "person_far", "named": False, "label": "unidentified person", "count": 10},
        {"entity_id": "person_near", "named": False, "label": "unidentified person", "count": 2},
        {"entity_id": "person_mid", "named": False, "label": "unidentified person", "count": 3},
        {"entity_id": "person_named", "named": True, "label": "Ada", "count": 1},
    ]
    centroids = {
        "person_named": [1.0, 0.0, 0.0],
        "person_near": [0.9, 0.1, 0.0],
        "person_mid": [0.1, 0.9, 0.0],
        "person_far": [0.0, 1.0, 0.0],
    }
    ordered = sort_clusters_identified_then_similarity(clusters, centroids)
    assert [item["entity_id"] for item in ordered] == [
        "person_named",
        "person_near",
        "person_mid",
        "person_far",
    ]
