%define buildhost navskel-t085.hasher.altlinux.org
%define vendor Alexander Stadnikov
%define _compress_method none

Name:           navskel
Version:        0.2.3
Release:        alt1
Summary:        SSH server catalog and SFTP manager for GTK4
Group:          Networking/Remote access
License:        MIT
URL:            https://github.com/kk-2227/navskel
Source0:        https://github.com/kk-2227/navskel/releases/download/v%{version}/navskel-%{version}.tar.gz
Source1:        navskel.1
BuildArch:      noarch

BuildRequires:  rpm-build-python3
BuildRequires:  %{pyproject_buildrequires}
BuildRequires:  python3-module-setuptools >= 68
BuildRequires:  python3-module-wheel
BuildRequires:  gettext-tools
BuildRequires:  desktop-file-utils

Requires:       python3 >= 3.13
Requires:       python3-module-pygobject3
Requires:       python3-module-pycairo
Requires:       typelib(Gtk) = 4.0
Requires:       typelib(Vte) = 3.91
Requires:       openssh-clients
Requires:       python3-module-paramiko >= 4.0.0
Requires:       python3-module-cryptography
Requires:       python3-module-packaging

%description
Navskel is a desktop SSH/SFTP manager for Linux using GTK4, VTE and OpenSSH
terminals with a Paramiko SFTP panel, SSH tunnels and ProxyJump support.

%prep
%setup -q -n %{name}-%{version}

%build
%pyproject_build

%install
%pyproject_install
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
PYTHONPATH=%{buildroot}%{python3_sitelibdir_noarch} \
    %__python3 -B -c "import navskel, navskel.__main__; assert navskel.__version__ == '%{version}'"

%files
%doc README.md LICENSE
%{_bindir}/navskel
%{python3_sitelibdir_noarch}/navskel/
%{python3_sitelibdir_noarch}/%{pyproject_distinfo navskel}
%{_datadir}/applications/io.github.kk_2227.Navskel.desktop
%{_datadir}/icons/hicolor/*/apps/io.github.kk_2227.Navskel.png
%{_datadir}/icons/hicolor/symbolic/apps/io.github.kk_2227.Navskel-symbolic.svg
%lang(ru) %{_datadir}/locale/ru/LC_MESSAGES/navskel.mo
%{_mandir}/man1/navskel.1*

%changelog
* Wed Dec 30 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.2.3-alt1
- Show the bottom row only for messages.
- Hide or show the server list with Ctrl+Shift+B.
- Add full screen mode on F11.

* Wed Dec 30 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.2.2-alt1
- Show the pane state as a coloured dot with details in its tooltip.
- Outline the active pane.
- Move connection details from the line above the terminal to the tab tooltip.

* Wed Dec 30 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.2.1-alt1
- Ask for the SSH password once per tab and keep it in memory only.
- Report at once when SFTP cannot use password login.

* Wed Dec 30 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.2.0-alt1
- Split a terminal tab into independent SSH panes.
- Search terminal history and switch tabs with the keyboard.
- Keep permissions of a data directory reached through a symbolic link.

* Tue Dec 29 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.1.1-alt1
- Use a private OpenSSH configuration for direct terminals.
- Restrict permissions of the database, its backups and directory.
- Keep 10000 lines of terminal history and enable SSH keepalive.

* Tue Dec 29 2026 Alexander Stadnikov <59662457+kk-2227@users.noreply.github.com> 0.1.0-alt1
- Initial ALT Linux Regular package.
