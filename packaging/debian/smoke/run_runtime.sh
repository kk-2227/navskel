#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 LANG=C.UTF-8
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

for pkg in navskel python3-paramiko gir1.2-vte-3.91 gir1.2-gtk-4.0 python3-gi libgtk-4-bin pytest openssh-server; do
    if dpkg -s "$pkg" 2>/dev/null | grep -q '^Status: install ok installed$'; then
        echo "ERROR: $pkg unexpectedly preinstalled in clean runtime image" >&2
        exit 1
    fi
done
dpkg-query -W -f='${Package} ${Version}\n' | sort > /logs/dpkg-before.txt

apt-get update > /logs/apt-update.log 2>&1 || { cat /logs/apt-update.log >&2; exit 1; }
apt-get install -y /pkg/navskel_0.2.1-1_all.deb > /logs/apt-install.log 2>&1 || {
    tail -100 /logs/apt-install.log >&2
    exit 1
}

dpkg-query -W -f='${Package} ${Version} ${Status}\n' | sort > /logs/dpkg-after-install.txt
dpkg-query -L navskel > /logs/navskel-dpkg-L.txt
cp /etc/apt/sources.list.d/debian.sources /logs/runtime-sources.list 2>/dev/null || true

useradd -m -s /bin/bash -u 12345 tester
mkdir -p /tmp/tester-home/.ssh
printf 'synthetic known_hosts marker - not real credentials\n' > /tmp/tester-home/.ssh/known_hosts
chown -R tester:tester /tmp/tester-home
chmod 700 /tmp/tester-home /tmp/tester-home/.ssh
chmod 600 /tmp/tester-home/.ssh/known_hosts
cd /tmp

# Phase A runs before any test-only Broadway/locale/font packages are installed.
if ! runuser -u tester -- env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    /usr/bin/python3 -I -B /smoke/smoke_headless.py /smoke/expected.json \
    > /logs/smoke-headless.json 2> /logs/smoke-headless.stderr.log; then
    cat /logs/smoke-headless.stderr.log >&2
    exit 1
fi

# Phase B test-only infrastructure for isolated Broadway GUI smoke.
apt-get install -y --no-install-recommends libgtk-4-bin locales fonts-dejavu-core dbus-daemon \
    > /logs/apt-phase-b.log 2>&1 || { tail -80 /logs/apt-phase-b.log >&2; exit 1; }
dpkg-query -W -f='${Package} ${Version}\n' | sort > /logs/dpkg-after-phase-b.txt
comm -13 <(awk '{print $1}' /logs/dpkg-after-install.txt) <(awk '{print $1}' /logs/dpkg-after-phase-b.txt) \
    > /logs/phase-b-test-only-added-packages.txt || true
sed -i -E 's/^# *(en_US.UTF-8 UTF-8|ru_RU.UTF-8 UTF-8)/\1/' /etc/locale.gen
locale-gen > /logs/locale-gen.log 2>&1

if ! runuser -u tester -- env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=en_US.UTF-8 LC_ALL=en_US.UTF-8 \
    /usr/bin/python3 -I -B /smoke/smoke_gui.py /smoke/expected.json \
    > /logs/smoke-gui.json 2> /logs/smoke-gui.stderr.log; then
    cat /logs/smoke-gui.stderr.log >&2
    exit 1
fi

mkdir -p /tmp/tester-home/.local/state/navskel
printf 'synthetic user state marker\n' > /tmp/tester-home/.local/state/navskel/user-sentinel.txt
chown -R tester:tester /tmp/tester-home
(cd /tmp/tester-home && find . -type f -exec sha256sum {} + | sort) > /logs/user-files-before-remove.txt
(cd /tmp/tester-home && find . -printf '%P\n' | sort) > /logs/user-tree-before-remove.txt

apt-get remove -y navskel > /logs/apt-remove.log 2>&1 || { tail -60 /logs/apt-remove.log >&2; exit 1; }

if dpkg -s navskel 2>/dev/null | grep -q '^Status: install ok installed$'; then
    echo "ERROR: navskel still installed after apt-get remove" >&2
    exit 1
fi
for path in /usr/bin/navskel \
            /usr/share/applications/io.github.kk_2227.Navskel.desktop \
            /usr/share/locale/ru/LC_MESSAGES/navskel.mo \
            /usr/lib/python3/dist-packages/navskel; do
    if [[ -e "$path" ]]; then
        echo "ERROR: package path still exists after removal: $path" >&2
        exit 1
    fi
done

(cd /tmp/tester-home && find . -type f -exec sha256sum {} + | sort) > /logs/user-files-after-remove.txt
(cd /tmp/tester-home && find . -printf '%P\n' | sort) > /logs/user-tree-after-remove.txt
cmp /logs/user-files-before-remove.txt /logs/user-files-after-remove.txt
cmp /logs/user-tree-before-remove.txt /logs/user-tree-after-remove.txt
echo "USER_DATA_PRESERVED_AFTER_REMOVE=OK" > /logs/removal-verification.txt

apt-get install -y /pkg/navskel_0.2.1-1_all.deb > /logs/apt-reinstall.log 2>&1 || {
    tail -80 /logs/apt-reinstall.log >&2
    exit 1
}
runuser -u tester -- env -i PATH=/usr/bin:/bin HOME=/tmp/tester-home LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    /usr/bin/python3 -I -B -c '
from navskel.settings import load_startup_settings
from navskel.storage import Storage, default_database_path
s = load_startup_settings()
assert s.language == "ru", s.language
assert s.logging_enabled is False and s.logging_level == "WARNING"
with Storage.open(default_database_path()) as db:
    names = [srv.name for srv in db.list_servers()]
assert "SmokeSrv" in names, names
print("REINSTALL_PRESERVED_SETTINGS_AND_DATA=OK")
' > /logs/reinstall-verification.txt 2>&1 || { cat /logs/reinstall-verification.txt >&2; exit 1; }

cat /logs/removal-verification.txt /logs/reinstall-verification.txt
echo "ALL_RUNTIME_STEPS_OK"
