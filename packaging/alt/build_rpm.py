from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
PACKAGING_DIR = ROOT / "packaging" / "alt"
IGNORE_NAMES = ("__pycache__", "*.pyc", "*.pyo", ".gitkeep", ".pytest_cache", "*.egg-info")
SISYPHUS_NO_CHECK = "packager,changelog,gpg"
WORK_MARKER = ".navskel-t085-workdir"
PUBLISH_EXTRA = (
    "build.log",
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
    "srpm-files-manifest.tsv",
    "srpm-buildtime.txt",
    "rpm-changelog.txt",
    "sisyphus-check-external.txt",
    "sisyphus-check-packager-domain.txt",
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_capture(args: list[str], *, env: dict[str, str] | None = None, timeout: int = 300) -> str:
    result = subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout, check=False)
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(args)}\n"
            f"{result.stdout[-1500:]}\n{result.stderr[-1500:]}"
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
        raise RuntimeError("Cannot parse Name/Version/Release from ALT RPM spec")
    name, version, release = name_m.group(1), ver_m.group(1), rel_m.group(1)
    if name != project["name"] or version != project["version"]:
        raise RuntimeError(f"Spec {name} {version} inconsistent with pyproject {project['name']} {project['version']}")
    pkg_version = f"{version}-{release}"
    source0 = re.search(r"^Source0:\s*(\S+)\s*$", text, re.M)
    url = source0.group(1).replace("%{version}", version) if source0 else ""
    if not url.endswith(f"{name}-{version}.tar.gz"):
        raise RuntimeError(f"Spec Source0 basename {url!r} does not match deterministic tarball")
    return name, version, pkg_version


def artifact_names(pkg_name: str, pkg_version: str) -> tuple[str, str]:
    return (f"{pkg_name}-{pkg_version}.noarch.rpm", f"{pkg_name}-{pkg_version}.src.rpm")


def default_epoch() -> int:
    configured = os.environ.get("SOURCE_DATE_EPOCH")
    if configured:
        epoch = int(configured)
    else:
        match = re.search(r"^\*\s+([A-Za-z]{3})\s+([A-Za-z]{3})\s+(\d{1,2})\s+(\d{4})\b", spec_text(), re.M)
        if not match:
            raise RuntimeError("Cannot parse first %changelog date from ALT spec")
        weekdays = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
        months = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
                  "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
        if match.group(1) not in weekdays or match.group(2) not in months:
            raise RuntimeError("Non-English weekday/month token in RPM %changelog")
        parsed = datetime(int(match.group(4)), months[match.group(2)], int(match.group(3)), tzinfo=timezone.utc)
        if weekdays[parsed.weekday()] != match.group(1):
            raise RuntimeError("Weekday does not match calendar date in RPM %changelog")
        epoch = int(parsed.timestamp())
    if epoch >= int(time.time()):
        raise RuntimeError(f"SOURCE_DATE_EPOCH {epoch} must be in the past")
    return epoch


def create_snapshot(dest: Path, input_dir: Path, epoch: int, pkg_name: str, upstream_version: str) -> dict:
    dest.mkdir(parents=True, exist_ok=False)
    input_dir.mkdir(parents=True, exist_ok=False)
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(ROOT / name, dest / name)
    for name in ("src", "data"):
        shutil.copytree(ROOT / name, dest / name, ignore=shutil.ignore_patterns(*IGNORE_NAMES))
    po_target = dest / "locale" / "ru" / "LC_MESSAGES" / "ru.po"
    po_target.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "locale" / "ru" / "LC_MESSAGES" / "ru.po", po_target)

    forbidden = {".git", ".idea", "__pycache__", ".pytest_cache", ".testlab.env",
                 "navskel.mo", "tests", "tools", "debian", "packaging", "reference"}
    bad = [str(p.relative_to(dest)) for p in dest.rglob("*")
           if p.name in forbidden or p.suffix in (".pyc", ".pyo")]
    if bad:
        raise RuntimeError(f"Unexpected entries in source snapshot: {bad}")

    for path in sorted(dest.rglob("*")):
        path.chmod(0o755 if path.is_dir() else 0o644)
        os.utime(path, (epoch, epoch))
    os.utime(dest, (epoch, epoch))

    entries: dict[str, dict] = {}
    for path in sorted(dest.rglob("*")):
        if path.is_file():
            rel = path.relative_to(dest).as_posix()
            data = path.read_bytes()
            entries[rel] = {"sha256": sha256_bytes(data), "size": len(data), "mode": "0o644"}
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    snapshot_sha256 = sha256_bytes(canonical)

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for path in sorted(dest.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(dest).as_posix()
            data = path.read_bytes()
            info = tarfile.TarInfo(f"{pkg_name}-{upstream_version}/{rel}")
            info.size = len(data)
            info.mtime = epoch
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            tf.addfile(info, io.BytesIO(data))
    tar_name = f"{pkg_name}-{upstream_version}.tar.gz"
    tar_path = input_dir / tar_name
    with tar_path.open("wb") as stream:
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=epoch) as gz:
            gz.write(raw.getvalue())

    shutil.copyfile(PACKAGING_DIR / "navskel.spec", input_dir / "navskel.spec")
    shutil.copyfile(ROOT / "debian" / "navskel.1", input_dir / "navskel.1")
    for name in (tar_name, "navskel.spec", "navskel.1"):
        os.utime(input_dir / name, (epoch, epoch))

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


def build_srpm(input_dir: Path, out_dir: Path, epoch: int) -> Path:
    top = out_dir / "srpm-top"
    for sub in ("BUILD", "SOURCES", "SPECS", "SRPMS", "RPMS"):
        (top / sub).mkdir(parents=True)
    clean_home = out_dir / "srpm-home"
    clean_home.mkdir()
    shutil.copyfile(input_dir / "navskel.spec", top / "SPECS" / "navskel.spec")
    for src in input_dir.glob("*"):
        if src.name != "navskel.spec" and src.is_file():
            shutil.copyfile(src, top / "SOURCES" / src.name)
    os.utime(top / "SPECS" / "navskel.spec", (epoch, epoch))

    env = dict(os.environ)
    env.update({"SOURCE_DATE_EPOCH": str(epoch), "HOME": str(clean_home), "LC_ALL": "C.UTF-8", "TZ": "UTC"})
    pkg_name, upstream_version, pkg_version = package_versions()
    srpm_path = top / "SRPMS" / f"{pkg_name}-{pkg_version}.src.rpm"
    run_capture([
        "rpmbuild", "-bs", "--nodeps",
        "--define", f"_topdir {top}",
        "--define", "packager Alexander Stadnikov",
        "--define", "buildhost navskel-t085.hasher.altlinux.org",
        str(top / "SPECS" / "navskel.spec"),
    ], env=env, timeout=300)
    if not srpm_path.is_file():
        matches = list((top / "SRPMS").glob("*.src.rpm"))
        if len(matches) != 1:
            raise RuntimeError(f"Expected one SRPM in {top / 'SRPMS'}, found {matches}")
        srpm_path = matches[0]
    buildtime = int(run_capture(["rpm", "-qp", "--qf", "%{BUILDTIME}", str(srpm_path)]))
    if buildtime != epoch:
        raise RuntimeError(f"SRPM BUILDTIME {buildtime} != SOURCE_DATE_EPOCH {epoch}")
    return srpm_path


def mountpoints_under(path: Path) -> list[str]:
    target = path.resolve()
    mounts = []
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        mp = fields[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
        mp_path = Path(mp)
        if mp_path == target or target in mp_path.parents:
            mounts.append(mp)
    return sorted(mounts)


def is_tmpfs(path: Path) -> bool:
    probe = path.resolve()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    probe_dev = probe.stat().st_dev
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        mp = Path(parts[4].replace("\\040", " "))
        rest = parts[5:]
        if mp == probe or mp in probe.parents:
            dash = rest.index("-") if "-" in rest else -1
            if dash >= 0 and len(rest) > dash + 1 and rest[dash + 1] == "tmpfs":
                if mp.stat().st_dev == probe_dev:
                    return True
    return False


def cleanup_workdir(workdir: Path, *, run_hsh_cleanup: bool = True) -> None:
    if not workdir.exists():
        return
    marker = workdir / WORK_MARKER
    if not marker.is_file():
        raise RuntimeError(f"Refusing cleanup of unmarked workdir: {workdir}")
    if run_hsh_cleanup and (workdir / "chroot").exists():
        subprocess.run(["hsh", "--cleanup-only", f"--workdir={workdir}"], stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=600, check=False)
    remaining = mountpoints_under(workdir)
    if remaining:
        raise RuntimeError(f"Refusing rmtree over mounted paths in {workdir}: {remaining}")
    shutil.rmtree(workdir)


def run_hasher_build(srpm_path: Path, workdir: Path, out_dir: Path, pkg_name: str, pkg_version: str) -> None:
    if workdir.exists():
        raise RuntimeError(f"Workdir must not pre-exist (clean independent root required): {workdir}")
    workdir.mkdir(parents=True)
    (workdir / WORK_MARKER).write_text("created by navskel build_rpm.py\n", encoding="utf-8")
    out_dir.mkdir(parents=True, exist_ok=True)

    hsh_cmd = [
        "hsh", f"--workdir={workdir}", "--lazy-cleanup", "--packager=Alexander Stadnikov",
        f"--no-sisyphus-check-in={SISYPHUS_NO_CHECK}",
        f"--no-sisyphus-check-out={SISYPHUS_NO_CHECK}",
        str(srpm_path),
    ]
    with (out_dir / "build.log").open("w", encoding="utf-8") as log:
        proc = subprocess.run(hsh_cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                              text=True, timeout=2400, check=False)
    if proc.returncode != 0:
        tail = (out_dir / "build.log").read_text(encoding="utf-8", errors="replace")[-3000:]
        raise RuntimeError(f"hsh build failed (rc={proc.returncode}):\n{tail}")

    def unique_output(suffix: str) -> Path:
        found = sorted(workdir.rglob(f"{pkg_name}-{pkg_version}.{suffix}.rpm"))
        non_chroot = [p for p in found if "chroot" not in p.relative_to(workdir).parts]
        candidates = non_chroot or found
        by_hash: dict[str, Path] = {}
        for p in candidates:
            if p.is_file():
                by_hash.setdefault(sha256_file(p), p)
        if len(by_hash) != 1:
            raise RuntimeError(f"Ambiguous hasher outputs for {suffix}: {candidates}")
        return next(iter(by_hash.values()))

    rpm_src = unique_output("noarch")
    srpm_src = unique_output("src")
    shutil.copy2(rpm_src, out_dir / rpm_src.name)
    shutil.copy2(srpm_src, out_dir / srpm_src.name)

    rpm_out = out_dir / rpm_src.name
    srpm_out = out_dir / srpm_src.name

    def qrpm(target: Path, qf: str) -> str:
        return run_capture(["rpm", "-qp", "--qf", qf, str(target)]) + "\n"

    (out_dir / "rpm-info.txt").write_text(run_capture(["rpm", "-qip", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-requires.txt").write_text(run_capture(["rpm", "-qpR", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-provides.txt").write_text(run_capture(["rpm", "-qp", "--provides", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-files.txt").write_text(run_capture(["rpm", "-qpl", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-scripts.txt").write_text(run_capture(["rpm", "-qp", "--scripts", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-file-triggers.txt").write_text(run_capture(["rpm", "-qp", "--filetriggers", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-files-manifest.tsv").write_text(
        qrpm(rpm_out, "[%{FILEMODES:octal} %{FILEUSERNAME} %{FILEGROUPNAME} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\n]"),
        encoding="utf-8",
    )
    (out_dir / "rpm-srpm-files.txt").write_text(run_capture(["rpm", "-qpl", str(srpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "srpm-files-manifest.tsv").write_text(
        qrpm(srpm_out, "[%{FILEMODES:octal} %{FILEUSERNAME} %{FILEGROUPNAME} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\n]"),
        encoding="utf-8",
    )
    (out_dir / "srpm-buildtime.txt").write_text(qrpm(srpm_out, "%{BUILDTIME}"), encoding="utf-8")
    (out_dir / "rpm-changelog.txt").write_text(run_capture(["rpm", "-qp", "--changelog", str(rpm_out)]) + "\n", encoding="utf-8")
    (out_dir / "rpm-tags.json").write_text(json.dumps(rpm_header_tags(rpm_out), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out_dir / "srpm-tags.json").write_text(json.dumps(rpm_header_tags(srpm_out), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out_dir / "build-arch.txt").write_text(platform.machine() + "\n", encoding="utf-8")
    py_abi = run_capture([
        "hsh-run", "--rooter", f"--workdir={workdir}", "--", "/usr/bin/python3", "-B", "-c",
        "import sys, sysconfig; print(sys.version); print('purelib=' + sysconfig.get_path('purelib'))",
    ], timeout=120)
    (out_dir / "python-abi.txt").write_text(py_abi + "\n", encoding="utf-8")
    pkgs = run_capture([
        "hsh-run", "--rooter", f"--workdir={workdir}", "--", "rpm", "-qa",
    ], timeout=120)
    (out_dir / "build-packages.txt").write_text(
        "\n".join(sorted(line.strip() for line in pkgs.splitlines() if line.strip())) + "\n",
        encoding="utf-8",
    )
    sisy = subprocess.run(["sisyphus_check", "--files", f"--no-check={SISYPHUS_NO_CHECK}", str(rpm_out), str(srpm_out)],
                          capture_output=True, text=True, timeout=120, check=False)
    (out_dir / "sisyphus-check-external.txt").write_text(
        f"command: sisyphus_check --files --no-check={SISYPHUS_NO_CHECK}\nexit_code={sisy.returncode}\n{sisy.stdout}{sisy.stderr}",
        encoding="utf-8")
    if sisy.returncode != 0:
        raise RuntimeError(f"External sisyphus_check failed (rc={sisy.returncode}):\n{sisy.stdout}{sisy.stderr}")
    raw_sc = subprocess.run(["sisyphus_check", "--files", "--no-check=gpg", str(rpm_out), str(srpm_out)],
                            capture_output=True, text=True, timeout=120, check=False)
    (out_dir / "sisyphus-check-packager-domain.txt").write_text(
        f"informational run with only gpg disabled, exit_code={raw_sc.returncode}\n{raw_sc.stdout}{raw_sc.stderr}",
        encoding="utf-8")


HEADER_TAGS = ("NAME", "VERSION", "RELEASE", "EPOCH", "ARCH", "BUILDTIME", "BUILDHOST", "SOURCERPM",
               "SIZE", "LICENSE", "PACKAGER", "VENDOR", "URL", "GROUP", "SUMMARY", "PAYLOADCOMPRESSOR", "RPMVERSION")


def rpm_header_tags(rpm_path: Path) -> dict[str, str]:
    fmt = "".join(f"{t}=%{{{t}}}\\n" for t in HEADER_TAGS)
    out = run_capture(["rpm", "-qp", "--qf", fmt, str(rpm_path)])
    result = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            result[k] = "" if v == "(none)" else v
    return result


def compare_builds(out1: Path, out2: Path, names: tuple[str, str], *, label: str = "hasher") -> dict:
    comparisons: dict[str, dict] = {}
    compare_files = (*names, "rpm-files-manifest.tsv", "rpm-info.txt", "rpm-requires.txt",
                     "rpm-provides.txt", "rpm-files.txt", "rpm-scripts.txt", "rpm-file-triggers.txt",
                     "rpm-srpm-files.txt", "srpm-files-manifest.tsv", "srpm-buildtime.txt",
                     "rpm-changelog.txt", "build-packages.txt")
    for name in compare_files:
        p1, p2 = out1 / name, out2 / name
        if not p1.is_file() or not p2.is_file():
            comparisons[name] = {"present": False}
            continue
        h1, h2 = sha256_file(p1), sha256_file(p2)
        s1, s2 = p1.stat().st_size, p2.stat().st_size
        comparisons[name] = {
            "sha256_run1": h1, "sha256_run2": h2, "size_run1": s1, "size_run2": s2,
            "identical": h1 == h2 and s1 == s2,
        }

    def srpm_member_digests(out_dir: Path) -> dict[str, dict[str, str]]:
        tmp = out_dir / "_srpm-x"
        tmp.mkdir(exist_ok=True)
        srpm_file = out_dir / names[1]
        p1 = subprocess.Popen(["rpm2cpio", str(srpm_file)], stdout=subprocess.PIPE)
        p2 = subprocess.run(["cpio", "-idm", "--quiet", "--no-preserve-owner"], cwd=str(tmp),
                            stdin=p1.stdout, capture_output=True)
        if p1.stdout is not None:
            p1.stdout.close()
        p1.wait()
        if p1.returncode != 0 or p2.returncode != 0:
            raise RuntimeError(f"Failed to extract SRPM {srpm_file}: {p2.stderr!r}")
        result = {p.name: {"sha256": sha256_file(p), "size": p.stat().st_size}
                  for p in sorted(tmp.iterdir()) if p.is_file()}
        shutil.rmtree(tmp)
        return result

    srpm_members1 = srpm_member_digests(out1)
    srpm_members2 = srpm_member_digests(out2)
    srpm_payload_equal = srpm_members1 == srpm_members2 and len(srpm_members1) == 3

    manifest_equal = comparisons["rpm-files-manifest.tsv"].get("identical", False)
    metadata_keys = ("rpm-requires.txt", "rpm-provides.txt", "rpm-scripts.txt",
                     "rpm-file-triggers.txt", "rpm-changelog.txt", "rpm-srpm-files.txt")
    metadata_equal = all(comparisons[k].get("identical", False) for k in metadata_keys)
    packages_equal = comparisons["build-packages.txt"].get("identical", False)
    bin_identical = comparisons[names[0]].get("identical", False)
    src_identical = comparisons[names[1]].get("identical", False)

    info1 = (out1 / "rpm-info.txt").read_text(encoding="utf-8", errors="replace").splitlines()
    info2 = (out2 / "rpm-info.txt").read_text(encoding="utf-8", errors="replace").splitlines()
    differing_info_lines = sorted(set(info1) ^ set(info2))
    tags1 = json.loads((out1 / "rpm-tags.json").read_text(encoding="utf-8"))
    tags2 = json.loads((out2 / "rpm-tags.json").read_text(encoding="utf-8"))
    diff_tags = {k: [tags1.get(k), tags2.get(k)] for k in sorted(set(tags1) | set(tags2)) if tags1.get(k) != tags2.get(k)}
    stag1 = json.loads((out1 / "srpm-tags.json").read_text(encoding="utf-8"))
    stag2 = json.loads((out2 / "srpm-tags.json").read_text(encoding="utf-8"))
    diff_stags = {k: [stag1.get(k), stag2.get(k)] for k in sorted(set(stag1) | set(stag2)) if stag1.get(k) != stag2.get(k)}
    only_buildtime_bin = set(diff_tags) <= {"BUILDTIME"}
    only_buildtime_srpm = set(diff_stags) <= {"BUILDTIME"}

    return {
        "reproducible": (manifest_equal and metadata_equal and packages_equal and srpm_payload_equal
                         and only_buildtime_bin and only_buildtime_srpm),
        "binary_rpm_byte_identical": bin_identical,
        "source_rpm_byte_identical": src_identical,
        "source_rpm_payload_identical": srpm_payload_equal,
        "source_rpm_member_sha256": srpm_members1,
        "rpm_differing_header_tags": diff_tags,
        "srpm_differing_header_tags": diff_stags,
        "binary_header_diff_limited_to_wallclock_buildtime": only_buildtime_bin,
        "srpm_header_diff_limited_to_wallclock_buildtime": only_buildtime_srpm,
        "payload_and_permissions_identical": manifest_equal,
        "dependencies_scripts_metadata_identical": metadata_equal,
        "build_packages_identical": packages_equal,
        "differing_rpm_info_lines": differing_info_lines,
        "method": f"Two sequential independent clean native ALT hasher builds ({label}) in fresh empty workdirs from the same deterministic SRPM.",
        "artifacts": comparisons,
        "explanation": (
            "ALT rpm-build 4.0.4 sets file MTIMES and SRPM BUILDTIME from SOURCE_DATE_EPOCH (propagated by hsh from SRPM BUILDTIME), "
            "but always sets binary RPM header BUILDTIME to wall-clock build time (verified on minimal control package). "
            "Reproducibility therefore checks byte-identical per-file digests/modes/owners/mtimes/paths (rpm-files-manifest.tsv), "
            "requires/provides/scripts/triggers/changelog equality and identical resolved build package NVRs; "
            "binary_rpm_byte_identical records whether the wall-clock BUILDTIME still differed."
        ),
    }


def write_sums(out_dir: Path) -> None:
    lines = []
    for path in sorted(out_dir.rglob("*")):
        if path.is_file() and path.name != "SHA256SUMS":
            lines.append(f"{sha256_file(path)}  {path.relative_to(out_dir).as_posix()}")
    (out_dir / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")


def sanitize_text(text: str, replacements: dict[str, str]) -> str:
    for src, dst in sorted(replacements.items(), key=lambda kv: -len(kv[0])):
        if src:
            text = text.replace(src, dst)
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Navskel ALT Linux RPM/SRPM natively with hasher.")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist" / "alt")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "hasher",
                        help="Parent directory on non-tmpfs filesystem for fresh hasher workdirs (default ~/hasher)")
    parser.add_argument("--reproducibility-check", action="store_true", help="Run two independent clean hasher builds and compare them.")
    parser.add_argument("--keep-workdirs", action="store_true", help="Keep temporary hasher workdirs for debugging (cleaned via hsh --cleanup-only otherwise).")
    args = parser.parse_args()

    if os.geteuid() == 0:
        raise SystemExit("Run as an unprivileged user without sudo (hasher uses hasher-priv).")
    for tool in ("hsh", "hsh-run", "rpmbuild", "rpm", "sisyphus_check"):
        if shutil.which(tool) is None:
            raise SystemExit(f"Required ALT build tool missing on PATH: {tool}")

    out_dir = args.output_dir.resolve()
    work_root = args.work_root.resolve()
    if is_tmpfs(work_root):
        raise SystemExit(f"Work root {work_root} is on tmpfs (RAM-backed); choose an ext4/disk directory such as ~/hasher or ~/navskel-t085-build/work.")
    work_root.mkdir(parents=True, exist_ok=True)

    pkg_name, upstream_version, pkg_version = package_versions()
    names = artifact_names(pkg_name, pkg_version)
    epoch = default_epoch()

    run1_out = Path(tempfile.mkdtemp(prefix="navskel-alt-out1-", dir=str(work_root)))
    run2_out = Path(tempfile.mkdtemp(prefix="navskel-alt-out2-", dir=str(work_root)))
    for p in (run1_out, run2_out):
        shutil.rmtree(p)
        p.mkdir()

    wd1 = Path(tempfile.mkdtemp(prefix="navskel-hasher-run1-", dir=str(work_root)))
    wd1.rmdir()
    wd2 = Path(tempfile.mkdtemp(prefix="navskel-hasher-run2-", dir=str(work_root)))
    wd2.rmdir()

    repo_state_before: dict = {}
    meta: dict = {}
    repro = None
    try:
        repo_state_before = collect_repo_state()
        snap1 = work_root / f"navskel-snap1-{os.getpid()}"
        in1 = work_root / f"navskel-in1-{os.getpid()}"
        manifest = create_snapshot(snap1, in1, epoch, pkg_name, upstream_version)
        srpm = build_srpm(in1, run1_out, epoch)
        srpm_stage = work_root / f"navskel-srpm1-{os.getpid()}"
        srpm_stage.mkdir()
        srpm_copy = srpm_stage / names[1]
        shutil.move(str(srpm), srpm_copy)
        shutil.rmtree(run1_out / "srpm-top", ignore_errors=True)
        shutil.rmtree(run1_out / "srpm-home", ignore_errors=True)
        shutil.rmtree(snap1)
        shutil.rmtree(in1)

        try:
            run_hasher_build(srpm_copy, wd1, run1_out, pkg_name, pkg_version)
        finally:
            shutil.rmtree(srpm_stage, ignore_errors=True)

        repo_state_after1 = collect_repo_state()
        if args.reproducibility_check:
            snap2 = work_root / f"navskel-snap2-{os.getpid()}"
            in2 = work_root / f"navskel-in2-{os.getpid()}"
            manifest2 = create_snapshot(snap2, in2, epoch, pkg_name, upstream_version)
            if manifest2["snapshot_sha256"] != manifest["snapshot_sha256"]:
                raise RuntimeError("Source snapshot changed between reproducibility runs")
            if sha256_file(in2 / manifest["source_tar_name"]) != manifest["source_tar_sha256"]:
                raise RuntimeError("Source tarball changed between reproducibility runs")
            srpm2 = build_srpm(in2, run2_out, epoch)
            srpm_stage2 = work_root / f"navskel-srpm2-{os.getpid()}"
            srpm_stage2.mkdir()
            srpm2_copy = srpm_stage2 / names[1]
            shutil.move(str(srpm2), srpm2_copy)
            shutil.rmtree(run2_out / "srpm-top", ignore_errors=True)
            shutil.rmtree(run2_out / "srpm-home", ignore_errors=True)
            shutil.rmtree(snap2)
            shutil.rmtree(in2)
            try:
                run_hasher_build(srpm2_copy, wd2, run2_out, pkg_name, pkg_version)
            finally:
                shutil.rmtree(srpm_stage2, ignore_errors=True)
            repo_state_after2 = collect_repo_state()
            repro = compare_builds(run1_out, run2_out, names)
            repro["repo_release_codenames_before"] = repo_state_before.get("release_codenames")
            repro["repo_release_codenames_after_run1"] = repo_state_after1.get("release_codenames")
            repro["repo_release_codenames_after_run2"] = repo_state_after2.get("release_codenames")

        meta = {
            "package": pkg_name,
            "version": pkg_version,
            "upstream_version": upstream_version,
            "release": pkg_version.split("-", 1)[1],
            "build_arch": "noarch",
            "build_method": "native ALT hasher (hsh) on ext4 workdir, unprivileged user",
            "source_date_epoch": epoch,
            "source_date_epoch_utc": datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(),
            "snapshot_sha256": manifest["snapshot_sha256"],
            "source_tar_sha256": manifest["source_tar_sha256"],
            "sisyphus_check_disabled_in_hasher": SISYPHUS_NO_CHECK,
            "sisyphus_check_disabled_reason": (
                "gpg: local packages are not signed by ALT Team keys; "
                "packager and changelog: sisyphus_check hardcodes @altlinux.org maintainer domain, "
                "which must not be fabricated for external author Alexander Stadnikov."
            ),
            "tools": {
                t: run_capture([t, "--version"]).splitlines()[0]
                for t in ("hsh", "rpm", "rpmbuild")
            },
        }
    finally:
        if not args.keep_workdirs:
            for wd in (wd1, wd2):
                cleanup_workdir(wd)
        for p in (run1_out.parent / "srpm-top", run1_out.parent / "srpm-home"):
            pass

    out_dir.mkdir(parents=True, exist_ok=True)
    stale = set(PUBLISH_EXTRA) | {"SHA256SUMS", "build-inputs-manifest.json", "build-meta.json",
                                  "reproducibility.json", "test-report.json", "repo-state.json"}
    for path in list(out_dir.iterdir()):
        if path.name in stale and path.is_file():
            path.unlink()
        elif path.name == "test-logs" and path.is_dir():
            shutil.rmtree(path)
    for path in out_dir.glob("navskel-*.rpm"):
        path.unlink()

    replacements = {str(work_root): "<hasher-work-root>", str(Path.home()): "<HOME>"}
    for name in (*names, *PUBLISH_EXTRA):
        src = run1_out / name
        if src.is_file():
            if name.endswith(".txt") or name.endswith(".log") or name.endswith(".tsv"):
                text = sanitize_text(src.read_text(encoding="utf-8", errors="replace"), replacements)
                (out_dir / name).write_text(text, encoding="utf-8")
            else:
                shutil.copy2(src, out_dir / name)
    (out_dir / "build-inputs-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out_dir / "build-meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out_dir / "repo-state.json").write_text(
        json.dumps(repo_state_before, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    if repro is not None:
        (out_dir / "reproducibility.json").write_text(json.dumps(repro, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    write_sums(out_dir)

    shutil.rmtree(run1_out, ignore_errors=True)
    shutil.rmtree(run2_out, ignore_errors=True)

    rpm_path = out_dir / names[0]
    srpm_path = out_dir / names[1]
    print(f"Built RPM: {rpm_path}")
    print(f"RPM size: {rpm_path.stat().st_size} bytes")
    print(f"RPM SHA-256: {sha256_file(rpm_path)}")
    print(f"Built SRPM: {srpm_path}")
    print(f"SRPM size: {srpm_path.stat().st_size} bytes")
    print(f"SRPM SHA-256: {sha256_file(srpm_path)}")
    if repro is not None:
        print(f"Reproducibility: {'PASS' if repro['reproducible'] else 'FAIL'} "
              f"(binary byte-identical={repro['binary_rpm_byte_identical']}, "
              f"srpm byte-identical={repro['source_rpm_byte_identical']})")
        if not repro["reproducible"]:
            return 1
    return 0


def collect_repo_state() -> dict:
    os_release = {}
    for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            os_release[k] = v.strip('"')

    sources = []
    source_files = [Path("/etc/apt/sources.list"), *sorted(Path("/etc/apt/sources.list.d").glob("*.list"))]
    file_hashes = {}
    for sf in source_files:
        if sf.is_file():
            file_hashes[str(sf)] = sha256_file(sf)
            for line in sf.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("rpm ") or line.startswith("rpm-dir "):
                    clean = re.sub(r"(://)[^/@\s]+:[^/@\s]+@", r"\1<redacted>@", line)
                    sources.append({"file": str(sf), "line": clean})

    release_files = []
    release_codenames = {}
    lists_dir = Path("/var/lib/apt/lists")
    if lists_dir.is_dir():
        for p in sorted(lists_dir.glob("*release*")):
            if p.is_file() and p.name != "lock":
                release_files.append({"file": p.name, "size": p.stat().st_size, "sha256": sha256_file(p)})
        for p in sorted(lists_dir.glob("*pkglist*")):
            if p.is_file():
                release_files.append({"file": p.name, "size": p.stat().st_size, "sha256": sha256_file(p)})
        for key in ("x86%5f64_base_release", "noarch_base_release", "x86%5f64-i586_base_release"):
            for p in lists_dir.glob(f"*{key}"):
                if p.is_file():
                    info = {}
                    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                        for k in ("Origin", "Label", "Suite", "Date", "Codename", "Version"):
                            if line.startswith(k + ":"):
                                info[k] = line.split(":", 1)[1].strip()
                    release_codenames[p.name] = info

    return {
        "snapshot_kind": "rolling Sisyphus repository state on ALT Regular 20260806 image (not an immutable snapshot)",
        "os_release": os_release,
        "altlinux_release_file": Path("/etc/altlinux-release").read_text(encoding="utf-8").strip()
            if Path("/etc/altlinux-release").is_file() else None,
        "architecture": platform.machine(),
        "kernel": platform.release(),
        "active_repository_lines": sources,
        "source_list_file_sha256": file_hashes,
        "local_apt_release_and_pkglist_hashes": release_files,
        "release_codenames": release_codenames,
        "captured_utc": datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
