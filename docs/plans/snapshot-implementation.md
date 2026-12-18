# Snapshot implementation plan

**Status:** Saved for later — **do not execute now.**  
**Saved:** 2026-12-12  
**Owners:** AIFS (Files / Web UI / snapshot engine); ISO agent (rescue docs/helpers, layout unchanged until asked)

## Sequencing (before this work)

1. Get the **installer** up to speed (offline plant, licenses, first-boot).
2. Bring up a **remote MarvinOS peer** with the correct configuration (LUKS + btrfs root, plain ext4 `/boot`, ESP).
3. Likely **reinstall this host** (e.g. Blackbox) via that installer so local layout matches.

Only after peers exist with the right disk layout should this plan be scheduled for implementation.

---

## Goals

- Local rollback as close to “immutable” as this layout allows without remote backup.
- Paired recovery of **root + `/boot` + ESP**.
- Optional off-host copies **only to LUKS MarvinOS peers**.
- Files app (source of truth) + Web Console parity.

## Installer layout (unchanged)

| Mount | FS | Notes |
|---|---|---|
| `/boot/efi` | FAT32 ESP | Not a snapshot FS; **v1 archives ESP** onto btrfs with `/boot` |
| `/boot` | plain **ext4** (~1 GiB) | Kernels/initrd/grub.cfg; outside LUKS on purpose |
| `/` | **btrfs** on **LUKS** | Whole OS root snapshotted (default: no separate data partitions) |

Thin clients included when installed with this layout.

## Local snapshot contract

1. **Archive first:** compressed **full** archives of ext4 `/boot` **and** ESP → store on btrfs (paths implementer-chosen).
2. **Then** take a btrfs subvolume snapshot of the **entire** root OS.
3. **At rest:** covered by existing LUKS on `/`.
4. **`/boot` + ESP:** always **full** archive each time (small; no tar deltas).
5. **Checksums** on archives (and outbound payloads); verify on restore / after send.

## Off-host copies (v1)

- **Only to another MarvinOS peer.**
- Peer **must have LUKS** on snapshot-capable root (reject / hide non-LUKS peers).
- UI destination = **select peer** (no free-form SCP, no “other disk” picker in v1).
- Transport/path/layout: use peer channel + **MarvinOS secrets store**; details left to implementer.
- Root send: **full** + **incremental** via `btrfs send` / `btrfs send -p`.
- Each generation still carries matching **full** `/boot` + ESP archives.

## Restore

- **Local:** roll root snapshot + extract matching `/boot` + ESP archives.
- **From peer:** when chain is complete.
- **Incremental root chain:** restore only if **full baseline + every incremental in order** exists. UI offers only complete chains; broken chain → re-base with a new full (no silent partial restore).

## Space policy

- User-configurable max space for snapshots.
- **Default: 25%** of volume / usable root space (exact denominator at implement time).
- Enforce before create/send; clear errors when over budget; pruning respects the cap.

## Non-btrfs hosts

- Detect root FS; **gray out** Snapshots button with explanatory tooltip (no hard error on click).

## UI (Files + Web Console)

**Prefs rename:** ☰ **Connection…** → **GPU / Peers…** (same dialog; title matches).

**Top-level Snapshots** button in the same cluster as Failed queue, Drive health, Ops insights, Pause indexing (and ☰ menu).

**One dialog** (~**960×640** default, resizable; Web modal similar min-width) containing **all** controls:

- Schedule + retention; space cap (default 25%)
- Manage local snapshots (list / select / delete / prune / comments)
- Manage peer copies (full vs incremental chain, prune, re-base)
- Create now; send full or incremental to a **selected LUKS peer**
- Restore from selected snapshot when chain is complete (local or peer)
- Progress / errors; checksum verify status

Do not scatter restore/send/manage into other top-level buttons.

## ISO / rescue (later, with AIFS feature)

From MarvinOS install/live media:

1. Unlock LUKS root.
2. Mount btrfs; identify default/`@` and snapshots.
3. Restore chosen snapshot as bootable root.
4. Mount ext4 `/boot`; extract matching `/boot` archive.
5. Mount ESP; extract matching ESP archive onto `/boot/efi`.
6. Refresh GRUB/EFI only if procedure says so; reboot (LUKS / Clevis/Tang).

Full scripts when AIFS ships the feature; ISO keeps partition defaults until asked.

## Confidence (as of save)

- ~80% on product direction; peer transport + live rescue are the main risk until spiked.
- Suggested spike later: local archive+snapshot+restore, then one peer full send.

## Explicitly out of scope for v1

- Free-form SCP / arbitrary “other disk” destinations
- True delta archives for `/boot` / ESP
- Changing installer to put `/boot` on btrfs
- Executing this plan before installer + LUKS peer readiness
