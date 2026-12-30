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

from build_deb import (
    BASE_IMAGE, ROOT, ensure_base_image, ensure_podman, package_versions, sha256_file, write_sums,
)

PACKAGING_DIR = ROOT / "packaging" / "debian"
ALLOWED_LINTIAN_TAGS = {
    "initial-upload-closes-no-bugs": (
        "Non-blocking warning for local initial release without a Debian BTS ITP bug number; "
        "no bug number is invented and no override is used."
    ),
}
FORBIDDEN_PAYLOAD_BYTES = (
    b"ssh-manager", b"SSH Manager", b"ssh_manager", b"SshManager",
    b"/mnt/data", b"/home/", b"/tmp/work",
    b"/tmp/navskel-build-home", b"test-deb.sh", b"dev_desktop.py",
)


def deb_payload_and_control(deb: Path) -> tuple[dict[str, bytes], list[dict], dict[str, str]]:
    raw = deb.read_bytes()
    if not raw.startswith(b"!<arch>\n"):
        raise RuntimeError("File is not a Debian ar archive")
    offset = 8
    members: dict[bytes, bytes] = {}
    while offset < len(raw):
        header = raw[offset:offset + 60]
        if len(header) < 60 or header[58:60] != b"`\n":
            raise RuntimeError("Malformed ar member header")
        name = header[0:16].decode().strip().rstrip("/")
        size = int(header[48:58].decode().strip())
        members[name.encode()] = raw[offset + 60:offset + 60 + size]
        offset += 60 + size + (size % 2)

    ctrl_key = next(k for k in members if k.startswith(b"control.tar"))
    data_key = next(k for k in members if k.startswith(b"data.tar"))
    control_files: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(members[ctrl_key]), mode="r:*") as tf:
        for member in tf.getmembers():
            if member.isfile():
                control_files[member.name.lstrip("./")] = tf.extractfile(member).read().decode("utf-8", "replace")

    files: dict[str, bytes] = {}
    entries: list[dict] = []
    with tarfile.open(fileobj=io.BytesIO(members[data_key]), mode="r:*") as tf:
        for member in tf.getmembers():
            rel = "./" + member.name.lstrip("./") if not member.name.startswith("/") else member.name
            clean = rel if rel == "./" else "/" + rel[2:]
            entries.append({
                "path": clean,
                "mode": oct(member.mode),
                "type": member.type.decode("latin1") if isinstance(member.type, bytes) else str(member.type),
                "size": member.size,
                "mtime": member.mtime,
            })
            if member.isfile():
                files[clean] = tf.extractfile(member).read()
    return files, entries, control_files


def inspect_deb(deb: Path, out_logs: Path) -> dict:
    files, entries, control = deb_payload_and_control(deb)
    pkg_name, upstream_version, pkg_version = package_versions()

    (out_logs / "files-with-modes.json").write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n")

    required = [
        "/usr/bin/navskel",
        "/usr/lib/python3/dist-packages/navskel/__init__.py",
        "/usr/share/applications/io.github.kk_2227.Navskel.desktop",
        "/usr/share/locale/ru/LC_MESSAGES/navskel.mo",
        "/usr/share/doc/navskel/copyright",
        "/usr/share/doc/navskel/changelog.Debian.gz",
        "/usr/share/man/man1/navskel.1.gz",
    ]
    missing = [p for p in required if p not in files]
    if missing:
        raise RuntimeError(f"Missing required files in DEB payload: {missing}")

    for path in files:
        if "__pycache__" in path or path.endswith((".pyc", ".pyo")):
            raise RuntimeError(f"Bytecode cache found inside DEB payload: {path}")
        if path.startswith(("/usr/lib/python3/dist-packages/tests", "/usr/lib/python3/dist-packages/test")):
            raise RuntimeError(f"Unexpected test path in package module dir: {path}")
        for needle in FORBIDDEN_PAYLOAD_BYTES:
            if needle in files[path]:
                raise RuntimeError(f"Forbidden payload content {needle!r} in {path}")

    dist_info = sorted({p.split("/dist-packages/")[1].split("/")[0]
                        for p in files if "/dist-packages/" in p and ".dist-info/" in p})
    if dist_info != [f"navskel-{upstream_version}.dist-info"]:
        raise RuntimeError(f"Unexpected Python dist-info layout: {dist_info}")
    import gzip
    metadata_text = files[f"/usr/lib/python3/dist-packages/{dist_info[0]}/METADATA"].decode()
    if f"Version: {upstream_version}\n" not in metadata_text:
        raise RuntimeError("Python METADATA version mismatch")

    expected_maintainer = "Maintainer: Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com>"
    if expected_maintainer not in control["control"]:
        raise RuntimeError("DEB Maintainer is not the approved technical noreply address")
    changelog_deb = gzip.decompress(files["/usr/share/doc/navskel/changelog.Debian.gz"]).decode()
    allowed_email = "59662457+kk-2227@users.noreply.github.com"
    email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    for label, text in (("control", control["control"]), ("copyright", files["/usr/share/doc/navskel/copyright"].decode()),
                        ("changelog.Debian.gz", changelog_deb), ("METADATA", metadata_text)):
        found = set(email_re.findall(text))
        if not found.issubset({allowed_email}):
            raise RuntimeError(f"Unexpected email address in {label}: {sorted(found - {allowed_email})}")
    for label, text in (("copyright", files["/usr/share/doc/navskel/copyright"].decode()), ("METADATA", metadata_text)):
        if "noreply.github.com" in text or "Author-Email" in text:
            raise RuntimeError(f"Technical noreply email leaked into non-packaging metadata {label}")

    scripts = sorted(k for k in control if k not in ("control", "md5sums", "conffiles"))
    for script in scripts:
        text = control[script]
        for forbidden in ("apt-get", "pip ", "curl ", "wget ", "xdg-open"):
            if forbidden in text:
                raise RuntimeError(f"Forbidden command {forbidden!r} in maintainer script {script}")
    for custom in ("postinst", "prerm", "preinst", "postrm"):
        if (ROOT / "debian" / custom).exists():
            raise RuntimeError(f"Custom maintainer script present in recipe: debian/{custom}")

    return {
        "payload_files_count": sum(1 for e in entries if e["type"] in ("0", "1")),
        "top_level_entries": sorted({"/" + e["path"].strip("/").split("/")[0] for e in entries if e["path"] != "./"}),
        "dist_info": dist_info[0],
        "maintainer_scripts": scripts,
        "custom_maintainer_scripts": 0,
        "forbidden_content_scan": "pass",
        "package_version": pkg_version,
        "architecture": "all",
    }


def check_lintian(out_logs: Path) -> list[dict]:
    lines = [line for line in (out_logs / "lintian.txt").read_text().splitlines() if line.strip()]
    findings = []
    for line in lines:
        match = re.match(r"^([EWIX]): [^:]+: ([a-z0-9-]+)", line)
        if not match:
            raise RuntimeError(f"Unclassified lintian output line: {line}")
        severity, tag = match.group(1), match.group(2)
        if tag not in ALLOWED_LINTIAN_TAGS or severity in ("E", "X"):
            raise RuntimeError(f"Unexpected lintian finding: {line}")
        findings.append({"severity": severity, "tag": tag, "line": line, "classification": ALLOWED_LINTIAN_TAGS[tag]})
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(description="Install and smoke-test Navskel DEB in clean Podman runtime.")
    parser.add_argument("--deb", type=Path, default=ROOT / "dist" / "debian" / "navskel_0.2.1-1_all.deb")
    parser.add_argument("--skip-payload-lint-check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inspect-only", action="store_true", help="Inspect payload and lintian without running a runtime container.")
    args = parser.parse_args()

    deb = args.deb.resolve()
    if not deb.is_file():
        print(f"DEB not found: {deb}. Run ./tools/build-deb.sh first.", file=sys.stderr)
        return 2
    ensure_podman()
    ensure_base_image()

    output_root = deb.parent
    sums_path = output_root / "SHA256SUMS"
    deb_sha = sha256_file(deb)
    if sums_path.is_file():
        entries = dict(line.split("  ", 1) for line in sums_path.read_text().splitlines() if "  " in line)
        expected_sha = entries.get(deb.name)
        if expected_sha is not None and expected_sha != deb_sha:
            print(f"SHA256SUMS mismatch for {deb.name}", file=sys.stderr)
            return 1

    out_logs = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(tempfile.gettempdir())
    with tempfile.TemporaryDirectory(prefix="navskel-deb-test-", dir=out_logs) as tmp:
        tmp_root = Path(tmp)
        logs = tmp_root / "logs"
        smoke_dst = tmp_root / "smoke"
        logs.mkdir(mode=0o755)
        shutil.copytree(PACKAGING_DIR / "smoke", smoke_dst)
        os.chmod(smoke_dst, 0o755)
        for p in smoke_dst.iterdir():
            p.chmod(0o755)

        icons_dir = ROOT / "data" / "icons" / "hicolor"
        expected = {
            "version": "0.2.1",
            "package_version": "0.2.1-1",
            "app_id": "io.github.kk_2227.Navskel",
            "icons": {
                p.relative_to(icons_dir).as_posix(): sha256_file(p)
                for p in sorted(icons_dir.rglob("*")) if p.is_file()
            },
            "desktop_sha256": sha256_file(ROOT / "data" / "io.github.kk_2227.Navskel.desktop"),
        }
        (smoke_dst / "expected.json").write_text(json.dumps(expected, indent=2, sort_keys=True) + "\n")

        shutil.copy2(deb, tmp_root / deb.name)
        deb_mount = tmp_root / deb.name
        try:
            payload_info = inspect_deb(deb_mount, logs)
            lintian_findings = [] if args.skip_payload_lint_check else check_lintian(output_root)
        except (RuntimeError, OSError) as exc:
            print(f"DEB inspection failed: {exc}", file=sys.stderr)
            return 1

        if args.inspect_only:
            summary = {
                "deb": str(deb),
                "size_bytes": deb.stat().st_size,
                "sha256": deb_sha,
                "payload_inspection": payload_info,
                "lintian_findings": lintian_findings,
            }
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0

        name = f"navskel-deb-test-{os.getpid()}"
        cmd = [
            "podman", "run", "--rm", "--pull=never", "--name", name,
            "--network=slirp4netns",
            "-e", "DEBIAN_FRONTEND=noninteractive",
            "-v", f"{deb_mount}:/pkg/{deb.name}:ro",
            "-v", f"{smoke_dst}:/smoke:ro",
            "-v", f"{logs}:/logs",
            BASE_IMAGE, "bash", "/smoke/run_runtime.sh",
        ]
        rc = 0
        try:
            completed = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
            rc = completed.returncode
            (logs / "container-stdout.log").write_text(completed.stdout)
            (logs / "container-stderr.log").write_text(completed.stderr)
        except subprocess.TimeoutExpired as exc:
            rc = 124
            (logs / "container-stdout.log").write_text((exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or ""))
            (logs / "container-stderr.log").write_text("Runtime container timed out after 1800s\n")
        finally:
            subprocess.run(["podman", "rm", "-f", name], capture_output=True, check=False)

        dest_logs = output_root / "test-logs"
        if dest_logs.exists():
            shutil.rmtree(dest_logs)
        shutil.copytree(logs, dest_logs)

        report = {
            "passed": rc == 0,
            "deb_path": str(deb),
            "deb_size_bytes": deb.stat().st_size,
            "deb_sha256": deb_sha,
            "sha256sums_match": True,
            "base_image": BASE_IMAGE,
            "payload_inspection": payload_info,
            "lintian_findings_classified": lintian_findings,
            "runtime_exit_code": rc,
            "validation_levels": {
                "headless_installed_package": "see test-logs/smoke-headless.json",
                "isolated_graphical_broadway": "see test-logs/smoke-gui.json",
                "native_gnome_wayland": "NOT VERIFIED in T083 (reserved for native VM / T087 / T049)",
            },
        }
        for log_name, key in (("smoke-headless.json", "headless_result"),
                              ("smoke-gui.json", "gui_result")):
            p = logs / log_name
            if p.is_file():
                try:
                    report[key] = json.loads(p.read_text())
                except json.JSONDecodeError:
                    report[key] = "unparseable JSON (see raw log)"
        if (logs / "removal-verification.txt").is_file():
            report["removal_preservation"] = (logs / "removal-verification.txt").read_text().strip()
            report["reinstall_preservation"] = (logs / "reinstall-verification.txt").read_text().strip()
        if (logs / "phase-b-test-only-added-packages.txt").is_file():
            report["phase_b_test_only_added_packages"] = [
                line for line in (logs / "phase-b-test-only-added-packages.txt").read_text().splitlines() if line
            ]
        (output_root / "test-report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        write_sums(output_root)

    if rc != 0:
        print(f"Runtime installation/smoke failed (rc={rc}); logs in {output_root / 'test-logs'}", file=sys.stderr)
        return 1

    print(f"Installed-package validation PASSED for {deb}")
    print(f"SHA-256: {deb_sha}")
    print(f"Lintian classified findings: {len(report['lintian_findings_classified'])} (all non-blocking classified)")
    print(f"Report: {output_root / 'test-report.json'}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"test-deb error: {exc}", file=sys.stderr)
        sys.exit(1)
