# Notes for coding agents (MarvinOS-AIFS)

## Product organization (two repos + umbrella)

MarvinOS is **not** a monorepo. This tree is the **AIFS** app/stack package only.

| Layer | Repo |
|---|---|
| Umbrella (map + pin matrix) | [MarvinOS-online/MarvinOS](https://github.com/MarvinOS-online/MarvinOS) |
| **This repo (AIFS)** | [MarvinOS-online/MarvinOS-AIFS](https://github.com/MarvinOS-online/MarvinOS-AIFS) |
| ISO installer | [MarvinOS-online/MarvinOS-ISO](https://github.com/MarvinOS-online/MarvinOS-ISO) |

**Ownership**

1. **AIFS ships** `marvinos-desktop` (build `.deb`, GitHub Release → apt-on-Pages).
2. **ISO pins/stages** that `.deb` and the offline plant; ISO agents must **not** edit AIFS sources or replace the `.deb` unless the user asks.
3. When this repo changes **setup contracts** (offline layout, setup exit codes, license ship paths), bump the ISO pin (`config.env` `MARVINOS_AIFS_RELEASE_TAG`) **and** update umbrella [RELEASES.md](https://github.com/MarvinOS-online/MarvinOS/blob/main/RELEASES.md).
4. **Apt stays here:** `https://marvinos-online.github.io/MarvinOS-AIFS/` — do not move the updater to the umbrella or ISO repo.

Canonical offline consume paths: [`native/bin/offline-bundle-paths.sh`](native/bin/offline-bundle-paths.sh). Contract index: [umbrella OFFLINE_LAYOUT](https://github.com/MarvinOS-online/MarvinOS/blob/main/contracts/OFFLINE_LAYOUT.md).

People installing MarvinOS should follow [`readme.MD`](readme.MD). Keep published docs generic: no lab host names, LAN addresses, or developer home paths.

## Setup exit codes

`/usr/bin/marvinos-setup` execs `setup-native.sh`. Wrappers must honor:

| Exit | Meaning |
|---|---|
| 0 | Setup finished (stack configured) |
| 10 | NVIDIA driver changed — reboot, then re-run `marvinos-setup` |
| other non-zero | Failure |

On the reboot-required path, setup also prints `MARVINOS_REBOOT_REQUIRED=1`.

## Apt updates (GitHub Pages)

Installed hosts get `marvinos-desktop` updates via a signed apt repo on Pages:

- URL: `https://marvinos-online.github.io/MarvinOS-AIFS/`
- Suite: `stable` / `main`
- Workflow: [`.github/workflows/publish-apt.yml`](.github/workflows/publish-apt.yml) on Release
- Docs/secrets: [`packaging/marvinos-desktop/apt/README.md`](packaging/marvinos-desktop/apt/README.md)
- Package ≥ **2026.12.12.1114** ships keyring + `/etc/apt/sources.list.d/marvinos-aifs.list`
- ISO / first install still pins a GitHub Release `.deb` into the squashfs; apt is for ongoing upgrades

**Ops:** Actions secret `AIFS_APT_GPG_PRIVATE_KEY` + variable `AIFS_APT_GPG_KEY_ID`;
Pages source = GitHub Actions. Verify:
`curl -fsSIL https://marvinos-online.github.io/MarvinOS-AIFS/dists/stable/Release`

ISO first install:

1. Stage/pin the current stable `marvinos-desktop` Release.
2. Leave `marvinos-aifs.list` enabled in live + installed images.
3. Keep installing from the staged Release `.deb` (do not switch the plant to `apt install marvinos-desktop` from Pages).

## Offline prefer-local contract (AIFS consume paths)

AIFS prefers planted offline assets before any network fetch. Online installs
are unchanged: missing plant → same curl/pip/ollama install.sh paths as before.

**Search roots** (`native/bin/offline-bundle-paths.sh`), in order:

1. `$MARVINOS_OFFLINE_BUNDLE` (explicit override)
2. `/usr/share/marvinos/offline`
3. `/var/lib/marvinos/offline`
4. `$MARVINOS_DATA_ROOT/offline` (default `/opt/MarvinOS_Data/offline`)
5. `/var/cache/marvinos/offline`

**Layout for ISO `marvinos-offline/` → plant into one of those roots:**

- **Ollama (full runtime — bin alone is NOT enough):**
  - Preferred: `ollama/ollama-linux-amd64.tar.zst` (upstream CUDA amd64 archive; also `.tgz` / `.tar.gz`)
  - Or unpacked: `ollama/bin/ollama` **and** `ollama/lib/ollama/llama-server` (+ CUDA libs under that tree)
  - Bare `ollama/bin/ollama` without `lib/ollama` installs a broken stack: `/api/tags` works but
    embeddings/generate return 500 (`llama-server binary not found`). `install-systemd.sh`
    refuses bare-bin plants and repairs incomplete installs on re-setup.
- `qdrant/qdrant` — binary; or `qdrant/qdrant-*.tar.gz` (upstream release layout with `./qdrant`)
- `pip-wheels/*.whl` — venv deps + `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` for Whisper CUDA
  (stage this exact dirname — **not** `wheels/`). Include `setuptools>=68`, `wheel`,
  `build`, `pyproject_hooks`, and `piper-tts`.
- `vision/yunet.onnx`, `vision/sface.onnx`, `vision/clip_vision.onnx`
- `whisper/models--Systran--faster-whisper-small/` — HuggingFace cache tree
- `nvidia/debs/` — full `nvidia-open` closure, not a handful of meta packages.
  Required: `nvidia-open`, `nvidia-kernel-open-dkms`, `firmware-nvidia-gsp` or
  `nvidia-firmware`, `nvidia-installer-cleanup` or `nvidia-kernel-support` (**not both**;
  they conflict), and `libcuda1` or `libnvidia-compute`. ISO plants this under
  `/var/cache/marvinos/nvidia/debs/`.
- `licenses/` — AGPL, AS-IS, NVIDIA driver + CUDA/cuDNN EULAs, third-party NOTICE (ISO stages;
  AIFS ships AGPL + AS-IS texts in the `.deb` for `file://` / plant)

**Existing ISO plant (keep compatible):**

- Ollama **models** → `/var/lib/marvinos/ollama/models` (+ DATA_ROOT mirror)
- NVIDIA proprietary `.run` → `/var/cache/marvinos/nvidia/`
- Piper voices → `/opt/MarvinOS_Data/openedai-speech`

**Consume sites (this tree):**

- `install-systemd.sh` — Ollama **full runtime** (bin + `lib/ollama`), Qdrant binary, pip (+ CUDA wheels), Whisper cache
- `bootstrap-venv.sh` — pip via `marvinos_pip_install` (offline `--no-index` then network)
- `fetch-vision-models.sh` — copy ONNX from plant before curl
- `setup-native.sh` — prefers planted Ollama **models** before `ollama pull`
- `ensure-nvidia-driver.sh` — prefers planted `nvidia/debs` before CUDA-repo curl

Offline setup must not hard-fail when GitHub Pages is unreachable. Setup
`apt-get update` uses `marvinos_apt_update_soft`, which temporarily ignores
`marvinos-aifs.list`. Runtime and build prereqs skip apt when packages are
already installed. Offline pip uses `--no-index` first; the network fallback
uses `--retries 0 --timeout 5`. `MARVINOS_PIP_OFFLINE=1` skips the network
entirely.

Host IP lookup in `install-systemd.sh` and `setup-native.sh` must not abort
setup when there is no default route (`ip route get` can exit 2 offline).

## Licensing — AGPLv3 + AS-IS

**MarvinOS-authored** software in this tree (AIFS / `marvinos-desktop`) is licensed under
the **GNU Affero General Public License v3 (AGPLv3)**. Selling support is allowed;
commercial use without a support contract is allowed.

The **installer ISO is a multi-license aggregate**: Debian packages, NVIDIA proprietary
components, Ollama (MIT), Qdrant (Apache-2.0), non-free firmware/microcode, and other
third-party blobs keep their own licenses. Do **not** describe the whole ISO as
AGPL-only — only MarvinOS-authored components are AGPLv3.

**Required legal texts (ship in-repo and in the `.deb` / ISO):**

1. **AGPLv3** — full license text (`LICENSE` / `COPYING`).
2. **AS-IS notice** — warranty disclaimer and liability limitation covering
   software *and* hardware risk (driver install/replace, disk encryption,
   data loss, brick risk). Keep this as a separate notice alongside AGPLv3
   (AGPL already has warranty text; the AS-IS notice makes hardware risk
   explicit for installers).

**Calamares / first-install UI (ISO agent owns the page; AIFS supplies MarvinOS texts):**

Stock Calamares: **one** global accept checkbox covering all listed entries
(starts **unchecked**; Next disabled until checked). Do **not** require
per-license checkboxes.

Required **entries** (texts; `required: true`):

1. MarvinOS **AGPLv3**
2. MarvinOS **AS-IS** / hardware-risk notice
3. **NVIDIA Driver** EULA (existing; proprietary `.run` / driver — not a substitute for #4)
4. **NVIDIA CUDA / cuDNN redistributable** EULA (required because the ISO/offline plant
   ships Whisper `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` runtime wheels; driver EULA
   ≠ CUDA toolkit/runtime redistributable terms)

Optional (non-required) Calamares entry for third-party open-source notices (Ollama,
Qdrant, YuNet, SFace, CLIP, pip METADATA, etc.) is fine; microcode/firmware stay on
Debian package copyrights.

**AIFS ship paths (in the `.deb` / installed system):**

- `/usr/share/marvinos/licenses/AGPLv3.txt`
- `/usr/share/marvinos/licenses/AS-IS.txt`
- Also under `/usr/share/doc/marvinos-desktop/` (`copyright` → AGPL-3.0-or-later)

Calamares may `file:///usr/share/marvinos/licenses/AGPLv3.txt` and
`file:///usr/share/marvinos/licenses/AS-IS.txt` (or copy into ISO
`licenses/` on plant).

## NVIDIA driver / Secure Boot

A GPU host must not finish setup as thin just because the NVIDIA driver failed.
Offline `nvidia/debs/` must be the full `nvidia-open` closure. Unpacked driver
packages are not “driver OK”. After the driver is installed, setup removes the
Calamares `nvidia*` GRUB blacklist. ISO auto-setup treats a failed driver
install as failure, not as a successful thin client.

Secure Boot hosts queue the DKMS MOK and require enrollment before the driver
is treated as live. The MokManager password is always `MarvinOS` and must be
shown on the installer console before reboot.

- Treat MOK enrollment as true only when `mokutil --test-key` reports
  `already enrolled`. A zero exit from `mokutil --test-key` is not enrollment.
- On Secure Boot, sign the Pascal/legacy NVIDIA `.run` with the DKMS MOK
  (`--module-signing-secret-key`, `--module-signing-public-key`,
  `--skip-module-load`) before load, then queue `mokutil --import` and exit 10.
- After a successful enroll, remove `/var/lib/marvinos/mok-enroll-required`.
- Keep exit 10 only when a reboot can actually change the result.

Driver install/replace must not stop `marvinos-setup-firstboot.service` or SSH.
Restart remaining MarvinOS services after the driver change. Still stop
`ollama*` / `nvidia-persistenced*` / `nvidia-powerd*` while the driver is
replaced.

## Fleet files and replica search

`marvinos-peer-gateway` runs as `marvinos`. Fleet init/invite must persist
gateway-readable/writable modes:

- `/etc/marvinos/fleet` → `root:marvinos` `2770`
- `/etc/marvinos/fleet/ca.key` → group-readable by `marvinos` (`660`)
- `/etc/marvinos/peers.json` → group-readable by `marvinos` (`660`)

Setup must also make `/var/lib/marvinos/indexer` and `replicas/` usable by both
the gateway and file-api. Do not swallow replica/search permission errors.

## Current stable package

The current stable package is **`marvinos-desktop_2026.12.19.1420`**
(`v2026.12.19.1420`). Day-2 upgrades come from the AIFS Pages apt repo after
that Release is published. Attach every `.deb` that should stay upgradable to
an AIFS Release; the apt workflow publishes the newest version of each package
name found on those Releases. The ISO agent still pins and stages this `.deb`
for the next installer image.

## Future — Files-app btrfs snapshots + `/boot` archive

**Deferred.** Full plan saved at
[`docs/plans/snapshot-implementation.md`](docs/plans/snapshot-implementation.md)
(“snapshot implementation”). **Do not implement now.**

**Before scheduling this work:** finish installer readiness; stand up a LUKS+btrfs
MarvinOS peer; reinstall development hosts whose disk layout does not match
the installer.

Summary below retained for quick scan; **canonical detail is the plan doc**.

### Storage / rescue (v1 decisions)

- Layout stays: plain **ext4** `/boot`, **btrfs** on LUKS `/`, FAT **ESP**
  (`/boot/efi`). **v1 includes ESP:** archive ESP contents with the same
  pre-snapshot pass as `/boot` (compressed onto btrfs; restore writes back to
  the FAT ESP).
- **Snapshot the whole OS root** — installer default is one LUKS+btrfs `/` (no
  separate data partitions). Snapshot that entire root filesystem tree (plus
  paired `/boot` + ESP archives). Thin clients included once installed via the
  same installer (same layout).
- **Before** each root snapshot: compressed archives of ext4 `/boot` **and**
  ESP → store on btrfs; **then** take the btrfs snapshot.
- **At rest:** local snapshot material on `/` is covered by existing **LUKS**
  volume encryption by default.
- **Off-host copies (v1):** **only to another MarvinOS peer**, and that peer
  **must have LUKS** on its snapshot-capable root (reject / hide non-LUKS
  peers). UI destination = **pick the peer** (no free-form SCP host, no
  “other disk” picker in v1). Transport/path/layout behind the scenes can use
  the existing peer channel + secrets store; implementer chooses details.
  Sends remain **full** + **incremental** (`btrfs send` / `-p`) for root, with
  matching full `/boot`+ESP archives.
- **Space policy:** user-configurable max space for snapshots (quota on the
  snapshot store). **Default 25%** of the btrfs volume (or usable root space —
  exact denominator at implement time). Enforce before create/send; surface
  clear errors when over budget; pruning respects the cap.
- **Checksums (v1):** checksum paired archives and outbound full/incremental
  payloads; verify on restore and after send where practical.
- **Incremental restore (v1):** restoring a **root** incremental chain requires
  the **full baseline + every incremental in order**. UI only offers restore
  targets with a complete chain; broken chains → re-base with a new full (no
  silent partial restore).
- **Incremental mechanics (decided):**
  - **`/boot` + ESP:** always a **full** compressed archive each snapshot —
    partitions are small; no delta/tar incremental complexity.
  - **Root (btrfs) off-host send:** **full** + **incremental** via `btrfs send`
    / `btrfs send -p` (and receive on the other side). Local snapshot create
    remains a normal btrfs subvolume snapshot.
- ISO later owns live-media **rescue**: unlock LUKS → restore snapshot →
  extract matching `/boot` + ESP archives.

### Files app + Web Console UI (desktop is source of truth; keep parity)

**Rename prefs entry:** ☰ **Connection…** → **GPU / Peers…** in Files and Web
Console (same dialog; title matches).

**Top-level Snapshots control:** header button **Snapshots** next to **Failed
queue**, **Drive health**, **Check file system health**, **Ops insights**,
**Pause indexing** (and ☰ menu).
**If root is not btrfs:** detect and **gray out** the button (tooltip explains);
do not error on click. Thin clients with btrfs stay enabled.

One dialog — **all** snapshot controls (~**960×640** default, resizable; Web
modal similar min-width):

- Schedule + retention; space cap (default 25%)
- Manage local snapshots (list / select / delete / prune / comments)
- Manage copies on **peers** (full vs incremental chain, prune, re-base)
- Create now; send full or incremental to a **selected LUKS peer**
- Restore from selected snapshot when chain is complete (local or from peer)
- Progress / errors; checksum verify status

Do not scatter into other top-level buttons. Web Console: same Snapshots button
+ GPU/Peers rename + same modal controls.
