import configparser
from contextlib import redirect_stderr
import hashlib
import importlib.metadata as metadata
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import weakref

import paramiko

import navskel
import navskel.i18n as i18n
from navskel.logging_setup import default_config_path, default_state_directory, resolve_logging_settings
from navskel.models import AuthMethod, Server
from navskel.paramiko_compat import (
    REVIEWED_PARAMIKO_VERSIONS,
    VerifiedUploadUnavailable,
    _upload_gate_failure,
    private_listing_supported,
    verified_upload_opener,
)
from navskel.settings import UiSettings, load_startup_settings, save_ui_settings
from navskel.environment import MIN_PARAMIKO_VERSION, VersionCheck, check_paramiko_version
from navskel.sftp import SftpErrorCode, make_sftp_error
from navskel.storage import Storage, default_database_path
from navskel.catalog_ops import duplicate_server


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rpm_owner(path: Path | str) -> str:
    out = subprocess.check_output(["rpm", "-qf", "--qf", "%{NAME}-%{VERSION}-%{RELEASE}\n", str(path)], text=True)
    return out.strip()


def main() -> None:
    expected = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    assert "PYTHONPATH" not in os.environ
    assert Path.cwd() == Path("/tmp")
    purelib = Path(sysconfig.get_path("purelib", vars={"platbase": "/usr", "base": "/usr"}))
    site_navskel = purelib / "navskel"
    assert Path(navskel.__file__).resolve().is_relative_to(site_navskel), navskel.__file__
    assert re.match(r"^/usr/lib/python3(\.\d+)?/site-packages/navskel/__init__\.py$", str(Path(navskel.__file__).resolve())), navskel.__file__
    assert rpm_owner(Path(navskel.__file__)).startswith("navskel-"), rpm_owner(Path(navskel.__file__))
    assert navskel.__version__ == expected["version"]
    assert metadata.version("navskel") == expected["version"]
    navskel_meta = metadata.metadata("navskel")
    assert navskel_meta["Name"] == "navskel"
    assert not navskel_meta.get("Author-email")
    assert "Author" not in navskel_meta or navskel_meta.get("Author") in (None, "Alexander Stadnikov")
    project_urls = list(navskel_meta.get_all("Project-URL", []))
    home_page = navskel_meta.get("Home-page")
    assert home_page == "https://github.com/kk-2227/navskel" or any(
        entry.split(", ", 1)[-1] == "https://github.com/kk-2227/navskel" for entry in project_urls
    ), (home_page, project_urls)

    launcher = Path("/usr/bin/navskel")
    assert shutil.which("navskel") == str(launcher)
    command_v = subprocess.check_output(["sh", "-c", "command -v navskel"], text=True).strip()
    assert command_v == "/usr/bin/navskel"
    first_line = launcher.read_text(encoding="utf-8").splitlines()[0]
    assert first_line.startswith("#!"), first_line
    shebang_parts = first_line[2:].strip().split()
    assert shebang_parts[0] == "/usr/bin/python3", first_line
    for flag_arg in shebang_parts[1:]:
        assert flag_arg.startswith("-") and set(flag_arg[1:]) <= set("sP"), first_line
    assert "from navskel.__main__ import main" in launcher.read_text(encoding="utf-8")

    owned = subprocess.check_output(["rpm", "-ql", "navskel"], text=True).splitlines()
    missing = [p for p in owned if p and not Path(p).exists()]
    assert not missing, missing
    owners_out = subprocess.check_output(
        ["rpm", "-q", "--qf", "[%{FILEUSERNAME}:%{FILEGROUPNAME} %{FILEMODES:octal} %{FILENAMES}\n]", "navskel"],
        text=True,
    )
    for line in owners_out.splitlines():
        owner_group, mode, path = line.split(" ", 2)
        assert owner_group == "root:root", line
        if path.endswith(".py") or path.endswith(".mo") or path.endswith(".desktop") or path.endswith(".png") or path.endswith(".svg") or path.endswith("LICENSE") or path.endswith("/navskel.1"):
            assert mode.endswith("644"), line
    verify = subprocess.run(["rpm", "-V", "navskel"], capture_output=True, text=True)
    assert verify.returncode == 0 and not verify.stdout.strip(), (verify.stdout, verify.stderr)

    assert shutil.which("pytest") is None
    for test_pkg in ("python3-module-pytest", "openssh-server", "python3-module-setuptools", "python3-module-pyproject-installer", "python3-dev"):
        p = subprocess.run(["rpm", "-q", test_pkg], capture_output=True)
        assert p.returncode != 0, f"Test/build package must not be installed in Phase A: {test_pkg}"
    assert not Path("/usr/sbin/sshd").exists(), "openssh-server must not be pulled by runtime Requires"

    icons_dir = Path("/usr/share/icons/hicolor")
    for rel, digest in expected["icons"].items():
        icon = icons_dir / rel
        assert icon.is_file(), f"Missing icon {icon}"
        assert sha256_file(icon) == digest, f"Icon content differs: {icon}"

    desktop_path = Path("/usr/share/applications/io.github.kk_2227.Navskel.desktop")
    assert desktop_path.is_file() and sha256_file(desktop_path) == expected["desktop_sha256"]
    desktop_text = desktop_path.read_text(encoding="utf-8")
    assert "X-Navskel-Development" not in desktop_text
    assert not (Path.home() / ".local/share/applications/io.github.kk_2227.Navskel.desktop").exists()
    desktop = configparser.ConfigParser()
    desktop.read(desktop_path, encoding="utf-8")
    entry = desktop["Desktop Entry"]
    assert entry["Exec"] == "navskel"
    assert entry["Icon"] == entry["StartupWMClass"] == expected["app_id"]
    assert entry["Name"] == "Navskel"
    assert entry.get("Hidden", "false").lower() != "true"
    assert entry.get("NoDisplay", "false").lower() != "true"

    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Vte", "3.91")
    gi.require_version("Graphene", "1.0")
    gi.require_version("Pango", "1.0")
    from gi.repository import Gtk, Vte
    assert Gtk.get_major_version() == 4
    import cairo
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix
    desktop_info = GioUnix.DesktopAppInfo.new_from_filename(str(desktop_path))
    assert desktop_info is not None
    assert desktop_info.get_executable() == "navskel", desktop_info.get_executable()
    icon_names = list(desktop_info.get_icon().get_names() or [])
    assert expected["app_id"] in icon_names, icon_names
    assert desktop_info.get_name() == "Navskel"

    ssh_bin = Path(shutil.which("ssh"))
    ssh_owner = rpm_owner(ssh_bin)
    assert ssh_owner.startswith("openssh-clients-"), ssh_owner

    assert not (site_navskel / "paramiko").exists(), "Bundled paramiko inside navskel"
    assert not (site_navskel / "cryptography").exists(), "Bundled cryptography inside navskel"
    assert rpm_owner(Path(paramiko.__file__)).startswith("python3-module-paramiko-")

    paramiko_pkg_nvr = subprocess.check_output(["rpm", "-q", "--qf", "%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}", "python3-module-paramiko"], text=True)
    apt_policy = subprocess.run(["apt-cache", "policy", "python3-module-paramiko"], capture_output=True, text=True, check=True).stdout
    cand_lines = [l.strip() for l in apt_policy.splitlines() if l.strip().startswith("Candidate:")]
    candidates = {"apt_cache_policy_candidate": cand_lines[0].split(":", 1)[1].strip() if cand_lines else None,
                  "apt_cache_policy_raw": apt_policy.strip()}

    sftp_probe = paramiko.SFTPClient.__new__(paramiko.SFTPClient)
    sftp_probe._lock = threading.Lock()
    sftp_probe._expecting = weakref.WeakValueDictionary()
    assert _upload_gate_failure(sftp_probe) is None
    opener = verified_upload_opener(sftp_probe)
    assert callable(opener)

    original_version = paramiko.__version__
    try:
        paramiko.__version__ = "0.0.0-unreviewed"
        refusal = None
        try:
            verified_upload_opener(sftp_probe)
        except VerifiedUploadUnavailable:
            refusal = "refused"
        assert refusal == "refused", "Unreviewed Paramiko version was not refused"
    finally:
        paramiko.__version__ = original_version
    sftp_error = make_sftp_error(SftpErrorCode.VERIFIED_UPLOAD_UNAVAILABLE)
    assert sftp_error.code is SftpErrorCode.VERIFIED_UPLOAD_UNAVAILABLE
    assert SftpErrorCode.VERIFIED_UPLOAD_UNAVAILABLE.value == "verified_upload_unavailable"

    assert str(MIN_PARAMIKO_VERSION) == "3.5.1" and check_paramiko_version(paramiko.__version__) is VersionCheck.COMPATIBLE
    assert private_listing_supported() is True
    assert i18n.LOCALE_DIR == Path("/usr/share/locale"), i18n.LOCALE_DIR
    i18n.activate_language("ru")
    assert i18n._("Ready") == "Готово"
    assert i18n._("Settings") == "Настройки"
    assert i18n._("New connection") == "Новое подключение"
    assert i18n._("System information") == "Информация о системе"
    assert i18n._("OS") == "ОС" and i18n._("Architecture") == "Архитектура"
    assert i18n._("Install python3-packaging with apt to start Navskel.") == (
        "Для запуска Navskel установите пакет python3-packaging через apt."
    )
    plurals = [i18n.ngettext("%(count)s folder", "%(count)s folders", n) % {"count": n}
               for n in (1, 2, 5, 21)]
    assert plurals == ["1 папка", "2 папки", "5 папок", "21 папка"], plurals
    assert i18n._("msgid intentionally absent from catalog") == "msgid intentionally absent from catalog"

    assert i18n.configure_language({"NAVSKEL_LANG": "ru"}) == "ru"
    assert i18n.current_language() == "ru"
    assert i18n.configure_language({"NAVSKEL_LANG": "en"}) == "en"
    assert i18n._("Ready") == "Ready"
    assert i18n.configure_language({"LANG": "ru_RU.UTF-8", "LANGUAGE": "ru"}) == "en"
    i18n.activate_language("en")

    db_path = default_database_path()
    assert not db_path.exists(), "Fresh profile unexpectedly has a database"
    default_log_settings, _ = resolve_logging_settings(
        ["navskel"], environ={"HOME": os.environ["HOME"]})
    assert not default_log_settings.enabled and default_log_settings.level == "INFO"

    with tempfile.TemporaryDirectory(dir="/tmp") as dup_dir:
        with Storage.open(Path(dup_dir) / "dup.db") as dup_db:
            base = Server(name="srv", host="127.0.0.1", username="u", auth_method=AuthMethod.PASSWORD)
            with dup_db.transaction():
                dup_db.add_server(base)
            i18n.activate_language("ru")
            first_copy = duplicate_server(dup_db, base.id)
            second_copy = duplicate_server(dup_db, base.id)
            i18n.activate_language("en")
            third_copy = duplicate_server(dup_db, base.id)
    assert first_copy.name == "srv (копия)", first_copy.name
    assert second_copy.name == "srv (копия 2)", second_copy.name
    assert third_copy.name == "srv (copy)", third_copy.name

    settings = UiSettings(language="ru", theme="dark", logging_enabled=False, logging_level="WARNING")
    with Storage.open(db_path) as db:
        save_ui_settings(db, settings)
        with db.transaction():
            db.add_server(Server(name="SmokeSrv", host="127.0.0.1", username="smoke",
                                auth_method=AuthMethod.PASSWORD))
    assert db_path.is_file(), "SQLite database was not created"
    loaded = load_startup_settings()
    assert loaded.language == "ru" and loaded.theme == "dark"
    assert loaded.logging_enabled is False and loaded.logging_level == "WARNING"
    assert not default_config_path().exists(), "logging.conf must not be created without consent"

    cli_debug, _ = resolve_logging_settings(["navskel", "--debug"])
    assert cli_debug.enabled and cli_debug.level == "DEBUG"
    cli_warn, _ = resolve_logging_settings(["navskel", "--log-level", "warning"])
    assert cli_warn.enabled and cli_warn.level == "WARNING"
    stderr_capture = io.StringIO()
    cli_exit = None
    try:
        with redirect_stderr(stderr_capture):
            resolve_logging_settings(["navskel", "--log-level", "BOGUS"])
    except SystemExit as exc:
        cli_exit = exc.code
    assert cli_exit == 2 and "usage: navskel [--log-level" in stderr_capture.getvalue()

    real_cli = subprocess.run(
        ["/usr/bin/navskel", "--log-level", "BOGUS"], cwd="/", capture_output=True, text=True, timeout=30,
        env={"HOME": os.environ["HOME"], "PATH": "/usr/bin:/bin"},
    )
    assert real_cli.returncode == 2, (real_cli.returncode, real_cli.stderr)
    assert "usage:" in real_cli.stderr and "Traceback" not in real_cli.stderr

    state_dir = default_state_directory()
    assert not (state_dir / "navskel.log").exists(), "Log file created while file logging is OFF"

    root_cwd_import = subprocess.run(
        ["/usr/bin/python3", "-I", "-B", "-c",
         "import navskel, navskel.i18n; assert navskel.__version__ == '0.2.2'; assert str(navskel.i18n.LOCALE_DIR) == '/usr/share/locale'"],
        cwd="/", capture_output=True, text=True, timeout=30,
        env={"HOME": "/tmp", "PATH": "/usr/bin:/bin"},
    )
    assert root_cwd_import.returncode == 0, root_cwd_import.stderr

    assert Path("/usr/share/man/man1/navskel.1").is_file()
    assert Path("/usr/share/doc/navskel-0.2.2/LICENSE").is_file()

    report = {
        "phase": "installed-headless",
        "passed": True,
        "cwd": str(Path.cwd()),
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "purelib": str(purelib),
        "sys_path": sys.path,
        "navskel_file": navskel.__file__,
        "navskel_owner": rpm_owner(Path(navskel.__file__)),
        "navskel_version": navskel.__version__,
        "launcher_shebang": first_line,
        "rpm_verify_clean": True,
        "gtk_version": f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}",
        "vte_gi_version": "3.91 namespace loaded (gi.require_version Vte 3.91)",
        "system_modules_not_bundled": {
            "paramiko_file": paramiko.__file__,
            "paramiko_owner": rpm_owner(Path(paramiko.__file__)),
            "cairo_file": cairo.__file__,
            "gi_file": gi.__file__,
            "ssh_path": str(ssh_bin),
            "ssh_owner": ssh_owner,
        },
        "paramiko": {
            "rpm_nevra": paramiko_pkg_nvr,
            "upstream_version": paramiko.__version__,
            "metadata_version": metadata.version("paramiko"),
            "module_file": paramiko.__file__,
            "owner_package": rpm_owner(Path(paramiko.__file__)),
            "reviewed_versions": list(REVIEWED_PARAMIKO_VERSIONS),
            "in_reviewed_versions": paramiko.__version__ in REVIEWED_PARAMIKO_VERSIONS,
            "api_gate_result": "pass (verified_upload_opener returned callable)",
            "listing_api_supported": private_listing_supported(),
            "unreviewed_version_refusal": "pass (VerifiedUploadUnavailable -> VERIFIED_UPLOAD_UNAVAILABLE)",
            "apt_repo_candidates": candidates,
            "startup_check": "COMPATIBLE (>= 3.5.1)",
            "bounded_listing_gate": "pass (private_listing_supported() is True)",
        },
        "icons_checked_byte_identical": len(expected["icons"]),
        "desktop_byte_identical": True,
        "desktop_app_info_resolved": {
            "executable": desktop_info.get_executable(),
            "icon_names": icon_names,
            "name": desktop_info.get_name(),
        },
        "i18n": {
            "locale_dir": str(i18n.LOCALE_DIR),
            "ru_checks": "Ready, Settings, New connection, System information, OS, Architecture, shared startup diagnostic, plurals",
            "navskel_lang_override": "pass",
            "english_fallback": "pass",
            "duplicate_names_ru_en": [first_copy.name, second_copy.name, third_copy.name],
        },
        "cli": {
            "supported_args_verified": ["--debug", "--log-level LEVEL"],
            "usage_error_exit_code": cli_exit,
            "installed_binary_invalid_arg_exit": real_cli.returncode,
        },
        "logging_default": {"enabled": False, "level": "INFO", "log_file_created": False},
        "database_created": str(db_path),
        "test_only_deps_present_in_phase_a": False,
    }
    assert report["paramiko"]["in_reviewed_versions"], report["paramiko"]
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
