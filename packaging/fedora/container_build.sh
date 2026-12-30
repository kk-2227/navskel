#!/usr/bin/env bash
set -euo pipefail

: "${SOURCE_DATE_EPOCH:?SOURCE_DATE_EPOCH is required}"
export HOME=/tmp/navskel-build-home
export LC_ALL=C.UTF-8 LANG=C.UTF-8 TZ=UTC
export XDG_CONFIG_HOME="$HOME/.config" XDG_CACHE_HOME="$HOME/.cache"

mkdir -p "$HOME" /tmp/work/SOURCES /output/build-repo-files
cp -a /input/navskel-0.2.1.tar.gz /input/navskel.1 /tmp/work/SOURCES/
cp /input/navskel.spec /tmp/work/navskel.spec
cd /tmp/work

rpmbuild -ba \
    --define "use_source_date_epoch_as_buildtime 1" \
    --define "_topdir /tmp/work/top" \
    --define "_sourcedir /tmp/work/SOURCES" \
    --define "_specdir /tmp/work" \
    --define "_builddir /tmp/work/BUILD" \
    --define "_buildrootdir /tmp/work/BUILDROOT" \
    --define "_rpmdir /tmp/work/RPMS" \
    --define "_srcrpmdir /tmp/work/SRPMS" \
    --define "_tmppath /tmp/work/tmp" \
    /tmp/work/navskel.spec > /output/build.log 2>&1 || {
    tail -80 /output/build.log >&2
    exit 1
}

bin_rpm=(/tmp/work/RPMS/noarch/navskel-*.noarch.rpm)
src_rpm=(/tmp/work/SRPMS/navskel-*.src.rpm)
cp -a "${bin_rpm[0]}" "${src_rpm[0]}" /output/
bin_out="/output/$(basename "${bin_rpm[0]}")"
src_out="/output/$(basename "${src_rpm[0]}")"

lint_rc=0
rpmlint "$bin_out" "$src_out" > /output/rpmlint.txt 2>&1 || lint_rc=$?
printf '%s\n' "$lint_rc" > /output/rpmlint-exit-code

rpm -qip "$bin_out" > /output/rpm-info.txt
rpm -qpR "$bin_out" > /output/rpm-requires.txt
rpm -qp --provides "$bin_out" > /output/rpm-provides.txt
rpm -qpl "$bin_out" > /output/rpm-files.txt
rpm -qp --scripts "$bin_out" > /output/rpm-scripts.txt
rpm -qp --filetriggers "$bin_out" > /output/rpm-file-triggers.txt
rpm -qp --qf '[%{FILEMODES:octal} %{FILEUSERNAME} %{FILEGROUPNAME} %{FILESIZES} %{FILEMTIMES} %{FILEDIGESTS} %{FILENAMES}\n]' "$bin_out" > /output/rpm-files-manifest.tsv
rpm -qpl "$src_out" > /output/rpm-srpm-files.txt

rpm -qa --qf '%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' | sort > /output/build-packages.txt
uname -m > /output/build-arch.txt
/usr/bin/python3 --version > /output/python-abi.txt 2>&1
/usr/bin/python3 -c 'import sys, sysconfig; print("executable=" + sys.executable); print("version=" + sys.version.split()[0]); print("rpm_sitelib=" + sysconfig.get_path("purelib", vars={"platbase": "/usr", "base": "/usr"}))' >> /output/python-abi.txt
shopt -s nullglob
repo_files=(/usr/share/dnf5/repos.d/*.repo /etc/yum.repos.d/*.repo)
if [[ ${#repo_files[@]} -eq 0 ]]; then
    echo "No dnf repo definition files found" >&2
    exit 1
fi
cp "${repo_files[@]}" /output/build-repo-files/
cp /etc/dnf/dnf.conf /output/build-repo-files/dnf.conf
(cd /output/build-repo-files && sha256sum *) > /output/build-repo-files-sha256.txt

rpm -q python3-paramiko gtk4 vte291-gtk4 python3-gobject openssh-clients python3-pytest openssh-server \
    > /output/builder-runtime-packages.txt 2>&1 || true
printf '%s\n' "ALL_CONTAINER_BUILD_STEPS_OK" >> /output/build.log
