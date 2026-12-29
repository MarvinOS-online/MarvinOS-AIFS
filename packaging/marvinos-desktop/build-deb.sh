#!/usr/bin/env bash
# Build marvinos-desktop as a local .deb that installs:
#   - GNOME Chat + Files clients
#   - MarvinOS stack sources under /opt/marvinos (native systemd)
#   - marvinos-setup helper (GPU-aware native systemd bring-up)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PKG_NAME="marvinos-desktop"
VERSION="${MARVINOS_DESKTOP_VERSION:-$(date +%Y.%m.%d.%H%M)}"
ARCH="$(dpkg --print-architecture)"
OUT_DIR="${ROOT}/dist"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/${PKG_NAME}.XXXXXX")"
trap 'rm -rf "${STAGE}"' EXIT

APP_SRC="${ROOT}/desktop/gnome"
LIB_DIR="${STAGE}/usr/lib/${PKG_NAME}"
BIN_DIR="${STAGE}/usr/bin"
APP_DIR="${STAGE}/usr/share/applications"
DOC_DIR="${STAGE}/usr/share/doc/${PKG_NAME}"
OPT_DIR="${STAGE}/opt/marvinos"
DEBIAN_DIR="${STAGE}/DEBIAN"

LIC_DIR="${STAGE}/usr/share/marvinos/licenses"
mkdir -p "${LIB_DIR}" "${BIN_DIR}" "${APP_DIR}" "${DOC_DIR}" "${OPT_DIR}" "${DEBIAN_DIR}" "${OUT_DIR}" "${LIC_DIR}"

# Stable paths for Calamares file:// and offline plant (see AGENTS.md).
if [ -f "${ROOT}/LICENSE" ]; then
  install -m 0644 "${ROOT}/LICENSE" "${LIC_DIR}/AGPLv3.txt"
  install -m 0644 "${ROOT}/LICENSE" "${DOC_DIR}/copyright-agplv3.txt"
fi
if [ -f "${ROOT}/AS-IS.txt" ]; then
  install -m 0644 "${ROOT}/AS-IS.txt" "${LIC_DIR}/AS-IS.txt"
  install -m 0644 "${ROOT}/AS-IS.txt" "${DOC_DIR}/AS-IS.txt"
fi

# --- Desktop clients ---
install -m 0644 \
  "${APP_SRC}/chat_app.py" \
  "${APP_SRC}/files_app.py" \
  "${APP_SRC}/config.py" \
  "${APP_SRC}/context_dialog.py" \
  "${APP_SRC}/ops_dialog.py" \
  "${APP_SRC}/failed_queue_dialog.py" \
  "${APP_SRC}/drive_health_dialog.py" \
  "${APP_SRC}/fs_health_dialog.py" \
  "${APP_SRC}/snapshots_dialog.py" \
  "${APP_SRC}/disk_space_dialog.py" \
  "${APP_SRC}/update_dialog.py" \
  "${APP_SRC}/peer_prefs.py" \
  "${APP_SRC}/ollama_prefs.py" \
  "${APP_SRC}/model_prefs.py" \
  "${APP_SRC}/exclude_prefs.py" \
  "${APP_SRC}/nautilus_rag_exclude.py" \
  "${APP_SRC}/net.py" \
  "${APP_SRC}/markdown.py" \
  "${APP_SRC}/wake_audio.py" \
  "${APP_SRC}/dictation_flag.py" \
  "${APP_SRC}/conversation_end.py" \
  "${APP_SRC}/barge_in.py" \
  "${APP_SRC}/voice_tts.py" \
  "${APP_SRC}/voice_prefs.py" \
  "${APP_SRC}/sound_prefs.py" \
  "${APP_SRC}/wake_prefs.py" \
  "${APP_SRC}/settings_app.py" \
  "${APP_SRC}/fleet_app.py" \
  "${APP_SRC}/vision_app.py" \
  "${LIB_DIR}/"

chmod 0755 "${LIB_DIR}/chat_app.py" "${LIB_DIR}/files_app.py" "${LIB_DIR}/settings_app.py" "${LIB_DIR}/fleet_app.py" "${LIB_DIR}/vision_app.py"
NAUTILUS_EXT_DIR="${STAGE}/usr/share/nautilus-python/extensions"
mkdir -p "${NAUTILUS_EXT_DIR}"
install -m 0644 "${APP_SRC}/nautilus_rag_exclude.py" "${NAUTILUS_EXT_DIR}/marvinos_rag_exclude.py"
install -m 0644 "${APP_SRC}/working.mp3" "${LIB_DIR}/working.mp3"
CHAT_EXT_DIR="${STAGE}/usr/share/gnome-shell/extensions/chat@marvinos"
mkdir -p "${CHAT_EXT_DIR}" "${STAGE}/etc/xdg/autostart"
install -m 0644 \
  "${APP_SRC}/gnome-shell/chat@marvinos/metadata.json" \
  "${APP_SRC}/gnome-shell/chat@marvinos/extension.js" \
  "${CHAT_EXT_DIR}/"
install -m 0755 "${APP_SRC}/enable-chat-panel.sh" "${BIN_DIR}/marvinos-chat-panel"
cat > "${STAGE}/etc/xdg/autostart/com.marvinos.Chat.Panel.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=MarvinOS Chat top bar
Comment=Show the MarvinOS Chat button in the GNOME top bar
Exec=/usr/bin/marvinos-chat-panel
Icon=user-available
Terminal=false
NoDisplay=true
X-GNOME-Autostart-enabled=true
OnlyShowIn=GNOME;
EOF
chmod 0644 "${STAGE}/etc/xdg/autostart/com.marvinos.Chat.Panel.desktop"

cat > "${BIN_DIR}/marvinos-chat" <<'EOF'
#!/usr/bin/env bash
exec python3 /usr/lib/marvinos-desktop/chat_app.py "$@"
EOF

cat > "${BIN_DIR}/marvinos-files" <<'EOF'
#!/usr/bin/env bash
exec python3 /usr/lib/marvinos-desktop/files_app.py "$@"
EOF

cat > "${BIN_DIR}/marvinos-settings" <<'EOF'
#!/usr/bin/env bash
exec python3 /usr/lib/marvinos-desktop/settings_app.py "$@"
EOF

cat > "${BIN_DIR}/marvinos-fleet-controls" <<'EOF'
#!/usr/bin/env bash
exec python3 /usr/lib/marvinos-desktop/fleet_app.py "$@"
EOF

cat > "${BIN_DIR}/marvinos-vision" <<'EOF'
#!/usr/bin/env bash
exec python3 /usr/lib/marvinos-desktop/vision_app.py "$@"
EOF

cat > "${BIN_DIR}/marvinos-peer" <<'EOF'
#!/usr/bin/env bash
exec /opt/marvinos/native/.venv/bin/python /opt/marvinos/services/peer_gateway/cli.py "$@"
EOF
cat > "${BIN_DIR}/marvinos-snapshot-rescue" <<'EOF'
#!/usr/bin/env bash
# Live-media / offline snapshot restore. Uses system python3: the live ISO
# does not have the marvinos-setup virtualenv.
set -euo pipefail
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo marvinos-snapshot-rescue" >&2
  exit 1
fi
export PYTHONPATH="/opt/marvinos/services/common${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -m marvinos_common.snapshot_rescue "$@"
EOF
cat > "${BIN_DIR}/marvinos" <<'EOF'
#!/usr/bin/env bash
# MarvinOS command center. Existing marvinos-* commands remain aliases.
set -euo pipefail
export PYTHONPATH="/opt/marvinos/services/common${PYTHONPATH:+:${PYTHONPATH}}"
PY="/opt/marvinos/native/.venv/bin/python"
if [ ! -x "${PY}" ]; then
  PY="$(command -v python3)"
fi
exec "${PY}" -m marvinos_common.cli "$@"
EOF
chmod 0755 "${BIN_DIR}/marvinos-chat" "${BIN_DIR}/marvinos-files" "${BIN_DIR}/marvinos-settings" "${BIN_DIR}/marvinos-fleet-controls" "${BIN_DIR}/marvinos-vision" "${BIN_DIR}/marvinos-peer" "${BIN_DIR}/marvinos-snapshot-rescue" "${BIN_DIR}/marvinos"

cat > "${APP_DIR}/com.marvinos.Chat.desktop" <<'EOF'
[Desktop Entry]
Name=MarvinOS Chat
Comment=Ask your files with voice wake-word support
Exec=marvinos-chat
Icon=user-available
Terminal=false
Type=Application
Categories=Network;Chat;
StartupNotify=true
StartupWMClass=com.marvinos.Chat
EOF

cat > "${APP_DIR}/com.marvinos.Files.desktop" <<'EOF'
[Desktop Entry]
Name=MarvinOS Files
Comment=Search, ask, and manage MarvinOS indexed files
Exec=marvinos-files
Icon=folder
Terminal=false
Type=Application
Categories=Utility;FileTools;
StartupNotify=true
StartupWMClass=com.marvinos.Files
EOF
cat > "${APP_DIR}/com.marvinos.Settings.desktop" <<'EOF'
[Desktop Entry]
Name=MarvinOS Settings
Comment=Voice, wake word, GPUs, models, indexing, and snapshot schedule
Exec=marvinos-settings
Icon=marvinos-logo
Terminal=false
Type=Application
Categories=Settings;
Keywords=marvinos;voice;wake word;gpu;models;ollama;fleet;snapshot;indexing;search;
StartupNotify=true
StartupWMClass=com.marvinos.Settings
EOF
cat > "${APP_DIR}/com.marvinos.FleetControls.desktop" <<'EOF'
[Desktop Entry]
Name=Fleet Controls
Comment=Start, join, invite, and manage a MarvinOS Fleet Group
Exec=marvinos-fleet-controls
Icon=marvinos-logo
Terminal=false
Type=Application
Categories=Settings;Network;
Keywords=marvinos;fleet;gpu;invite;join;
StartupNotify=true
StartupWMClass=com.marvinos.FleetControls
EOF
cat > "${APP_DIR}/com.marvinos.Vision.desktop" <<'EOF'
[Desktop Entry]
Name=MarvinOS Vision
Comment=Name unknown people and objects from photo clusters
Exec=marvinos-vision
Icon=camera-photo
Terminal=false
Type=Application
Categories=Graphics;Photography;
Keywords=marvinos;vision;people;faces;objects;
StartupNotify=true
StartupWMClass=com.marvinos.Vision
EOF
chmod 0644 "${APP_DIR}/com.marvinos.Chat.desktop" "${APP_DIR}/com.marvinos.Files.desktop" "${APP_DIR}/com.marvinos.Settings.desktop" "${APP_DIR}/com.marvinos.FleetControls.desktop" "${APP_DIR}/com.marvinos.Vision.desktop"

# --- Full stack under /opt/marvinos (native systemd) ---
copy_tree() {
  local src="$1"
  local dst="$2"
  mkdir -p "$(dirname "${dst}")"
  rm -rf "${dst}"
  cp -a "${src}" "${dst}"
}

copy_tree "${ROOT}/services" "${OPT_DIR}/services"
copy_tree "${ROOT}/desktop_agent" "${OPT_DIR}/desktop_agent"
copy_tree "${ROOT}/scripts" "${OPT_DIR}/scripts"
rm -f "${OPT_DIR}/scripts/wake-minibox.sh" "${OPT_DIR}/scripts/ask_mode_eval.py" || true
copy_tree "${ROOT}/prompts" "${OPT_DIR}/prompts"
copy_tree "${ROOT}/docs" "${OPT_DIR}/docs"
# Lab eval dumps and reports are local-only; never ship them in the package.
rm -rf "${OPT_DIR}/docs/reports" || true
rm -f "${OPT_DIR}/docs/ask-mode-eval-"* || true
copy_tree "${ROOT}/native" "${OPT_DIR}/native"
# Drop local venv / logs / build artifacts from the package copy if present.
rm -rf "${OPT_DIR}/native/.venv" "${OPT_DIR}/native/logs" || true
# native.env is generated per-host by install-systemd.sh (marvinos-setup).
# Never ship a developer machine's native.env in the package.
rm -f "${OPT_DIR}/native/env/native.env" || true
rm -rf "${OPT_DIR}/services/common/build" "${OPT_DIR}/services/common/*.egg-info" || true
# Service cwd copies of marvinos_common shadow the real package — never ship them.
find "${OPT_DIR}/services" -mindepth 2 -maxdepth 2 -type d -name marvinos_common \
  ! -path "${OPT_DIR}/services/common/marvinos_common" -exec rm -rf {} + 2>/dev/null || true
find "${OPT_DIR}/services" -mindepth 2 -maxdepth 2 -type l -name marvinos_common -delete 2>/dev/null || true
# Remote-only worker package (not used for local bring-up).
if [ -d "${ROOT}/Docker Extras/LLMWorker" ]; then
  mkdir -p "${OPT_DIR}/Docker Extras"
  copy_tree "${ROOT}/Docker Extras/LLMWorker" "${OPT_DIR}/Docker Extras/LLMWorker"
fi
# Local indexer / embedding sidecars must never ship (after all copy_tree calls).
find "${OPT_DIR}" -name '*.marvinos.json' -delete 2>/dev/null || true
# Do not ship developer bytecode from this build host.
find "${OPT_DIR}" -type d -name '__pycache__' -prune -exec rm -rf {} + 2>/dev/null || true
find "${OPT_DIR}" -type f -name '*.pyc' -delete 2>/dev/null || true

install -m 0644 "${ROOT}/readme.MD" "${OPT_DIR}/"

install -m 0755 "${ROOT}/setup.sh" "${OPT_DIR}/setup.sh"
install -m 0755 "${ROOT}/purge-index.sh" "${OPT_DIR}/purge-index.sh"
# Snapshot units are installed by marvinos-setup. Force setup on upgrade only
# when those units are still missing; lived-in hosts already have them.

mkdir -p "${STAGE}/opt/MarvinOS_Data"
cat > "${STAGE}/opt/MarvinOS_Data/README" <<'EOF'
MarvinOS persistent data (models, index, secrets).
Created by marvinos-desktop; populated by marvinos-setup (native systemd).
EOF

cat > "${BIN_DIR}/marvinos-setup" <<'EOF'
#!/usr/bin/env bash
# Configure and start the MarvinOS native systemd stack (GPU-aware Whisper).
set -euo pipefail
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
SETUP="${STACK_ROOT}/native/bin/setup-native.sh"
if [ ! -x "${SETUP}" ] && [ -x "${STACK_ROOT}/setup.sh" ]; then
  SETUP="${STACK_ROOT}/setup.sh"
fi
if [ ! -x "${SETUP}" ]; then
  echo "MarvinOS native setup not found at ${STACK_ROOT}" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo marvinos-setup" >&2
  exit 1
fi
export MARVINOS_STACK_ROOT="${STACK_ROOT}"
export MARVINOS_DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
export MARVINOS_FORCE_DEVICE="${MARVINOS_FORCE_DEVICE:-}"
exec bash "${SETUP}" "$@"
EOF
chmod 0755 "${BIN_DIR}/marvinos-setup"

cat > "${BIN_DIR}/marvinos-restore-nvidia-driver" <<'EOF'
#!/usr/bin/env bash
# Restore the NVIDIA driver snapshotted before marvinos-setup changed it.
set -euo pipefail
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
RESTORE="${STACK_ROOT}/native/bin/restore-nvidia-driver.sh"
if [ ! -x "${RESTORE}" ]; then
  echo "MarvinOS NVIDIA restore helper not found at ${RESTORE}" >&2
  exit 1
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root: sudo marvinos-restore-nvidia-driver" >&2
  exit 1
fi
exec bash "${RESTORE}" "$@"
EOF
chmod 0755 "${BIN_DIR}/marvinos-restore-nvidia-driver"
# Keep executable bit on packaged helper (copy_tree preserves it from the tree).
chmod 0755 "${OPT_DIR}/native/bin/restore-nvidia-driver.sh" 2>/dev/null || true
chmod 0755 "${OPT_DIR}/native/bin/ensure-nvidia-driver.sh" 2>/dev/null || true
chmod 0755 "${OPT_DIR}/native/bin/grant-desktop-on-login.sh" 2>/dev/null || true
chmod 0755 "${OPT_DIR}/native/bin/run-snapshot.sh" 2>/dev/null || true
chmod 0755 "${OPT_DIR}/native/bin/marvinos-snapshot-rescue" 2>/dev/null || true
chmod 0755 "${OPT_DIR}/native/bin/pre-update-snapshot" 2>/dev/null || true
install -d -m 0755 "${STAGE}/usr/lib/marvinos"
install -m 0755 "${ROOT}/native/bin/pre-update-snapshot" "${STAGE}/usr/lib/marvinos/pre-update-snapshot"
# PAM profile: grant File API access on interactive login (new users included).
install -d -m 0755 "${STAGE}/usr/share/pam-configs"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/pam-configs/marvinos-desktop" \
  "${STAGE}/usr/share/pam-configs/marvinos-desktop"

# Apt repo seed (GitHub Pages) so installed hosts get AIFS updates via apt.
install -d -m 0755 "${STAGE}/usr/share/keyrings"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/apt/marvinos-aifs.gpg" \
  "${STAGE}/usr/share/keyrings/marvinos-aifs.gpg"
install -d -m 0755 "${STAGE}/etc/apt/sources.list.d"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/apt/sources.list.d/marvinos-aifs.list" \
  "${STAGE}/etc/apt/sources.list.d/marvinos-aifs.list"
install -d -m 0755 "${STAGE}/etc/apt/apt.conf.d"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/apt/apt.conf.d/51marvinos-aifs" \
  "${STAGE}/etc/apt/apt.conf.d/51marvinos-aifs"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/apt/apt.conf.d/52marvinos-pre-update" \
  "${STAGE}/etc/apt/apt.conf.d/52marvinos-pre-update"
install -d -m 0755 "${STAGE}/etc/apt/preferences.d"
install -m 0644 "${ROOT}/packaging/marvinos-desktop/apt/preferences.d/marvinos-aifs" \
  "${STAGE}/etc/apt/preferences.d/marvinos-aifs"

cat > "${BIN_DIR}/marvinos-native" <<'EOF'
#!/usr/bin/env bash
# Manage host-native File Intelligence APIs + TTS (loopback multi-port helpers).
# Prefer: sudo marvinos-setup  (systemd). These commands are for lab/debug use.
set -euo pipefail
STACK_ROOT="${MARVINOS_STACK_ROOT:-/opt/marvinos}"
DATA_ROOT="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
cmd="${1:-status}"
shift || true
case "${cmd}" in
  bootstrap)
    exec bash "${STACK_ROOT}/native/bin/bootstrap-venv.sh"
    ;;
  start)
    if [ -d "${DATA_ROOT}" ] && [ -f "${STACK_ROOT}/native/env/native.env" ]; then
      # Legacy path rewrites for older lab installs; no-op on fresh hosts.
      sed -i \
        -e "s|HOST_HOME=/home/[^[:space:]]*|HOST_HOME=${HOME}|g" \
        "${STACK_ROOT}/native/env/native.env" || true
    fi
    exec bash "${STACK_ROOT}/native/bin/start-native.sh"
    ;;
  stop)
    exec bash "${STACK_ROOT}/native/bin/stop-native.sh"
    ;;
  health|status)
    exec bash "${STACK_ROOT}/native/bin/health-native.sh"
    ;;
  *)
    echo "usage: marvinos-native {bootstrap|start|stop|health}" >&2
    exit 2
    ;;
esac
EOF
chmod 0755 "${BIN_DIR}/marvinos-native"

cat > "${DOC_DIR}/copyright" <<'EOF'
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: marvinos-desktop
Upstream-Contact: MarvinOS <https://github.com/MarvinOS-online/MarvinOS-AIFS>
Source: https://github.com/MarvinOS-online/MarvinOS-AIFS

Files: *
Copyright: MarvinOS contributors
License: AGPL-3.0-or-later

License: AGPL-3.0-or-later
 This program is free software: you can redistribute it and/or modify
 it under the terms of the GNU Affero General Public License as published
 by the Free Software Foundation, either version 3 of the License, or
 (at your option) any later version.
 .
 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 GNU Affero General Public License for more details.
 .
 You should have received a copy of the GNU Affero General Public License
 along with this program. If not, see <https://www.gnu.org/licenses/>.
 .
 On Debian systems the full text of the AGPL-3 is in
 /usr/share/marvinos/licenses/AGPLv3.txt (also shipped as LICENSE in the
 source tree). A separate AS-IS / hardware-risk notice is in
 /usr/share/marvinos/licenses/AS-IS.txt.
 .
 Third-party components bundled or downloaded at setup time (NVIDIA,
 Ollama, Qdrant, pip wheels, firmware, etc.) remain under their own
 licenses.
EOF
chmod 0644 "${DOC_DIR}/copyright"

cat > "${DOC_DIR}/README.Debian" <<'EOF'
MarvinOS desktop + native stack
===============================

Install (resolves and installs all dependencies; plain `dpkg -i` does NOT):

  sudo apt install ./marvinos-desktop_<version>_amd64.deb
  sudo marvinos-setup

WARNING — NVIDIA driver / CUDA
------------------------------
`marvinos-setup` may install or replace the NVIDIA driver (and the matching CUDA
level) so Ollama can use your GPUs. That can blacklist nouveau, purge conflicting
distro packages, add NVIDIA's CUDA apt repo (open modules) or install a
proprietary .run driver (Maxwell/Pascal/Volta), and **requires a reboot**.

Driver matrix (simplified):
  Maxwell / Pascal / Volta  -> proprietary R570–R580
  Turing and newer          -> open modules R570+
  Blackwell                 -> open modules only

Upgrades are automatic; a first-time install or downgrade asks first unless you
run `marvinos-setup -y` / `--yes` (or set MARVINOS_ASSUME_YES=1, which also
covers downgrades). Skip driver changes entirely with
MARVINOS_SKIP_DRIVER_CHECK=1 or MARVINOS_FORCE_DEVICE=cpu.

Before any change, setup writes a snapshot under
/var/lib/marvinos/nvidia-driver-backup/. On `apt purge marvinos-desktop` (or
manually via `sudo marvinos-restore-nvidia-driver`) MarvinOS best-effort
restores that previous driver. A reboot is still required afterward. Keep a
recovery plan (SSH/text console) if this is your only display GPU.

marvinos-setup also configures /opt/MarvinOS_Data, installs/refreshes systemd
units, detects Whisper device (cuda vs cpu), and starts marvinos.target + Ollama.

Full (provider) mode needs NVIDIA CUDA and at least 12000 MiB of TOTAL VRAM summed
across all GPUs; otherwise the host runs as a thin client.

Force a mode:

  sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup
  sudo MARVINOS_FORCE_DEVICE=gpu marvinos-setup

Desktop apps: marvinos-chat, marvinos-files, marvinos-settings, marvinos-fleet-controls (localhost multi-port APIs).

Debug helpers:

  marvinos-native health
  marvinos-native start|stop
  sudo marvinos-restore-nvidia-driver
  sudo marvinos-setup -y          # non-interactive (accept driver prompts)
  sudo marvinos-setup -y -r       # same, then reboot when done / after driver change
EOF
chmod 0644 "${DOC_DIR}/README.Debian"

cat > "${DOC_DIR}/changelog" <<EOF
${PKG_NAME} (${VERSION}) local; urgency=low

  * Full-stack package with GPU/CPU-aware setup ($(date -u +%Y-%m-%dT%H:%M:%SZ)).

 -- MarvinOS Lab <marvinos@localhost>  $(date -R)
EOF
gzip -9n "${DOC_DIR}/changelog"

INSTALLED_SIZE="$(du -sk "${STAGE}/usr" "${STAGE}/opt" 2>/dev/null | awk '{s+=$1} END {print s+0}')"

cat > "${DEBIAN_DIR}/control" <<EOF
Package: ${PKG_NAME}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Maintainer: MarvinOS Lab <marvinos@localhost>
Installed-Size: ${INSTALLED_SIZE}
Depends: acl, python3, python3-gi, python3-numpy, python3-venv, gir1.2-gtk-4.0, gir1.2-adw-1, pipewire-bin, wireplumber, pulseaudio-utils, mpv, ffmpeg, espeak-ng, imagemagick, rsync, curl, ca-certificates, openssl, zstd, btrfs-progs, sudo, pciutils, iproute2, psmisc, kmod, libpam0g, procps, smartmontools, antiword, libimage-exiftool-perl, mokutil, util-linux, cryptsetup, efibootmgr
Recommends: gnome-shell, python3-nautilus, dkms, build-essential, libnotify-bin
Suggests: nvidia-driver, ollama
Description: MarvinOS Chat/Files clients and native stack
 Installs GNOME desktop clients plus MarvinOS sources under /opt/marvinos.
 Run \`marvinos-setup\` to configure and start the native systemd stack.
 Desktop apps talk to localhost multi-port APIs.
Homepage: https://github.com/MarvinOS-online/MarvinOS-AIFS
EOF

cat > "${DEBIAN_DIR}/conffiles" <<'EOF'
/etc/apt/sources.list.d/marvinos-aifs.list
/etc/apt/apt.conf.d/51marvinos-aifs
/etc/apt/apt.conf.d/52marvinos-pre-update
/etc/apt/preferences.d/marvinos-aifs
EOF

cat > "${DEBIAN_DIR}/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi
# Local copies shadow the packaged launchers; remove known lab copies.
for f in \
  /home/*/.local/share/applications/com.marvinos.Chat.desktop \
  /home/*/.local/share/applications/com.marvinos.Files.desktop
do
  if [ -f "$f" ]; then
    rm -f "$f" || true
  fi
done

mkdir -p /opt/MarvinOS_Data
chmod 755 /opt/marvinos /opt/MarvinOS_Data || true

# Orphaned per-service marvinos_common dirs shadow imports (cwd wins over site-packages).
if [ -d /opt/marvinos/services ]; then
  find /opt/marvinos/services -mindepth 2 -maxdepth 2 \( -type d -o -type l \) -name marvinos_common \
    ! -path /opt/marvinos/services/common/marvinos_common -exec rm -rf {} + 2>/dev/null || true
  rm -rf /opt/marvinos/services/common/build 2>/dev/null || true
fi
# Keep indexer prompt copies in sync with packaged prompts.
if [ -d /opt/marvinos/prompts ] && [ -d /opt/MarvinOS_Data/indexer/prompts ]; then
  cp -a /opt/marvinos/prompts/. /opt/MarvinOS_Data/indexer/prompts/ 2>/dev/null || true
fi
# Refresh editable common package when the native venv already exists.
if [ -x /opt/marvinos/native/.venv/bin/pip ] && [ -d /opt/marvinos/services/common ]; then
  /opt/marvinos/native/.venv/bin/pip install -e /opt/marvinos/services/common -q >/dev/null 2>&1 || true
fi

if command -v gnome-extensions >/dev/null 2>&1; then
  if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
    uid="$(id -u "${SUDO_USER}")"
    sudo -u "${SUDO_USER}" -H \
      DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${uid}/bus" \
      gnome-extensions enable chat@marvinos >/dev/null 2>&1 || true
  fi
fi

if [ -x /opt/marvinos/native/bin/check-luks.sh ]; then
  /bin/bash /opt/marvinos/native/bin/check-luks.sh || true
fi

# Gateway runs as marvinos and must write indexer SQLite/WAL files. Re-apply the
# root:marvinos modes plus the marvinos write ACL on every install/upgrade.
if [ -x /opt/marvinos/native/bin/migrate-db-to-varlib.sh ] && [ -d /var/lib/marvinos/indexer ]; then
  /bin/bash /opt/marvinos/native/bin/migrate-db-to-varlib.sh --perms-only || \
    echo "marvinos-desktop: indexer database permission refresh failed" >&2
fi

# Enable interactive-login desktop grants (users created after setup).
if [ -f /usr/share/pam-configs/marvinos-desktop ] && command -v pam-auth-update >/dev/null 2>&1; then
  pam-auth-update --package --force marvinos-desktop >/dev/null 2>&1 || \
    pam-auth-update --package marvinos-desktop >/dev/null 2>&1 || true
fi

# Drop leftover pairwise pairing records and GPU links. Fleet Group membership stays.
if [ -x /opt/marvinos/native/.venv/bin/python ]; then
  /opt/marvinos/native/.venv/bin/python - <<'PY' >/dev/null 2>&1 || true
import sys
sys.path.insert(0, "/opt/marvinos/services/common")
from marvinos_common.peer_links import purge_pairwise_leftovers
purge_pairwise_leftovers()
PY
fi

# $2 is set on upgrade (previous version). Reload already-running stack units so
# upgraded Python/static files take effect. try-restart is a no-op for inactive
# units, so a host that never finished first bring-up is left alone.
# Do not key this off /var/lib/marvinos/setup-completed: lived-in hosts can be
# fully configured without that ISO marker. Restart the services themselves;
# try-restart of marvinos.target does not restart WantedBy units that lack PartOf=.
if [ -n "${2:-}" ]; then
  # Refresh units that setup already installed so capability and service
  # contract changes take effect on upgrade without a full setup pass.
  if [ -d /opt/marvinos/native/systemd ] && [ -d /etc/systemd/system ]; then
    for unit in /opt/marvinos/native/systemd/*.service /opt/marvinos/native/systemd/*.timer /opt/marvinos/native/systemd/*.target; do
      [ -f "$unit" ] || continue
      base=$(basename "$unit")
      if [ -f "/etc/systemd/system/$base" ]; then
        cp -a --remove-destination "$unit" "/etc/systemd/system/$base" || true
      fi
    done
  fi
  if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl try-restart \
      marvinos-file-api.service marvinos-web.service marvinos-ranker.service \
      marvinos-context-builder.service marvinos-tts.service marvinos-indexer.service \
      marvinos-rag-indexer.service marvinos-vision-indexer.service \
      marvinos-desktop-agent.service marvinos-peer-gateway.service \
      marvinos-fleet-sync.service marvinos-whisper.service \
      >/dev/null 2>&1 || true
  fi
  # Maintainers: touch /var/lib/marvinos/needs-setup-after-upgrade or ship
  # /opt/marvinos/NEED_SETUP_ON_UPGRADE to force marvinos-setup after apt upgrade.
  need_setup=0
  if [ -f /var/lib/marvinos/needs-setup-after-upgrade ] || [ -f /opt/marvinos/NEED_SETUP_ON_UPGRADE ]; then
    need_setup=1
  fi
  if [ ! -f /etc/systemd/system/marvinos-snapshot.timer ] || [ ! -f /etc/systemd/system/marvinos-snapshot.service ]; then
    need_setup=1
  fi
  if [ "${need_setup}" = "1" ]; then
    echo "marvinos-desktop: setup required after upgrade — running marvinos-setup -y" >&2
    if [ -x /usr/bin/marvinos-setup ]; then
      /usr/bin/marvinos-setup -y || echo "marvinos-desktop: marvinos-setup exited $? (see logs)" >&2
    fi
    rm -f /var/lib/marvinos/needs-setup-after-upgrade /opt/marvinos/NEED_SETUP_ON_UPGRADE || true
  fi
fi

if [ -z "${2:-}" ]; then
cat <<'MSG'

MarvinOS desktop clients are installed (marvinos-chat, marvinos-files, marvinos-settings, marvinos-fleet-controls).

To configure and start the native File Intelligence stack (GPU-aware Whisper):

  sudo marvinos-setup

Updates: this package adds the MarvinOS-AIFS apt source (GitHub Pages). After
the repo is published, apt update && apt upgrade refreshes marvinos-desktop.

WARNING: marvinos-setup may install/replace the NVIDIA driver (and CUDA level)
for your GPU. A reboot is required after a driver change. Setup snapshots the
previous driver first; apt purge marvinos-desktop (or
sudo marvinos-restore-nvidia-driver) best-effort restores it.

Force CPU Whisper / skip driver changes:

  sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup

MSG
fi
exit 0
EOF

cat > "${DEBIAN_DIR}/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications || true
fi

# After package files are gone, restore from the durable snapshot directory
# written by ensure-nvidia-driver.sh before it changed the host driver.
case "$1" in
  remove|purge)
    if command -v pam-auth-update >/dev/null 2>&1; then
      pam-auth-update --package --remove marvinos-desktop >/dev/null 2>&1 || true
    fi
    BACKUP=/var/lib/marvinos/nvidia-driver-backup
    RESTORE=""
    if [ -x "${BACKUP}/restore-nvidia-driver.sh" ]; then
      RESTORE="${BACKUP}/restore-nvidia-driver.sh"
    elif [ -x /usr/bin/marvinos-restore-nvidia-driver ]; then
      RESTORE=/usr/bin/marvinos-restore-nvidia-driver
    elif [ -x /opt/marvinos/native/bin/restore-nvidia-driver.sh ]; then
      RESTORE=/opt/marvinos/native/bin/restore-nvidia-driver.sh
    fi
    if [ -n "$RESTORE" ] && [ -f "${BACKUP}/manifest" ]; then
      echo "marvinos-desktop: restoring pre-MarvinOS NVIDIA driver from ${BACKUP} ..." >&2
      if ! "$RESTORE"; then
        echo "marvinos-desktop: NVIDIA driver restore did not fully succeed; see messages above." >&2
        echo "marvinos-desktop: backup remains under ${BACKUP}" >&2
      else
        echo "marvinos-desktop: NVIDIA driver restore finished — reboot before relying on graphics/CUDA." >&2
      fi
    fi
    ;;
esac
exit 0
EOF
chmod 0755 "${DEBIAN_DIR}/postinst" "${DEBIAN_DIR}/postrm"

DEB_PATH="${OUT_DIR}/${PKG_NAME}_${VERSION}_${ARCH}.deb"
# Keep prior packages for rollback installs (do not delete timestamped builds).
HISTORY_DIR="${OUT_DIR}/history"
mkdir -p "${HISTORY_DIR}"
shopt -s nullglob
for old in "${OUT_DIR}/${PKG_NAME}_"*_"${ARCH}.deb"; do
  base="$(basename "${old}")"
  if [ "${base}" = "$(basename "${DEB_PATH}")" ]; then
    # Same version rebuilt in the same minute: keep the previous bytes under a unique name.
    archived="${HISTORY_DIR}/${PKG_NAME}_${VERSION}.prev-$(date +%H%M%S)_${ARCH}.deb"
    mv -f "${old}" "${archived}"
    echo "Archived same-version previous build -> ${archived}" >&2
  else
    mv -f "${old}" "${HISTORY_DIR}/"
    echo "Archived previous build -> ${HISTORY_DIR}/${base}" >&2
  fi
done
shopt -u nullglob
dpkg-deb --root-owner-group --build "${STAGE}" "${DEB_PATH}" >/dev/null
dpkg-deb -I "${DEB_PATH}"
echo "${DEB_PATH}"
echo "Install / upgrade (resolves dependencies):  sudo apt install \"${DEB_PATH}\"" >&2
echo "Prior builds (if any): ${HISTORY_DIR}/" >&2
