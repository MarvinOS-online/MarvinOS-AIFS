"""Gather a redacted host-diagnosis bundle for Chat and ``marvinos diagnose``."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(authorization:\s*bearer\s+)\S+"),
    re.compile(r"(?i)(x-marvinos-token:\s*)\S+"),
    re.compile(r"(?i)((?:api[_-]?token|peer[_-]?token|invite[_-]?code|pairing[_-]?code)\s*[=:]\s*)\S+"),
    re.compile(r"(?i)(luks(?:\s+passphrase)?\s*[=:]\s*)\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"(?i)(passphrase\s*[=:]\s*)\S+"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
    re.compile(r"\b(?:invite|fleet)[-_ ]?[A-Za-z0-9]{8,}\b", re.I),
)

REDACTED = "[redacted]"

MARVINOS_UNITS = (
    "marvinos-file-api.service",
    "marvinos-web.service",
    "marvinos-ranker.service",
    "marvinos-context-builder.service",
    "marvinos-tts.service",
    "marvinos-indexer.service",
    "marvinos-rag-indexer.service",
    "marvinos-vision-indexer.service",
    "marvinos-desktop-agent.service",
    "marvinos-peer-gateway.service",
    "marvinos-fleet-sync.service",
    "marvinos-whisper.service",
    "marvinos-qdrant.service",
    "marvinos-snapshot.service",
    "ollama.service",
)


def redact_text(text: str) -> str:
    """Remove tokens, keys, invite codes, and passphrase material from text."""
    out = text or ""
    for pattern in SECRET_PATTERNS:
        if pattern.groups:
            out = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + REDACTED, out)
        else:
            out = pattern.sub(REDACTED, out)
    return out


def _run(args: list[str], *, timeout: float = 8.0) -> str:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{args[0]} failed: {exc}"
    blob = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return blob.strip()


def failed_units() -> list[str]:
    raw = _run(["systemctl", "list-units", "--failed", "--no-legend", "--plain", "--no-pager"])
    found: list[str] = []
    for line in raw.splitlines():
        name = line.split()[0] if line.split() else ""
        if name in MARVINOS_UNITS or name.startswith("marvinos-"):
            found.append(name)
    return found


def _unit_state(unit: str) -> dict[str, str]:
    failed = _run(["systemctl", "is-failed", unit])
    active = _run(["systemctl", "is-active", unit])
    return {"unit": unit, "is_failed": failed.splitlines()[0] if failed else "", "is_active": active.splitlines()[0] if active else ""}


def _journal(unit: str) -> str:
    return _run(
        ["journalctl", "-u", unit, "-n", "80", "--no-pager", "-o", "short-iso"],
        timeout=12.0,
    )


def _health_script() -> str:
    candidates = (
        Path("/opt/marvinos/native/bin/health-native.sh"),
        Path(__file__).resolve().parents[3] / "native" / "bin" / "health-native.sh",
    )
    for path in candidates:
        if path.is_file():
            return _run(["bash", str(path)], timeout=20.0)
    return "health-native.sh was not found"


def _file_api_get(path: str) -> Any:
    sock = (os.environ.get("MARVINOS_FILE_API_SOCK") or "/run/marvinos/file-api.sock").strip()
    token = ""
    for candidate in (
        os.environ.get("MARVINOS_LOCAL_API_TOKEN") or "",
        "/etc/marvinos/local-api.token",
        "/opt/MarvinOS_Data/indexer/config/local-api.token",
    ):
        candidate = candidate.strip()
        if not candidate:
            continue
        if candidate.startswith("/"):
            try:
                token = Path(candidate).read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
        else:
            token = candidate
        if token:
            break
    if not Path(sock).exists():
        return {"error": "File API socket is missing"}
    try:
        import http.client

        class UnixHTTPConnection(http.client.HTTPConnection):
            def __init__(self) -> None:
                super().__init__("localhost", timeout=8)

            def connect(self) -> None:
                sock_obj = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock_obj.settimeout(8)
                sock_obj.connect(sock)
                self.sock = sock_obj

        conn = UnixHTTPConnection()
        headers = {}
        if token:
            headers["X-MarvinOS-Token"] = token
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        conn.close()
        if resp.status != 200:
            return {"error": f"HTTP {resp.status}", "body": body[:400]}
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return {"raw": body[:1000]}
    except OSError as exc:
        return {"error": str(exc)}


def _status_summary(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"error": "status unavailable"}
    keep = (
        "total",
        "errors",
        "indexed",
        "rag_enabled",
        "vision_enabled",
        "indexing_paused",
        "failed_queue_unacked",
        "qdrant",
        "monitor_status",
    )
    out = {key: payload.get(key) for key in keep if key in payload}
    qdrant = payload.get("qdrant")
    if isinstance(qdrant, dict):
        out["qdrant"] = {k: qdrant.get(k) for k in ("ok", "state", "detail") if k in qdrant}
    return out


def gather_bundle(*, unit: str | None = None) -> dict[str, Any]:
    """Collect unit state, journal, health, and File API summary, then redact."""
    units = [unit] if unit else failed_units()
    if unit and unit not in units:
        units = [unit]
    if not units:
        units = list(MARVINOS_UNITS[:3])
    unit_rows = []
    journals = []
    for name in units:
        unit_rows.append(_unit_state(name))
        journals.append({"unit": name, "excerpt": _journal(name)})
    health = _file_api_get("/health")
    status = _status_summary(_file_api_get("/status"))
    bundle = {
        "units": unit_rows,
        "failed_units": failed_units(),
        "journals": journals,
        "health_script": _health_script(),
        "file_api_health": health if isinstance(health, dict) else {"raw": str(health)},
        "file_api_status": status,
    }
    return json.loads(redact_text(json.dumps(bundle, default=str)))


def bundle_as_context(bundle: dict[str, Any]) -> str:
    return redact_text(json.dumps(bundle, indent=2, default=str))


def http_get_loopback(url: str) -> str:
    try:
        with urlopen(Request(url), timeout=4) as resp:  # noqa: S310 - loopback health only
            return resp.read().decode("utf-8", "replace")[:500]
    except (URLError, OSError, TimeoutError) as exc:
        return str(exc)
