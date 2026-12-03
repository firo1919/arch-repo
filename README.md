# arch-repo

Personal prebuilt Arch Linux repository for AUR and custom packages, built automatically on GitHub Actions and hosted via GitHub Releases (`latest`).

## Features vs. a minimal setup

- **Incremental builds**: Downloads only `arch-repo.db.tar.zst` from the `latest` release, compares versions (including `-git` VCS `pkgver()` checks), and skips unchanged packages.
- **Automatic dependency ordering**: Topologically sorts `packages.txt` and installs built/cached AUR dependencies into the build container before `makepkg`.
- **Upstream PGP verification**: Automatically imports `validpgpkeys` from keyservers when needed by AUR PKGBUILDs (e.g. `voxtype-bin`).
- **Stale package cleanup**: Removes packages dropped from `packages.txt` via `repo-remove` and deletes superseded `.pkg.tar.zst` assets from the release.
- **No bloated `-debug` split packages**: Disables `debug` in CI `makepkg.conf` and enables parallel builds (`-j$(nproc)`).
- **Per-package build environment**: Configured via [`package.env`](package.env) (e.g. `voxtype-bin: VOXTYPE_VARIANTS=all`).

## Client Setup (Arch / CachyOS)

Run the included helper script:

```bash
./setup.sh
```

Or configure manually:

```bash
curl -fsSL https://github.com/firo1919/arch-repo/releases/download/latest/pubkey.asc -o /tmp/arch-repo.asc
sudo pacman-key --add /tmp/arch-repo.asc
sudo pacman-key --lsign-key 5C55285F9FE96516590BBF240B368D3E4B9EDEF9
```

Add to `/etc/pacman.conf`:

```ini
[arch-repo]
SigLevel = Required DatabaseOptional
Server = https://github.com/firo1919/arch-repo/releases/download/latest
```

Then sync:

```bash
sudo pacman -Syu
pacman -Sl arch-repo
```

## Managing Packages

- **Add an AUR package**: Append the package name to [`packages.txt`](packages.txt) and push to `main`.
- **Add a custom `PKGBUILD`**: Place it in `pkgbuilds/<name>/PKGBUILD` and push to `main`.
- **Set build env vars**: Add `<pkgname>: VAR=VALUE` to [`package.env`](package.env).
- **Force rebuild**: Trigger **Build Arch Repo** in GitHub Actions (**Run workflow**) with `force_rebuild: true` or specify `packages`.
