#!/usr/bin/env bash
set -euo pipefail

: "${ROOTFS:?ROOTFS is required}"
: "${LOG_DIR:?LOG_DIR is required}"
: "${STAGE_DIR:?STAGE_DIR is required}"

export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC

[[ -d "$ROOTFS" && -x "$ROOTFS/usr/bin/apt-get" && -x "$ROOTFS/usr/bin/rpm" ]]
mkdir -p "$LOG_DIR"

command -v genbasedir >/dev/null
CH_TMP="$ROOTFS/var/tmp/navskel-rt"
rm -rf "$CH_TMP"
mkdir -p "$CH_TMP/pkgs" "$CH_TMP/smoke"
cp -a "$STAGE_DIR/smoke/." "$CH_TMP/smoke/"
cp -a "$STAGE_DIR"/pkgs/*.rpm "$CH_TMP/pkgs/"
chmod -R a+rX "$CH_TMP"

mkdir -p "$CH_TMP/repo/x86_64/base" "$CH_TMP/repo/x86_64/RPMS.local"
cp -a "$CH_TMP"/pkgs/*.rpm "$CH_TMP/repo/x86_64/RPMS.local/"
genbasedir --topdir="$CH_TMP/repo" --no-oldhashfile --bz2only x86_64 local
grep -hE '^[[:space:]]*rpm ' /etc/apt/sources.list /etc/apt/sources.list.d/*.list 2>/dev/null > "$CH_TMP/sources.list" || true
printf '%s\n' "rpm-dir file:///var/tmp/navskel-rt/repo x86_64 local" >> "$CH_TMP/sources.list"
mkdir -p "$ROOTFS/var/empty/navskel-empty" "$ROOTFS/etc/apt/apt.conf.d"
printf '%s\n' 'Dir::Etc::SourceList "/var/tmp/navskel-rt/sources.list";' \
    'Dir::Etc::SourceParts "/var/empty/navskel-empty";' \
    > "$ROOTFS/etc/apt/apt.conf.d/99-navskel-test-sources.conf"
chmod 0644 "$CH_TMP/sources.list" "$ROOTFS/etc/apt/apt.conf.d/99-navskel-test-sources.conf"
cp "$CH_TMP/sources.list" "$LOG_DIR/effective-chroot-sources.list"

mount --make-rslave /
mount -t proc proc "$ROOTFS/proc"
mount --bind /dev "$ROOTFS/dev"
mkdir -p "$ROOTFS/dev/pts" "$ROOTFS/dev/shm"
mount --bind /dev/pts "$ROOTFS/dev/pts"
mount -t tmpfs -o mode=1777,size=128m tmpfs "$ROOTFS/dev/shm"
touch "$ROOTFS/etc/resolv.conf"
mount --bind /etc/resolv.conf "$ROOTFS/etc/resolv.conf"

in_chroot() {
    chroot "$ROOTFS" /usr/bin/env -i \
        PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
        LC_ALL=C.UTF-8 LANG=C.UTF-8 HOME=/root "$@"
}

apt_chroot() {
    in_chroot apt-get "$@"
}

# Step 0: clean minimal rootfs before any test tooling.
for pkg in navskel python3 python3-module-paramiko python3-module-pygobject3 python3-module-pycairo \
           libgtk4 libgtk4-gir libvte3-gtk4 libvte3-gtk4-gir openssh-clients \
           python3-module-cryptography python3-module-packaging python3-module-pytest openssh-server \
           python3-module-setuptools python3-module-pyproject-installer gcc rpm-build; do
    if in_chroot rpm -q "$pkg" >/dev/null 2>&1; then
        echo "ERROR: $pkg unexpectedly preinstalled in clean rootfs before apt install" >&2
        exit 1
    fi
done

in_chroot rpm -qa | sort > "$LOG_DIR/rpm-before.txt"
sha256sum "$CH_TMP/sources.list" "$ROOTFS/etc/apt/apt.conf.d/99-navskel-test-sources.conf" \
    > "$LOG_DIR/chroot-sources-sha256.txt"

if ! apt_chroot update > "$LOG_DIR/apt-update.log" 2>&1; then
    tail -80 "$LOG_DIR/apt-update.log" >&2
    exit 1
fi
in_chroot apt-cache policy python3 > "$LOG_DIR/chroot-python3-policy-before-install.txt"
if ! grep -E 'Candidate:' "$LOG_DIR/chroot-python3-policy-before-install.txt" | grep -qv '(none)'; then
    echo "ERROR: chroot apt cache has no python3 candidate after apt-get update (Sisyphus lists not fetched)" >&2
    cat "$LOG_DIR/chroot-python3-policy-before-install.txt" >&2
    exit 1
fi
grep -hE '^(Origin|Label|Suite|Date|Codename|Version):' "$ROOTFS"/var/lib/apt/lists/*base_release 2>/dev/null \
    > "$LOG_DIR/chroot-release-fields.txt" || true
(cd "$ROOTFS/var/lib/apt/lists" && sha256sum *pkglist* 2>/dev/null) > "$LOG_DIR/chroot-pkglist-sha256.txt" || true
in_chroot rpm -qa --qf '%{NAME}\n' | sort -u > "$LOG_DIR/names-before.txt"

CAND_EVR="$(rpm -qp --qf '%{VERSION}-%{RELEASE}' "$STAGE_DIR"/pkgs/navskel-0.1.0-alt1.noarch.rpm)"
OLD_EVR="$(rpm -qp --qf '%{VERSION}-%{RELEASE}' "$STAGE_DIR"/pkgs/navskel-0.1.0-alt0.test1.noarch.rpm)"
printf '%s\n' "$CAND_EVR" > "$LOG_DIR/candidate-evr.txt"
printf '%s\n' "$OLD_EVR" > "$LOG_DIR/test-only-old-evr.txt"

# Simulate transaction first and refuse removals or dist-upgrades.
if ! apt_chroot -s install navskel > "$LOG_DIR/apt-sim-install.log" 2>&1; then
    cat "$LOG_DIR/apt-sim-install.log" >&2
    exit 1
fi
if ! grep -q '0 removed' "$LOG_DIR/apt-sim-install.log"; then
    echo "ERROR: simulated apt install has package removals" >&2
    cat "$LOG_DIR/apt-sim-install.log" >&2
    exit 1
fi

apt_chroot install -y navskel > "$LOG_DIR/apt-install.log" 2>&1 || { tail -80 "$LOG_DIR/apt-install.log" >&2; exit 1; }
[[ "$(in_chroot rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$CAND_EVR" ]]
apt_chroot check > "$LOG_DIR/apt-check-after-install.log" 2>&1
in_chroot rpm -V navskel

in_chroot rpm -qa | sort > "$LOG_DIR/rpm-after-install.txt"
in_chroot rpm -qa --qf '%{NAME}\n' | sort -u > "$LOG_DIR/names-after-install.txt"
comm -13 "$LOG_DIR/names-before.txt" "$LOG_DIR/names-after-install.txt" > "$LOG_DIR/phase-a-new-package-names.txt"

in_chroot rpm -ql navskel > "$LOG_DIR/navskel-rpm-l.txt"
in_chroot rpm -q --qf '[%{FILEUSERNAME}:%{FILEGROUPNAME} %{FILEMODES:octal} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\n]' navskel > "$LOG_DIR/navskel-installed-files.tsv"
in_chroot rpm -q python3 python3-module-pygobject3 python3-module-pycairo libgtk4 libgtk4-gir \
    libvte3-gtk4 libvte3-gtk4-gir openssh-clients python3-module-paramiko \
    python3-module-cryptography python3-module-packaging > "$LOG_DIR/key-runtime-packages.txt"

in_chroot apt-cache policy python3-module-paramiko > "$LOG_DIR/apt-policy-paramiko-after-install.txt"
in_chroot /usr/bin/python3 -I -B -c '
import importlib.metadata as md, sys, paramiko, gi
gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")
from gi.repository import Gtk, Vte
import subprocess
owner = subprocess.check_output(["rpm", "-qf", paramiko.__file__], text=True).strip()
pver = md.version("paramiko")
print(f"python={sys.version.split()[0]} exe={sys.executable}")
print(f"paramiko={paramiko.__version__} meta={pver} file={paramiko.__file__} owner={owner}")
print(f"gtk={Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}")
print(f"vte={Vte.get_major_version()}.{Vte.get_minor_version()}.{Vte.get_micro_version()}")
' > "$LOG_DIR/runtime-identity.txt"

for forbidden in python3-module-pytest openssh-server python3-module-setuptools python3-module-pyproject-installer python3-dev gcc rpm-build; do
    if in_chroot rpm -q "$forbidden" >/dev/null 2>&1; then
        echo "ERROR: forbidden build/test package pulled by runtime Requires: $forbidden" >&2
        exit 1
    fi
done

in_chroot /bin/bash -c 'mkdir -p /etc/tcb && chown root:shadow /etc/tcb && chmod 710 /etc/tcb'
in_chroot useradd -m -s /bin/bash -u 12345 tester
in_chroot /bin/bash -c '
mkdir -p /tmp/tester-home/.ssh
printf "synthetic known_hosts marker - not real credentials\n" > /tmp/tester-home/.ssh/known_hosts
chown -R tester:tester /tmp/tester-home
chmod 700 /tmp/tester-home /tmp/tester-home/.ssh
chmod 600 /tmp/tester-home/.ssh/known_hosts
'

run_headless() {
    chroot "$ROOTFS" /usr/bin/bash -c 'cd /tmp && exec /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=C.UTF-8 LC_ALL=C.UTF-8 \
        /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py \
        /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/smoke_headless.py /var/tmp/navskel-rt/smoke/expected.json'
}

if ! run_headless > "$LOG_DIR/smoke-headless.json" 2> "$LOG_DIR/smoke-headless.stderr.log"; then
    cat "$LOG_DIR/smoke-headless.stderr.log" >&2
    exit 1
fi

# Phase B: test-only GUI prerequisites (fonts, D-Bus session, locales if missing).
phase_b_pkgs=(fonts-ttf-dejavu dbus)
if ! in_chroot locale -a | grep -qix 'en_US.utf8\|en_US.UTF-8' || ! in_chroot locale -a | grep -qix 'ru_RU.utf8\|ru_RU.UTF-8'; then
    phase_b_pkgs+=(glibc-locales)
fi
apt_chroot install -y "${phase_b_pkgs[@]}" > "$LOG_DIR/apt-phase-b.log" 2>&1 || {
    tail -60 "$LOG_DIR/apt-phase-b.log" >&2
    exit 1
}
in_chroot rpm -qa --qf '%{NAME}\n' | sort -u > "$LOG_DIR/names-phase-b.txt"
comm -13 "$LOG_DIR/names-after-install.txt" "$LOG_DIR/names-phase-b.txt" > "$LOG_DIR/phase-b-test-only-added-packages.txt"
in_chroot locale -a | sort > "$LOG_DIR/locale-a.txt"
for forbidden in python3-module-pytest openssh-server python3-module-setuptools; do
    if grep -qx "$forbidden" "$LOG_DIR/phase-b-test-only-added-packages.txt"; then
        echo "ERROR: forbidden package appeared in Phase B: $forbidden" >&2
        exit 1
    fi
done

if ! chroot "$ROOTFS" /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 \
    /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/smoke_gui.py /var/tmp/navskel-rt/smoke/expected.json \
    > "$LOG_DIR/smoke-gui.json" 2> "$LOG_DIR/smoke-gui.stderr.log"; then
    cat "$LOG_DIR/smoke-gui.stderr.log" >&2
    exit 1
fi

# Phase C: loopback OpenSSH server strictly inside disposable chroot (test-only).
apt_chroot install -y openssh-server > "$LOG_DIR/apt-phase-c-openssh.log" 2>&1 || {
    tail -60 "$LOG_DIR/apt-phase-c-openssh.log" >&2
    exit 1
}
in_chroot rpm -qa --qf '%{NAME}\n' | sort -u > "$LOG_DIR/names-phase-c.txt"
comm -13 "$LOG_DIR/names-phase-b.txt" "$LOG_DIR/names-phase-c.txt" > "$LOG_DIR/phase-c-test-only-added-packages.txt"
if in_chroot rpm -q python3-module-pytest >/dev/null 2>&1; then
    echo "ERROR: pytest installed during runtime smoke" >&2
    exit 1
fi

if ! chroot "$ROOTFS" /usr/bin/env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/root LC_ALL=C.UTF-8 LANG=C.UTF-8 \
    /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/sftp_loopback.py \
    > "$LOG_DIR/sftp-loopback.json" 2> "$LOG_DIR/sftp-loopback.stderr.log"; then
    cat "$LOG_DIR/sftp-loopback.stderr.log" >&2
    exit 1
fi

# Lifecycle: apt-rpm reinstall, exact-version downgrade, upgrade back to candidate.
apt_chroot install -y --reinstall navskel > "$LOG_DIR/apt-reinstall.log" 2>&1 || { tail -60 "$LOG_DIR/apt-reinstall.log" >&2; exit 1; }

CHECK_PROFILE_CODE='
from navskel.settings import load_startup_settings
from navskel.storage import Storage, default_database_path
s = load_startup_settings()
assert s.language == "ru", s.language
assert s.logging_enabled is False and s.logging_level == "WARNING"
with Storage.open(default_database_path()) as db:
    names = [srv.name for srv in db.list_servers()]
assert "SmokeSrv" in names, names
print("PROFILE_PRESERVED=OK")
'
run_profile_check() {
    chroot "$ROOTFS" /usr/bin/bash -c 'cd /tmp && exec /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LC_ALL=C.UTF-8 LANG=C.UTF-8 \
        /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py /usr/bin/python3 -I -B -c "$1"' _ "$CHECK_PROFILE_CODE"
}

run_profile_check > "$LOG_DIR/profile-after-reinstall.txt"
in_chroot apt-cache policy navskel > "$LOG_DIR/apt-policy-navskel-both-versions.txt"

if ! apt_chroot -s install "navskel=$OLD_EVR" > "$LOG_DIR/apt-sim-downgrade.log" 2>&1; then
    cat "$LOG_DIR/apt-sim-downgrade.log" >&2
    exit 1
fi
grep -q '1 downgraded' "$LOG_DIR/apt-sim-downgrade.log"
grep -q '0 removed' "$LOG_DIR/apt-sim-downgrade.log"
grep -q '0 upgraded' "$LOG_DIR/apt-sim-downgrade.log"
apt_chroot install -y --force-yes "navskel=$OLD_EVR" > "$LOG_DIR/apt-downgrade-old.log" 2>&1 || {
    tail -60 "$LOG_DIR/apt-downgrade-old.log" >&2
    exit 1
}
[[ "$(in_chroot rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$OLD_EVR" ]]
run_profile_check > "$LOG_DIR/profile-after-downgrade.txt"

apt_chroot -s install "navskel=$CAND_EVR" > "$LOG_DIR/apt-sim-upgrade-back.log" 2>&1
grep -q '0 removed' "$LOG_DIR/apt-sim-upgrade-back.log"
apt_chroot install -y "navskel=$CAND_EVR" > "$LOG_DIR/apt-upgrade-candidate.log" 2>&1 || {
    apt_chroot install -y --force-yes "navskel=$CAND_EVR" > "$LOG_DIR/apt-upgrade-candidate.log" 2>&1 || { tail -60 "$LOG_DIR/apt-upgrade-candidate.log" >&2; exit 1; }
}
[[ "$(in_chroot rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$CAND_EVR" ]]
run_profile_check > "$LOG_DIR/profile-after-upgrade.txt"
apt_chroot check > "$LOG_DIR/apt-check-after-upgrade.log" 2>&1
echo "0" > "$LOG_DIR/apt-check-after-upgrade-exit-code.txt"

# Reverse dependency protection fixture (navskel-test-req depends on navskel).
apt_chroot install -y navskel-test-req > "$LOG_DIR/apt-install-req-fixture.log" 2>&1 || { tail -60 "$LOG_DIR/apt-install-req-fixture.log" >&2; exit 1; }
in_chroot rpm -q navskel-test-req navskel >/dev/null
apt_chroot -s remove navskel > "$LOG_DIR/apt-sim-remove-with-dependent.log" 2>&1 || true
grep -q 'navskel-test-req' "$LOG_DIR/apt-sim-remove-with-dependent.log"
echo "REVERSE_DEPENDENCY_PROTECTED_BY_APT_RPM=OK" > "$LOG_DIR/reverse-dependency-protection.txt"
apt_chroot remove -y navskel-test-req > "$LOG_DIR/apt-remove-req-fixture.log" 2>&1
in_chroot rpm -q navskel >/dev/null

(cd "$ROOTFS/tmp/tester-home" && find . -type f -exec sha256sum {} + | sort) > "$LOG_DIR/user-files-before-remove.txt"
(cd "$ROOTFS/tmp/tester-home" && find . -printf '%P\n' | sort) > "$LOG_DIR/user-tree-before-remove.txt"
in_chroot rpm -ql navskel | while IFS= read -r p; do
    if [[ -f "$ROOTFS$p" || -L "$ROOTFS$p" ]]; then printf '%s\n' "$p"; fi
done > "$LOG_DIR/package-files-before-remove.txt"

apt_chroot remove -y navskel > "$LOG_DIR/apt-remove.log" 2>&1 || { tail -60 "$LOG_DIR/apt-remove.log" >&2; exit 1; }
if in_chroot rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: navskel still installed after apt-get remove" >&2
    exit 1
fi
: > "$LOG_DIR/leftover-package-files.txt"
while IFS= read -r path; do
    if [[ -f "$ROOTFS$path" || -L "$ROOTFS$path" ]]; then
        printf '%s\n' "$path" >> "$LOG_DIR/leftover-package-files.txt"
    fi
done < "$LOG_DIR/package-files-before-remove.txt"
if [[ -s "$LOG_DIR/leftover-package-files.txt" ]]; then
    cat "$LOG_DIR/leftover-package-files.txt" >&2
    echo "ERROR: package files still present after removal" >&2
    exit 1
fi
echo "ALL_PACKAGE_FILES_REMOVED=OK count=$(wc -l < "$LOG_DIR/package-files-before-remove.txt")" > "$LOG_DIR/all-files-removed.txt"

(cd "$ROOTFS/tmp/tester-home" && find . -type f -exec sha256sum {} + | sort) > "$LOG_DIR/user-files-after-remove.txt"
(cd "$ROOTFS/tmp/tester-home" && find . -printf '%P\n' | sort) > "$LOG_DIR/user-tree-after-remove.txt"
cmp "$LOG_DIR/user-files-before-remove.txt" "$LOG_DIR/user-files-after-remove.txt"
cmp "$LOG_DIR/user-tree-before-remove.txt" "$LOG_DIR/user-tree-after-remove.txt"
echo "USER_DATA_PRESERVED_AFTER_REMOVE=OK" > "$LOG_DIR/removal-verification.txt"

apt_chroot install -y navskel > "$LOG_DIR/apt-reinstall-after-remove.log" 2>&1 || { tail -60 "$LOG_DIR/apt-reinstall-after-remove.log" >&2; exit 1; }
run_profile_check > "$LOG_DIR/reinstall-verification.txt"

# Phase D: apt-rpm dependency protection for python3-module-packaging and startup diagnostic.
apt_chroot remove -y python3-module-packaging > "$LOG_DIR/apt-remove-packaging.log" 2>&1 || {
    tail -60 "$LOG_DIR/apt-remove-packaging.log" >&2
    exit 1
}
if in_chroot rpm -q python3-module-packaging >/dev/null 2>&1 || in_chroot rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: apt remove python3-module-packaging did not also remove dependent navskel" >&2
    exit 1
fi
echo "APT_DEPENDENCY_PROTECTION_REMOVED_NAVSKEL=OK" > "$LOG_DIR/apt-dependency-protection.txt"
apt_chroot install -y navskel > "$LOG_DIR/apt-restore-after-remove-packaging.log" 2>&1 || { tail -60 "$LOG_DIR/apt-restore-after-remove-packaging.log" >&2; exit 1; }
run_profile_check > "$LOG_DIR/profile-after-restore-packaging.txt"

in_chroot rpm -e --nodeps python3-module-packaging
if in_chroot rpm -q python3-module-packaging >/dev/null 2>&1 || ! in_chroot rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: unexpected rpm state before diagnostic probe" >&2
    exit 1
fi

set +e
chroot "$ROOTFS" /usr/bin/bash -c 'cd /tmp && exec /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home \
    GDK_BACKEND=broadway BROADWAY_DISPLAY=:99 LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py timeout 30 /usr/bin/navskel' \
    > "$LOG_DIR/missing-packaging-stdout.txt" 2> "$LOG_DIR/missing-packaging-stderr.txt"
diag_rc=$?
set -e
printf '%s\n' "$diag_rc" > "$LOG_DIR/missing-packaging-exit-code.txt"
[[ "$diag_rc" == "1" ]]
grep -Fx "Для запуска Navskel установите пакет python3-packaging через apt." "$LOG_DIR/missing-packaging-stderr.txt" >/dev/null

in_chroot useradd -m -s /bin/bash -u 12347 tester_en
set +e
chroot "$ROOTFS" /usr/bin/env -i PATH=/usr/bin:/bin HOME=/home/tester_en AS_USER=tester_en \
    GDK_BACKEND=broadway BROADWAY_DISPLAY=:99 LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py timeout 30 /usr/bin/navskel \
    > "$LOG_DIR/missing-packaging-en-stdout.txt" 2> "$LOG_DIR/missing-packaging-en-stderr.txt"
en_rc=$?
set -e
printf '%s\n' "$en_rc" > "$LOG_DIR/missing-packaging-en-exit-code.txt"
[[ "$en_rc" == "1" ]]
grep -Fx "Install python3-packaging with apt to start Navskel." "$LOG_DIR/missing-packaging-en-stderr.txt" >/dev/null
if grep -q "Traceback" "$LOG_DIR"/missing-packaging-*.txt; then
    echo "ERROR: Traceback in missing packaging diagnostic output" >&2
    exit 1
fi

apt_chroot install -y python3-module-packaging > "$LOG_DIR/apt-recover-python3-packaging.log" 2>&1 || { tail -60 "$LOG_DIR/apt-recover-python3-packaging.log" >&2; exit 1; }
in_chroot rpm -V python3-module-packaging
apt_chroot check > "$LOG_DIR/apt-check-final.log" 2>&1
echo "0" > "$LOG_DIR/apt-check-final-exit-code.txt"
run_profile_check > "$LOG_DIR/profile-after-recovery.txt"

if ! chroot "$ROOTFS" /usr/bin/env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 \
    /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/as_tester.py /usr/bin/python3 -I -B /var/tmp/navskel-rt/smoke/smoke_gui.py /var/tmp/navskel-rt/smoke/expected.json \
    > "$LOG_DIR/smoke-gui-after-recovery.json" 2> "$LOG_DIR/smoke-gui-after-recovery.stderr.log"; then
    cat "$LOG_DIR/smoke-gui-after-recovery.stderr.log" >&2
    exit 1
fi

if in_chroot rpm -q python3-module-pytest >/dev/null 2>&1; then
    echo "ERROR: pytest installed at end of runtime smoke" >&2
    exit 1
fi

python3 - "$ROOTFS" "$LOG_DIR/leftover-chroot-process-count.txt" <<'PYEOF'
import os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1]).resolve()
out_file = Path(sys.argv[2])
def chroot_pids():
    pids = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            r = (entry / "root").resolve()
        except OSError:
            continue
        if r == root or root in r.parents:
            pids.add(int(entry.name))
    return pids
for sig, wait in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 3.0)):
    for pid in chroot_pids():
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and chroot_pids():
        time.sleep(0.1)
left = sorted(chroot_pids())
out_file.write_text(f"{len(left)}\n", encoding="utf-8")
if left:
    raise SystemExit(f"Leftover chroot processes: {left}")
PYEOF

cat "$LOG_DIR/apt-dependency-protection.txt" "$LOG_DIR/removal-verification.txt" "$LOG_DIR/reinstall-verification.txt"
/usr/bin/python3 - "$LOG_DIR" <<'EOF' > "$LOG_DIR/missing-packaging-diagnostic.json"
import sys, json
from pathlib import Path
logs = Path(sys.argv[1])
json.dump({
    "ru_exit_code": int((logs / "missing-packaging-exit-code.txt").read_text().strip()),
    "ru_stderr": (logs / "missing-packaging-stderr.txt").read_text().strip(),
    "en_exit_code": int((logs / "missing-packaging-en-exit-code.txt").read_text().strip()),
    "en_stderr": (logs / "missing-packaging-en-stderr.txt").read_text().strip(),
    "ru_no_traceback": "Traceback" not in (logs / "missing-packaging-stderr.txt").read_text(),
    "en_no_traceback": "Traceback" not in (logs / "missing-packaging-en-stderr.txt").read_text(),
}, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
EOF
echo "ALL_RUNTIME_STEPS_OK" > "$LOG_DIR/all-runtime-steps.txt"
