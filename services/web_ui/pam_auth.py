"""Linux PAM authentication via libpam.so.0 (matches console / SSH login)."""

from __future__ import annotations

import ctypes
import ctypes.util
import pwd
from dataclasses import dataclass

PAM_PROMPT_ECHO_OFF = 1
PAM_PROMPT_ECHO_ON = 2
PAM_ERROR_MSG = 3
PAM_TEXT_INFO = 4
PAM_SUCCESS = 0
PAM_USER = 2


class _PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _PamResponse(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_char_p), ("resp_retcode", ctypes.c_int)]


_CONV_FUNC = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.POINTER(ctypes.POINTER(_PamMessage)),
    ctypes.POINTER(ctypes.POINTER(_PamResponse)),
    ctypes.c_void_p,
)


class _PamConv(ctypes.Structure):
    _fields_ = [("conv", _CONV_FUNC), ("appdata_ptr", ctypes.c_void_p)]


_LIBPAM_PATH = ctypes.util.find_library("pam") or "libpam.so.0"
_LIBC_PATH = ctypes.util.find_library("c") or "libc.so.6"

_libpam = ctypes.CDLL(_LIBPAM_PATH)
_libc = ctypes.CDLL(_LIBC_PATH)

_libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
_libc.calloc.restype = ctypes.c_void_p
_libc.strdup.argtypes = [ctypes.c_char_p]
_libc.strdup.restype = ctypes.c_void_p

_libpam.pam_start.argtypes = [
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.POINTER(_PamConv),
    ctypes.POINTER(ctypes.c_void_p),
]
_libpam.pam_start.restype = ctypes.c_int

_libpam.pam_authenticate.argtypes = [ctypes.c_void_p, ctypes.c_int]
_libpam.pam_authenticate.restype = ctypes.c_int

_libpam.pam_acct_mgmt.argtypes = [ctypes.c_void_p, ctypes.c_int]
_libpam.pam_acct_mgmt.restype = ctypes.c_int

_libpam.pam_get_item.argtypes = [
    ctypes.c_void_p,
    ctypes.c_int,
    ctypes.POINTER(ctypes.c_void_p),
]
_libpam.pam_get_item.restype = ctypes.c_int

_libpam.pam_end.argtypes = [ctypes.c_void_p, ctypes.c_int]
_libpam.pam_end.restype = ctypes.c_int


@dataclass(frozen=True)
class AuthenticatedUser:
    username: str
    uid: int
    gid: int
    home: str


def _pam_username(handle: ctypes.c_void_p, fallback: str) -> str:
    item = ctypes.c_void_p()
    rc = _libpam.pam_get_item(handle, PAM_USER, ctypes.byref(item))
    if rc != PAM_SUCCESS or not item.value:
        return fallback
    raw = ctypes.cast(item.value, ctypes.c_char_p).value
    if not raw:
        return fallback
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        return fallback
    return name.strip() or fallback


def authenticate_pam(
    username: str, password: str, *, service: str = "login"
) -> AuthenticatedUser | None:
    """Verify username+password against Linux PAM and return NSS passwd info.

    PAM runs first so a directory stack can canonicalize the login name. The
    account is then resolved through NSS, including names such as ``user@domain``.
    """
    user = (username or "").strip()
    if not user or not password or "\x00" in user or "\x00" in password:
        return None

    pw_bytes = password.encode("utf-8")

    @_CONV_FUNC
    def _conv(num_msg, msg_ptr, resp_ptr, _appdata):
        if num_msg <= 0:
            return 1
        arr_raw = _libc.calloc(num_msg, ctypes.sizeof(_PamResponse))
        if not arr_raw:
            return 1
        arr = ctypes.cast(arr_raw, ctypes.POINTER(_PamResponse))
        for i in range(num_msg):
            style = msg_ptr[i].contents.msg_style
            if style in (PAM_PROMPT_ECHO_OFF, PAM_PROMPT_ECHO_ON):
                dup = _libc.strdup(pw_bytes)
                arr[i].resp = ctypes.cast(dup, ctypes.c_char_p)
                arr[i].resp_retcode = 0
            else:
                arr[i].resp = None
                arr[i].resp_retcode = 0
        resp_ptr[0] = arr
        return PAM_SUCCESS

    conv = _PamConv(_conv, None)
    handle = ctypes.c_void_p()
    rc = _libpam.pam_start(
        service.encode("ascii"),
        user.encode("utf-8"),
        ctypes.byref(conv),
        ctypes.byref(handle),
    )
    if rc != PAM_SUCCESS:
        return None
    try:
        rc = _libpam.pam_authenticate(handle, 0)
        if rc != PAM_SUCCESS:
            return None
        rc = _libpam.pam_acct_mgmt(handle, 0)
        if rc != PAM_SUCCESS:
            return None
        canonical = _pam_username(handle, user)
        try:
            pw = pwd.getpwnam(canonical)
        except KeyError:
            try:
                pw = pwd.getpwnam(user)
            except KeyError:
                return None
        return AuthenticatedUser(
            username=pw.pw_name,
            uid=int(pw.pw_uid),
            gid=int(pw.pw_gid),
            home=str(pw.pw_dir),
        )
    finally:
        _libpam.pam_end(handle, rc)
