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

## Apt updates (GitHub Pages)

Installed hosts get `marvinos-desktop` updates via a signed apt repo on Pages:

- URL: `https://marvinos-online.github.io/MarvinOS-AIFS/`
- Workflow: [`.github/workflows/publish-apt.yml`](.github/workflows/publish-apt.yml) on Release
- Docs/secrets: [`packaging/marvinos-desktop/apt/README.md`](packaging/marvinos-desktop/apt/README.md)
- Package ships keyring + `/etc/apt/sources.list.d/marvinos-aifs.list`
- ISO / first install may still use GitHub Release `.deb` assets; apt is for ongoing upgrades

**Ops:** set Actions secret `AIFS_APT_GPG_PRIVATE_KEY` and variable `AIFS_APT_GPG_KEY_ID`
(see apt README). Enable Pages (source: GitHub Actions) before the first publish.


## ISO agent (2026-12-12) — offline Ollama plant before pull

Edited `native/bin/setup-native.sh`: before restarting Ollama / `ollama pull`,
ensure `OLLAMA_MODELS=/var/lib/marvinos/ollama/models` is populated from
`DATA_ROOT/ollama/models` or `marvinos-install-offline-bundle`, then
`chown ollama:ollama` + 755/644. Please rebuild
`marvinos-desktop_*.deb` so the next ISO can pick it up.

ISO tree also hardens Calamares `marvinos-install-offline-bundle` (find medium /
mount sr0, fail live install if plant misses, mirror to DATA_ROOT, fix ownership).


## ISO agent (2026-12-12) — marvinos-aifs.list breaks live-build

`marvinos-desktop` ships `/etc/apt/sources.list.d/marvinos-aifs.list` pointing at
`https://marvinos-online.github.io/MarvinOS-AIFS` suite `stable`, but that
URL has **no Release file** yet. During `lb build`, a later `apt-get update`
then aborts the ISO (`E: The repository ... does not have a Release file`).

ISO workaround: disable the list in the chroot hook after install. Please
publish the Pages apt tree (or stop shipping the list until it exists).

