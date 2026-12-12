#!/usr/bin/env bash
# PAM open_session helper: grant File API access to interactive login users.
# Invoked by pam_exec (PAM_USER set). Idempotent; safe to run every login.
# Never fails the login session — always exit 0 from PAM's perspective.
set +e
user="${PAM_USER:-}"
[ -n "${user}" ] || exit 0
[ "${user}" = "root" ] && exit 0

# Stack not configured yet.
[ -f /etc/marvinos/local-api.token ] || exit 0
[ -d /opt/marvinos ] || exit 0

# Prefer the packaged CLI (same path as manual grants).
if [ -x /usr/bin/marvinos-peer ]; then
  /usr/bin/marvinos-peer allow-desktop-user "${user}" >/dev/null 2>&1
  exit 0
fi

# Fallback when peer CLI is unavailable: group + ACLs via Python helper.
PY="/opt/marvinos/native/.venv/bin/python"
if [ -x "${PY}" ]; then
  "${PY}" - <<'PY' >/dev/null 2>&1
import os, sys
sys.path.insert(0, "/opt/marvinos/services/common")
from marvinos_common.desktop_users import grant_desktop_user
u = (os.environ.get("PAM_USER") or "").strip()
if u:
    try:
        grant_desktop_user(u)
    except Exception:
        pass
PY
fi
exit 0
