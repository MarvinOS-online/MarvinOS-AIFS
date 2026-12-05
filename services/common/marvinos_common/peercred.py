"""Linux SO_PEERCRED helpers for Unix-socket File API identity binding.

Desktop callers connect via AF_UNIX; the kernel reports the real uid. The
MarvinOS Web Console runs as the ``marvinos`` service user and may assert a
PAM session identity via headers (service-proxy carve-out).
"""

from __future__ import annotations

import os
import pwd
import socket
import struct
from dataclasses import dataclass
from typing import Any

# Linux SOL_SOCKET / SO_PEERCRED
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)
_CRED_FMT = "3i"  # pid, uid, gid
_CRED_SIZE = struct.calcsize(_CRED_FMT)

DEFAULT_FILE_API_SOCK = "/run/marvinos/file-api.sock"
ENV_FILE_API_SOCK = "MARVINOS_FILE_API_SOCK"
ENV_SERVICE_USER = "MARVINOS_SERVICE_USER"
DEFAULT_SERVICE_USER = "marvinos"

# ASGI extensions key (non-standard; set by PeercredH11Protocol).
PEERCRED_SCOPE_KEY = "marvinos.peercred"


@dataclass(frozen=True)
class PeerCred:
    pid: int
    uid: int
    gid: int

    @property
    def username(self) -> str:
        try:
            return pwd.getpwuid(self.uid).pw_name
        except KeyError:
            return str(self.uid)


def file_api_sock_path() -> str:
    return (os.environ.get(ENV_FILE_API_SOCK) or DEFAULT_FILE_API_SOCK).strip() or DEFAULT_FILE_API_SOCK


def service_user_name() -> str:
    return (os.environ.get(ENV_SERVICE_USER) or DEFAULT_SERVICE_USER).strip() or DEFAULT_SERVICE_USER


def service_user_uid() -> int | None:
    name = service_user_name()
    try:
        return pwd.getpwnam(name).pw_uid
    except KeyError:
        return None


def peercred_from_socket(sock: socket.socket | None) -> PeerCred | None:
    if sock is None:
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, _CRED_SIZE)
    except (OSError, AttributeError):
        return None
    if not raw or len(raw) < _CRED_SIZE:
        return None
    pid, uid, gid = struct.unpack(_CRED_FMT, raw[:_CRED_SIZE])
    return PeerCred(pid=int(pid), uid=int(uid), gid=int(gid))


def peercred_from_transport(transport: Any) -> PeerCred | None:
    if transport is None:
        return None
    try:
        sock = transport.get_extra_info("socket")
    except Exception:
        return None
    return peercred_from_socket(sock)


def peercred_from_scope(scope: dict[str, Any] | None) -> PeerCred | None:
    if not scope:
        return None
    ext = scope.get("extensions") or {}
    raw = ext.get(PEERCRED_SCOPE_KEY)
    if isinstance(raw, PeerCred):
        return raw
    if isinstance(raw, dict):
        try:
            return PeerCred(pid=int(raw["pid"]), uid=int(raw["uid"]), gid=int(raw["gid"]))
        except (KeyError, TypeError, ValueError):
            return None
    # Also allow per-request state injection (tests).
    state = scope.get("state") or {}
    raw_state = state.get("_marvinos_peercred")
    if isinstance(raw_state, PeerCred):
        return raw_state
    return None


def peercred_from_request(request: Any) -> PeerCred | None:
    """Resolve peer credentials from an ASGI/Starlette request."""
    scope = getattr(request, "scope", None)
    return peercred_from_scope(scope if isinstance(scope, dict) else None)


def is_service_proxy(cred: PeerCred | None) -> bool:
    """True when the caller is the MarvinOS service user (Web Console proxy)."""
    if cred is None:
        return False
    svc = service_user_uid()
    if svc is None:
        return False
    return cred.uid == svc


def install_sock_permissions(path: str | None = None) -> None:
    """chmod/chown the File API Unix socket so group marvinos can connect."""
    sock = path or file_api_sock_path()
    if not sock or not os.path.exists(sock):
        return
    try:
        os.chmod(sock, 0o660)
    except OSError:
        pass
    try:
        import grp

        gid = grp.getgrnam(service_user_name()).gr_gid
        os.chown(sock, 0, gid)
    except (OSError, KeyError):
        pass


def peercred_http_protocol_class():
    """Return a uvicorn H11Protocol subclass that stamps SO_PEERCRED into the scope."""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class PeercredH11Protocol(H11Protocol):
        def connection_made(self, transport):  # type: ignore[override]
            super().connection_made(transport)
            self._marvinos_peercred = peercred_from_transport(transport)

        def __setattr__(self, name: str, value: Any) -> None:
            if name == "scope" and isinstance(value, dict):
                cred = getattr(self, "_marvinos_peercred", None)
                if cred is not None:
                    value = dict(value)
                    extensions = dict(value.get("extensions") or {})
                    extensions[PEERCRED_SCOPE_KEY] = cred
                    value["extensions"] = extensions
                    # Mark as local unix client for loopback checks.
                    if value.get("client") is None:
                        value["client"] = ("unix", 0)
            super().__setattr__(name, value)

    return PeercredH11Protocol
