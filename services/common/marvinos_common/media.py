from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {
    "mp3",
    "wav",
    "flac",
    "ogg",
    "oga",
    "opus",
    "m4a",
    "aac",
    "wma",
    "aiff",
    "aif",
}

VIDEO_EXTENSIONS = {
    "mp4",
    "m4v",
    "mov",
    "mkv",
    "webm",
    "avi",
    "wmv",
    "flv",
    "mpeg",
    "mpg",
    "3gp",
}


def extract_media_metadata(path: Path, content_type: str) -> dict[str, Any]:
    """Collect technical metadata for image / audio / video files."""
    if content_type == "image":
        return _image_metadata(path)
    if content_type == "audio":
        return _audio_metadata(path)
    if content_type == "video":
        return _video_metadata(path)
    return {}


def media_summary(meta: dict[str, Any]) -> str:
    """One-line human-readable summary for media metadata."""
    if not meta:
        return ""
    kind = meta.get("kind", "media")
    parts: list[str] = [str(kind)]
    if meta.get("format"):
        parts.append(str(meta["format"]))
    if meta.get("width") and meta.get("height"):
        parts.append(f"{meta['width']}x{meta['height']}")
    if meta.get("duration_seconds") is not None:
        parts.append(f"{meta['duration_seconds']:.1f}s")
    if meta.get("codec"):
        parts.append(str(meta["codec"]))
    if meta.get("sample_rate"):
        parts.append(f"{meta['sample_rate']}Hz")
    if meta.get("channels"):
        parts.append(f"{meta['channels']}ch")
    if meta.get("bitrate"):
        parts.append(f"{meta['bitrate']}bps")
    return " · ".join(parts)


def media_tags(meta: dict[str, Any]) -> list[str]:
    """Searchable tag list derived from media metadata."""
    if not meta:
        return []
    tags: list[str] = []
    for key in ("kind", "format", "codec", "container", "mode", "title", "artist", "album"):
        val = meta.get(key)
        if val:
            tags.append(f"{key}:{val}")
    if meta.get("width") and meta.get("height"):
        tags.append(f"resolution:{meta['width']}x{meta['height']}")
    if meta.get("duration_seconds") is not None:
        tags.append(f"duration:{meta['duration_seconds']:.1f}s")
    # Keep full structured payload as the last JSON tag entry for API consumers
    tags.append(f"meta:{json.dumps(meta, default=str)}")
    return tags


def _image_metadata(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {"kind": "image"}
    try:
        from PIL import Image
        from PIL.ExifTags import TAGS

        with Image.open(path) as img:
            meta["format"] = img.format or path.suffix.lstrip(".").upper()
            meta["width"] = img.width
            meta["height"] = img.height
            meta["mode"] = img.mode
            if hasattr(img, "info") and img.info.get("dpi"):
                meta["dpi"] = img.info.get("dpi")
            exif_data = {}
            try:
                raw = img.getexif()
                if raw:
                    for tag_id, value in raw.items():
                        name = TAGS.get(tag_id, str(tag_id))
                        if isinstance(value, bytes):
                            continue
                        exif_data[str(name)] = str(value)[:200]
            except Exception:
                pass
            if exif_data:
                # Keep a compact subset of useful EXIF keys
                keep = (
                    "Make",
                    "Model",
                    "DateTime",
                    "DateTimeOriginal",
                    "Orientation",
                    "Software",
                    "LensModel",
                    "FocalLength",
                    "ExposureTime",
                    "FNumber",
                    "ISOSpeedRatings",
                    "GPSInfo",
                )
                compact = {k: exif_data[k] for k in keep if k in exif_data}
                if compact:
                    meta["exif"] = compact
    except Exception as exc:
        logger.info("image metadata failed path=%s err=%s", path, exc)
        meta["error"] = str(exc)[:200]
    return meta


def _audio_metadata(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {"kind": "audio"}
    try:
        from mutagen import File as MutagenFile

        audio = MutagenFile(str(path))
        if audio is None:
            meta["error"] = "unrecognized audio format"
            return meta
        info = getattr(audio, "info", None)
        if info is not None:
            if getattr(info, "length", None) is not None:
                meta["duration_seconds"] = round(float(info.length), 3)
            if getattr(info, "bitrate", None):
                meta["bitrate"] = int(info.bitrate)
            if getattr(info, "sample_rate", None):
                meta["sample_rate"] = int(info.sample_rate)
            if getattr(info, "channels", None):
                meta["channels"] = int(info.channels)
        meta["format"] = path.suffix.lstrip(".").upper() or type(audio).__name__
        # Common tags
        tags = getattr(audio, "tags", None)
        if tags:
            mapping = {
                "title": ("TIT2", "TITLE", "\xa9nam"),
                "artist": ("TPE1", "ARTIST", "\xa9ART"),
                "album": ("TALB", "ALBUM", "\xa9alb"),
            }
            for out_key, candidates in mapping.items():
                for cand in candidates:
                    if cand in tags:
                        val = tags[cand]
                        if isinstance(val, list):
                            val = val[0] if val else ""
                        meta[out_key] = str(val)[:200]
                        break
    except Exception as exc:
        logger.info("audio metadata failed path=%s err=%s", path, exc)
        meta["error"] = str(exc)[:200]
    # Prefer ffprobe duration/codec when available
    probe = _ffprobe(path)
    if probe:
        meta.update({k: v for k, v in probe.items() if k != "kind"})
        meta["kind"] = "audio"
    return meta


def _video_metadata(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {"kind": "video", "format": path.suffix.lstrip(".").upper()}
    probe = _ffprobe(path)
    if probe:
        meta.update(probe)
        meta["kind"] = "video"
    else:
        meta["error"] = "ffprobe unavailable or failed"
    return meta


def _ffprobe(path: Path) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return {}
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        logger.info("ffprobe failed path=%s err=%s", path, exc)
        return {}

    out: dict[str, Any] = {}
    fmt = data.get("format") or {}
    if fmt.get("format_name"):
        out["container"] = str(fmt["format_name"]).split(",")[0]
    if fmt.get("duration"):
        try:
            out["duration_seconds"] = round(float(fmt["duration"]), 3)
        except (TypeError, ValueError):
            pass
    if fmt.get("bit_rate"):
        try:
            out["bitrate"] = int(fmt["bit_rate"])
        except (TypeError, ValueError):
            pass
    tags = fmt.get("tags") or {}
    for key in ("title", "artist", "album"):
        if tags.get(key):
            out[key] = str(tags[key])[:200]

    for stream in data.get("streams") or []:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and "width" not in out:
            if stream.get("width"):
                out["width"] = int(stream["width"])
            if stream.get("height"):
                out["height"] = int(stream["height"])
            if stream.get("codec_name"):
                out["codec"] = stream["codec_name"]
            if stream.get("avg_frame_rate") and stream["avg_frame_rate"] not in ("0/0", "N/A"):
                out["frame_rate"] = stream["avg_frame_rate"]
        elif codec_type == "audio" and "audio_codec" not in out:
            if stream.get("codec_name"):
                out["audio_codec"] = stream["codec_name"]
            if stream.get("sample_rate"):
                try:
                    out["sample_rate"] = int(stream["sample_rate"])
                except (TypeError, ValueError):
                    pass
            if stream.get("channels"):
                out["channels"] = int(stream["channels"])
    return out
