#!/usr/bin/env python3
"""Incremental AUR & custom PKGBUILD builder for Arch Linux GitHub Releases repo."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

WORKSPACE = Path(os.environ.get("GITHUB_WORKSPACE", os.getcwd())).resolve()
REPO_NAME = os.environ.get("REPO_NAME", "arch-repo")
RELEASE_TAG = os.environ.get("RELEASE_TAG", "latest")
GPG_KEYID = os.environ["GPG_KEYID"]
FORCE_REBUILD = os.environ.get("FORCE_REBUILD", "false").lower() == "true"
FORCE_PACKAGES = {
    p.strip()
    for p in re.split(r"[\s,]+", os.environ.get("FORCE_PACKAGES", ""))
    if p.strip()
}
BUILDER_USER = os.environ.get("BUILDER_USER", "builder")

VCS_SUFFIXES = ("-git", "-svn", "-hg", "-bzr", "-darcs")
DEP_SPLIT_RE = re.compile(r"[<>=]")


def log(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        check=check,
        text=True,
        capture_output=capture,
    )


def run_as_builder(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    if os.geteuid() == 0:
        prefix = ["sudo", "-u", BUILDER_USER]
        if env:
            prefix.append("env")
            prefix.extend(f"{k}={v}" for k, v in env.items())
        return run(prefix + cmd, cwd=cwd, check=check, capture=capture)
    return run(cmd, cwd=cwd, env=env, check=check, capture=capture)


def strip_dep_version(dep: str) -> str:
    return DEP_SPLIT_RE.split(dep, maxsplit=1)[0].strip()


def load_packages_txt(path: Path) -> list[str]:
    if not path.exists():
        return []
    pkgs: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and line not in seen:
            pkgs.append(line)
            seen.add(line)
    return pkgs


def load_package_env(path: Path) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    if not path.exists():
        return result
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        pkg, rest = line.split(":", 1)
        pkg = pkg.strip()
        env_map: dict[str, str] = {}
        for token in shlex.split(rest):
            if "=" in token:
                k, v = token.split("=", 1)
                env_map[k] = v
        if pkg and env_map:
            result[pkg] = env_map
    return result


def discover_local_pkgbuilds(pkgbuilds_dir: Path) -> dict[str, Path]:
    local: dict[str, Path] = {}
    if not pkgbuilds_dir.is_dir():
        return local
    for entry in sorted(pkgbuilds_dir.iterdir()):
        if entry.is_dir() and (entry / "PKGBUILD").is_file():
            local[entry.name] = entry
    return local


def fetch_aur_info(pkgnames: list[str]) -> dict[str, dict]:
    info: dict[str, dict] = {}
    for i in range(0, len(pkgnames), 100):
        chunk = pkgnames[i : i + 100]
        query = urllib.parse.urlencode([("arg[]", p) for p in chunk])
        url = f"https://aur.archlinux.org/rpc/v5/info?{query}"
        req = urllib.request.Request(url, headers={"User-Agent": "arch-repo-ci/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for item in data.get("results", []):
            info[item["Name"]] = item
    missing = [p for p in pkgnames if p not in info]
    if missing:
        raise RuntimeError(f"Packages not found in AUR: {', '.join(missing)}")
    return info


def topo_sort_aur(pkgs: list[str], aur_info: dict[str, dict]) -> list[str]:
    pkg_set = set(pkgs)
    deps_map: dict[str, list[str]] = {}
    for p in pkgs:
        item = aur_info[p]
        raw_deps = (item.get("Depends") or []) + (item.get("MakeDepends") or [])
        deps_map[p] = [
            strip_dep_version(d)
            for d in raw_deps
            if strip_dep_version(d) in pkg_set and strip_dep_version(d) != p
        ]

    ordered: list[str] = []
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done

    def visit(node: str) -> None:
        st = state.get(node, 0)
        if st == 2 or st == 1:
            return
        state[node] = 1
        for dep in deps_map.get(node, []):
            visit(dep)
        state[node] = 2
        ordered.append(node)

    for p in pkgs:
        visit(p)
    return ordered


def get_release_state(tag: str) -> tuple[bool, set[str]]:
    res = run(
        ["gh", "release", "view", tag, "--json", "assets", "--jq", ".assets[].name"],
        check=False,
        capture=True,
    )
    if res.returncode != 0:
        return False, set()
    assets = {line.strip() for line in res.stdout.splitlines() if line.strip()}
    return True, assets


def parse_db(db_path: Path) -> dict[str, dict[str, str]]:
    pkgs: dict[str, dict[str, str]] = {}
    if not db_path.is_file():
        return pkgs
    with tempfile.TemporaryDirectory() as tmp:
        run(["tar", "--zstd", "-xf", str(db_path), "-C", tmp])
        for desc_file in Path(tmp).glob("*/desc"):
            section = None
            fields: dict[str, list[str]] = {}
            for line in desc_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("%") and line.endswith("%"):
                    section = line.strip("%")
                    fields.setdefault(section, [])
                elif section and line.strip():
                    fields[section].append(line.strip())
            name = (fields.get("NAME") or [""])[0]
            version = (fields.get("VERSION") or [""])[0]
            filename = (fields.get("FILENAME") or [""])[0]
            base = (fields.get("BASE") or [name])[0]
            if name:
                pkgs[name] = {
                    "version": version,
                    "filename": filename,
                    "base": base,
                }
    return pkgs


def parse_srcinfo(srcinfo: str) -> dict:
    pkgbase = ""
    pkgver = ""
    pkgrel = ""
    epoch = ""
    pkgnames: list[str] = []
    validpgpkeys: list[str] = []
    deps: list[str] = []

    for raw in srcinfo.splitlines():
        line = raw.strip()
        if "=" not in line:
            continue
        k, v = [part.strip() for part in line.split("=", 1)]
        if k == "pkgbase":
            pkgbase = v
        elif k == "pkgname":
            pkgnames.append(v)
        elif k == "pkgver":
            pkgver = v
        elif k == "pkgrel":
            pkgrel = v
        elif k == "epoch":
            epoch = v
        elif k == "validpgpkeys" and v:
            validpgpkeys.append(v)
        elif k in ("depends", "makedepends") or k.startswith(("depends_", "makedepends_")):
            if v:
                deps.append(strip_dep_version(v))

    version = f"{epoch}:{pkgver}-{pkgrel}" if epoch else f"{pkgver}-{pkgrel}"
    return {
        "pkgbase": pkgbase,
        "pkgnames": pkgnames,
        "version": version,
        "validpgpkeys": validpgpkeys,
        "deps": deps,
    }


def import_pgp_keys(keys: list[str]) -> None:
    keyservers = [
        "hkps://keyserver.ubuntu.com",
        "hkps://keys.openpgp.org",
        "hkps://pgp.mit.edu",
    ]
    for key in keys:
        chk = run_as_builder(["gpg", "--list-keys", key], check=False, capture=True)
        if chk.returncode == 0:
            continue
        imported = False
        for ks in keyservers:
            log(f"Importing upstream PGP key {key} from {ks}")
            res = run_as_builder(
                ["gpg", "--batch", "--keyserver", ks, "--recv-keys", key],
                check=False,
                capture=True,
            )
            if res.returncode == 0:
                imported = True
                break
        if not imported:
            log(f"WARNING: Could not import PGP key {key} from keyservers")


def ensure_repo_deps_installed(
    deps: list[str],
    *,
    built_files_by_pkg: dict[str, Path],
    db_pkgs: dict[str, dict[str, str]],
    release_assets: set[str],
    deps_cache: Path,
) -> None:
    for dep in deps:
        if run(["pacman", "-Q", dep], check=False, capture=True).returncode == 0:
            continue
        if dep in built_files_by_pkg:
            pkg_file = built_files_by_pkg[dep]
            log(f"Installing locally built dependency {pkg_file.name}")
            run(["pacman", "-U", "--noconfirm", "--needed", str(pkg_file)])
        elif dep in db_pkgs and db_pkgs[dep]["filename"] in release_assets:
            fname = db_pkgs[dep]["filename"]
            dest = deps_cache / fname
            if not dest.exists():
                log(f"Downloading repo dependency {fname} from release {RELEASE_TAG}")
                run(["gh", "release", "download", RELEASE_TAG, "-p", fname, "-D", str(deps_cache)])
            log(f"Installing repo dependency {fname}")
            run(["pacman", "-U", "--noconfirm", "--needed", str(dest)])


def main() -> int:
    out_dir = WORKSPACE / "out"
    new_pkgs_dir = out_dir / "new_pkgs"
    upload_dir = out_dir / "upload"
    deps_cache = Path("/tmp/arch-repo-deps")
    build_root = Path("/tmp/arch-repo-build")

    for d in (out_dir, new_pkgs_dir, upload_dir, deps_cache, build_root):
        d.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:
        run(["chown", "-R", f"{BUILDER_USER}:{BUILDER_USER}", str(out_dir), str(build_root)])

    aur_list = load_packages_txt(WORKSPACE / "packages.txt")
    pkg_env = load_package_env(WORKSPACE / "package.env")
    local_pkgbuilds = discover_local_pkgbuilds(WORKSPACE / "pkgbuilds")

    # Local PKGBUILDs override AUR entries of the same name
    aur_list = [p for p in aur_list if p not in local_pkgbuilds]

    release_exists, release_assets = get_release_state(RELEASE_TAG)
    db_filename = f"{REPO_NAME}.db.tar.zst"
    files_filename = f"{REPO_NAME}.files.tar.zst"

    if release_exists and db_filename in release_assets:
        log(f"Downloading existing {db_filename} from release '{RELEASE_TAG}'")
        patterns = [db_filename]
        if files_filename in release_assets:
            patterns.append(files_filename)
        cmd = ["gh", "release", "download", RELEASE_TAG, "-D", str(out_dir), "--clobber"]
        for pat in patterns:
            cmd.extend(["-p", pat])
        run(cmd)

    db_path = out_dir / db_filename
    db_pkgs = parse_db(db_path)

    aur_info = fetch_aur_info(aur_list) if aur_list else {}
    ordered_aur = topo_sort_aur(aur_list, aur_info) if aur_list else []

    built_files_by_pkg: dict[str, Path] = {}
    superseded_assets: set[str] = set()
    active_names: set[str] = set()
    active_bases: set[str] = set()

    summary_rows: list[tuple[str, str, str, str]] = []
    failures: list[str] = []

    targets: list[tuple[str, str]] = [("local", name) for name in local_pkgbuilds] + [
        ("aur", name) for name in ordered_aur
    ]

    for kind, name in targets:
        work_dir = build_root / name
        if work_dir.exists():
            shutil.rmtree(work_dir)

        try:
            if kind == "local":
                shutil.copytree(local_pkgbuilds[name], work_dir)
                if os.geteuid() == 0:
                    run(["chown", "-R", f"{BUILDER_USER}:{BUILDER_USER}", str(work_dir)])
                srcinfo_res = run_as_builder(
                    ["makepkg", "--printsrcinfo"], cwd=work_dir, capture=True
                )
                meta = parse_srcinfo(srcinfo_res.stdout)
                target_pkgnames = meta["pkgnames"] or [name]
                target_version = meta["version"]
                pkgbase = meta["pkgbase"] or name
                is_vcs = False
            else:
                item = aur_info[name]
                pkgbase = item["PackageBase"]
                target_pkgnames = [name]
                target_version = item["Version"]
                is_vcs = name.endswith(VCS_SUFFIXES)

            active_names.update(target_pkgnames)
            active_bases.add(pkgbase)

            force = FORCE_REBUILD or (name in FORCE_PACKAGES) or (pkgbase in FORCE_PACKAGES)

            if kind == "aur" and is_vcs:
                log(f"Checking VCS package {name} upstream pkgver...")
                run_as_builder(
                    ["git", "clone", "--depth=1", f"https://aur.archlinux.org/{pkgbase}.git", str(work_dir)]
                )
                run_as_builder(
                    ["makepkg", "-o", "--nodeps", "--skipinteg", "--noconfirm"],
                    cwd=work_dir,
                    env=pkg_env.get(name),
                )
                srcinfo_res = run_as_builder(
                    ["makepkg", "--printsrcinfo"], cwd=work_dir, capture=True
                )
                meta = parse_srcinfo(srcinfo_res.stdout)
                target_pkgnames = meta["pkgnames"] or [name]
                target_version = meta["version"]
                active_names.update(target_pkgnames)

            # Check if all resulting pkgnames are already current in DB and present in release
            up_to_date = not force
            if up_to_date:
                for p in target_pkgnames:
                    entry = db_pkgs.get(p)
                    if not entry:
                        up_to_date = False
                        break
                    fname = entry["filename"]
                    if (
                        entry["version"] != target_version
                        or fname not in release_assets
                        or f"{fname}.sig" not in release_assets
                    ):
                        up_to_date = False
                        break

            if up_to_date:
                log(f"SKIP {name} ({target_version} is up-to-date)")
                summary_rows.append((name, target_version, "Skipped (up-to-date)", "-"))
                continue

            log(f"BUILD {name} -> {target_version}")
            if kind == "aur" and not work_dir.exists():
                run_as_builder(
                    ["git", "clone", "--depth=1", f"https://aur.archlinux.org/{pkgbase}.git", str(work_dir)]
                )
                srcinfo_res = run_as_builder(
                    ["makepkg", "--printsrcinfo"], cwd=work_dir, capture=True
                )
                meta = parse_srcinfo(srcinfo_res.stdout)
                target_pkgnames = meta["pkgnames"] or [name]
                active_names.update(target_pkgnames)

            if meta["validpgpkeys"]:
                import_pgp_keys(meta["validpgpkeys"])

            ensure_repo_deps_installed(
                meta["deps"],
                built_files_by_pkg=built_files_by_pkg,
                db_pkgs=db_pkgs,
                release_assets=release_assets,
                deps_cache=deps_cache,
            )

            build_env = pkg_env.get(name, {}).copy()
            run_as_builder(
                ["makepkg", "-s", "--noconfirm", "--needed", "--sign", "--key", GPG_KEYID],
                cwd=work_dir,
                env=build_env,
            )

            built_pkgs = sorted(
                p for p in work_dir.glob("*.pkg.tar.zst") if not p.name.endswith(".sig")
            )
            if not built_pkgs:
                raise RuntimeError(f"No .pkg.tar.zst produced for {name}")

            for pkg_file in built_pkgs:
                if ":" in pkg_file.name:
                    log(
                        f"WARNING: {pkg_file.name} contains ':' (epoch). "
                        "GitHub Releases rewrites ':' to '.', which may affect pacman downloads."
                    )
                sig_file = Path(f"{pkg_file}.sig")
                if not sig_file.is_file():
                    raise RuntimeError(f"Missing signature file {sig_file.name}")
                shutil.copy2(pkg_file, new_pkgs_dir / pkg_file.name)
                shutil.copy2(pkg_file, upload_dir / pkg_file.name)
                shutil.copy2(sig_file, upload_dir / sig_file.name)

                # Track for cross-AUR dependencies in same run
                pkg_short = pkg_file.name.rsplit("-", 3)[0]
                built_files_by_pkg[pkg_short] = pkg_file

            for p in target_pkgnames:
                old = db_pkgs.get(p)
                if old and old["filename"]:
                    new_names = {f.name for f in built_pkgs}
                    if old["filename"] not in new_names:
                        superseded_assets.add(old["filename"])
                        superseded_assets.add(f"{old['filename']}.sig")

            summary_rows.append(
                (name, target_version, "Built", ", ".join(f.name for f in built_pkgs))
            )

        except Exception as exc:
            log(f"ERROR building {name}: {exc}")
            failures.append(f"{name}: {exc}")
            summary_rows.append((name, "-", f"Failed ({exc})", "-"))

    # Remove stale packages no longer in packages.txt or pkgbuilds/
    removed_pkgs: list[str] = []
    for existing_name, entry in db_pkgs.items():
        if existing_name not in active_names and entry["base"] not in active_bases:
            removed_pkgs.append(existing_name)
            if entry["filename"]:
                superseded_assets.add(entry["filename"])
                superseded_assets.add(f"{entry['filename']}.sig")

    new_pkg_files = sorted(new_pkgs_dir.glob("*.pkg.tar.zst"))
    pubkey_src = WORKSPACE / "pubkey.asc"
    need_pubkey_upload = pubkey_src.is_file() and "pubkey.asc" not in release_assets

    if new_pkg_files or removed_pkgs or not release_exists or need_pubkey_upload:
        upload_db = upload_dir / db_filename
        upload_files = upload_dir / files_filename
        if db_path.is_file():
            shutil.copy2(db_path, upload_db)
        if (out_dir / files_filename).is_file():
            shutil.copy2(out_dir / files_filename, upload_files)

        if os.geteuid() == 0:
            run(["chown", "-R", f"{BUILDER_USER}:{BUILDER_USER}", str(upload_dir), str(new_pkgs_dir)])

        if removed_pkgs and upload_db.is_file():
            log(f"Removing stale packages from DB: {', '.join(removed_pkgs)}")
            run_as_builder(
                ["repo-remove", "--sign", "--key", GPG_KEYID, str(upload_db), *removed_pkgs]
            )
            for rp in removed_pkgs:
                summary_rows.append((rp, db_pkgs[rp]["version"], "Removed", "-"))

        if new_pkg_files:
            log(f"Adding {len(new_pkg_files)} package(s) to {db_filename}")
            run_as_builder(
                [
                    "repo-add",
                    "--sign",
                    "--key",
                    GPG_KEYID,
                    str(upload_db),
                    *[str(p) for p in new_pkg_files],
                ]
            )

        # Replace symlinks with real copies for GitHub Releases
        for ext in ("db", "files"):
            tar_file = upload_dir / f"{REPO_NAME}.{ext}.tar.zst"
            sig_file = upload_dir / f"{REPO_NAME}.{ext}.tar.zst.sig"
            plain_file = upload_dir / f"{REPO_NAME}.{ext}"
            plain_sig = upload_dir / f"{REPO_NAME}.{ext}.sig"
            if tar_file.is_file():
                if plain_file.is_symlink() or plain_file.exists():
                    plain_file.unlink()
                shutil.copy2(tar_file, plain_file)
            if sig_file.is_file():
                if plain_sig.is_symlink() or plain_sig.exists():
                    plain_sig.unlink()
                shutil.copy2(sig_file, plain_sig)

        if pubkey_src.is_file():
            shutil.copy2(pubkey_src, upload_dir / "pubkey.asc")

        if not release_exists:
            log(f"Creating GitHub release '{RELEASE_TAG}'")
            run(
                [
                    "gh",
                    "release",
                    "create",
                    RELEASE_TAG,
                    "--title",
                    f"{REPO_NAME} (latest)",
                    "--notes",
                    f"Automated Arch Linux package repository for `{REPO_NAME}`.",
                ]
            )

        upload_files_list = sorted(str(p) for p in upload_dir.iterdir() if p.is_file())
        if upload_files_list:
            log(f"Uploading {len(upload_files_list)} asset(s) to release '{RELEASE_TAG}'")
            run(["gh", "release", "upload", RELEASE_TAG, *upload_files_list, "--clobber"])

        for asset in sorted(superseded_assets):
            if asset in release_assets:
                log(f"Deleting superseded asset {asset}")
                run(
                    ["gh", "release", "delete-asset", RELEASE_TAG, asset, "--yes"],
                    check=False,
                )
    else:
        log("Nothing changed; skipping DB update and release upload.")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        lines = [
            f"## `{REPO_NAME}` Build Summary",
            "",
            "| Package | Version | Status | Files |",
            "| --- | --- | --- | --- |",
        ]
        for pkg, ver, status, files in summary_rows:
            lines.append(f"| `{pkg}` | `{ver}` | {status} | `{files}` |")
        Path(summary_path).write_text("\n".join(lines) + "\n", encoding="utf-8")

    if failures:
        log("One or more packages failed to build:")
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
