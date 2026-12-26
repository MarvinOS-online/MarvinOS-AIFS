"""File API routes for MarvinOS Vision clusters, crops, and names."""

from __future__ import annotations

import io
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from marvinos_common.access import AccessPrincipal
from marvinos_common.db import FSIRepository
from marvinos_common.trash import principal_may_trash, trash_path
from marvinos_common.vision_names import (
    apply_stored_names_for_entity,
    rewrite_merged_entity_ids,
    rewrite_split_entity_ids,
)

CROP_MAX = 256
NAME_MAX = 80


class VisionNameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=NAME_MAX)


class VisionMergeRequest(BaseModel):
    entity_ids: list[str] = Field(min_length=2)


class VisionFolderRequest(BaseModel):
    entity_id: str | None = None
    entity_ids: list[str] | None = None
    open: bool = True


class VisionSplitRequest(BaseModel):
    detection_ids: list[int] = Field(min_length=1)


def _bbox_xywh(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        x, y, a, b = (float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3]))
    except (TypeError, ValueError):
        return None
    if a <= 0 or b <= 0:
        return None
    # Stored boxes are normalized [x, y, w, h]. Accept [x1, y1, x2, y2] if needed.
    if x + a <= 1.05 and y + b <= 1.05 and a <= 1.0 and b <= 1.0:
        return x, y, a, b
    if a > x and b > y:
        return x, y, a - x, b - y
    return None


def crop_detection_jpeg(path: Path, bbox: Any, *, max_side: int = CROP_MAX) -> bytes:
    from PIL import Image

    box = _bbox_xywh(bbox)
    with Image.open(path) as image:
        image = image.convert("RGB")
        width, height = image.size
        if box is None:
            crop = image
        else:
            x, y, w, h = box
            pad_x = w * 0.12
            pad_y = h * 0.12
            left = max(0, int((x - pad_x) * width))
            top = max(0, int((y - pad_y) * height))
            right = min(width, int((x + w + pad_x) * width))
            bottom = min(height, int((y + h + pad_y) * height))
            if right - left < 2 or bottom - top < 2:
                crop = image
            else:
                crop = image.crop((left, top, right, bottom))
        crop.thumbnail((max_side, max_side))
        out = io.BytesIO()
        crop.save(out, format="JPEG", quality=85)
        return out.getvalue()


def _visible_detections(
    repo: FSIRepository,
    may_read: Callable[[str], bool],
    kind: str | None = None,
) -> list[dict[str, Any]]:
    allowed: dict[str, bool] = {}
    visible: list[dict[str, Any]] = []
    for row in repo.list_visual_detections(kind):
        path = str(row.get("path") or "")
        ok = allowed.get(path)
        if ok is None:
            ok = may_read(path)
            allowed[path] = ok
        if ok:
            visible.append(row)
    return visible


def _cluster_payload(
    entity_id: str,
    rows: list[dict[str, Any]],
    names: dict[str, str],
) -> dict[str, Any]:
    best = max(rows, key=lambda row: float(row.get("quality") or 0.0))
    name = names.get(entity_id) or ""
    kind = str(best.get("kind") or "")
    thumbs = []
    seen: set[int] = set()
    for row in sorted(rows, key=lambda item: float(item.get("quality") or 0.0), reverse=True):
        det_id = int(row["id"])
        if det_id in seen:
            continue
        seen.add(det_id)
        thumbs.append(
            {
                "detection_id": det_id,
                "file_id": int(row["file_id"]),
                "path": row.get("path"),
                "filename": row.get("filename"),
            }
        )
        if len(thumbs) >= 4:
            break
    return {
        "entity_id": entity_id,
        "kind": kind,
        "name": name,
        "named": bool(name),
        "label": name or str(best.get("label") or entity_id),
        "count": len(rows),
        "detection_id": int(best["id"]),
        "file_id": int(best["file_id"]),
        "path": best.get("path"),
        "filename": best.get("filename"),
        "quality": float(best.get("quality") or 0.0),
        "thumbs": thumbs,
    }


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return -1.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return -1.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


def _mean_embedding(vectors: list[list[float]]) -> list[float] | None:
    usable = [vec for vec in vectors if vec]
    if not usable:
        return None
    dim = len(usable[0])
    usable = [vec for vec in usable if len(vec) == dim]
    if not usable:
        return None
    acc = [0.0] * dim
    for vec in usable:
        for i, value in enumerate(vec):
            acc[i] += float(value)
    scale = float(len(usable))
    return [value / scale for value in acc]


def cluster_centroids(
    grouped: dict[str, list[dict[str, Any]]],
    embeddings: dict[int, list[float]],
) -> dict[str, list[float]]:
    """One mean embedding per cluster, from the detections the caller can see."""
    out: dict[str, list[float]] = {}
    for entity_id, rows in grouped.items():
        vectors = []
        for row in rows:
            vec = embeddings.get(int(row["id"]))
            if vec:
                vectors.append(vec)
        mean = _mean_embedding(vectors)
        if mean:
            out[str(entity_id)] = mean
    return out


def _cluster_sort_tail(item: dict[str, Any]) -> tuple:
    return (-int(item.get("count") or 0), str(item.get("label") or "").lower(), str(item.get("entity_id") or ""))


def _unit_matrix(vectors: list[list[float]]):
    import numpy as np

    dim = len(vectors[0])
    if any(len(vec) != dim for vec in vectors):
        return None
    mat = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms <= 1e-9] = 1.0
    return mat / norms


def _similarity_chain(
    items: list[dict[str, Any]],
    centroids: dict[str, list[float]],
    *,
    start: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Order clusters so each next card is the closest remaining match."""
    pending = [item for item in items if centroids.get(str(item.get("entity_id") or ""))]
    missing = [item for item in items if not centroids.get(str(item.get("entity_id") or ""))]
    missing.sort(key=_cluster_sort_tail)
    if not pending:
        return missing
    if start is None or start not in pending:
        start = min(pending, key=_cluster_sort_tail)
    try:
        matrix = _unit_matrix([centroids[str(item.get("entity_id") or "")] for item in pending])
    except Exception:
        matrix = None
    if matrix is None:
        return _similarity_chain_python(pending, missing, centroids, start)
    import numpy as np

    index = {id(item): i for i, item in enumerate(pending)}
    current = index[id(start)]
    used = np.zeros(len(pending), dtype=bool)
    used[current] = True
    counts = np.asarray([int(item.get("count") or 0) for item in pending], dtype=np.int32)
    ordered = [start]
    for _ in range(len(pending) - 1):
        scores = matrix @ matrix[current]
        scores[used] = -np.inf
        best = float(scores.max())
        candidates = np.flatnonzero(scores >= best - 1e-6)
        if candidates.size == 1:
            nxt = int(candidates[0])
        else:
            best_count = int(counts[candidates].max())
            tied = [int(i) for i in candidates if int(counts[i]) == best_count]
            nxt = min(
                tied,
                key=lambda i: (
                    str(pending[i].get("label") or "").lower(),
                    str(pending[i].get("entity_id") or ""),
                ),
            )
        ordered.append(pending[nxt])
        used[nxt] = True
        current = nxt
    ordered.extend(missing)
    return ordered


def _similarity_chain_python(
    pending: list[dict[str, Any]],
    missing: list[dict[str, Any]],
    centroids: dict[str, list[float]],
    start: dict[str, Any],
) -> list[dict[str, Any]]:
    ordered = [start]
    left = [item for item in pending if item is not start]
    current = centroids[str(start.get("entity_id") or "")]
    while left:
        nxt = max(
            left,
            key=lambda item: (
                _cosine(current, centroids[str(item.get("entity_id") or "")]),
                int(item.get("count") or 0),
                str(item.get("label") or "").lower(),
                str(item.get("entity_id") or ""),
            ),
        )
        ordered.append(nxt)
        left.remove(nxt)
        current = centroids[str(nxt.get("entity_id") or "")]
    ordered.extend(missing)
    return ordered


def sort_clusters_identified_then_similarity(
    clusters: list[dict[str, Any]],
    centroids: dict[str, list[float]],
) -> list[dict[str, Any]]:
    """Named identities first, then the rest by visual similarity."""
    named = [item for item in clusters if item.get("named")]
    unnamed = [item for item in clusters if not item.get("named")]
    named_ordered = _similarity_chain(named, centroids)
    start = None
    named_vecs = [
        centroids[str(item.get("entity_id") or "")]
        for item in named_ordered
        if centroids.get(str(item.get("entity_id") or ""))
    ]
    unnamed_ready = [item for item in unnamed if centroids.get(str(item.get("entity_id") or ""))]
    if named_vecs and unnamed_ready:
        start = max(
            unnamed_ready,
            key=lambda item: (
                max(_cosine(centroids[str(item.get("entity_id") or "")], vec) for vec in named_vecs),
                int(item.get("count") or 0),
                str(item.get("label") or "").lower(),
            ),
        )
    return named_ordered + _similarity_chain(unnamed, centroids, start=start)


def sort_overlaps_identified_then_similarity(
    overlaps: list[dict[str, Any]],
    centroids: dict[str, list[float]],
) -> list[dict[str, Any]]:
    """Overlaps whose members are all named come first, then similarity."""
    decorated: list[dict[str, Any]] = []
    overlap_centroids: dict[str, list[float]] = {}
    for item in overlaps:
        members = list(item.get("members") or [])
        key = str(item.get("overlap_id") or "")
        decorated.append(
            {
                "entity_id": key,
                "named": bool(members) and all(bool(member.get("named")) for member in members),
                "label": item.get("label") or key,
                "count": int(item.get("count") or 0),
                "overlap": item,
            }
        )
        mean = _mean_embedding(
            [
                centroids[str(member.get("entity_id") or "")]
                for member in members
                if centroids.get(str(member.get("entity_id") or ""))
            ]
        )
        if mean:
            overlap_centroids[key] = mean
    ordered = sort_clusters_identified_then_similarity(decorated, overlap_centroids)
    return [item["overlap"] for item in ordered]


def _unique_symlink_name(dest_dir: str, filename: str, used: set[str]) -> str:
    base = os.path.basename(filename) or "file"
    name, ext = os.path.splitext(base)
    candidate = base
    n = 2
    while candidate.lower() in used or os.path.lexists(os.path.join(dest_dir, candidate)):
        candidate = f"{name}__{n}{ext}"
        n += 1
    used.add(candidate.lower())
    return candidate


def stage_symlink_folder(paths: list[tuple[str, str]], *, prefix: str) -> dict[str, Any]:
    dest = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    os.chmod(dest, 0o755)
    used: set[str] = set()
    linked = 0
    skipped = 0
    for host_path, filename in paths:
        if not host_path or not os.path.lexists(host_path):
            skipped += 1
            continue
        name = _unique_symlink_name(dest, filename or os.path.basename(host_path), used)
        try:
            os.symlink(host_path, os.path.join(dest, name))
            linked += 1
        except OSError:
            skipped += 1
    return {"dir": dest, "linked": linked, "skipped": skipped}


def register_vision_routes(
    app: FastAPI,
    *,
    repo: FSIRepository,
    may_read: Callable[[str], bool],
    require_path_access: Callable[[str], None],
    to_host_path: Callable[[str], str],
    rag_enabled: Callable[[], bool],
    open_host_path: Callable[[str], dict[str, Any]] | None = None,
    match_threshold: Callable[[str], float] | None = None,
    current_principal: Callable[[], AccessPrincipal | None] | None = None,
) -> None:
    @app.get("/vision/clusters")
    def list_clusters(
        kind: Literal["person", "object"] = Query(...),
        named: Literal["unknown", "named", "all"] = Query("unknown"),
        limit: int = Query(80, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        names = repo.list_visual_entity_names()
        grouped: dict[str, list[dict[str, Any]]] = {}
        visible = _visible_detections(repo, may_read, kind)
        for row in visible:
            grouped.setdefault(str(row["entity_id"]), []).append(row)
        clusters = [_cluster_payload(eid, rows, names) for eid, rows in grouped.items()]
        if named == "unknown":
            clusters = [item for item in clusters if not item["named"]]
        elif named == "named":
            clusters = [item for item in clusters if item["named"]]
        visible_ids = {int(row["id"]) for row in visible}
        embeddings = {
            det_id: vec
            for det_id, vec in repo.list_visual_detection_embeddings(kind).items()
            if det_id in visible_ids
        }
        clusters = sort_clusters_identified_then_similarity(
            clusters, cluster_centroids(grouped, embeddings)
        )
        total = len(clusters)
        return {
            "kind": kind,
            "named": named,
            "total": total,
            "clusters": clusters[offset : offset + limit],
        }

    @app.get("/vision/clusters/{entity_id}")
    def get_cluster(entity_id: str) -> dict[str, Any]:
        entity_id = repo.resolve_visual_entity_id(entity_id)
        names = repo.list_visual_entity_names()
        rows = [
            row
            for row in _visible_detections(repo, may_read)
            if str(row.get("entity_id")) == entity_id
        ]
        if not rows:
            raise HTTPException(status_code=404, detail="Cluster not found")
        payload = _cluster_payload(entity_id, rows, names)
        payload["detections"] = [
            {
                "detection_id": int(row["id"]),
                "file_id": int(row["file_id"]),
                "path": row.get("path"),
                "filename": row.get("filename"),
                "quality": float(row.get("quality") or 0.0),
            }
            for row in rows
        ]
        return payload

    @app.get("/vision/overlaps")
    def list_overlaps(
        named: Literal["unknown", "named", "all"] = Query("all"),
        limit: int = Query(80, ge=1, le=200),
        offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        names = repo.list_visual_entity_names()
        by_file: dict[int, list[dict[str, Any]]] = {}
        visible = _visible_detections(repo, may_read)
        for row in visible:
            by_file.setdefault(int(row["file_id"]), []).append(row)
        grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        for rows in by_file.values():
            ids = tuple(sorted({str(row["entity_id"]) for row in rows}))
            if len(ids) < 2:
                continue
            grouped.setdefault(ids, []).extend(rows)
        overlaps: list[dict[str, Any]] = []
        for ids, rows in grouped.items():
            members = []
            unnamed = False
            for eid in ids:
                member_rows = [row for row in rows if str(row["entity_id"]) == eid]
                if not member_rows:
                    continue
                member = _cluster_payload(eid, member_rows, names)
                members.append(member)
                if not member["named"]:
                    unnamed = True
            if named == "unknown" and not unnamed:
                continue
            if named == "named" and unnamed:
                continue
            photos = []
            seen_files: set[int] = set()
            for row in rows:
                fid = int(row["file_id"])
                if fid in seen_files:
                    continue
                seen_files.add(fid)
                photos.append(
                    {
                        "file_id": fid,
                        "path": row.get("path"),
                        "filename": row.get("filename"),
                        "detection_id": int(row["id"]),
                    }
                )
            overlaps.append(
                {
                    "overlap_id": "+".join(ids),
                    "entity_ids": list(ids),
                    "members": members,
                    "count": len(photos),
                    "photos": photos[:12],
                    "label": " + ".join(member["label"] for member in members),
                }
            )
        grouped_members: dict[str, list[dict[str, Any]]] = {}
        for row in visible:
            grouped_members.setdefault(str(row["entity_id"]), []).append(row)
        visible_ids = {int(row["id"]) for row in visible}
        embeddings = {
            det_id: vec
            for det_id, vec in repo.list_visual_detection_embeddings().items()
            if det_id in visible_ids
        }
        overlaps = sort_overlaps_identified_then_similarity(
            overlaps, cluster_centroids(grouped_members, embeddings)
        )
        total = len(overlaps)
        return {"total": total, "overlaps": overlaps[offset : offset + limit]}

    @app.get("/vision/crops/{detection_id}")
    def get_crop(detection_id: int) -> Response:
        det = repo.get_visual_detection(detection_id)
        if not det or int(det.get("deleted") or 0):
            raise HTTPException(status_code=404, detail="Detection not found")
        require_path_access(str(det.get("path") or ""))
        path = Path(to_host_path(str(det.get("path") or "")))
        if not path.is_file():
            raise HTTPException(status_code=404, detail="File missing on disk")
        try:
            data = crop_detection_jpeg(path, det.get("bbox"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Crop failed: {exc}") from exc
        return Response(content=data, media_type="image/jpeg")

    def _require_cluster(entity_id: str) -> list[dict[str, Any]]:
        entity_id = repo.resolve_visual_entity_id(entity_id)
        rows = [
            row
            for row in _visible_detections(repo, may_read)
            if str(row.get("entity_id")) == entity_id
        ]
        if not rows:
            raise HTTPException(status_code=404, detail="Cluster not found")
        return rows

    def _stamp_and_queue(entity_id: str) -> dict[str, Any]:
        rows = _require_cluster(entity_id)
        paths = apply_stored_names_for_entity(repo, entity_id)
        if rag_enabled():
            for path in paths:
                repo.enqueue_job("rag_index", path, {"reason": "vision_name"})
        names = repo.list_visual_entity_names()
        return _cluster_payload(entity_id, rows, names)

    @app.post("/vision/clusters/{entity_id}/name")
    def name_cluster(entity_id: str, req: VisionNameRequest) -> dict[str, Any]:
        entity_id = repo.resolve_visual_entity_id(entity_id)
        _require_cluster(entity_id)
        name = req.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Name is required")
        repo.set_visual_entity_name(entity_id, name)
        return _stamp_and_queue(entity_id)

    @app.delete("/vision/clusters/{entity_id}/name")
    def clear_cluster_name(entity_id: str) -> dict[str, Any]:
        entity_id = repo.resolve_visual_entity_id(entity_id)
        _require_cluster(entity_id)
        repo.clear_visual_entity_name(entity_id)
        return _stamp_and_queue(entity_id)

    def _paths_for_entities(entity_ids: list[str], *, require_all: bool) -> list[tuple[str, str]]:
        wanted = [repo.resolve_visual_entity_id(eid) for eid in entity_ids if eid]
        wanted = [eid for eid in wanted if eid]
        if not wanted:
            raise HTTPException(status_code=400, detail="entity_id is required")
        by_file: dict[int, dict[str, Any]] = {}
        present: dict[int, set[str]] = {}
        for row in _visible_detections(repo, may_read):
            eid = str(row.get("entity_id") or "")
            if eid not in wanted:
                continue
            fid = int(row["file_id"])
            present.setdefault(fid, set()).add(eid)
            by_file[fid] = row
        paths: list[tuple[str, str]] = []
        seen: set[str] = set()
        for fid, row in by_file.items():
            if require_all and not set(wanted).issubset(present.get(fid) or set()):
                continue
            host = to_host_path(str(row.get("path") or ""))
            if host in seen:
                continue
            seen.add(host)
            paths.append((host, str(row.get("filename") or Path(host).name)))
        if not paths:
            raise HTTPException(status_code=404, detail="No photos found for that ID")
        return paths

    def _open_staged(
        paths: list[tuple[str, str]],
        prefix: str,
        *,
        open_now: bool,
    ) -> dict[str, Any]:
        staged = stage_symlink_folder(paths, prefix=prefix)
        if int(staged.get("linked") or 0) <= 0:
            raise HTTPException(status_code=404, detail="No reachable photos to link")
        opened = None
        if open_now and open_host_path is not None:
            try:
                opened = open_host_path(str(staged["dir"]))
            except HTTPException as exc:
                staged["open_error"] = str(exc.detail)
            except Exception as exc:  # noqa: BLE001
                staged["open_error"] = str(exc)
        staged["opened"] = opened
        return staged

    @app.post("/vision/folder")
    def open_vision_folder(req: VisionFolderRequest) -> dict[str, Any]:
        ids = list(req.entity_ids or [])
        if req.entity_id:
            ids.append(req.entity_id)
        ids = [repo.resolve_visual_entity_id(eid.strip()) for eid in ids if eid and eid.strip()]
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise HTTPException(status_code=400, detail="entity_id is required")
        for eid in ids:
            _require_cluster(eid)
        paths = _paths_for_entities(ids, require_all=len(ids) > 1)
        return _open_staged(paths, "marvinos-vision-", open_now=bool(req.open))

    @app.post("/vision/clusters/{entity_id}/folder")
    def open_cluster_folder(
        entity_id: str,
        open: bool = Query(True),
    ) -> dict[str, Any]:
        resolved = repo.resolve_visual_entity_id(entity_id)
        _require_cluster(resolved)
        paths = _paths_for_entities([resolved], require_all=False)
        return _open_staged(paths, "marvinos-vision-", open_now=bool(open))

    @app.post("/vision/merge")
    def merge_clusters(req: VisionMergeRequest) -> dict[str, Any]:
        ids = []
        for raw in req.entity_ids:
            eid = repo.resolve_visual_entity_id(str(raw or "").strip())
            if eid and eid not in ids:
                ids.append(eid)
        if len(ids) < 2:
            raise HTTPException(status_code=400, detail="Select at least two different IDs")
        kinds = set()
        for eid in ids:
            kind = repo.visual_entity_kind(eid)
            if not kind:
                raise HTTPException(status_code=404, detail="Cluster not found")
            kinds.add(kind)
        if kinds != {"person"}:
            raise HTTPException(status_code=400, detail="Only person IDs can be marked as the same identity")
        try:
            merged = repo.merge_visual_entity_ids(ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        paths = rewrite_merged_entity_ids(
            repo,
            canonical_id=str(merged["canonical_id"]),
            merged_ids=list(merged["merged_ids"]),
            file_ids=list(merged["file_ids"]),
        )
        if rag_enabled() and paths:
            repo.enqueue_jobs_batch("rag_index", paths, {"reason": "vision_merge"})
        rows = _require_cluster(str(merged["canonical_id"]))
        payload = _cluster_payload(str(merged["canonical_id"]), rows, repo.list_visual_entity_names())
        payload["merged_ids"] = merged["merged_ids"]
        payload["file_count"] = len(paths)
        return payload

    @app.post("/vision/clusters/{entity_id}/split")
    def split_cluster(entity_id: str, req: VisionSplitRequest) -> dict[str, Any]:
        resolved = repo.resolve_visual_entity_id(entity_id)
        rows = _require_cluster(resolved)
        kind = str(rows[0].get("kind") or "")
        visible_ids = {int(row["id"]) for row in rows}
        detection_ids = []
        for raw in req.detection_ids:
            det_id = int(raw)
            if det_id not in visible_ids:
                raise HTTPException(status_code=404, detail="Detection not found")
            detection_ids.append(det_id)
        threshold = 0.50 if kind == "person" else 0.95
        if match_threshold is not None:
            threshold = float(match_threshold(kind))
        try:
            split = repo.split_visual_detections(
                resolved,
                detection_ids,
                threshold=threshold,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        paths = rewrite_split_entity_ids(
            repo,
            from_id=str(split["entity_id"]),
            moved=list(split["moved"]),
        )
        if rag_enabled():
            for path in paths:
                repo.enqueue_job("rag_index", path, {"reason": "vision_split"})
        remaining = [
            row
            for row in _visible_detections(repo, may_read)
            if str(row.get("entity_id")) == resolved
        ]
        payload: dict[str, Any] = {
            "entity_id": resolved,
            "moved": split["moved"],
            "file_count": len(paths),
            "remaining": len(remaining),
        }
        if remaining:
            payload.update(
                _cluster_payload(resolved, remaining, repo.list_visual_entity_names())
            )
        return payload

    @app.post("/vision/clusters/{entity_id}/trash")
    def trash_cluster(entity_id: str) -> dict[str, Any]:
        principal = current_principal() if current_principal is not None else None
        if principal is None:
            raise HTTPException(status_code=401, detail="Desktop identity required")
        resolved = repo.resolve_visual_entity_id(entity_id)
        rows = _require_cluster(resolved)
        files: dict[str, str] = {}
        for row in rows:
            path = str(row.get("path") or "")
            if path and path not in files:
                files[path] = str(row.get("filename") or Path(path).name)
        trashed: list[str] = []
        failed: list[dict[str, str]] = []
        for path in files:
            host = to_host_path(path)
            try:
                require_path_access(path)
                if not principal_may_trash(host, principal):
                    raise PermissionError("Forbidden for current user")
                trash_path(host, principal)
                repo.mark_deleted(path)
                trashed.append(path)
            except Exception as exc:  # noqa: BLE001
                failed.append({"path": path, "error": str(exc)})
        if not trashed and failed:
            raise HTTPException(status_code=403, detail=failed[0]["error"])
        return {
            "entity_id": resolved,
            "trashed": len(trashed),
            "paths": trashed,
            "failed": failed,
        }
