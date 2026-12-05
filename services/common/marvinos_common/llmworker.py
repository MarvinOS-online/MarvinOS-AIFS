"""LLMWorker fleet CA enrollment + deploy-pack zip builder."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PQ_TLS_ALG = os.environ.get("MARVINOS_PQ_TLS_ALG", "mldsa87").strip() or "mldsa87"

CA_DIR = Path(os.environ.get("MARVINOS_LLMWORKER_CA_DIR", "/etc/marvinos/llmworker-ca"))
CLIENT_DIR = Path(
    os.environ.get("MARVINOS_LLMWORKER_CLIENT_DIR", "/etc/marvinos/llmworker-client")
)

_DEFAULT_TREE_CANDIDATES = (
    # Prefer the git/package source next to services/ when developing.
    Path(__file__).resolve().parents[3] / "Docker Extras" / "LLMWorker",
    Path("/opt/marvinos/Docker Extras/LLMWorker"),
)

_SKIP_NAME_RE = re.compile(
    r"(^|/)(\.git|__pycache__|\.venv|data/ollama|certs/private\.key|"
    r"llmworker-ca/.*\.key|integrity-signing\.key)(/|$)|"
    r"\.marvinos\.json$"
)


def llmworker_tree() -> Path | None:
    env = (os.environ.get("MARVINOS_LLMWORKER_TREE") or "").strip()
    if env:
        p = Path(env)
        if p.is_dir():
            return p
    for cand in _DEFAULT_TREE_CANDIDATES:
        if cand.is_dir():
            return cand
    return None


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def init_ca(*, ca_dir: Path | None = None, algorithm: str | None = None) -> Path:
    """Create an ML-DSA (or configured) CA under ca_dir. Returns ca.crt path."""
    if os.geteuid() != 0:
        raise PermissionError("llmworker init-ca requires root")
    dest = ca_dir or CA_DIR
    dest.mkdir(parents=True, exist_ok=True)
    key = dest / "ca.key"
    crt = dest / "ca.crt"
    alg = (algorithm or PQ_TLS_ALG).strip()
    if key.is_file() and crt.is_file():
        return crt
    _run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-days",
            "3650",
            "-newkey",
            alg,
            "-keyout",
            str(key),
            "-out",
            str(crt),
            "-subj",
            "/O=MarvinOS/OU=LLMWorker/CN=LLMWorker Fleet CA",
        ]
    )
    os.chmod(key, 0o600)
    os.chmod(crt, 0o644)
    return crt


def export_ca(*, ca_dir: Path | None = None) -> bytes:
    crt = (ca_dir or CA_DIR) / "ca.crt"
    if not crt.is_file():
        raise FileNotFoundError(f"missing CA cert at {crt}; run llmworker init-ca first")
    return crt.read_bytes()


def issue_client(
    name: str,
    *,
    ca_dir: Path | None = None,
    client_dir: Path | None = None,
    algorithm: str | None = None,
) -> Path:
    """Issue a client cert/key for a fleet host. Returns client cert path."""
    if os.geteuid() != 0:
        raise PermissionError("llmworker issue-client requires root")
    host = (name or "").strip()
    if not host or not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        raise ValueError(f"invalid client name: {name!r}")
    cdir = ca_dir or CA_DIR
    ca_key = cdir / "ca.key"
    ca_crt = cdir / "ca.crt"
    if not ca_key.is_file() or not ca_crt.is_file():
        raise FileNotFoundError("CA missing; run sudo marvinos-peer llmworker init-ca")

    out = client_dir or CLIENT_DIR
    out.mkdir(parents=True, exist_ok=True)
    key = out / "key.pem"
    csr = out / f"{host}.csr"
    crt = out / "cert.pem"
    alg = (algorithm or PQ_TLS_ALG).strip()

    _run(
        [
            "openssl",
            "req",
            "-new",
            "-nodes",
            "-newkey",
            alg,
            "-keyout",
            str(key),
            "-out",
            str(csr),
            "-subj",
            f"/O=MarvinOS/OU=LLMWorker/CN={host}",
        ]
    )
    _run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(csr),
            "-CA",
            str(ca_crt),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(crt),
            "-days",
            "825",
        ]
    )
    # Install CA copy next to client cert for httpx.
    shutil.copy2(ca_crt, out / "ca.pem")
    try:
        csr.unlink()
    except OSError:
        pass
    os.chmod(key, 0o600)
    os.chmod(crt, 0o644)
    return crt


def client_cert_paths(client_dir: Path | None = None) -> tuple[Path, Path, Path] | None:
    """Return (cert, key, ca) if all exist."""
    d = client_dir or CLIENT_DIR
    cert, key, ca = d / "cert.pem", d / "key.pem", d / "ca.pem"
    if cert.is_file() and key.is_file() and ca.is_file():
        return cert, key, ca
    return None


def check_worker_attestation(
    base_url: str,
    *,
    timeout: float = 5.0,
    verify: Any = True,
) -> dict[str, Any]:
    """GET /fleet/attestation on an LLMWorker. Raises on insecure/unreachable."""
    import httpx

    root = (base_url or "").rstrip("/")
    if not root:
        raise ValueError("base_url required")
    # Strip trailing /api paths if callers pass full ollama URL.
    parsed = urlparse(root)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    url = f"{origin}/fleet/attestation"
    cert = None
    paths = client_cert_paths()
    if paths is not None:
        cert = (str(paths[0]), str(paths[1]))
    with httpx.Client(timeout=timeout, verify=verify, cert=cert) as client:
        resp = client.get(url)
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise RuntimeError(f"LLMWorker attestation not ok: {data!r}")
    return data


def _should_skip(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    if _SKIP_NAME_RE.search(norm):
        return True
    base = Path(norm).name.lower()
    # Never pack private keys or leaf client keys from a local certs/ tree.
    if base in {"private.key", "ca.key", "key.pem"} or base.endswith(".key"):
        return True
    if norm.startswith("certs/") and base.endswith(".pem") and "key" in base:
        return True
    return False


def build_deploy_zip(
    *,
    tree: Path | None = None,
    ca_dir: Path | None = None,
) -> bytes:
    """Build marvinos-llmworker-deploy.zip bytes (no CA/client private keys)."""
    root = tree or llmworker_tree()
    if root is None or not root.is_dir():
        raise FileNotFoundError(
            "LLMWorker tree not found under /opt/marvinos/Docker Extras/LLMWorker"
        )

    buf = io.BytesIO()
    ca_crt = (ca_dir or CA_DIR) / "ca.crt"
    inject_ca = ca_crt.is_file()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if _should_skip(rel):
                continue
            if rel.startswith("data/"):
                continue
            # Prefer fleet CA from MarvinOS host over any copy in the tree.
            if inject_ca and rel in {"certs/clients/ca.crt", "certs/clients/ca.pem"}:
                continue
            try:
                zf.write(path, arcname=f"LLMWorker/{rel}")
            except OSError:
                continue

        if inject_ca:
            # Baked into nginx image at build time (no host ./certs mount).
            zf.writestr("LLMWorker/seed/clients/ca.crt", ca_crt.read_bytes())

        if "LLMWorker/DEPLOY.md" not in zf.namelist():
            zf.writestr(
                "LLMWorker/DEPLOY.md",
                "See README.md for deploy steps.\n",
            )

    return buf.getvalue()
