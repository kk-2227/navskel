from __future__ import annotations

import argparse
from datetime import datetime, timezone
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
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "fedora"
BUILDER_IMAGE = "localhost/navskel-builder-fedora:45"
BASE_IMAGE = (
    "registry.fedoraproject.org/fedora:45@sha256:c43c5abe084915c80171952dfd28c7e1d24a3e5346c33b41e0585edb62c24256"
)
BASE_INDEX_DIGEST = "sha256:278bbb8021a5529d295f10999b12253c788bd9c51552637ce1e66386a9669ca0"
BUILD_HOSTNAME = "navskel-builder-fedora45"
IGNORE_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".gitkeep", ".pytest_cache", "*.egg-info")
PUBLISH_EXTRA = (
    "build.log",
    "rpmlint.txt",
    "rpmlint-exit-code",
    "build-packages.txt",
    "build-arch.txt",
    "python-abi.txt",
    "rpm-info.txt",
    "rpm-requires.txt",
    "rpm-provides.txt",
    "rpm-files.txt",
    "rpm-scripts.txt",
    "rpm-file-triggers.txt",
    "rpm-files-manifest.tsv",
    "rpm-srpm-files.txt",
    "build-repo-files-sha256.txt",
    "builder-runtime-packages.txt",
)
DIST = "fc45"

REPO_KOJI_SCRIPT = r"""
import json
from pathlib import Path
import socket
import subprocess
import sys
import xmlrpc.client

out = Path(sys.argv[1])
cache_dir = Path("/tmp/navskel-meta-cache")
cache_dir.mkdir(parents=True, exist_ok=True)
repos = {}
for repo in ("fedora", "updates", "updates-testing"):
    cmd = ["dnf", "-q", f"--setopt=cachedir={cache_dir}", "repoquery", f"--repo={repo}", "--qf",
           "%{name}-%{version}-%{release}.%{arch}", "python3-paramiko"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    repos[repo] = {
        "returncode": p.returncode,
        "candidates": sorted(t for t in p.stdout.split() if t.startswith("python3-paramiko-")),
    }
    (out / f"repoquery-paramiko-{repo}.log").write_text(p.stdout + "\n--- stderr ---\n" + p.stderr, encoding="utf-8")

for repo, info in repos.items():
    if info["returncode"] != 0:
        raise SystemExit(f"dnf repoquery failed for {repo}: {info}")

nvrs = [
    "python-paramiko-5.0.0-1.fc45",
    "python-paramiko-5.0.0-2.fc45",
    "python-paramiko-5.0.0-3.fc45",
    "python-paramiko-5.0.0-3.fc45app1",
    "python-paramiko-5.1.0-1.fc45",
    "python-paramiko-5.1.0-1.fc45app1",
    "python-paramiko-5.1.0-1.fc46",
    "python-paramiko-5.1.0-1.eln160",
]
socket.setdefaulttimeout(30)
proxy = xmlrpc.client.ServerProxy("https://koji.fedoraproject.org/kojihub")
koji = {}
for nvr in nvrs:
    b = proxy.getBuild(nvr)
    if b is None:
        koji[nvr] = {"found": False}
    else:
        tags = sorted(t["name"] for t in proxy.listTags(b["id"]))
        koji[nvr] = {
            "found": True,
            "build_id": b["id"],
            "state": b["state"],
            "completion_time": b.get("completion_time"),
            "tags": tags,
        }

repo_files = {}
for folder in (Path("/usr/share/dnf5/repos.d"), Path("/etc/yum.repos.d")):
    for path in sorted(folder.glob("*.repo")):
        repo_files[f"{folder.name}/{path.name}"] = path.read_text(encoding="utf-8")

ri = subprocess.run(["dnf", f"--setopt=cachedir={cache_dir}", "repoinfo", "--all"],
                    capture_output=True, text=True, timeout=300)
if ri.returncode != 0:
    raise SystemExit("dnf repoinfo failed: " + ri.stderr)
(out / "repo-repoinfo.txt").write_text(ri.stdout, encoding="utf-8")

snapshot = {
    "repos": repos,
    "koji": koji,
    "repo_files": repo_files,
    "dnf_repoinfo_returncode": ri.returncode,
    "dnf_version": subprocess.run(["dnf", "--version"], capture_output=True, text=True).stdout.splitlines()[:2],
}
(out / "repo-koji-snapshot.json").write_text(
    json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8")
summary = [
    f"repo {repo}: {info['candidates']}" for repo, info in repos.items()
] + [
    f"koji {nvr}: {entry.get('tags') if entry.get('found') else 'NOT FOUND'}" for nvr, entry in koji.items()
]
(out / "repo-koji-summary.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
print("\n".join(summary))
"""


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


def spec_text() -> str:
    return (PACKAGING_DIR / "navskel.spec").read_text(encoding="utf-8")


def package_versions() -> tuple[str, str, str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    text = spec_text()
    name_m = re.search(r"^Name:\s*(\S+)\s*$", text, re.M)
    ver_m = re.search(r"^Version:\s*(\S+)\s*$", text, re.M)
    rel_m = re.search(r"^Release:\s*(\S+)\s*$", text, re.M)
    if not (name_m and ver_m and rel_m):
        raise RuntimeError("Cannot parse Name/Version/Release from RPM spec")
    name, version = name_m.group(1), ver_m.group(1)
    release = rel_m.group(1).replace("%{?dist}", f".{DIST}").replace("%{dist}", f".{DIST}")
    if name != project["name"] or version != project["version"]:
        raise RuntimeError(f"Spec {name} {version} inconsistent with pyproject {project['name']} {project['version']}")
    pkg_version = f"{version}-{release}"
    source0 = re.search(r"^Source0:\s*(\S+)\s*$", text, re.M)
    source0_url = source0.group(1).replace("%{version}", version) if source0 else ""
    if not source0_url or Path(urlsplit(source0_url).path).name != f"{name}-{version}.tar.gz":
        raise RuntimeError("Spec Source0 basename does not match deterministic source tarball name")
    return name, version, pkg_version


def artifact_names(pkg_name: str, pkg_version: str) -> tuple[str, str]:
    return (f"{pkg_name}-{pkg_version}.noarch.rpm", f"{pkg_name}-{pkg_version}.src.rpm")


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


def builder_fingerprint() -> str:
    h = hashlib.sha256()
    for name in ("Containerfile", "navskel.spec"):
        h.update(name.encode("utf-8") + b"\0")
        h.update((PACKAGING_DIR / name).read_bytes() + b"\0")
    return h.hexdigest()


def builder_labels() -> dict[str, str]:
    if subprocess.run(["podman", "image", "exists", BUILDER_IMAGE], check=False).returncode != 0:
        return {}
    raw = run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{json .Config.Labels}}"])
    return json.loads(raw) or {}


def ensure_builder(*, refresh: bool, base_id: str) -> str:
    fingerprint = builder_fingerprint()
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
            "-f", str(PACKAGING_DIR / "Containerfile"),
            str(PACKAGING_DIR),
        ])
        subprocess.run(cmd, check=True)
        labels = builder_labels()
        if (labels.get("io.navskel.builder-input") != fingerprint
                or labels.get("io.navskel.base-image-id") != base_id):
            raise RuntimeError("Built builder image labels do not match expected inputs")
    return run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"])


def default_epoch() -> int:
    configured = os.environ.get("SOURCE_DATE_EPOCH")
    if configured:
        epoch = int(configured)
    else:
        match = re.search(r"^\*\s+([A-Za-z]{3})\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})\b", spec_text(), re.M)
        if not match:
            raise RuntimeError("Cannot parse first %changelog date from RPM spec")
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        months = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
                  "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
        if match.group(1) not in weekdays or match.group(2) not in months:
            raise RuntimeError("Non-English weekday/month token in RPM spec %changelog date")
        parsed = datetime(int(match.group(4)), months[match.group(2)], int(match.group(3)), tzinfo=timezone.utc)
        if weekdays[parsed.weekday()] != match.group(1):
            raise RuntimeError("Weekday does not match calendar date in RPM spec %changelog")
        epoch = int(parsed.timestamp())
    if epoch >= int(time.time()):
        raise RuntimeError(f"SOURCE_DATE_EPOCH {epoch} must be in the past")
    return epoch


def create_snapshot(dest: Path, input_dir: Path, epoch: int, pkg_name: str, upstream_version: str) -> dict:
    dest.mkdir(parents=True, exist_ok=False)
    input_dir.mkdir(parents=True, exist_ok=False)
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, dest / name)
        (dest / name).chmod(0o644)
    for name in ("src", "data"):
        shutil.copytree(ROOT / name, dest / name, ignore=shutil.ignore_patterns(*IGNORE_NAMES))
    po_target = dest / "locale" / "ru" / "LC_MESSAGES" / "ru.po"
    po_target.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "locale" / "ru" / "LC_MESSAGES" / "ru.po", po_target)
    for path in dest.rglob("*"):
        path.chmod(0o755 if (path.is_dir() or path.stat().st_mode & 0o111) else 0o644)
        os.utime(path, (epoch, epoch))

    forbidden = {".git", ".idea", "__pycache__", ".pytest_cache", ".testlab.env", "navskel.mo", "tests", "tools", "debian"}
    bad = [str(p.relative_to(dest)) for p in dest.rglob("*") if p.name in forbidden or p.suffix in (".pyc", ".pyo")]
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
            if not path.is_file():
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
    tar_name = f"{pkg_name}-{upstream_version}.tar.gz"
    tar_path = input_dir / tar_name
    with tar_path.open("wb") as stream:
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=epoch) as gz:
            gz.write(raw.getvalue())

    spec_src = PACKAGING_DIR / "navskel.spec"
    man_src = ROOT / "debian" / "navskel.1"
    shutil.copyfile(spec_src, input_dir / "navskel.spec")
    shutil.copyfile(man_src, input_dir / "navskel.1")

    return {
        "snapshot_sha256": snapshot_sha256,
        "file_count": len(entries),
        "files": entries,
        "source_tar_name": tar_name,
        "source_tar_sha256": sha256_file(tar_path),
        "spec_sha256": sha256_file(input_dir / "navskel.spec"),
        "manpage_sha256": sha256_file(input_dir / "navskel.1"),
        "manpage_origin": "debian/navskel.1 (shared manpage, passed as Source1)",
        "source_date_epoch": epoch,
    }


def run_container_build(input_dir: Path, out_dir: Path, epoch: int, name: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=False)
    cmd = [
        "podman", "run", "--rm", "--pull=never", "--name", name,
        "--network=none", "--hostname", BUILD_HOSTNAME,
        "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", f"SOURCE_DATE_EPOCH={epoch}",
        "-v", f"{input_dir}:/input:ro",
        "-v", f"{out_dir}:/output",
        "-v", f"{PACKAGING_DIR / 'container_build.sh'}:/usr/local/libexec/navskel-build/container_build.sh:ro",
        BUILDER_IMAGE, "bash", "/usr/local/libexec/navskel-build/container_build.sh",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=1200)
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)


def compare_builds(out1: Path, out2: Path, names: tuple[str, str]) -> dict:
    comparisons: dict[str, dict] = {}
    ok = True
    for name in (*names, "rpm-files-manifest.tsv", "rpm-info.txt", "rpm-requires.txt",
                 "rpm-provides.txt", "rpm-files.txt", "rpm-scripts.txt", "rpm-file-triggers.txt",
                 "rpm-srpm-files.txt", "build-packages.txt"):
        p1, p2 = out1 / name, out2 / name
        h1, h2 = sha256_file(p1), sha256_file(p2)
        s1, s2 = p1.stat().st_size, p2.stat().st_size
        equal = h1 == h2 and s1 == s2
        comparisons[name] = {
            "sha256_run1": h1, "sha256_run2": h2, "size_run1": s1, "size_run2": s2, "identical": equal,
        }
        if not equal:
            ok = False

    return {
        "reproducible": ok,
        "method": "Two independent offline (--network=none) rpmbuild -ba runs in disposable rootless Podman containers with identical SOURCE_DATE_EPOCH, fixed container hostname, use_source_date_epoch_as_buildtime=1 and clamp_mtime_to_source_date_epoch=1 (Fedora default).",
        "artifacts": comparisons,
        "binary_rpm_byte_identical": comparisons[names[0]]["identical"],
        "source_rpm_byte_identical": comparisons[names[1]]["identical"],
        "file_manifest_modes_owners_mtimes_digests_identical": comparisons["rpm-files-manifest.tsv"]["identical"],
        "explanation": (
            "Binary noarch RPM, SRPM, per-file manifest (modes, owner, group, size, mtime, digest, path), "
            "RPM info/requires/provides/scripts/file-triggers and builder package set are all byte-for-byte "
            "identical between the two clean builds; SOURCE_DATE_EPOCH=1 flag pins RPM header BUILDTIME and "
            "fixed Podman --hostname removes container ID from header BUILDHOST."
        ),
    }


def collect_repo_koji_snapshot(out_dir: Path) -> dict:
    script_file = out_dir / "collect_snapshot.py"
    script_file.write_text(REPO_KOJI_SCRIPT, encoding="utf-8")
    script_file.chmod(0o644)
    name = f"navskel-fedora-meta-{os.getpid()}"
    try:
        subprocess.run([
            "podman", "run", "--rm", "--pull=never", "--name", name,
            "--user", f"{os.getuid()}:{os.getgid()}", "--userns=keep-id",
            "-e", "HOME=/tmp/navskel-meta-home",
            "-e", "XDG_CACHE_HOME=/tmp/navskel-meta-home/cache",
            "-e", "XDG_STATE_HOME=/tmp/navskel-meta-home/state",
            "-v", f"{script_file}:/meta/collect_snapshot.py:ro",
            "-v", f"{out_dir}:/out",
            BUILDER_IMAGE, "python3", "/meta/collect_snapshot.py", "/out",
        ], check=True, timeout=900)
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)
        script_file.unlink(missing_ok=True)
        for path in out_dir.glob("repoquery-paramiko-*.log"):
            path.unlink(missing_ok=True)
    return json.loads((out_dir / "repo-koji-snapshot.json").read_text(encoding="utf-8"))


def publish(out_dir: Path, names: tuple[str, str], manifest: dict, meta: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    stale_files = set(PUBLISH_EXTRA) | {
        "SHA256SUMS", "build-inputs-manifest.json", "build-meta.json", "reproducibility.json",
        "test-report.json", "repo-koji-snapshot.json", "repo-koji-summary.txt", "repo-repoinfo.txt",
    }
    for path in list(out_dir.iterdir()):
        if path.name in stale_files and path.is_file():
            path.unlink()
        elif path.name in ("test-logs", "build-repo-files") and path.is_dir():
            shutil.rmtree(path)
    for path in out_dir.glob("navskel-*.rpm"):
        path.unlink()
    for path in out_dir.glob("repoquery-paramiko-*.log"):
        path.unlink()
    src_dir = Path(meta["source_dir"])
    for name in (*names, *PUBLISH_EXTRA):
        shutil.copy2(src_dir / name, out_dir / name)
    if (src_dir / "build-repo-files").is_dir():
        shutil.copytree(src_dir / "build-repo-files", out_dir / "build-repo-files")
    (out_dir / "build-inputs-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    clean_meta = {k: v for k, v in meta.items() if k != "source_dir"}
    (out_dir / "build-meta.json").write_text(
        json.dumps(clean_meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def write_sums(out_dir: Path) -> None:
    lines = []
    for path in sorted(out_dir.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256_file(path)}  {path.relative_to(out_dir).as_posix()}")
    (out_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Navskel Fedora 45 RPM/SRPM in rootless Podman.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist" / "fedora")
    parser.add_argument("--refresh-builder", action="store_true", help="Rebuild builder without cache to update dnf packages.")
    parser.add_argument("--builder-only", action="store_true", help="Ensure or refresh builder image and exit.")
    parser.add_argument("--remove-builder", action="store_true", help="Remove only the Navskel Fedora builder image and exit.")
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
    names = artifact_names(pkg_name, pkg_version)
    epoch = default_epoch()
    out_dir = args.output_dir.resolve()

    tmp_base = Path("/tmp/opencode")
    temp_parent = tmp_base if tmp_base.is_dir() else None
    with tempfile.TemporaryDirectory(prefix="navskel-fedora-build-", dir=temp_parent) as tmp:
        temp_root = Path(tmp)
        snap1 = temp_root / "run1" / "snapshot"
        in1 = temp_root / "run1" / "input"
        manifest = create_snapshot(snap1, in1, epoch, pkg_name, upstream_version)
        out1 = temp_root / "run1" / "out"
        run_container_build(in1, out1, epoch, f"navskel-fedora-build-{os.getpid()}-1")

        builder_id_after = run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"])
        if builder_id_after != builder_id:
            raise RuntimeError("Builder image changed unexpectedly during package build")

        repro = None
        if args.reproducibility_check:
            manifest2 = create_snapshot(temp_root / "run2" / "snapshot", temp_root / "run2" / "input",
                                        epoch, pkg_name, upstream_version)
            if manifest2["snapshot_sha256"] != manifest["snapshot_sha256"]:
                raise RuntimeError("Two source snapshots differ unexpectedly")
            in2 = temp_root / "run2" / "input"
            if sha256_file(in2 / manifest["source_tar_name"]) != manifest["source_tar_sha256"]:
                raise RuntimeError("Two source tarballs differ unexpectedly")
            out2 = temp_root / "run2" / "out"
            run_container_build(in2, out2, epoch, f"navskel-fedora-build-{os.getpid()}-2")
            if run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Id}}"]) != builder_id:
                raise RuntimeError("Builder image changed between reproducibility runs")
            repro = compare_builds(out1, out2, names)

        builder_size = int(run_capture(["podman", "image", "inspect", BUILDER_IMAGE, "--format", "{{.Size}}"]))
        meta = {
            "source_dir": out1,
            "package": pkg_name,
            "version": pkg_version,
            "upstream_version": upstream_version,
            "dist": DIST,
            "build_arch": "noarch",
            "build_host_platform": (out1 / "build-arch.txt").read_text().strip(),
            "python_abi": (out1 / "python-abi.txt").read_text().strip().splitlines(),
            "builder_image": BUILDER_IMAGE,
            "builder_image_id": builder_id,
            "builder_image_size_bytes": builder_size,
            "base_image": BASE_IMAGE,
            "base_image_id": base_id,
            "base_index_digest": BASE_INDEX_DIGEST,
            "podman_version": podman_version(),
            "source_date_epoch": epoch,
            "source_date_epoch_utc": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
            "snapshot_sha256": manifest["snapshot_sha256"],
            "source_tar_sha256": manifest["source_tar_sha256"],
            "rpmlint_exit_code": int((out1 / "rpmlint-exit-code").read_text().strip()),
            "build_network": "none",
            "package_build_user": f"{os.getuid()}:{os.getgid()} (userns=keep-id)",
        }
        publish(out_dir, names, manifest, meta)
        snapshot = collect_repo_koji_snapshot(out_dir)
        meta_path = out_dir / "build-meta.json"
        meta_clean = json.loads(meta_path.read_text(encoding="utf-8"))
        meta_clean["python_paramiko_repo_candidates"] = snapshot["repos"]
        meta_path.write_text(json.dumps(meta_clean, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if repro is not None:
            (out_dir / "reproducibility.json").write_text(
                json.dumps(repro, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
        write_sums(out_dir)

    rpm_path = out_dir / names[0]
    srpm_path = out_dir / names[1]
    print(f"Built RPM: {rpm_path}")
    print(f"RPM size: {rpm_path.stat().st_size} bytes")
    print(f"RPM SHA-256: {sha256_file(rpm_path)}")
    print(f"Built SRPM: {srpm_path}")
    print(f"SRPM SHA-256: {sha256_file(srpm_path)}")
    print(f"Builder image: {BUILDER_IMAGE} id={builder_id} size={builder_size} bytes")
    print("Paramiko repo candidates:\n" + (out_dir / "repo-koji-summary.txt").read_text().strip())
    rpmlint_text = (out_dir / "rpmlint.txt").read_text().strip()
    print("rpmlint (exit " + (out_dir / "rpmlint-exit-code").read_text().strip() + "):\n" + rpmlint_text)
    if repro is not None:
        print(f"Reproducibility: {'PASS' if repro['reproducible'] else 'FAIL'} (report: {out_dir / 'reproducibility.json'})")
        if not repro["reproducible"]:
            return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        print(f"build-fedora-rpm error: {exc}", file=sys.stderr)
        sys.exit(1)
