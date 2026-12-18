# MarvinOS-AIFS apt repository (GitHub Pages)

Public apt tree for `marvinos-desktop`, served from GitHub Pages:

```text
https://marvinos-online.github.io/MarvinOS-AIFS/
```

## One-time: GitHub secrets

1. Enable **GitHub Pages** for `MarvinOS-online/MarvinOS-AIFS` (source: **GitHub Actions**).
2. Repo **Settings → Secrets and variables → Actions**:
   - Secret `AIFS_APT_GPG_PRIVATE_KEY` = armored private key  
     (local copy after keygen: `packaging/marvinos-desktop/apt/keys/AIFS_APT_GPG_PRIVATE_KEY.asc` — **never commit**).
   - Variable `AIFS_APT_GPG_KEY_ID` = `AB1F4EACD1AC8F3D293DB1697BC3C2C1C8B1F0B7`  
     (also in [`KEY_ID`](KEY_ID)).
3. Delete the local private key from developer machines once the secret is stored.

## Publish

- Automatic: publish a GitHub Release and attach every `.deb` that should be
  offered for upgrade. The Release event re-runs
  [`.github/workflows/publish-apt.yml`](../../../.github/workflows/publish-apt.yml)
  on `main`, because the `github-pages` environment only deploys from `main`.
  That workflow rebuilds Pages from the **newest** `.deb` of each package name
  found on any AIFS Release.
- Listing a package in Umbrella docs does not publish it. Attach the `.deb` to
  an AIFS GitHub Release. Later desktop-only Releases keep earlier packages in
  the apt pool because the workflow scans every Release.
- Manual / local:

```bash
export GNUPGHOME=…   # keyring that holds the signing secret
./packaging/marvinos-desktop/publish-apt-repo.sh dist/marvinos-desktop_*_amd64.deb
# output under packaging/marvinos-desktop/apt/out/  (gitignored)
```

## Client bootstrap

```bash
curl -fsSL https://marvinos-online.github.io/MarvinOS-AIFS/marvinos-aifs.gpg \
  | sudo tee /usr/share/keyrings/marvinos-aifs.gpg >/dev/null
echo 'deb [signed-by=/usr/share/keyrings/marvinos-aifs.gpg] https://marvinos-online.github.io/MarvinOS-AIFS stable main' \
  | sudo tee /etc/apt/sources.list.d/marvinos-aifs.list
sudo apt update && sudo apt install marvinos-desktop
sudo marvinos-setup
```

The `.deb` does not start the stack by itself — `marvinos-setup` configures the
host (driver/GPU mode, units, models). Installed packages already ship the
keyring + sources list for future `apt upgrade`.
