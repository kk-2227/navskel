from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "debian"
BUILDER_IMAGE = "localhost/navskel-builder-debian:13"
BASE_IMAGE = (
    "docker.io/library/debian:13@sha256:44d3090379a2b9c3035efbb6c4176fcd8f10c4ee8cb929b545126f6dc320b02f"
)
IGNORE_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".gitkeep", ".pytest_cache", "*.egg-info")
PUBLISH_EXTRA = (
    "lintian.txt",
    "build.log",
    "build-packages.txt",
    "build-sources.list",
    "dpkg-deb-info.txt",
    "dpkg-deb-contents.txt",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_capture(args: list[str]) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(args)}\n{result.stderr.strip()}"
        )
    return result.stdout.strip()


def package_versions() -> tuple[str, str, str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    match = re.search(r"^([a-z0-9][a-z0-9+.-]*)\s+\(([^)\s]+)\)", (ROOT / "debian" / "changelog").read_text(), re.M)
    if not match:
        raise RuntimeError("Cannot parse first entry of debian/changelog")
    pkg_name, pkg_version = match.group(1), match.group(2)
    if pkg_name != project["name"]:
        raise RuntimeError(f"Source name {pkg_name!r} differs from pyproject name {project['name']!r}")
    if not pkg_version.startswith(project["version"] + "-"):
        raise RuntimeError(
            f"Debian version {pkg_version!r} is inconsistent with upstream {project['version']!r}"
        )
    return pkg_name, project["version"], pkg_version


def artifact_names(pkg_name: str, pkg_version: str, upstream_version: str) -> tuple[str, ...]:
    base = f"{pkg_name}_{pkg_version}"
    orig = f"{pkg_name}_{upstream_version}.orig.tar.gz"
    debian_tar = f"{base}.debian.tar.xz"
    return (
        f"{base}_all.deb",
        f"{base}_all.buildinfo",
        f"{base}_all.changes",
        f"{base}.dsc",
        orig,
        debian_tar,
    )


def ensure_podman() -> None:
    if os.geteuid() == 0:
        raise RuntimeError("Run as a regular user without host sudo; rootless Podman is required.")
    rootless = run_capture(["podman", "info", "--format", "{{.Host.Security.Rootless}}"])
    if rootless != "true":
        raise RuntimeError(f"Expected rootless Podman, got Rootless={rootless!r}")


def podman_version() -> str:
    return run_capture(["podman", "version", "--format", "{{.Client.Version}}"])


def ensure_base_image() -> str:
    if subprocess.run(["podman", "image", "exists", BASE_IMAGE], check=False).returncode != 0:
        subprocess.run(["podman", "pull", BASE_IMAGE], check=True)
    return run_capture(["podman", "image", "inspect", BASE_IMAGE, "--format", "{{.Id}}"])


def builder_labels() -> dict[str, str]:
    if subprocess.run(["podman", "image", "exists", BUILDER_IMAGE], check=False).returncode != 0:
        return {}
    raw = run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{json .Config.Labels}}"])
    return json.loads(raw) or {}


def ensure_builder(*, refresh: bool, base_id: str) -> str:
    containerfile = PACKAGING_DIR / "Containerfile"
    fingerprint = sha256_file(containerfile)
    labels = builder_labels()
    current = (
        labels.get("io.navskel.builder-input") == fingerprint
        and labels.get("io.navskel.base-image-id") == base_id
    )
    if not current or refresh:
        cmd = ["podman", "build", "--pull=never"]
        if refresh:
            cmd.append("--no-cache")
        cmd.extend([
            "--label", f"io.navskel.builder-input={fingerprint}",
            "--label", f"io.navskel.base-image-id={base_id}",
            "-t", BUILDER_IMAGE,
            "-f", str(containerfile),
            str(PACKAGING_DIR),
        ])
        subprocess.run(cmd, check=True)
        labels = builder_labels()
        if labels.get("io.navskel.builder-input") != fingerprint or labels.get("io.navskel.base-image-id") != base_id:
            raise RuntimeError("Built builder image labels do not match expected inputs")
    return run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"])


def copy_tree_filtered(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*IGNORE_NAMES))


def create_snapshot(dest: Path, epoch: int, pkg_name: str, upstream_version: str) -> dict:
    dest.mkdir(parents=True, exist_ok=False)
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, dest / name)
        (dest / name).chmod(0o644)
    for name in ("src", "data", "debian"):
        copy_tree_filtered(ROOT / name, dest / name)
    po_target = dest / "locale" / "ru" / "LC_MESSAGES" / "ru.po"
    po_target.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "locale" / "ru" / "LC_MESSAGES" / "ru.po", po_target)
    for path in dest.rglob("*"):
        path.chmod(0o755 if (path.is_dir() or path.stat().st_mode & 0o111) else 0o644)
        os.utime(path, (epoch, epoch))

    forbidden = {".git", ".idea", "__pycache__", ".pytest_cache", ".testlab.env", "navskel.mo"}
    bad = [str(p) for p in dest.rglob("*") if p.name in forbidden or p.suffix in (".pyc", ".pyo")]
    if bad:
        raise RuntimeError(f"Unexpected entries in source snapshot: {bad}")

    entries: dict[str, dict] = {}
    for path in sorted(dest.rglob("*")):
        if path.is_file():
            rel = path.relative_to(dest).as_posix()
            data = path.read_bytes()
            entries[rel] = {
                "sha256": sha256_bytes(data),
                "size": len(data),
                "mode": oct(path.stat().st_mode & 0o777),
            }
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot_sha256 = sha256_bytes(canonical)

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for path in sorted(dest.rglob("*")):
            rel_path = path.relative_to(dest)
            if rel_path.parts[0] == "debian" or not path.is_file():
                continue
            info = tarfile.TarInfo(f"{pkg_name}-{upstream_version}/{rel_path.as_posix()}")
            data = path.read_bytes()
            info.size = len(data)
            info.mtime = epoch
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = path.stat().st_mode & 0o777
            tf.addfile(info, io.BytesIO(data))
    orig_path = dest.parent / f"{pkg_name}_{upstream_version}.orig.tar.gz"
    with orig_path.open("wb") as stream:
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=epoch) as gz:
            gz.write(raw.getvalue())

    return {
        "snapshot_sha256": snapshot_sha256,
        "file_count": len(entries),
        "files": entries,
        "orig_tar_name": orig_path.name,
        "orig_tar_sha256": sha256_file(orig_path),
        "source_date_epoch": epoch,
    }


def run_container_build(
    snapshot: Path, orig_tar: Path, out_dir: Path, epoch: int, name: str
) -> None:
    out_dir.mkdir(parents=True, exist_ok=False)
    cmd = [
        "podman", "run", "--rm", "--name", name,
        "--network=none", "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", f"SOURCE_DATE_EPOCH={epoch}",
        "-v", f"{snapshot}:/input:ro",
        "-v", f"{orig_tar}:/orig/{orig_tar.name}:ro",
        "-v", f"{out_dir}:/output",
        "-v", f"{PACKAGING_DIR / 'container_build.sh'}:/usr/local/libexec/navskel-build/container_build.sh:ro",
        BUILDER_IMAGE, "bash", "/usr/local/libexec/navskel-build/container_build.sh",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=1200)
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)


def compare_builds(
    out1: Path, out2: Path, names: tuple[str, ...]
) -> dict:
    comparisons: dict[str, dict] = {}
    ok = True
    for name in names:
        p1, p2 = out1 / name, out2 / name
        h1, h2 = sha256_file(p1), sha256_file(p2)
        s1, s2 = p1.stat().st_size, p2.stat().st_size
        equal = h1 == h2 and s1 == s2
        if not equal and (name.endswith(".deb") or name.endswith((".dsc", ".tar.gz", ".tar.xz"))):
            ok = False
        comparisons[name] = {
            "sha256_run1": h1, "sha256_run2": h2, "size_run1": s1, "size_run2": s2, "identical": equal,
        }

    contents_equal = (out1 / "dpkg-deb-contents.txt").read_text() == (out2 / "dpkg-deb-contents.txt").read_text()
    if not contents_equal:
        ok = False

    b1, b2 = (out1 / names[1]).read_text().splitlines(), (out2 / names[1]).read_text().splitlines()
    buildinfo_extra_equal = len(b1) == len(b2) and all(a == b or a.startswith("Build-Date: ") for a, b in zip(b1, b2))
    buildinfo_dates = [line for line in b1 + b2 if line.startswith("Build-Date: ")]

    c1, c2 = (out1 / names[2]).read_text().splitlines(), (out2 / names[2]).read_text().splitlines()
    def changes_non_buildinfo(lines: list[str]) -> list[str]:
        return [line for line in lines if not line.strip().endswith(names[1])]
    changes_equal = changes_non_buildinfo(c1) == changes_non_buildinfo(c2)
    if not (buildinfo_extra_equal and changes_equal):
        ok = False

    return {
        "reproducible": ok,
        "artifacts": comparisons,
        "installed_file_list_modes_timestamps_identical": contents_equal,
        "buildinfo_only_differs_in_build_date": buildinfo_extra_equal,
        "buildinfo_build_dates": buildinfo_dates,
        "changes_only_differs_in_buildinfo_checksums": changes_equal,
        "explanation": (
            "DEB, DSC and source tarballs are byte-for-byte identical; Build-Date in .buildinfo "
            "is wall-clock time by dpkg-genbuildinfo design, changing only its checksums in .changes."
        ),
    }


def publish(out_dir: Path, names: tuple[str, ...], manifest: dict, meta: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    patterns = (
        "navskel_*.deb", "navskel_*.dsc", "navskel_*.orig.tar.*", "navskel_*.debian.tar.*",
        "navskel_*.buildinfo", "navskel_*.changes",
    )
    stale_files = set(PUBLISH_EXTRA) | {"SHA256SUMS", "build-inputs-manifest.json", "build-meta.json"}
    for path in out_dir.iterdir():
        if path.is_file() and (path.name in stale_files or any(path.match(p) for p in patterns)):
            path.unlink()
    for stale_test in ("test-report.json", "test-logs"):
        target = out_dir / stale_test
        if target.is_dir():
            shutil.rmtree(target)
        elif target.is_file():
            target.unlink()
    src_dir = meta.pop("source_dir")
    for name in (*names, *PUBLISH_EXTRA):
        shutil.copy2(src_dir / name, out_dir / name)
    (out_dir / "build-inputs-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "build-meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def write_sums(out_dir: Path) -> None:
    lines = []
    for path in sorted(out_dir.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256_file(path)}  {path.relative_to(out_dir).as_posix()}")
    (out_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def default_epoch() -> int:
    configured = os.environ.get("SOURCE_DATE_EPOCH")
    if configured:
        return int(configured)
    try:
        head_epoch = int(run_capture(["git", "-C", str(ROOT), "log", "-1", "--format=%ct"]))
    except (RuntimeError, OSError, ValueError):
        from email.utils import mktime_tz, parsedate_tz
        match = re.search(r"\n\s+--\s+[^\n]+\s{2,}([^\n]+)", (ROOT / "debian" / "changelog").read_text())
        parsed = parsedate_tz(match.group(1).strip()) if match else None
        if parsed is None:
            raise RuntimeError("Cannot determine SOURCE_DATE_EPOCH from git or debian/changelog")
        return mktime_tz(parsed)
    return min(head_epoch, int(time.time()) - 60)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Navskel DEB in rootless Podman.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist" / "debian")
    parser.add_argument("--refresh-builder", action="store_true", help="Rebuild builder without cache to update apt packages.")
    parser.add_argument("--builder-only", action="store_true", help="Ensure or refresh builder image and exit.")
    parser.add_argument("--remove-builder", action="store_true", help="Remove only the Navskel builder image and exit.")
    parser.add_argument("--reproducibility-check", action="store_true", help="Run two clean offline builds and compare them.")
    args = parser.parse_args()

    ensure_podman()
    if args.remove_builder:
        if subprocess.run(["podman", "image", "exists", BUILDER_IMAGE], check=False).returncode == 0:
            subprocess.run(["podman", "image", "rm", BUILDER_IMAGE], check=True)
        return 0

    base_id = ensure_base_image()
    builder_id = ensure_builder(refresh=args.refresh_builder, base_id=base_id)
    if args.builder_only:
        print(f"Builder ready: {BUILDER_IMAGE} ({builder_id})")
        return 0

    pkg_name, upstream_version, pkg_version = package_versions()
    names = artifact_names(pkg_name, pkg_version, upstream_version)
    epoch = default_epoch()
    out_dir = args.output_dir.resolve()

    tmp_base = Path("/tmp/opencode")
    temp_parent = tmp_base if tmp_base.is_dir() else None
    with tempfile.TemporaryDirectory(prefix="navskel-deb-build-", dir=temp_parent) as tmp:
        temp_root = Path(tmp)
        snap1 = temp_root / "run1" / "snapshot"
        manifest = create_snapshot(snap1, epoch, pkg_name, upstream_version)
        orig_tar = temp_root / "run1" / manifest["orig_tar_name"]
        out1 = temp_root / "run1" / "out"
        run_container_build(snap1, orig_tar, out1, epoch, f"navskel-deb-build-{os.getpid()}-1")

        builder_id_after = run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"])
        if builder_id_after != builder_id:
            raise RuntimeError("Builder image changed unexpectedly during package build")

        repro = None
        if args.reproducibility_check:
            manifest2 = create_snapshot(temp_root / "run2" / "snapshot", epoch, pkg_name, upstream_version)
            if manifest2["snapshot_sha256"] != manifest["snapshot_sha256"]:
                raise RuntimeError("Two source snapshots differ unexpectedly")
            orig2 = temp_root / "run2" / manifest2["orig_tar_name"]
            if sha256_file(orig2) != manifest["orig_tar_sha256"]:
                raise RuntimeError("Two orig tarballs differ unexpectedly")
            out2 = temp_root / "run2" / "out"
            run_container_build(temp_root / "run2" / "snapshot", orig2, out2, epoch, f"navskel-deb-build-{os.getpid()}-2")
            if run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"]) != builder_id:
                raise RuntimeError("Builder image changed between reproducibility runs")
            repro = compare_builds(out1, out2, names)

        builder_size = int(run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Size}}"]))
        meta = {
            "source_dir": out1,
            "package": pkg_name,
            "version": pkg_version,
            "architecture": "all",
            "builder_image": BUILDER_IMAGE,
            "builder_image_id": builder_id,
            "builder_image_size_bytes": builder_size,
            "base_image": BASE_IMAGE,
            "base_image_id": base_id,
            "podman_version": podman_version(),
            "source_date_epoch": epoch,
            "snapshot_sha256": manifest["snapshot_sha256"],
            "lintian_exit_code": int((out1 / "lintian-exit-code").read_text().strip()),
        }
        publish(out_dir, names, manifest, meta)
        if repro is not None:
            (out_dir / "reproducibility.json").write_text(
                json.dumps(repro, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        write_sums(out_dir)

    deb = out_dir / names[0]
    print(f"Built: {deb}")
    print(f"Size: {deb.stat().st_size} bytes")
    print(f"SHA-256: {sha256_file(deb)}")
    print(f"Builder image: {BUILDER_IMAGE} id={builder_id} size={builder_size} bytes")
    lintian_text = (out_dir / "lintian.txt").read_text().strip()
    print("Lintian:\n" + (lintian_text or "(clean, no findings)"))
    if repro is not None:
        print(f"Reproducibility: {'PASS' if repro['reproducible'] else 'FAIL'} (report: {out_dir / 'reproducibility.json'})")
        if not repro["reproducible"]:
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        print(f"build-deb error: {exc}", file=sys.stderr)
        sys.exit(1)
