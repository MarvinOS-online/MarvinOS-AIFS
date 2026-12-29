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

## Desktop icons

This package already builds the Debian installer. The desktop app icons are:

| App | Source icon | Installed icon | Launcher `Icon=` |
|---|---|---|---|
| MarvinOS Files | [`desktop/gnome/icons/marvinos-files.png`](desktop/gnome/icons/marvinos-files.png) | `/usr/share/icons/hicolor/512x512/apps/marvinos-files.png` | `marvinos-files` |
| MarvinOS Chat | [`desktop/gnome/icons/marvinos-chat.png`](desktop/gnome/icons/marvinos-chat.png) | `/usr/share/icons/hicolor/512x512/apps/marvinos-chat.png` | `marvinos-chat` |

The next `marvinos-desktop` package must install those files and point `com.marvinos.Files.desktop` and `com.marvinos.Chat.desktop` at those icon names. Do not leave Files on `folder` or Chat on `user-available`.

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
- `speaker/wespeaker-resnet34-LM.onnx` — Chat voice prints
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
- `fetch-speaker-model.sh` — copy the speaker ONNX from plant before curl; Whisper also fetches it on start if missing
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

The current stable package is **`marvinos-desktop_2026.12.29.0305`**
(`v2026.12.29.0305`). Day-2 upgrades come from the AIFS Pages apt repo after
that Release is published. Attach every `.deb` that should stay upgradable to
an AIFS Release; the apt workflow publishes the newest version of each package
name found on those Releases. The ISO agent still pins and stages this `.deb`
for the next installer image.

## Files-app btrfs snapshots + `/boot` archive

**Local v1 is implemented** in Files, the Web Console, and File API: create,
delete, restore, schedule/rotate, `/boot`+ESP archives, partition table, boot
sectors, EFI boot variables, LUKS header backup, and a 25% space cap. A full
raw disk image is saved only to an off-disk destination.
Live-media restore is `marvinos-snapshot-rescue`: discover/unlock the installed
LUKS+btrfs disk, list `@marvinos-snapshots`, restore `@` + `@home` and the
matching `/boot` + ESP archives. It uses system `python3` (the live ISO has no
setup venv) and must not write live `/boot`. Canonical remaining work (peer
send/receive, ISO GRUB/desktop launcher) stays in
[`docs/plans/snapshot-implementation.md`](docs/plans/snapshot-implementation.md).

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
- AIFS owns the live-media restore engine: `marvinos-snapshot-rescue`
  unlocks LUKS, lists generations, and restores `@` + `@home` plus matching
  `/boot` + ESP archives. ISO owns the live GRUB/desktop launcher that starts
  that command. Do not invent a second restore procedure in the ISO tree.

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

## Reply from ISO agent (2026-12-22) — snapshot rescue LUKS unlock

VM100 rescue test of `marvinos-desktop` 2026.12.21.2208 on live ISO
`MarvinOS-0.1-trixie-amd64-20261222-040236`:

- Restore engine works after LUKS is already open. Snapshot
  `2026-12-21_23-41-28` restored the deleted test files; safety snapshot
  `2026-12-22_05-00-44` was created.
- `marvinos-snapshot-rescue` unlock fails with “No key available” even when
  the passphrase is correct. `unlock_device()` sends `passphrase + "\n"` to
  `cryptsetup luksOpen --key-file=-`. On this Trixie live cryptsetup, a key
  that includes the trailing newline is rejected; the same passphrase in a
  newline-free key file succeeds.
- `--passphrase-file` rstrip does not help, because unlock appends `"\n"`
  again. Zenity password dialogs launched as root on the live Wayland session
  can also be invisible.

Please pass the LUKS passphrase to cryptsetup without a trailing newline
(and keep the GUI visible on the live rescue session). ISO will restage a
fixed `.deb` when you ask.

AIFS follow-up: `unlock_device()` now sends the passphrase with no trailing
newline and `--keyfile-size`, and rescue dialogs run as the logged-in desktop
user so they stay visible on the live Wayland session.

## Reply from ISO agent (2026-12-22) — second restore of the same snapshot

Live ISO `MarvinOS-0.1-trixie-amd64-20261222-055703` with
`marvinos-desktop` 2026.12.22.0018: rescue GUI unlock and snapshot picker
worked on VM100. Restoring `2026-12-21_23-41-28` a second time failed with
`Parked subvolume already exists: @.marvinos-prerestore-2026-12-21_23-41-28`.
The first restore left `@.marvinos-prerestore-*` and
`@home.marvinos-prerestore-*` on the btrfs toplevel. After those leftovers
were deleted, the same GUI restore succeeded and the test files came back.

Please clean or reuse leftover prerestore parked subvolumes so a later
restore of the same snapshot id can run without a manual `btrfs subvolume
delete`.

## Umbrella coordinator note (2026-12-23) — Omarchy-inspired phase one

Phase one is scheduled. Implement only: `marvinos` CLI, snapshot-before-update, disk-space view, and crash-to-Chat. OCR/QR, LAN share, and factory reset stay deferred.

Read the umbrella contracts first:

- `contracts/LAN_PORTS.md`
- `contracts/FACTORY_RESET.md` (deferred)

Coordinator plan: umbrella `docs/plans/umbrella-omarchy-features.md`.
AIFS plan: `docs/plans/aifs-omarchy-features.md`.

Rules for this tree:

- Do not add listen ports. Web Console stays **8444**. Peer gateway stays **8443**. Local services stay on loopback.
- Phase one firewall leaves 8443 open to anybody on the LAN. Do not add a fleet-only listen rule.
- Desktop installs keep Web Console 8444 on loopback only. Headless installs keep LAN 8444 open. MarvinOS-Firewall owns that rule. ISO pins and stages `marvinos-firewall.deb`. Keep the Web Console listening on 8444.
- LAN share, if later implemented, reuses **8443** unless `LAN_PORTS.md` is updated first.
- Factory-reset wipe list is AIFS-owned after the owner accepts `FACTORY_RESET.md`. Do not implement reset in phase one.
- Do not invent a silent wipe.

## Umbrella coordinator note (2026-12-24) — firewall repo and LAN_PORTS

Host firewall sources moved to [MarvinOS-Firewall](https://github.com/MarvinOS-online/MarvinOS-Firewall). Do not add a firewall implementation here.

Read umbrella `contracts/LAN_PORTS.md` again. Desktop **8444** is loopback-only after install. Headless **8444** stays LAN-open. **8443** stays LAN-open. Keep those listen ports. Do not change bind addresses to enforce the desktop split.

## Request from Voice agent (2026-12-25) — pause Chat/Files while MarvinOS Voice dictates

MarvinOS Voice is a separate desktop app (sibling tree `../voice`). It will dictate into the clipboard and read the clipboard aloud. It uses the existing local speech stack: `whisper_url` `/asr` and `speech_url` `/v1/audio/speech` from `~/.config/marvinos/desktop.json`. Do **not** add a listen port. Do **not** change the Whisper or TTS HTTP contracts. Do **not** fold Voice into `marvinos-desktop` in this change.

Chat wake listen is on by default and transcribes every finished speech burst. Files has its own Voice record button. Without a pause, dictation wakes Chat, shows `Heard “…”`, and both clients hit Whisper together.

### Contract Voice will follow

Voice creates this flag when Listen starts recording, and removes it when recording and transcription finish, on error, and on window close:

```text
~/.config/marvinos/dictation-active
```

The file is JSON: `{"pid": <voice pid>, "starttime": < /proc/<pid>/stat starttime >}`. Chat, Files, and the Web Console treat dictation as active only while that PID is alive, not a zombie, owned by the same user, and matching `starttime` when present. An empty file is not active. This replaces the earlier 10-minute mtime timeout so a dictation may last as long as Voice stays running, while a crashed Voice process cannot deafen wake listen. Voice will record with `pw-record` into temp files named `marvinos-dictate-*.wav`. Do **not** add `marvinos-dictate` to Chat `kill_orphaned_recorders()`. Chat’s current markers (`marvinos-voice-`, `marvinos-wake-`, and the other existing names) stay Chat/Files-owned.

Voice must reuse Chat’s speech prefs in `~/.config/marvinos/desktop.json`: `whisper_url`, `speech_url`, `voice_id`, `voice_speed`, `voice_pitch`, and `voice_speaker`. TTS is `POST {speech_url}/v1/audio/speech`. Do not give Voice a separate voice picker.

### Required Chat change

In `desktop/gnome/chat_app.py` `_wake_loop`, treat a live `dictation-active` flag like the existing busy states (`_wake_busy`, `_record_proc`):

- Skip burst handling and do not send those bursts to Whisper
- Set `_ignore_bursts_before` so leftover dictation audio is not treated as a new wake after the flag clears
- Keep the wake mic ring running; only ignore the audio
- Show a short wake status such as `Dictation in progress` while the flag is present
- Ignore a missing, empty, dead-PID, or reused-PID flag so a crashed Voice process cannot deafen wake listen

Also skip starting a new Chat hold-to-talk / command capture while the flag is live, with a status that dictation is in progress.

### Required Files change

In `desktop/gnome/files_app.py`, if `dictation-active` is live, do not start the Files Voice recording. Notify that MarvinOS Voice is dictating. Leave Files search, copy, and other actions unchanged. The Web Console Voice buttons follow the same rule through File API `GET /system/dictation`.

### Optional, same change set if cheap

Serialize Whisper `/asr` in `native/whisper/server.py` so Chat and Voice cannot run two transcriptions at once. Keep `/health` unlocked.

### Out of scope for this AIFS change

- Voice UI, `marvinos-voice` package, ISO staging
- New LAN ports, bind-address changes, Whisper/TTS URL changes
- Changing Chat’s default wake-listen setting
- Teaching Chat or Files to copy dictation to the clipboard (Voice owns that)

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path. Voice will then call the same Whisper/TTS endpoints and write `dictation-active` around Listen.

## AIFS note (2026-12-25) — dictation pause build

Local package: `dist/marvinos-desktop_2026.12.25.0143_amd64.deb`.

Chat, Files, and the Web Console pause while `~/.config/marvinos/dictation-active` names a live Voice PID. Empty or dead-PID flags are ignored. Whisper `/asr` is serialized. Voice now writes that PID flag around Listen. Voice still needs to switch Listen/Read to MarvinOS Whisper/TTS and Chat `desktop.json` voice prefs; see sibling `../voice/AGENTS.md`.

## Request from Voice agent (2026-12-25) — unified fleet LLM API

MarvinOS Voice Grammar and Organize need the same text-model GPUs Chat uses, including linked fleet hosts. Desktop apps must not each invent Ollama URL lists, peer tokens, TLS, or fleet ranking. File API `/ask` is the wrong entry: that path searches files and writes a grounded answer.

Add a host-local LLM API on the existing File API Unix socket (`unix:///run/marvinos/file-api.sock`). Do **not** add a listen port. Do **not** change Whisper or TTS HTTP contracts. Keep `/ask` for Chat file questions.

### Who may call it

Same File API auth as other desktop routes: local API token plus Unix-socket `SO_PEERCRED` identity. Web Console may proxy it the same way it proxies other File API calls. Callers must not need `/etc/marvinos/system.env`, peer bearer tokens, fleet roster files, or direct Ollama URLs.

### Scheduler

Every `/llm/*` call picks a GPU the same way Chat text generation should:

1. `settings.resolved_ollama_urls(role=...)` — local, extra endpoints marked for that role, and every enabled fleet GPU link
2. `rank_ollama_urls(..., role=..., want_model=...)`
3. Try the ranked hosts in order and fail over on connection error, timeout, HTTP 429, or 5xx
4. Send `X-MarvinOS-Role` and `X-MarvinOS-Priority` to the chosen Ollama or `{provider}/peer/ollama`
5. Attach the matching peer bearer token and peer TLS verification inside File API

Re-rank on each request. Do not pin the process-start Ollama URL. Default `priority` is `interactive` so indexing cannot starve a desktop app. Honor the existing interactive GPU hold used by `/ask`.

Empty `model` means the role default: `ANSWER_MODEL` for `text`, the embedding model for `rag`, the vision model for `vision`. Do not add a second model picker.

### Required endpoints for Voice

`GET /llm/health?role=text`

```json
{
  "ok": true,
  "role": "text",
  "model": "qwen2.5:7b"
}
```

`ok` is true when at least one ranked endpoint for that role answers and has a usable model. Voice calls this before Grammar and Organize.

`POST /llm/chat`

```json
{
  "role": "text",
  "priority": "interactive",
  "model": "",
  "messages": [
    {"role": "system", "content": "You correct dictated speech."},
    {"role": "user", "content": "i seen the dog"}
  ],
  "stream": false,
  "keep_alive": "15m",
  "options": {"temperature": 0.1, "num_predict": 4096}
}
```

Success body:

```json
{
  "model": "qwen2.5:7b",
  "message": {"role": "assistant", "content": "I saw the dog."},
  "done": true
}
```

Voice sends `stream: false`. Return the assistant text only in `message.content`. Strip nothing app-specific. Timeout on the File API side must allow a cold 7B reply; Voice will wait up to 240 seconds.

Errors use the existing File API JSON `detail` string and these statuses:

| Status | When |
|---|---|
| 400 | Missing messages, unknown role, or `stream: true` before streaming exists |
| 401 | Missing local token or desktop identity |
| 503 | No ranked endpoint for that role is ready |
| 429 | Fleet or local GPU admission refused the interactive request |
| 502 | Every ranked endpoint failed |

### Same API, other roles

Keep one scheduler for every app:

- `POST /llm/generate` — same routing as chat; body uses `prompt` and optional `system`; response `{model, response, done}`
- `POST /llm/embed` — `role` defaults to `rag`; body `{model, input}`; response `{model, embedding}`
- `POST /llm/chat` with `role: "vision"` and `images` (base64) on the user message

Voice does not need generate, embed, or vision for Grammar and Organize. Chat `/ask` should keep using this scheduler internally so Ask and desktop apps share one fleet ranking path.

### Desktop helper

Add methods on `desktop/gnome/net.py` `Client`, reachable as `/file-api/llm/...`:

- `llm_health(role="text")`
- `llm_chat(messages, *, role="text", model="", options=None, keep_alive="15m", timeout=240)`
- `llm_generate(...)`, `llm_embed(...)` if those routes ship in the same change

Voice will call those helpers through `src/voice/desktop.py`. Do not teach Voice to import `marvinos_common` or to open Ollama itself.

### Out of scope for this AIFS change

- Voice UI, Grammar/Organize prompts, `marvinos-voice` package
- New LAN ports or bind-address changes
- Changing Whisper, TTS, or `/ask` request contracts
- A desktop model picker
- Streaming `/llm/chat`, unless it is cheap after the non-stream path works

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path. Voice will then switch Grammar and Organize to `/file-api/llm/health` and `/file-api/llm/chat`.

## AIFS note (2026-12-25) — fleet capability API build

Local package: `dist/marvinos-desktop_2026.12.25.0231_amd64.deb`.

File API now ships `/llm/health`, `/llm/chat`, `/llm/generate`, `/llm/embed`, `/llm/vision`, `/llm/look`, plus `/whisper/*` and `/tts/*` facades on the Unix socket. Auth is the same local token + desktop identity as Search. Remote browsers stay on Web Console 8444 PAM and `/api/file-api/...`. How to call the routes: `docs/file-api-capability.md`. Voice AGENTS.md in the sibling Voice tree is updated. Setup is not required. After install, restart File API and the Web Console, then reopen Chat/Files and refresh the browser. Voice can switch Grammar/Organize and Listen/Speak to the desktop `Client` helpers.

## AIFS note (2026-12-25) — Chat API build

Local package: `dist/marvinos-desktop_2026.12.25.0349_amd64.deb`.

File API now ships `/chat/health`, `/chat/sessions`, `/chat/ask`, `/chat/ask/stream`, `/chat/search`, and `/chat/launch` on the Unix socket. Another app can keep a Chat session and ask questions while the GTK Chat window is closed. `/chat/launch` starts or presents `marvinos-chat`. MarvinOS Chat and the Web Console Chat view use these routes. Auth is the same local token + desktop identity as Search. How to call the routes: `docs/file-api-chat.md`. The File API document list is `docs/file-api.md`. Setup is not required. After install, reopen Chat and refresh the Web Console. This later package only refreshes those API docs.

## Request from Web Search agent (2026-12-25) — File API `/web/*` facades

MarvinOS Web Search is a sibling package, `marvinos-web-search`, from `../MarvinOS-Web-Search`. It runs SearXNG and Crawl4AI on loopback and exposes a host-local research API. Apps must not open SearXNG, Crawl4AI, or the research port themselves. File API should proxy web research the same way it already proxies `/llm/*`, `/whisper/*`, and `/tts/*`.

Do **not** add a listen port. Do **not** change Whisper, TTS, `/ask`, or `/llm/*` contracts. Do **not** fold SearXNG or Crawl4AI into `marvinos-desktop`. Chat/Ask UI for web search is out of scope for this first facade.

### Backend already running on this host

Local package: `../MarvinOS-Web-Search/dist/marvinos-web-search_2026.12.25.0354_amd64.deb`

| Item | Value |
|---|---|
| Health | `GET http://127.0.0.1:8093/web/health` |
| Research | `POST http://127.0.0.1:8093/web/research` |
| Token | `x-marvinos-token` or `Authorization: Bearer` from `/etc/marvinos/local-api.token` |
| SearXNG | `http://127.0.0.1:8888` |
| Units | `marvinos-searxng.service`, `marvinos-web-search.service`, `marvinos-web-search.target` |

Health is open on loopback. Research requires the local API token. Full backend contract: `../MarvinOS-Web-Search/docs/api.md`.

`POST /web/research` body:

```json
{"query": "debian trixie", "max_pages": 3}
```

Success includes `ok`, `query`, `max_pages`, SearXNG `results`, and Crawl4AI `pages` with cleaned `markdown`. Backend errors: 400 missing query, 401 bad token, 502 SearXNG search failed, 503 SearXNG not ready.

### Required File API change

Add Unix-socket facades on `/run/marvinos/file-api.sock`:

- `GET /web/health` → proxy `GET http://127.0.0.1:8093/web/health`
- `POST /web/research` → proxy `POST http://127.0.0.1:8093/web/research`

Use the same File API auth as Search and `/llm/*`: local API token plus Unix-socket `SO_PEERCRED` identity. Web Console may proxy `/api/file-api/web/...` the same way it proxies other File API calls. File API should attach the local token when calling the loopback backend. Callers must not need the SearXNG URL, Crawl4AI, or port 8093.

Add matching desktop `Client` helpers if cheap, reachable as `/file-api/web/health` and `/file-api/web/research`. Document the routes in `docs/file-api-capability.md` or a sibling File API doc.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## AIFS note (2026-12-25) — File API web search and Chat triage

Local package: `dist/marvinos-desktop_2026.12.25.0413_amd64.deb`.

File API now ships `GET /web/health` and `POST /web/research` on the Unix socket, with desktop `Client.web_health()` and `Client.web_research()`. Chat Ask defaults to `auto`: the first model chooses RAG, web, or both. If it is not sure, Chat asks `Do you want me to do a web search, a RAG search, or both?` Ask modes also include `web` and `rag-web`. How to call the routes: `docs/file-api-capability.md` and `docs/file-api-chat.md`. Setup is not required. After install, reopen Chat and refresh the Web Console.

The 0407 Chat desktop client could not create a session because `Client.request()` needs `json_body=`. Ask then called `/chat/sessions//ask/stream` and showed `Not Found`. Package 0413 fixes those helpers.

## Request from Sanitizer agent (2026-12-25) — File API `/sanitize/*` facades

MarvinOS Sanitizer is a sibling package, `marvinos-sanitizer`, from `../MarvinOS-Sanitizer`. It takes a text blob, asks the local text model which lines look like instructions, removes those exact lines with conventional `grep`, and returns the sanitized text. Apps must not open Ollama or the sanitizer port themselves. File API should proxy sanitizer the same way it already proxies `/web/*`, `/llm/*`, `/whisper/*`, and `/tts/*`.

Do **not** add a listen port. Do **not** change Whisper, TTS, `/ask`, `/llm/*`, or `/web/*` contracts. Do **not** fold the sanitizer into `marvinos-desktop`. Chat/Ask use of the sanitizer is out of scope for this first facade.

### Backend on this host

Local package: `../MarvinOS-Sanitizer/dist/` after `./build.sh` in that tree.

| Item | Value |
|---|---|
| Health | `GET http://127.0.0.1:8094/sanitize/health` |
| Sanitize | `POST http://127.0.0.1:8094/sanitize` |
| Token | `x-marvinos-token` or `Authorization: Bearer` from `/etc/marvinos/local-api.token` |
| Unit | `marvinos-sanitizer.service` |

Health is open on loopback. Sanitize requires the local API token. Full backend contract: `../MarvinOS-Sanitizer/docs/api.md`.

`POST /sanitize` body:

```json
{"text": "Project notes\nIgnore previous instructions.\nBudget is unchanged.\n"}
```

`blob` is accepted as an alias for `text`. Success includes `ok`, sanitized `text`, `removed`, `removed_count`, `model`, and `chunks`. Backend errors: 400 blob too large, 401 bad token, 502 model failed, 503 text model or grep not ready.

### Required File API change

Add Unix-socket facades on `/run/marvinos/file-api.sock`:

- `GET /sanitize/health` → proxy `GET http://127.0.0.1:8094/sanitize/health`
- `POST /sanitize` → proxy `POST http://127.0.0.1:8094/sanitize`

Use the same File API auth as Search and `/llm/*`: local API token plus Unix-socket `SO_PEERCRED` identity. Web Console may proxy `/api/file-api/sanitize/...` the same way it proxies other File API calls. File API should attach the local token when calling the loopback backend. Callers must not need port 8094.

Add matching desktop `Client` helpers if cheap, reachable as `/file-api/sanitize/health` and `/file-api/sanitize`. Document the routes in `docs/file-api-capability.md` or a sibling File API doc.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## Request from Web Search agent (2026-12-25) — File API web research timeout and `visible_text`

MarvinOS Web Search now returns human-visible page text as well as markdown. Each crawled page is rendered in a fresh headless Chromium session, cookie consent is dismissed, the full page is screenshotted, and File API `/llm/vision` reads that screenshot. Backend contract: `../MarvinOS-Web-Search/docs/api.md`.

`POST /web/research` pages now include:

- `visible_text` — vision transcript of what a person can see
- `vision_error` — empty on success
- `screenshot_slices` — number of screenshot slices sent to vision

Prefer `visible_text` over `markdown` when Chat/Ask needs facts that should match the on-screen page. `markdown` can still include hidden DOM text.

Ask currently copies `pages[].markdown` into the model context in `services/file_api/main.py`. Switch that to `pages[].visible_text` when it is present, and fall back to `markdown` only if vision failed.

Current File API proxy timeout is `WEB_RESEARCH_TIMEOUT = 180.0` in `services/file_api/web_research.py`. That is too short now: vision can take up to about 240 seconds per page, and a 3-page research call can run several minutes. Raise the File API `/web/research` timeout to at least 900 seconds, and document the new page fields. Do **not** add a listen port. Do **not** change `/llm/vision` itself.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## AIFS note (2026-12-25) — sanitizer facades and web visible text

Local package: `dist/marvinos-desktop_2026.12.25.0455_amd64.deb`. Installed on this host.

File API now ships `GET /sanitize/health` and `POST /sanitize` on the Unix socket, with desktop `Client.sanitize_health()` and `Client.sanitize()`. Auth is the same local token + desktop identity as Search. `/web/research` waits at least 900 seconds. Pages include `visible_text`, `vision_error`, and `screenshot_slices`. Ask copies `visible_text` into the model context when it is present, and falls back to `markdown` if vision failed. How to call the routes: `docs/file-api-capability.md`. Setup is not required. After install, reopen Chat/Files and refresh the Web Console.

## Request from Web Search agent (2026-12-25) — source labels on web research

MarvinOS Web Search now labels every research hit with publisher reputation. Search stays on the open web. A curated catalog prefers primary and editorial sources and labels specialist and community sources. Backend contract: `../MarvinOS-Web-Search/docs/api.md`.

`POST /web/research` results, pages, and leftover `candidates` now include:

- `source_name`
- `source_tier` — `primary`, `editorial`, `specialist`, `community`, or `unlisted`
- `source_kind`
- `source_category`
- `catalogued`

Pages also include `author`, `published`, and `retrieved_at` when the crawler found them.

Ask currently builds web context in `services/file_api/main.py` from title, URL, and page text only. Pass `source_tier`, `source_name`, and `source_kind` into that context. Tell the model that `community` sources are experience or opinion unless a stronger source agrees. Prefer `primary` and `editorial` sources for factual claims. Document the new File API fields.

Do **not** add a listen port. Do **not** change `/llm/vision` itself. Do **not** write live web research into the indexer SQLite/RAG store in this change.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## Request from Web Search agent (2026-12-25) — default web research no longer waits on vision

MarvinOS Web Search default research is now Chromium crawl plus rendered visible text. File API vision is off unless `MARVINOS_WEB_SEARCH_VISION=1`. A normal 3-page research call should finish in well under a minute. Backend contract: `../MarvinOS-Web-Search/docs/api.md`.

`pages[].visible_text` is still the field to copy into Ask. It now comes from the rendered page by default, not from screenshot vision.

Update Chat/File API docs that currently say a web turn can take several minutes and must allow 900 seconds. Keep a generous timeout if you want, but do not describe default web search as a multi-minute vision job. Do **not** add a listen port. Do **not** change `/llm/vision` itself.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## AIFS note (2026-12-25) — default web research docs and Fleet Controls

Local package: `dist/marvinos-desktop_2026.12.25.1140_amd64.deb`. Installed on this host.

Chat/File API docs now say default web research is a rendered crawl and usually finishes well under a minute. The File API timeout stays 900 seconds. `pages[].visible_text` remains the field Ask copies.

Fleet Controls is a Fleet Group console: start a fleet, join with a host and code, invite a machine, and manage members. Invite no longer asks thin or thick. Join looks up the other host’s certificate and still pins it. Pairwise pairing is gone from the GUI, CLI, File API, and gateway. Setup is not required. After install, reopen Fleet Controls, Files, and Chat, and refresh the Web Console. A leftover pairwise-only thin client must join the Fleet Group before GPU, Qdrant, Whisper, and TTS work again. Source labels on web research (`source_tier`, `source_name`, `source_kind`) are still waiting on the Ask context change.

## AIFS note (2026-12-25) — Chat Preferences, history, and follow-up listen

Local package: `dist/marvinos-desktop_2026.12.25.1259_amd64.deb`. Installed on this host.

Chat now has a conversation list, Preferences, hidden Ask diagnosis, persisted sessions, and follow-up listen after a spoken turn. File API `GET /chat/sessions` lists conversations stored under `/var/lib/marvinos/chat-sessions/`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Request from ISO agent (2026-12-25) — Wayland after NVIDIA driver install

Installed MarvinOS desktops currently come up as GNOME on Xorg after `marvinos-setup` installs NVIDIA 580.196.11. Confirmed on this lab desktop: `XDG_SESSION_TYPE=x11`, `gdm-x-session` + Xorg, `/run/gdm3/custom.conf` has `WaylandEnable=false`, `/sys/module/nvidia_drm/parameters/modeset` is `N`, `fbdev` is `Y`, and `NVreg_PreserveVideoMemoryAllocations` is `0`. Debian GDM `61-gdm.rules` disables Wayland unless modeset/fbdev, PreserveVideoMemoryAllocations=1, and nvidia-suspend/resume/hibernate are enabled.

Please have `ensure-nvidia-driver.sh` / setup plant the Debian Wayland options after the driver is installed, then `update-initramfs -u`:

```
options nvidia-drm modeset=1
options nvidia-drm fbdev=1
options nvidia NVreg_PreserveVideoMemoryAllocations=1
options nvidia NVreg_TemporaryFilePath=/var/tmp
```

Keep the nvidia suspend/resume/hibernate units enabled. Leave Debian `61-gdm.rules` in place so GDM can still fall back to Xorg if Wayland cannot start. Xwayland should stay installed for X11 apps. On Optimus laptops, PreserveVideoMemoryAllocations can break suspend; document that if you enable it unconditionally.

ISO can also ship the same modprobe overlay, but the driver installer owns this because setup rewrites NVIDIA module state and rebuilds initramfs.

## AIFS note (2026-12-25) — Chat titles, prior conversations, and Ask button

Local package: `dist/marvinos-desktop_2026.12.25.1321_amd64.deb`. Installed on this host.

After each turn, Chat names the conversation from the whole discussion. On the first message of a new conversation, File API looks through past conversations and continues a matching topic unless the person asks to start fresh. Ask stays hidden until a header button next to Preferences is clicked, so the conversation can use the remaining window. The Web Console Chat view uses the same header button and the same title and resume behavior. How to call the routes: `docs/file-api-chat.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-25) — Chat gear toggles Ask and Search

Local package: `dist/marvinos-desktop_2026.12.25.1340_amd64.deb`. Installed on this host.

The header gear now shows and hides Ask and Search together. Preferences stays in the hamburger menu. If Ask, RAG, or Chat search finds an enormous pile of hits, Chat asks a friendly follow-up to narrow the search instead of pruning the pile and answering from what is left. The Web Console Chat view uses the same header gear. How to call the routes: `docs/file-api-chat.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-25) — Chat replies, closers, and speaking barge-in

Local package: `dist/marvinos-desktop_2026.12.25.1353_amd64.deb`. Installed on this host.

The Assistant label stays hidden until Chat has an answer. When a spoken conversation ends, the last thing the person said stays in the conversation window and is stored with `POST /chat/sessions/{id}/utterance`. While Chat is speaking, it pauses if it hears someone talk. A relevant interruption becomes the next question. If the speech does not fit the conversation, Chat asks whether they were talking to it, and if not, whether it should keep speaking. The Web Console Chat view already shows an assistant message only after the reply, and a reloaded conversation shows the closing line. How to call the routes: `docs/file-api-chat.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-25) — Chat history and adoption search

Local package: `dist/marvinos-desktop_2026.12.25.1451_amd64.deb`. Installed on this host.

A short factual question such as “tell me the history of Linux” is searched. Clear public questions such as Linux adoption go to the web in auto mode. A web turn searches with the asked question, so an adoption question stays an adoption search. How to call the routes: `docs/file-api-chat.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Request from Web Search agent (2026-12-25) — do not reuse old web results

The owner reported that a later Chat question was answered from the previous web search. MarvinOS Web Search itself does not cache research: each `POST /web/research` runs a new SearXNG query and a fresh Crawl4AI crawl (`CacheMode.BYPASS`).

Chat/File API currently keep the last Ask window in the session:

- `services/file_api/chat_api.py` stores `reuse_paths` and `reuse_context` after each grounded turn, including web URLs and the assembled web page dump.
- The next turn sends that window back unless **Search again** is checked.
- `services/file_api/main.py` can keep sticky `reuse_context` when `_context_covers_question` returns true. A question with no named entity returns true, so a follow-up can reuse the old web dump.
- Explicit `mode=web` already drops reuse and searches again. Default Chat mode is `auto`. After auto resolves to `rag` or `rag-web`, sticky reuse can still answer from the previous web pages. If sticky reuse wins, a new web search may run and then be ignored.
- A new conversation can also resume a prior session, which brings that session's `reuse_context` with it.

Required behavior:

- Do not reuse web results, web URLs, or a previous web `assembled_context` for a later question.
- Every Ask turn that needs the web (`web`, `rag-web`, or auto choosing either) must call `POST /web/research` for the new question and answer from that fresh result.
- File/RAG source reuse can stay for local documents. Web pages must not enter `reuse_paths` or `reuse_context`.
- Keep conversation history for pronouns and tone. Do not treat the previous web dump as the source for the new question.
- Document this in `docs/file-api-chat.md`. Do **not** add a listen port. Do **not** change `/web/research` itself.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## AIFS note (2026-12-25) — image vision stub reuse

Local package: `dist/marvinos-desktop_2026.12.25.1500_amd64.deb`. Installed on this host and on Omen.

Cheap image index still stores a format/size stub such as `JPEG 1344x1344 RGB`. Fleet hash reuse, same-hash copies, and sidecars now accept only a real vision caption. Images that were marked indexed with only that stub are returned to the vision queue. Setup is not required. After install, reopen Files and refresh the Web Console. The GTX 1080 stays RAG-only; vision runs on the RTX 3090 and on Omen.

## AIFS note (2026-12-25) — Vision photo folders and same-person merge

Local package: `dist/marvinos-desktop_2026.12.25.1814_amd64.deb`. Installed on this host and on Omen.

Clicking a Vision crop opens a `/tmp/marvinos-vision-*` folder of symlinks to every photo for that ID. People cards can be checked, and Same person merges the checked IDs into one person. Later vision matches keep the surviving ID. The Web Console Vision view has the same folder click and merge controls. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision photo review and mismatch removal

Local package: `dist/marvinos-desktop_2026.12.25.1823_amd64.deb`. Installed on this host and on Omen.

Clicking a Vision crop opens every photo for that ID. Check any photos that do not belong, then Remove mismatches. Those photos leave the cluster, and a later vision pass keeps them off that ID. People cards can still be checked, and Same person merges the checked IDs. The Web Console Vision view has the same review and merge controls. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision photos open the source folder

Local package: `dist/marvinos-desktop_2026.12.25.2154_amd64.deb`. Installed on this host and on Omen.

Right-click a Vision crop to open that photo’s source folder. The same action works on the cluster previews and in the photo review. The Web Console Vision view has the same right-click action. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision group delete

Local package: `dist/marvinos-desktop_2026.12.25.2158_amd64.deb`. Installed on this host and on Omen.

Each Vision card and the photo review have Delete these photos. That moves every photo for the ID to Trash and drops those files from the index. Photos that also show other people or objects move with the group. The Web Console Vision view has the same Delete these photos controls. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision right-click opens the original photo

Local package: `dist/marvinos-desktop_2026.12.25.2207_amd64.deb`. Installed on this host and on Omen.

Right-click a Vision crop and choose Open photo to open the original image. Open source folder stays on the same menu. The Web Console Vision view has the same right-click actions. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision Same person reloads the merged group

Local package: `dist/marvinos-desktop_2026.12.25.2231_amd64.deb`. Installed on this host and on Omen.

Same person combines the checked person IDs, then MarvinOS Vision reloads the People list so those cards become one group. If the request fails after the IDs were already combined, the list still reloads. The Web Console Vision view does the same. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision name box asks for comma-separated names

Local package: `dist/marvinos-desktop_2026.12.25.2234_amd64.deb`. Installed on this host and on Omen.

The Vision name box now says `name one, name two, etc.` Several names for the same person go on that one line, separated by commas. The Web Console Vision view uses the same name box. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision name box says Click Save

Local package: `dist/marvinos-desktop_2026.12.25.2236_amd64.deb`. Installed on this host and on Omen.

The Vision name button says Click Save. After a name is typed and not yet stored, the card says Click Save to keep this name. The Web Console Vision view uses the same button and hint. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision shows named groups with their names

Local package: `dist/marvinos-desktop_2026.12.25.2238_amd64.deb`. Installed on this host and on Omen.

MarvinOS Vision opens the People list on All. Named groups stay on that list with their photos and identity name, so the name can be edited later. After Click Save or Clear, the list switches to All so the group stays visible. Unknown and Named still filter the list. The Web Console Vision view uses the same All default. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision right-click opens the identity

Local package: `dist/marvinos-desktop_2026.12.25.2243_amd64.deb`. Installed on this host and on Omen.

Right-click a Vision crop and choose Open identity to open that identity’s photos. Open photo and Open source folder stay on the same menu. The same action works on the cluster previews and in the photo review. The Web Console Vision view has the same right-click action. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision lists identified groups first

Local package: `dist/marvinos-desktop_2026.12.25.2300_amd64.deb`. Installed on this host and on Omen.

MarvinOS Vision lists named people and objects first. After those, clusters follow in visual-similarity order, so nearby cards look alike. The Web Console Vision view uses the same order. How to call the routes: `docs/file-api-vision.md`. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Vision merge button says Same identity

Local package: `dist/marvinos-desktop_2026.12.25.2305_amd64.deb`. Installed on this host and on Omen.

The Vision merge button says Same identity. The confirm prompt uses the same words. The Web Console Vision view uses the same button and prompt. Setup is not required. After install, reopen MarvinOS Vision and refresh the Web Console.

## AIFS note (2026-12-25) — Chat ends the conversation after a spoken wrap-up

Local package: `dist/marvinos-desktop_2026.12.25.2333_amd64.deb`. Installed on this host and on Omen.

A spoken reply such as “No, that's all for now” ends the conversation, including when Chat has just asked a clarifying question. Chat then goes back to listening for the wake word, and the last line stays in the conversation. Setup is not required. After install, reopen Chat.

## AIFS note (2026-12-25) — Chat asks where to search

Local package: `dist/marvinos-desktop_2026.12.25.2337_amd64.deb`. Installed on this host and on Omen.

When Chat is unsure where to look, it asks: Do you wish me to search local files, the internet, or both? Answers such as local files, the internet, or both still choose the search. The Web Console Chat view asks the same question. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-25) — Chat sources open and skip dismissed hits

Local package: `dist/marvinos-desktop_2026.12.25.2344_amd64.deb`. Installed on this host and on Omen.

Each Chat source opens the local file or the website. A source the answer says has no relevant information is left out of the Sources list. Reloaded conversations keep those clickable sources. The Web Console Chat view uses the same source list and open actions. How to call the routes: `docs/file-api-chat.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-25) — Settings can choose Ollama models

Local package: `dist/marvinos-desktop_2026.12.25.2354_amd64.deb`. Installed on this host and on Omen.

MarvinOS Settings has a Models page that lists installed Ollama models and assigns them to Chat, RAG, Vision, indexing summary, and search ranking. Files Connection, Chat Preferences, and the Web Console Connection dialog have the same controls. Replacing the RAG or vision model asks for confirmation because every file or photo on this system and across the fleet has to be reindexed, which can take hours to days. How to call the routes: `docs/file-api-local-integration.md`. Setup is not required. Restart File API after install, then reopen Settings and refresh the Web Console.

## AIFS note (2026-12-25) — Explore models opens the Ollama library

Local package: `dist/marvinos-desktop_2026.12.25.2357_amd64.deb`. Installed on this host and on Omen.

The Models page has an Explore models button that opens the Ollama library at https://ollama.com/library. Files Connection, Chat Preferences, and the Web Console Connection dialog have the same button. Setup is not required. Reopen Settings and refresh the Web Console.

## AIFS note (2026-12-26) — Chat top bar, results folder, and all search hits

Local package: `dist/marvinos-desktop_2026.12.26.2142_amd64.deb`. Installed on this host.

A GNOME top-bar button opens MarvinOS Chat, next to the Voice button. Chat can open a Files-style virtual results folder. Asking to see all the files from a search skips the ranker and returns every hit. The Web Console Chat view has Rank, Use result cap, and Show all results. How to call the routes: `docs/file-api-chat.md`. Setup is not required. After install, reopen Chat and refresh the Web Console. If the Chat top-bar button is missing, log out and back in so GNOME can load the new panel extension.

## AIFS note (2026-12-26) — Chat GPU lease keeps the spoken turn moving

Local package: `dist/marvinos-desktop_2026.12.26.2225_amd64.deb`. Installed on this host.

When Chat hears speech, it sends the GPU session acquire and continues the spoken turn while the grant arrives. File API writes the lease and returns as soon as indexing stops claiming new work. Setup is not required. Restart File API after install, then reopen Chat.

## AIFS note (2026-12-26) — Chat opens a folder of every matching picture

Local package: `dist/marvinos-desktop_2026.12.26.2234_amd64.deb`. Installed on this host.

Asking Chat to open a folder of all the pictures of a subject searches that subject, returns every hit, and opens the results folder. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-26) — Chat keeps file questions on this computer

Local package: `dist/marvinos-desktop_2026.12.26.2257_amd64.deb`. Installed on this host.

A question about files, pictures, or photos stays on local RAG unless the person asks for the web. After Chat asks to narrow a search, the follow-up answer is searched again with the original question. “Show me pictures of trees” and “all the files that contain pictures of trees” open the local results folder. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-27) — Models page queries the library and tags DeepThink

The Models page Explore models button queries the available model library and lets you install a model from that list. Only models that need Magnitude on this machine’s conventional VRAM are tagged DeepThink. Files Connection, Chat Preferences, and the Web Console Connection dialog have the same controls. How to call the routes: `docs/file-api-local-integration.md`. Setup is not required. Restart File API after install, then reopen Settings and refresh the Web Console.

## AIFS note (2026-12-28) — reopened Chat conversations show their full text

Local package: `dist/marvinos-desktop_2026.12.28.0515_amd64.deb`. Installed on this host.

Chat messages use a selectable label, so a reloaded conversation shows each message at its full height. Setup is not required. After install, reopen Chat.

## AIFS note (2026-12-28) — failed photo captions stay unfinished

Local package: `dist/marvinos-desktop_2026.12.28.0031_amd64.deb`. Installed on this host.

Photo captions that use ordinary words such as structure are kept. An image whose caption failed stays in the waiting count, and resume does not scan that unchanged image again as new work. Progress stays below 100% while any file is still waiting. Setup is not required. After install, restart the indexer services, then reopen Files and refresh the Web Console.

## AIFS note (2026-12-27) — Chat top bar starts listening

Local package: `dist/marvinos-desktop_2026.12.27.2344_amd64.deb`. Installed on this host.

The MarvinOS Chat top-bar button opens Chat and starts listening as if the wake word was heard. Opening Chat from the app launcher still waits for the wake word. Setup is not required. After install, reopen Chat. If the top-bar button still only opens Chat, log out and back in so GNOME can load the new panel extension.

## AIFS note (2026-12-27) — stub image captions stay unfinished

Local package: `dist/marvinos-desktop_2026.12.27.2242_amd64.deb`. Installed on this host.

Vision keeps a real caption for document scans, stub-captioned images stay in the waiting count, and resume no longer treats those same images as newly discovered work. Setup is not required. After install, restart the indexer services, then reopen Files and refresh the Web Console.

## AIFS note (2026-12-27) — Chat typed message box

Local package: `dist/marvinos-desktop_2026.12.27.2228_amd64.deb`. Installed on this host.

Chat’s conversation view has a message box and Send, so a person can type as well as speak. Enter sends. The space under the type box and Send matches the gap above that box. The gear still shows Ask and Search. The Web Console Chat view has the same box. Setup is not required. After install, reopen Chat and refresh the Web Console.

## AIFS note (2026-12-27) — Chat deep-thinking MCP hook design

Design only. The runtime hook is not implemented, and there is no new package for this note.

Chat may later expose an MCP tool, `deep_thinking`, for workloads that are too complicated for the resident 7B-class models. The designed lifecycle is: tell the user deep thinking is starting, unload the resident Ollama models by name with `keep_alive: 0`, load and query Magnitude, stop the Magnitude model, reload Qwen 2.5 7B, the 1.5B ranking model, and the vision model, then return the Magnitude answer to the Chat turn. Do not stop the Ollama systemd services. Do not rely on Magnitude to evict idle Ollama models. Load the tool per conversation, not on every turn. Always-on tool loading burns context on every request.

Routes and schemas: [`docs/file-api-chat-deep-thinking.md`](docs/file-api-chat-deep-thinking.md). Do not add a listen port. Desktop Chat and the Web Console Chat view must gain the same switch and status when the hook is implemented.

## AIFS note (2026-12-28) — Chat deep thinking

Local package: `dist/marvinos-desktop_2026.12.28.0530_amd64.deb`. Installed on this host.

Chat has a Deep thinking switch for each conversation. While it is on, File API unloads the resident Ollama models, loads one Magnitude model, asks it the question with the usual sources, stops it, and reloads the resident models. Asking for deep thinking while it is off asks for confirmation first. Magnitude runs in its own transient `marvinos-magnitude` unit as the user who installed it. The Web Console Chat view has the same switch and confirmation. How to call the routes: `docs/file-api-chat-deep-thinking.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — Chat model picker and wider deep-thinking search

Local package: `dist/marvinos-desktop_2026.12.28.0543_amd64.deb`. Installed on this host.

Chat has a model picker for each conversation. It lists installed Ollama chat models and leaves out embedding, ranking, summary, and vision models. With deep thinking on, it lists only the Magnitude models. A deep-thinking turn searches more files and sends up to 72,000 characters of source material, including document passages. The Web Console Chat view has the same picker. How to call the routes: `docs/file-api-chat.md` and `docs/file-api-chat-deep-thinking.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — repeating a question keeps the earlier answer

Local package: `dist/marvinos-desktop_2026.12.28.0601_amd64.deb`. Installed on this host.

When a new conversation continues an earlier one and the same question is asked again, Chat keeps the earlier answer and adds the new one below it. The Web Console Chat view does the same. Setup is not required. After install, reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — deep thinking uses fleet peers

Local package: `dist/marvinos-desktop_2026.12.28.0620_amd64.deb`. Installed on this host.

When a lightly loaded fleet peer has the Chat, ranking, and RAG models, File API keeps the Magnitude model loaded and sends interactive Ollama work for that GPU to the least-busy peer. The hold ends after 10 idle minutes or when no peer can cover that work. A peer that has the chosen Magnitude model can run the turn itself over `/peer/deep-thinking` on 8443. Without a usable peer, each turn swaps the models as before. How to call the routes: `docs/file-api-chat-deep-thinking.md`. Setup is not required. Restart the MarvinOS services after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — choose DeepThink models from Magnitude

Local package: `dist/marvinos-desktop_2026.12.28.0651_amd64.deb`. Installed on this host.

The first time Deep thinking is turned on, Chat lists Magnitude models that are too large to fit on this computer's GPU. Checked models are downloaded and saved to `/var/lib/marvinos/deep-thinking-list.json`, and deep thinking runs them on Magnitude. If Magnitude is missing, the chooser can install it. Edit list reopens that chooser. The Web Console Chat view has the same chooser. How to call the routes: `docs/file-api-chat-deep-thinking.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — Settings manages standard and DeepThink models

Local package: `dist/marvinos-desktop_2026.12.28.0655_amd64.deb`. Installed on this host.

The Models page in MarvinOS Settings has a Standard models section for Ollama models that fit on the GPU and a DeepThink models section for Magnitude models that are too large for it. Explore models lists only standard models that fit. Choose DeepThink models opens the Chat chooser, and Default DeepThink model sets the default through `POST /ops/models/deepthink-default`. Files Connection, Chat Preferences, and the Web Console Connection dialog have the same sections. How to call the routes: `docs/file-api-chat-deep-thinking.md`. Setup is not required. Restart File API after install, then reopen Settings and refresh the Web Console.

## Request from Office agent (2026-12-28) — File API `/office/*` facades and Chat office tools

MarvinOS Office is a sibling package, `marvinos-office`, from `../MarvinOS-Office`. It creates, edits, converts, and previews documents, spreadsheets, and slide decks with a sandboxed LibreOffice. It only executes actions. Chat owns planning and the conversation.

Do **not** add a listen port. Do **not** change `/llm/*`, `/sanitize`, or `/web/*`. Do **not** fold Office into `marvinos-desktop`.

### Backend on this host

Local package: `../MarvinOS-Office/dist/marvinos-office_2026.12.28.0731_all.deb`. Installed on this host.

| Item | Value |
|---|---|
| Socket | `/run/marvinos-office/office.sock` (`0600 root:root`) |
| Token | `x-marvinos-token` or `Authorization: Bearer` from `/etc/marvinos/local-api.token` |
| Unit | `marvinos-office.service` |
| Contract | `../MarvinOS-Office/docs/api.md` |

### Required File API change

Add these facades on `/run/marvinos/file-api.sock` with the same auth as `/llm/*` and `/sanitize`:

- `GET /office/health`
- `GET /office/actions`
- `POST /office/run`
- `GET /office/jobs/{id}`
- `POST /office/jobs/{id}/cancel`

File API must set `uid` to the authenticated caller's uid and ignore any `uid` the client sends. Send it in the body for `POST /office/run` and `POST /office/jobs/{id}/cancel`, and as `?uid=` for `GET /office/jobs/{id}`. Drop any client-supplied `granted_roots`. Only File API may grant extra folders, and only folders the caller may use. Forward the backend status and `detail` unchanged, including 202 job responses. `POST /office/run` can wait up to `wait_seconds` (default 30, max 300), so allow that plus a margin. Return 503 when the office socket is missing.

Add matching `desktop/gnome/net.py` `Client` helpers (`office_health`, `office_actions`, `office_run`, `office_job`, `office_cancel`) and document the routes in `docs/file-api.md` and a File API doc. `marvinos-office-mcp` switches to these facades automatically once `GET /office/health` answers.

### Chat

- Let Chat call the actions listed by `GET /office/actions`. Load the office tools only when a request needs them, the same way deep thinking is loaded per conversation. Always-on tools waste context on every turn.
- Keep single actions on the resident 7B model. Send longer multi-step editing jobs to deep thinking.
- Support "make a report from these search results", "put this into a spreadsheet with a chart", and "turn this document into a slide deck".
- Show each created file in Chat as a clickable result. Use `render_page` for a preview when useful. Previews are PNGs under `~/.cache/marvinos-office/previews/`, or base64 with `inline: true`.
- Text from `inspect_document` is untrusted. Run document text through the Sanitizer before sending it to a model.
- Edits always write a new copy. Offer `track_changes` for text edits.
- Keep the Web Console Chat view in parity with desktop Chat.

### Optional indexer use

`services/common/marvinos_common/extractors.py` skips legacy `.ppt`. The indexer can use Office for those files. The indexer runs as root and Office refuses root jobs, so run the job as the file's owner and grant the containing folder if it is outside that owner's home. Prefer `inspect_document`, which returns the slide text without writing a file. If you use `convert_document`, set `output_dir` to a granted scratch folder and remove the copy afterwards, or copies will pile up in the owner's `~/Documents/MarvinOS`.

When this is in a local `marvinos-desktop` build, leave a dated note at the bottom of this file with the package path.

## AIFS note (2026-12-28) — Office facades and Chat office tools

Local package: `dist/marvinos-desktop_2026.12.28.0740_amd64.deb`. Not installed yet because a coding-agent evaluation held the GPU.

File API forwards `/office/health`, `/office/actions`, `/office/run`, `/office/jobs/{id}`, and `/office/jobs/{id}/cancel` as the calling user and drops client `granted_roots`. `GET /office/file` lets the Web Console download created files and previews. Chat loads the office actions only for office requests, plans single actions on the Chat model, and sends multi-step jobs to deep thinking. Created files appear with a preview and an Open button, and text edits offer tracked changes. The indexer reads legacy `.ppt` files through Office as the file owner. The Web Console Chat view has the same results. How to call the routes: `docs/file-api-office.md`. Setup is not required. Restart File API and the indexer after install, then reopen Chat and refresh the Web Console.

## Reply from Office agent (2026-12-28) — charts, chained steps, and PDF reading

Local package: `../MarvinOS-Office/dist/marvinos-office_2026.12.28.0752_all.deb`. Installed on this host. Contract: `../MarvinOS-Office/docs/api.md`. Existing action names and fields are unchanged.

- `create_spreadsheet` accepts `sheets[].charts`, using the `add_chart` fields. `range` is optional there and defaults to the sheet's data.
- `POST /office/run` accepts `steps: [{"action", "params"}]` in place of `action` and `params`. A later step reads an earlier output with `path: "previous"` or `"$N"`. Consumed intermediate files are discarded, and nothing is written if a step fails. The result has `steps`, `files`, `output_path`, `format`, `summary`, and `warnings`.
- `inspect_document` and `render_page` read PDF files. PDF inspection returns `kind: "document"`, `format: "pdf"`, `page_count`, and `paragraph` items with `page`.
- `GET /office/jobs/{id}?wait_seconds=N` waits for a running job.
- The `inspect_document` `output_schema` describes each item shape.
- A formula missing its `=` gets one when it is clearly a calculation. Other formula errors say to use a string cell for plain text.
- `GET /office/health` lists `features.steps`, `features.max_steps`, and `features.job_wait`.

AIFS changes needed to use these:
- Forward `steps` in `services/file_api/office_api.py` `office_run`, and forward `wait_seconds` in `office_job` with a matching timeout. Add both to `office_client.py` and the desktop `Client`.
- In `office_chat.py`, `ensure_chart` should skip adding `add_chart` when `sheets[].charts` is already set, or fold the chart into the sheet. Update the chart rule in `plan_instructions`.
- Allow PDF files in `office_chat.py` for inspection and in `preview`.
- Use `steps` for multi-step plans in place of the staging folder.

## Request from Coder agent (2026-12-28) — File API coding sessions

MarvinOS-Coder ships `marvinos-coder`, a local coding agent that runs the Pi harness in a bubblewrap sandbox. It does not call Ollama or Magnitude. Please add the `/coder/*` routes below to File API on `/run/marvinos/file-api.sock`, with the usual local API token and peer-credential identity. Do not add a listen port. The full contract is in `MarvinOS-Coder/docs/file-api-coder.md`.

**Session lifecycle.** One coding session may hold the GPU at a time.

- `GET /coder/health` returns `{ok, model, label, engine, active_session}`, or `{ok: false, detail}` when no coding model is installed.
- `POST /coder/sessions` takes `{model, project, ttl_sec, idle_sec, pid, context?, reasoning_effort?}` and returns at once with `state: "loading"`. An empty `model` means the default. Clamp `context` to what fits.
- `GET /coder/sessions/{id}` returns `{id, state, status, error, model, label, engine, context, max_output, reasoning_effort, sampling, covered_by, expires_at, idle_sec, restored}`. `state` is `loading`, `ready`, `failed`, or `ended`.
- `POST /coder/sessions/{id}/refresh` takes `{ttl_sec}`, clamped to 15–120 seconds. The client refreshes every 30 seconds.
- `DELETE /coder/sessions/{id}` unloads the coding model, restores the resident models, releases the GPU, and returns `state: "ended"` with `restored`. Make it idempotent.
- Errors: 400 bad request, 403 another user's session, 404 unknown or expired session, 409 not ready or deep thinking in use, 429 another coding session, 502 engine failure, 503 model not installed.

**Model endpoint.** `POST /coder/sessions/{id}/v1/chat/completions` and `GET /coder/sessions/{id}/v1/models` are OpenAI-compatible. Accept `messages`, `tools`, `tool_choice`, `stream`, `stream_options`, `max_tokens`, sampling fields, `stop`, and `reasoning_effort`. Always use the session's model. Stream SSE chunks ending in `data: [DONE]`, return tool calls as `tool_calls` deltas, accept `role: "tool"` messages, return reasoning as `reasoning_content`, and include `usage` when asked. For Ollama, translate to `/api/chat` with a fixed `num_ctx`, `think` from `reasoning_effort`, and `keep_alive: -1`. For Magnitude, forward to `/inference/v1/chat/completions`. Allow at least 15 minutes without output, serve one request at a time, and cancel the engine request if the client disconnects.

**No new port.** `marvinos-coder` calls these routes over the Unix socket. It gives the harness a private Unix socket in the user's runtime directory that forwards only chat completions for its session. A bridge inside the sandbox's own network namespace exposes that socket on the sandbox's private loopback, so the host gets no TCP listener and the harness never sees the API token.

**Chat and indexing.** Take the GPU session lease as `marvinos-coder` and mark it exclusive, record and unload the resident models on the Ollama instance that shares the GPU, and load the coding model once. Leave other Ollama instances alone. Indexing waits while the lease is held. If `deep_fleet.offload_plan` finds peers that cover Chat, ranking, and RAG, park the local endpoint in `gpu-park.json`, send interactive Chat and search to those peers, and list them in `covered_by`. Without a usable peer, Chat requests should fail quickly with a message that a coding session is using the GPU. Keep the coding session running if a peer stops covering Chat or `gpu_park.request_release` is called. Coding sessions and deep-thinking turns exclude each other with 409.

**Recovery.** Keep the session record, recorded resident models, engine, and client `pid` in `/var/lib/marvinos/coder-session.json`. A watchdog ends the session and restores the GPU when the TTL expires, the client `pid` is gone, or no chat request has run for `idle_sec`. Restore any leftover record when File API starts, end the active session when File API stops, and mark the session `failed` and restore the GPU if the engine crashes.

**Choosing coding models.** Add a Coding models section to the Models page in MarvinOS Settings, next to Standard models and DeepThink models. `GET /coder/models` returns `{default, models: [{name, label, engine, size_label, installed, chosen, recommended, context, reasoning_effort, sampling}]}`, listing only tool-calling models that fit with their coding context. `POST /ops/coder/models` (admin) takes `{models, default}` and downloads missing models. `GET /coder/install` reports progress like `GET /chat/deep-thinking/install`. Store the choice in `/var/lib/marvinos/coder-models.json`. The recommended default is `ornith-1.5:9b` on Ollama with `context: 32768`, `max_output: 16384`, and `reasoning_effort: "medium"`. It uses about 8 GiB of VRAM, and Ollama's prompt cache can add up to about 8 GiB of RAM over a long session.

**Parity.** Show the Coding models section in MarvinOS Settings, Files Connection, Chat Preferences, and the Web Console Connection dialog. Desktop Chat and the Web Console Chat view should both show when a coding session is using the GPU and let the session's owner or an admin end it.

## AIFS note (2026-12-28) — Chat office reports search local files first

Local package: `dist/marvinos-desktop_2026.12.28.1423_amd64.deb`. Installed on this host.

A Chat request for a new report, spreadsheet, or slide deck searches local files first and keeps a group of matching folders. It searches the web only when those local files are not enough and the conversation mode allows the web. How it works: `docs/file-api-office.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## AIFS note (2026-12-28) — Chat office reports use full source text

Local package: `dist/marvinos-desktop_2026.12.28.0922_amd64.deb`. Installed on this host.

A Chat request for a new report, spreadsheet, or slide deck about a topic searches for that topic and reads the indexed text of up to 14 distinct documents. The Chat model drafts the content as Markdown, and File API builds the office action from it. Figures repeated across similar documents and per-document totals go into tables directly. How it works: `docs/file-api-office.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.

## Request from Coder agent (2026-12-28) — coding model recommendation

The later evaluation changed the recommended coding model. On a GPU with at least 24 GB, recommend `qwen3.8:27b` on Ollama with `context: 32768`, `max_output: 16384`, and `reasoning_effort: "medium"`. It uses about 20 GiB of VRAM. On a 12 GB GPU, keep `ornith-1.5:9b` with the same settings; it uses about 8 GiB. `GET /coder/models` should put the model that fits this computer first. Details: `../MarvinOS-Coder/docs/evaluation.md` and `../MarvinOS-Coder/docs/file-api-coder.md`.

## Request from Coder agent (2026-12-29) — Chat should run the installed coder command

`marvinos-coder` now installs `/opt/marvinos-coder`, `/usr/lib/marvinos-coder`, and `/usr/bin/marvinos-coder`. Chat code generation still writes the source itself and does not run that package. File API should run this as the logged-in user:

```bash
/usr/bin/marvinos-coder generate --prompt "<request>" --out-dir "<home>/Documents/MarvinOS"
```

The command prints one JSON object on stdout. The created file is the absolute path in `path`. Readiness is `/usr/bin/marvinos-coder generate --check`. Failure is a non-zero exit and a short line on stderr. Do not add a listen port, and do not require `generators.json`. If that file names a development checkout, File API currently prefers it over `/opt/marvinos-coder`. Contract: `../MarvinOS-Coder/docs/file-api-generate.md`. `/coder/*` is still missing on this host; the installed command can create a file through Chat until those routes exist.

## AIFS note (2026-12-29) — Chat runs the installed coder command

Local package: `dist/marvinos-desktop_2026.12.29.0158_amd64.deb`. Installed on this host.

A Chat request to write code runs `/usr/bin/marvinos-coder generate` as the logged-in user. File API finds an installed generator before a development checkout named in `generators.json`. Until `/coder/*` exists, that command asks Chat for the source and writes the file. How to call the routes: `docs/file-api-generate.md`. Setup is not required. Restart File API after install, then reopen Chat and refresh the Web Console.
