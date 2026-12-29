import argparse
import atexit
import configparser
from contextlib import contextmanager
from dataclasses import dataclass, replace
import datetime as dt
import faulthandler
from importlib import metadata
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
import traceback

from navskel.identity import APP_DIR_NAME, LOG_FILE_NAME, LOG_LEVEL_ENV
from navskel.settings import LOG_LEVELS as _LEVELS

_DEFAULT_LEVEL = "INFO"
_DEFAULT_MAX_SIZE_MB = 10.0
_DEFAULT_KEEP_DAYS = 3
_DEFAULT_PARAMIKO_LEVEL = "WARNING"
_LOG = logging.getLogger("navskel.logging")
_SYNC_LOG = logging.getLogger("navskel.synchronization")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passphrase|secret|credential|token|authorization)"
    r"(\s*[:=]\s*)([^\n]+)")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?"
    r"-----END [^-]*PRIVATE KEY-----",
    re.DOTALL)
_runtime = None
_atexit_registered = False
_unclean_exit = False


@dataclass(frozen=True)
class LoggingSettings:
    enabled: bool = False
    level: str = _DEFAULT_LEVEL
    max_size_mb: float = _DEFAULT_MAX_SIZE_MB
    keep_days: int = _DEFAULT_KEEP_DAYS
    paramiko_level: str = _DEFAULT_PARAMIKO_LEVEL
    level_source: str = "default"
    config_path: Path | None = None
    log_path: Path | None = None
    warnings: tuple[str, ...] = ()


@dataclass
class LoggingRuntime:
    settings: LoggingSettings
    argv: list[str]
    install_watchdog: bool
    handler: RotatingFileHandler | None = None
    watchdog: object = None
    app_level: int = 0
    paramiko_level: int = 0
    hooks: tuple = ()
    owns_fault: bool = False
    dump_requested: bool = False
    diagnostics: tuple = ()
    on_failure: object = None
    startup_failed: bool = False


_lock = threading.RLock()
_app_logger = logging.getLogger("navskel")
_paramiko = logging.getLogger("paramiko")
# Suppress logging.lastResort without stopping propagation to configured handlers.
_app_logger.addHandler(logging.NullHandler())
_paramiko.addHandler(logging.NullHandler())
_glib_installed = False


class LoggingError(OSError):
    pass


class SensitiveDataFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        if record.exc_info or record.exc_text or record.stack_info:
            record = logging.makeLogRecord(dict(vars(record), exc_info=None,
                                                 exc_text=None, stack_info=None))
        text = super().format(record)
        text = _PRIVATE_KEY.sub("[REDACTED PRIVATE KEY]", text)
        return _SECRET_ASSIGNMENT.sub(
            lambda match: match.group(1) + match.group(2) + "[REDACTED]", text)


def _mtime_date(path: Path) -> dt.date:
    return dt.datetime.fromtimestamp(path.stat().st_mtime).date()


def _dated_path(path: Path, day: dt.date, sequence: int | None = None) -> Path:
    suffix = f".{sequence}" if sequence is not None else ""
    return path.with_name(f"{path.stem}.{day.isoformat()}{suffix}.log")


def _append_and_remove(source: Path, destination: Path) -> None:
    if source.is_symlink() or destination.is_symlink():
        raise OSError("Unsafe rotation path")
    if destination.exists():
        with source.open("rb") as input_stream, destination.open("ab") as output:
            shutil.copyfileobj(input_stream, output)
        source.unlink()
    else:
        os.replace(source, destination)
    os.chmod(destination, 0o600)


def _rotate_for_day_change(path: Path) -> None:
    if not path.exists() or _mtime_date(path) >= dt.date.today():
        return
    _append_and_remove(path, _dated_path(path, _mtime_date(path)))


def _rotated_files(path: Path) -> list[tuple[dt.date, Path]]:
    pattern = re.compile(
        rf"^{re.escape(path.stem)}\.(\d{{4}}-\d{{2}}-\d{{2}})(?:\.\d+)?\.log$")
    result = []
    for candidate in path.parent.iterdir():
        match = pattern.match(candidate.name)
        if match is None or not candidate.is_file():
            continue
        try:
            day = dt.date.fromisoformat(match.group(1))
        except ValueError:
            continue
        result.append((day, candidate))
    return result


def _cleanup_rotated_files(path: Path, keep_days: int, max_bytes: int) -> int:
    cutoff = dt.date.today() - dt.timedelta(days=keep_days - 1)
    retained = []
    for day, candidate in _rotated_files(path):
        if day < cutoff:
            candidate.unlink()
        else:
            retained.append((day, candidate))
    retained.sort(key=lambda item: (item[0], item[1].stat().st_mtime,
                                    item[1].name))
    current_size = path.stat().st_size if path.exists() else 0
    total = current_size + sum(candidate.stat().st_size
                               for _day, candidate in retained)
    limit = max_bytes * keep_days
    while retained and total > limit:
        _day, candidate = retained.pop(0)
        size = candidate.stat().st_size
        candidate.unlink()
        total -= size
    return sum(candidate.stat().st_size for _day, candidate in retained)


class FaultRotatingFileHandler(RotatingFileHandler):
    def __init__(self, filename, *, keep_days: int, **kwargs):
        self.keep_days = keep_days
        super().__init__(filename, **kwargs)
        try:
            self._rotated_bytes = _cleanup_rotated_files(
                Path(self.baseFilename), self.keep_days, self.maxBytes)
        except Exception:
            self.close()
            raise

    def _open(self):
        def opener(path, flags):
            return os.open(path, flags | os.O_NOFOLLOW, 0o600)
        stream = open(self.baseFilename, self.mode, encoding=self.encoding, opener=opener)
        try:
            os.fchmod(stream.fileno(), 0o600)
        except OSError:
            stream.close()
            raise
        return stream

    def handleError(self, record):
        # Logging.handleError can expose the original record and arguments.
        self.failed = True
        print("Application log write failed", file=sys.stderr)

    failed = False

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        path = Path(self.baseFilename)
        if path.exists() and _mtime_date(path) < dt.date.today():
            return True
        if self.stream is None:
            self.stream = self._open()
        if self.maxBytes <= 0:
            return False
        message = f"{self.format(record)}\n"
        return self.stream.tell() + len(message.encode(self.encoding)) \
            >= self.maxBytes

    def emit(self, record: logging.LogRecord) -> None:
        if self._closed or self.failed or record.levelno < self.level:
            return
        if (record.name or "").partition(".")[0] == "paramiko":
            record = _safe_transport_record(record)
            if record is None:
                return
        try:
            self._write(record)
        except Exception:
            self.handleError(record)

    def _write(self, record):
        super().emit(record)
        if self.failed:
            return
        path = Path(self.baseFilename)
        if self.stream is not None \
                and self._rotated_bytes + self.stream.tell() \
                > self.maxBytes * self.keep_days:
            self._rotated_bytes = _cleanup_rotated_files(
                path, self.keep_days, self.maxBytes)

    def doRollover(self) -> None:
        path = Path(self.baseFilename)
        day = _mtime_date(path)
        if day < dt.date.today():
            destination = _dated_path(path, day)
        else:
            sequence = 1
            destination = _dated_path(path, day, sequence)
            while destination.exists():
                sequence += 1
                destination = _dated_path(path, day, sequence)
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        _append_and_remove(path, destination)
        self.stream = self._open()
        self._rotated_bytes = _cleanup_rotated_files(
            path, self.keep_days, self.maxBytes)


class MainLoopWatchdog:
    def __init__(self, threshold: float = 0.5, interval: float = 0.1):
        self.threshold = threshold
        self.interval = interval
        self._stop = threading.Event()
        self._last_pulse = time.monotonic()
        self._last_warning = 0.0
        self._source_id = None
        self._thread = None
        self._main_thread_id = threading.main_thread().ident

    def _heartbeat(self) -> bool:
        self._last_pulse = time.monotonic()
        return not self._stop.is_set()

    def start(self) -> None:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib

        self._source_id = GLib.timeout_add(
            int(self.interval * 1000), self._heartbeat)
        self._thread = threading.Thread(
            target=self._run, name="main-loop-watchdog", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            now = time.monotonic()
            lag = now - self._last_pulse
            if lag <= self.threshold or now - self._last_warning <= self.threshold:
                continue
            frame = sys._current_frames().get(self._main_thread_id)
            stack = _stack(frame) if frame is not None \
                else "Main thread stack unavailable"
            _LOG.warning(
                "Main loop unresponsive for %.1f ms; thread=%s\n%s",
                lag * 1000, threading.main_thread().name, stack.rstrip())
            self._last_warning = now

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.25)
        if self._source_id is not None:
            try:
                from gi.repository import GLib

                GLib.source_remove(self._source_id)
            except Exception:
                pass
            self._source_id = None


def _xdg_directory(environ: dict[str, str], variable: str, fallback: str) -> Path:
    value = environ.get(variable)
    if value:
        return Path(value)
    return Path.home() / fallback


def default_config_path(environ=None) -> Path:
    env = os.environ if environ is None else environ
    return _xdg_directory(env, "XDG_CONFIG_HOME", ".config") \
        / APP_DIR_NAME / "logging.conf"


def default_state_directory(environ=None) -> Path:
    env = os.environ if environ is None else environ
    return _xdg_directory(env, "XDG_STATE_HOME", ".local/state") / APP_DIR_NAME


def _parse_cli(argv):
    parser = argparse.ArgumentParser(prog=APP_DIR_NAME, add_help=False, allow_abbrev=False)
    parser.add_argument("--log-level", type=str.upper, choices=_LEVELS)
    parser.add_argument("--debug", action="store_true")
    arguments = list(sys.argv if argv is None else argv)
    namespace, remaining = parser.parse_known_args(arguments[1:])
    return [arguments[0], *remaining], namespace


def _read_config(path: Path) -> tuple[dict[str, object], str | None]:
    values: dict[str, object] = {}
    parser = configparser.ConfigParser()
    try:
        with path.open("r", encoding="utf-8") as stream:
            parser.read_file(stream)
        section = parser["logging"]
        if "paramiko_level" in section:
            level = section["paramiko_level"].strip().upper()
            if level not in _LEVELS:
                raise ValueError("invalid paramiko_level")
            values["paramiko_level"] = level
        if "max_size_mb" in section:
            size = section.getfloat("max_size_mb")
            if not math.isfinite(size) or size <= 0:
                raise ValueError("invalid max_size_mb")
            values["max_size_mb"] = size
        if "keep_days" in section:
            keep_days = section.getint("keep_days")
            if keep_days < 1:
                raise ValueError("invalid keep_days")
            values["keep_days"] = keep_days
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError, configparser.Error, KeyError) as exc:
        return {}, f"Logging config ignored; using defaults: {type(exc).__name__}"
    return values, None


def resolve_logging_settings(argv=None, environ=None, config_path=None,
                             state_directory=None, *, ui_settings=None) -> tuple[LoggingSettings, list[str]]:
    env = dict(os.environ if environ is None else environ)
    remaining, cli = _parse_cli(argv)
    config = default_config_path(env) if config_path is None else Path(config_path)
    state = default_state_directory(env) if state_directory is None \
        else Path(state_directory)
    values, warning = _read_config(config)
    warnings = [warning] if warning is not None else []
    source = "default"
    level = _DEFAULT_LEVEL
    enabled = False
    if ui_settings is not None and ui_settings._source != "fallback":
        level = ui_settings.logging_level
        enabled = ui_settings.logging_enabled
        source = "preferences"
    env_level = env.get(LOG_LEVEL_ENV, "").strip().upper()
    if env_level:
        if env_level in _LEVELS:
            level, source = env_level, "environment"
        else:
            warnings.append(f"{LOG_LEVEL_ENV} ignored: invalid level")
    if cli.log_level is not None:
        level, source = cli.log_level, "cli --log-level"
    if cli.debug:
        level, source = "DEBUG", "cli --debug"
    settings = LoggingSettings(
        enabled=enabled or source not in ("default", "preferences"),
        level=level,
        max_size_mb=float(values.get("max_size_mb", _DEFAULT_MAX_SIZE_MB)),
        keep_days=int(values.get("keep_days", _DEFAULT_KEEP_DAYS)),
        paramiko_level=str(values.get("paramiko_level", _DEFAULT_PARAMIKO_LEVEL)),
        level_source=source,
        config_path=config,
        log_path=state / LOG_FILE_NAME,
        warnings=tuple(warnings),
    )
    return settings, remaining


def _stack(frame):
    return "\n".join(f"{item.f_code.co_name}:{line}"
                     for item, line in traceback.walk_stack(frame))


def _thread_stack(exc_type, exc_value, exc_traceback) -> str:
    return "\n".join(f"{item.f_code.co_name}:{line}"
                     for item, line in traceback.walk_tb(exc_traceback))


def _install_exception_hooks(runtime: LoggingRuntime) -> None:
    def handle_exception(exc_type, exc_value, exc_traceback):
        global _unclean_exit

        _unclean_exit = True
        _LOG.critical(
            "Uncaught exception: %s\n%s", exc_type.__name__,
            _thread_stack(exc_type, exc_value, exc_traceback))

    def handle_thread_exception(args):
        global _unclean_exit

        _unclean_exit = True
        _LOG.critical(
            "Uncaught thread exception: thread=%s type=%s\n%s",
            args.thread.name if args.thread is not None else "unknown",
            args.exc_type.__name__,
            _thread_stack(args.exc_type, args.exc_value, args.exc_traceback))

    runtime.hooks = (sys.excepthook, threading.excepthook, handle_exception, handle_thread_exception)
    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception


def install_glib_logging() -> None:
    global _glib_installed
    if _glib_installed:
        return
    import gi

    gi.require_version("GLib", "2.0")
    from gi.repository import GLib

    local = threading.local()
    recent = {}
    external = logging.getLogger("navskel.external")

    def writer(log_level, fields, _field_count, _user_data=None):
        flags = GLib.LogLevelFlags
        if getattr(local, "busy", False):
            return GLib.LogWriterOutput.UNHANDLED
        local.busy = True
        try:
            if (_runtime and _runtime.handler and log_level & (
                    flags.LEVEL_ERROR | flags.LEVEL_CRITICAL | flags.LEVEL_WARNING)):
                level = logging.WARNING if log_level & flags.LEVEL_WARNING else logging.ERROR
                text = GLib.log_writer_format_fields(log_level, fields, False).lower()
                component = next((name for name in ("gtk", "gdk", "gsk", "glib-gio", "vte")
                                  if name + "-" in text), "glib")
                for marker, reason in (("assertion", "assertion_failed"),
                                       ("permission denied", "permission_denied"),
                                       ("timed out", "timeout"),
                                       ("failed to load", "load_failed"),
                                       ("invalid cast", "invalid_cast"),
                                       ("css", "stylesheet_error"),
                                       ("connection closed", "connection_closed")):
                    if marker in text:
                        key = component, level, reason
                        now = time.monotonic()
                        if now - recent.get(key, -30) >= 30:
                            recent[key] = now
                            external.log(level, "Library event component=%s reason=%s",
                                         component, reason)
                        break
            return GLib.log_writer_default(log_level, fields, None)
        finally:
            local.busy = False

    GLib.log_set_writer_func(writer, None)
    _glib_installed = True


def _gtk_versions():
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Vte", "3.91")
        from gi.repository import Gtk, Vte
        from navskel.environment import library_version

        gtk, vte = library_version(Gtk), library_version(Vte)
    except Exception as exc:
        gtk, vte = f"unavailable ({type(exc).__name__})", "unavailable"
    return gtk, vte


def log_startup_context(runtime: LoggingRuntime, environ=None) -> None:
    if runtime.handler is None:
        return
    try:
        paramiko_version = metadata.version("paramiko")
    except metadata.PackageNotFoundError:
        paramiko_version = "unavailable"
    gtk, vte = _gtk_versions()
    settings = runtime.settings
    from navskel import __version__
    from gi.repository import Gdk
    display = Gdk.Display.get_default()
    backend = type(display).__name__ if display else "none"
    _LOG.info("Startup version=%s python=%s GTK=%s VTE=%s paramiko=%s display=%s level=%s source=%s",
              __version__, sys.version.split()[0], gtk, vte, paramiko_version, backend,
              settings.level, settings.level_source)


def _request_dump(*_args):
    # Signal context: never take logging locks or retain a file descriptor.
    runtime = _runtime
    if runtime and runtime.handler:
        runtime.dump_requested = True


def _diagnostics(runtime, stop):
    while not stop.wait(0.05):
        handler = runtime.handler
        if handler and handler.failed:
            with _lock:
                if handler is runtime.handler:
                    runtime.settings = replace(runtime.settings, enabled=False)
                    _detach(runtime)
                    if runtime.on_failure:
                        runtime.on_failure()
            return
        if runtime.dump_requested:
            runtime.dump_requested = False
            for ident, frame in sys._current_frames().items():
                if stop.is_set():
                    return
                _LOG.critical("Thread %s\n%s", ident, _stack(frame))


def configure_logging(argv=None, environ=None, config_path=None,
                      state_directory=None, *, install_watchdog=True,
                      ui_settings=None) -> LoggingRuntime:
    global _runtime, _atexit_registered, _unclean_exit
    settings, remaining = resolve_logging_settings(
        argv, environ, config_path, state_directory, ui_settings=ui_settings)
    with _lock:
        shutdown_logging()
        _unclean_exit = False
        runtime = LoggingRuntime(settings, remaining, install_watchdog)
        _runtime = runtime
        if (signal.getsignal(signal.SIGUSR1) == signal.SIG_DFL
                and threading.current_thread() is threading.main_thread()):
            signal.signal(signal.SIGUSR1, _request_dump)
        if not _atexit_registered:
            atexit.register(_at_exit)
            _atexit_registered = True
        if settings.enabled:
            try:
                apply_logging(runtime, True, settings.level, settings.level_source)
            except LoggingError:
                if settings.level_source != "preferences":
                    raise
                runtime.startup_failed = True
        return runtime


def _safe_transport_record(record: logging.LogRecord) -> logging.LogRecord | None:
    # Do not forward arbitrary transport output, exception text or protocol dumps.
    if not isinstance(record.msg, str):
        return None
    for marker, reason in (("Socket exception", "socket_error"),
                           ("EOF in transport thread", "transport_eof"),
                           ("Exception (client)", "client_transport_error"),
                           ("Exception (server)", "server_transport_error")):
        if record.msg.startswith(marker):
            return logging.makeLogRecord(dict(vars(record), name="paramiko",
                msg="Transport failed reason=" + reason, args=(), exc_info=None,
                exc_text=None, stack_info=None))
    return None


def _open_handler(settings):
    state = settings.log_path.parent
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state.is_symlink():
        raise OSError("Unsafe state directory")
    os.chmod(state, 0o700)
    _rotate_for_day_change(settings.log_path)
    if settings.log_path.is_symlink():
        raise OSError("Unsafe log path")
    handler = FaultRotatingFileHandler(
        settings.log_path,
        maxBytes=max(1, int(settings.max_size_mb * 1024 * 1024)),
        keep_days=settings.keep_days, encoding="utf-8")
    handler.setFormatter(SensitiveDataFormatter(
        fmt="%(asctime)s.%(msecs)03d %(levelname)s %(threadName)s "
            "%(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"))
    return handler


def apply_logging(runtime, enabled, level, source="preferences"):
    with _lock:
        if runtime is not _runtime or level not in _LEVELS:
            raise LoggingError("Invalid logging state")
        previous = runtime.settings.level if runtime.handler else None
        if previous and not enabled:
            _LOG.info("File logging disabled")
        runtime.settings = replace(runtime.settings, enabled=False,
                                   level=level, level_source=source)
        if not enabled:
            _detach(runtime)
            return
        try:
            if runtime.handler is None:
                runtime.handler = _open_handler(runtime.settings)
                runtime.app_level = _app_logger.level
                runtime.paramiko_level = _paramiko.level
                _paramiko.setLevel(runtime.settings.paramiko_level)
                _install_exception_hooks(runtime)
                if not faulthandler.is_enabled() and sys.stderr is not None:
                    faulthandler.enable(file=sys.stderr)
                    runtime.owns_fault = True
                stop = threading.Event()
                thread = threading.Thread(target=_diagnostics, args=(runtime, stop),
                                          name="log-diagnostics", daemon=True)
                thread.start()
                runtime.diagnostics = stop, thread
                runtime.handler.setLevel(level)
                _app_logger.addHandler(runtime.handler)
                _paramiko.addHandler(runtime.handler)
                for warning in runtime.settings.warnings:
                    _LOG.warning("%s", warning)
            if previous and previous != level and logging.getLevelName(level) > logging.INFO:
                _LOG.info("Log level changing previous=%s level=%s", previous, level)
            runtime.handler.setLevel(level)
            _app_logger.setLevel(level)
            if level == "DEBUG" and runtime.install_watchdog:
                if runtime.watchdog is None:
                    runtime.watchdog = MainLoopWatchdog()
                    runtime.watchdog.start()
            elif runtime.watchdog:
                runtime.watchdog.stop()
                runtime.watchdog = None
            if not previous:
                _LOG.info("File logging enabled level=%s source=%s", level, source)
            elif previous != level and logging.getLevelName(level) <= logging.INFO:
                _LOG.info("Log level changed previous=%s level=%s", previous, level)
            if runtime.handler.failed:
                raise OSError("Log write failed")
            runtime.settings = replace(runtime.settings, enabled=True)
        except Exception as exc:
            _detach(runtime)
            raise LoggingError("Cannot enable logging") from exc


def _detach(runtime):
    handler = runtime.handler
    if handler is None:
        return
    runtime.handler = None
    _app_logger.removeHandler(handler)
    _paramiko.removeHandler(handler)
    _app_logger.setLevel(runtime.app_level)
    _paramiko.setLevel(runtime.paramiko_level)
    if runtime.hooks:
        old, old_thread, ours, ours_thread = runtime.hooks
        if sys.excepthook is ours:
            sys.excepthook = old
        if threading.excepthook is ours_thread:
            threading.excepthook = old_thread
        runtime.hooks = ()
    if runtime.owns_fault:
        faulthandler.disable()
        runtime.owns_fault = False
    if runtime.diagnostics:
        stop, thread = runtime.diagnostics
        stop.set()
        if thread is not threading.current_thread():
            thread.join(timeout=0.25)
        runtime.diagnostics = ()
    runtime.dump_requested = False
    if runtime.watchdog:
        runtime.watchdog.stop()
        runtime.watchdog = None
    handler.close()


def mark_unclean_exit() -> None:
    global _unclean_exit

    _unclean_exit = True


def shutdown_logging(*, clean: bool = True) -> None:
    global _runtime

    with _lock:
        runtime = _runtime
        _runtime = None
        if runtime and runtime.handler:
            runtime.settings = replace(runtime.settings, enabled=False)
            _LOG.info("Application logging shutdown: clean=%s", clean and not _unclean_exit)
            _detach(runtime)


def _at_exit() -> None:
    shutdown_logging(clean=True)


@contextmanager
def timed_lock(lock, name: str):
    started = time.monotonic()
    lock.acquire()
    elapsed = time.monotonic() - started
    if elapsed > 0.1:
        _SYNC_LOG.debug(
            "Lock acquisition exceeded 100 ms: lock=%s waiting_thread=%s wait_ms=%.1f",
            name, threading.current_thread().name, elapsed * 1000)
    try:
        yield
    finally:
        lock.release()


def wait_for_event(event: threading.Event, timeout, name: str):
    started = time.monotonic()
    result = event.wait(timeout)
    elapsed = time.monotonic() - started
    if elapsed > 0.1:
        _SYNC_LOG.debug(
            "Event wait exceeded 100 ms: event=%s waiting_thread=%s wait_ms=%.1f",
            name, threading.current_thread().name, elapsed * 1000)
    return result
