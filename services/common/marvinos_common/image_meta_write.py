from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


class MetadataWriteResult:
    def __init__(
        self,
        *,
        attempted: bool,
        written: bool,
        skipped_readonly: bool = False,
        error: str | None = None,
    ) -> None:
        self.attempted = attempted
        self.written = written
        self.skipped_readonly = skipped_readonly
        self.error = error


def write_image_description_keywords(
    path: Path,
    *,
    description: str,
    keywords: list[str],
) -> MetadataWriteResult:
    """Write Description + Keywords into an image via exiftool.

    If the file is not writable, return skipped_readonly without raising.
    """
    path = Path(path)
    if not path.is_file():
        return MetadataWriteResult(
            attempted=True, written=False, error="file missing"
        )
    if not shutil.which("exiftool"):
        return MetadataWriteResult(
            attempted=True, written=False, error="exiftool not installed"
        )

    try:
        if not os_access_write(path):
            return MetadataWriteResult(
                attempted=True, written=False, skipped_readonly=True
            )
    except OSError as exc:
        return MetadataWriteResult(
            attempted=True,
            written=False,
            skipped_readonly=True,
            error=str(exc)[:200],
        )

    desc = (description or "").strip()[:1800]
    kws = [k.strip() for k in keywords if k and str(k).strip()][:40]
    kw_joined = ", ".join(kws)

    args = [
        "exiftool",
        "-overwrite_original",
        "-q",
        f"-Description={desc}",
        f"-ImageDescription={desc}",
        f"-Caption-Abstract={desc}",
    ]
    if kw_joined:
        args.append(f"-Keywords={kw_joined}")
        args.append(f"-Subject={kw_joined}")
    args.append(str(path))

    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        return MetadataWriteResult(
            attempted=True, written=False, error=str(exc)[:300]
        )

    err = (proc.stderr or "").strip() or (proc.stdout or "").strip()
    if proc.returncode != 0:
        low = err.lower()
        readonly = any(
            tok in low
            for tok in (
                "permission denied",
                "read-only",
                "readonly",
                "not writable",
                "operation not permitted",
            )
        )
        return MetadataWriteResult(
            attempted=True,
            written=False,
            skipped_readonly=readonly,
            error=err[:300] or f"exiftool exit {proc.returncode}",
        )
    return MetadataWriteResult(attempted=True, written=True)


def os_access_write(path: Path) -> bool:
    import os
    import stat

    st = path.stat()
    # Respect host chmod intent: no owner-write bit => treat as read-only
    # even when the process is root (containers often run as root).
    if not (st.st_mode & stat.S_IWUSR):
        return False
    return os.access(path, os.W_OK)
