Name:           navskel
Version:        0.2.3
Release:        1%{?dist}
Summary:        SSH server catalog and SFTP manager for GTK4
License:        MIT
URL:            https://github.com/kk-2227/navskel
Source0:        https://github.com/kk-2227/navskel/releases/download/v%{version}/navskel-%{version}.tar.gz
Source1:        navskel.1
BuildArch:      noarch

BuildRequires:  pyproject-rpm-macros
BuildRequires:  python3-devel
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
BuildRequires:  python3-packaging
BuildRequires:  gettext
BuildRequires:  desktop-file-utils

Requires:       python3 >= 3.13
Requires:       python3-gobject
Requires:       python3-cairo
Requires:       gtk4
Requires:       graphene
Requires:       pango
Requires:       vte291-gtk4
Requires:       openssh-clients
Requires:       python3-paramiko >= 5.0.0
Requires:       python3-cryptography
Requires:       python3-packaging

%description
Navskel is a desktop SSH/SFTP manager for Linux using GTK4, VTE and OpenSSH
terminals with a Paramiko SFTP panel, SSH tunnels and ProxyJump support.

%prep
%autosetup -n %{name}-%{version} -p1

%generate_buildrequires
%pyproject_buildrequires

%build
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files navskel
install -D -m 0644 data/io.github.kk_2227.Navskel.desktop \
    %{buildroot}%{_datadir}/applications/io.github.kk_2227.Navskel.desktop
install -d -m 0755 %{buildroot}%{_datadir}/icons/hicolor
cp -a data/icons/hicolor/. %{buildroot}%{_datadir}/icons/hicolor/
install -d -m 0755 %{buildroot}%{_datadir}/locale/ru/LC_MESSAGES
msgfmt --check --check-format -o %{buildroot}%{_datadir}/locale/ru/LC_MESSAGES/navskel.mo \
    locale/ru/LC_MESSAGES/ru.po
install -D -m 0644 %{SOURCE1} %{buildroot}%{_mandir}/man1/navskel.1

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/io.github.kk_2227.Navskel.desktop
msgfmt --check --check-format --output-file=/dev/null locale/ru/LC_MESSAGES/ru.po
%pyproject_check_import -t

%files -f %{pyproject_files}
%license LICENSE
%{_bindir}/navskel
%{_mandir}/man1/navskel.1*
%{_datadir}/applications/io.github.kk_2227.Navskel.desktop
%{_datadir}/icons/hicolor/*/apps/io.github.kk_2227.Navskel.png
%{_datadir}/icons/hicolor/symbolic/apps/io.github.kk_2227.Navskel-symbolic.svg
%lang(ru) %{_datadir}/locale/ru/LC_MESSAGES/navskel.mo

%changelog
* Wed Dec 30 2026 Alexander Stadnikov - 0.2.3-1.fc45
- Show the bottom row only for messages.
- Hide or show the server list with Ctrl+Shift+B.
- Add full screen mode on F11.

* Wed Dec 30 2026 Alexander Stadnikov - 0.2.2-1.fc45
- Show the pane state as a coloured dot with details in its tooltip.
- Outline the active pane.
- Move connection details from the line above the terminal to the tab tooltip.

* Wed Dec 30 2026 Alexander Stadnikov - 0.2.1-1.fc45
- Ask for the SSH password once per tab and keep it in memory only.
- Report at once when SFTP cannot use password login.

* Wed Dec 30 2026 Alexander Stadnikov - 0.2.0-1.fc45
- Split a terminal tab into independent SSH panes.
- Search terminal history and switch tabs with the keyboard.
- Keep permissions of a data directory reached through a symbolic link.

* Tue Dec 29 2026 Alexander Stadnikov - 0.1.1-1.fc45
- Use a private OpenSSH configuration for direct terminals.
- Restrict permissions of the database, its backups and directory.
- Keep 10000 lines of terminal history and enable SSH keepalive.

* Tue Dec 29 2026 Alexander Stadnikov - 0.1.0-1.fc45
- Initial Fedora 45 package.
