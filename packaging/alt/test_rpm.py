from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading

from build_rpm import (
    PACKAGING_DIR,
    ROOT,
    SISYPHUS_NO_CHECK,
    WORK_MARKER,
    artifact_names,
    cleanup_workdir,
    create_snapshot,
    default_epoch,
    is_tmpfs,
    mountpoints_under,
    package_versions,
    sha256_file,
    write_sums,
)

ALLOWED_RPMLINT_TAGS: dict[str, str] = {}
FORBIDDEN_ALL_BYTES = (
    b"/mnt/data", b"/home/", b".testlab.env", b"TESTLAB_PASSWORD",
)
FORBIDDEN_CODE_BYTES = (
    b"ssh_manager", b"SshManager", b"ssh-manager", b"SSH Manager",
    b"dev_desktop.py", b"test-alt-rpm.sh",
)
PARAMIKO_MIN_LINE = "python3-module-paramiko >= 4.0.0"
LICENSE_DOC = "/usr/share/doc/navskel-0.1.0/LICENSE"
MANPAGE_PLAIN = "/usr/share/man/man1/navskel.1"



def run_capture(args: list[str], *, timeout: int = 300, env: dict[str, str] | None = None) -> str:
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False, env=env)
    if p.returncode != 0:
        raise RuntimeError(f"Command failed ({p.returncode}): {' '.join(args)}\n{p.stdout[-1000:]}\n{p.stderr[-1000:]}")
    return p.stdout


def extract_rpm(rpm_path: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    p1 = subprocess.Popen(["rpm2cpio", str(rpm_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen(
        ["cpio", "-idm", "--quiet", "--no-preserve-owner"],
        cwd=str(dest), stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert p1.stdout is not None
    p1.stdout.close()
    _, err2 = p2.communicate(timeout=120)
    err1 = p1.stderr.read() if p1.stderr else b""
    rc1 = p1.wait(timeout=10)
    if rc1 != 0 or p2.returncode != 0:
        raise RuntimeError(f"rpm2cpio/cpio failed for {rpm_path}: rc={rc1}/{p2.returncode} {err1!r} {err2!r}")


def inspect_package(rpm_path: Path, srpm_path: Path, out_logs: Path) -> dict:
    pkg_name, upstream_version, pkg_version = package_versions()
    expected_rpm, expected_srpm = artifact_names(pkg_name, pkg_version)
    if rpm_path.name != expected_rpm or srpm_path.name != expected_srpm:
        raise RuntimeError(f"Artifact names {rpm_path.name}/{srpm_path.name} differ from expected {expected_rpm}/{expected_srpm}")

    with tempfile.TemporaryDirectory(prefix="navskel-alt-inspect-") as tmp:
        work = Path(tmp)
        payload_dir = work / "payload"
        srpm_dir = work / "srpm"
        extract_rpm(rpm_path, payload_dir)
        extract_rpm(srpm_path, srpm_dir)

        def q(args: list[str]) -> str:
            return run_capture(["rpm", *args], timeout=120).strip()

        header_tags = ["NAME", "VERSION", "RELEASE", "ARCH", "LICENSE", "URL", "SUMMARY",
                       "VENDOR", "PACKAGER", "GROUP", "SOURCERPM", "OPENPGP", "BUILDTIME", "BUILDHOST"]
        header = {}
        for tag in header_tags:
            val = q(["-qp", "--qf", f"%{{{tag}}}", str(rpm_path)])
            header[tag] = "" if val == "(none)" else val

        scripts = run_capture(["rpm", "-qp", "--scripts", str(rpm_path)])
        triggers = run_capture(["rpm", "-qp", "--filetriggers", str(rpm_path)])
        srpm_scripts = run_capture(["rpm", "-qp", "--scripts", str(srpm_path)])
        requires = run_capture(["rpm", "-qpR", str(rpm_path)]).splitlines()
        provides = run_capture(["rpm", "-qp", "--provides", str(rpm_path)]).splitlines()
        file_list = run_capture(["rpm", "-qpl", str(rpm_path)]).splitlines()
        srpm_file_list = run_capture(["rpm", "-qpl", str(srpm_path)]).splitlines()
        srpm_arch = q(["-qp", "--qf", "%{ARCH}", str(srpm_path)])
        srpm_rel = q(["-qp", "--qf", "%{RELEASE}", str(srpm_path)])

        payload_files = {}
        for p in sorted(payload_dir.rglob("*")):
            rel = "/" + p.relative_to(payload_dir).as_posix()
            if p.is_file() or p.is_symlink():
                payload_files[rel] = {
                    "size": p.stat().st_size,
                    "sha256": sha256_file(p) if p.is_file() else None,
                    "mode": oct(stat.S_IMODE(p.lstat().st_mode)),
                }

    assert header["NAME"] == pkg_name and header["VERSION"] == upstream_version and header["ARCH"] == "noarch", header
    assert header["RELEASE"] == "alt1", header
    assert header["LICENSE"] == "MIT" and header["URL"] == "https://github.com/kk-2227/navskel", header
    assert header["SOURCERPM"] == expected_srpm, header
    assert header["OPENPGP"] == "", "Local RPM must not carry an unexpected OpenPGP signature"
    assert header["PACKAGER"] == "Alexander Stadnikov" and header["VENDOR"] == "Alexander Stadnikov", header
    assert re.fullmatch(r"[A-Za-z0-9-]+\.hasher\.altlinux\.org", header["BUILDHOST"]), header["BUILDHOST"]
    assert srpm_arch == "noarch" and srpm_rel == "alt1"
    assert not scripts.strip() and not triggers.strip() and not srpm_scripts.strip(), "Unexpected RPM scripts/triggers"

    for r in requires:
        if any(bad in r for bad in ("pytest", "openssh-server", "python3-pip", "setuptools", "pyproject", "python3-dev", "gcc")):
            raise RuntimeError(f"Build/test-only dependency leaked into RPM Requires: {r}")

    for needed in (
        "python3 >= 3.13", "python3-module-pygobject3", "python3-module-pycairo",
        "typelib(Gtk) = 4.0", "typelib(Vte) = 3.91", "openssh-clients",
        PARAMIKO_MIN_LINE, "python3-module-cryptography", "python3-module-packaging",
    ):
        if needed not in requires:
            raise RuntimeError(f"Missing expected runtime Requires {needed!r}: {requires}")
    paramiko_reqs = [r for r in requires if r.startswith("python3-module-paramiko")]
    if paramiko_reqs != [PARAMIKO_MIN_LINE] or "<" in PARAMIKO_MIN_LINE or "==" in PARAMIKO_MIN_LINE:
        raise RuntimeError(f"Paramiko Requires policy violated: {paramiko_reqs}")

    required_paths = [
        "/usr/bin/navskel", "/usr/share/applications/io.github.kk_2227.Navskel.desktop",
        "/usr/share/locale/ru/LC_MESSAGES/navskel.mo", MANPAGE_PLAIN, LICENSE_DOC,
        "/usr/share/doc/navskel-0.1.0/README.md",
    ]
    missing = [p for p in required_paths if p not in payload_files]
    if missing:
        raise RuntimeError(f"Missing required files in RPM payload: {missing}")

    py_inits = [p for p in payload_files if re.match(r"^/usr/lib/python3(\.\d+)?/site-packages/navskel/__init__\.py$", p)]
    metas = [p for p in payload_files if re.match(r"^/usr/lib/python3(\.\d+)?/site-packages/navskel-[^/]+\.dist-info/METADATA$", p)]
    if len(py_inits) != 1 or len(metas) != 1:
        raise RuntimeError(f"Unexpected site-packages layout: py_init={py_inits}, metas={metas}")
    site_prefix = py_inits[0][: -len("/navskel/__init__.py")]

    for path in payload_files:
        if path.startswith("/usr/lib64/") or path.startswith("/lib64/"):
            raise RuntimeError(f"lib64 path in noarch package: {path}")
        if path.startswith("/usr/lib/python3") and not path.startswith(site_prefix + "/"):
            raise RuntimeError(f"Unexpected Python path outside expected site-packages: {path}")
        if path.endswith((".db", ".sqlite", ".log", ".part", ".mo.orig")):
            raise RuntimeError(f"Runtime/test artifact inside RPM payload: {path}")
        info = payload_files[path]
        if path in ("/usr/bin/navskel",):
            assert info["mode"] == "0o755", (path, info["mode"])
        elif path.endswith((".py", ".mo", ".desktop", ".png", ".svg", ".1")) or path.endswith("/LICENSE") or path.endswith("/METADATA"):
            assert info["mode"] == "0o644", (path, info["mode"])

    # Content scan reads extracted payload again (extract within single temp scope below).
    with tempfile.TemporaryDirectory(prefix="navskel-alt-scan-") as tmp:
        ex = Path(tmp)
        extract_rpm(rpm_path, ex)
        for path in payload_files:
            disk_p = ex / path.lstrip("/")
            if disk_p.is_file():
                raw = disk_p.read_bytes()
                for needle in FORBIDDEN_ALL_BYTES:
                    if needle in raw:
                        raise RuntimeError(f"Forbidden payload content {needle!r} in {path}")
                if path.startswith(f"{site_prefix}/navskel/") or path == "/usr/bin/navskel":
                    for needle in FORBIDDEN_CODE_BYTES:
                        if needle in raw:
                            raise RuntimeError(f"Legacy identity token {needle!r} in installed code {path}")

    py_files = {p for p in payload_files if p.startswith(f"{site_prefix}/navskel/") and p.endswith(".py")}
    pyc_files = {p for p in payload_files if p.startswith(f"{site_prefix}/navskel/") and p.endswith(".pyc")}
    if not py_files or len(pyc_files) < len(py_files):
        raise RuntimeError(f"Expected precompiled Python bytecode: py={len(py_files)} pyc={len(pyc_files)}")
    for py in py_files:
        rel_py = Path(py).relative_to(f"{site_prefix}/navskel")
        rel_dir = "" if str(rel_py.parent) == "." else rel_py.parent.as_posix() + "/"
        cache_prefix = f"{site_prefix}/navskel/{rel_dir}__pycache__/{rel_py.stem}."
        if not any(p.startswith(cache_prefix) and p.endswith(".pyc") for p in pyc_files):
            raise RuntimeError(f"Missing precompiled bytecode for {py}")

    icons_dir = ROOT / "data" / "icons" / "hicolor"
    expected_icons = {p.relative_to(icons_dir).as_posix(): sha256_file(p) for p in sorted(icons_dir.rglob("*")) if p.is_file()}
    payload_icon_rel = {p[len("/usr/share/icons/hicolor/"):] : info["sha256"]
                        for p, info in payload_files.items() if p.startswith("/usr/share/icons/hicolor/")}
    if payload_icon_rel != expected_icons:
        raise RuntimeError("hicolor icon set differs from source artwork")
    desktop_sha = sha256_file(ROOT / "data" / "io.github.kk_2227.Navskel.desktop")
    if payload_files["/usr/share/applications/io.github.kk_2227.Navskel.desktop"]["sha256"] != desktop_sha:
        raise RuntimeError("Desktop file in RPM differs byte-for-byte from data/")

    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    with tempfile.TemporaryDirectory(prefix="navskel-alt-meta-") as tmp:
        ex = Path(tmp)
        extract_rpm(rpm_path, ex)
        metadata_text = (ex / metas[0].lstrip("/")).read_text(encoding="utf-8")
        license_text = (ex / LICENSE_DOC.lstrip("/")).read_text(encoding="utf-8")
    if f"Version: {upstream_version}\n" not in metadata_text or "Author-email:" in metadata_text:
        raise RuntimeError("Python METADATA version/author policy mismatch")
    for label, text in (("METADATA", metadata_text), ("LICENSE", license_text)):
        if email_re.findall(text) or "gmail" in text.lower():
            raise RuntimeError(f"Unexpected email in {label}: {email_re.findall(text)}")

    expected_srpm_top = {f"{pkg_name}-{upstream_version}.tar.gz", "navskel.spec", "navskel.1"}
    if set(p for p in srpm_file_list) != expected_srpm_top:
        raise RuntimeError(f"Unexpected SRPM file list: {srpm_file_list}")

    with tempfile.TemporaryDirectory(prefix="navskel-alt-srpm-") as tmp:
        ex = Path(tmp)
        extract_rpm(srpm_path, ex)
        srpm_tar = ex / f"{pkg_name}-{upstream_version}.tar.gz"
        tar_members = []
        with tarfile.open(srpm_tar, mode="r:gz") as tf:
            for m in tf.getmembers():
                if m.isfile():
                    tar_members.append(m.name)
                    rel_inside = m.name.split("/", 1)[1] if "/" in m.name else ""
                    first = rel_inside.split("/", 1)[0]
                    if first in ("debian", "packaging", "tests", "tools", "reference", ".git", "spikes", "assets") or first.startswith(".testlab"):
                        raise RuntimeError(f"Forbidden path inside SRPM source tarball: {m.name}")
                    if m.name.endswith(("navskel.mo", ".pyc", ".pyo")) or "__pycache__" in m.name or ".testlab" in m.name:
                        raise RuntimeError(f"Generated/secret file inside SRPM source tarball: {m.name}")
        manifest_path = rpm_path.parent / "build-inputs-manifest.json"
        manifest_sha_match = None
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest_sha_match = sha256_file(srpm_tar) == manifest["source_tar_sha256"]
            if manifest_sha_match is not True:
                raise RuntimeError("Source tarball inside SRPM does not match build-inputs-manifest.json")
        if sha256_file(ex / "navskel.spec") != sha256_file(PACKAGING_DIR / "navskel.spec"):
            raise RuntimeError("Spec inside SRPM differs from packaging/alt/navskel.spec")
        if sha256_file(ex / "navskel.1") != sha256_file(ROOT / "debian" / "navskel.1"):
            raise RuntimeError("Manpage Source1 inside SRPM differs from shared manpage")

    summary = {
        "package_version": pkg_version,
        "upstream_version": upstream_version,
        "architecture": header["ARCH"],
        "release": header["RELEASE"],
        "license": header["LICENSE"],
        "url": header["URL"],
        "packager": header["PACKAGER"],
        "vendor": header["VENDOR"],
        "buildhost": header["BUILDHOST"],
        "buildtime_epoch": int(header["BUILDTIME"]),
        "signed": bool(header["OPENPGP"]),
        "requires": requires,
        "provides_count": len(provides),
        "maintainer_scripts_present": False,
        "package_file_triggers_present": False,
        "srpm_top_files": sorted(expected_srpm_top),
        "source_tarball_file_count": len(tar_members),
        "source_tarball_matches_build_manifest": manifest_sha_match,
        "payload_entries_total": len(payload_files),
        "python_py_files_count": len(py_files),
        "python_pyc_files_count": len(pyc_files),
        "site_packages_prefix": site_prefix,
        "hicolor_icons_byte_identical": len(expected_icons),
        "desktop_byte_identical": True,
        "forbidden_content_scan": "pass",
        "email_privacy_scan": "pass",
        "license_path": LICENSE_DOC,
        "manpage_path": MANPAGE_PLAIN,
        "file_manifest_sha256": sha256_file(rpm_path.parent / "rpm-files-manifest.tsv")
            if (rpm_path.parent / "rpm-files-manifest.tsv").is_file() else None,
    }
    (out_logs / "rpm-inspection-summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


def check_rpmlint(rpm_path: Path, srpm_path: Path, out_logs: Path) -> dict:
    p = subprocess.run(["rpmlint", str(rpm_path), str(srpm_path)], capture_output=True, text=True, timeout=180, check=False)
    raw = p.stdout + "\n--- stderr ---\n" + p.stderr
    (out_logs / "rpmlint.txt").write_text(raw, encoding="utf-8")
    (out_logs / "rpmlint-exit-code.txt").write_text(f"{p.returncode}\n", encoding="utf-8")
    findings = []
    env_notices = []
    for line in (p.stdout + "\n" + p.stderr).splitlines():
        if line.startswith("(none):") and "unable to init enchant" in line:
            env_notices.append(line.strip())
            continue
        m = re.match(r"^[^:]+:\s+(E|W|I|X):\s+(.*)$", line)
        if m:
            findings.append({"level": m.group(1), "line": line})
    unclassified = [
        f for f in findings
        if f["level"] in ("E", "X") or not any(f["line"].endswith(" " + tag) or f": {tag} " in f["line"] for tag in ALLOWED_RPMLINT_TAGS)
    ]
    if p.returncode != 0 or unclassified:
        raise RuntimeError(f"rpmlint failed classification (exit={p.returncode}): {unclassified or raw}")
    return {"exit_code": p.returncode, "findings": findings, "tool_environment_notices": env_notices}


def check_sisyphus(rpm_path: Path, srpm_path: Path, out_logs: Path) -> dict:
    p_ok = subprocess.run(["sisyphus_check", "--files", f"--no-check={SISYPHUS_NO_CHECK}", str(rpm_path), str(srpm_path)],
                          capture_output=True, text=True, timeout=120, check=False)
    (out_logs / "sisyphus-check-native-pass.log").write_text(
        f"exit_code={p_ok.returncode}\n{p_ok.stdout}{p_ok.stderr}", encoding="utf-8")
    if p_ok.returncode != 0:
        raise RuntimeError(f"sisyphus_check failed native checks: {p_ok.stdout}{p_ok.stderr}")

    raw = subprocess.run(["sisyphus_check", "--files", "--no-check=gpg", str(rpm_path), str(srpm_path)],
                         capture_output=True, text=True, timeout=120, check=False)
    (out_logs / "sisyphus-check-without-domain-skip.log").write_text(
        f"exit_code={raw.returncode}\n{raw.stdout}{raw.stderr}", encoding="utf-8")
    domain_lines = []
    expected_lines = []
    for path in (rpm_path, srpm_path):
        expected_lines.extend([
            f"{path}: wrong packager in CHANGELOGNAME: Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.1.0-alt1",
            "sisyphus_check: check-changelog ERROR: changelog format violation",
            f"{path}: wrong PACKAGER: Alexander Stadnikov",
            "sisyphus_check: check-packager ERROR: packager name violation",
        ])
    domain_lines = [l for l in raw.stdout.splitlines() if l.strip()]
    domain_lines.extend(l for l in raw.stderr.splitlines() if l.strip())
    domain_exact_match = (raw.returncode == 1 and sorted(domain_lines) == sorted(expected_lines))
    if not domain_exact_match:
        raise RuntimeError(f"Unexpected sisyphus_check findings beyond known @altlinux.org domain rule:\n{raw.stdout}\n{raw.stderr}")
    return {
        "native_checks_exit_code": p_ok.returncode,
        "external_packager_domain_run_exit_code": raw.returncode,
        "only_expected_altlinux_org_domain_findings": True,
        "expected_domain_finding_lines": domain_lines,
        "explanation": (
            "sisyphus_check packager and changelog checks hardcode the ALT Team @altlinux.org domain; "
            "per owner policy the external author is Alexander Stadnikov (approved GitHub noreply only in RPM <email> changelog field) "
            "and no ALT Team identity is fabricated. All other sisyphus_check checks pass with exit code 0."
        ),
    }


def build_test_fixtures(tmp_root: Path, work_root: Path) -> tuple[Path, Path]:
    import build_rpm as b

    epoch = default_epoch()
    fixture_root = Path(tempfile.mkdtemp(prefix="navskel-fixtures-", dir=str(work_root)))
    old_rpm: Path | None = None
    try:
        old_root = fixture_root / "old-fixture"
        old_root.mkdir()
        snap_dir = old_root / "snapshot"
        in_dir = old_root / "input"
        b.create_snapshot(snap_dir, in_dir, epoch, "navskel", "0.1.0")
        old_spec_text = b.spec_text().replace("Release:        alt1", "Release:        alt0.test1", 1)
        if "Release:        alt0.test1" not in old_spec_text:
            raise RuntimeError("Spec Release line anchor not found for test-only old fixture")
        (in_dir / "navskel.spec").write_text(old_spec_text, encoding="utf-8")
        os.utime(in_dir / "navskel.spec", (epoch, epoch))

        srpm_dir = old_root / "srpm-out"
        srpm_path = b.build_srpm(in_dir, srpm_dir, epoch)
        srpm_stage = old_root / "srpm-stage"
        srpm_stage.mkdir()
        staged_srpm = srpm_stage / srpm_path.name
        shutil.copy2(srpm_path, staged_srpm)

        old_out = old_root / "hsh-out"
        wd = old_root / "hsh-work"
        try:
            b.run_hasher_build(staged_srpm, wd, old_out, "navskel", "0.1.0-alt0.test1")
        finally:
            if wd.exists():
                b.cleanup_workdir(wd)

        built_old = old_out / "navskel-0.1.0-alt0.test1.noarch.rpm"
        if not built_old.is_file():
            raise RuntimeError(f"Expected built old fixture RPM missing: {built_old}")

        req_dir = tmp_root / "req-fixture"
        (req_dir / "top").mkdir(parents=True)
        req_spec = req_dir / "navskel-test-req.spec"
        req_spec.write_text(
            "%define _compress_method none\n"
            "Name: navskel-test-req\nVersion: 0.1\nRelease: alt1\n"
            "Summary: Test-only reverse dependency fixture\nGroup: Other\nLicense: MIT\n"
            "Requires: navskel\nBuildArch: noarch\n"
            "%description\nTest-only fixture requiring navskel.\n"
            "%install\nmkdir -p %{buildroot}%{_datadir}/doc/navskel-test-req\n"
            "echo marker > %{buildroot}%{_datadir}/doc/navskel-test-req/marker.txt\n"
            "%files\n%{_datadir}/doc/navskel-test-req/marker.txt\n",
            encoding="utf-8",
        )
        run_capture([
            "rpmbuild", "-bb", "--nodeps", "--define", "packager Alexander Stadnikov",
            "--define", f"_topdir {req_dir / 'top'}", str(req_spec),
        ], timeout=120)
        req_rpms = list((req_dir / "top" / "RPMS" / "noarch").glob("navskel-test-req-*.noarch.rpm"))
        if len(req_rpms) != 1:
            raise RuntimeError(f"Expected one navskel-test-req RPM, got {req_rpms}")

        req_out = tmp_root / "fixture-results"
        req_out.mkdir(exist_ok=True)
        old_copy = req_out / built_old.name
        req_copy = req_out / req_rpms[0].name
        shutil.copy2(built_old, old_copy)
        shutil.copy2(req_rpms[0], req_copy)
        old_rpm = (old_copy, req_copy)
        return old_rpm
    finally:
        shutil.rmtree(fixture_root, ignore_errors=True)


class SudoSession:
    def __init__(self) -> None:
        self.use_askpass = bool(os.environ.get("SUDO_ASKPASS"))
        self.prefix = ["sudo", "-A"] if self.use_askpass else ["sudo", "-n"]
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        p = subprocess.run([*self.prefix, "-v"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60, check=False)
        if p.returncode != 0:
            raise RuntimeError(
                "sudo authentication for clean chroot install tests failed. "
                "Run 'sudo -v' in the same terminal first or set SUDO_ASKPASS for sudo -A; "
                "use --inspect-only to run checks without sudo. "
                + p.stderr.strip()[:300]
            )
        self._thread = threading.Thread(target=self._keepalive, daemon=True)
        self._thread.start()

    def _keepalive(self) -> None:
        while not self._stop.wait(60):
            subprocess.run([*self.prefix, "-v"], stdin=subprocess.DEVNULL, capture_output=True, timeout=20, check=False)

    def run(self, args: list[str], *, env: dict[str, str] | None = None, timeout: int = 3000) -> subprocess.CompletedProcess:
        env_args = [f"{k}={v}" for k, v in (env or {}).items()]
        cmd = [*self.prefix, "env", *env_args, *args]
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Navskel ALT RPM via inspection and clean hasher-chroot apt-rpm installation.")
    parser.add_argument("--rpm", type=Path, default=None, help="Binary RPM path (default dist/alt/navskel-0.1.0-alt1.noarch.rpm).")
    parser.add_argument("--output-dir", type=Path, default=None, help="Report output directory (default: directory containing RPM).")
    parser.add_argument("--work-root", type=Path, default=Path.home() / "hasher",
                        help="Parent dir on ext4/non-tmpfs for fresh hasher test workdirs (default ~/hasher).")
    parser.add_argument("--inspect-only", action="store_true", help="Payload/SRPM, rpmlint and sisyphus_check checks only (no sudo/chroot).")
    args = parser.parse_args()

    for tool in ("rpm", "rpmbuild", "rpm2cpio", "cpio", "rpmlint", "sisyphus_check", "hsh", "genbasedir"):
        if args.inspect_only and tool in ("hsh", "genbasedir"):
            continue
        if shutil.which(tool) is None:
            raise SystemExit(f"Required tool missing on PATH: {tool}")

    pkg_name, upstream_version, pkg_version = package_versions()
    expected_rpm, expected_srpm = artifact_names(pkg_name, pkg_version)
    rpm = (args.rpm or (ROOT / "dist" / "alt" / expected_rpm)).resolve()
    output_root = (args.output_dir.resolve() if args.output_dir else rpm.parent)
    srpm = output_root / expected_srpm
    if not rpm.is_file() or not srpm.is_file():
        print(f"RPM or SRPM not found in {output_root}. Run ./tools/build-alt-rpm.sh first.", file=sys.stderr)
        return 2

    rpm_sha = sha256_file(rpm)
    srpm_sha = sha256_file(srpm)
    sha256sums_match = False
    sums_path = rpm.parent / "SHA256SUMS"
    if sums_path.is_file():
        entries = {parts[1]: parts[0] for line in sums_path.read_text().splitlines()
                   if len(parts := line.split("  ", 1)) == 2}
        sha256sums_match = entries.get(rpm.name) == rpm_sha and entries.get(srpm.name) == srpm_sha
    if not args.inspect_only and not sha256sums_match:
        print("SHA256SUMS in rpm directory does not match the tested RPM/SRPM", file=sys.stderr)
        return 1

    if not args.inspect_only:
        repro_path = rpm.parent / "reproducibility.json"
        if not repro_path.is_file() or json.loads(repro_path.read_text(encoding="utf-8")).get("reproducible") is not True:
            print("reproducibility.json missing or not passing next to RPM; build with --reproducibility-check", file=sys.stderr)
            return 1
        repro_data = json.loads(repro_path.read_text(encoding="utf-8"))
        if repro_data["artifacts"].get(rpm.name, {}).get("sha256_run1") != rpm_sha:
            print("reproducibility.json run1 RPM hash does not match tested RPM", file=sys.stderr)
            return 1

    work_root = args.work_root.resolve()
    if not args.inspect_only and is_tmpfs(work_root):
        print(f"Work root {work_root} is on tmpfs; pass --work-root on ext4 (e.g. ~/hasher or ~/navskel-t085-build/work).", file=sys.stderr)
        return 2
    work_root.mkdir(parents=True, exist_ok=True)
    output_root.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="navskel-alt-test-") as tmp:
        tmp_root = Path(tmp)
        inspect_logs = tmp_root / "inspect-logs"
        inspect_logs.mkdir()
        payload_info = inspect_package(rpm, srpm, inspect_logs)
        rpmlint_info = check_rpmlint(rpm, srpm, inspect_logs)
        sisy_info = check_sisyphus(rpm, srpm, inspect_logs)

        if args.inspect_only:
            dest_logs = output_root / "inspect-logs"
            if dest_logs.exists():
                shutil.rmtree(dest_logs)
            shutil.copytree(inspect_logs, dest_logs)
            summary = {
                "mode": "inspect-only",
                "passed": True,
                "rpm": rpm.name, "rpm_sha256": rpm_sha,
                "srpm": srpm.name, "srpm_sha256": srpm_sha,
                "payload_inspection": payload_info,
                "rpmlint": rpmlint_info,
                "sisyphus_check": sisy_info,
            }
            (output_root / "inspect-report.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            write_sums(output_root)
            print(f"Inspect-only validation PASSED for {rpm} (0 unclassified rpmlint/sisyphus defects)")
            return 0

        stage_dir = tmp_root / "stage"
        (stage_dir / "pkgs").mkdir(parents=True)
        smoke_dst = stage_dir / "smoke"
        shutil.copytree(PACKAGING_DIR / "smoke", smoke_dst)
        for p in smoke_dst.rglob("*"):
            p.chmod(0o755 if p.is_dir() or p.suffix == ".py" or p.suffix == ".sh" else 0o644)

        icons_dir = ROOT / "data" / "icons" / "hicolor"
        expected = {
            "version": upstream_version, "package_version": pkg_version,
            "app_id": "io.github.kk_2227.Navskel",
            "icons": {p.relative_to(icons_dir).as_posix(): sha256_file(p) for p in sorted(icons_dir.rglob("*")) if p.is_file()},
            "desktop_sha256": sha256_file(ROOT / "data" / "io.github.kk_2227.Navskel.desktop"),
        }
        (smoke_dst / "expected.json").write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        shutil.copy2(rpm, stage_dir / "pkgs" / rpm.name)
        print("Building test-only old RPM fixture and reverse-dependency fixture via hasher/rpmb...", flush=True)
        old_rpm_path, req_rpm_path = build_test_fixtures(tmp_root, work_root)
        shutil.copy2(old_rpm_path, stage_dir / "pkgs" / old_rpm_path.name)
        shutil.copy2(req_rpm_path, stage_dir / "pkgs" / req_rpm_path.name)
        for p in (stage_dir / "pkgs").glob("*.rpm"):
            p.chmod(0o644)

        logs = tmp_root / "logs"
        logs.mkdir(mode=0o755)
        os.chmod(logs, 0o777)
        for p in (inspect_logs).glob("*"):
            shutil.copy2(p, logs / p.name)

        wd = Path(tempfile.mkdtemp(prefix="navskel-rt-init-", dir=str(work_root)))
        init_log = logs / "initroot.log"
        rc = 0
        cleaned_ok = False
        workdir_removed = False
        with SudoSession() as s:
            try:
                with init_log.open("w", encoding="utf-8") as f:
                    p_init = subprocess.run([
                        "hsh", "--initroot-only", f"--workdir={wd}",
                        "--pkg-init-list=basesystem apt shadow-utils", "--pkg-build-list= ",
                    ], stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, timeout=1200, check=False)
                if p_init.returncode != 0:
                    raise RuntimeError(f"hsh --initroot-only failed rc={p_init.returncode}: {init_log.read_text()[-1500:]}")
                (wd / WORK_MARKER).write_text("navskel runtime test workdir\n", encoding="utf-8")

                script_path = PACKAGING_DIR / "smoke" / "run_runtime.sh"
                senv = {"ROOTFS": str(wd / "chroot"), "LOG_DIR": str(logs), "STAGE_DIR": str(stage_dir)}
                proc = s.run(
                    [shutil.which("unshare") or "unshare", "--mount", "--propagation", "private",
                     "bash", str(script_path)],
                    env=senv, timeout=3600,
                )
                rc = proc.returncode
                (logs / "runtime-stdout.log").write_text(proc.stdout, encoding="utf-8")
                (logs / "runtime-stderr.log").write_text(proc.stderr, encoding="utf-8")
            finally:
                mounts_left = mountpoints_under(wd)
                if mounts_left:
                    raise RuntimeError(f"Mounts remain under runtime workdir after namespace exit: {mounts_left}")
                p_rm = s.run(["rm", "-rf", "--", str(wd)], timeout=300)
                cleaned_ok = p_rm.returncode == 0
                workdir_removed = not wd.exists()
                if not cleaned_ok or not workdir_removed:
                    print(f"WARNING: runtime workdir cleanup incomplete: {wd} (stderr={p_rm.stderr})", file=sys.stderr)

        dest_logs = output_root / "test-logs"
        if dest_logs.exists():
            shutil.rmtree(dest_logs)
        shutil.copytree(logs, dest_logs)
        replacements = {str(work_root): "<test-work-root>", str(Path.home()): "<HOME>"}
        for lp in dest_logs.rglob("*"):
            if lp.is_file() and lp.suffix in (".log", ".txt", ".tsv", ".list"):
                text = lp.read_text(encoding="utf-8", errors="replace")
                for src_p, dst_p in sorted(replacements.items(), key=lambda kv: -len(kv[0])):
                    if src_p:
                        text = text.replace(src_p, dst_p)
                lp.write_text(text, encoding="utf-8")

        def load_json(name: str):
            p = dest_logs / name
            if not p.is_file():
                return None
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None

        def read_text(name: str):
            p = dest_logs / name
            return p.read_text(encoding="utf-8").strip() if p.is_file() else None

        diag_json = load_json("missing-packaging-diagnostic.json")
        diag_ok = (
            isinstance(diag_json, dict)
            and diag_json.get("ru_exit_code") == 1 and diag_json.get("en_exit_code") == 1
            and diag_json.get("ru_stderr") == "Для запуска Navskel установите пакет python3-packaging через apt."
            and diag_json.get("en_stderr") == "Install python3-packaging with apt to start Navskel."
            and diag_json.get("ru_no_traceback") is True and diag_json.get("en_no_traceback") is True
        )

        def passed_json(obj) -> bool:
            return isinstance(obj, dict) and obj.get("passed") is True

        lifecycle_ok = (
            read_text("profile-after-reinstall.txt") == "PROFILE_PRESERVED=OK"
            and read_text("profile-after-downgrade.txt") == "PROFILE_PRESERVED=OK"
            and read_text("profile-after-upgrade.txt") == "PROFILE_PRESERVED=OK"
            and read_text("removal-verification.txt") == "USER_DATA_PRESERVED_AFTER_REMOVE=OK"
            and read_text("reinstall-verification.txt") == "PROFILE_PRESERVED=OK"
            and read_text("apt-dependency-protection.txt") == "APT_DEPENDENCY_PROTECTION_REMOVED_NAVSKEL=OK"
            and read_text("reverse-dependency-protection.txt") == "REVERSE_DEPENDENCY_PROTECTED_BY_APT_RPM=OK"
            and read_text("apt-check-final-exit-code.txt") == "0"
            and read_text("apt-check-after-upgrade-exit-code.txt") == "0"
        )
        all_passed = (
            rc == 0 and cleaned_ok and workdir_removed and diag_ok and sha256sums_match and lifecycle_ok
            and read_text("all-runtime-steps.txt") == "ALL_RUNTIME_STEPS_OK"
            and read_text("leftover-chroot-process-count.txt") == "0"
            and read_text("profile-after-recovery.txt") == "PROFILE_PRESERVED=OK"
            and passed_json(load_json("smoke-headless.json"))
            and passed_json(load_json("smoke-gui.json"))
            and passed_json(load_json("sftp-loopback.json"))
            and passed_json(load_json("smoke-gui-after-recovery.json"))
        )

        report = {
            "passed": all_passed,
            "method": "Native ALT clean minimal hasher-initialized chroot (basesystem apt shadow-utils; initially without python3) + real apt-rpm via apt-get from local rpm-dir + Sisyphus repo, executed in isolated private mount namespace.",
            "rpm_path": rpm.name, "rpm_size_bytes": rpm.stat().st_size, "rpm_sha256": rpm_sha,
            "srpm_path": srpm.name, "srpm_size_bytes": srpm.stat().st_size, "srpm_sha256": srpm_sha,
            "sha256sums_match": sha256sums_match,
            "payload_inspection": payload_info,
            "rpmlint": rpmlint_info,
            "sisyphus_check": sisy_info,
            "runtime_exit_code": rc,
            "runtime_workdir_cleaned": cleaned_ok and workdir_removed,
            "key_runtime_packages": (read_text("key-runtime-packages.txt") or "").splitlines(),
            "phase_a_new_package_count": len((read_text("phase-a-new-package-names.txt") or "").splitlines()),
            "phase_b_test_only_added_packages": (read_text("phase-b-test-only-added-packages.txt") or "").splitlines(),
            "phase_c_test_only_added_packages": (read_text("phase-c-test-only-added-packages.txt") or "").splitlines(),
            "runtime_identity": read_text("runtime-identity.txt"),
            "apt_policy_paramiko_after_install": read_text("apt-policy-paramiko-after-install.txt"),
            "headless_result": load_json("smoke-headless.json"),
            "gui_result": load_json("smoke-gui.json"),
            "sftp_loopback_result": load_json("sftp-loopback.json"),
            "gui_after_recovery_result": load_json("smoke-gui-after-recovery.json"),
            "lifecycle": {
                "reinstall": read_text("profile-after-reinstall.txt"),
                "downgrade_to_test_only_old": read_text("profile-after-downgrade.txt"),
                "upgrade_back_to_candidate": read_text("profile-after-upgrade.txt"),
                "reverse_dependency_simulation": read_text("reverse-dependency-protection.txt"),
                "removal_preservation": read_text("removal-verification.txt"),
                "reinstall_after_removal_preservation": read_text("reinstall-verification.txt"),
                "apt_dependency_protection": read_text("apt-dependency-protection.txt"),
            },
            "lifecycle_checks_passed": lifecycle_ok,
            "missing_dependency_diagnostic": {
                "passed": diag_ok,
                "results": diag_json,
                "note": "Shared production startup hint names python3-packaging with apt (unchanged across DEB/RPM). ALT package name is python3-module-packaging; recovery verified with apt-get install python3-module-packaging / apt-get install navskel.",
            },
            "coverage_status": {
                "clean_apt_rpm_install_without_python_preinstalled": "PASS" if read_text("apt-check-after-install.log") is not None and read_text("runtime-identity.txt") else "FAIL",
                "headless_installed_package": "PASS" if passed_json(load_json("smoke-headless.json")) else "FAIL",
                "isolated_graphical_broadway_and_desktop_menu_launch": "PASS" if passed_json(load_json("smoke-gui.json")) else "FAIL",
                "sftp_loopback_real_openssh_backend_A": "PASS" if passed_json(load_json("sftp-loopback.json")) else "FAIL",
                "native_gnome_wayland_interactive_owner_acceptance": "left for owner manual check (short checklist in task record and README)",
            },
        }
        (output_root / "test-report.json").write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
        write_sums(output_root)

        if not all_passed:
            print(f"Runtime installation/smoke failed (rc={rc}, lifecycle_ok={lifecycle_ok}, diag_ok={diag_ok}); logs in {dest_logs}", file=sys.stderr)
            for name in ("runtime-stderr.log", "smoke-headless.stderr.log", "smoke-gui.stderr.log", "sftp-loopback.stderr.log"):
                p = dest_logs / name
                if p.is_file() and p.stat().st_size:
                    print(f"--- {name} tail ---\n" + p.read_text(errors="replace")[-2500:], file=sys.stderr)
            return 1

        print(f"Clean chroot apt-rpm installation and smoke PASSED for {rpm}")
        print(f"RPM SHA-256: {rpm_sha}\nSRPM SHA-256: {srpm_sha}")
        print(f"Report: {output_root / 'test-report.json'}")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"test-alt-rpm error: {exc}", file=sys.stderr)
        sys.exit(1)
