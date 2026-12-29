#!/usr/bin/env bash
set -euo pipefail

: "${SOURCE_DATE_EPOCH:?SOURCE_DATE_EPOCH is required}"
export HOME=/tmp/navskel-build-home
export LC_ALL=C.UTF-8
export LANG=C.UTF-8

mkdir -p "$HOME" /tmp/work
cp -a /input /tmp/work/navskel-0.1.0
cp /orig/navskel_0.1.0.orig.tar.gz /tmp/work/navskel_0.1.0.orig.tar.gz
cd /tmp/work/navskel-0.1.0
find /tmp/work -exec touch -h -d "@${SOURCE_DATE_EPOCH}" {} +

dpkg-buildpackage -us -uc -g > /output/build.log 2>&1 || {
    tail -80 /output/build.log >&2
    exit 1
}

lintian_rc=0
lintian --color=never /tmp/work/navskel_0.1.0-1_all.changes > /output/lintian.txt 2>&1 || lintian_rc=$?
printf '%s\n' "$lintian_rc" > /output/lintian-exit-code

cp -a /tmp/work/navskel_0.1.0-1_all.deb \
      /tmp/work/navskel_0.1.0-1_all.buildinfo \
      /tmp/work/navskel_0.1.0-1_all.changes \
      /tmp/work/navskel_0.1.0-1.dsc \
      /tmp/work/navskel_0.1.0.orig.tar.gz \
      /tmp/work/navskel_0.1.0-1.debian.tar.xz /output/

dpkg-deb --info /output/navskel_0.1.0-1_all.deb > /output/dpkg-deb-info.txt
dpkg-deb --contents /output/navskel_0.1.0-1_all.deb > /output/dpkg-deb-contents.txt
dpkg-query -W -f='${Package}=${Version}\n' | sort > /output/build-packages.txt
cp /etc/apt/sources.list.d/debian.sources /output/build-sources.list 2>/dev/null \
    || cp /etc/apt/sources.list /output/build-sources.list
