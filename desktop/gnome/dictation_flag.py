"""MarvinOS Voice dictation flag: live only while the writer PID is running."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


FLAG_RELATIVE = Path(".config") / "marvinos" / "dictation-active"


def flag_path(*, home: str | os.PathLike[str] | None = None) -> Path:
    root = Path(home) if home is not None else Path.home()
    return root / FLAG_RELATIVE


def proc_starttime(pid: int) -> int | None:
    """Return ``/proc/<pid>/stat`` starttime, or None if the process is gone."""
    info = _proc_info(pid)
    if info is None:
        return None
    return info[1]


def dictation_active(
    *,
    home: str | os.PathLike[str] | None = None,
    uid: int | None = None,
) -> bool:
    """True when Voice wrote a flag whose PID is still alive.

    Empty files, dead PIDs, PID reuse, and zombies are treated as inactive so a
    crashed Voice process cannot deafen Chat wake listen. Session length is not
    limited: a long dictation stays active while that PID lives.
    """
    path = flag_path(home=home)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return False
    parsed = parse_flag(raw)
    if parsed is None:
        return False
    pid, starttime = parsed
    expected_uid = uid
    if expected_uid is None:
        try:
            expected_uid = path.stat().st_uid
        except OSError:
            expected_uid = os.getuid()
    return _process_matches(pid, starttime=starttime, uid=expected_uid)


def parse_flag(raw: str) -> tuple[int, int | None] | None:
    text = (raw or "").strip()
    if not text:
        return None
    pid: int | None = None
    starttime: int | None = None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        pid = _as_positive_int(data.get("pid"))
        starttime = _as_nonneg_int(data.get("starttime"))
    else:
        values: dict[str, str] = {}
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if len(lines) == 1 and lines[0].isdigit():
            pid = _as_positive_int(lines[0])
        else:
            for line in lines:
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip().lower()] = value.strip()
            pid = _as_positive_int(values.get("pid"))
            starttime = _as_nonneg_int(values.get("starttime"))
    if pid is None:
        return None
    return pid, starttime


def write_flag(
    *,
    home: str | os.PathLike[str] | None = None,
    pid: int | None = None,
    starttime: int | None = None,
) -> Path:
    """Write the current process identity into the dictation flag."""
    writer_pid = int(pid if pid is not None else os.getpid())
    writer_start = starttime if starttime is not None else proc_starttime(writer_pid)
    path = flag_path(home=home)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"pid": writer_pid}
    if writer_start is not None:
        payload["starttime"] = int(writer_start)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)
    return path


def clear_flag(*, home: str | os.PathLike[str] | None = None) -> None:
    path = flag_path(home=home)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _proc_info(pid: int) -> tuple[str, int] | None:
    if pid <= 1:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return fields[0], int(fields[19])
    except (TypeError, ValueError):
        return None


def _process_matches(pid: int, *, starttime: int | None, uid: int | None) -> bool:
    info = _proc_info(pid)
    if info is None:
        return False
    state, live_start = info
    if state == "Z":
        return False
    if starttime is not None and live_start != int(starttime):
        return False
    if uid is not None:
        try:
            proc_uid = Path(f"/proc/{pid}").stat().st_uid
        except OSError:
            return False
        if proc_uid != int(uid):
            return False
    return True


def _as_positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 1 else None


def _as_nonneg_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None
