# Notes for coding agents (MarvinOS-AIFS / fitlab-core-main)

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

