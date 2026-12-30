import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time

PASS_CODE = r"""
import json
import os
from pathlib import Path
import runpy
import sys
import sysconfig

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk
import paramiko

mode = sys.argv[1]
expected = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))

import navskel
from navskel import i18n
from navskel.logging_setup import default_state_directory
from navskel.storage import Storage, default_database_path
from navskel.ui.about import collect_system_information

site_navskel = Path(sysconfig.get_path("purelib", vars={"platbase": "/usr", "base": "/usr"})) / "navskel"
assert Path(navskel.__file__).resolve().is_relative_to(site_navskel)
sys.argv = ["navskel"]
result = {"mode": mode}
ticks = [0]


def check():
    app = Gio.Application.get_default()
    layout = getattr(app, "_main_layout", None)
    ticks[0] += 1
    if ticks[0] > 800:
        sys.stderr.write("Main window did not become ready\n")
        sys.stderr.flush()
        os._exit(2)
    if layout is None or layout.catalog_stack.get_visible_child_name() == "loading":
        return GLib.SOURCE_CONTINUE
    try:
        display = Gdk.Display.get_default()
        assert display is not None and type(display).__name__ == "GdkBroadwayDisplay"
        assert app.get_application_id() == expected["app_id"]
        assert GLib.get_application_name() == "Navskel"
        theme = Gtk.IconTheme.get_for_display(display)
        assert theme.has_icon(expected["app_id"])
        paintable = theme.lookup_icon(expected["app_id"], None, 64, 1, Gtk.TextDirection.LTR, 0)
        icon_file = paintable.get_file()
        assert icon_file is not None and icon_file.get_path().startswith("/usr/share/icons/hicolor/"), icon_file
        result["icon_resolved_path"] = icon_file.get_path()

        s = app._logging_runtime.settings
        assert app._ui_settings.logging_enabled is False and app._logging_runtime.handler is None

        if mode == "first":
            assert layout.catalog_stack.get_visible_child_name() == "empty"
            assert app._catalog_entries == ()
            assert app._ui_settings.language == "en"
            assert s.enabled is False and s.level == "INFO"
            assert i18n.current_language() == "en" and i18n._("New connection") == "New connection"

            layout.btn_help.emit("clicked")
            about = next((w for w in app.get_windows() if isinstance(w, Gtk.AboutDialog)), None)
            assert about is not None, "About dialog did not open"
            assert about.get_property("program-name") == "Navskel"
            assert about.get_property("version") == "0.2.1"
            assert "Alexander Stadnikov" in about.get_property("authors")
            assert about.get_property("copyright") == "Copyright © 2026 Alexander Stadnikov"
            assert about.get_property("website") == "https://github.com/kk-2227/navskel"
            assert about.get_property("license-type") == Gtk.License.MIT_X11
            assert about.get_property("logo-icon-name") == expected["app_id"]
            about.destroy()
            result["about"] = {
                "version": "0.2.1",
                "author": "Alexander Stadnikov",
                "copyright": "Copyright © 2026 Alexander Stadnikov",
                "website": "https://github.com/kk-2227/navskel",
                "license_type": "MIT_X11",
                "logo_icon_name": expected["app_id"],
            }
            info_en = collect_system_information(display, "ALT Linux Regular", paramiko.__version__)
            assert info_en.clipboard_text().startswith("Navskel 0.2.1\n")
            assert "OS:" in info_en.clipboard_text() and "Architecture:" in info_en.clipboard_text()
        else:
            assert app._ui_settings.language == "ru"
            assert app._ui_settings.ui_scale == 130
            assert app._ui_settings.theme == "dark"
            assert s.level == "WARNING" and s.enabled is False
            assert i18n.current_language() == "ru"
            assert i18n._("New connection") == "Новое подключение"
            assert i18n._("Settings") == "Настройки"
            with Storage.open(default_database_path()) as db:
                names = [srv.name for srv in db.list_servers()]
            assert "SmokeSrv" in names, names
            assert len(app._catalog_entries) > 0
            info_ru = collect_system_information(display, "ALT Linux Regular", paramiko.__version__)
            labels = [label for label, _ in info_ru.rows()]
            assert "ОС" in labels and "Архитектура" in labels, labels
            assert info_ru.clipboard_text().startswith("Navskel 0.2.1\n")
            assert "ОС: " in info_ru.clipboard_text() and "Архитектура: " in info_ru.clipboard_text()
            result["system_info_labels"] = labels
            result["catalog_servers_in_db"] = names

        layout.window.close()
        result["window_close_requested"] = True
        return GLib.SOURCE_REMOVE
    except BaseException as exc:
        import traceback
        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)


GLib.timeout_add(25, check)
try:
    runpy.run_module("navskel", run_name="__main__", alter_sys=True)
except SystemExit as exc:
    assert exc.code == 0, exc.code
else:
    raise AssertionError("Entry point did not exit via SystemExit")

log_file = default_state_directory() / "navskel.log"
result["log_file_created"] = log_file.exists()
result["exit_code"] = 0
print("PASS_JSON:" + json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
"""

SEED_CODE = r"""
from navskel.models import AuthMethod, Server
from navskel.settings import UiSettings, save_ui_settings
from navskel.storage import Storage, default_database_path

with Storage.open(default_database_path()) as db:
    save_ui_settings(db, UiSettings(language="ru", theme="dark", ui_scale=130,
                                    logging_enabled=False, logging_level="WARNING"))
    with db.transaction():
        db.add_server(Server(name="SmokeSrv", host="127.0.0.1", username="smoke",
                            auth_method=AuthMethod.PASSWORD))
print("SEEDED_OK", default_database_path())
"""

BROADWAY_PROBE = r"""
import gi
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk
Gtk.init()
d = Gdk.Display.get_default()
assert d is not None and type(d).__name__ == "GdkBroadwayDisplay"
print("BROADWAY_OK")
"""

MENU_LAUNCH_HELPER = r"""
import json
import os
from pathlib import Path
import signal
import sys
import time
import gi
gi.require_version("Gio", "2.0")
gi.require_version("GioUnix", "2.0")
from gi.repository import GioUnix

desktop = sys.argv[1]
log_path = Path(os.environ["XDG_STATE_HOME"]) / "navskel" / "navskel.log"
info = GioUnix.DesktopAppInfo.new_from_filename(desktop)
assert info is not None and info.should_show()
launched = info.launch(None, None)
assert launched, "DesktopAppInfo.launch returned False"

deadline = time.monotonic() + 30
activated = False
while time.monotonic() < deadline:
    if log_path.is_file() and "Application activation finished" in log_path.read_text(errors="replace"):
        activated = True
        break
    time.sleep(0.2)
if not activated:
    tail = log_path.read_text(errors="replace")[-1500:] if log_path.is_file() else "NO_LOG_FILE " + str(log_path)
    raise AssertionError("Desktop-launched process did not finish activation on Broadway:\n" + tail)

pids = []
for proc in Path("/proc").iterdir():
    if not proc.name.isdigit() or int(proc.name) == os.getpid():
        continue
    try:
        cmd = (proc / "cmdline").read_bytes().split(b"\0")
    except OSError:
        continue
    if any(part == b"/usr/bin/navskel" for part in cmd):
        pids.append(int(proc.name))
assert pids, "Launched navskel process not found in /proc"

for pid in pids:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

gone_deadline = time.monotonic() + 15
still = []
while time.monotonic() < gone_deadline:
    still = []
    for pid in pids:
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            continue
        state = stat_text.split(") ", 1)[1].split()[0]
        if state != "Z":
            still.append(pid)
    if not still:
        break
    time.sleep(0.2)
for pid in still:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
time.sleep(0.5)
clean_after_sigterm = not still
if still:
    remaining = []
    for pid in still:
        try:
            if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0] != "Z":
                remaining.append(pid)
        except FileNotFoundError:
            pass
    assert not remaining, f"Menu-launched navskel processes survived SIGTERM and SIGKILL: {remaining}"
text = log_path.read_text(errors="replace")
assert "Traceback" not in text
print("MENU_LAUNCH_JSON:" + json.dumps({
    "launched_via": "GioUnix.DesktopAppInfo.launch (desktop Exec=navskel)",
    "activation_logged": activated,
    "process_pids": pids,
    "clean_exit_after_sigterm": clean_after_sigterm,
    "log_file_created": True,
}, sort_keys=True))
"""


class _TempDirRobustCleanup(tempfile.TemporaryDirectory):
    def cleanup(self) -> None:
        for attempt in range(120):
            try:
                super().cleanup()
                return
            except OSError as exc:
                if exc.errno != 16 or attempt == 119:
                    raise
                time.sleep(0.25)


def make_env(base: Path, runtime_dir: Path, extra: dict | None = None) -> dict:
    paths = {
        "HOME": base / "home",
        "XDG_DATA_HOME": base / "data",
        "XDG_CONFIG_HOME": base / "config",
        "XDG_STATE_HOME": base / "state",
        "XDG_CACHE_HOME": base / "cache",
    }
    for p in (*paths.values(), runtime_dir):
        p.mkdir(parents=True, exist_ok=True, mode=0o700)
        p.chmod(0o700)
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
        "LC_MESSAGES": "en_US.UTF-8",
        "GDK_BACKEND": "broadway",
        "BROADWAY_DISPLAY": ":42",
        "XDG_DATA_DIRS": "/usr/local/share:/usr/share",
        "XDG_RUNTIME_DIR": str(runtime_dir),
    }
    env.update({k: str(v) for k, v in paths.items()})
    if extra:
        env.update(extra)
    return env


def main() -> None:
    expected = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    daemon = shutil.which("gtk4-broadwayd")
    if daemon is None:
        raise RuntimeError("gtk4-broadwayd is required (provided by ALT libgtk4 package)")

    with _TempDirRobustCleanup(prefix="navskel-rpm-gui-smoke-", dir="/tmp") as tmp:
        root = Path(tmp)
        runtime_dir = root / "runtime"
        runtime_dir.mkdir(mode=0o700)
        bway_env = make_env(root / "bway", runtime_dir)
        http_socket = runtime_dir / "broadway-http.sock"
        log_stream = (root / "broadwayd.log").open("wb")
        proc = subprocess.Popen(
            [daemon, "-u", str(http_socket), ":42"],
            env=bway_env, stdout=log_stream, stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 25
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("gtk4-broadwayd exited before ready")
                probe = subprocess.run(
                    ["/usr/bin/python3", "-I", "-B", "-c", BROADWAY_PROBE],
                    env=make_env(root / "probe", runtime_dir), capture_output=True, text=True, timeout=10,
                )
                if probe.returncode == 0 and "BROADWAY_OK" in probe.stdout:
                    ready = True
                    break
                time.sleep(0.2)
            if not ready:
                raise RuntimeError("Broadway client could not connect")

            dbus_run = shutil.which("dbus-run-session")
            gui_base = root / "profile"

            def run_pass(mode: str) -> dict:
                env = make_env(gui_base, runtime_dir)
                cmd = ["/usr/bin/python3", "-I", "-B", "-c", PASS_CODE, mode, sys.argv[1]]
                if dbus_run:
                    cmd = [dbus_run, "--", *cmd]
                completed = subprocess.run(cmd, env=env, cwd="/tmp", capture_output=True, text=True, timeout=90)
                if completed.returncode != 0:
                    sys.stderr.write(f"GUI pass {mode} failed:\n{completed.stdout}\n{completed.stderr}\n")
                    raise SystemExit(1)
                marker = [line for line in completed.stdout.splitlines() if line.startswith("PASS_JSON:")]
                if not marker:
                    raise RuntimeError(f"Missing pass JSON for {mode}: {completed.stdout}")
                data = json.loads(marker[-1][len("PASS_JSON:"):])
                assert data["log_file_created"] is False
                return data

            first_result = run_pass("first")

            seed_env = make_env(gui_base, runtime_dir)
            seed = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", "-c", SEED_CODE],
                env=seed_env, cwd="/tmp", capture_output=True, text=True, timeout=30,
            )
            if seed.returncode != 0:
                sys.stderr.write(f"Seed failed:\n{seed.stderr}\n")
                raise SystemExit(1)

            restart_result = run_pass("restart")
            pass_results = {"first": first_result, "restart": restart_result}

            real_env = make_env(root / "real-binary", runtime_dir, {"NAVSKEL_LANG": "ru"})
            real_cmd = ["/usr/bin/navskel", "--log-level", "DEBUG"]
            if dbus_run:
                real_cmd = [dbus_run, "--", *real_cmd]
            real_log = root / "real-stderr.log"
            with real_log.open("wb") as err_stream:
                real_proc = subprocess.Popen(real_cmd, env=real_env, cwd="/", stdout=err_stream, stderr=err_stream)
                log_path = Path(real_env["XDG_STATE_HOME"]) / "navskel" / "navskel.log"
                deadline = time.monotonic() + 25
                activated = False
                try:
                    while time.monotonic() < deadline:
                        if real_proc.poll() is not None:
                            raise RuntimeError(f"/usr/bin/navskel exited early rc={real_proc.returncode}")
                        if log_path.is_file() and "Application activation finished" in log_path.read_text(errors="replace"):
                            activated = True
                            break
                        time.sleep(0.2)
                    if not activated:
                        raise RuntimeError("Real /usr/bin/navskel did not finish activation on Broadway")
                    assert real_proc.poll() is None
                finally:
                    real_proc.terminate()
                    try:
                        real_rc = real_proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        real_proc.kill()
                        real_rc = real_proc.wait(timeout=5)
            real_log_text = log_path.read_text(errors="replace") if log_path.exists() else ""
            real_stderr = real_log.read_text(errors="replace")
            assert "Traceback" not in real_log_text and "Traceback" not in real_stderr

            desktop_file = "/usr/share/applications/io.github.kk_2227.Navskel.desktop"
            menu_env = make_env(root / "menu", runtime_dir, {"NAVSKEL_LOG_LEVEL": "DEBUG"})
            info_check = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", "-c",
                 "import sys, gi; gi.require_version('GioUnix', '2.0'); from gi.repository import GioUnix; "
                 "name = sys.argv[1]; matches = [i for i in GioUnix.DesktopAppInfo.get_all() "
                 "if (i.get_filename() and i.get_filename() == name)]; assert matches, 'not in menu list'; "
                 "i = matches[0]; assert i.get_executable() == 'navskel' and i.get_name() == 'Navskel' and i.should_show(); "
                 "print('MENU_LIST_OK', i.get_executable())", desktop_file],
                env=menu_env, cwd="/tmp", capture_output=True, text=True, timeout=30,
            )
            assert info_check.returncode == 0, (info_check.stdout, info_check.stderr)

            menu_cmd = ["/usr/bin/python3", "-I", "-B", "-c", MENU_LAUNCH_HELPER, desktop_file]
            if dbus_run:
                menu_cmd = [dbus_run, "--", *menu_cmd]
            menu_run = subprocess.run(menu_cmd, env=menu_env, cwd="/tmp", capture_output=True, text=True, timeout=90)
            if menu_run.returncode != 0:
                raise RuntimeError(f"Menu launch failed:\n{menu_run.stdout}\n{menu_run.stderr}")
            menu_marker = [l for l in menu_run.stdout.splitlines() if l.startswith("MENU_LAUNCH_JSON:")]
            assert menu_marker, menu_run.stdout
            menu_result = json.loads(menu_marker[-1][len("MENU_LAUNCH_JSON:"):])
            assert menu_result["activation_logged"] and menu_result["process_pids"]
            assert "MENU_LIST_OK" in info_check.stdout

            report = {
                "phase": "installed-broadway-gui",
                "passed": True,
                "display_backend": "Broadway (isolated container display, NOT native GNOME Wayland)",
                "gtk_application_id": expected["app_id"],
                "default_empty_catalog_first_run": True,
                "logging_defaults_verified": {"enabled": False, "level": "INFO"},
                "first_run": pass_results["first"],
                "restart_after_persisting_ru": pass_results["restart"],
                "menu_visibility_and_launch": {
                    "desktop_info_listed": True,
                    "check_output": info_check.stdout.strip(),
                    **menu_result,
                },
                "real_usr_bin_navskel": {
                    "command": ["/usr/bin/navskel", "--log-level", "DEBUG"],
                    "navskel_lang_env": "ru",
                    "window_activation_logged": activated,
                    "terminated_signal_exit_code": real_rc,
                    "no_traceback": True,
                },
            }
            json.dump(report, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
            sys.stdout.write("\n")
        finally:
            try:
                os.killpg(proc.pid, 15)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, 9)
                except ProcessLookupError:
                    pass
            log_stream.close()


if __name__ == "__main__":
    main()
