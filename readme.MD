# MarvinOS Local AI Stack

Self-hosted, GPU-capable AI for home/lab use: local LLMs, file indexing, RAG,
vision, speech, and GNOME Chat/Files clients.

The runtime is **native systemd** (not Docker on the primary host). Persistent
data lives under `/opt/MarvinOS_Data` (models, indexes, config) so package
rebuilds keep your content.

**Intended for home / lab use only** — not hardened for exposure on the public
internet.

**Product repos:** [MarvinOS umbrella](https://github.com/MarvinOS-online/MarvinOS)
(map + release pins) · this repo (**AIFS** / `marvinos-desktop` +
[apt on Pages](https://marvinos-online.github.io/MarvinOS-AIFS/)) ·
[MarvinOS-ISO](https://github.com/MarvinOS-online/MarvinOS-ISO) (installer).

## Hardware baseline (full / provider node)

| Resource | Minimum we support | Notes |
|---|---|---|
| GPU | **12 GiB VRAM** (e.g. RTX 3080 / 3080 Ti class) | Setup auto-selects **full** mode at ≥12 GiB total NVIDIA VRAM. **8 GiB is too tight** for concurrent desktop + Ollama + vision/RAG on one card. |
| CPU | **6 cores** (12 threads OK) | Indexer + API + desktop alongside inference. |
| OS | **Debian 13 (Trixie) amd64** (or equivalent) | Needs systemd, OpenSSL 3.5+ for post-quantum TLS defaults. |
| Display | **1080p** recommended when the same GPU runs the desktop and models | 4K desktop sessions burn VRAM that MarvinOS needs for models. |

**Thin clients** (no suitable GPU): pair to a full provider. Setup selects thin
mode automatically when CUDA/VRAM are insufficient; override with
`MARVINOS_MODE=thin` or `MARVINOS_MODE=full`.

## Features

- Local LLM inference (Ollama; no cloud required)
- GPU acceleration when NVIDIA is available
- GNOME Chat + Files desktop clients + MarvinOS Settings + Fleet Controls + Web Console
- `marvinos` command center (`health`, `snapshot`, `peer`, `update`, `disk`, `diagnose`, `setup`)
- Snapshot before system updates (`sudo marvinos update`)
- Files **Disk space** and **Update**, plus Chat host diagnosis for a failed service
- Files **Check file system health**: ext4 and newer filesystem checks, plus a `/home` RAG catch-up
- Whisper ASR and Piper / espeak-ng TTS
- RAG over indexed files (Qdrant + FTS)
- Optional remote Ollama workers (`Docker Extras/LLMWorker`) for extra GPUs

## Install

### Option A — from this source tree

```bash
sudo ./setup.sh
# same as:
sudo bash native/bin/setup-native.sh
```

### Option B — Debian package (recommended on a machine you will keep)

Installing the package only places apps and stack files. You still must run
**`sudo marvinos-setup`** once to configure the host (GPU/driver, systemd units,
models, and `marvinos.target`). Apt upgrades later restart the stack; they do
not re-run full setup unless gated.

**Apt repo (GitHub Pages)** — once published, upgrades are normal Debian updates:

```bash
curl -fsSL https://marvinos-online.github.io/MarvinOS-AIFS/marvinos-aifs.gpg \
  | sudo tee /usr/share/keyrings/marvinos-aifs.gpg >/dev/null
echo 'deb [signed-by=/usr/share/keyrings/marvinos-aifs.gpg] https://marvinos-online.github.io/MarvinOS-AIFS stable main' \
  | sudo tee /etc/apt/sources.list.d/marvinos-aifs.list
sudo apt update
sudo apt install marvinos-desktop
sudo marvinos-setup
```

Later: `sudo apt update && sudo apt upgrade` (or unattended-upgrades with origin
`MarvinOS-AIFS`). The package also seeds this apt source on install.

**Prebuilt `.deb`** (GitHub Releases — ISO / offline / first publish):

```bash
# Pick the .deb asset from:
#   https://github.com/MarvinOS-online/MarvinOS-AIFS/releases
curl -fsSL -o marvinos-desktop.deb \
  'https://github.com/MarvinOS-online/MarvinOS-AIFS/releases/download/v2026.12.26.1605/marvinos-desktop_2026.12.26.1605_amd64.deb'
sudo apt install ./marvinos-desktop.deb
sudo marvinos-setup
```

Or build from this tree:

```bash
./packaging/marvinos-desktop/build-deb.sh
sudo apt install ./dist/marvinos-desktop_*_amd64.deb
sudo marvinos-setup
```

Use **`apt install ./…deb`**, not bare `dpkg -i` (so dependencies resolve). The
`dist/` folder is gitignored; Release assets remain the ISO/manual installers.
Apt publishing: see [`packaging/marvinos-desktop/apt/README.md`](packaging/marvinos-desktop/apt/README.md).

### WARNING — NVIDIA driver / CUDA

`marvinos-setup` may **install or replace the NVIDIA driver** (and the matching CUDA
level) so Ollama can use your GPUs. That can:

- Blacklist `nouveau`
- Purge conflicting distro NVIDIA packages
- Install a proprietary NVIDIA `.run` driver (Maxwell / Pascal / Volta → R570–R580) **or**
  add NVIDIA’s CUDA apt repo and install `nvidia-open` (Turing and newer / Blackwell)
- Require a **reboot** (and sometimes a second `sudo marvinos-setup` after reboot)

Before changing anything, setup writes a snapshot under
`/var/lib/marvinos/nvidia-driver-backup/`. Uninstall (`apt remove` / `apt purge`)
best-effort restores that previous driver; you can also run:

```bash
sudo marvinos-restore-nvidia-driver
```

Have SSH or a text console available if this GPU is also your display. Skip driver
changes with `MARVINOS_SKIP_DRIVER_CHECK=1` or `MARVINOS_FORCE_DEVICE=cpu`.

Non-interactive setup (accept NVIDIA install/downgrade prompts):

```bash
sudo marvinos-setup -y
# same as: sudo marvinos-setup --yes
# or:      sudo MARVINOS_ASSUME_YES=1 marvinos-setup
```

Reboot when setup finishes (also after a mid-setup NVIDIA driver change):

```bash
sudo marvinos-setup -y -r
# or: sudo marvinos-setup --yes --reboot
```

`-y` alone does **not** reboot. First-boot installers often use `@reboot` cron with
`-y -r`; if the driver was replaced, setup reboots early and must run again on
the next boot until it completes the stack.

Force CPU Whisper when there is no usable NVIDIA GPU:

```bash
sudo MARVINOS_FORCE_DEVICE=cpu marvinos-setup
```

Thin client explicitly:

```bash
sudo MARVINOS_MODE=thin marvinos-setup
```

After setup:

- Desktop: **MarvinOS Chat** / **MarvinOS Files** (or `marvinos-chat` / `marvinos-files`)
- Command center: `marvinos health`, `marvinos disk`, `marvinos snapshot list`, `marvinos diagnose`
- Updates: `sudo marvinos update` takes a snapshot, then installs package updates
- Web Console: `https://<this-host>:8444/` (PAM login). Port `8443` is the peer gateway.
- Stack units: `systemctl status marvinos.target`

### What setup does

- Checks / installs a CUDA-capable NVIDIA driver for the GPUs present (see warning above)
- Installs/refreshes systemd units under the MarvinOS stack
- Creates `/etc/marvinos/system.env` from `native/env/system.env.template`
- Pulls **only** the Ollama models listed in `native/env/ollama-models.txt`
- Starts File API, indexers, Qdrant, Whisper, TTS, desktop agent, etc. (full mode)

## Models

| Model | Role |
|---|---|
| `qwen2.5:1.5b` | Summaries, ranking |
| `qwen2.5:7b` | Ask/chat (≥12 GiB GPU floor) |
| `qwen3-embedding:0.6b` | Embeddings |
| `qwen3-vl:4b` | Vision |

Also: Whisper `small`, Piper voice via `MARVINOS_PIPER_MODEL`.

To change models: edit `native/env/ollama-models.txt` and matching variables in
`/etc/marvinos/system.env`, then `sudo marvinos-setup`.

## Local endpoints (after install)

| Service | Address |
|---|---|
| File API | `unix:///run/marvinos/file-api.sock` |
| Whisper | `http://127.0.0.1:9000` (apps use File API `/whisper`) |
| TTS | `http://127.0.0.1:8000` (apps use File API `/tts`) |
| Ollama | `http://127.0.0.1:11434` (apps use File API `/llm`) |
| Desktop agent | `http://127.0.0.1:8765` |

```bash
curl --unix-socket /run/marvinos/file-api.sock http://localhost/health
```

Local apps should call File API for search, Ask, Chat sessions, models, vision, and speech.
See [`docs/file-api.md`](docs/file-api.md) for the route families, then
[`docs/file-api-local-integration.md`](docs/file-api-local-integration.md),
[`docs/file-api-chat.md`](docs/file-api-chat.md), and
[`docs/file-api-capability.md`](docs/file-api-capability.md). Remote
browsers use the Web Console on 8444 after PAM login.

## Fleet Group GPU offload

On a **thick host**: start a Fleet Group, then invite the other machine from Fleet Controls or:

```bash
sudo marvinos-peer fleet init
sudo marvinos-peer fleet invite --name <client>
```

On the **joining host**:

```bash
sudo marvinos-peer fleet join https://<thick-host>:8443 --code <CODE>
```

The joining host reports thin or thick from its own mode.

Remote worker images (optional): see `Docker Extras/LLMWorker/README.md`.
There is **no** local Docker Compose bring-up for the primary stack.

## Wipe indexes and rescan

```bash
sudo ./purge-index.sh
```

## Uninstall

```bash
sudo apt remove marvinos-desktop
# or: sudo apt purge marvinos-desktop
```

If `marvinos-setup` replaced your NVIDIA driver, uninstall runs
`marvinos-restore-nvidia-driver` from the snapshot under
`/var/lib/marvinos/nvidia-driver-backup/` (best-effort) and then **reboot**.
While the package is still installed you can restore without uninstalling:

```bash
sudo marvinos-restore-nvidia-driver
```

## License / use

MarvinOS-authored software is licensed under the **GNU Affero General Public
License v3 (AGPLv3)** — see [`LICENSE`](LICENSE). A separate hardware/software
risk disclaimer is in [`AS-IS.txt`](AS-IS.txt). Third-party components keep their
own licenses. Selling support is allowed; commercial use without support is
allowed.

Review networking and TLS before any exposure beyond your LAN.
