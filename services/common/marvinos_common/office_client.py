"""Client for the MarvinOS Office service on its root-only Unix socket."""

from __future__ import annotations

import os
import pwd
import time
from typing import Any

import httpx

from marvinos_common.local_auth import load_local_api_token

DEFAULT_SOCKET = "/run/marvinos-office/office.sock"
DEFAULT_WAIT = 30.0
MAX_WAIT = 300.0


class OfficeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = int(status)
        self.detail = str(detail)


def socket_path() -> str:
    return (os.environ.get("MARVINOS_OFFICE_SOCKET") or DEFAULT_SOCKET).strip()


def installed() -> bool:
    return os.path.exists(socket_path())


def request(method: str, path: str, *, body: Any = None, params: dict[str, Any] | None = None,
            timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
    """Send one request and return the backend status and JSON body."""
    sock = socket_path()
    if not os.path.exists(sock):
        raise OfficeError(503, "MarvinOS Office is not installed or not running")
    token = (load_local_api_token() or "").strip()
    headers = {"x-marvinos-token": token} if token else {}
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://office",
                          timeout=httpx.Timeout(timeout, connect=5.0)) as client:
            resp = client.request(method, path, json=body, params=params, headers=headers)
    except httpx.TimeoutException as exc:
        raise OfficeError(504, "MarvinOS Office did not answer in time") from exc
    except httpx.HTTPError as exc:
        raise OfficeError(503, f"MarvinOS Office is not reachable: {exc}") from exc
    try:
        data = resp.json()
    except ValueError as exc:
        raise OfficeError(502, "MarvinOS Office returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise OfficeError(502, "MarvinOS Office returned invalid JSON")
    return resp.status_code, data


def _ok(status: int, data: dict[str, Any]) -> dict[str, Any]:
    if status >= 400:
        raise OfficeError(status, str(data.get("detail") or f"Office HTTP {status}"))
    return data


def health() -> dict[str, Any]:
    return _ok(*request("GET", "/office/health", timeout=20.0))


def actions() -> list[dict[str, Any]]:
    data = _ok(*request("GET", "/office/actions", timeout=20.0))
    return [row for row in data.get("actions") or [] if isinstance(row, dict) and row.get("name")]


def run(uid: int, action: str, params: dict[str, Any], *, granted_roots: list[str] | None = None,
        timeout: float = 300.0) -> dict[str, Any]:
    """Run one action as ``uid`` and wait for its result."""
    body: dict[str, Any] = {"uid": int(uid), "action": action, "params": params, "wait_seconds": DEFAULT_WAIT}
    if granted_roots:
        body["granted_roots"] = list(granted_roots)
    job = _ok(*request("POST", "/office/run", body=body, timeout=DEFAULT_WAIT + 30))
    deadline = time.monotonic() + timeout
    while job.get("status") in {"queued", "running"}:
        job_id = str(job.get("job_id") or "")
        if time.monotonic() > deadline:
            try:
                request("POST", f"/office/jobs/{job_id}/cancel", body={"uid": int(uid)})
            except OfficeError:
                pass
            raise OfficeError(504, "The office job took too long")
        time.sleep(0.5)
        job = _ok(*request("GET", f"/office/jobs/{job_id}", params={"uid": int(uid)}))
    if job.get("status") != "succeeded":
        err = job.get("error") or {}
        raise OfficeError(int(err.get("status") or 502), str(err.get("detail") or f"Office job {job.get('status')}"))
    result = job.get("result")
    return result if isinstance(result, dict) else {}


def home_of(uid: int) -> str:
    try:
        return os.path.realpath(pwd.getpwuid(int(uid)).pw_dir)
    except (KeyError, ValueError):
        return ""


def in_home(uid: int, path: str) -> bool:
    home = home_of(uid)
    real = os.path.realpath(path)
    return bool(home) and home != "/" and (real == home or real.startswith(home.rstrip("/") + "/"))


def inspect_text(result: dict[str, Any]) -> str:
    """Flatten an ``inspect_document`` result into readable lines."""
    lines: list[str] = []
    kind = str(result.get("kind") or "")
    if kind == "spreadsheet":
        for sheet in result.get("sheets") or []:
            if isinstance(sheet, dict):
                lines.append(f"Sheet {sheet.get('name')}: range {sheet.get('range')}, "
                             f"{sheet.get('rows')} rows, {sheet.get('columns')} columns")
        if result.get("sheet"):
            lines.append(f"Rows of sheet {result.get('sheet')}:")
    for item in result.get("items") or []:
        if not isinstance(item, dict):
            continue
        if kind == "spreadsheet":
            values = " | ".join("" if v is None else str(v) for v in item.get("values") or [])
            lines.append(f"{item.get('start') or item.get('row')}: {values}")
        elif kind == "presentation":
            lines.append(f"Slide {item.get('number')}: {item.get('title') or ''}")
            text = item.get("text")
            for part in text if isinstance(text, list) else [text]:
                if part:
                    lines.append(f"- {part}")
            for table in item.get("tables") or []:
                rows = table.get("rows") if isinstance(table, dict) else table
                for row in rows or []:
                    if isinstance(row, list):
                        lines.append(" | ".join("" if v is None else str(v) for v in row))
            if item.get("notes"):
                lines.append(f"Notes: {item['notes']}")
        else:
            tag = str(item.get("type") or "")
            if tag == "table":
                for row in item.get("rows") or []:
                    if isinstance(row, list):
                        lines.append(" | ".join("" if v is None else str(v) for v in row))
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            if tag == "title":
                lines.append(f"# {text}")
            elif tag == "heading":
                lines.append(f"{'#' * (int(item.get('level') or 1) + 1)} {text}")
            elif tag == "list_item":
                lines.append(f"- {text}")
            elif tag == "comment":
                lines.append(f"Comment: {text}")
            else:
                lines.append(text)
    return "\n".join(lines)


def owner_text(path: str, max_chars: int) -> str:
    """Read an office file's text as its owner, for the indexer."""
    if os.geteuid() != 0 or not installed():
        return ""
    try:
        st = os.stat(path)
    except OSError:
        return ""
    uid = st.st_uid
    if uid < 1000 or uid == 65534 or st.st_size > 50 * 1024 * 1024:
        return ""
    real = os.path.realpath(path)
    grants = None if in_home(uid, real) else [os.path.dirname(real)]
    parts: list[str] = []
    size = 0
    offset: int | None = 0
    for _ in range(8):
        if offset is None or size >= max_chars:
            break
        try:
            result = run(uid, "inspect_document",
                         {"path": real, "offset": offset, "limit": 500, "max_chars": 100000},
                         granted_roots=grants, timeout=150)
        except OfficeError:
            break
        text = inspect_text(result)
        parts.append(text)
        size += len(text)
        nxt = result.get("next_offset")
        offset = nxt if isinstance(nxt, int) and nxt > offset else None
    return " ".join(" ".join(parts).split())[:max_chars]
