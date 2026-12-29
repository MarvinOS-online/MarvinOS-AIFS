"""Query the Ollama model library and run Magnitude for DeepThink models."""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

CACHE_PATH = Path("/var/lib/marvinos/model-library-cache.json")
CACHE_TTL_SEC = 6 * 60 * 60
RUNTIME_RESERVE_BYTES = 2 * 1024 ** 3
OLLAMA_LIBRARY_URL = "https://ollama.com/library"
USER_AGENT = "MarvinOS-model-library"
FETCH_WORKERS = 16
MAGNITUDE_UNIT = "marvinos-magnitude"
MAGNITUDE_HOME = Path(os.environ.get("MARVINOS_MAGNITUDE_HOME") or "/var/lib/marvinos/magnitude")
MAGNITUDE_USER = "marvinos"

_SIZE_CHIP_RE = re.compile(
    r'(?:bg-\[#ddf4ff\]|text-blue-600)[^>]*>\s*([^<]+?)\s*</span>',
    re.I,
)
_FAMILY_HREF_RE = re.compile(r'href="/library/([^"/]+)"')
_TAG_SIZE_RE = re.compile(
    r"•\s*(\d+(?:\.\d+)?)\s*(GB|MB)\s*•",
    re.I,
)
_PARAM_RE = re.compile(r"^(\d+(?:\.\d+)?)([bm])$", re.I)
_MOE_RE = re.compile(r"^(\d+)x(\d+(?:\.\d+)?)b$", re.I)
_EFFECTIVE_RE = re.compile(r"^e(\d+(?:\.\d+)?)b$", re.I)


def conventional_vram_bytes() -> int:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.total",
                "--format=csv,noheader,nounits",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    total_mib = 0
    for line in (proc.stdout or "").splitlines():
        try:
            total_mib += int(float(line.strip()))
        except ValueError:
            continue
    return max(0, total_mib) * 1024 * 1024


def needs_deepthink(size_bytes: int, vram_bytes: int | None = None) -> bool:
    size = int(size_bytes or 0)
    if size <= 0:
        return False
    capacity = conventional_vram_bytes() if vram_bytes is None else int(vram_bytes)
    if capacity <= 0:
        return True
    return size + RUNTIME_RESERVE_BYTES > capacity


def parse_download_bytes(label: str) -> int:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(GB|MB)\s*", str(label or ""), re.I)
    if not match:
        return 0
    value = float(match.group(1))
    unit = match.group(2).upper()
    if unit == "GB":
        return int(value * 1_000_000_000)
    return int(value * 1_000_000)


def estimate_bytes_from_chip(chip: str) -> int:
    text = str(chip or "").strip().lower()
    billions = 0.0
    match = _PARAM_RE.fullmatch(text)
    if match:
        amount = float(match.group(1))
        billions = amount / 1000.0 if match.group(2).lower() == "m" else amount
    else:
        match = _EFFECTIVE_RE.fullmatch(text)
        if match:
            billions = float(match.group(1))
        else:
            match = _MOE_RE.fullmatch(text)
            if match:
                billions = int(match.group(1)) * float(match.group(2))
    if billions <= 0:
        return 0
    return int(billions * 0.65 * 1_000_000_000)


def parse_ollama_library(html: str) -> list[dict[str, Any]]:
    families: list[dict[str, Any]] = []
    seen: set[str] = set()
    parts = _FAMILY_HREF_RE.split(html or "")
    # split keeps family names at odd indexes when the pattern has a group
    index = 1
    while index < len(parts):
        name = parts[index].strip()
        body = parts[index + 1] if index + 1 < len(parts) else ""
        index += 2
        if not name or name in seen:
            continue
        seen.add(name)
        chips = []
        for chip in _SIZE_CHIP_RE.findall(body):
            label = chip.strip().lower()
            if label and label not in chips and label != "cloud":
                chips.append(label)
        families.append({"family": name, "chips": chips})
    return families


def parse_ollama_tags(family: str, html: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    prefix = f"{family}:"
    text = html or ""
    start = 0
    while True:
        pos = text.find(prefix, start)
        if pos < 0:
            break
        end = pos + len(prefix)
        while end < len(text) and text[end] not in "<\"' \n\t":
            end += 1
        tag = text[pos:end].strip()
        start = end
        short = tag[len(prefix) :]
        if not short or "cloud" in short.lower():
            continue
        window = text[end : end + 700]
        size_match = _TAG_SIZE_RE.search(window)
        size_label = ""
        size_bytes = 0
        if size_match:
            size_label = f"{size_match.group(1)}{size_match.group(2).upper()}"
            size_bytes = parse_download_bytes(size_label)
        current = found.get(tag)
        if current is None or (size_bytes and not current.get("size")):
            found[tag] = {
                "name": tag,
                "size": size_bytes,
                "size_label": size_label,
            }
    return found


def _http_get(url: str, *, timeout: float = 20.0) -> str:
    with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        resp = client.get(url)
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} for {url}")
    return resp.text


def _ollama_rows_for_family(family: dict[str, Any], tags_html: str) -> list[dict[str, Any]]:
    name = str(family.get("family") or "")
    tags = parse_ollama_tags(name, tags_html)
    chips = [str(chip) for chip in (family.get("chips") or [])]
    wanted: list[str] = []
    if chips:
        wanted = [f"{name}:{chip}" for chip in chips]
    elif f"{name}:latest" in tags:
        wanted = [f"{name}:latest"]
    else:
        wanted = [
            tag
            for tag, row in tags.items()
            if row.get("size") and tag.count(":") == 1 and "-" not in tag.split(":", 1)[-1]
        ][:1]
    rows = []
    for pull in wanted:
        info = tags.get(pull) or {}
        chip = pull.split(":", 1)[-1]
        size_bytes = int(info.get("size") or 0) or estimate_bytes_from_chip(chip)
        size_label = str(info.get("size_label") or "")
        if not size_label and size_bytes:
            if size_bytes >= 1_000_000_000:
                size_label = f"{size_bytes / 1_000_000_000:.1f}GB"
            else:
                size_label = f"{size_bytes / 1_000_000:.0f}MB"
        if not size_bytes and "cloud" in pull:
            continue
        if not size_bytes and not chips:
            continue
        rows.append(
            {
                "name": pull,
                "title": pull,
                "size": size_bytes,
                "size_label": size_label,
                "engine": "ollama",
            }
        )
    return rows


def _fetch_ollama_library() -> list[dict[str, Any]]:
    library_html = _http_get(OLLAMA_LIBRARY_URL, timeout=30.0)
    families = parse_ollama_library(library_html)
    pages: dict[str, str] = {}

    def load(family_name: str) -> tuple[str, str]:
        return family_name, _http_get(f"{OLLAMA_LIBRARY_URL}/{family_name}/tags", timeout=20.0)

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        futures = [pool.submit(load, row["family"]) for row in families]
        for future in as_completed(futures):
            try:
                family_name, html = future.result()
            except Exception:
                continue
            pages[family_name] = html
    rows: list[dict[str, Any]] = []
    for family in families:
        rows.extend(_ollama_rows_for_family(family, pages.get(family["family"], "")))
    return rows


def _read_cache() -> dict[str, Any] | None:
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    fetched = float(data.get("fetched_at") or 0)
    if fetched <= 0 or (time.time() - fetched) > CACHE_TTL_SEC:
        return None
    models = data.get("models")
    if not isinstance(models, list) or not models:
        return None
    return data


def _write_cache(models: list[dict[str, Any]]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps({"fetched_at": time.time(), "models": models}, indent=2),
            encoding="utf-8",
        )
    except OSError:
        return


def library_models(*, refresh: bool = False) -> list[dict[str, Any]]:
    if not refresh:
        cached = _read_cache()
        if cached is not None:
            return [row for row in cached["models"] if isinstance(row, dict) and row.get("engine", "ollama") == "ollama"]
    by_name = {str(row["name"]): row for row in _fetch_ollama_library() if row.get("name")}
    models = sorted(by_name.values(), key=lambda row: str(row.get("name") or "").lower())
    if models:
        _write_cache(models)
    return models


def fits_gpu(size_bytes: int, vram_bytes: int) -> bool:
    """True when a standard Ollama model can run on this GPU, or either size is unknown."""
    return not (size_bytes > 0 and vram_bytes > 0 and needs_deepthink(size_bytes, vram_bytes))


def annotate_library(
    models: list[dict[str, Any]],
    *,
    installed_ollama: set[str],
    vram_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Standard Ollama models that fit on the GPU."""
    capacity = conventional_vram_bytes() if vram_bytes is None else int(vram_bytes)
    annotated = []
    for row in models:
        name = str(row.get("name") or "")
        size = int(row.get("size") or 0)
        if str(row.get("engine") or "ollama") != "ollama" or not fits_gpu(size, capacity):
            continue
        installed = name in installed_ollama
        if not installed and name.endswith(":latest"):
            installed = name.split(":", 1)[0] in installed_ollama
        annotated.append({
            "name": name,
            "title": str(row.get("title") or name),
            "size": size,
            "size_label": str(row.get("size_label") or ""),
            "engine": "ollama",
            "installed": installed,
        })
    return annotated


def find_magnitude(prefer_uid: int | None = None) -> tuple[Path, str, Path] | None:
    managed = MAGNITUDE_HOME / ".magnitude" / "bin" / "magnitude"
    if managed.is_file() and os.access(managed, os.X_OK):
        return managed.resolve(), MAGNITUDE_USER, MAGNITUDE_HOME
    candidates: list[Path] = []
    if prefer_uid is not None:
        try:
            candidates.append(Path(pwd.getpwuid(int(prefer_uid)).pw_dir) / ".magnitude" / "bin" / "magnitude")
        except (KeyError, ValueError):
            pass
    which = shutil.which("magnitude")
    if which:
        candidates.append(Path(which))
    home_root = Path("/home")
    if home_root.is_dir():
        candidates.extend(sorted(home_root.glob("*/.magnitude/bin/magnitude")))
    candidates.append(Path("/root/.magnitude/bin/magnitude"))
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen or not path.is_file() or not os.access(path, os.X_OK):
            continue
        seen.add(key)
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        owner_home = resolved.parent.parent.parent
        username = owner_home.name if owner_home.parent == Path("/home") else "root"
        if username == "root" and Path("/root/.magnitude/bin/magnitude").resolve() != resolved:
            try:
                username = pwd.getpwuid(resolved.stat().st_uid).pw_name
                owner_home = Path(pwd.getpwnam(username).pw_dir)
            except KeyError:
                username = "root"
                owner_home = Path("/root")
        return resolved, username, owner_home
    return None


def _magnitude_env(username: str, home: Path) -> dict[str, str]:
    # File API runs as root with stack secrets in its environment.
    env = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "TZ", "http_proxy", "https_proxy", "no_proxy",
                    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
        if key in os.environ
    }
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["HOME"] = str(home)
    env["USER"] = username
    env["LOGNAME"] = username
    env["PATH"] = f"{home / '.magnitude' / 'bin'}:{env.get('PATH', '')}"
    runtime = Path(f"/run/user/{pwd.getpwnam(username).pw_uid}")
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
        if (runtime / "bus").exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime / 'bus'}"
    return env


def _systemd_run(username: str, home: Path, args: list[str], *extra: str) -> list[str]:
    """Run Magnitude in its own unit; File API's unit caps memory at 1G."""
    pw = pwd.getpwnam(username)
    cmd = [
        "systemd-run", "--quiet", "--collect",
        f"--uid={pw.pw_uid}", f"--gid={pw.pw_gid}",
        f"--working-directory={home}",
        *extra,
    ]
    cmd += [f"--setenv={key}={value}" for key, value in _magnitude_env(username, home).items()]
    return [*cmd, "--", *args]


def _use_systemd_run() -> bool:
    return os.geteuid() == 0 and Path("/run/systemd/system").is_dir() and bool(shutil.which("systemd-run"))


def _identity(username: str) -> dict[str, Any]:
    pw = pwd.getpwnam(username)
    if os.geteuid() != 0:
        return {}
    return {
        "user": pw.pw_uid,
        "group": pw.pw_gid,
        "extra_groups": os.getgrouplist(username, pw.pw_gid),
    }


def _run_as(username: str, home: Path, args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    if _use_systemd_run():
        cmd = _systemd_run(
            username, home, args, "--wait", "--pipe", f"--property=RuntimeMaxSec={int(timeout) + 5}"
        )
        return subprocess.run(
            cmd, check=False, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
        )
    return subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(home),
        stdin=subprocess.DEVNULL,
        env=_magnitude_env(username, home),
        **_identity(username),
    )


def magnitude_healthy() -> bool:
    for url in (
        "http://127.0.0.1:10100/health",
        "http://127.0.0.1:10100/inference/v1/models",
    ):
        try:
            with httpx.Client(timeout=2.0) as client:
                resp = client.get(url)
            if resp.status_code < 500:
                return True
        except Exception:
            continue
    return False


def ensure_magnitude_serve(found: tuple[Path, str, Path] | None = None) -> tuple[Path, str, Path]:
    found = found or find_magnitude()
    if found is None:
        raise RuntimeError("Magnitude is not installed on this machine")
    binary, username, home = found
    if magnitude_healthy():
        return found
    if _use_systemd_run():
        proc = subprocess.run(
            _systemd_run(username, home, [str(binary), "serve"], f"--unit={MAGNITUDE_UNIT}"),
            check=False, capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0 and "already" not in (proc.stderr or ""):
            raise RuntimeError((proc.stderr or "Magnitude did not start").strip()[:240])
    else:
        log_path = Path("/var/lib/marvinos/magnitude-serve.log")
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_file = open(log_path, "ab")
        except OSError:
            log_file = subprocess.DEVNULL
        subprocess.Popen(
            [str(binary), "serve"],
            cwd=str(home),
            stdin=subprocess.DEVNULL,
            env=_magnitude_env(username, home),
            **_identity(username),
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
        )
    deadline = time.time() + 45
    while time.time() < deadline:
        if magnitude_healthy():
            return found
        time.sleep(0.5)
    raise RuntimeError("Magnitude did not start")
