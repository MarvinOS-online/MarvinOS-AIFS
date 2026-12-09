from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Cap native thread pools before numpy/OpenCV import. Vision runs under a
# systemd TasksMax cgroup; unbounded OpenBLAS/OpenCV forks get rejected and
# the process SEGVs (leaving images stuck in processing_vision).
for _env_key in (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "OPENCV_FOR_THREADS_NUM",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ.setdefault(_env_key, "4")

import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

_VAGUE = frozenset(
    {
        "thing",
        "object",
        "item",
        "stuff",
        "unknown",
        "unidentified",
        "device",
        "gadget",
        "box",
        "something",
        "rectangle",
        "rectangles",
        "shape",
        "shapes",
        "panel",
        "pattern",
        "prop",
        "geometry",
        "abstract",
    }
)


@dataclass
class DetectedEntity:
    kind: str  # person | object
    label: str
    bbox: list[float]  # normalized x,y,w,h in 0..1
    embedding: list[float]
    quality: float
    unknown: bool = True


def mint_entity_id(kind: str, embedding: list[float]) -> str:
    prefix = "person_" if kind == "person" else "object_"
    digest = hashlib.sha1(
        (",".join(f"{v:.5f}" for v in embedding[:64])).encode()
    ).hexdigest()[:10]
    return f"{prefix}{digest}"


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(vec))
    if n <= 1e-9:
        return vec
    return vec / n



# ---------------------------------------------------------------------------
# Learned embeddings
#
# People: OpenCV YuNet (face detection) + SFace (128-d identity embedding).
# Objects: CLIP ViT-B/32 image encoder via onnxruntime (512-d).
# Models live in MARVINOS_VISION_MODEL_DIR (default /opt/MarvinOS_Data/models/vision)
# and are fetched once by native/bin/fetch-vision-models.sh.
#
# Pixel/gradient features were removed: unrelated crops scored 0.90+ cosine
# and produced false cross-photo matches.
# ---------------------------------------------------------------------------

MODEL_DIR_ENV = "MARVINOS_VISION_MODEL_DIR"
DEFAULT_MODEL_DIR = "/opt/MarvinOS_Data/models/vision"
YUNET_FILE = "yunet.onnx"
SFACE_FILE = "sface.onnx"
CLIP_FILE = "clip_vision.onnx"

# Faces smaller than this (in pixels, either side) are too blurry to embed reliably.
MIN_FACE_PX = 40
CLIP_SIZE = 224
_CLIP_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
_CLIP_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

_model_lock = threading.Lock()
_face_detector: Any = None
_face_recognizer: Any = None
_clip_session: Any = None
_unavailable: set[str] = set()


def vision_model_dir() -> Path:
    return Path(os.environ.get(MODEL_DIR_ENV, DEFAULT_MODEL_DIR))


def _model_file(name: str) -> Path | None:
    path = vision_model_dir() / name
    if path.is_file():
        return path
    logger.warning("vision model missing path=%s (run native/bin/fetch-vision-models.sh)", path)
    return None


def _thin_skip_local_entities() -> bool:
    if os.environ.get("MARVINOS_MODE", "full").strip().lower() != "thin":
        return False
    return os.environ.get("MARVINOS_THIN_LOCAL_ENTITIES", "").strip().lower() not in (
        "1",
        "true",
        "yes",
    )


def _get_face_models() -> tuple[Any, Any]:
    global _face_detector, _face_recognizer
    with _model_lock:
        if _face_recognizer is None and "face" not in _unavailable:
            if _thin_skip_local_entities():
                logger.info("thin mode: skipping local CPU face models")
                _unavailable.add("face")
                return _face_detector, _face_recognizer
            det_path = _model_file(YUNET_FILE)
            rec_path = _model_file(SFACE_FILE)
            if det_path is None or rec_path is None:
                _unavailable.add("face")
            else:
                try:
                    import cv2

                    _face_detector = cv2.FaceDetectorYN.create(
                        str(det_path), "", (320, 320), 0.7, 0.3, 5000
                    )
                    _face_recognizer = cv2.FaceRecognizerSF.create(str(rec_path), "")
                except Exception as exc:
                    logger.warning("face models failed to load err=%s", exc)
                    _unavailable.add("face")
        return _face_detector, _face_recognizer


def _get_clip_session() -> Any:
    global _clip_session
    with _model_lock:
        if _clip_session is None and "clip" not in _unavailable:
            if _thin_skip_local_entities():
                logger.info("thin mode: skipping local CPU CLIP model")
                _unavailable.add("clip")
                return _clip_session
            path = _model_file(CLIP_FILE)
            if path is None:
                _unavailable.add("clip")
            else:
                try:
                    import onnxruntime as ort

                    opts = ort.SessionOptions()
                    # Keep CPU use modest; vision indexing shares the host.
                    opts.intra_op_num_threads = 2
                    opts.inter_op_num_threads = 1
                    _clip_session = ort.InferenceSession(
                        str(path), sess_options=opts, providers=["CPUExecutionProvider"]
                    )
                except Exception as exc:
                    logger.warning("clip model failed to load err=%s", exc)
                    _unavailable.add("clip")
        return _clip_session


def _clip_preprocess(img: Image.Image) -> np.ndarray:
    rgb = img.convert("RGB")
    w, h = rgb.size
    scale = CLIP_SIZE / float(min(w, h))
    rgb = rgb.resize((max(CLIP_SIZE, round(w * scale)), max(CLIP_SIZE, round(h * scale))), Image.BICUBIC)
    w, h = rgb.size
    left = (w - CLIP_SIZE) // 2
    top = (h - CLIP_SIZE) // 2
    rgb = rgb.crop((left, top, left + CLIP_SIZE, top + CLIP_SIZE))
    arr = (np.asarray(rgb, dtype=np.float32) / 255.0 - _CLIP_MEAN) / _CLIP_STD
    return arr.transpose(2, 0, 1)


def clip_embeddings(imgs: list[Image.Image]) -> list[list[float]] | None:
    """Unit-norm CLIP image embeddings, one per input. None when the model is unavailable."""
    if not imgs:
        return []
    sess = _get_clip_session()
    if sess is None:
        return None
    batch = np.stack([_clip_preprocess(im) for im in imgs]).astype(np.float32)
    out = sess.run(None, {sess.get_inputs()[0].name: batch})[0].astype(np.float32)
    norms = np.linalg.norm(out, axis=1, keepdims=True)
    out = out / np.maximum(norms, 1e-9)
    return out.tolist()


def face_embedding_available() -> bool:
    return _get_face_models()[1] is not None


def object_embedding_available() -> bool:
    return _get_clip_session() is not None


def _load_bgr(path: Path) -> np.ndarray | None:
    try:
        import cv2

        data = np.fromfile(str(path), dtype=np.uint8)
        img = cv2.imdecode(data, cv2.IMREAD_COLOR)
        return img
    except Exception as exc:
        logger.info("image load failed path=%s err=%s", path, exc)
        return None


def detect_faces(path: Path, *, max_faces: int = 12) -> list[DetectedEntity]:
    """Detect faces with YuNet and embed each aligned face with SFace."""
    detector, recognizer = _get_face_models()
    if detector is None or recognizer is None:
        return []

    bgr = _load_bgr(path)
    if bgr is None:
        return []
    h, w = bgr.shape[:2]
    if h < 32 or w < 32:
        return []

    with _model_lock:
        detector.setInputSize((w, h))
        _, rows = detector.detect(bgr)
        if rows is None or len(rows) == 0:
            return []
        rows = rows[:max_faces]
        aligned = [recognizer.alignCrop(bgr, row) for row in rows]
        feats = [recognizer.feature(crop) for crop in aligned]

    out: list[DetectedEntity] = []
    for row, feat in zip(rows, feats):
        x, y, fw, fh = (float(v) for v in row[:4])
        if fw < MIN_FACE_PX or fh < MIN_FACE_PX:
            continue
        x0 = max(0.0, x)
        y0 = max(0.0, y)
        x1 = min(float(w), x + fw)
        y1 = min(float(h), y + fh)
        vec = _l2_normalize(np.asarray(feat, dtype=np.float32).reshape(-1))
        area = ((x1 - x0) * (y1 - y0)) / float(w * h)
        out.append(
            DetectedEntity(
                kind="person",
                label="unidentified person",
                bbox=[x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h],
                embedding=vec.astype(np.float32).tolist(),
                quality=float(min(1.0, area * 8.0)) * float(row[14]),
                unknown=True,
            )
        )
    return out


def parse_object_proposals(raw: str) -> list[dict[str, Any]]:
    """Parse vision JSON listing objects with optional bbox + unknown flag."""
    text = (raw or "").strip()
    if not text:
        return []
    # Strip fences
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # Try to find a JSON array/object substring
        m = re.search(r"(\{.*\}|\[.*\])", text, re.DOTALL)
        if not m:
            return []
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            return []
    items: list[Any]
    if isinstance(data, dict):
        items = data.get("objects") or data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("name") or "").strip()
        if not label:
            continue
        unknown = bool(item.get("unknown", False))
        low = label.lower()
        if any(tok in low for tok in ("unidentified", "unknown", "not sure")):
            unknown = True
        if low in _VAGUE:
            unknown = True
        if any(
            tok in low
            for tok in (
                "rectangle",
                "striped",
                "stripe",
                "geometric",
                "abstract",
                "panel",
                "apparatus",
            )
        ):
            unknown = True
        bbox = item.get("bbox") or item.get("box")
        norm: list[float] | None = None
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            try:
                norm = [float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])]
                # Clamp
                norm = [max(0.0, min(1.0, v)) for v in norm]
            except (TypeError, ValueError):
                norm = None
        out.append({"label": label[:120], "unknown": unknown, "bbox": norm})
    return out[:24]


def detect_unknown_objects(
    path: Path,
    proposals: list[dict[str, Any]],
    *,
    max_objects: int = 8,
) -> tuple[list[DetectedEntity], list[str]]:
    """Build embeddings for unknown object crops; return (entities, known_labels)."""
    known: list[str] = []
    entities: list[DetectedEntity] = []
    try:
        img = Image.open(path).convert("RGB")
    except Exception as exc:
        logger.info("pil open failed path=%s err=%s", path, exc)
        for p in proposals:
            if not p.get("unknown"):
                known.append(str(p["label"]))
        return [], known

    w, h = img.size
    pending: list[tuple[Image.Image, str, list[float]]] = []
    for prop in proposals:
        label = str(prop.get("label") or "")
        if not prop.get("unknown"):
            known.append(label)
            continue
        bbox = prop.get("bbox")
        if not bbox or len(bbox) != 4:
            # Whole-image fallback crop (center) for unknown without bbox
            side = min(w, h) // 2
            x0 = (w - side) // 2
            y0 = (h - side) // 2
            crop = img.crop((x0, y0, x0 + side, y0 + side))
            nx, ny, nw, nh = x0 / w, y0 / h, side / w, side / h
        else:
            x, y, bw, bh = bbox
            # Accept either xywh or xyxy normalized; treat values >1 as invalid already clamped
            if bw > 1.0 or bh > 1.0:
                continue
            # If looks like xyxy (x2>x1 style when w,h small): detect by x+w<=1.2
            x0 = int(x * w)
            y0 = int(y * h)
            x1 = int((x + bw) * w)
            y1 = int((y + bh) * h)
            if x1 <= x0 or y1 <= y0:
                continue
            crop = img.crop((x0, y0, x1, y1))
            nx, ny, nw, nh = x, y, bw, bh
        if crop.size[0] < 8 or crop.size[1] < 8:
            continue
        pending.append((crop, label, [nx, ny, nw, nh]))
        if len(pending) >= max_objects:
            break

    if pending:
        embs = clip_embeddings([c for c, _, _ in pending])
        if embs is None:
            # No object model: skip object entities rather than emit unmatchable vectors.
            return [], known
        for (_, label, bbox), emb in zip(pending, embs):
            entities.append(
                DetectedEntity(
                    kind="object",
                    label=f"unidentified object — {label}"[:160],
                    bbox=bbox,
                    embedding=emb,
                    quality=0.5,
                    unknown=True,
                )
            )
    return entities, known


def detect_salient_blobs(
    path: Path,
    *,
    max_objects: int = 4,
) -> list[DetectedEntity]:
    """Fallback unknown-object regions via large colorful blobs (OpenCV)."""
    try:
        import cv2
    except ImportError:
        return []
    bgr = _load_bgr(path)
    if bgr is None:
        return []
    h, w = bgr.shape[:2]
    if h < 32 or w < 32:
        return []
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]
    mask = ((sat > 80) & (val > 40) & (val < 245)).astype("uint8") * 255
    mask = cv2.medianBlur(mask, 5)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    areas: list[tuple[int, int, int, int, int]] = []
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area = int(bw * bh)
        if area < 0.02 * w * h or area > 0.85 * w * h:
            continue
        if bw < 24 or bh < 24:
            continue
        areas.append((area, x, y, bw, bh))
    areas.sort(reverse=True)
    rgb = Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    chosen = areas[:max_objects]
    if not chosen:
        return []
    embs = clip_embeddings([rgb.crop((x, y, x + bw, y + bh)) for _, x, y, bw, bh in chosen])
    if embs is None:
        return []
    out: list[DetectedEntity] = []
    for (area, x, y, bw, bh), emb in zip(chosen, embs):
        out.append(
            DetectedEntity(
                kind="object",
                label="unidentified object — salient region",
                bbox=[x / w, y / h, bw / w, bh / h],
                embedding=emb,
                quality=float(min(1.0, area / float(w * h) * 4.0)),
                unknown=True,
            )
        )
    return out
