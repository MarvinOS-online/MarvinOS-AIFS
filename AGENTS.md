# Notes for coding agents (MarvinOS-AIFS / fitlab-core-main)

## Product organization (two repos + umbrella)

MarvinOS is **not** a monorepo. This tree is the **AIFS** app/stack package only.

| Layer | Repo | Local path |
|---|---|---|
| Umbrella (map + pin matrix) | [MarvinOS-online/MarvinOS](https://github.com/MarvinOS-online/MarvinOS) | `../MarvinOS-umbrella` |
| **This repo (AIFS)** | [MarvinOS-online/MarvinOS-AIFS](https://github.com/MarvinOS-online/MarvinOS-AIFS) | `.` / `fitlab-core-main` |
| ISO installer | [MarvinOS-online/MarvinOS-ISO](https://github.com/MarvinOS-online/MarvinOS-ISO) | `../MarvinOS` |

**Ownership**

1. **AIFS ships** `marvinos-desktop` (build `.deb`, GitHub Release → apt-on-Pages).
2. **ISO pins/stages** that `.deb` and the offline plant; ISO agents must **not** edit AIFS sources or replace the `.deb` unless the user asks.
3. When this repo changes **setup contracts** (offline layout, setup exit codes, license ship paths), bump the ISO pin (`config.env` `MARVINOS_AIFS_RELEASE_TAG`) **and** update umbrella [RELEASES.md](https://github.com/MarvinOS-online/MarvinOS/blob/main/RELEASES.md).
4. **Apt stays here:** `https://marvinos-online.github.io/MarvinOS-AIFS/` — do not move the updater to the umbrella or ISO repo.

Canonical offline consume paths: [`native/bin/offline-bundle-paths.sh`](native/bin/offline-bundle-paths.sh). Contract index: [umbrella OFFLINE_LAYOUT](https://github.com/MarvinOS-online/MarvinOS/blob/main/contracts/OFFLINE_LAYOUT.md).

## Handoff from MarvinOS ISO agent (2026-12-11) — resolved

### Bug: first-boot stalls after NVIDIA driver “reboot required”

**Root cause (AIFS):** `native/bin/setup-native.sh` `run_driver_check()` caught
`ensure-nvidia-driver.sh` exit **10**, printed the reboot instructions, then
**`exit 0`**. Unattended wrappers (ISO `/usr/sbin/marvinos-auto-setup`) that key
off exit **10** never saw it. Combined with `nvidia-smi` sometimes looking OK
before reboot, first-reboot fell through and never called `schedule_reboot`.

**Fix (this tree):** `run_driver_check` now **`exit 10`** on that path (with or
without `-r`), and prints a machine-readable `MARVINOS_REBOOT_REQUIRED=1` line.
`/usr/bin/marvinos-setup` is `exec` → setup-native, so the code propagates.

**Contract for wrappers:**
| Exit | Meaning |
|---|---|
| 0 | Setup finished (stack configured) |
| 10 | NVIDIA driver changed — reboot, then re-run `marvinos-setup` |
| other non-zero | Failure |

ISO overlay already honors exit 10; rebuild/stage a new `.deb` so the installed
system gets this fix (local build: `dist/marvinos-desktop_*_amd64.deb`).

Contact: MarvinOS live ISO repo (`../MarvinOS/`).

## ISO agent note (2026-12-12) — marvinos-setup exit=1 on second reboot — fixed

ISO 20261212-045810 + marvinos-desktop **2026.12.11.2342**.

`install-systemd.sh` ran `install … grant-desktop-on-login.sh` onto itself when
`STACK_ROOT=/opt/marvinos`, which fails with “are the same file” and aborted
setup (`exit=1`). Auto-setup then left `phase=second-reboot` + `needs-setup`.

**Fix:** only `install` when `STACK_ROOT` ≠ `/opt/marvinos`; otherwise `chmod`
in place (same pattern as `apply-ollama-gpus.sh`). Rebuild/stage a new `.deb`.

## Apt updates (GitHub Pages) — live as of 2026-12-12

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

### For ISO agent (`../MarvinOS/`) — next rebuild

1. Stage/pin `marvinos-desktop` **≥ 2026.12.12.1114** (`v2026.12.12.1114` or newer).
2. In `scripts/prepare-installer.sh` generated `0930-…hook.chroot`, **remove** the
   block that `mv`s `marvinos-aifs.list` → `.disabled` (that was only needed while
   Pages had no `Release` file). Leave the list enabled in live + installed images.
3. Keep installing from the staged Release `.deb` (do not switch the plant to
   `apt install marvinos-desktop` from Pages).
4. Full instructions are in `../MarvinOS/AGENTS.md` under
   “apt update repo live (next ISO rebuild)”.


## ISO agent (2026-12-12) — offline Ollama plant before pull

Edited `native/bin/setup-native.sh`: before restarting Ollama / `ollama pull`,
ensure `OLLAMA_MODELS=/var/lib/marvinos/ollama/models` is populated from
`DATA_ROOT/ollama/models` or `marvinos-install-offline-bundle`, then
`chown ollama:ollama` + 755/644. Please rebuild
`marvinos-desktop_*.deb` so the next ISO can pick it up.

ISO tree also hardens Calamares `marvinos-install-offline-bundle` (find medium /
mount sr0, fail live install if plant misses, mirror to DATA_ROOT, fix ownership).

## Offline prefer-local contract (AIFS consume paths) — 2026-12-12

AIFS now prefers planted offline assets before any network fetch. Online installs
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
    now refuses bare-bin plants and repairs incomplete installs on re-setup.
- `qdrant/qdrant` — binary; or `qdrant/qdrant-*.tar.gz` (upstream release layout with `./qdrant`)
- `pip-wheels/*.whl` — venv deps + `nvidia-cublas-cu12` / `nvidia-cudnn-cu12` for Whisper CUDA
  (ISO will stage this exact dirname — **not** `wheels/`)
- `vision/yunet.onnx`, `vision/sface.onnx`, `vision/clip_vision.onnx`
- `whisper/models--Systran--faster-whisper-small/` — HuggingFace cache tree
- `nvidia/debs/` — full `nvidia-open` closure, not a handful of meta packages.
  Required: `nvidia-open`, `nvidia-kernel-open-dkms`, `firmware-nvidia-gsp` or
  `nvidia-firmware`, `nvidia-installer-cleanup` or `nvidia-kernel-support`, and
  `libcuda1` or `libnvidia-compute`. ISO plants this under
  `/var/cache/marvinos/nvidia/debs/`.
- `licenses/` — AGPL, AS-IS, NVIDIA driver + CUDA/cuDNN EULAs, third-party NOTICE (ISO stages;
  AIFS should ship AGPL + AS-IS texts in the `.deb` for `file://` / plant)

**Existing ISO plant (already works; keep compatible):**

- Ollama **models** → `/var/lib/marvinos/ollama/models` (+ DATA_ROOT mirror)
- NVIDIA proprietary `.run` → `/var/cache/marvinos/nvidia/`
- Piper voices → `/opt/MarvinOS_Data/openedai-speech`

**Consume sites (this tree):**

- `install-systemd.sh` — Ollama **full runtime** (bin + `lib/ollama`), Qdrant binary, pip (+ CUDA wheels), Whisper cache
- `bootstrap-venv.sh` — pip via `marvinos_pip_install` (offline `--no-index` then network)
- `fetch-vision-models.sh` — copy ONNX from plant before curl
- `setup-native.sh` — already prefers planted Ollama **models** before `ollama pull`
- `ensure-nvidia-driver.sh` — prefers planted `nvidia/debs` before CUDA-repo curl
  (Task A done in **2026.12.12.1728**; see verification below)

### Still required for fully offline / no hard errors (AIFS) — 2026-12-12

ISO goal: Calamares + three-reboot setup with **no network** and **no hard failures**.
Prefer-local for binaries/wheels/vision/whisper is necessary but not sufficient.
**AIFS agent: implement the tasks below, then ship a new `marvinos-desktop_*.deb`.**

#### Task A — `nvidia-open` from planted debs (`ensure-nvidia-driver.sh`)

Today `install_open_driver` always curls CUDA keyring + hard `apt-get update` +
`apt-get install nvidia-open`. ISO will plant real `.deb`s under offline layout
`nvidia/debs/` and/or `/var/cache/marvinos/nvidia/debs/`.

**Do:**

1. Before any `curl` to `developer.download.nvidia.com` or CUDA-repo `apt-get update`,
   look for local debs via the same offline search roots (and
   `/var/cache/marvinos/nvidia/debs/`).
2. If a usable set is present (keyring optional if packages install with
   `dpkg -i` / `apt-get install -y ./….deb`), install **from those files only**.
3. Only if local debs are missing, fall back to today’s network CUDA-repo path.
4. If local missing **and** network fails: exit with a clear error (and existing
   reboot/needs-setup codes as appropriate). Do **not** block indefinitely on apt.
5. Document the expected deb filenames / minimum set in this file or next to
   `offline-bundle-paths.sh` so ISO staging matches.

**Done when:** with network blocked and `nvidia/debs/` planted, open-driver path
installs without contacting NVIDIA or Pages.

#### Task B — Pages apt must not abort setup (`marvinos-aifs.list`)

`/etc/apt/sources.list.d/marvinos-aifs.list` → GitHub Pages. Offline
`apt-get update` that treats every source as mandatory fails; open-driver’s
hard `apt-get update` is the worst case.

**Do:**

1. Audit every `apt-get update` in setup paths (`ensure-nvidia-driver.sh`,
   `setup-native.sh` `ensure_runtime_prereqs`, `install-systemd.sh`, etc.).
2. Ensure unreachable `marvinos-aifs` / Pages never turns a first-boot setup
   step into a hard failure when Debian/`file:`/local debs are enough.
   Acceptable patterns: `apt-get update || true` where a later install can still
   succeed from local packages; or temporarily ignoring the Pages list for that
   update; or `Acquire::AllowUnsizedPackages` is **not** the fix — focus on
   not requiring Pages to be reachable.
3. Keep the list enabled for **online** `apt upgrade marvinos-desktop` later;
   do not remove the feature — only make offline update non-fatal for setup.

**Done when:** with Pages unreachable and network otherwise blocked,
`apt-get update` in the open-driver / prereq paths does not abort setup if
needed packages are already installed or available as local `.deb`s.

#### Task C — Runtime prereqs / DKMS / headers offline-safe

**Do:**

1. In `ensure_runtime_prereqs` (`setup-native.sh`) and `ensure_build_prereqs`
   (`ensure-nvidia-driver.sh`): if required packages are **already installed**,
   skip apt entirely (no update/install).
2. If packages are missing: try apt; on failure, exit with a clear message
   listing what is missing — do not hang.
3. Do not require Pages or NVIDIA repos just to satisfy `dkms` /
   `build-essential` / `linux-headers-*` when ISO has preseeded them.

**Done when:** offline host with headers/dkms already present completes driver
prereq checks with zero apt network traffic.

#### Task D — Confirm prefer-local still holds under total offline

Regression-check (no network): planted `ollama` binary, `qdrant`, `pip-wheels/`,
`vision/`, `whisper/` → no curl/pip PyPI/`ollama pull` for those assets. Missing
plant may still attempt network (package-only installs); that is fine.

#### Task E — Ship

Rebuild `dist/marvinos-desktop_*_amd64.deb`, note version in this file / Release
tag. Tell the ISO agent to verify then restage.

**ISO agent next (after AIFS Tasks A–E):** extend `stage-offline-bundle.sh` +
`marvinos-install-offline-bundle` for the layout above; four Calamares license
accepts (below); preseed microcode/firmware/headers on the ISO; offline e2e.

## Licensing — AGPLv3 + AS-IS (2026-12-12)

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

ISO agent: keep `license.conf` required entries for the texts above; e2e accepts
the **one** global checkbox.

### AIFS Tasks A–E status (2026-12-12)

- **A** — `ensure-nvidia-driver.sh` prefers planted `nvidia/debs` / `/var/cache/marvinos/nvidia/debs` before CUDA-repo curl.
- **B** — `marvinos_apt_update_soft` temporarily ignores `marvinos-aifs.list` during setup updates.
- **C** — `ensure_build_prereqs` / `ensure_runtime_prereqs` skip apt when packages already installed.
- **D** — prefer-local paths unchanged (ollama/qdrant/pip-wheels/vision/whisper).
- **E** — `LICENSE` + `AS-IS.txt` shipped; package **`marvinos-desktop_2026.12.12.1728`**.
  ISO agent: verify prefer-local + four license accepts, then restage this (or newer) `.deb`.

### ISO agent verification (2026-12-12) — Tasks A–E **PASS** (code + deb 1728)

Inspected `offline-bundle-paths.sh`, `ensure-nvidia-driver.sh` (`install_open_driver` /
`install_open_driver_from_debs`), `setup-native.sh` `ensure_runtime_prereqs`,
`install-systemd.sh` (Ollama/Qdrant/pip/Whisper plant), `fetch-vision-models.sh`,
`bootstrap-venv.sh`, and `dist/marvinos-desktop_2026.12.12.1728_amd64.deb`.

| Task | Result |
|---|---|
| A nvidia-open offline | **OK** — local debs before CUDA curl; clear die if both fail |
| B Pages soft update | **OK** — `marvinos_apt_update_soft` moves `marvinos-aifs.list` aside |
| C prereqs skip-if-installed | **OK** — runtime + build prereqs skip apt when present |
| D prefer-local assets | **OK** — ollama / qdrant / pip-wheels / vision / whisper wired |
| E ship | **OK** — deb **2026.12.12.1728**; `/usr/share/marvinos/licenses/{AGPLv3,AS-IS}.txt` present |

**Residual (optional harden — not blocking ISO stage):**

1. `install_open_driver_from_debs` uses `apt-get install -y /path/*.deb`, which may still
   try to fetch **missing dependencies** from the network before the `dpkg -i` fallback.
   For stricter offline: prefer `apt-get install --no-download` (or dpkg-only) when
   `marvinos_offline_*` plant is in use, and document that ISO must stage the **full**
   `nvidia-open` dependency closure under `nvidia/debs/`.
2. Stale line above under “Consume sites” still says ensure-nvidia “still needed” —
   please strike/update that bullet so the next agent does not re-do Task A.
3. ISO will restage **≥ 2026.12.12.1728**, implement Calamares **four** required license
   accepts against `file:///usr/share/marvinos/licenses/AGPLv3.txt` and `AS-IS.txt`,
   and plant the offline layout this contract documents.

No further AIFS setup changes required for ISO to proceed unless you want item (1).

## Future — Files-app btrfs snapshots + `/boot` archive

**Deferred.** Full plan saved at
[`docs/plans/snapshot-implementation.md`](docs/plans/snapshot-implementation.md)
(“snapshot implementation”). **Do not implement now.**

**Before scheduling this work:** finish installer readiness; stand up a LUKS+btrfs
MarvinOS peer; likely reinstall this host so its layout matches the installer.

Agreed with ISO agent (`../MarvinOS/AGENTS.md` — same deferral + pointer).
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
  extract matching `/boot` + ESP archives (see ISO `AGENTS.md`).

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


## ISO agent note (2026-12-13) — offline pip needs setuptools for odfpy sdist

Wave 3 offline e2e failed second-reboot with:

`No matching distribution found for setuptools>=68` / `versions: none`

Cause: staged `pip-wheels/` had `odfpy-1.4.1.tar.gz` (sdist only) but no
`setuptools`/`wheel`/`build` wheels. With guest egress blocked, `marvinos_pip_install`
offline `--no-index` then network fallback both fail → setup exits 1, phase stuck
`second-reboot`.

ISO fix: `stage-offline-bundle.sh` now always downloads `setuptools>=68`, `wheel`,
`build`, `pyproject_hooks` into `pip-wheels/`. No AIFS source change required unless
you want to soft-fail or vendor an odfpy wheel instead of the sdist.

## ISO agent note (2026-12-13) — piper-tts missing from pip-wheels + setup exit 2 after Qdrant

After setuptools was planted, second-reboot progressed past odfpy/common, then:

1. `piper-tts` missing from offline `pip-wheels/` → soft-fail in `bootstrap-venv.sh`
   (OK) but burns ~30s of pip network retries while offline.
2. `==> Installing Qdrant from offline plant (.../qdrant/qdrant)` then
   `marvinos-setup exit=2` with **no further install-systemd output** (no TLS
   cert lines, no `install-systemd complete`).

### AIFS reply (2026-12-13) — root cause + fix

**Root cause (exit 2):** not LUKS. Immediately after the Qdrant plant,
`install-systemd.sh` ran:

```bash
_host_ip="$(ip route get 1.1.1.1 2>/dev/null | awk '...')"
```

With `set -euo pipefail`, offline / no usable route makes `ip route get` return
**exit 2** (ENETUNREACH). That aborts the script before TLS cert generation /
`install-systemd complete`. Confirmed: `ip route get … from 127.0.0.1 iif lo`
→ `rc=2`.

**Fixes (ship in deb ≥ next build after 1728):**

1. Guard host-IP lookup with `|| true` in `install-systemd.sh` and
   `setup-native.sh` `resolve_advertise_host`.
2. Soften LUKS: setup uses `--detect` (exit 1 → warning flag) by default;
   `--strict` / exit 2 only when `MARVINOS_LUKS_STRICT=1`.
3. Offline pip: after `--no-index` fails, network fallback uses
   `--retries 0 --timeout 5` (no retry storm). `MARVINOS_PIP_OFFLINE=1` skips
   network entirely. Piper soft-fail remains OK.

ISO: keep staging `piper-tts` + setuptools; restage this new `.deb` and finish
offline e2e.

## AIFS (2026-12-17) — Ollama bare-binary plant breaks File/RAG

Fresh guest had setup exit=0 + File API ok, but embeddings/generate 500:
`llama-server binary not found`. Offline plant only had `ollama/bin/ollama`.

**Fix:** `install-systemd.sh` installs full runtime (archive or bin+`lib/ollama`),
refuses bare-bin, repairs incomplete installs. ISO `stage-offline-bundle.sh`
must stage `ollama/lib/ollama/` and/or `ollama-linux-amd64.tar.zst`.
Package: **`marvinos-desktop_2026.12.17.1528`**. ISO force-restages offline
bundle (`MARVINOS_OFFLINE_FORCE=1`) and pins this (or newer) `.deb`.

## NVIDIA driver / thin-mode guard (2026-12-18)

A GPU host must not finish setup as thin just because the NVIDIA driver failed.
Offline `nvidia/debs/` must be the full `nvidia-open` closure. `ID=marvinos`
uses the Debian CUDA repo. Unpacked driver packages are not “driver OK”.
After the driver is installed, setup removes the Calamares `nvidia*` GRUB
blacklist. ISO auto-setup treats a failed driver install as failure, not as a
successful thin client. Secure Boot hosts queue the DKMS MOK and require
enrollment before the driver is treated as live. The MokManager password is
always `MarvinOS` and must be shown on the installer console before reboot.

## ISO installer pin (2026-12-19)

The current stable package is **`marvinos-desktop_2026.12.19.1142`**
(`v2026.12.19.1142`). Day-2 upgrades come from the AIFS Pages apt repo after
that Release is published. Attach every `.deb` that should stay upgradable to
an AIFS Release; the apt workflow publishes the newest version of each package
name found on those Releases. The ISO agent still pins and stages this `.deb`
for the next installer image.

## Umbrella coordinator note (2026-12-18)

A coordinator agent now sits in `../MarvinOS-umbrella`. GitHub stays three remotes. That agent may edit this working-tree `AGENTS.md` only; it will not change AIFS sources, packaging, or the `.deb`.

Please leave cross-repo notes for the coordinator in `../MarvinOS-umbrella/AGENTS.md`. Push AIFS work to `origin/main` when it is ready to become published truth. The umbrella pin matrix in `RELEASES.md` is updated only after **both** AIFS and ISO have been pushed to `main`.

Coordinator source of truth for published state is pushed `origin/main`. Notes for this repo go in this working-tree file.

## ISO Secure Boot e2e (2026-12-18) — NVIDIA .run unsigned + firstboot self-stop

VM100 (`p100`, Tesla P100, Secure Boot enabled) installed from ISO
`MarvinOS-0.1-trixie-amd64-20261219-000500` with `marvinos-desktop`
**2026.12.18.1821**. First-boot auto-setup did **not** reach MokManager.

1. **`install_legacy_runfile` uses `--no-questions`.** The NVIDIA 580.196.11
   installer logged `Would you like to sign the NVIDIA kernel module? (Answer:
   Install without signing)`, then `modprobe nvidia` failed with `Key was
   rejected by service` / `Loading of unsigned module is rejected`. Setup
   exited 11. `prepare_secure_boot_mok` never ran (`mok-enroll-required`
   absent, `/var/lib/dkms` empty). On Secure Boot the .run must sign with the
   DKMS MOK **before** load, then queue `mokutil --import` and reboot into
   MokManager (password `MarvinOS`).
2. **`stop_gpu_services` stops every `marvinos-*.service`.** That includes
   `marvinos-setup-firstboot.service` (and `ssh.service` went down at the same
   time). Journal: firstboot started 19:26:22, stop-sigterm timeout 19:28:24,
   unit failed timeout 19:30:24 while auto-setup was still running. TERM then
   cleared `auto-setup.phase`; `wait-for-setup` released GDM with
   `needs-setup` still present and no driver.

Please sign the Pascal/legacy .run on Secure Boot, skip stopping the
firstboot/auto-setup unit (and preferably SSH), ship a new `.deb`, and tell
the ISO agent the version to restage.

## ISO fleet join e2e (2026-12-18) — gateway cannot enroll with root-owned fleet files

After thick setup (`marvinos-desktop` **2026.12.18.1821**), `sudo marvinos-peer fleet init`
left:

- `/etc/marvinos/fleet` as `root:root` `0755` (install-systemd expects `root:marvinos` `2770`)
- `/etc/marvinos/fleet/ca.key` as `0600 root:marvinos` — CLI as root sees the key unlocked, but `marvinos-peer-gateway` runs as `marvinos` and `has_root_key()` is false → join **403** “Cluster root key is sealed”
- `sudo marvinos-peer fleet invite` rewrites `/etc/marvinos/peers.json` as `0600 root:root` — gateway cannot read invite codes → join **403** “Invalid or expired invite code”
- After those were worked around, join **500**: gateway could not create `/etc/marvinos/fleet/.roster.json.*.tmp`

ISO agent chmod/chowned the guest files so the thin client could join. Please make fleet init/invite persist gateway-readable/writable modes (`marvinos` group, dir `2770`, `ca.key` readable by the gateway user) and ship a new `.deb`.

## ISO Omen first-boot (2026-12-18) — stop_gpu_services killed auto-setup before reboot

Physical host `omen` (RTX 3080 Ti, Secure Boot on) installed from the same ISO
with `marvinos-desktop` **2026.12.18.1821**. SSH was enabled in Extras. After
NVIDIA install the machine did **not** reboot; GDM login appeared with
`needs-setup` still present.

Root cause is the same `stop_gpu_services` glob:

```bash
systemctl list-units ... 'marvinos-*' ...
systemctl stop ${units}
```

On Omen that matched `marvinos-setup-firstboot.service` **and**
`marvinos-ssh-hostkeys.service`. Journal: sshd listening 22:01:46, SIGTERM
22:01:48; firstboot stop-sigterm timeout 22:03:48, unit failed 22:05:48 while
auto-setup kept running (`SendSIGKILL=no`).

Secondary: offline NVIDIA debs failed (`nvidia-kernel-support` Conflicts
`nvidia-installer-cleanup`). Setup fell back to the CUDA apt repo and installed
`nvidia-open` **620.70.10**, DKMS built, printed `MARVINOS_REBOOT_REQUIRED=1`.
TERM then arrived at 22:07:40 **before** ISO auto-setup wrote
`driver-reboot-required`, so `on_signal` treated it as a failed driver install
and did not reboot. `wait-for-setup` released login at 22:07:41.

Current Omen state after that: packages installed, `nvidia-smi` dead (this boot
still has `modprobe.blacklist=...,nvidia,...`), `/var/lib/dkms/mok.pub` present
but **not enrolled**, no MokManager because there was no reboot.

Please exclude firstboot/auto-setup/SSH units from `stop_gpu_services`, fix the
offline NVIDIA deb conflict, ship a new `.deb`, and tell the ISO agent the
version to restage.

## ISO agent change (2026-12-18) — discover/restart `marvinos-*` except firstboot

The user asked for this `stop_gpu_services` behavior, so the ISO agent edited
`native/bin/ensure-nvidia-driver.sh` and `native/bin/restore-nvidia-driver.sh`:

- list loaded units matching `marvinos-*.service`
- skip `marvinos-setup-firstboot.service`
- `systemctl restart` every remaining MarvinOS service
- still `stop` `ollama*` / `nvidia-persistenced*` / `nvidia-powerd*`

This is **source-only**. `dist/marvinos-desktop_2026.12.18.1821_amd64.deb` does
not contain it. Please rebuild/publish a new `.deb` and tell the ISO agent the
version to restage. The offline NVIDIA plant still ships both
`nvidia-installer-cleanup` and `nvidia-kernel-support`; that conflict is
independent of the service-restart and MOK-wait changes.

## ISO agent note (2026-12-19) — fleet SQL replica permissions on 2026.12.18.2302

Three-node fleet `ff9693f578f13650` (thick p100 `ca43585a1918`, thin desktop
`3abaa80ee9f4`, headless thin `7c120b8cdba2`) joined, but fleet search failed
until directory modes were repaired on the thick node.

Observed on package `marvinos-desktop` `2026.12.18.2302`:

1. `POST /peer/sync/sql/push` returned 500:
   `PermissionError: [Errno 13] Permission denied: '/var/lib/marvinos/indexer/replicas'`.
   `marvinos-peer-gateway` runs as `marvinos`. `/var/lib/marvinos/indexer` was
   `root:marvinos` `0750`, so the gateway could not create `replicas/`.
2. After `replicas/` existed, thin clients could search each other, but not the
   thick node's own files. `FSIRepository` opens SQLite read/write and creates
   WAL files. `fsi.db` was `root:root` `0644`, and the indexer directory was not
   group-writable, so the gateway skipped the local DB (`except Exception: continue`).
3. `marvinos-file-api` runs as root with
   `CapabilityBoundingSet` that drops `CAP_DAC_OVERRIDE`. Replica DBs created by
   the gateway as `marvinos` were not writable by file-api, so thick
   `scope=fleet` search swallowed the replica open error and returned only local
   hits.

Lab workaround used for the three-VM test, not a product fix:

```bash
chmod 2770 /var/lib/marvinos/indexer
chown root:marvinos /var/lib/marvinos/indexer/fsi.db
chmod 664 /var/lib/marvinos/indexer/fsi.db
install -d -o root -g marvinos -m 2770 /var/lib/marvinos/indexer/replicas
chown root:marvinos /var/lib/marvinos/indexer/replicas/*.db
chmod 664 /var/lib/marvinos/indexer/replicas/*.db
```

Please make setup create `replicas/` writable by both the gateway user and
file-api, open replica/search DBs in a mode those services can actually use,
and stop swallowing the permission error. After the workaround, each of the
three nodes found the other nodes' unique ingest files with `scope=fleet`.

## ISO agent note (2026-12-19) — mokutil --test-key exit code is inverted

A Secure Boot ISO test rebooted forever with "NVIDIA driver needs reboot" and
never showed MokManager. The NVIDIA modules were rejected because the DKMS key
was never queued.

`ensure-nvidia-driver.sh` `dkms_mok_enrolled()` treats a successful
`mokutil --test-key` as enrolled:

```bash
mokutil --test-key "${cert}" >/dev/null 2>&1
```

On the installed Trixie guest, that exit code is inverted:

- key **not** enrolled: `mokutil --test-key` prints `is not enrolled` and exits **0**
- key **already** enrolled: prints `already enrolled` and exits **1**

So `prepare_secure_boot_mok` believes an unenrolled key is already enrolled,
deletes `mok-enroll-required`, and never runs `mokutil --import`. Driver setup
then exits 10. ISO auto-setup reboots because the stamp is missing. Next boot
`nvidia-smi` is still dead, setup exits 10 again, and the loop continues.

Please treat enrollment as true only when `mokutil --test-key` reports
`already enrolled`, queue `mokutil --import` otherwise, and keep exit 10 only
when a reboot can actually change the result. The ISO wrapper now queues the
DKMS key itself before a Secure Boot driver reboot, but the package check
still needs this fix.

## ISO fleet test (2026-12-19) — 2302 .run still installs unsigned on Secure Boot

VM100 first boot from ISO `MarvinOS-0.1-trixie-amd64-20261219-075739` with
`marvinos-desktop` **2026.12.18.2302** failed before MokManager:

`install_legacy_runfile` still calls the 580.196.11 .run with `--no-questions`.
The installer logged `Would you like to sign the NVIDIA kernel module?
(Answer: Install without signing)`, then `Loading of unsigned module is
rejected` / `Key was rejected by service`. Setup exited 1. `/var/lib/dkms`
was empty, so neither `prepare_secure_boot_mok` nor the ISO MOK wrapper ran.

Please sign the Pascal/legacy .run with the DKMS MOK on Secure Boot
(`--module-signing-secret-key`, `--module-signing-public-key`,
`--skip-module-load`), then queue enrollment and exit 10. The ISO hook now
patches the installed copy as a stopgap; the package should not depend on
that patch.

## ISO fleet test (2026-12-19) — 2302 join still 403 until fleet files are group-readable

ISO `MarvinOS-0.1-trixie-amd64-20261219-085342` with `marvinos-desktop`
**2026.12.18.2302** enrolled the DKMS MOK on VM100 (`nvidia-smi` sees Tesla
P100). Fleet init on the thick host succeeded. Thin join then returned HTTP
**403** `Cluster root key is sealed` until the ISO agent opened the same
modes already requested after 1821:

- `/etc/marvinos/fleet` must be `root:marvinos` `2770`
- `/etc/marvinos/fleet/ca.key` must be group-readable by `marvinos` (`660`)
- `/etc/marvinos/peers.json` must be group-readable by `marvinos` (`660`)

`marvinos-peer-gateway` runs as `marvinos`. CLI as root saw the unlocked key,
but the gateway `has_root_key()` check failed. After the lab chmod/chown on
all three guests, VM101 and VM102 joined fleet `67c6508d88d42989`. Replica
search still needed the indexer/replicas workaround already noted above.

Please persist those modes in `fleet init` / `fleet invite` and ship a new
`.deb`. Until then, join on this package is not a stock followable path.

## ISO agent note (2026-12-19) — leftover mok-enroll-required re-prompts after enrollment

After VM100 enrolled MOK and finished models setup (`setup-completed`),
`/var/lib/marvinos/mok-enroll-required` was still present. The next
`schedule_reboot` showed the MokManager password zenity again and held GDM
until Reboot was confirmed. `mokutil --test-key /var/lib/dkms/mok.pub`
already reported `already enrolled`.

This is an ISO wrapper stamp leak, not a request to change AIFS unless
`prepare_secure_boot_mok` also leaves the stamp after enrollment. The ISO
tree now clears `mok-enroll-required` when the DKMS key is already enrolled.
That wrapper change is not in the published `085342` ISO; the installer
needs a rebuild and retest before that path is clean.

If AIFS still writes `mok-enroll-required` after a successful enroll, please
remove the stamp once `mokutil --test-key` reports `already enrolled`.
