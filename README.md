# Navskel

[Русский](README.ru.md) · [Downloads](https://github.com/kk-2227/navskel/releases) · [Issues](https://github.com/kk-2227/navskel/issues)

Navskel is a desktop SSH connection manager for Linux. Keep a server list, open terminals in tabs, transfer files over SFTP and run SSH tunnels from one window. Built with GTK 4, VTE, OpenSSH and Paramiko.

> **I built Navskel for my own use. It is provided as is, without warranty or any commitment to support or future updates.**

| SSH terminal | SFTP |
|:---:|:---:|
| [![Terminal in light mode](screenshots/light-terminal.png)](screenshots/light-terminal.png) | [![Files in light mode](screenshots/light-sftp.png)](screenshots/light-sftp.png) |
| [![Terminal in dark mode](screenshots/dark-terminal.png)](screenshots/dark-terminal.png) | [![Files in dark mode](screenshots/dark-sftp.png)](screenshots/dark-sftp.png) |

Click to enlarge. Hosts, terminal output and files are examples.

## Install 0.2.3

Download the package for your distribution and `SHA256SUMS` from [Releases](https://github.com/kk-2227/navskel/releases). The packages are unsigned. From the download directory, run `sha256sum --ignore-missing -c SHA256SUMS` and check for **OK** next to your file.

| System | Installation |
|---|---|
| Debian 13 | `sudo apt install ./navskel_0.2.3-1_all.deb` |
| Fedora 45 | `sudo dnf install ./navskel-0.2.3-1.fc45.noarch.rpm` |
| ALT Linux Regular | Open the ALT RPM in GNOME Software and click **Install** or **Update**, or run `sudo apt-get update && sudo apt-get install ./navskel-0.2.3-alt1.noarch.rpm` |
| Other distributions (x86_64) | `flatpak install --user ./navskel-0.2.3-x86_64.flatpak` |

<details>
<summary>Flatpak · data, folders and updates</summary>

- The GNOME 51 runtime is downloaded from Flathub on first install.
- Data is separate from the native packages, in `~/.var/app/io.github.kk_2227.Navskel/`. Move the catalog with **Import/export**.
- Close a native copy of Navskel before starting the Flatpak, because both use the same application ID.
- The app can access your whole home directory. For other local folders run `flatpak override --user --filesystem=/path io.github.kk_2227.Navskel`.
- SSH settings in the host's `/etc/ssh` do not apply.
- Navskel is not on Flathub yet. Install new versions from the release file.

</details>

Launch **Navskel** from the applications menu or run `navskel` (Flatpak: `flatpak run io.github.kk_2227.Navskel`).

## Connect to a server

1. Choose **+ New connection**. Enter a name, host, port (usually 22) and username.
2. Select password, key file or SSH agent. For a key file, choose the private key on your computer. For the agent, load the key into your agent first.
3. Save and double-click the entry to open a terminal. On first connection, compare the host key fingerprint with a trusted source. If it changes unexpectedly, stop and verify the change.

Navskel asks for a password or key passphrase once per tab. Split panes, SFTP and reconnecting reuse it. It is kept only in memory and removed when you close the tab. Connections through jump hosts ask for each session.

Use **Quick connect** for a one-off session. Group saved hosts in folders, mark favorites and search by name, address or username. A color or environment label helps distinguish production from staging.

### Split a tab

Right-click the terminal and choose **Split right** or **Split down**. Each pane is a separate SSH session to the same server. Click a pane to focus it and drag the divider to resize. SFTP follows the active pane.

The dot in the pane header is yellow while connecting, green while the SSH process runs and red after it exits. Hover over it for details, or over the tab for the address, authentication method and ProxyJump route.

| Split tab, light | Split tab, dark |
|:---:|:---:|
| [![Split terminal in light mode](screenshots/light-split.png)](screenshots/light-split.png) | [![Split terminal in dark mode](screenshots/dark-split.png)](screenshots/dark-split.png) |

### Search and switch tabs

Press **Ctrl+Shift+F** or choose **Find…** from the right-click menu to search the active pane's history. **Enter** goes to the previous match, **Shift+Enter** to the next, **Esc** closes the search.

| Action | Keys |
|---|---|
| Split right / down | Ctrl+Shift+E / Ctrl+Shift+D |
| Previous / next pane | Ctrl+Shift+A / Ctrl+Shift+S |
| Maximize or restore a pane | Ctrl+Shift+X |
| Close a pane | Ctrl+Shift+W |
| Next / previous tab | Ctrl+Tab / Ctrl+Shift+Tab, or Ctrl+PageDown / Ctrl+PageUp |
| Go to a tab by number | Alt+1…9 |
| Show or hide the server list | Ctrl+Shift+B |
| Full screen | F11 |

With several tabs open, the tab keys no longer reach programs running on the server. F11 and Ctrl+Shift+B never do. Both also have buttons in the tab bar.

### Jump hosts

Use a jump host when your computer can reach a gateway but only the gateway can reach the destination. For example, save `gateway.example.org` first. Edit the **destination** server, enable jump hosts, select the gateway and press **+**. Save the route. SSH and SFTP use the saved hops in order, up to eight. Each hop has its own credentials. Leave the switch off for direct connections.

### SSH tunnels

A tunnel lets another application use a service through SSH. Suppose only the gateway can reach PostgreSQL at `db.internal:5432`.

1. Open **SSH tunnels**, select the gateway, create a profile and add a local forwarding rule.
2. Bind to `127.0.0.1` on port `15432`. Set the target to `db.internal`, port `5432`. The gateway resolves that name.
3. Save the rule and profile, start the profile and complete any SSH prompt. Point your database client at `127.0.0.1:15432`. Test the connection in the client. An active listener alone does not confirm that PostgreSQL is reachable.
4. Stop the profile when finished. Keep the loopback binding for local use.

Remote forwarding listens on the SSH server side. Dynamic forwarding provides a local SOCKS proxy for applications that support it.

### Transfer files with SFTP

Open the server tab and select **SFTP**. Click **Connect** if prompted. SFTP uses a separate connection. A direct connection reuses the password entered in the tab, while a route through jump hosts asks again. Navigate the remote directory in the panel. Changing directories in the shell does not change the panel path.

- **Upload** sends a local file to the current remote directory. For a directory, choose **Upload folder** from the context menu.
- **Download** saves the selected remote item to a local destination.
- Follow the transfer queue for progress, cancellation and errors. Existing files are protected and folders are not merged. Choose a different name or destination on a collision. Recursive transfers skip symbolic links and special files.

Use built-in SFTP with servers you manage and trust. A malformed server response can delay cancellation or shutdown. For other servers, consider the system `sftp` client. An unreviewed Paramiko version may disable verified uploads.

## Import and settings

The built-in terminal does not read `~/.ssh/config`. Import the hosts you need, or set the address, user and key in the saved connection.

**Import/export** can read explicit host aliases from `~/.ssh/config`. Review the selected hosts and gateways. Supported fields include `HostName`, `User`, `Port`, `IdentityFile` and `ProxyJump`. Patterns, conditional blocks, includes and commands are not evaluated. Without an explicit identity file the import defaults to password. Key paths require opt-in. Configure ambiguous or missing paths locally.

Use JSON to move the catalog between machines. Review conflicts before replacement. Treat exports as private because they can reveal hosts and paths. Imported tunnels require local approval for autostart and external bindings.

**Settings** controls language, appearance, terminal font and logging. File logging starts disabled. Run `navskel --debug` for one diagnostic session. Default locations follow XDG settings.

- Catalog and preferences — `~/.local/share/navskel/navskel.db`
- Log when enabled — `~/.local/state/navskel/navskel.log`

## Build from source

Run the matching script from the repository root. Debian and Fedora builds use Bash, Python 3 and rootless Podman. For ALT, use an ALT Linux machine with hasher configured for your account.

| Target | Build | Output |
|---|---|---|
| Debian | `./tools/build-deb.sh` | `dist/debian/` |
| Fedora | `./tools/build-fedora-rpm.sh` | `dist/fedora/` |
| ALT | `./tools/build-alt-rpm.sh` | `dist/alt/` |
| Flatpak | `./tools/build-flatpak.sh` | `dist/flatpak/` |

The Flatpak build needs `flatpak-builder` with GNOME Platform and Sdk 51, and packs the committed tree. Automated and regression tests are kept and run in a separate development repository.

## Feedback and license

Use [GitHub Issues](https://github.com/kk-2227/navskel/issues) for bugs and suggestions. Pull requests are welcome. Remove credentials, private keys, personal information and sensitive logs before posting. No email support.

[MIT](LICENSE) · Copyright © 2026 Alexander Stadnikov
