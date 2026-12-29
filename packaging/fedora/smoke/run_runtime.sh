#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/root

candidate_rpm=(/pkg/navskel-*.noarch.rpm)
old_rpm=(/oldpkg/navskel-*.noarch.rpm)
[[ -f "${candidate_rpm[0]}" && -f "${old_rpm[0]}" ]]
CAND_EVR="$(rpm -qp --qf '%{VERSION}-%{RELEASE}' "${candidate_rpm[0]}")"
OLD_EVR="$(rpm -qp --qf '%{VERSION}-%{RELEASE}' "${old_rpm[0]}")"
printf '%s\n' "$CAND_EVR" > /logs/candidate-evr.txt
printf '%s\n' "$OLD_EVR" > /logs/test-only-old-evr.txt
command -v timeout >/dev/null

for pkg in python3 navskel python3-paramiko python3-gobject python3-cairo gtk4 graphene vte291-gtk4 \
           openssh-clients python3-cryptography python3-packaging python3-pytest openssh-server; do
    if rpm -q "$pkg" >/dev/null 2>&1; then
        echo "ERROR: $pkg unexpectedly preinstalled in clean Fedora 45 runtime image" >&2
        exit 1
    fi
done
rpm -qa --qf '%{NAME} %{VERSION}-%{RELEASE}.%{ARCH}\n' | sort > /logs/rpm-before.txt
mkdir -p /logs/runtime-repo-files
shopt -s nullglob
repo_files=(/usr/share/dnf5/repos.d/*.repo /etc/yum.repos.d/*.repo)
[[ ${#repo_files[@]} -gt 0 ]]
cp "${repo_files[@]}" /logs/runtime-repo-files/
(cd /logs/runtime-repo-files && sha256sum *) > /logs/runtime-repo-files-sha256.txt
grep -hE '^(gpgcheck|repo_gpgcheck|gpgkey)=' "${repo_files[@]}" | sort -u > /logs/repo-gpg-settings.txt
dnf --version > /logs/dnf-version.txt 2>&1 || true

# Stock Fedora 45 container images filter out non-en_US %lang files and docs (unlike normal Fedora installs).
# Keep originals as evidence and restore standard full-file installation behavior for package verification.
mkdir -p /logs/container-image-policy-original
if [[ -f /etc/rpm/macros.image-language-conf ]]; then
    mv /etc/rpm/macros.image-language-conf /logs/container-image-policy-original/macros.image-language-conf
fi
cp /etc/dnf/dnf.conf /logs/container-image-policy-original/dnf.conf
sed -i -E 's/^tsflags=nodocs$/# tsflags=nodocs disabled for full package verification (normal Fedora default)/' /etc/dnf/dnf.conf
{
    echo "effective _install_langs=$(rpm --eval '%{_install_langs}')"
    cat /etc/dnf/dnf.conf
    cat /etc/rpm/macros.image-language-conf 2>/dev/null || true
} > /logs/effective-rpm-dnf-policy.txt

dnf -y install "${candidate_rpm[0]}" > /logs/dnf-install.log 2>&1 || { tail -100 /logs/dnf-install.log >&2; exit 1; }
dnf repoinfo --all > /logs/dnf-repoinfo-after-install.txt 2>&1 || true

rpm -q navskel > /dev/null
[[ "$(rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$CAND_EVR" ]]
rpm -qa --qf '%{NAME} %{VERSION}-%{RELEASE}.%{ARCH}\n' | sort > /logs/rpm-after-install.txt
rpm -ql navskel > /logs/navskel-rpm-l.txt
rpm -q --qf '[%{FILEUSERNAME}:%{FILEGROUPNAME} %{FILEMODES:octal} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\n]' navskel > /logs/navskel-installed-files.tsv
rpm -q --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' python3 python3-gobject python3-gobject-base python3-cairo \
    gtk4 graphene pango vte291-gtk4 openssh-clients python3-paramiko python3-cryptography python3-packaging \
    > /logs/key-runtime-packages.txt
rpm -q --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH} VENDOR=%{VENDOR} OPENPGP=%{OPENPGP:pgpsig}\n' \
    python3-paramiko python3-gobject gtk4 vte291-gtk4 openssh-clients python3-cryptography \
    > /logs/distro-package-signatures.txt
if grep -qE 'OPENPGP=(\(none\)|[[:space:]]*$)' /logs/distro-package-signatures.txt; then
    echo "ERROR: distro package missing OpenPGP signature metadata in rpmdb" >&2
    exit 1
fi
command -v gtk4-broadwayd > /logs/broadway-path.txt
command -v ssh >> /logs/broadway-path.txt
/usr/bin/python3 --version >> /logs/broadway-path.txt 2>&1
SITE_NAVSKEL="$(/usr/bin/python3 -c 'import sysconfig; print(sysconfig.get_path("purelib", vars={"platbase": "/usr", "base": "/usr"}) + "/navskel")')"
[[ -d "$SITE_NAVSKEL" && "$SITE_NAVSKEL" == /usr/lib/python3*/site-packages/navskel ]]
printf '%s\n' "$SITE_NAVSKEL" > /logs/site-navskel-path.txt

useradd -m -s /bin/bash -u 12345 tester
mkdir -p /tmp/tester-home/.ssh
printf 'synthetic known_hosts marker - not real credentials\n' > /tmp/tester-home/.ssh/known_hosts
chown -R tester:tester /tmp/tester-home
chmod 700 /tmp/tester-home /tmp/tester-home/.ssh
chmod 600 /tmp/tester-home/.ssh/known_hosts
cd /tmp

# Phase A: verify runtime before any test-only packages are added.
if ! env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    /usr/bin/python3 -I -B /smoke/as_tester.py /usr/bin/python3 -I -B /smoke/smoke_headless.py /smoke/expected.json \
    > /logs/smoke-headless.json 2> /logs/smoke-headless.stderr.log; then
    cat /logs/smoke-headless.stderr.log >&2
    exit 1
fi

# Phase B: only locales, fonts and D-Bus session daemon are test-only additions.
# gtk4-broadwayd is already present from runtime gtk4 (unlike Debian libgtk-4-bin).
dnf -y install --setopt=install_weak_deps=False glibc-langpack-en glibc-langpack-ru dejavu-sans-fonts dbus-daemon \
    > /logs/dnf-phase-b.log 2>&1 || { tail -80 /logs/dnf-phase-b.log >&2; exit 1; }
rpm -qa --qf '%{NAME}\n' | sort -u > /tmp/pkg-names-phase-b.txt
awk '{print $1}' /logs/rpm-after-install.txt | sort -u > /tmp/pkg-names-phase-a.txt
comm -13 /tmp/pkg-names-phase-a.txt /tmp/pkg-names-phase-b.txt > /logs/phase-b-test-only-added-packages.txt || true
for forbidden in python3-pytest openssh-server; do
    if grep -qx "$forbidden" /logs/phase-b-test-only-added-packages.txt; then
        echo "ERROR: forbidden test package appeared in Phase B: $forbidden" >&2
        exit 1
    fi
done
locale -a | sort > /logs/locale-a.txt

if ! env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 \
    /usr/bin/python3 -I -B /smoke/as_tester.py /usr/bin/python3 -I -B /smoke/smoke_gui.py /smoke/expected.json \
    > /logs/smoke-gui.json 2> /logs/smoke-gui.stderr.log; then
    cat /logs/smoke-gui.stderr.log >&2
    exit 1
fi

# Phase C: isolated loopback OpenSSH server (test-only, never pulled by runtime Requires).
dnf -y install --setopt=install_weak_deps=False openssh-server > /logs/dnf-phase-c-openssh.log 2>&1 || {
    tail -60 /logs/dnf-phase-c-openssh.log >&2
    exit 1
}
rpm -qa --qf '%{NAME}\n' | sort -u > /tmp/pkg-names-phase-c.txt
comm -13 /tmp/pkg-names-phase-b.txt /tmp/pkg-names-phase-c.txt > /logs/phase-c-test-only-added-packages.txt || true
if rpm -q python3-pytest >/dev/null 2>&1; then
    echo "ERROR: pytest installed during runtime smoke" >&2
    exit 1
fi
if ! env -i PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root \
    LC_ALL=C.UTF-8 LANG=C.UTF-8 /usr/bin/python3 -I -B /smoke/sftp_loopback.py \
    > /logs/sftp-loopback.json 2> /logs/sftp-loopback.stderr.log; then
    cat /logs/sftp-loopback.stderr.log >&2
    exit 1
fi

# Lifecycle: reinstall, downgrade to temporary older test build, upgrade back to candidate.
dnf -y reinstall "${candidate_rpm[0]}" > /logs/dnf-reinstall.log 2>&1 || { tail -60 /logs/dnf-reinstall.log >&2; exit 1; }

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
    env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LC_ALL=C.UTF-8 LANG=C.UTF-8 \
        /usr/bin/python3 -I -B /smoke/as_tester.py /usr/bin/python3 -I -B -c "$CHECK_PROFILE_CODE"
}

run_profile_check > /logs/profile-after-reinstall.txt
dnf -y downgrade "${old_rpm[0]}" > /logs/dnf-downgrade-old.log 2>&1 || { tail -80 /logs/dnf-downgrade-old.log >&2; exit 1; }
[[ "$(rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$OLD_EVR" ]]
run_profile_check > /logs/profile-after-downgrade.txt
dnf -y upgrade "${candidate_rpm[0]}" > /logs/dnf-upgrade-candidate.log 2>&1 || { tail -80 /logs/dnf-upgrade-candidate.log >&2; exit 1; }
[[ "$(rpm -q --qf '%{VERSION}-%{RELEASE}' navskel)" == "$CAND_EVR" ]]
run_profile_check > /logs/profile-after-upgrade.txt
dnf check > /logs/dnf-check-after-upgrade.log 2>&1
echo "0" > /logs/dnf-check-after-upgrade-exit-code.txt

(cd /tmp/tester-home && find . -type f -exec sha256sum {} + | sort) > /logs/user-files-before-remove.txt
(cd /tmp/tester-home && find . -printf '%P\n' | sort) > /logs/user-tree-before-remove.txt
rpm -ql navskel | while IFS= read -r p; do
    if [[ -f "$p" || -L "$p" ]]; then printf '%s\n' "$p"; fi
done > /logs/package-files-before-remove.txt

dnf -y remove navskel > /logs/dnf-remove.log 2>&1 || { tail -60 /logs/dnf-remove.log >&2; exit 1; }
if rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: navskel still installed after dnf remove" >&2
    exit 1
fi
: > /logs/leftover-package-files.txt
while IFS= read -r path; do
    if [[ -e "$path" || -L "$path" ]]; then
        printf '%s\n' "$path" >> /logs/leftover-package-files.txt
    fi
done < /logs/package-files-before-remove.txt
if [[ -s /logs/leftover-package-files.txt ]]; then
    cat /logs/leftover-package-files.txt >&2
    echo "ERROR: package files still present after removal" >&2
    exit 1
fi
echo "ALL_PACKAGE_FILES_REMOVED=OK count=$(wc -l < /logs/package-files-before-remove.txt)" > /logs/all-files-removed.txt

(cd /tmp/tester-home && find . -type f -exec sha256sum {} + | sort) > /logs/user-files-after-remove.txt
(cd /tmp/tester-home && find . -printf '%P\n' | sort) > /logs/user-tree-after-remove.txt
cmp /logs/user-files-before-remove.txt /logs/user-files-after-remove.txt
cmp /logs/user-tree-before-remove.txt /logs/user-tree-after-remove.txt
echo "USER_DATA_PRESERVED_AFTER_REMOVE=OK" > /logs/removal-verification.txt

dnf -y install "${candidate_rpm[0]}" > /logs/dnf-reinstall-after-remove.log 2>&1 || {
    tail -60 /logs/dnf-reinstall-after-remove.log >&2
    exit 1
}
run_profile_check > /logs/reinstall-verification.txt

# Phase D: dnf dependency protection and explicit startup fallback + recovery.
dnf -y remove python3-packaging > /logs/dnf-remove-python3-packaging.log 2>&1 || {
    tail -60 /logs/dnf-remove-python3-packaging.log >&2
    exit 1
}
if rpm -q python3-packaging >/dev/null 2>&1 || rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: dnf remove python3-packaging did not also remove dependent navskel" >&2
    exit 1
fi
echo "DNF_DEPENDENCY_PROTECTION_REMOVED_NAVSKEL=OK" > /logs/dnf-dependency-protection.txt
dnf -y install "${candidate_rpm[0]}" > /logs/dnf-restore-after-remove-packaging.log 2>&1 || {
    tail -60 /logs/dnf-restore-after-remove-packaging.log >&2
    exit 1
}
run_profile_check > /logs/profile-after-restore-packaging.txt

# Deliberate --nodeps removal ONLY inside this disposable container to reach app-level diagnostic.
rpm -e --nodeps python3-packaging
if rpm -q python3-packaging >/dev/null 2>&1 || ! rpm -q navskel >/dev/null 2>&1; then
    echo "ERROR: unexpected rpm state before diagnostic probe" >&2
    exit 1
fi
set +e
env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home GDK_BACKEND=broadway BROADWAY_DISPLAY=:99 \
    LANG=C.UTF-8 LC_ALL=C.UTF-8 /usr/bin/python3 -I -B /smoke/as_tester.py timeout 30 /usr/bin/navskel \
    > /logs/missing-packaging-stdout.txt 2> /logs/missing-packaging-stderr.txt
diag_rc=$?
set -e
printf '%s\n' "$diag_rc" > /logs/missing-packaging-exit-code.txt
[[ "$diag_rc" == "1" ]]
grep -Fx "Для запуска Navskel установите пакет python3-packaging через apt." /logs/missing-packaging-stderr.txt >/dev/null
if grep -q "Traceback" /logs/missing-packaging-stdout.txt /logs/missing-packaging-stderr.txt; then
    echo "ERROR: Traceback in missing packaging diagnostic output" >&2
    exit 1
fi

# Fresh profile without saved language selects English fallback message.
useradd -m -s /bin/bash -u 12347 tester_en
set +e
env -i PATH=/usr/bin:/bin HOME=/home/tester_en AS_USER=tester_en GDK_BACKEND=broadway BROADWAY_DISPLAY=:99 \
    LANG=C.UTF-8 LC_ALL=C.UTF-8 /usr/bin/python3 -I -B /smoke/as_tester.py timeout 30 /usr/bin/navskel \
    > /logs/missing-packaging-en-stdout.txt 2> /logs/missing-packaging-en-stderr.txt
en_rc=$?
set -e
printf '%s\n' "$en_rc" > /logs/missing-packaging-en-exit-code.txt
[[ "$en_rc" == "1" ]]
grep -Fx "Install python3-packaging with apt to start Navskel." /logs/missing-packaging-en-stderr.txt >/dev/null
if grep -q "Traceback" /logs/missing-packaging-en-stdout.txt /logs/missing-packaging-en-stderr.txt; then
    echo "ERROR: Traceback in English missing packaging diagnostic output" >&2
    exit 1
fi

dnf -y install python3-packaging > /logs/dnf-recover-python3-packaging.log 2>&1 || {
    tail -60 /logs/dnf-recover-python3-packaging.log >&2
    exit 1
}
rpm -V python3-packaging
dnf check > /logs/dnf-check-final.log 2>&1
echo "0" > /logs/dnf-check-final-exit-code.txt
run_profile_check > /logs/profile-after-recovery.txt

# Confirm GUI activation again after dependency recovery (fresh temporary XDG inside smoke script).
if ! env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 \
    /usr/bin/python3 -I -B /smoke/as_tester.py /usr/bin/python3 -I -B /smoke/smoke_gui.py /smoke/expected.json \
    > /logs/smoke-gui-after-recovery.json 2> /logs/smoke-gui-after-recovery.stderr.log; then
    cat /logs/smoke-gui-after-recovery.stderr.log >&2
    exit 1
fi
if rpm -q python3-pytest >/dev/null 2>&1; then
    echo "ERROR: pytest installed at end of runtime smoke" >&2
    exit 1
fi

cat /logs/dnf-dependency-protection.txt /logs/removal-verification.txt /logs/reinstall-verification.txt
/usr/bin/python3 - <<'EOF' > /logs/missing-packaging-diagnostic.json
import sys
import json
from pathlib import Path
logs = Path("/logs")
json.dump({
    "ru_exit_code": int((logs / "missing-packaging-exit-code.txt").read_text().strip()),
    "ru_stderr": (logs / "missing-packaging-stderr.txt").read_text().strip(),
    "en_exit_code": int((logs / "missing-packaging-en-exit-code.txt").read_text().strip()),
    "en_stderr": (logs / "missing-packaging-en-stderr.txt").read_text().strip(),
    "ru_no_traceback": "Traceback" not in (logs / "missing-packaging-stderr.txt").read_text(),
    "en_no_traceback": "Traceback" not in (logs / "missing-packaging-en-stderr.txt").read_text(),
}, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
EOF
echo "ALL_RUNTIME_STEPS_OK"
