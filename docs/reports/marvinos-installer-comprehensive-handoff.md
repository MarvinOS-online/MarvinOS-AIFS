# MarvinOS Dual-Codebase Comprehensive Handoff

**Audience:** another AI / engineer taking over either ISO or AIFS work  
**Date:** 2026-12-12  
**Repos (sibling trees on the build host):**

| Path | Public GitHub | Role |
|---|---|---|
| `/home/john/john's playland/fitlab-core-main/` | [MarvinOS-online/MarvinOS-AIFS](https://github.com/MarvinOS-online/MarvinOS-AIFS) | Application + `marvinos-desktop` Debian package (stack, GNOME apps, Web Console, setup) |
| `/home/john/john's playland/MarvinOS/` | live ISO repo | Debian Trixie live-build + Calamares installer that **stages** the AIFS `.deb` |

**Ownership rule:** ISO agents must **not** edit AIFS sources or rebuild/replace the `.deb` unless the user asks. AIFS agents ship the package; ISO agents pin/stage it. Coordinate on Release tags.

**Current ISO plan in flight:** `.cursor/plans/offline_iso_full_bundle_e81971d4.plan.md` (Wave 3 offline e2e **in_progress**).  
**Deferred AIFS+ISO product plan:** `fitlab-core-main/docs/plans/snapshot-implementation.md` — **do not implement now**.

This document is meant to be **self-contained enough to hand to another model**. Prefer reading the linked canonical files for verbatim policy; this report consolidates architecture, contracts, doc indexes, and how the pieces fit.

---

# Part A — Documentation inventory

## A.1 AIFS (`fitlab-core-main`) — docs and agent rules

| Path | What it is |
|---|---|
| [`AGENTS.md`](../../AGENTS.md) | **Primary agent notebook.** ISO↔AIFS handoffs (exit-10, grant-desktop same-file, apt Pages, offline prefer-local Tasks A–E, licensing AGPLv3+AS-IS, deferred snapshots). Read first in this repo. |
| [`readme.MD`](../../readme.MD) | User-facing product README: hardware baseline, install (source / apt / Release `.deb`), NVIDIA warning, models table, local endpoints, peer CLI, uninstall, license. |
| [`LICENSE`](../../LICENSE) | Full AGPLv3 text (MarvinOS-authored software). |
| [`AS-IS.txt`](../../AS-IS.txt) | Separate warranty / hardware-risk disclaimer for installers. |
| [`docs/CHANGES.md`](../CHANGES.md) | Stack evolution notes: Docker Compose removed; native systemd only; apt Pages behavior; model defaults; Piper voice licensing cleanup. |
| [`docs/fleet-mesh-design.md`](../fleet-mesh-design.md) | **Shipped / near-term** multi-link peer mesh: `peer-links.json`, directional links, Chat+Files Fleet UI, CLI `marvinos-peer links`, open gaps (Whisper/TTS still primary-only, etc.). |
| [`docs/fleet-cluster-plan.md`](../fleet-cluster-plan.md) | **Future** true fleet group: Fleet CA + signed roster, lightest-node `FleetRouter`, SQLite/RAG replication, namespaced fleet search. Larger than current mesh. |
| [`docs/plans/snapshot-implementation.md`](../plans/snapshot-implementation.md) | **Deferred** btrfs snapshots + `/boot`/ESP archives + LUKS-peer off-host; Files/Web UI; ISO rescue later. |
| [`docs/ask-mode-eval-report.md`](../ask-mode-eval-report.md) | Ask/RAG eval report (+ companion JSON score/metric/raw files). |
| [`packaging/marvinos-desktop/apt/README.md`](../../packaging/marvinos-desktop/apt/README.md) | Apt-on-Pages: secrets, publish workflow, client bootstrap. |
| [`desktop_agent/README.md`](../../desktop_agent/README.md) | Local `xdg-open` agent on `:8765`. |
| [`Docker Extras/LLMWorker/README.md`](../../Docker%20Extras/LLMWorker/README.md) + `DEPLOY.md` | Optional **remote** Ollama GPU worker images (not primary-host Compose). |
| `.cursor/rules/web-desktop-parity.mdc` | Desktop GNOME apps = source of truth; Web Console must stay in exact parity. |
| `.cursor/rules/target-host.mdc` | Fleet host table (omen, p100, minibox, Blackbox), SSH `loki`, reboot/LUKS/Tang rules, deploy via DNS/static IP. |
| `.cursor/rules/desktop-deb-package.mdc` | Always rebuild `.deb` after packaging changes; publish Release + update readme pin; local `apt install` path. |

## A.2 ISO (`MarvinOS/`) — docs and agent rules

| Path | What it is |
|---|---|
| [`AGENTS.md`](../../../MarvinOS/AGENTS.md) | **Primary ISO agent notebook.** Deb resolution, two-layer install, three-reboot auto-setup, apt pin vs Pages, e2e incident log (exit-10, TERM/phase, grant-desktop, offline plant `${ROOT}` skip, keyboard/OCR pitfalls), ownership, licensing checkboxes, deferred snapshots pointer. |
| [`docs/README.md`](../../../MarvinOS/docs/README.md) | Index of **vendor offline docs** — hard rule: read before changing Calamares/initramfs/LUKS/QMP. |
| `docs/calamares/` | Upstream Calamares deploy/LUKS/test guides + sample `modules/*.conf` (especially `initramfs.conf`, `shellprocess.conf`, `docs-deploy-luks.txt`). |
| `docs/qemu-qmp/` | QMP / monitor reference for Proxmox/QEMU e2e automation. |
| [`CREDITS.md`](../../../MarvinOS/CREDITS.md) (+ chroot copy) | Third-party credits for branding. |
| `artwork/README.md` | Branding assets. |
| `.cursor/skills/marvinos-vm-testing/SKILL.md` | How to drive Calamares/e2e (keyboard-first; Tab/Space licenses; never Alt+C on partition Encrypt mnemonic). |
| Current plan | `~/.cursor/plans/offline_iso_full_bundle_e81971d4.plan.md` |

## A.3 This report

Canonical copy: `fitlab-core-main/docs/reports/marvinos-installer-comprehensive-handoff.md`  
Mirror: `MarvinOS/docs/reports/marvinos-installer-comprehensive-handoff.md`

---

# Part B — Product overview (what MarvinOS is)

Self-hosted, GPU-capable AI for home/lab: local LLMs (Ollama), file indexing + RAG (SQLite FTS + Qdrant), vision, Whisper ASR, Piper/espeak TTS, GNOME **Chat** + **Files** clients, a **Web Console** on `:8444` (PAM), and a peer gateway on `:8443`.

- **Not** hardened for public internet exposure.  
- **Primary runtime:** native **systemd** (`marvinos.target`), **not** Docker on the main host.  
- Persistent data: `/opt/MarvinOS_Data` (models, indexes, config) so package rebuilds keep content.  
- DBs typically under `/var/lib/marvinos/indexer`.  
- **Full / provider** vs **thin client** modes (auto from CUDA + total VRAM ≥ 12000 MiB, or `MARVINOS_MODE=`).

### Hardware baseline (full node)

| Resource | Minimum | Notes |
|---|---|---|
| GPU | **12 GiB** VRAM | 8 GiB too tight for concurrent desktop + Ollama + vision/RAG |
| CPU | **6 cores** | |
| OS | **Debian 13 (Trixie) amd64** | systemd; OpenSSL 3.5+ for PQ TLS defaults |
| Display | 1080p recommended if same GPU drives desktop | |

### Models (canonical list `native/env/ollama-models.txt`)

| Model | Role |
|---|---|
| `qwen2.5:1.5b` | Summaries, ranking |
| `qwen2.5:7b` | Ask/chat |
| `qwen3-embedding:0.6b` | Embeddings |
| `qwen3-vl:4b` | Vision |

Also: Whisper `small`; Piper `en_US-libritts-high` (CC BY 4.0) via `MARVINOS_PIPER_MODEL`.

### Local endpoints (after setup)

| Service | Address |
|---|---|
| File API | `unix:///run/marvinos/file-api.sock` |
| Whisper | `http://127.0.0.1:9000` |
| TTS | `http://127.0.0.1:8000` |
| Ollama | `http://127.0.0.1:11434` (HTTPS gateway often `:11443` on providers) |
| Desktop agent | `http://127.0.0.1:8765` |
| Web Console | `https://<host>:8444/` |
| Peer gateway | `https://<host>:8443/` |

---

# Part C — AIFS codebase architecture

## C.1 Top-level layout

```
fitlab-core-main/
  AGENTS.md, readme.MD, LICENSE, AS-IS.txt
  desktop/gnome/          # GNOME Files + Chat (source of truth for UI)
  desktop_agent/          # xdg-open helper :8765
  services/
    common/marvinos_common/   # shared library
    file_api/             # main API (UDS) — search, ops, peers, indexing control
    indexer/, rag_indexer/, vision_indexer/, ranker/, context_builder/
    peer_gateway/         # :8443 TLS peer gateway
    web_ui/               # Web Console on :8444 (parity with desktop)
    fleet_sync/           # fleet sync worker
    file_ui/              # legacy/aux UI bits if present
  native/
    bin/                  # setup-native, install-systemd, drivers, offline paths…
    systemd/              # unit templates
    env/                  # system.env.template, ollama-models.txt
  packaging/marvinos-desktop/  # build-deb.sh, apt publish
  Docker Extras/LLMWorker/     # optional remote workers only
  docs/                   # plans, fleet, changes, this report
  dist/                   # gitignored built .deb
```

## C.2 Shared library (`services/common/marvinos_common/`)

Notable modules:

| Module | Role |
|---|---|
| `config.py` | Env / system config resolution, Ollama URLs, modes |
| `db.py` | SQLite schema / FSI DB |
| `peer_links.py` | Multi-link fleet registry (`/etc/marvinos/peer-links.json`) |
| `fleet.py` / `fleet_router.py` / `fleet_roster.py` | Scoring, routing, roster (mesh → future cluster) |
| `ollama_client.py` | Inference client with per-URL tokens |
| `host_power.py` | Est. host power (RAPL CPU + nvidia-smi GPU watts + class estimates for RAM/storage) merged into load lines |
| `rag_concurrency.py` | RAG concurrency / GPU remapping helpers |
| `secrets_store.py` | Secrets for peer/channel use |
| `access.py`, `local_auth.py`, `peercred.py` | Auth / UDS peer cred |
| `ask_grounding.py`, `ask_retrieval_plan.py` | Ask-mode retrieval |
| `sidecar.py` | Sidecar helpers (vision etc.) |

## C.3 Systemd units (`native/systemd/`)

Under `marvinos.target`:

- `marvinos-file-api`  
- `marvinos-indexer`, `marvinos-rag-indexer`, `marvinos-vision-indexer`, `marvinos-ranker`, `marvinos-context-builder`  
- `marvinos-qdrant`, `marvinos-whisper`, `marvinos-tts`  
- `marvinos-ollama-gpu@` (per-GPU workers)  
- `marvinos-peer-gateway`, `marvinos-web`  
- `marvinos-desktop-agent`, `marvinos-fleet-sync`

Config: `/etc/marvinos/system.env` from `native/env/system.env.template`.

## C.4 Desktop apps (source of truth)

`desktop/gnome/`:

- `files_app.py` — Files: search, indexing controls, failed queue, drive health, ops insights, exclusions, peer/GPU prefs, duplicates, rebuild, pause/resume, clickable workers, file actions  
- `chat_app.py` — Chat/Ask, voice prefs, same Connection/Preferences fleet section  
- Helpers: `peer_prefs.py`, `ollama_prefs.py`, `exclude_prefs.py`, `failed_queue_dialog.py`, `ops_dialog.py`, `drive_health_dialog.py`, `voice_*.py`, `net.py`, `config.py`

**Parity rule:** every Files/Chat setting/dialog/menu must also exist in `services/web_ui/` in the same logical place. Never subtract from desktop unless explicitly a design change.

**Recent UI:** load line shows **“Est. Power Consumption ~N watts”** from `host_power` (all nvidia-smi GPUs + CPU RAPL + class estimates).

## C.5 Setup / packaging scripts (`native/bin/`)

| Script | Role |
|---|---|
| `setup-native.sh` | **`marvinos-setup`** — driver check, prereqs, install-systemd, models, start target. Exit **10** = reboot required. |
| `ensure-nvidia-driver.sh` | Proprietary `.run` (Maxwell/Pascal/Volta → R570–R580) or `nvidia-open`; offline debs first; soft apt for Pages |
| `restore-nvidia-driver.sh` | Restore snapshot from `/var/lib/marvinos/nvidia-driver-backup/` |
| `install-systemd.sh` | Units, Ollama/Qdrant binaries (prefer-local), pip/wheels, Whisper plant |
| `bootstrap-venv.sh` | venv + `marvinos_pip_install` (offline `--no-index` then network) |
| `offline-bundle-paths.sh` | Shared search roots + helpers for offline plant |
| `fetch-vision-models.sh` | ONNX prefer-local then curl |
| `apply-ollama-gpus.sh` | Multi-GPU Ollama worker wiring |
| `health-native.sh` / `start-native.sh` / `stop-native.sh` | Ops helpers |
| `purge-native-index.sh` | Index wipe (also `purge-index.sh` at repo root) |

### `marvinos-setup` exit contract

| Exit | Meaning |
|---|---|
| 0 | Setup finished |
| 10 | NVIDIA driver changed — reboot, re-run (`MARVINOS_REBOOT_REQUIRED=1`) |
| other | Failure |

Flags: `-y` / `--yes` (`MARVINOS_ASSUME_YES`), `-r` / `--reboot`, `MARVINOS_SKIP_DRIVER_CHECK`, `MARVINOS_FORCE_DEVICE=cpu`, `MARVINOS_MODE=thin|full`, `MARVINOS_ALLOW_DRIVER_DOWNGRADE`.

## C.6 Debian package

```bash
./packaging/marvinos-desktop/build-deb.sh
# → dist/marvinos-desktop_<YYYY.MM.DD.HHMM>_amd64.deb
sudo apt install ./dist/marvinos-desktop_*.deb   # not bare dpkg -i
sudo marvinos-setup
```

- Package places apps + `/opt/marvinos` stack files; **does not** fully configure the host until `marvinos-setup`.  
- Apt upgrades: `try-restart marvinos.target`; full setup only if `needs-setup-after-upgrade` / `NEED_SETUP_ON_UPGRADE` markers.  
- Ships licenses under `/usr/share/marvinos/licenses/{AGPLv3,AS-IS}.txt`.  
- Seeds Pages apt list + keyring (≥ **2026.12.12.1114**).  
- Uninstall best-effort restores NVIDIA snapshot then reboot.

### Apt repo (Pages)

- URL: `https://marvinos-online.github.io/MarvinOS-AIFS/` suite `stable` / `main`  
- Workflow: `.github/workflows/publish-apt.yml` on Release  
- Secrets: `AIFS_APT_GPG_PRIVATE_KEY`, variable `AIFS_APT_GPG_KEY_ID`  
- Verify: `curl -fsSIL https://marvinos-online.github.io/MarvinOS-AIFS/dists/stable/Release`

### Publish flow (after packaging commits)

1. Rebuild `.deb`  
2. `gh release create v${VERSION}` with asset  
3. Point `readme.MD` download URL at new asset  
4. Pages apt rebuilds from Release  

## C.7 Offline prefer-local (AIFS consume contract)

**Search roots** (`offline-bundle-paths.sh`), in order:

1. `$MARVINOS_OFFLINE_BUNDLE`  
2. `/usr/share/marvinos/offline`  
3. `/var/lib/marvinos/offline`  
4. `$MARVINOS_DATA_ROOT/offline` (default `/opt/MarvinOS_Data/offline`)  
5. `/var/cache/marvinos/offline`  
(+ `/var/cache/marvinos/nvidia/debs` for open-driver)

**Layout** (ISO `marvinos-offline/` → plant):

- `ollama/` binary or archive + models plant to `/var/lib/marvinos/ollama/models`  
- `qdrant/` binary or tar  
- `pip-wheels/*.whl` (**exact** dirname — not `wheels/`) incl. CUDA Whisper wheels  
- `vision/*.onnx`  
- `whisper/models--Systran--faster-whisper-small/`  
- `nvidia/debs/` + proprietary `.run` under nvidia cache  
- `piper/` voices → `/opt/MarvinOS_Data/openedai-speech`  
- `licenses/`  

**Tasks A–E (2026-12-12) — DONE in deb `2026.12.12.1728`:**

| Task | Result |
|---|---|
| A nvidia-open from planted debs | OK |
| B Pages soft apt (`marvinos_apt_update_soft`) | OK |
| C skip apt if prereqs installed | OK |
| D prefer-local assets | OK |
| E LICENSE + AS-IS + ship | OK |

**Residual (optional):** `apt-get install` of local debs may still try network for missing deps — prefer `--no-download` / full dependency closure in plant for strict offline.

Online fallback when plant missing is preserved.

## C.8 Peer / fleet (current vs future)

**Current (mesh design):**

- Links in `/etc/marvinos/peer-links.json` (directional, independent).  
- CLI: `marvinos-peer allow|join|links|use|unlink` (`join --gpu-only` for extra GPUs without overwriting primary).  
- Thin client primary provider still owns Qdrant/Whisper/TTS.  
- UI: Files + Chat Connection/Preferences Fleet section; Web same.  
- Scoring: `fleet.rank_ollama_urls`, fair-share / 429 Retry-After.

**Future (cluster plan):** Fleet CA, signed roster, SQL+RAG replica sync, `FleetRouter` for all workloads, “This Machine” vs “All Fleet Hosts” search — see `docs/fleet-cluster-plan.md`. Not the current ship target for installer work.

**Pairing examples:**

```bash
# On provider:
sudo marvinos-peer allow --name minibox --host <provider>
# On thin:
sudo marvinos-peer join https://10.9.0.132:8443 --code <CODE>   # Blackbox static IP
```

## C.9 Licensing (AIFS)

- MarvinOS-authored: **AGPLv3** + separate **AS-IS**.  
- ISO is a **multi-license aggregate** (Debian, NVIDIA, Ollama MIT, Qdrant Apache-2.0, firmware, etc.) — do not call the whole ISO “AGPL-only”.  
- Calamares needs **four required** accepts: AGPL, AS-IS, NVIDIA Driver EULA, NVIDIA CUDA/cuDNN redistributable EULA (+ optional third-party notices).

---

# Part D — ISO codebase architecture

## D.1 What “install” means (two layers)

1. **Calamares** — Debian on disk + preinstalled `marvinos-desktop` from squashfs. Does **not** finish Ollama/Qdrant/indexers.  
2. **First-boot auto-setup** — `marvinos-auto-setup` → `marvinos-setup` (driver, stack, models). Holds GDM until **third reboot**, then login.

## D.2 Build pipeline

```bash
./build.sh prepare     # scripts/prepare-installer.sh
./build.sh configure   # + configure-live-build.sh
./build.sh iso         # sudo lb build → out/MarvinOS-*.iso
./build.sh clean
```

- Spaces in path → bind-mount to `/var/tmp/marvinos-build` (or `MARVINOS_BUILD_ROOT`).  
- After success: `scp` ISO → Proxmox `root@10.9.0.54:/var/lib/vz/template/iso/` (keep one; `MARVINOS_ISO_SCP_TARGET`).  
- **Always clean-rebuild ISO after installer changes** before stopping.

### Prepare: deb resolution order

1. Newest `../fitlab-core-main/dist/marvinos-desktop_*_amd64.deb`  
2. Else `vendor/marvinos-desktop.deb`  
3. Else GitHub Release (`gh` / `MARVINOS_AIFS_DEB_URL` / tag)

Stages into chroot packages dir + generates `0930-install-marvinos-desktop.hook.chroot`. Runs `stage-offline-bundle.sh` unless skipped. Pages list left **enabled** (no longer disabled).

### Offline staging (`stage-offline-bundle.sh`)

→ `vendor/offline/` + `config/includes.binary/marvinos-offline/` (ISO root, **not** squashfs). Layout matches AIFS offline contract. Approximate current sizes: ollama ~9.1G, pip-wheels ~1.5G, nvidia ~471M, whisper ~464M, vision/piper ~373M, qdrant ~100M.

## D.3 Disk layout (Calamares defaults)

| Mount | FS | Size | Encrypt |
|---|---|---|---|
| `/boot/efi` | FAT32 ESP | ~512 MiB | No |
| `/boot` | **ext4** | ~1024 MiB | No (`noEncrypt`) |
| `/` | **btrfs** on **LUKS** | rest | Yes (erase path default) |

`luksGeneration: luks1`. Manual partitioning disabled. Clevis/Tang-ready (plain `/boot` avoids GRUB cryptodisk).

### Critical LUKS / live-build footgun

Debian `live-*` can divert `update-initramfs` so Calamares initramfs job is a **no-op** → empty cryptroot → BusyBox. Mitigations documented in `docs/calamares/` and implemented via:

- `shellprocess@remove-live` — purge live packages; restore real `update-initramfs`  
- `shellprocess@rebuild-initramfs` / `marvinos-rebuild-initramfs`  
- `shellprocess@ensure-crypttab-initramfs` — re-apply `luks,discard,initramfs` on crypttab (Calamares fstab may clear options when `/boot` unencrypted)

**shellprocess `${ROOT}` footgun:** if Calamares leaves `ROOT` undefined, commands containing `${ROOT}` are **silently skipped**. MarvinOS hooks discover `calamares-root-*` themselves (offline-bundle, apply-extras).

## D.4 Calamares sequence

**Show:** welcome → **license** (4 required + optional notices) → locale → keyboard → partition → usersq → packagechooserq (Flathub/Snap/firmware) → summary  

**Exec (selected):** disable-showpw → luks-prep-wipe → partition → mount → unpackfs → … → ensure-crypttab-initramfs → users/DM/network → bootloader → remove-live → marvinos-apply-extras → plymouth/initramfs → rebuild-initramfs → **marvinos-offline-bundle** (late) → unmount  

**Finished:** `finishedq` mandatory reboot countdown; keep media inserted. `/usr/sbin/marvinos-reboot-after-install`.

**License.conf** points at staged `file:///usr/share/calamares/{marvinos-agpl,marvinos-asis,nvidia-eula,nvidia-cuda-eula}/LICENSE` (+ optional third-party).

## D.5 Offline plant at install / first boot

`/usr/sbin/marvinos-install-offline-bundle`:

- Resolves target root (argv / env / find calamares-root / optical)  
- Finds `marvinos-offline/` on medium or planted roots  
- Plants NVIDIA cache, Ollama models (+ DATA_ROOT mirror), Piper, binaries/wheels/vision/whisper/debs/licenses as waves land  
- Marker: `/var/lib/marvinos/offline-bundle-installed`  
- Live install should **fail** if plant required and missing  

`marvinos-auto-setup` also re-plants if medium still attached (`ensure_offline_ollama_models`) before `marvinos-setup`.

## D.6 Three-reboot auto-setup

**Unit:** `marvinos-setup-firstboot.service` → `/usr/sbin/marvinos-auto-setup` **Before** `display-manager.service`.

| Marker | Meaning |
|---|---|
| `/var/lib/marvinos/auto-setup.phase` | first / second / third-reboot |
| `/var/lib/marvinos/needs-setup` | incomplete |
| `/var/lib/marvinos/setup-completed` | done — allow login |
| skip file / cmdline `marvinos.skip_auto_setup=1` | opt out |

**Flow:**

- Live: no-op  
- **First reboot:** install NVIDIA if needed; exit 10 → schedule reboot; TERM handler forces `second-reboot` even if `nvidia-smi` already OK  
- **Second reboot:** continue setup (stack + models); reboot again  
- **Third reboot:** marker present → GDM  

Logs: `/var/log/marvinos-auto-setup.log`, `…-detail.log`.  
Manual: `Finish MarvinOS Setup` / `marvinos-finish-setup`.

### Historical e2e incidents (already fixed — learn from them)

1. AIFS swallowed exit 10 → ISO never rebooted  
2. TERM after exit 10 left phase `first-reboot` because `nvidia_ok`  
3. `grant-desktop-on-login.sh` same-file `install` → setup exit 1 on second reboot  
4. Offline plant skipped due to `${ROOT}` in shellprocess  
5. Keyboard automation: never filter-type layouts; Tab/Space for license checkboxes; Alt+C is Encrypt mnemonic on partition  

## D.7 Key ISO scripts

| Script | Role |
|---|---|
| `marvinos-auto-setup` | Three-reboot orchestrator |
| `marvinos-install-offline-bundle` | Plant offline assets |
| `marvinos-apply-extras` | Flathub/Snap/firmware (must soft-fail offline) |
| `marvinos-ensure-crypttab-initramfs` / `marvinos-rebuild-initramfs` | LUKS bootability |
| `marvinos-remove-live-*` | Strip installer from target |
| `calamares-install-marvinos` | Live launcher |
| `marvinos-finish-setup` | Manual repair |
| `marvinos-reboot-after-install` | Post-Calamares reboot |

## D.8 E2E / Proxmox

- Host: `10.9.0.54`, typically VM100  
- `scripts/e2e-run-and-report.sh` + `e2e-*.py` (QMP, OCR, keyboard-first)  
- Offline e2e: block guest egress MAC; keep ISO attached through auto-setup  
- Reports under `MarvinOS/out/e2e-report-*.txt`

---

# Part E — Plan currently executing (ISO)

**Plan file:** `offline_iso_full_bundle_e81971d4.plan.md`  
**Goal:** Calamares + three-reboot with **no network** and **no hard errors**; branding; four licenses; CREDITS; installer removed from installed menu; Flathub/Snap online-only without failing offline install.

| Todo | Status |
|---|---|
| aifs-handoff / verify-aifs | completed (deb 1728 inspected) |
| stage-plant / firmware harden | completed (Wave 1) |
| licenses-credits-ui / rebrand | completed (Wave 2) |
| **final-offline-e2e** | **in_progress** (Wave 3) |

Wave 3: restage ≥ **2026.12.12.1728**, clean ISO build, offline e2e asserts (plant marker, no bundled-asset network fetches, setup-completed, login, branding, four license accepts). When green: play Mr. Roboto once, stop for human review.

---

# Part F — Deferred plan: snapshots (both repos)

**Canonical:** `fitlab-core-main/docs/plans/snapshot-implementation.md`  
**Do not implement** until installer ready + LUKS+btrfs peer + likely host reinstall.

| Decision | v1 |
|---|---|
| Local | Full archive `/boot` + ESP → then btrfs snapshot of whole LUKS root |
| Space | Default **25%** cap; checksums; gray-out if not btrfs |
| Off-host | **Only** MarvinOS peers with LUKS; pick peer in UI; `btrfs send` ± `-p`; boot/ESP always full archives |
| Restore | Complete incremental chain only; else re-base |
| UI | Top-level **Snapshots** (~960×640); rename Connection… → **GPU / Peers…**; Web parity |
| ISO later | Live rescue: unlock LUKS → restore → extract archives |

---

# Part G — Target hosts (ops)

| Host | SSH | Role | Notes |
|---|---|---|---|
| `omen.marvinos.online` | `loki@…` | Full, GNOME, RTX 3090 | Never reboot/driver without asking; LUKS+Tang; gpu-unlock 2.0 |
| `p100.marvinos.online` | `loki@…` | Full, headless, Tesla P100 | Driver ≤ R580; LUKS+Tang — confirm Tang before reboot |
| `minibox.marvinos.online` | `loki@…` | Thin client | No NVIDIA; pairs to provider |
| Blackbox `10.9.0.132` | local | Full, GTX 1080+970 | Static IP; no DNS; often local build host; ask before reboot |
| Proxmox `10.9.0.54` | root | ISO store + e2e VMs | |

Deploy: build `.deb` → `apt install` on each host → providers `marvinos-setup`; thin `MARVINOS_MODE=thin marvinos-setup`. Use DNS names (or Blackbox static IP), never stale DHCP IPs.

---

# Part H — Coupling contracts (checklist for either agent)

1. **Deb pin:** ISO stages known-good `marvinos-desktop` (≥ **2026.12.12.1728** for offline Tasks A–E + licenses). Prefer local `fitlab-core-main/dist/` then Release.  
2. **Exit 10:** AIFS emits; ISO auto-setup reboots and continues.  
3. **Offline layout:** ISO `stage-offline-bundle` / plant **must** match AIFS `offline-bundle-paths.sh`.  
4. **Apt Pages:** enabled for upgrades; setup paths use soft update so offline does not abort.  
5. **Licenses:** AIFS ships texts in `.deb`; ISO Calamares shows four required checkboxes.  
6. **Partition defaults:** plain ext4 `/boot` + ESP + LUKS btrfs `/` — snapshots plan depends on this; do not change lightly.  
7. **UI parity:** desktop → web for any Files/Chat change.  
8. **Ownership:** ISO does not edit AIFS; AIFS does not silently assume ISO plant without documenting consume paths.

---

# Part I — Suggested reading order for a receiving AI

1. This report (overview)  
2. `fitlab-core-main/AGENTS.md` + `MarvinOS/AGENTS.md`  
3. `fitlab-core-main/readme.MD`  
4. Calamares: `MarvinOS/.../settings.conf`, `partition.conf`, `license.conf` + `docs/calamares/docs-deploy-luks.txt`  
5. `marvinos-auto-setup` + `marvinos-install-offline-bundle`  
6. AIFS: `offline-bundle-paths.sh`, `setup-native.sh`, `ensure-nvidia-driver.sh`, `install-systemd.sh`  
7. `docs/fleet-mesh-design.md` (current peers) vs `docs/fleet-cluster-plan.md` (future)  
8. Current ISO plan `offline_iso_full_bundle_*.plan.md`  
9. Deferred `docs/plans/snapshot-implementation.md`  
10. Cursor rules: web-desktop-parity, target-host, desktop-deb-package  
11. Apt: `packaging/marvinos-desktop/apt/README.md`  
12. E2E skill: `MarvinOS/.cursor/skills/marvinos-vm-testing/SKILL.md`

---

# Part J — Success criteria (offline installer + stack)

User boots live ISO → accepts four licenses → erase disk LUKS+btrfs → leaves media in → three automatic reboots → GDM with MarvinOS branding, no Calamares in menu → prefer-local setup used planted models/binaries/wheels without required network → `marvinos.target` up → later `apt upgrade marvinos-desktop` from Pages. Peer snapshot features wait until that baseline exists on two LUKS hosts.

---

*End of dual-codebase comprehensive handoff.*
