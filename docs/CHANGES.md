# MarvinOS stack notes

## Filesystem health and first-boot home scan

- Files has **Check file system health**. The scan checks ext4, btrfs, xfs,
  f2fs, and bcachefs, then requeues `/home` files missing from RAG, including
  files that previously failed and were ignored. The dialog shows the finished
  report.
- On the first indexer start, MarvinOS scans `/home` once so planted help files
  enter RAG. Later boots use inotify, including files that appear in a new
  directory before its watch is registered.
- A GPU host no longer finishes setup as a thin client when the NVIDIA driver
  is missing, unless `MARVINOS_MODE=thin` or `MARVINOS_FORCE_DEVICE=cpu` is set.
- Driver replacement restarts MarvinOS services except
  `marvinos-setup-firstboot`, so first-boot setup can finish the reboot path.

Local Docker Compose bring-up has been removed. The host runs a **native
systemd** stack via `marvinos-setup` / `native/bin/setup-native.sh`.

Docker remains only under `Docker Extras/LLMWorker` for **remote** Ollama GPU
workers that this host can offer jobs to.

## Apt repo (GitHub Pages)

- Signed `stable/main` apt tree for every MarvinOS `.deb` published on AIFS
  GitHub Releases, served from GitHub Pages
  (`.github/workflows/publish-apt.yml`). The workflow keeps the newest version
  of each package name found on those Releases.
- Package seeds `/etc/apt/sources.list.d/marvinos-aifs.list` + keyring +
  unattended-upgrades origin `MarvinOS-AIFS`.
- Upgrades `try-restart` the running MarvinOS services so upgraded code loads;
  full `marvinos-setup -y` only when
  `/var/lib/marvinos/needs-setup-after-upgrade` or `/opt/marvinos/NEED_SETUP_ON_UPGRADE`
  is present.

## Model defaults

- Removed the `llama3.2` fallback for `SUMMARY_MODEL` and `RANKING_MODEL`
  in `services/common/marvinos_common/config.py`. Both now default to
  `qwen2.5:1.5b`, which `marvinos-setup` provisions.
- No code path pulls a model automatically. The installer's canonical list is
  `native/env/ollama-models.txt`.
- The model table is documented in `readme.MD` under "Models".
- Commercial cleanup: dropped `qwen2.5:3b` (Qwen Research / NC). Piper default
  is now `en_US-libritts-high` (CC BY 4.0); extras are kristin/joe/sam/
  northern_english_male. NC/undocumented voices (libritts_r, lessac, amy, ryan)
  are removed on setup.

## Historical note

Earlier revisions used Compose (Open WebUI, Nginx ingress, SearXNG, containerized
File Intelligence). Those paths and Dockerfiles are gone; desktop clients talk
to localhost multi-port APIs only.
