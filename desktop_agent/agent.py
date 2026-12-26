#!/usr/bin/env python3
"""MarvinOS desktop agent: open indexed files via xdg-open on the host."""

from __future__ import annotations

import argparse
import grp
import hmac
import json
import os
import pwd
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def _load_local_api_token() -> str:
    env = (os.environ.get("MARVINOS_LOCAL_API_TOKEN") or "").strip()
    if env:
        return env
    for path in (
        os.environ.get("MARVINOS_LOCAL_API_TOKEN_FILE") or "",
        "/etc/marvinos/local-api.token",
        "/opt/MarvinOS_Data/indexer/config/local-api.token",
    ):
        path = (path or "").strip()
        if not path:
            continue
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return ""


_LOCAL_API_TOKEN = _load_local_api_token()
_PUBLIC_PATHS = {"/health", "/"}


def load_allowed_roots(extra: list[str] | None = None) -> list[Path]:
    roots: list[Path] = []
    host_home = os.environ.get("HOST_HOME") or os.environ.get("HOME")
    if host_home:
        roots.append(Path(host_home).expanduser().resolve())
    else:
        roots.append(Path.home().resolve())
    env_extra = os.environ.get("MARVINOS_ALLOWED_ROOTS", "")
    for part in env_extra.split(","):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser().resolve())
    for part in extra or []:
        roots.append(Path(part).expanduser().resolve())
    # de-dupe
    out: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        key = str(r)
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def is_allowed(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _read_proc_environ(pid: int) -> dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out: dict[str, str] = {}
    for part in raw.split(b"\0"):
        if not part or b"=" not in part:
            continue
        key, _, value = part.partition(b"=")
        try:
            out[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
        except Exception:
            continue
    return out


def _session_from_loginctl() -> tuple[int | None, str | None]:
    """Return (uid, username) for the active graphical seat when possible."""
    loginctl = shutil.which("loginctl")
    if not loginctl:
        return None, None
    try:
        listed = subprocess.run(
            [loginctl, "list-sessions", "--no-legend"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    best: tuple[int, str] | None = None
    for line in (listed.stdout or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        sid, uid_s, name = parts[0], parts[1], parts[2]
        if not uid_s.isdigit():
            continue
        uid = int(uid_s)
        if uid == 0:
            continue
        try:
            shown = subprocess.run(
                [
                    loginctl,
                    "show-session",
                    sid,
                    "-p",
                    "Type",
                    "-p",
                    "Active",
                    "-p",
                    "State",
                    "-p",
                    "Remote",
                ],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        props = {}
        for prop_line in (shown.stdout or "").splitlines():
            if "=" in prop_line:
                k, _, v = prop_line.partition("=")
                props[k.strip()] = v.strip()
        if props.get("Remote", "no").lower() in {"yes", "1", "true"}:
            continue
        if props.get("Active", "").lower() not in {"yes", "1", "true"}:
            continue
        stype = (props.get("Type") or "").lower()
        if stype in {"x11", "wayland", "mir"}:
            return uid, name
        if best is None and (props.get("State") or "").lower() == "active":
            best = (uid, name)
    if best:
        return best
    return None, None


def _discover_display_for_uid(uid: int) -> str | None:
    """Find the X display used by ``uid`` (live process env, else X11 socket)."""
    counts: dict[str, int] = {}
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                status = entry.joinpath("status").read_text(encoding="utf-8", errors="replace")
                uid_line = next((ln for ln in status.splitlines() if ln.startswith("Uid:")), "")
                fields = uid_line.split()
                if len(fields) < 2 or int(fields[1]) != uid:
                    continue
                env = _read_proc_environ(int(entry.name))
                display = (env.get("DISPLAY") or "").strip()
                if display.startswith(":"):
                    counts[display] = counts.get(display, 0) + 1
            except (OSError, ValueError, StopIteration):
                continue
    except OSError:
        pass
    if counts:
        # Prefer the display most processes actually use (avoids stale :0 leftovers).
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
    xdir = Path("/tmp/.X11-unix")
    if xdir.is_dir():
        # Prefer sockets the user can open; ownership may be root with mode 777.
        candidates: list[tuple[int, str]] = []
        for sock in xdir.glob("X*"):
            name = sock.name
            if not name.startswith("X") or not name[1:].isdigit():
                continue
            try:
                st = sock.stat()
            except OSError:
                continue
            score = st.st_mtime_ns
            if st.st_uid == uid:
                score += 10**18
            candidates.append((score, f":{name[1:]}"))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][1]
    return None


def resolve_desktop_session() -> dict[str, str]:
    """Pick the interactive desktop user + DISPLAY/DBUS for xdg-open.

    The agent often runs as root under systemd with stale HOST_UID=0 / DISPLAY=:0.
    Prefer the active seat user and their live session variables.
    """
    env_uid = (os.environ.get("HOST_UID") or "").strip()
    env_gid = (os.environ.get("HOST_GID") or "").strip()
    env_user = (os.environ.get("HOST_USER") or "").strip()
    env_home = (os.environ.get("HOST_HOME") or "").strip()
    # Ignore systemd/root placeholders that break GUI opens on a user session.
    if env_user in {"", "root"}:
        env_user = ""
    if env_home in {"", "/home", "/root"}:
        env_home = ""

    uid: int | None = int(env_uid) if env_uid.isdigit() and int(env_uid) > 0 else None
    username = env_user or None
    if uid is None:
        discovered_uid, discovered_user = _session_from_loginctl()
        if discovered_uid is not None:
            uid = discovered_uid
            username = username or discovered_user
    if uid is None:
        # Last resort: first /run/user/<uid> that is not root and has a bus.
        for path in sorted(Path("/run/user").glob("*")):
            if not path.name.isdigit():
                continue
            candidate = int(path.name)
            if candidate <= 0:
                continue
            if (path / "bus").exists():
                uid = candidate
                break
    if uid is None:
        uid = os.getuid()

    try:
        pw = pwd.getpwuid(uid)
        username = username or pw.pw_name
        gid = int(env_gid) if env_gid.isdigit() and int(env_gid) > 0 else int(pw.pw_gid)
        home = env_home if env_home and env_home not in {"/home", "/root"} else pw.pw_dir
    except KeyError:
        gid = int(env_gid) if env_gid.isdigit() and int(env_gid) > 0 else uid
        username = username or str(uid)
        home = env_home if env_home and env_home not in {"/home", "/root"} else (
            f"/home/{username}" if username else "/tmp"
        )

    xdg_runtime = f"/run/user/{uid}"
    if not Path(xdg_runtime).is_dir():
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or xdg_runtime
    dbus = f"unix:path={xdg_runtime}/bus"
    if not Path(f"{xdg_runtime}/bus").exists():
        dbus = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or dbus

    display = _discover_display_for_uid(uid)
    if not display:
        # Ignore root/systemd defaults like :0 when the real session is elsewhere.
        candidate = (os.environ.get("DISPLAY") or "").strip()
        if candidate.startswith(":") and candidate not in {":0", ":0.0"}:
            display = candidate
        elif Path("/tmp/.X11-unix/X1").exists():
            display = ":1"
        else:
            display = candidate or ":0"

    return {
        "uid": str(uid),
        "gid": str(gid),
        "user": username or str(uid),
        "home": home,
        "display": display,
        "xdg_runtime_dir": xdg_runtime,
        "dbus": dbus,
    }


def build_open_command(resolved: str, session: dict[str, str] | None = None) -> list[str]:
    """Open via xdg-open as the interactive desktop user (correct DISPLAY/DBUS)."""
    session = session or resolve_desktop_session()
    nsenter = shutil.which("nsenter")
    uid = session["uid"]
    gid = session["gid"]
    home = session["home"]
    display = session["display"]
    xdg_runtime = session["xdg_runtime_dir"]
    dbus = session["dbus"]

    env_prefix = [
        "env",
        f"HOME={home}",
        f"USER={session['user']}",
        f"LOGNAME={session['user']}",
        f"DISPLAY={display}",
        f"XDG_RUNTIME_DIR={xdg_runtime}",
        f"DBUS_SESSION_BUS_ADDRESS={dbus}",
        "xdg-open",
        resolved,
    ]

    # When running as the same desktop user already, skip nsenter/setpriv.
    if str(os.getuid()) == uid and Path(xdg_runtime).is_dir():
        return ["xdg-open", resolved]

    if nsenter and Path("/proc/1/ns/mnt").exists():
        setpriv = shutil.which("setpriv")
        if setpriv:
            inner = [
                setpriv,
                f"--reuid={uid}",
                f"--regid={gid}",
                "--init-groups",
                "--",
                *env_prefix,
            ]
        else:
            inner = env_prefix
        return [nsenter, "--target", "1", "--mount", "--uts", "--ipc", "--", *inner]
    return env_prefix


def open_file(resolved: str) -> tuple[int, str]:
    session = resolve_desktop_session()
    env = os.environ.copy()
    env["HOME"] = session["home"]
    env["USER"] = session["user"]
    env["LOGNAME"] = session["user"]
    env["DISPLAY"] = session["display"]
    env["XDG_RUNTIME_DIR"] = session["xdg_runtime_dir"]
    env["DBUS_SESSION_BUS_ADDRESS"] = session["dbus"]
    cmd = build_open_command(resolved, session=session)
    proc = subprocess.Popen(  # noqa: S603
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=env,
    )
    try:
        _stdout, stderr = proc.communicate(timeout=5.0)
    except subprocess.TimeoutExpired:
        # Handler took over; treat as success.
        return 0, ""
    err_txt = (stderr or b"").decode("utf-8", errors="replace").strip()
    code = int(proc.returncode or 0)
    if code != 0 and err_txt:
        err_txt = f"{err_txt} (display={session['display']} uid={session['uid']})"
    return code, err_txt


def read_meminfo() -> tuple[float | None, float | None, float | None]:
    """Return (used_gib, available_gib, total_gib) from /proc/meminfo."""
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    info[parts[0][:-1]] = int(parts[1])
        total_kb = info.get("MemTotal")
        avail_kb = info.get("MemAvailable")
        if total_kb is None:
            return None, None, None
        total_gib = total_kb / (1024 * 1024)
        if avail_kb is not None:
            avail_gib = avail_kb / (1024 * 1024)
            used_gib = (total_kb - avail_kb) / (1024 * 1024)
        else:
            free_kb = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
            avail_gib = free_kb / (1024 * 1024)
            used_gib = (total_kb - free_kb) / (1024 * 1024)
        return round(used_gib, 1), round(avail_gib, 1), round(total_gib, 1)
    except OSError:
        return None, None, None


def read_cpu_model() -> str | None:
    """Return CPU model name from /proc/cpuinfo."""
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    raw = line.split(":", 1)[1].strip()
                    return _shorten_cpu_model(raw) or raw
        return None
    except OSError:
        return None


def _shorten_cpu_model(name: str) -> str:
    s = name
    for junk in (
        "(R)",
        "(TM)",
        "(C)",
        "CPU",
        "Processor",
        "  ",
    ):
        s = s.replace(junk, " " if junk == "  " else "")
    s = " ".join(s.split())
    # Drop trailing @ clock if present
    if " @" in s:
        s = s.split(" @", 1)[0].strip()
    return s[:48]


def read_cpu_times() -> tuple[int, int] | None:
    """Return (idle+iowait, total) jiffies from /proc/stat."""
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            line = fh.readline()
        if not line.startswith("cpu "):
            return None
        parts = [int(x) for x in line.split()[1:]]
        if len(parts) < 4:
            return None
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        return idle, total
    except (OSError, ValueError):
        return None


_prev_cpu: tuple[int, int] | None = None


def cpu_percent() -> float | None:
    """Approximate host CPU % using successive /proc/stat samples."""
    global _prev_cpu
    cur = read_cpu_times()
    if cur is None:
        return None
    if _prev_cpu is None:
        _prev_cpu = cur
        return None
    prev_idle, prev_total = _prev_cpu
    idle, total = cur
    _prev_cpu = cur
    d_total = total - prev_total
    d_idle = idle - prev_idle
    if d_total <= 0:
        return 0.0
    busy = max(0.0, min(100.0, 100.0 * (1.0 - (d_idle / d_total))))
    return round(busy, 1)


def read_loadavg() -> float | None:
    try:
        with open("/proc/loadavg", encoding="utf-8") as fh:
            return round(float(fh.read().split()[0]), 2)
    except (OSError, ValueError, IndexError):
        return None


def _parse_gpu_float(value: str | None) -> float | None:
    text = (value or "").strip().lower()
    if not text or text in {"n/a", "[n/a]", "na", "not supported", "unsupported"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_gpu_row(line: str, *, index: int = 0) -> dict | None:
    """Parse one nvidia-smi CSV row (all GPUs; no fixed card cap)."""
    parts = [p.strip() for p in (line or "").split(",")]
    if len(parts) < 3:
        return None
    util = _parse_gpu_float(parts[0])
    mem_used = _parse_gpu_float(parts[1])
    mem_total = _parse_gpu_float(parts[2])
    if util is None or mem_used is None or mem_total is None:
        return None
    name = parts[3] if len(parts) > 3 else None
    power = _parse_gpu_float(parts[4]) if len(parts) > 4 else None
    power_limit = _parse_gpu_float(parts[5]) if len(parts) > 5 else None
    mem_avail = max(0.0, mem_total - mem_used)
    row = {
        "index": index,
        "available": True,
        "util_percent": round(util, 1),
        "mem_used_mib": round(mem_used),
        "mem_available_mib": round(mem_avail),
        "mem_total_mib": round(mem_total),
        "name": name,
        "model": name,
    }
    if power is not None:
        row["power_watts"] = round(power, 1)
    if power_limit is not None:
        row["power_limit_watts"] = round(power_limit, 1)
    return row


def read_gpus() -> list[dict]:
    """Best-effort per-GPU util + VRAM + power via nvidia-smi (every GPU reported)."""
    smi = shutil.which("nvidia-smi")
    cmd: list[str]
    if smi:
        cmd = [smi]
    elif shutil.which("nsenter") and Path("/proc/1/ns/mnt").exists():
        cmd = ["nsenter", "--target", "1", "--mount", "--", "/usr/bin/nvidia-smi"]
    else:
        return []
    try:
        proc = subprocess.run(
            [
                *cmd,
                "--query-gpu=utilization.gpu,memory.used,memory.total,name,power.draw,power.limit",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    out: list[dict] = []
    # Consume every CSV line nvidia-smi returns (NVML can expose many GPUs).
    for idx, line in enumerate(proc.stdout.strip().splitlines()):
        row = _parse_gpu_row(line, index=idx)
        if row:
            out.append(row)
    return out


def read_gpu() -> dict:
    """Compatibility: first GPU, or available=False."""
    gpus = read_gpus()
    if not gpus:
        return {"available": False}
    return gpus[0]


def collect_load() -> dict:
    used_gib, avail_gib, total_gib = read_meminfo()
    cpu = cpu_percent()
    gpus = read_gpus()
    return {
        "cpu_model": read_cpu_model(),
        "cpu_percent": cpu,
        "load1": read_loadavg(),
        "ram_used_gib": used_gib,
        "ram_available_gib": avail_gib,
        "ram_total_gib": total_gib,
        "gpu": gpus[0] if gpus else {"available": False},
        "gpus": gpus,
    }


class Handler(BaseHTTPRequestHandler):
    allowed_roots: list[Path] = []

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        # Loopback-only service: do not advertise CORS for browser pages.
        self.end_headers()
        self.wfile.write(body)

    def _extract_token(self) -> str:
        header = (self.headers.get("X-MarvinOS-Token") or "").strip()
        if header:
            return header
        auth = (self.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        qs = parse_qs(urlparse(self.path).query)
        vals = qs.get("marvinos_token") or []
        return str(vals[0]).strip() if vals else ""

    def _require_local_token(self, path: str) -> bool:
        if path in _PUBLIC_PATHS:
            return True
        if not _LOCAL_API_TOKEN:
            self._send(
                503,
                {
                    "detail": (
                        "Local API token is not configured "
                        "(/etc/marvinos/local-api.token); re-run sudo marvinos-setup"
                    )
                },
            )
            return False
        got = self._extract_token()
        if not got or not hmac.compare_digest(got, _LOCAL_API_TOKEN):
            self._send(401, {"detail": "Local API token required (header X-MarvinOS-Token)"})
            return False
        return True

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not self._require_local_token(path):
            return
        if path in ("/health", "/"):
            session = resolve_desktop_session()
            self._send(
                200,
                {
                    "status": "ok",
                    "allowed_roots": [str(r) for r in self.allowed_roots],
                    "open_via": "nsenter" if shutil.which("nsenter") else "local-xdg-open",
                    "desktop_session": session,
                },
            )
            return
        if path in ("/load", "/metrics"):
            self._send(200, collect_load())
            return
        if path in ("/whoami", "/identity"):
            # Agent container often runs as root for nsenter; report the host login user.
            uid = os.getuid()
            env_uid = os.environ.get("HOST_UID", "").strip()
            if env_uid.isdigit():
                uid = int(env_uid)
            elif os.getuid() == 0:
                home = os.environ.get("HOST_HOME") or os.environ.get("HOME") or ""
                if home:
                    try:
                        uid = Path(home).stat().st_uid
                    except OSError:
                        pass
            try:
                pw = pwd.getpwuid(uid)
                username = pw.pw_name
                gids = {pw.pw_gid, uid}
            except KeyError:
                username = os.environ.get("HOST_USER") or str(uid)
                gids = {uid}
            env_user = (os.environ.get("HOST_USER") or "").strip()
            if env_user:
                username = env_user
            try:
                primary = pwd.getpwuid(uid).pw_gid
            except Exception:
                primary = uid
            try:
                gids.update(int(g) for g in os.getgrouplist(username, int(primary)))
            except (AttributeError, KeyError, OSError, TypeError):
                for group in grp.getgrall():
                    if username in group.gr_mem:
                        gids.add(group.gr_gid)
            if uid == os.getuid():
                gids.update(os.getgroups())
            # Private user group is common on Debian/Ubuntu even when passwd is thin in-container.
            gids.add(uid)
            self._send(
                200,
                {
                    "uid": uid,
                    "user": username,
                    "gids": sorted(gids),
                },
            )
            return
        self._send(404, {"detail": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if not self._require_local_token(path):
            return
        if path == "/launch-chat":
            self._launch_chat()
            return
        if path != "/open":
            self._send(404, {"detail": "not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send(400, {"detail": "invalid JSON"})
            return
        target = data.get("path")
        if not target or not isinstance(target, str):
            self._send(400, {"detail": "path required"})
            return
        # Reject command injection style payloads
        if any(ch in target for ch in (";", "|", "&", "`", "$", "\n", "\r")):
            self._send(400, {"detail": "invalid path"})
            return
        file_path = Path(target).expanduser()
        if not is_allowed(file_path, self.allowed_roots):
            self._send(403, {"detail": "path not under allowed roots"})
            return
        if not file_path.exists() or not (file_path.is_file() or file_path.is_dir()):
            self._send(404, {"detail": "file not found"})
            return
        try:
            resolved = str(file_path.resolve())
            code, err_txt = open_file(resolved)
            if code != 0:
                self._send(
                    500,
                    {
                        "detail": f"xdg-open failed (exit {code}): {err_txt[:500] or 'unknown error'}",
                        "path": resolved,
                    },
                )
                return
            self._send(200, {"status": "opened", "path": resolved})
        except OSError as exc:
            self._send(500, {"detail": f"xdg-open failed: {exc}"})
            return

    def _launch_chat(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send(400, {"detail": "invalid JSON"})
            return
        if not isinstance(data, dict):
            self._send(400, {"detail": "invalid JSON"})
            return
        session = resolve_desktop_session()
        if not session:
            self._send(503, {"detail": "no graphical desktop session"})
            return
        want_uid = data.get("uid")
        try:
            want_uid_i = int(want_uid)
        except (TypeError, ValueError):
            self._send(400, {"detail": "uid required"})
            return
        if int(session.get("uid") or -1) != want_uid_i:
            self._send(403, {"detail": "Chat launch is limited to the logged-in desktop user"})
            return
        args = ["marvinos-chat"]
        ask_path = str(data.get("ask_path") or "").strip()
        diagnose = str(data.get("diagnose_unit") or "").strip()
        question = str(data.get("question") or "").strip()
        for label, value in (("ask_path", ask_path), ("diagnose_unit", diagnose), ("question", question)):
            if any(ch in value for ch in ("\x00", "\n", "\r")):
                self._send(400, {"detail": f"invalid {label}"})
                return
        if ask_path:
            args.extend(["--ask-path", ask_path])
        if diagnose:
            args.extend(["--diagnose", diagnose])
        if data.get("train_voice"):
            args.append("--train-voice")
        if question:
            args.extend(["--ask", question])
        chat_bin = shutil.which("marvinos-chat") or "/usr/bin/marvinos-chat"
        args[0] = chat_bin
        try:
            _run_as_desktop(args)
        except OSError as exc:
            self._send(500, {"detail": f"marvinos-chat launch failed: {exc}"})
            return
        self._send(200, {"status": "launched", "command": "marvinos-chat"})

    def log_message(self, fmt: str, *args) -> None:
        print(f"[desktop-agent] {self.address_string()} {fmt % args}")


_SEEN_FAILED: set[str] = set()


def _failed_marvinos_units() -> list[str]:
    try:
        proc = subprocess.run(
            ["systemctl", "list-units", "--failed", "--no-legend", "--plain", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    found: list[str] = []
    for line in (proc.stdout or "").splitlines():
        name = line.split()[0] if line.split() else ""
        if name.startswith("marvinos-") or name in {"ollama.service", "qdrant.service"}:
            found.append(name)
    return found


def _run_as_desktop(args: list[str]) -> None:
    session = resolve_desktop_session()
    env_prefix = [
        "env",
        f"HOME={session['home']}",
        f"USER={session['user']}",
        f"DISPLAY={session['display']}",
        f"XDG_RUNTIME_DIR={session['xdg_runtime_dir']}",
        f"DBUS_SESSION_BUS_ADDRESS={session['dbus']}",
        *args,
    ]
    cmd = env_prefix
    if os.getuid() == 0 and shutil.which("setpriv"):
        cmd = [
            "setpriv",
            f"--reuid={session['uid']}",
            f"--regid={session['gid']}",
            "--init-groups",
            "--",
            *env_prefix,
        ]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _watch_failed_units() -> None:
    time.sleep(8)
    while True:
        try:
            current = set(_failed_marvinos_units())
            new = sorted(current - _SEEN_FAILED)
            _SEEN_FAILED.clear()
            _SEEN_FAILED.update(current)
            for unit in new:
                _notify_failed_unit(unit)
        except Exception as exc:  # noqa: BLE001
            print(f"[desktop-agent] failure watch: {exc}")
        time.sleep(20)


def _notify_failed_unit(unit: str) -> None:
    notify = shutil.which("notify-send")
    if notify:
        try:
            proc = subprocess.run(
                [
                    "setpriv",
                    f"--reuid={resolve_desktop_session()['uid']}",
                    f"--regid={resolve_desktop_session()['gid']}",
                    "--init-groups",
                    "--",
                    "env",
                    f"DISPLAY={resolve_desktop_session()['display']}",
                    f"DBUS_SESSION_BUS_ADDRESS={resolve_desktop_session()['dbus']}",
                    f"XDG_RUNTIME_DIR={resolve_desktop_session()['xdg_runtime_dir']}",
                    notify,
                    "--app-name=MarvinOS",
                    "--action=ask=Ask Chat",
                    "MarvinOS service failed",
                    f"{unit} entered the failed state.",
                ],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if "ask" in (proc.stdout or ""):
                _run_as_desktop(["marvinos-chat", "--diagnose", unit])
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    _run_as_desktop(
        [
            "notify-send",
            "--app-name=MarvinOS",
            "MarvinOS service failed",
            f"{unit} failed. Ask Chat with: marvinos-chat --diagnose {unit}",
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="MarvinOS desktop agent")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-root", action="append", default=[])
    args = parser.parse_args()
    Handler.allowed_roots = load_allowed_roots(args.allow_root)
    threading.Thread(target=_watch_failed_units, name="marvinos-failure-watch", daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(
        f"MarvinOS desktop agent listening on http://{args.host}:{args.port} "
        f"roots={Handler.allowed_roots} nsenter={bool(shutil.which('nsenter'))}"
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
