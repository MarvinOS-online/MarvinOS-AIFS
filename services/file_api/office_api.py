"""File API facades for the MarvinOS Office service."""

from __future__ import annotations

import mimetypes
import os
import pwd
import re
import subprocess
from typing import Any
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse, Response

from marvinos_common import office_client
from marvinos_common.access import get_current_principal

_JOB_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RUN_FIELDS = {"action", "params", "wait_seconds"}
_FILE_TYPES = {"odt", "docx", "ods", "xlsx", "odp", "pptx", "pdf", "png"}
_MAX_FILE = 64 * 1024 * 1024
_READER = (
    "import os,stat,sys\n"
    "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\n"
    "st=os.fstat(fd)\n"
    "if not stat.S_ISREG(st.st_mode) or st.st_size>int(sys.argv[2]): sys.exit(3)\n"
    "with os.fdopen(fd,'rb') as f: sys.stdout.buffer.write(f.read(int(sys.argv[2])))\n"
)


def _uid() -> int:
    principal = get_current_principal()
    if principal is None:
        raise HTTPException(
            status_code=401,
            detail="OS user identity required (Unix-socket SO_PEERCRED, or PAM headers via the Web Console)",
        )
    return int(principal.uid)


def _forward(method: str, path: str, **kwargs: Any) -> JSONResponse:
    try:
        status, data = office_client.request(method, path, **kwargs)
    except office_client.OfficeError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return JSONResponse(data, status_code=status)


def _job(job_id: str) -> str:
    if not _JOB_RE.match(job_id or ""):
        raise HTTPException(status_code=404, detail="Office job not found")
    return job_id


_DROP = (
    "import ctypes,os\n"
    "if os.geteuid()==0: raise SystemExit(4)\n"
    "_l=ctypes.CDLL(None,use_errno=True)\n"
    "if _l.prctl(47,4,0,0,0)!=0: raise SystemExit(4)\n"
    "_h=(ctypes.c_uint32*2)(0x20080522,0); _d=(ctypes.c_uint32*6)()\n"
    "if _l.capset(_h,_d)!=0: raise SystemExit(4)\n"
)


def _as_user(uid: int, code: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    pw = pwd.getpwuid(uid)
    identity: dict[str, Any] = {}
    if os.geteuid() == 0:
        identity = {"user": pw.pw_uid, "group": pw.pw_gid,
                    "extra_groups": [g for g in os.getgrouplist(pw.pw_name, pw.pw_gid) if g]}
    elif os.geteuid() != uid:
        raise PermissionError(uid)
    return subprocess.run(
        ["/usr/bin/python3", "-I", "-c", _DROP + code, *args],
        capture_output=True, timeout=30, check=False, cwd="/", env={"PATH": "/usr/bin:/bin"}, **identity,
    )


def read_as_user(uid: int, path: str) -> bytes:
    """Read a file with the user's own permissions."""
    proc = _as_user(uid, _READER, path, str(_MAX_FILE))
    if proc.returncode != 0:
        raise FileNotFoundError(path)
    return proc.stdout


STAGING = ".cache/marvinos-office/staging"
_KEEP = (
    "import os,sys\n"
    "src,dst=sys.argv[1],sys.argv[2]\n"
    "os.makedirs(dst,exist_ok=True)\n"
    "stem,ext=os.path.splitext(os.path.basename(src))\n"
    "n=1\n"
    "while True:\n"
    "    out=os.path.join(dst,stem+('' if n==1 else f'-{n}')+ext)\n"
    "    try:\n"
    "        os.link(src,out); break\n"
    "    except FileExistsError: n+=1\n"
    "os.unlink(src)\n"
    "print(out)\n"
)


def staging_dir(uid: int) -> str:
    return os.path.join(office_client.home_of(uid), STAGING)


def discard_staged(uid: int, path: str) -> None:
    if os.path.dirname(os.path.realpath(path)) != staging_dir(uid):
        return
    try:
        _as_user(uid, "import os,sys; os.unlink(sys.argv[1])", path)
    except (OSError, KeyError, subprocess.TimeoutExpired):
        pass


def keep_staged(uid: int, path: str) -> str:
    """Move a staged intermediate file into the user's output folder."""
    if os.path.dirname(os.path.realpath(path)) != staging_dir(uid):
        return path
    folder = os.path.join(office_client.home_of(uid), "Documents", "MarvinOS")
    try:
        proc = _as_user(uid, _KEEP, path, folder)
    except (OSError, KeyError, subprocess.TimeoutExpired):
        return path
    out = proc.stdout.decode("utf-8", "replace").strip()
    return out if proc.returncode == 0 and out else path


def register_office_routes(app: FastAPI) -> None:
    @app.get("/office/health")
    def office_health() -> JSONResponse:
        _uid()
        return _forward("GET", "/office/health", timeout=20.0)

    @app.get("/office/actions")
    def office_actions() -> JSONResponse:
        _uid()
        return _forward("GET", "/office/actions", timeout=20.0)

    @app.post("/office/run")
    def office_run(body: Any = Body(default=None)) -> JSONResponse:
        uid = _uid()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="request body must be a JSON object")
        # The caller's identity and any folder grants come from File API only.
        payload = {k: v for k, v in body.items() if k not in {"uid", "granted_roots"}}
        extra = set(payload) - _RUN_FIELDS
        if extra:
            raise HTTPException(status_code=400, detail=f"unknown field(s): {', '.join(sorted(extra))}")
        payload["uid"] = uid
        wait = payload.get("wait_seconds", office_client.DEFAULT_WAIT)
        if isinstance(wait, bool) or not isinstance(wait, (int, float)):
            wait = office_client.DEFAULT_WAIT
        wait = min(max(float(wait), 0.0), office_client.MAX_WAIT)
        return _forward("POST", "/office/run", body=payload, timeout=wait + 30.0)

    @app.get("/office/jobs/{job_id}")
    def office_job(job_id: str) -> JSONResponse:
        uid = _uid()
        return _forward("GET", f"/office/jobs/{_job(job_id)}", params={"uid": uid})

    @app.post("/office/jobs/{job_id}/cancel")
    def office_cancel(job_id: str) -> JSONResponse:
        uid = _uid()
        return _forward("POST", f"/office/jobs/{_job(job_id)}/cancel", body={"uid": uid})

    @app.get("/office/file")
    def office_file(path: str = Query(..., min_length=1, max_length=4096)) -> Response:
        """Download an office file or preview from the caller's home folder."""
        uid = _uid()
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        if uid < 1000 or ext not in _FILE_TYPES or not path.startswith("/") or "\x00" in path:
            raise HTTPException(status_code=404, detail="Office file not found")
        real = os.path.realpath(path)
        if not office_client.in_home(uid, real) or not real.lower().endswith("." + ext):
            raise HTTPException(status_code=404, detail="Office file not found")
        try:
            data = read_as_user(uid, real)
        except (OSError, KeyError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(status_code=404, detail="Office file not found") from exc
        name = os.path.basename(real)
        kind = "inline" if ext in {"png", "pdf"} else "attachment"
        return Response(
            data,
            media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            headers={"Content-Disposition": f"{kind}; filename*=UTF-8''{quote(name)}",
                     "X-Content-Type-Options": "nosniff"},
        )
