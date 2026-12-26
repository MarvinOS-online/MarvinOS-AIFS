# AIFS feature plan: update snapshots, OCR, LAN share, disk space, CLI, crash-to-Chat

**Status:** Phase one implemented in AIFS. OCR/QR and LAN share deferred.  
**Saved:** 2026-12-23  
**Owners:** AIFS (Files, Chat, Web Console, File API, peer gateway, packaging). ISO owns installer staging, live rescue launcher, and firewall policy. Umbrella owns published pins.  
**Scope:** Features that belong exclusively to MarvinOS-AIFS. This plan does not change NVIDIA policy, the model list, or the 12 GiB full-host floor.

## 1. Sequencing

The owner scheduled AIFS phase one on 2026-12-23:

1. `marvinos` CLI skeleton
2. Snapshot before every system update
3. Disk-space view in Files
4. Crash or failed service to local Chat

Deferred past phase one:

- Screen OCR and QR capture
- LAN share of a file or clipboard

The owner asked AIFS to implement all four phase-one slices, including snapshot-before-update. ISO rescue-launcher publication remains an ISO handoff item.

The snapshot engine, peer send/receive, and rescue command already exist in AIFS. Keep 8443 and 8444 unchanged. ISO phase one firewall leaves those ports open to anybody on the LAN; AIFS does not add a fleet-only listen rule.

After the applicable gate, implement phase one in the order in section 9. Do not implement deferred features in phase one.

## 2. Current-state inventory

| Area | What exists now | Paths |
|---|---|---|
| Product rules | AIFS owns the `.deb`, apt stays on Pages, ISO pins the Release | `AGENTS.md`, `readme.MD` |
| Snapshots | Create, delete, restore, schedule, 25% cap, `/boot`+ESP archives, LUKS-peer send/receive | `services/common/marvinos_common/snapshots.py`, `services/common/marvinos_common/snapshot_transfer.py`, `desktop/gnome/snapshots_dialog.py`, `services/file_api/main.py` (`/ops/snapshots*`), `services/web_ui/static/index.html`, `native/systemd/marvinos-snapshot.service`, `native/systemd/marvinos-snapshot.timer` |
| Rescue | Live-media restore command | `native/bin/marvinos-snapshot-rescue`, `services/common/marvinos_common/snapshot_rescue.py` |
| Snapshot plan | Local v1 done; ISO launcher still outstanding | `docs/plans/snapshot-implementation.md` |
| Updates | Package seeds Pages apt source and allows unattended upgrades from origin `MarvinOS-AIFS` | `packaging/marvinos-desktop/build-deb.sh`, `packaging/marvinos-desktop/apt/sources.list.d/marvinos-aifs.list`, `packaging/marvinos-desktop/apt/apt.conf.d/51marvinos-aifs`, `readme.MD` |
| Files UX | Header actions for Failed queue, Drive health, filesystem health, Ops insights, Snapshots | `desktop/gnome/files_app.py`, `desktop/gnome/drive_health_dialog.py`, `desktop/gnome/ops_dialog.py` |
| Chat | Local ask UI; answers today are grounded in indexed files | `desktop/gnome/chat_app.py`, `prompts/answer.txt` |
| Health | Loopback checks for TTS, File API, ranker, context, Ollama, Whisper, desktop agent | `native/bin/health-native.sh`, File API `GET /health` |
| Peers | HTTPS peer gateway on 8443, TLS fleet channel, CLI join/invite/status | `services/peer_gateway/main.py`, `services/peer_gateway/cli.py`, `marvinos-peer` in `packaging/marvinos-desktop/build-deb.sh` |
| Models | `qwen2.5:1.5b`, `qwen2.5:7b`, `qwen3-embedding:0.6b`, `qwen3-vl:4b` | `native/env/ollama-models.txt` |
| Web Console | Port 8444, parity target for Files controls | `services/web_ui/`, `readme.MD` |
| Commands today | `marvinos-chat`, `marvinos-files`, `marvinos-peer`, `marvinos-setup`, `marvinos-snapshot-rescue`, `marvinos-native`, `marvinos-restore-nvidia-driver` | `packaging/marvinos-desktop/build-deb.sh` |

There is no `marvinos` command center, no pre-update snapshot hook, no screen OCR/QR tool, no LAN file/clipboard share, and no disk-space view in Files. Drive health remains SMART only.

Phase one implements the command center, pre-update snapshots, disk-space view, and crash-to-Chat. OCR/QR and LAN share stay documented below for a later phase.

## 3. Decisions and UX

### 3.1 Snapshot before every system update

**Covered update paths**

- `sudo marvinos update` — the supported wrapper. It snapshots, then runs the package update.
- Interactive `apt upgrade` / `apt full-upgrade` when the transaction upgrades `marvinos-desktop` or performs a general system upgrade.
- Unattended upgrades that install from origin `MarvinOS-AIFS`, which today is enabled only for that origin by `51marvinos-aifs`.
- A single unrelated `apt install` of some other package does not take a snapshot.

Plain `apt` is covered by an apt `DPkg::Pre-Invoke` hook installed by the `.deb`, so unattended-upgrades cannot skip the snapshot. `marvinos update` is the documented human path and calls the same hook logic before apt runs.

**Automatic or prompted**

- Unattended and `marvinos update --yes`: automatic snapshot, no prompt.
- Interactive `marvinos update` and Files/Web **Update**: show that a snapshot will be taken, then proceed. The snapshot itself is automatic once the user confirms the update.
- Raw interactive `apt upgrade`: automatic snapshot with a terminal message naming the snapshot id. No extra prompt, because apt is already interactive.

**25% budget**

Use the existing snapshot store and cap. Before creating the pre-update snapshot, prune with the existing rules. Never delete the newest local snapshot to make room. If the store is still over the cap after prune, the update stops.

Pre-update snapshots are normal local generations, `kind=pre-update`, with a comment naming the apt transaction. They count toward **Keep last N snapshots from this machine**. The snapshot created for the update in progress is pinned until that update finishes and the user has had a chance to roll back. Scheduled snapshots stay on their own timer and are not replaced by pre-update snapshots.

**Failure behavior**

If snapshot create fails, the update stops and apt does not unpack packages. If the root filesystem cannot take MarvinOS snapshots, unattended update stops. An interactive update may continue only after the operator confirms that no rollback snapshot will exist.

**Rollback path**

After a bad update, restore the pre-update snapshot from Files, the Web Console, or `marvinos snapshot restore`. That is the existing restore path: safety snapshot, `@` + `@home`, `/boot` and ESP archives, reboot. Live-media rescue stays `marvinos-snapshot-rescue`.

**Surfaces**

- CLI: `marvinos update`, `marvinos snapshot list`.
- Files and Web Console: **Update** next to Snapshots, plus the pre-update generation in the local snapshot list.
- No new top-level restore button. Restore stays inside Snapshots.

### 3.2 Screen OCR and QR capture

**Deferred past phase one.** Do not implement this slice until the owner schedules it.

**Entry point**

A GNOME desktop action, **Capture text**, with its own `.desktop` file and optional keyboard shortcut. Also `marvinos ocr` and a Chat button **Paste capture**. Files does not own screen capture. Chat may receive the extracted text only when the user chooses **Send to Chat**.

**Wayland capture**

Use the XDG desktop portal interactive screenshot on GNOME Wayland. The user selects a region. Do not use X11 capture tools as the primary path. The cropped image stays in a user runtime directory and is deleted after OCR or QR decode.

**OCR path**

Reuse `qwen3-vl:4b`. Do not add a new model and do not add Tesseract in the first OCR slice. On a full host the crop is sent to local Ollama. The existing vision role serializes the job so OCR does not start a second unmanaged model load.

QR decode is local and separate from the vision model. Add Debian package `zbar-tools` as a dependency. QR values are secrets: decode on this machine, copy to the clipboard, never auto-open a URL, never upload, and never send the QR image to the provider.

**Thin client**

Screen capture stays local. OCR of ordinary text may go to the paired provider over the existing peer TLS channel, because the thin client has no local `qwen3-vl:4b`. If the provider is down, OCR is disabled with a clear message. QR decode stays local even on a thin client.

**Headless**

Live screen capture is out of scope. `marvinos ocr --image PATH` may OCR or decode a saved image.

### 3.3 LAN share of a file or clipboard

**Deferred past phase one.** Do not implement this slice until the owner schedules it. Later work should reuse the existing fleet/peer channel on 8443.

**Transport**

Reuse the existing fleet/peer channel on port 8443. Do not add a new service or port. Require Fleet Group membership and the existing ML-KEM TLS path. A machine that is merely on the LAN, and not in the fleet, cannot receive a share.

**Discovery, trust, confirmation**

The destination list is the current fleet roster. No new invite flow. The sender picks a member in Files or Chat. The receiver gets a desktop notification and a Files/Web **Incoming shares** list, and must accept before the file is written or the clipboard is replaced. Clipboard shares are not applied automatically.

**Thin client and provider down**

Share does not need a GPU or Ollama. A thin client can send and receive. If the destination peer gateway is down, the send fails and nothing is written. Provider model outage does not block share.

**Limits**

Default destination for an accepted file: the receiver's Downloads directory, without overwrite. Clipboard share is text or a single image, size-capped. No public link and no relay outside the fleet.

**Firewall**

No new port. ISO later only needs to keep 8443 available on the LAN, which the peer gateway already requires. This plan does not implement firewall rules.

### 3.4 Disk-space view

Add a Files header action **Disk space**, next to Drive health, and the same control in the Web Console.

Do not wrap the UI around baobab as the MarvinOS view. Baobab may be offered as **Open GNOME disk usage** on a full desktop if the binary is already installed, but the MarvinOS view is a local summary:

- whole-root usage, with a Home filter
- largest indexed directories from the existing index, not a second crawler of the whole disk on every refresh
- snapshot-store usage and the 25% cap, including received copies
- free space

Drive health / SMART stays in the existing Drive health dialog. Disk space does not show SMART attributes.

Headless hosts get `marvinos disk --json`. Thin desktops get the same Files view; the index summary is local.

### 3.5 `marvinos` command center

Install `/usr/bin/marvinos` as the documented dispatcher.

Phase one commands:

```text
marvinos health [--json]
marvinos snapshot list|create|restore|send [--json]
marvinos peer status|list [--json]
marvinos update [--yes]
marvinos disk [--json]
marvinos diagnose [--unit NAME] [--json]
marvinos setup
```

Deferred until OCR/QR or LAN share is scheduled:

```text
marvinos ocr [--image PATH] [--json]
marvinos share send|inbox|accept
```

Existing commands remain aliases and keep working:

- `marvinos-chat`, `marvinos-files`
- `marvinos-peer` → also `marvinos peer ...` for status/list; join, invite, and fleet mutation stay on `marvinos-peer` until a later CLI slice
- `marvinos-setup` → `marvinos setup` still execs the same setup script and the same exit codes
- `marvinos-snapshot-rescue` stays a separate root rescue command
- `native/bin/health-native.sh` stays the health probe used by `marvinos health`

**Privilege**

No sudo: `health`, `snapshot list`, `peer status`, `disk`, Chat launch. Deferred later: `ocr`, share send of a user-owned file.

Sudo: `snapshot create`, `snapshot restore`, `snapshot send` if the engine requires root, `update`, `setup`, `diagnose` when reading the system journal.

**Machine-readable output**

Every subcommand accepts `--json` and prints one JSON object. Chat can call that later. Secrets are omitted from JSON.

**Not moved from ISO**

`calamares-install-marvinos` and `marvinos-rescue` stay installer/ISO commands. This CLI does not replace them.

### 3.6 Hand a crash or failed service to local Chat

**Triggers, all three**

- Files **Ops insights** and the Web Console gain **Ask Chat about this failure**.
- A desktop notification when a MarvinOS unit enters `failed`, with **Ask Chat**.
- `marvinos diagnose` and `marvinos diagnose --unit NAME`.

**Context gathered**

- unit name and `systemctl is-failed`
- a short journal excerpt
- `health-native.sh` output
- File API `/health` and `/status` summary

Redact local API tokens, peer tokens, invite codes, fleet keys, LUKS passphrases, key files, and private key paths' contents. Do not attach core dumps or home-directory file contents.

**Who answers**

- Full host: local `qwen2.5:7b`.
- Thin client: the paired provider's Chat path, same model class, still on the LAN peer channel.
- If the answering model is unavailable, show the gathered context and say Chat cannot answer yet.

**Not a file-RAG question**

Add `prompts/diagnose.txt`. Chat opens with mode `host-diagnosis`. That mode does not retrieve indexed files and does not use `prompts/answer.txt`. The prompt tells the model to explain the failure from the supplied host context only, and to say when the context is insufficient.

## 4. Service, API, and systemd changes

| Feature | Change |
|---|---|
| Update snapshots | New apt `DPkg::Pre-Invoke` snippet in the `.deb`. `marvinos update` calls the same pre-update snapshot helper. File API gains no second snapshot store. Optional `GET /ops/update/status`. |
| OCR/QR | Deferred past phase one. |
| LAN share | Deferred past phase one. |
| Disk space | File API `GET /ops/disk-space` using existing index stats, `statvfs`, and snapshot `space_status()`. |
| CLI | `/usr/bin/marvinos` wrapper. Subcommands call existing APIs and scripts. |
| Crash-to-Chat | Desktop agent or a small user service watches MarvinOS units and sends a local notification. Chat accepts a diagnose payload on localhost only. |

No change to setup exit codes. Snapshot timer and rescue command stay as they are.

## 5. Data, privacy, and secrets

- Phase one features stay on the machine or on the existing fleet LAN channel. No cloud agent.
- Deferred OCR/QR, when scheduled: screen crops and QR images are deleted after use. QR clipboard contents are treated as secrets. The UI must not navigate to a decoded URL.
- Deferred LAN share, when scheduled: payloads are accepted only from fleet members and only after local confirmation.
- Diagnose bundles redact tokens, keys, invite codes, and LUKS material before Chat or `--json` output sees them.
- Snapshot rollback uses the existing LUKS-at-rest store. This plan does not add an unencrypted snapshot export.
- MarvinOS-authored code remains AGPLv3 with the separate AS-IS notice.

## 6. Offline plant and setup contract

No new model weights. No new offline-plant directory. No change to setup exit codes or `marvinos-setup` bring-up.

Package dependency impact:

- Phase one adds no new Debian Depends for OCR. `zbar-tools` and optional `wl-clipboard` wait until OCR/QR is scheduled.
- Disk space does not require baobab.

Those are Debian dependencies of `marvinos-desktop`, not a new consume path. An offline ISO must already contain those dependency packages in its Debian pool when the feature ships. That is a restage/pool check for ISO later, not an AIFS offline-layout change.

Because this plan does not create a new setup, offline-layout, or port contract, it does not append a note to the umbrella `AGENTS.md`.

## 7. Thin / full / headless matrix

| Feature | Full desktop | Thin desktop | Headless |
|---|---|---|---|
| Snapshot before update | Yes | Yes, same btrfs engine | Yes, CLI and apt hook |
| Disk-space view | Files + Web | Files + Web | `marvinos disk` |
| `marvinos` CLI | Yes | Yes | Yes |
| Crash to Chat | Local 7b | Provider Chat | `marvinos diagnose --json`; Chat if a local session exists |
| Screen OCR | Deferred | Deferred | Deferred |
| QR capture | Deferred | Deferred | Deferred |
| LAN share | Deferred | Deferred | Deferred |

## 8. Test plan

**Unit**

- Pre-update helper refuses to continue when snapshot create fails or the store remains over cap.
- Pre-update generations are listed as local snapshots and are not classified as received copies.
- Diagnose redaction removes tokens, invite-shaped secrets, and key material.
- `marvinos --json` output contains no secret fields.
- Disk-space summary includes snapshot cap fields and does not call SMART.
- Deferred OCR/QR tests wait until that slice is scheduled.

**Host**

- On a btrfs/LUKS desktop, `marvinos update --yes` creates a `pre-update` snapshot before packages change.
- Forced snapshot failure leaves the installed package version unchanged.
- Files and Web Console both show the pre-update snapshot and the Disk space view.
- Stopping a MarvinOS unit produces a notification and a Chat diagnosis that does not search indexed files.
- Deferred OCR/QR and LAN-share host tests wait until those slices are scheduled.

**ISO e2e later**

- Fresh install still boots, then apt upgrade of `marvinos-desktop` takes a snapshot first.
- Rescue launcher still starts `marvinos-snapshot-rescue`. This plan does not change that command.
- No new listening port appears beyond 8443 and 8444. Phase one firewall keeps those ports open to anybody on the LAN.

## 9. Implementation order

Phase one, smallest safe slice first:

1. **CLI skeleton.** `marvinos health`, `marvinos snapshot list`, `marvinos peer status`, `--json`, aliases unchanged.
2. **Snapshot before update.** Apt pre-invoke hook, `marvinos update`, pin the in-progress pre-update snapshot, Files/Web Update entry and rollback pointer. Wait for the rescue-publication gate in section 1 unless the owner parks it.
3. **Disk-space view.** File API summary, Files button, Web Console parity.
4. **Crash to Chat.** Redacted diagnose bundle, `prompts/diagnose.txt`, Files/Web/notification/`marvinos diagnose`.

Deferred:

5. **OCR/QR.**
6. **LAN share.**

Each phase-one slice ships Files and Web Console together when the slice has a Files-facing control. Each slice that changes the `.deb` ends with a package rebuild. Release publication stays a separate owner request.

## 10. ISO handoff

When implementation later lands, ISO needs:

- Restage the new `marvinos-desktop` `.deb` and bump the AIFS release pin. That pin bump is an ISO/umbrella action at publication time, not part of this plan file.
- Phase one adds no OCR Depends. Restage `zbar-tools` only when OCR/QR is scheduled.
- No new port. Web Console stays 8444. Peer gateway stays 8443.
- No new setup exit code and no new offline-plant directory.
- Docs: user-facing update, disk-space, diagnose, and `marvinos` CLI notes belong in AIFS `readme.MD` when implemented. ISO docs only need to say the installed package provides those commands.
- Rescue: keep using `marvinos-snapshot-rescue`. Do not add a second restore procedure.
- Firewall remains ISO-owned. Phase one asks ISO to default-deny other inbound ports, keep 8443 and 8444 open to anybody on the LAN, and open 22 when SSH is installed.

## 11. Open questions for the project owner

1. Recorded for phase one: a general Debian `apt upgrade` and a MarvinOS package update both take a snapshot. A single unrelated package install does not.
2. Recorded for phase one: the pre-update snapshot stays pinned for 7 days, or until the user deletes that snapshot.
3. Recorded for phase one: Chat displays diagnose output through File API `host-diagnosis`. Chat does not run `marvinos --json` itself.

Deferred-slice questions, not blocking phase one:

4. For OCR, is `qwen3-vl:4b` acceptable even when it is slower and shares the GPU with the desktop, or should a later slice add local Tesseract for plain text while keeping the vision model for harder captures?
5. Should an accepted shared file land in Downloads, or in a dedicated `~/MarvinOS Share` directory?
