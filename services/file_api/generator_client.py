"""Locate and run the local image, music, and coding generators.

The generators stay in their own trees. File API runs them as the calling
user and copies finished files into that user's home folder. No listen port
is added.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

CONFIG_PATHS = (
    "/etc/marvinos/generators.json",
    "/var/lib/marvinos/generators.json",
)
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


class GeneratorError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = int(status)
        self.detail = str(detail)


def _config() -> dict[str, Any]:
    for path in CONFIG_PATHS:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def _root(kind: str, env_name: str, defaults: tuple[str, ...]) -> Path | None:
    # An installed package wins over generators.json. That file is only a
    # development override when the package is not installed.
    candidates: list[str] = []
    env = (os.environ.get(env_name) or "").strip()
    if env:
        candidates.append(env)
    candidates.extend(defaults)
    configured = str(_config().get(kind) or "").strip()
    if configured:
        candidates.append(configured)
    seen: set[str] = set()
    for raw in candidates:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        path = Path(raw)
        if path.is_dir():
            return path
    return None


def image_root() -> Path | None:
    return _root("image", "MARVINOS_IMAGE_ROOT", ("/opt/marvinos-image",))


def music_root() -> Path | None:
    return _root("music", "MARVINOS_MUSIC_ROOT", ("/opt/marvinos-music",))


def coder_root() -> Path | None:
    return _root("coder", "MARVINOS_CODER_ROOT", ("/opt/marvinos-coder", "/usr/lib/marvinos-coder"))


def image_ready() -> tuple[bool, str]:
    root = image_root()
    if root is None:
        return False, "MarvinOS Image is not installed on this computer."
    python = root / ".venv" / "bin" / "python"
    if not python.is_file():
        return False, "MarvinOS Image is installed, but its generation environment is missing."
    return True, ""


def music_ready() -> tuple[bool, str]:
    root = music_root()
    if root is None:
        return False, "MarvinOS Music is not installed on this computer."
    python = root / ".venv-acestep" / "bin" / "python"
    if not python.is_file():
        return False, "MarvinOS Music is installed, but ACE-Step is not set up."
    return True, ""


def coder_command() -> str:
    found = shutil.which("marvinos-coder") or ""
    if found:
        return found
    for path in ("/usr/bin/marvinos-coder",):
        if Path(path).is_file():
            return path
    return ""


def code_ready(uid: int) -> tuple[bool, str, dict[str, Any]]:
    command = coder_command()
    if not command:
        return False, "MarvinOS Coder is not installed on this computer.", {}
    proc = run_as_user(uid, [command, "generate", "--check"], cwd="/", env={}, timeout=30)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "MarvinOS Coder is not ready").strip()
        return False, detail[:300], {}
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False, "MarvinOS Coder returned no readiness result", {}
    if not isinstance(payload, dict) or not payload.get("ok"):
        detail = str((payload or {}).get("detail") or "MarvinOS Coder is not ready")
        return False, detail, payload if isinstance(payload, dict) else {}
    return True, "", payload


def code_model() -> str:
    configured = str(_config().get("code_model") or os.environ.get("MARVINOS_CODE_MODEL") or "").strip()
    if configured:
        return configured
    for name in ("ornith-1.5:9b", "qwen3.8:27b"):
        if _ollama_has(name):
            return name
    return ""


def _ollama_has(name: str) -> bool:
    try:
        import urllib.request

        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=3) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return False
    return any(str(row.get("name") or "") == name for row in payload.get("models") or [] if isinstance(row, dict))


def health(uid: int) -> dict[str, Any]:
    image_ok, image_detail = image_ready()
    music_ok, music_detail = music_ready()
    code_ok, code_detail, code_info = code_ready(uid)
    model = str(code_info.get("model") or code_model())
    return {
        "ok": image_ok or music_ok or code_ok,
        "image": {"ok": image_ok, "detail": image_detail},
        "music": {"ok": music_ok, "detail": music_detail},
        "code": {
            "ok": code_ok,
            "model": model,
            "detail": code_detail,
            "coder_sessions": bool(code_info.get("coder_sessions")),
            "command": coder_command(),
        },
    }


def home_of(uid: int) -> str:
    return pwd.getpwuid(int(uid)).pw_dir


def _as_user_kwargs(uid: int) -> dict[str, Any]:
    if os.geteuid() == int(uid):
        return {}
    if os.geteuid() != 0:
        raise GeneratorError(403, "File API cannot run the generator as that user")
    pw = pwd.getpwuid(int(uid))
    return {
        "user": pw.pw_uid,
        "group": pw.pw_gid,
        "extra_groups": [g for g in os.getgrouplist(pw.pw_name, pw.pw_gid) if g],
    }


def _user_env(uid: int, extra: dict[str, str]) -> dict[str, str]:
    pw = pwd.getpwuid(int(uid))
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": pw.pw_dir,
        "USER": pw.pw_name,
        "LOGNAME": pw.pw_name,
        "LANG": os.environ.get("LANG") or "C.UTF-8",
    }
    env.update(extra)
    return env


def run_as_user(uid: int, argv: list[str], *, cwd: str, env: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
    # File API is capped near 1 GiB. A generator started as its child inherits
    # that cap and stalls. Run it as its own service, as the calling user.
    user_env = _user_env(uid, env)
    if os.geteuid() == 0 and os.geteuid() != int(uid):
        pw = pwd.getpwuid(int(uid))
        # --uid already applies that user's supplementary groups, including video.
        command = [
            "/usr/bin/systemd-run", "--pipe", "--wait", "--collect", "--quiet",
            f"--uid={pw.pw_uid}", f"--gid={pw.pw_gid}",
            f"--working-directory={cwd}",
            "--property=MemoryMax=24G",
            "--property=MemoryHigh=20G",
        ]
        for key, value in user_env.items():
            command.append(f"--setenv={key}={value}")
        command.append("--")
        command.extend(argv)
        run_cwd = "/"
        run_env = {"PATH": "/usr/bin:/bin"}
        identity: dict[str, Any] = {}
    else:
        command = argv
        run_cwd = cwd
        run_env = user_env
        identity = _as_user_kwargs(uid)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.run(
                command,
                cwd=run_cwd,
                env=run_env,
                timeout=timeout,
                stdout=out,
                stderr=err,
                check=False,
                **identity,
            )
        except subprocess.TimeoutExpired as exc:
            raise GeneratorError(504, "The generator did not finish in time") from exc
        except PermissionError as exc:
            raise GeneratorError(403, "File API cannot run the generator as that user") from exc
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            out.read().decode("utf-8", "replace"),
            err.read().decode("utf-8", "replace"),
        )


def safe_stem(text: str, fallback: str) -> str:
    stem = _SAFE_NAME.sub("-", (text or "").strip()).strip("-._")
    return (stem or fallback)[:60]


def _copy_as_user(uid: int, src: str, dest_dir: str, name: str) -> str:
    dest = str(Path(dest_dir) / name)
    code = (
        "import os,shutil,sys\n"
        "src,folder,name=sys.argv[1:4]\n"
        "os.makedirs(folder, exist_ok=True)\n"
        "stem,ext=os.path.splitext(name)\n"
        "n=1\n"
        "while True:\n"
        "    out=os.path.join(folder, name if n==1 else f'{stem}-{n}{ext}')\n"
        "    if not os.path.exists(out):\n"
        "        break\n"
        "    n+=1\n"
        "shutil.copy2(src, out)\n"
        "print(out)\n"
    )
    proc = run_as_user(
        uid,
        ["/usr/bin/python3", "-I", "-c", code, src, dest_dir, name],
        cwd="/",
        env={},
        timeout=30,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GeneratorError(502, (proc.stderr or "Could not save the generated file").strip()[:300])
    return proc.stdout.strip().splitlines()[-1]


def generate_image(uid: int, prompt: str, *, seed: int = 0) -> dict[str, Any]:
    ok, detail = image_ready()
    if not ok:
        raise GeneratorError(503, detail)
    root = image_root()
    assert root is not None
    python = str(root / ".venv" / "bin" / "python")
    proc = run_as_user(
        uid,
        [
            python, "-m", "marvinos_image", "generate",
            "--prompt", prompt,
            "--gen-width", "512", "--gen-height", "512",
            "--out-width", "1024", "--out-height", "1024",
            "--seed", str(int(seed)),
        ],
        cwd=str(root),
        env={"PYTHONPATH": str(root / "src"), "MARVINOS_IMAGE_OFFLOAD": "1"},
        timeout=600,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"Image generation failed ({proc.returncode})").strip()
        raise GeneratorError(502, detail[:400])
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GeneratorError(502, "Image generation returned no result") from exc
    src = str(result.get("output_path") or "")
    if not src or not Path(src).is_file():
        raise GeneratorError(502, "Image generation wrote no file")
    saved = _copy_as_user(uid, src, str(Path(home_of(uid)) / "Pictures" / "MarvinOS"), Path(src).name)
    return {"path": saved, "name": Path(saved).name, "kind": "image", "prompt": prompt, "preview": saved}


def generate_music(uid: int, caption: str, *, lyrics: str = "", duration: float = 15) -> dict[str, Any]:
    ok, detail = music_ready()
    if not ok:
        raise GeneratorError(503, detail)
    root = music_root()
    assert root is not None
    seconds = max(5.0, min(float(duration or 15), 60.0))
    proc = run_as_user(
        uid,
        [
            "/usr/bin/python3", "-m", "marvinos_music", "generate",
            "--backend", "ace-step-1.5",
            "--caption", caption,
            "--lyrics", lyrics,
            "--duration", str(seconds),
            "--json",
        ],
        cwd=str(root),
        env={"PYTHONPATH": str(root / "src"), "MARVINOS_MUSIC_ROOT": str(root)},
        timeout=600,
    )
    if proc.returncode != 0:
        raise GeneratorError(502, (proc.stderr or proc.stdout or "Music generation failed").strip()[:400])
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GeneratorError(502, "Music generation returned no result") from exc
    src = str(result.get("path") or "")
    if not src or not Path(src).is_file():
        raise GeneratorError(502, "Music generation wrote no file")
    saved = _copy_as_user(uid, src, str(Path(home_of(uid)) / "Music" / "MarvinOS"), Path(src).name)
    return {"path": saved, "name": Path(saved).name, "kind": "music", "caption": caption, "duration": seconds}


def generate_code(uid: int, prompt: str) -> dict[str, Any]:
    ok, detail, _info = code_ready(uid)
    if not ok:
        raise GeneratorError(503, detail)
    command = coder_command()
    out_dir = str(Path(home_of(uid)) / "Documents" / "MarvinOS")
    proc = run_as_user(
        uid,
        [command, "generate", "--prompt", prompt, "--out-dir", out_dir],
        cwd="/",
        env={},
        timeout=300,
    )
    if proc.returncode != 0:
        raise GeneratorError(502, (proc.stderr or proc.stdout or "Code generation failed").strip()[:400])
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GeneratorError(502, "Code generation returned no result") from exc
    path = str(result.get("path") or "")
    if not path or not Path(path).is_file():
        raise GeneratorError(502, "Code generation wrote no file")
    source = ""
    try:
        source = read_user_file(uid, path, limit=200_000).decode("utf-8", "replace")
    except GeneratorError:
        source = ""
    return {
        "path": path,
        "name": Path(path).name,
        "kind": "code",
        "prompt": prompt,
        "source": source,
        "model": str(result.get("model") or ""),
        "via": str(result.get("via") or ""),
    }


def write_code(uid: int, filename: str, source: str) -> dict[str, Any]:
    name = safe_stem(Path(filename).stem, "generated") + (Path(filename).suffix or ".txt")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name):
        name = "generated.txt"
    folder = str(Path(home_of(uid)) / "Documents" / "MarvinOS")
    code = (
        "import os,sys\n"
        "folder,name,text=sys.argv[1],sys.argv[2],sys.argv[3]\n"
        "os.makedirs(folder, exist_ok=True)\n"
        "stem,ext=os.path.splitext(name)\n"
        "n=1\n"
        "while True:\n"
        "    out=os.path.join(folder, name if n==1 else f'{stem}-{n}{ext}')\n"
        "    if not os.path.exists(out):\n"
        "        break\n"
        "    n+=1\n"
        "with open(out,'w',encoding='utf-8') as fh:\n"
        "    fh.write(text)\n"
        "print(out)\n"
    )
    proc = run_as_user(
        uid,
        ["/usr/bin/python3", "-I", "-c", code, folder, name, source],
        cwd="/",
        env={},
        timeout=20,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GeneratorError(502, (proc.stderr or "Could not save the generated code").strip()[:300])
    saved = proc.stdout.strip().splitlines()[-1]
    return {"path": saved, "name": Path(saved).name, "kind": "code"}


def read_user_file(uid: int, path: str, limit: int = 64 * 1024 * 1024) -> bytes:
    real = os.path.realpath(path)
    home = os.path.realpath(home_of(uid))
    if not real.startswith(home + os.sep):
        raise GeneratorError(404, "Generated file not found")
    code = (
        "import os,stat,sys\n"
        "fd=os.open(sys.argv[1], os.O_RDONLY|os.O_NOFOLLOW)\n"
        "st=os.fstat(fd)\n"
        "if not stat.S_ISREG(st.st_mode) or st.st_size>int(sys.argv[2]):\n"
        "    raise SystemExit(3)\n"
        "with os.fdopen(fd,'rb') as fh:\n"
        "    sys.stdout.buffer.write(fh.read(int(sys.argv[2])))\n"
    )
    proc = subprocess.run(
        ["/usr/bin/python3", "-I", "-c", code, real, str(limit)],
        capture_output=True,
        timeout=30,
        check=False,
        cwd="/",
        env={"PATH": "/usr/bin:/bin"},
        **_as_user_kwargs(uid),
    )
    if proc.returncode != 0:
        raise GeneratorError(404, "Generated file not found")
    return proc.stdout


def which_coder() -> str:
    return shutil.which("marvinos-coder") or ""
