from __future__ import annotations

import argparse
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

from build_fedora_rpm import (
    BASE_IMAGE,
    BASE_INDEX_DIGEST,
    BUILD_HOSTNAME,
    BUILDER_IMAGE,
    PACKAGING_DIR,
    ROOT,
    artifact_names,
    ensure_base_image,
    ensure_podman,
    package_versions,
    sha256_file,
    write_sums,
)

ALLOWED_RPMLINT_TAGS: dict[str, str] = {}
FORBIDDEN_PAYLOAD_BYTES = (
    b"ssh-manager", b"SSH Manager", b"ssh_manager", b"SshManager",
    b"/mnt/data", b"/home/", b"/tmp/work",
    b"/tmp/navskel-build-home", b"test-fedora-rpm.sh", b"dev_desktop.py",
)

INSPECT_SCRIPT = r"""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

def run(args, cwd=None):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise SystemExit(f"command failed: {args}\n{p.stderr}")
    return p.stdout

def extract(rpm_path: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    p1 = subprocess.Popen(["rpm2cpio", str(rpm_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen(
        ["cpio", "-idm", "--quiet", "--no-preserve-owner"],
        cwd=str(dest), stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert p1.stdout is not None
    p1.stdout.close()
    out2, err2 = p2.communicate(timeout=120)
    err1 = p1.stderr.read() if p1.stderr else b""
    rc1 = p1.wait(timeout=10)
    if rc1 != 0 or p2.returncode != 0:
        raise SystemExit(f"rpm2cpio/cpio failed: {rc1} {err1!r} / {p2.returncode} {err2!r}")

work = Path("/inspect")
rpm_path = Path(sys.argv[1])
srpm_path = Path(sys.argv[2])
extract(rpm_path, work / "payload")
extract(srpm_path, work / "srpm")

tags = ["NAME", "VERSION", "RELEASE", "ARCH", "LICENSE", "URL", "SUMMARY", "VENDOR", "PACKAGER",
        "GROUP", "SOURCERPM", "OPENPGP", "SIGMD5", "BUILDTIME", "BUILDHOST", "PAYLOADCOMPRESSOR",
        "EPOCH", "EPOCHNUM"]
header = {}
for tag in tags:
    val = run(["rpm", "-qp", "--qf", f"%{{{tag}}}", str(rpm_path)]).strip()
    header[tag] = "" if val == "(none)" else val

file_lines = run([
    "rpm", "-qp", "--qf",
    "[%{FILEMODES:octal} %{FILEUSERNAME} %{FILEGROUPNAME} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\\n]",
    str(rpm_path),
]).splitlines()

payload_files = {}
for p in sorted((work / "payload").rglob("*")):
    rel = "/" + p.relative_to(work / "payload").as_posix()
    if p.is_file():
        payload_files[rel] = {
            "size": p.stat().st_size,
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
            "mode": oct(stat.S_IMODE(p.lstat().st_mode)),
        }

srpm_files = sorted(p.name for p in (work / "srpm").iterdir())
report = {
    "header": header,
    "requires": run(["rpm", "-qpR", str(rpm_path)]).splitlines(),
    "provides": run(["rpm", "-qp", "--provides", str(rpm_path)]).splitlines(),
    "scripts": run(["rpm", "-qp", "--scripts", str(rpm_path)]),
    "filetriggers": run(["rpm", "-qp", "--filetriggers", str(rpm_path)]),
    "file_list": run(["rpm", "-qpl", str(rpm_path)]).splitlines(),
    "file_manifest_lines": file_lines,
    "srpm_file_list": run(["rpm", "-qpl", str(srpm_path)]).splitlines(),
    "srpm_top_files": srpm_files,
    "srpm_scripts": run(["rpm", "-qp", "--scripts", str(srpm_path)]),
    "srpm_header": {
        "NAME": run(["rpm", "-qp", "--qf", "%{NAME}", str(srpm_path)]).strip(),
        "VERSION": run(["rpm", "-qp", "--qf", "%{VERSION}", str(srpm_path)]).strip(),
        "RELEASE": run(["rpm", "-qp", "--qf", "%{RELEASE}", str(srpm_path)]).strip(),
        "ARCH": run(["rpm", "-qp", "--qf", "%{ARCH}", str(srpm_path)]).strip(),
        "LICENSE": run(["rpm", "-qp", "--qf", "%{LICENSE}", str(srpm_path)]).strip(),
        "BUILDARCH": run(["rpm", "-qp", "--qf", "%{BUILDARCH}", str(srpm_path)]).strip(),
    },
    "payload_files": payload_files,
}
(work / "inspection.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
print("INSPECTION_OK")
"""

OLD_BUILD_SCRIPT = r"""#!/usr/bin/env bash
set -euo pipefail
export HOME=/tmp/old-home LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH"
mkdir -p "$HOME" /tmp/oldwork/SOURCES /tmp/oldwork/tmp
cd /tmp/oldwork/SOURCES
rpm2cpio /srpm/navskel-*.src.rpm > /tmp/oldwork/srpm.cpio
cpio -idm --quiet --no-preserve-owner < /tmp/oldwork/srpm.cpio
ls -la /tmp/oldwork/SOURCES
cp /oldsrc/navskel.spec /tmp/oldwork/navskel.spec
rpmbuild -ba \
    --define "use_source_date_epoch_as_buildtime 1" \
    --define "_topdir /tmp/oldwork/top" \
    --define "_sourcedir /tmp/oldwork/SOURCES" \
    --define "_specdir /tmp/oldwork" \
    --define "_builddir /tmp/oldwork/BUILD" \
    --define "_buildrootdir /tmp/oldwork/BUILDROOT" \
    --define "_rpmdir /tmp/oldwork/RPMS" \
    --define "_srcrpmdir /tmp/oldwork/SRPMS" \
    --define "_tmppath /tmp/oldwork/tmp" \
    /tmp/oldwork/navskel.spec > /oldout/build-old.log 2>&1 || { tail -80 /oldout/build-old.log >&2; exit 1; }
cp /tmp/oldwork/RPMS/noarch/navskel-*.noarch.rpm /oldout/
python3 - <<'EOF'
import glob, subprocess
old = glob.glob('/oldout/navskel-*.noarch.rpm')[0]
old_evr = subprocess.check_output(['rpm', '-qp', '--qf', '%{VERSION}-%{RELEASE}', old], text=True)
assert old_evr == '0.2.0-0.test.fc45', old_evr
print('OLD_TEST_RPM_EVR=' + old_evr)
EOF
"""


def check_rpmlint(output_root: Path) -> dict:
    text = (output_root / "rpmlint.txt").read_text(encoding="utf-8")
    exit_code = int((output_root / "rpmlint-exit-code").read_text().strip())
    findings = []
    for line in text.splitlines():
        m = re.match(r"^[^:]+:\s+(E|W|I|X):\s+(.*)$", line)
        if m:
            findings.append({"level": m.group(1), "line": line})
    unclassified = [
        f for f in findings
        if f["level"] in ("E", "X") or not any(f["line"].endswith(" " + tag) or f": {tag} " in f["line"] for tag in ALLOWED_RPMLINT_TAGS)
    ]
    if exit_code != 0 or unclassified:
        raise RuntimeError(f"rpmlint failed classification (exit={exit_code}): {unclassified or text}")
    return {"exit_code": exit_code, "findings": findings, "raw_tail": text.strip().splitlines()[-1] if text.strip() else ""}


def inspect_package(rpm_path: Path, srpm_path: Path, out_logs: Path) -> dict:
    pkg_name, upstream_version, pkg_version = package_versions()
    expected_rpm, expected_srpm = artifact_names(pkg_name, pkg_version)
    if rpm_path.name != expected_rpm or srpm_path.name != expected_srpm:
        raise RuntimeError(f"Artifact filenames {rpm_path.name}/{srpm_path.name} differ from expected {expected_rpm}/{expected_srpm}")

    tmp_base = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="navskel-rpm-inspect-", dir=tmp_base) as tmp:
        work = Path(tmp)
        (work / "inspect").mkdir(mode=0o755)
        (work / "inspect_script.py").write_text(INSPECT_SCRIPT, encoding="utf-8")
        (work / "inspect_script.py").chmod(0o644)
        name = f"navskel-fedora-inspect-{os.getpid()}"
        cmd = [
            "podman", "run", "--rm", "--pull=never", "--network=none", "--name", name,
            "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{rpm_path}:/pkgs/{rpm_path.name}:ro",
            "-v", f"{srpm_path}:/pkgs/{srpm_path.name}:ro",
            "-v", f"{work / 'inspect'}:/inspect",
            "-v", f"{work / 'inspect_script.py'}:/inspect_script.py:ro",
            BUILDER_IMAGE, "python3", "/inspect_script.py",
            f"/pkgs/{rpm_path.name}", f"/pkgs/{srpm_path.name}",
        ]
        try:
            subprocess.run(cmd, check=True, timeout=300, capture_output=True, text=True)
        finally:
            subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)
        data = json.loads((work / "inspect" / "inspection.json").read_text(encoding="utf-8"))

        payload_root = work / "inspect" / "payload"
        srpm_root = work / "inspect" / "srpm"
        h = data["header"]
        assert h["NAME"] == pkg_name and h["VERSION"] == upstream_version and h["ARCH"] == "noarch", h
        assert h["RELEASE"] == "1.fc45", h
        assert h["LICENSE"] == "MIT" and h["URL"] == "https://github.com/kk-2227/navskel", h
        assert h["SOURCERPM"] == expected_srpm, h
        assert h["OPENPGP"] == "" and h["VENDOR"] == "" and h["PACKAGER"] == "", h
        assert h["BUILDHOST"] == BUILD_HOSTNAME, h
        assert data["srpm_header"]["ARCH"] == "noarch" and data["srpm_header"]["RELEASE"] == "1.fc45", data["srpm_header"]

        if data["scripts"].strip() or data["filetriggers"].strip() or data["srpm_scripts"].strip():
            raise RuntimeError("Unexpected RPM scriptlets or file triggers in navskel package")
        for r in data["requires"]:
            if any(bad in r for bad in ("pytest", "openssh-server", "python3-pip", "setuptools", "pyproject")):
                raise RuntimeError(f"Build/test-only dependency leaked into RPM Requires: {r}")

        files = data["payload_files"]
        required = [
            "/usr/bin/navskel",
            "/usr/share/applications/io.github.kk_2227.Navskel.desktop",
            "/usr/share/locale/ru/LC_MESSAGES/navskel.mo",
            "/usr/share/man/man1/navskel.1.gz",
            "/usr/share/licenses/navskel/LICENSE",
        ]
        missing = [p for p in required if p not in files]
        if missing:
            raise RuntimeError(f"Missing required files in RPM payload: {missing}")

        py_init = [p for p in files if re.match(r"^/usr/lib/python3\.\d+/site-packages/navskel/__init__\.py$", p)]
        metas = [p for p in files if re.match(r"^/usr/lib/python3\.\d+/site-packages/navskel-[^/]+\.dist-info/METADATA$", p)]
        if len(py_init) != 1 or len(metas) != 1:
            raise RuntimeError(f"Unexpected site-packages layout: py_init={py_init}, metas={metas}")
        site_prefix = py_init[0][: -len("/navskel/__init__.py")]
        for path in files:
            if path.startswith("/usr/lib/python3") and not path.startswith(site_prefix + "/"):
                raise RuntimeError(f"Unexpected Python path outside expected site-packages: {path}")
            if path.endswith((".db", ".sqlite", ".log", ".part")):
                raise RuntimeError(f"Runtime/test artifact inside RPM payload: {path}")
            p_on_disk = payload_root / path.lstrip("/")
            raw = p_on_disk.read_bytes()
            for needle in FORBIDDEN_PAYLOAD_BYTES:
                if needle in raw:
                    raise RuntimeError(f"Forbidden payload content {needle!r} in {path}")

        py_files = {p for p in files if p.startswith(f"{site_prefix}/navskel/") and p.endswith(".py")}
        pyc_files = {p for p in files if p.startswith(f"{site_prefix}/navskel/") and p.endswith(".pyc")}
        if not pyc_files:
            raise RuntimeError("Expected Fedora precompiled bytecode .pyc files in RPM payload")
        for py in py_files:
            rel_py = Path(py).relative_to(f"{site_prefix}/navskel")
            cache_dir = Path(f"{site_prefix}/navskel") / rel_py.parent / "__pycache__"
            if not any(p.startswith(f"{cache_dir}/") for p in pyc_files):
                raise RuntimeError(f"Missing precompiled bytecode for {py}")

        metadata_text = (payload_root / metas[0].lstrip("/")).read_text(encoding="utf-8")
        if f"Version: {upstream_version}\n" not in metadata_text:
            raise RuntimeError("Python METADATA version mismatch")
        email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
        for label, text in (("METADATA", metadata_text), ("LICENSE", (payload_root / "usr/share/licenses/navskel/LICENSE").read_text(encoding="utf-8"))):
            found = email_re.findall(text)
            if found or "gmail" in text.lower() or "noreply.github.com" in text:
                raise RuntimeError(f"Unexpected email/contact leak in {label}: {found}")
        if "Author-email:" in metadata_text:
            raise RuntimeError("Author-email unexpectedly present in wheel METADATA")
        author_m = re.search(r"^Author: (.+)$", metadata_text, re.M)
        if author_m and author_m.group(1) != "Alexander Stadnikov":
            raise RuntimeError(f"Unexpected Author in METADATA: {author_m.group(1)}")

        icons_dir = ROOT / "data" / "icons" / "hicolor"
        expected_icons = {
            p.relative_to(icons_dir).as_posix(): sha256_file(p)
            for p in sorted(icons_dir.rglob("*")) if p.is_file()
        }
        payload_icon_rel = {
            p[len("/usr/share/icons/hicolor/"):] : info["sha256"]
            for p, info in files.items() if p.startswith("/usr/share/icons/hicolor/")
        }
        if payload_icon_rel != expected_icons:
            raise RuntimeError(f"Installed hicolor icon set differs from source artwork: {sorted(payload_icon_rel)}")
        desktop_sha = sha256_file(ROOT / "data" / "io.github.kk_2227.Navskel.desktop")
        if files["/usr/share/applications/io.github.kk_2227.Navskel.desktop"]["sha256"] != desktop_sha:
            raise RuntimeError("Desktop file in RPM differs byte-for-byte from data/")

        expected_srpm_top = {f"{pkg_name}-{upstream_version}.tar.gz", "navskel.spec", "navskel.1"}
        if set(data["srpm_top_files"]) != expected_srpm_top:
            raise RuntimeError(f"Unexpected SRPM top-level files: {data['srpm_top_files']}")
        srpm_tar = srpm_root / f"{pkg_name}-{upstream_version}.tar.gz"
        tar_members = []
        with tarfile.open(srpm_tar, mode="r:gz") as tf:
            for m in tf.getmembers():
                tar_members.append(m.name)
                if m.isfile():
                    rel_inside = m.name.split("/", 1)[1] if "/" in m.name else ""
                    first = rel_inside.split("/", 1)[0]
                    if first in ("debian", "packaging", "tests", "tools", "reference", ".git", "spikes", "assets") or first.startswith(".testlab"):
                        raise RuntimeError(f"Forbidden directory/file inside SRPM source tarball: {m.name}")
                    if m.name.endswith(("navskel.mo", ".pyc", ".pyo")) or "__pycache__" in m.name or ".testlab.env" in m.name:
                        raise RuntimeError(f"Generated/secret file inside SRPM source tarball: {m.name}")
        manifest_path = rpm_path.parent / "build-inputs-manifest.json"
        manifest_sha_match = None
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_sha_match = sha256_file(srpm_tar) == manifest["source_tar_sha256"]
            if manifest_sha_match is not True:
                raise RuntimeError("Source tarball inside SRPM does not match build-inputs-manifest.json")
        if sha256_file(srpm_root / "navskel.spec") != sha256_file(PACKAGING_DIR / "navskel.spec"):
            raise RuntimeError("Spec inside SRPM differs from packaging/fedora/navskel.spec")
        if sha256_file(srpm_root / "navskel.1") != sha256_file(ROOT / "debian" / "navskel.1"):
            raise RuntimeError("Manpage Source1 inside SRPM differs from debian/navskel.1")

        summary = {
            "package_version": pkg_version,
            "upstream_version": upstream_version,
            "architecture": h["ARCH"],
            "license": h["LICENSE"],
            "url": h["URL"],
            "signed": bool(h["OPENPGP"]),
            "buildtime_epoch": int(h["BUILDTIME"]),
            "buildhost": h["BUILDHOST"],
            "payload_compressor": h["PAYLOADCOMPRESSOR"],
            "requires": data["requires"],
            "provides": data["provides"],
            "maintainer_scripts_present": bool(data["scripts"].strip() or data["srpm_scripts"].strip()),
            "package_file_triggers_present": bool(data["filetriggers"].strip()),
            "srpm_scripts_present": bool(data["srpm_scripts"].strip()),
            "srpm_top_files": data["srpm_top_files"],
            "source_tarball_entry_count": len(tar_members),
            "source_tarball_matches_build_manifest": manifest_sha_match,
            "payload_regular_files_count": len(files),
            "python_py_files_count": len(py_files),
            "python_pyc_files_count": len(pyc_files),
            "site_packages_prefix": site_prefix,
            "hicolor_icons_byte_identical": len(expected_icons),
            "desktop_byte_identical": True,
            "forbidden_content_scan": "pass",
            "email_privacy_scan": "pass",
            "rpm_metadata_info": (rpm_path.parent / "rpm-info.txt").read_text(encoding="utf-8")
                if (rpm_path.parent / "rpm-info.txt").is_file() else "",
            "file_manifest_sha256": sha256_file(rpm_path.parent / "rpm-files-manifest.tsv")
                if (rpm_path.parent / "rpm-files-manifest.tsv").is_file() else None,
        }
        shutil.copy2(work / "inspect" / "inspection.json", out_logs / "rpm-inspection-full.json")
        return summary


def build_test_only_old_rpm(tmp_root: Path, output_root: Path) -> tuple[Path, dict]:
    import build_fedora_rpm as b

    epoch = b.default_epoch()
    src_spec = b.spec_text()
    target_line = "Release:        1%{?dist}"
    if src_spec.count(target_line) != 1:
        raise RuntimeError("Expected exact Release line in Fedora spec for test-only older build")
    old_spec_text = src_spec.replace(target_line, "Release:        0.test%{?dist}", 1)

    spec_dir = tmp_root / "old-src"
    out_dir = tmp_root / "old-out"
    spec_dir.mkdir()
    out_dir.mkdir(mode=0o755)
    (spec_dir / "navskel.spec").write_text(old_spec_text, encoding="utf-8")
    (spec_dir / "navskel.spec").chmod(0o644)
    (tmp_root / "build_old.sh").write_text(OLD_BUILD_SCRIPT, encoding="utf-8")
    (tmp_root / "build_old.sh").chmod(0o755)

    srpm_mount = tmp_root / "srpm-mount"
    srpm_mount.mkdir()
    shutil.copy2(output_root / "navskel-0.2.0-1.fc45.src.rpm", srpm_mount / "navskel-0.2.0-1.fc45.src.rpm")
    (srpm_mount / "navskel-0.2.0-1.fc45.src.rpm").chmod(0o644)

    name = f"navskel-fedora-oldbuild-{os.getpid()}"
    cmd = [
        "podman", "run", "--rm", "--pull=never", "--network=none", "--hostname", BUILD_HOSTNAME,
        "--name", name, "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
        "-e", f"SOURCE_DATE_EPOCH={epoch}",
        "-v", f"{srpm_mount}:/srpm:ro",
        "-v", f"{spec_dir}:/oldsrc:ro",
        "-v", f"{out_dir}:/oldout",
        "-v", f"{tmp_root / 'build_old.sh'}:/build_old.sh:ro",
        BUILDER_IMAGE, "bash", "/build_old.sh",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=900, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        old_log = out_dir / "build-old.log"
        tail = old_log.read_text(errors="replace")[-3000:] if old_log.is_file() else ""
        raise RuntimeError(f"Test-only older RPM build failed:\n{exc.stderr}\n{tail}") from exc
    finally:
        subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)

    produced = list(out_dir.glob("navskel-*.noarch.rpm"))
    if len(produced) != 1:
        raise RuntimeError(f"Expected one test-only old RPM, got {produced}")
    old_rpm = produced[0]
    sha = sha256_file(old_rpm)
    meta = {
        "purpose": "TEST-ONLY lower Release fixture for verified dnf downgrade/upgrade cycle; never published to dist/fedora",
        "filename": old_rpm.name,
        "size_bytes": old_rpm.stat().st_size,
        "sha256": sha,
        "release_change_only": "Release: 1%{?dist} -> Release: 0.test%{?dist} (source tarball taken unmodified from candidate SRPM)",
        "spec_sha256_of_temp_variant": sha256_file(spec_dir / "navskel.spec"),
    }
    return old_rpm, meta


def main() -> int:
    parser = argparse.ArgumentParser(description="Install and smoke-test Navskel RPM in clean Fedora 45 Podman container.")
    parser.add_argument("--rpm", type=Path, default=None, help="Path to binary RPM (default dist/fedora/navskel-0.2.0-1.fc45.noarch.rpm).")
    parser.add_argument("--inspect-only", action="store_true", help="Inspect payload, SRPM and rpmlint without runtime container.")
    args = parser.parse_args()

    ensure_podman()
    ensure_base_image()

    pkg_name, upstream_version, pkg_version = package_versions()
    expected_rpm, expected_srpm = artifact_names(pkg_name, pkg_version)
    rpm = (args.rpm or (ROOT / "dist" / "fedora" / expected_rpm)).resolve()
    output_root = rpm.parent
    srpm = output_root / expected_srpm
    if not rpm.is_file() or not srpm.is_file():
        print(f"RPM or SRPM not found in {output_root}. Run ./tools/build-fedora-rpm.sh first.", file=sys.stderr)
        return 2

    sums_path = output_root / "SHA256SUMS"
    rpm_sha = sha256_file(rpm)
    srpm_sha = sha256_file(srpm)
    if not sums_path.is_file():
        print(f"SHA256SUMS missing in {output_root}", file=sys.stderr)
        return 1
    entries = {parts[1]: parts[0] for line in sums_path.read_text().splitlines()
               if len(parts := line.split("  ", 1)) == 2}
    sha256sums_match = entries.get(rpm.name) == rpm_sha and entries.get(srpm.name) == srpm_sha
    if not sha256sums_match:
        print(f"SHA256SUMS mismatch for {rpm.name} or {srpm.name}", file=sys.stderr)
        return 1
    repro_path = output_root / "reproducibility.json"
    if not args.inspect_only:
        if not repro_path.is_file():
            print(f"reproducibility.json missing in {output_root}", file=sys.stderr)
            return 1
        repro_data = json.loads(repro_path.read_text(encoding="utf-8"))
        repro_artifacts = repro_data.get("artifacts", {})
        repro_bound = (
            repro_data.get("reproducible") is True
            and repro_artifacts.get(rpm.name, {}).get("sha256_run1") == rpm_sha
            and repro_artifacts.get(srpm.name, {}).get("sha256_run1") == srpm_sha
        )
        if not repro_bound:
            print("reproducibility.json is not bound to the tested RPM/SRPM SHA-256", file=sys.stderr)
            return 1

    tmp_base = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="navskel-fedora-test-", dir=tmp_base) as tmp:
        tmp_root = Path(tmp)
        logs = tmp_root / "logs"
        smoke_dst = tmp_root / "smoke"
        pkg_dst = tmp_root / "pkg"
        old_dst = tmp_root / "oldpkg"
        for d in (logs, pkg_dst, old_dst):
            d.mkdir(mode=0o755)
        shutil.copytree(PACKAGING_DIR / "smoke", smoke_dst)
        for p in smoke_dst.rglob("*"):
            os.chmod(p, 0o755 if p.is_dir() or p.name.endswith((".sh", ".py")) else 0o644)
        os.chmod(smoke_dst, 0o755)

        icons_dir = ROOT / "data" / "icons" / "hicolor"
        expected = {
            "version": upstream_version,
            "package_version": pkg_version,
            "app_id": "io.github.kk_2227.Navskel",
            "icons": {
                p.relative_to(icons_dir).as_posix(): sha256_file(p)
                for p in sorted(icons_dir.rglob("*")) if p.is_file()
            },
            "desktop_sha256": sha256_file(ROOT / "data" / "io.github.kk_2227.Navskel.desktop"),
        }
        (smoke_dst / "expected.json").write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n")
        shutil.copy2(rpm, pkg_dst / rpm.name)
        os.chmod(pkg_dst / rpm.name, 0o644)

        try:
            payload_info = inspect_package(rpm, srpm, logs)
            rpmlint_info = check_rpmlint(output_root)
            old_rpm_path, old_meta = (None, None) if args.inspect_only else build_test_only_old_rpm(tmp_root, output_root)
        except (RuntimeError, subprocess.SubprocessError, OSError, AssertionError) as exc:
            print(f"RPM inspection/preparation failed: {exc}", file=sys.stderr)
            return 1

        if args.inspect_only:
            summary = {
                "rpm": rpm.name,
                "size_bytes": rpm.stat().st_size,
                "sha256": rpm_sha,
                "srpm": srpm.name,
                "srpm_size_bytes": srpm.stat().st_size,
                "srpm_sha256": srpm_sha,
                "payload_inspection": payload_info,
                "rpmlint": rpmlint_info,
            }
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0

        shutil.copy2(old_rpm_path, old_dst / old_rpm_path.name)
        os.chmod(old_dst / old_rpm_path.name, 0o644)
        (logs / "test-only-old-rpm.json").write_text(json.dumps(old_meta, indent=2, sort_keys=True) + "\n")

        name = f"navskel-fedora-test-{os.getpid()}"
        cmd = [
            "podman", "run", "--rm", "--pull=never", "--name", name,
            "--network=slirp4netns", "--tmpfs", "/tmp:rw,exec,nosuid,nodev",
            "-e", "TZ=UTC",
            "-v", f"{pkg_dst}:/pkg:ro",
            "-v", f"{old_dst}:/oldpkg:ro",
            "-v", f"{smoke_dst}:/smoke:ro",
            "-v", f"{logs}:/logs",
            BASE_IMAGE, "bash", "/smoke/run_runtime.sh",
        ]
        rc = 0
        timed_out = False
        try:
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=2400)
            rc = completed.returncode
            (logs / "container-stdout.log").write_text(completed.stdout)
            (logs / "container-stderr.log").write_text(completed.stderr)
        except subprocess.TimeoutExpired as exc:
            rc = 124
            timed_out = True
            raw_out = exc.stdout or b""
            raw_err = exc.stderr or b""
            (logs / "container-stdout.log").write_bytes(raw_out if isinstance(raw_out, bytes) else str(raw_out).encode())
            (logs / "container-stderr.log").write_bytes(raw_err if isinstance(raw_err, bytes) else str(raw_err).encode())
        finally:
            subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)

        dest_logs = output_root / "test-logs"
        if dest_logs.exists():
            shutil.rmtree(dest_logs)
        shutil.copytree(logs, dest_logs)

        def load_json(name: str):
            p = logs / name
            if not p.is_file():
                return None
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return "unparseable JSON (see raw log)"

        def read_text(name: str):
            p = logs / name
            return p.read_text(encoding="utf-8").strip() if p.is_file() else None

        diag_json = load_json("missing-packaging-diagnostic.json")
        diag_ok = (
            isinstance(diag_json, dict)
            and diag_json.get("ru_exit_code") == 1
            and diag_json.get("en_exit_code") == 1
            and diag_json.get("ru_stderr") == "Для запуска Navskel установите пакет python3-packaging через apt."
            and diag_json.get("en_stderr") == "Install python3-packaging with apt to start Navskel."
            and diag_json.get("ru_no_traceback") is True
            and diag_json.get("en_no_traceback") is True
        )

        headless_res = load_json("smoke-headless.json")
        gui_res = load_json("smoke-gui.json")
        sftp_res = load_json("sftp-loopback.json")
        recovery_gui_res = load_json("smoke-gui-after-recovery.json")
        def passed_json(obj) -> bool:
            return isinstance(obj, dict) and obj.get("passed") is True

        recovery_ok = read_text("profile-after-recovery.txt") == "PROFILE_PRESERVED=OK" and passed_json(recovery_gui_res)
        reinstall_ok = read_text("profile-after-reinstall.txt") == "PROFILE_PRESERVED=OK"
        dnf_check_rc = int((logs / "dnf-check-final-exit-code.txt").read_text().strip()) if (logs / "dnf-check-final-exit-code.txt").is_file() else None
        sig_lines = (read_text("distro-package-signatures.txt") or "").splitlines()
        sig_ok = len(sig_lines) == 6 and all(" OPENPGP=RSA/" in line and "(none)" not in line for line in sig_lines)
        lifecycle_ok = (
            reinstall_ok
            and read_text("profile-after-downgrade.txt") == "PROFILE_PRESERVED=OK"
            and read_text("profile-after-upgrade.txt") == "PROFILE_PRESERVED=OK"
            and read_text("removal-verification.txt") == "USER_DATA_PRESERVED_AFTER_REMOVE=OK"
            and read_text("reinstall-verification.txt") == "PROFILE_PRESERVED=OK"
            and read_text("dnf-dependency-protection.txt") == "DNF_DEPENDENCY_PROTECTION_REMOVED_NAVSKEL=OK"
        )
        all_passed = (
            rc == 0 and not timed_out and diag_ok and sha256sums_match and recovery_ok
            and passed_json(headless_res) and passed_json(gui_res) and passed_json(sftp_res)
            and lifecycle_ok and dnf_check_rc == 0 and sig_ok
        )

        report = {
            "passed": all_passed,
            "rpm_path": rpm.name,
            "rpm_size_bytes": rpm.stat().st_size,
            "rpm_sha256": rpm_sha,
            "srpm_path": srpm.name,
            "srpm_size_bytes": srpm.stat().st_size,
            "srpm_sha256": srpm_sha,
            "sha256sums_match": sha256sums_match,
            "base_image": BASE_IMAGE,
            "base_index_digest": BASE_INDEX_DIGEST,
            "payload_inspection": payload_info,
            "rpmlint": rpmlint_info,
            "test_only_old_rpm": old_meta,
            "runtime_exit_code": rc,
            "runtime_timed_out": timed_out,
            "key_runtime_packages": (read_text("key-runtime-packages.txt") or "").splitlines(),
            "phase_b_test_only_added_packages": (read_text("phase-b-test-only-added-packages.txt") or "").splitlines(),
            "phase_c_test_only_added_packages": (read_text("phase-c-test-only-added-packages.txt") or "").splitlines(),
            "headless_result": load_json("smoke-headless.json"),
            "gui_result": load_json("smoke-gui.json"),
            "sftp_loopback_result": load_json("sftp-loopback.json"),
            "gui_after_recovery_result": load_json("smoke-gui-after-recovery.json"),
            "lifecycle": {
                "reinstall": read_text("profile-after-reinstall.txt"),
                "downgrade_to_test_only_old": read_text("profile-after-downgrade.txt"),
                "upgrade_back_to_candidate": read_text("profile-after-upgrade.txt"),
                "removal_preservation": read_text("removal-verification.txt"),
                "reinstall_after_removal_preservation": read_text("reinstall-verification.txt"),
                "dnf_dependency_protection": read_text("dnf-dependency-protection.txt"),
            },
            "lifecycle_checks_passed": lifecycle_ok,
            "missing_dependency_diagnostic": {
                "passed": diag_ok,
                "results": diag_json,
                "note": "Shared production message names apt (Debian wording); normal dnf dependency resolution prevents broken install. Fedora recovery command is 'dnf install python3-packaging' with administrator privileges (verified here via container dnf install).",
            },
            "distro_package_openpgp_signatures_verified": sig_ok,
            "recovery_verified": recovery_ok,
            "dnf_check_final_exit_code": dnf_check_rc,
            "validation_levels": {
                "headless_installed_package": "PASS" if passed_json(headless_res) else "FAIL/NOT VERIFIED",
                "isolated_graphical_broadway_and_desktop_menu_launch": "PASS" if passed_json(gui_res) else "FAIL/NOT VERIFIED",
                "sftp_loopback_real_openssh_backend_A": "PASS" if passed_json(sftp_res) else "FAIL/NOT VERIFIED",
                "native_gnome_wayland": "NOT VERIFIED automatically per owner override; manual owner acceptance on Fedora 45 VM required",
                "selinux_enforcing": "NOT VERIFIED in containers; manual owner acceptance on Fedora 45 VM with SELinux enforcing required",
            },
        }
        (output_root / "test-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        write_sums(output_root)

    if not all_passed:
        print(f"Runtime installation/smoke failed (all_passed={all_passed}, rc={rc}, diag_ok={diag_ok}); logs in {output_root / 'test-logs'}", file=sys.stderr)
        if (output_root / "test-logs" / "container-stdout.log").is_file():
            tail = (output_root / "test-logs" / "container-stdout.log").read_text(errors="replace").splitlines()[-30:]
            print("\n".join(tail), file=sys.stderr)
        if (output_root / "test-logs" / "container-stderr.log").is_file():
            tail = (output_root / "test-logs" / "container-stderr.log").read_text(errors="replace").splitlines()[-30:]
            print("\n".join(tail), file=sys.stderr)
        return 1

    print(f"Installed-package validation PASSED for {rpm}")
    print(f"RPM SHA-256: {rpm_sha}")
    print(f"SRPM SHA-256: {srpm_sha}")
    print(f"rpmlint findings: {len(rpmlint_info['findings'])} (classified)")
    print(f"Report: {output_root / 'test-report.json'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        print(f"test-fedora-rpm error: {exc}" + (f"\n{detail}" if detail else ""), file=sys.stderr)
        sys.exit(1)
