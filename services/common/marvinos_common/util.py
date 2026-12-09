from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path


logger = logging.getLogger(__name__)

TEXT_EXTENSIONS = {
    "txt",
    "md",
    "markdown",
    "rst",
    "log",
    "csv",
    "tsv",
    "json",
    "jsonl",
    "yaml",
    "yml",
    "toml",
    "ini",
    "cfg",
    "conf",
    "env",
    "py",
    "js",
    "ts",
    "tsx",
    "jsx",
    "java",
    "c",
    "cc",
    "cpp",
    "h",
    "hpp",
    "go",
    "rs",
    "rb",
    "php",
    "sh",
    "bash",
    "zsh",
    "fish",
    "ps1",
    "sql",
    "html",
    "htm",
    "xml",
    "css",
    "scss",
    "less",
    "vue",
    "svelte",
    "kt",
    "kts",
    "swift",
    "r",
    "lua",
    "pl",
    "pm",
    "dockerfile",
    "makefile",
    "cmake",
    "gradle",
    "properties",
}

IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "tiff", "tif", "svg"}


def setup_logging(logs_dir: Path, name: str = "marvinos") -> logging.Logger:
    logs_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(name)
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter(
        '{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)r}'
    )
    fh = logging.FileHandler(logs_dir / f"{name}.log")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(fh)
    log.addHandler(sh)
    return log


def sha256_file(path: Path, max_bytes: int | None = None) -> str:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
            if max_bytes is not None and total >= max_bytes:
                break
    return h.hexdigest()


def classify_content(path: Path, mime_type: str) -> str:
    from marvinos_common.extractors import is_document
    from marvinos_common.media import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS

    ext = path.suffix.lstrip(".").lower()
    if ext in IMAGE_EXTENSIONS or mime_type.startswith("image/"):
        return "image"
    if ext in AUDIO_EXTENSIONS or mime_type.startswith("audio/"):
        return "audio"
    if ext in VIDEO_EXTENSIONS or mime_type.startswith("video/"):
        return "video"
    if ext in TEXT_EXTENSIONS or mime_type.startswith("text/"):
        return "text"
    if mime_type in ("application/json", "application/xml", "application/javascript"):
        return "text"
    if is_document(path, mime_type):
        return "document"
    if mime_type in (
        "application/zip",
        "application/x-tar",
        "application/gzip",
        "application/x-7z-compressed",
    ):
        return "archive"
    if mime_type == "application/octet-stream":
        return "binary"
    return "unknown"


def detect_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def is_indexable(path: Path, indexable_types: set[str]) -> bool:
    """True when the file's content type is on the allowlist."""
    content_type = classify_content(path, detect_mime(path))
    return content_type in indexable_types


def extract_text(path: Path, max_chars: int) -> str | None:
    content_type = classify_content(path, detect_mime(path))
    if content_type == "document":
        from marvinos_common.extractors import extract_document_text

        return extract_document_text(path, max_chars)
    if content_type != "text":
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    # Skip likely binary
    if b"\x00" in raw[:8192]:
        return None
    for encoding in ("utf-8", "utf-16", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            text = None
    else:
        return None
    if text is None:
        return None
    text = text.replace("\x00", "")
    if len(text) > max_chars:
        text = text[:max_chars]
    return text


def file_times(path: Path) -> tuple[str | None, str]:
    st = path.stat()
    mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).replace(microsecond=0).isoformat()
    created = None
    if hasattr(st, "st_birthtime"):
        created = datetime.fromtimestamp(st.st_birthtime, tz=timezone.utc).replace(
            microsecond=0
        ).isoformat()
    elif hasattr(st, "st_ctime"):
        created = datetime.fromtimestamp(st.st_ctime, tz=timezone.utc).replace(
            microsecond=0
        ).isoformat()
    return created, mtime


def normalize_exclusion_prefix(raw: str) -> str:
    """Absolute/expanded directory prefix without a trailing slash (except ``/``)."""
    value = (raw or "").strip()
    if not value:
        return ""
    path = Path(value).expanduser()
    text = str(path)
    if text != "/":
        text = text.rstrip("/")
    return text


def path_matches_exclusion_prefix(path: Path | str, prefixes: Sequence[str]) -> bool:
    text = str(path)
    if text != "/":
        text = text.rstrip("/")
    for pref in prefixes:
        if not pref:
            continue
        if text == pref or text.startswith(pref + "/"):
            return True
    return False


def should_exclude(
    path: Path,
    exclusions: set[str],
    exclude_hidden: bool = True,
    path_prefixes: Sequence[str] | None = None,
) -> bool:
    """Return True if path should be skipped.

    ``exclusions`` matches any path *component* by name (legacy).
    ``path_prefixes`` matches absolute/expanded directory prefixes (prefs list).

    Hidden means any path component starting with '.' (dotfiles and anything
    under hidden directories such as .cache, .config, .local).
    """
    if path_prefixes and path_matches_exclusion_prefix(path, path_prefixes):
        return True
    for part in path.parts:
        if part in (".", "..", "/"):
            continue
        if part in exclusions:
            return True
        if exclude_hidden and part.startswith("."):
            return True
    return False


def iter_scannable_files(
    root: Path,
    exclusions: set[str],
    exclude_hidden: bool = True,
    path_prefixes: Sequence[str] | None = None,
):
    """Walk root, pruning excluded/hidden directories for faster scans."""
    if not root.exists():
        return
    prefixes = list(path_prefixes or ())
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept: list[str] = []
        for name in dirnames:
            candidate = Path(dirpath) / name
            if should_exclude(
                candidate,
                exclusions,
                exclude_hidden=exclude_hidden,
                path_prefixes=prefixes,
            ):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            path = Path(dirpath) / name
            if should_exclude(
                path,
                exclusions,
                exclude_hidden=exclude_hidden,
                path_prefixes=prefixes,
            ):
                continue
            yield path


def is_stable(path: Path, checks: int = 2, interval: float = 0.75) -> bool:
    import time

    if not path.exists() or not path.is_file():
        return False
    last_size = None
    last_mtime = None
    for _ in range(checks):
        try:
            st = path.stat()
        except OSError:
            return False
        if last_size is not None and (st.st_size != last_size or st.st_mtime != last_mtime):
            last_size = st.st_size
            last_mtime = st.st_mtime
            time.sleep(interval)
            continue
        last_size = st.st_size
        last_mtime = st.st_mtime
        time.sleep(interval)
    try:
        st = path.stat()
    except OSError:
        return False
    return st.st_size == last_size and st.st_mtime == last_mtime


def env_truthy(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}
