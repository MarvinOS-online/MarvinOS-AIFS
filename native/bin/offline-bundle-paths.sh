#!/usr/bin/env bash
# Shared helpers for ISO / Calamares offline-bundle consume paths.
# Prefer planted local assets; callers must still fall back to network when
# nothing usable is found (online installs must keep working).
#
# Expected plant layout (ISO stages under marvinos-offline/, Calamares copies
# into one of the roots below — see AGENTS.md “Offline prefer-local contract”):
#
#   <root>/ollama/ollama-linux-amd64.tar.zst  # preferred: full upstream archive
#                                            # (also .tgz / .tar.gz) — includes
#                                            # bin/ollama + lib/ollama/llama-server
#   <root>/ollama/bin/ollama                 # OR unpacked binary, AND
#   <root>/ollama/lib/ollama/llama-server    #   matching lib tree (required)
#   Bare bin without lib/ollama is INVALID (Ollama ≥0.40 embeddings/generate 500).
#   <root>/qdrant/qdrant                  # binary, or
#   <root>/qdrant/qdrant-*.tar.gz
#   <root>/pip-wheels/*.whl               # exact dirname (not wheels/)
#   <root>/vision/{yunet,sface,clip_vision}.onnx
#   <root>/whisper/models--Systran--faster-whisper-small/   # HF cache tree
#   <root>/nvidia/debs/*.deb              # nvidia-open + deps (+ optional cuda-keyring)
#   <root>/licenses/…                     # AGPL, AS-IS, NVIDIA EULAs, NOTICE
#
# Also searched for nvidia debs (plant destination):
#   /var/cache/marvinos/nvidia/debs/
#
# Minimum useful nvidia/debs set for offline open-driver install:
#   - nvidia-open_*.deb (or nvidia-open-*.deb meta) plus its dependency .debs
#     (libnvidia-*, nvidia-kernel-*, nvidia-driver / firmware as pulled by apt)
#   - cuda-keyring_*.deb optional when installing via `apt-get install -y ./*.deb`

marvinos_offline_roots() {
  local data_root="${MARVINOS_DATA_ROOT:-/opt/MarvinOS_Data}"
  local r
  for r in \
    "${MARVINOS_OFFLINE_BUNDLE:-}" \
    /usr/share/marvinos/offline \
    /var/lib/marvinos/offline \
    "${data_root}/offline" \
    /var/cache/marvinos/offline
  do
    [ -n "${r}" ] || continue
    [ -d "${r}" ] || continue
    printf '%s\n' "${r}"
  done
}

# Print first existing path matching relative name under any offline root.
# Usage: marvinos_offline_find rel/path [rel/path2 ...]
marvinos_offline_find() {
  local root rel cand
  while [ "$#" -gt 0 ]; do
    rel="$1"
    shift
    while IFS= read -r root; do
      cand="${root}/${rel}"
      if [ -e "${cand}" ]; then
        printf '%s\n' "${cand}"
        return 0
      fi
    done < <(marvinos_offline_roots)
  done
  return 1
}

# First offline directory that exists and contains at least one .whl
# Prefer pip-wheels/ (ISO contract); wheels|/pip are legacy fallbacks only.
marvinos_offline_wheels_dir() {
  local root d
  while IFS= read -r root; do
    for d in "${root}/pip-wheels" "${root}/wheels" "${root}/pip"; do
      if [ -d "${d}" ] && compgen -G "${d}/*.whl" >/dev/null 2>&1; then
        printf '%s\n' "${d}"
        return 0
      fi
    done
  done < <(marvinos_offline_roots)
  return 1
}

# Directory with planted nvidia-open (or related) .debs, or empty.
marvinos_offline_nvidia_debs_dir() {
  local d root
  for d in \
    /var/cache/marvinos/nvidia/debs \
    "${MARVINOS_OFFLINE_BUNDLE:-}/nvidia/debs"
  do
    [ -n "${d}" ] || continue
    if [ -d "${d}" ] && compgen -G "${d}/*.deb" >/dev/null 2>&1; then
      printf '%s\n' "${d}"
      return 0
    fi
  done
  while IFS= read -r root; do
    d="${root}/nvidia/debs"
    if [ -d "${d}" ] && compgen -G "${d}/*.deb" >/dev/null 2>&1; then
      printf '%s\n' "${d}"
      return 0
    fi
  done < <(marvinos_offline_roots)
  return 1
}

# True if dir looks usable for offline nvidia-open (has nvidia-open*.deb or
# enough nvidia*.deb packages to attempt a local apt install).
marvinos_offline_nvidia_debs_usable() {
  local d="${1:-}"
  [ -n "${d}" ] && [ -d "${d}" ] || return 1
  compgen -G "${d}/*.deb" >/dev/null 2>&1 || return 1
  if compgen -G "${d}/nvidia-open*.deb" >/dev/null 2>&1; then
    return 0
  fi
  # Broader plant: any nvidia-*.deb set (ISO may stage the full dependency closure).
  if compgen -G "${d}/nvidia-*.deb" >/dev/null 2>&1 \
    || compgen -G "${d}/libnvidia-*.deb" >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

# apt-get update that must not abort offline/first-boot setup when optional
# sources (GitHub Pages marvinos-aifs) are unreachable. Always returns 0.
marvinos_apt_update_soft() {
  command -v apt-get >/dev/null 2>&1 || return 0
  local pages="/etc/apt/sources.list.d/marvinos-aifs.list"
  local pages_off=""
  if [ -f "${pages}" ]; then
    pages_off="${pages}.marvinos-setup-off"
    mv -f "${pages}" "${pages_off}" 2>/dev/null || pages_off=""
  fi
  apt-get update -qq >/dev/null 2>&1 || true
  if [ -n "${pages_off}" ] && [ -f "${pages_off}" ]; then
    mv -f "${pages_off}" "${pages}" 2>/dev/null || true
  fi
  return 0
}

# pip install with offline wheels preferred; network fallback on failure.
# Usage: marvinos_pip_install <pip-bin> [pip args...]
#
# When a wheelhouse exists and --no-index fails, do **not** burn tens of seconds
# on pip's default retry storm (offline e2e / blocked egress). Network fallback
# uses retries=0 and a short timeout; callers that soft-fail (piper-tts) return
# quickly. Force offline-only with MARVINOS_PIP_OFFLINE=1.
marvinos_pip_install() {
  local pip_bin="$1"
  shift
  local wheels=""
  local pip_net=(--retries 0 --timeout 5)
  wheels="$(marvinos_offline_wheels_dir 2>/dev/null || true)"
  if [ -n "${wheels}" ]; then
    echo "    pip: trying offline wheels in ${wheels}"
    if "${pip_bin}" install --no-index --find-links="${wheels}" "$@"; then
      return 0
    fi
    if [ "${MARVINOS_PIP_OFFLINE:-0}" = "1" ]; then
      echo "    pip: offline incomplete; MARVINOS_PIP_OFFLINE=1 — not trying network" >&2
      return 1
    fi
    echo "    pip: offline incomplete; brief network try (retries=0 timeout=5, + find-links)"
    if "${pip_bin}" install "${pip_net[@]}" --find-links="${wheels}" "$@"; then
      return 0
    fi
    return 1
  fi
  if [ "${MARVINOS_PIP_OFFLINE:-0}" = "1" ]; then
    echo "    pip: no wheelhouse and MARVINOS_PIP_OFFLINE=1 — skipping network" >&2
    return 1
  fi
  # No plant: normal online install, but still bound retries when egress is bad.
  "${pip_bin}" install "${pip_net[@]}" "$@"
}
