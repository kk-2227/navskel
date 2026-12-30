import glob
import logging
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from navskel.identity import APP_DIR_NAME, APP_NAME, DB_FILE_NAME
from navskel.models import (
    MAX_ROUTE_HOPS,
    MAX_TUNNEL_PROFILES_PER_SERVER,
    AddressFamily,
    AuthMethod,
    ConnectionPlan,
    Folder,
    Server,
    SessionSnapshot,
    TunnelKind,
    TunnelProfile,
    TunnelRule,
    ValidationError,
    validate_route_graph,
)
from navskel.settings import (
    EDITOR_SETTING_PREFIX,
    UI_SETTING_KEYS,
    is_secret_setting_key,
)

SCHEMA_VERSION = 7
BUSY_TIMEOUT_MS = 5000

_LOG = logging.getLogger(__name__)
_PROTECT_LOCK = threading.Lock()
_BACKUP_SUFFIX_RE = re.compile(
    r"\.(?:v[0-9]+\.bak(?:\.retry-[0-9a-f]{32})?|import-[0-9a-f]{32}\.bak)")

_AUTH_METHOD_VALUES = tuple(m.value for m in AuthMethod)

_SERVER_COLUMNS = (
    "id", "name", "host", "port", "username", "auth_method", "key_path",
    "folder_id", "note", "color", "initial_sftp_path", "environment",
    "favorite",
)
_SERVERS_SELECT = ("SELECT " + ", ".join(_SERVER_COLUMNS)
                   + " FROM servers")


class StorageError(Exception):
    pass


class UnsupportedSchemaError(StorageError):
    pass


class MigrationError(StorageError):
    pass


class DatabaseBusyError(StorageError):
    def __init__(self, message: str, *, sqlite_errorcode: int | None = None):
        super().__init__(message)
        self.sqlite_errorcode = sqlite_errorcode


def _is_busy_error(exc: BaseException) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(exc, sqlite3.OperationalError) and (
        code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        or (isinstance(code, int)
            and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)))


def _log_db_error(operation: str, exc: BaseException) -> None:
    busy = _is_busy_error(exc) or isinstance(exc, DatabaseBusyError)
    _LOG.log(logging.WARNING if busy else logging.ERROR,
             "Database %s operation=%s exception=%s sqlite_code=%s",
             "busy" if busy else "failed", operation, type(exc).__name__,
             getattr(exc, "sqlite_errorcode", None))


def default_database_path() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME")
    if not data_home:
        data_home = os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(data_home) / APP_DIR_NAME / DB_FILE_NAME


def _tighten_mode(path: Path, mode: int, expected_type: Callable[[int], bool]) -> None:
    try:
        # Closing an O_PATH descriptor keeps this process's SQLite POSIX locks; a regular one drops them.
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError as exc:
        _LOG.warning("Private permissions not applied errno=%s", exc.errno)
        return
    try:
        info = os.fstat(fd)
        current = stat.S_IMODE(info.st_mode)
        if expected_type(info.st_mode) and info.st_uid == os.geteuid() \
                and current & ~mode:
            os.chmod(f"/proc/self/fd/{fd}", current & mode)
    except OSError as exc:
        _LOG.warning("Private permissions not applied errno=%s", exc.errno)
    finally:
        os.close(fd)


def _protect_database_files(path: Path, *, create: bool) -> None:
    real = path.resolve()
    # Serialized so a creating descriptor is never closed while another thread already holds SQLite locks.
    with _PROTECT_LOCK:
        app_dir = default_database_path().parent
        if real.parent == app_dir.resolve():
            # Unresolved on purpose: a symlinked data directory may be shared, so its target keeps its mode.
            _tighten_mode(app_dir, 0o700, stat.S_ISDIR)
        if create:
            try:
                os.close(os.open(real, os.O_RDWR | os.O_CREAT | os.O_EXCL
                                 | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
            except OSError:
                # SQLite reports an unusable path itself.
                pass
        for suffix in ("", "-wal", "-shm", "-journal"):
            _tighten_mode(Path(f"{real}{suffix}"), 0o600, stat.S_ISREG)
        for backup in real.parent.glob(glob.escape(real.name) + ".*"):
            if _BACKUP_SUFFIX_RE.fullmatch(backup.name[len(real.name):]):
                _tighten_mode(backup, 0o600, stat.S_ISREG)


def _create_schema_v1(conn: sqlite3.Connection) -> None:
    # SQLite executescript implicitly commits in legacy mode and would split the migration.
    conn.execute(
        "CREATE TABLE meta ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE folders ("
        "id TEXT PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "parent_id TEXT REFERENCES folders(id))")
    conn.execute(
        "CREATE TABLE servers ("
        "id TEXT PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "host TEXT NOT NULL, "
        "port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535), "
        "username TEXT NOT NULL, "
        "auth_method TEXT NOT NULL "
        "CHECK (auth_method IN ('password', 'key_file', 'ssh_agent')), "
        "key_path TEXT, "
        "folder_id TEXT REFERENCES folders(id), "
        "note TEXT, "
        "color TEXT, "
        "initial_sftp_path TEXT)")
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('schema_version', '1')")


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    conn.execute(
        "ALTER TABLE servers ADD COLUMN environment TEXT")


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    conn.execute(
        "ALTER TABLE servers ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0")


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE settings ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL)")


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO settings (key, value) VALUES ('ui_scale', '115')")


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE remote_upload_temps ("
        "id TEXT PRIMARY KEY NOT NULL, "
        "profile TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL, "
        "account TEXT NOT NULL, host_key BLOB NOT NULL, "
        "directory BLOB NOT NULL, basename BLOB NOT NULL, "
        "state TEXT NOT NULL CHECK (state IN ('planned', 'owned', 'publishing', 'removing')), "
        "metadata BLOB)")
    conn.execute(
        "CREATE INDEX remote_upload_temps_scope ON remote_upload_temps "
        "(profile, host, port, account, host_key, directory)")


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE server_hops ("
        "server_id TEXT NOT NULL, "
        "position INTEGER NOT NULL CHECK (position >= 0), "
        "hop_server_id TEXT NOT NULL, "
        "PRIMARY KEY (server_id, position), "
        "UNIQUE (server_id, hop_server_id), "
        "FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE RESTRICT, "
        "FOREIGN KEY (hop_server_id) REFERENCES servers(id) ON DELETE RESTRICT)")
    conn.execute(
        "CREATE INDEX server_hops_hop_server_idx "
        "ON server_hops (hop_server_id)")
    conn.execute(
        "CREATE TABLE tunnel_profiles ("
        "id TEXT PRIMARY KEY, "
        "server_id TEXT NOT NULL, "
        "name TEXT NOT NULL, "
        "autostart INTEGER NOT NULL DEFAULT 0 CHECK (autostart IN (0, 1)), "
        "external_bind_approved INTEGER NOT NULL DEFAULT 0 "
        "CHECK (external_bind_approved IN (0, 1)), "
        "FOREIGN KEY (server_id) REFERENCES servers(id) ON DELETE RESTRICT)")
    conn.execute(
        "CREATE INDEX tunnel_profiles_server_idx "
        "ON tunnel_profiles (server_id)")
    conn.execute(
        "CREATE TABLE tunnel_rules ("
        "id TEXT PRIMARY KEY, "
        "profile_id TEXT NOT NULL, "
        "position INTEGER NOT NULL CHECK (position >= 0), "
        "kind TEXT NOT NULL CHECK (kind IN ('local', 'remote', 'dynamic')), "
        "family TEXT NOT NULL CHECK (family IN ('ipv4', 'ipv6')), "
        "bind_address TEXT NOT NULL, "
        "bind_port INTEGER NOT NULL CHECK (bind_port BETWEEN 1 AND 65535), "
        "target_host TEXT, "
        "target_port INTEGER CHECK (target_port BETWEEN 1 AND 65535), "
        "UNIQUE (profile_id, position), "
        "FOREIGN KEY (profile_id) REFERENCES tunnel_profiles(id) "
        "ON DELETE CASCADE, "
        "CHECK ((kind = 'dynamic' AND target_host IS NULL "
        "AND target_port IS NULL) OR (kind IN ('local', 'remote') "
        "AND target_host IS NOT NULL AND target_port IS NOT NULL)))")
    conn.execute(
        "CREATE INDEX tunnel_rules_profile_idx "
        "ON tunnel_rules (profile_id, position)")


_MIGRATIONS = {
    1: _create_schema_v1,
    2: _migrate_v1_to_v2,
    3: _migrate_v2_to_v3,
    4: _migrate_v3_to_v4,
    5: _migrate_v4_to_v5,
    6: _migrate_v5_to_v6,
    7: _migrate_v6_to_v7,
}


def _readonly_connect(path: Path, busy_timeout_ms: int):
    uri = path.absolute().as_uri() + "?mode=ro"
    conn = sqlite3.connect(
        uri, uri=True, timeout=max(busy_timeout_ms, 0) / 1000.0,
        isolation_level=None)
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return conn


def _is_verified_backup(path: Path, version: int) -> bool:
    """Verify the backup read-only because Storage.open could migrate it."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    conn = None
    try:
        conn = _readonly_connect(path, 200)
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return integrity == [("ok",)] and row is not None \
            and row[0] == str(version)
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


class _BackupDeadlineExceeded(Exception):
    pass


def _unlink_private_tmp(tmp: Path) -> None:
    for candidate in (tmp, Path(f"{tmp}-wal"), Path(f"{tmp}-shm"),
                      Path(f"{tmp}-journal")):
        try:
            candidate.unlink(missing_ok=True)
        except OSError as exc:
            _LOG.warning("Backup temporary cleanup failed errno=%s", exc.errno)


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _snapshot_to_temp(source: Path, tmp: Path, version: int,
                      busy_timeout_ms: int,
                      checkpoint: Callable[[], None] | None = None) -> None:
    deadline = time.monotonic() + max(busy_timeout_ms, 50) / 1000.0
    src = None
    dst = None
    try:
        src = _readonly_connect(source, busy_timeout_ms)
        dst = sqlite3.connect(
            tmp, timeout=max(busy_timeout_ms, 0) / 1000.0,
            isolation_level=None)
        dst.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        dst.execute("PRAGMA journal_mode = DELETE")

        def progress(_status, _remaining, _total):
            if checkpoint is not None:
                checkpoint()
            if time.monotonic() > deadline:
                raise _BackupDeadlineExceeded()

        last_error = None
        for _attempt in range(3):
            try:
                src.backup(dst, pages=500, sleep=0.01, progress=progress)
                last_error = None
                break
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or time.monotonic() >= deadline:
                    raise
                last_error = exc
                time.sleep(0.02)
        if last_error is not None:
            raise last_error
        # The published backup must be self-contained even if the source uses WAL.
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.close()
        dst = None
        src.close()
        src = None
        leftover_sidecars = [
            suffix for suffix in ("-wal", "-shm", "-journal")
            if Path(f"{tmp}{suffix}").exists()
        ]
        if leftover_sidecars:
            raise MigrationError(
                f"Снимок {tmp.name} оставил журнальные sidecar файлы "
                f"{leftover_sidecars}; публикация остановлена.")
        if not _is_verified_backup(tmp, version):
            raise MigrationError(
                f"Снимок перед миграцией не прошёл проверку целостности "
                f"или версии (ожидалась v{version}).")
        _fsync_file(tmp)
    except _BackupDeadlineExceeded as exc:
        raise DatabaseBusyError(
            f"Таймаут создания снимка {source} (БД занята).") from exc
    except sqlite3.DatabaseError as exc:
        if _is_busy_error(exc):
            raise DatabaseBusyError(
                f"БД занята при создании снимка {source}.",
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None)) from exc
        raise MigrationError(
            f"Не удалось создать резервный снимок {source}; "
            f"миграция не выполнена ({exc}).") from exc
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()


def _backup_database(path: Path, version: int,
                     busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> Path:
    """Capture the pre-migration snapshot without overwriting a competing backup."""
    primary = path.with_name(f"{path.name}.v{version}.bak")
    for _round in range(5):
        candidate = primary
        try:
            primary.lstat()
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError as exc:
            raise MigrationError(
                f"Не удалось проверить путь резервной копии {primary}: {exc}"
            ) from exc

        if exists:
            if not _is_verified_backup(primary, version):
                raise MigrationError(
                    f"Резервная копия {primary} уже существует и не является "
                    f"подтверждённым снимком v{version}; миграция остановлена.")
            candidate = path.with_name(
                f"{primary.name}.retry-{uuid4().hex}")

        tmp = path.with_name(f".{candidate.name}.{uuid4().hex}.tmp")
        fd = None
        created_tmp = False
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_RDWR
                         | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            fd = None
            created_tmp = True
            _snapshot_to_temp(path, tmp, version, busy_timeout_ms)
            os.link(tmp, candidate)
            os.unlink(tmp)
            created_tmp = False
            _fsync_dir(path.parent)
            return candidate
        except FileExistsError:
            continue
        except (DatabaseBusyError, MigrationError):
            raise
        except OSError as exc:
            raise MigrationError(
                f"Не удалось опубликовать резервную копию {candidate} "
                f"(место/право/файловая система): {exc}") from exc
        finally:
            if fd is not None:
                os.close(fd)
            if created_tmp:
                _unlink_private_tmp(tmp)
    raise MigrationError(
        f"Не удалось занять уникальное имя резервной копии для {path}.")


def _server_from_row(row, hop_ids=()) -> Server:
    return Server(
        id=row[0], name=row[1], host=row[2], port=row[3], username=row[4],
        auth_method=AuthMethod(row[5]), key_path=row[6], folder_id=row[7],
        note=row[8], color=row[9], initial_sftp_path=row[10],
        environment=row[11], favorite=bool(row[12]), hop_ids=hop_ids)


def _snapshot_from_row(row) -> SessionSnapshot:
    return _server_from_row(row, ()).snapshot()


def _read_route_for_owner(conn, server_id: str) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT position, hop_server_id FROM server_hops "
        "WHERE server_id = ? ORDER BY position", (server_id,)).fetchall()
    if [r[0] for r in rows] != list(range(len(rows))):
        raise ValidationError(
            f"route: пропуск позиции в маршруте {server_id}",
            code="route_position_gap", params={"owner": server_id})
    if len(rows) > MAX_ROUTE_HOPS:
        raise ValidationError(
            f"route: число hop больше {MAX_ROUTE_HOPS}",
            code="route_too_many_hops",
            params={"owner": server_id, "limit": MAX_ROUTE_HOPS})
    return tuple(r[1] for r in rows)


def _read_route_map(conn) -> dict[str, tuple[str, ...]]:
    owners = [r[0] for r in conn.execute(
        "SELECT DISTINCT server_id FROM server_hops").fetchall()]
    return {owner: _read_route_for_owner(conn, owner) for owner in owners}


def _rule_from_row(row) -> TunnelRule:
    return TunnelRule(
        id=row[0], kind=TunnelKind(row[1]), family=AddressFamily(row[2]),
        bind_address=row[3], bind_port=row[4],
        target_host=row[5], target_port=row[6])


def _read_tunnel_profiles(conn, server_id: str) -> list[TunnelProfile]:
    profiles = []
    rows = conn.execute(
        "SELECT id, name, autostart, external_bind_approved "
        "FROM tunnel_profiles WHERE server_id = ? ORDER BY rowid",
        (server_id,)).fetchall()
    for pid, name, autostart, ext_bind in rows:
        rule_rows = conn.execute(
            "SELECT position, id, kind, family, bind_address, bind_port, "
            "target_host, target_port FROM tunnel_rules "
            "WHERE profile_id = ? ORDER BY position", (pid,)).fetchall()
        if [r[0] for r in rule_rows] != list(range(len(rule_rows))):
            raise ValidationError(
                f"tunnel_rules: пропуск позиции в профиле {pid}",
                code="tunnel_position_gap", params={"profile": pid})
        rules = tuple(_rule_from_row(r[1:]) for r in rule_rows)
        profiles.append(TunnelProfile(
            id=pid, server_id=server_id, name=name,
            autostart=bool(autostart),
            external_bind_approved=bool(ext_bind),
            allow_inactive_external=True,
            rules=rules))
    return profiles


def _parse_version_value(raw) -> int:
    if not isinstance(raw, str) or not raw.isdigit():
        raise StorageError(f"Некорректное значение версии схемы: {raw!r}")
    value = int(raw)
    if value < 1:
        raise StorageError(f"Неподдерживаемая версия схемы: {value}")
    return value


def _check_schema_tables(conn: sqlite3.Connection, version: int) -> None:
    required = {"folders", "servers"}
    if version >= 4:
        required.add("settings")
    if version >= 6:
        required.add("remote_upload_temps")
    if version >= 7:
        required.update(("server_hops", "tunnel_profiles", "tunnel_rules"))
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not required <= tables:
        raise StorageError(f"Incomplete schema v{version}: {sorted(required - tables)}")


class Storage:
    """A Storage instance owns one SQLite connection and stays on its creating thread."""

    def __init__(self, conn: sqlite3.Connection, path: Path):
        self._conn = conn
        self.path = path
        self._in_transaction = False
        self._immediate_transaction = False

    @classmethod
    def open(cls, path, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS,
             initialize: bool = True) -> "Storage":
        if isinstance(busy_timeout_ms, bool) \
                or not isinstance(busy_timeout_ms, int) or busy_timeout_ms < 0:
            raise ValueError(
                "busy_timeout_ms: ожидается неотрицательное целое число")
        path = Path(path)
        started = time.monotonic()
        timeout_s = busy_timeout_ms / 1000.0
        conn = None
        try:
            existed = path.exists()
            if initialize:
                if not existed:
                    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                _protect_database_files(path, create=not existed)
                conn = sqlite3.connect(path, timeout=timeout_s)
            else:
                _protect_database_files(path, create=False)
                conn = sqlite3.connect(path.absolute().as_uri() + "?mode=rw",
                                       uri=True, timeout=timeout_s)
            conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        except OSError as exc:
            _log_db_error("open", exc)
            raise
        except sqlite3.DatabaseError as exc:
            _log_db_error("open", exc)
            if conn is not None:
                conn.close()
            if _is_busy_error(exc):
                raise DatabaseBusyError(
                    f"База данных занята ({path}): {exc}",
                    sqlite_errorcode=getattr(exc, "sqlite_errorcode", None)
                ) from exc
            raise StorageError(
                f"База данных повреждена или не является SQLite "
                f"({path}): {exc}. Файл не изменён; удалите его сами, "
                f"если уверены.") from exc
        try:
            if initialize:
                result_conn = cls._ensure_schema(conn, path, existed, busy_timeout_ms)
            else:
                _, row = cls._read_version_row(conn)
                if row is None or _parse_version_value(row[0]) != SCHEMA_VERSION:
                    raise UnsupportedSchemaError("Catalog operation requires the current schema")
                _check_schema_tables(conn, SCHEMA_VERSION)
                result_conn = conn
        except Exception as exc:
            _log_db_error("schema", exc)
            conn.close()
            raise
        _LOG.debug("Database opened schema=%d created=%s elapsed_ms=%.1f",
                   SCHEMA_VERSION, not existed, (time.monotonic() - started) * 1000)
        return cls(result_conn, path)

    @staticmethod
    def _read_version_row(conn):
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'meta'").fetchone() is not None
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone() if has_meta else None
        return has_meta, row

    @staticmethod
    def _ensure_schema(conn, path, existed, busy_timeout_ms):
        try:
            has_meta, row = Storage._read_version_row(conn)
            if row is not None:
                version = _parse_version_value(row[0])
                if version > SCHEMA_VERSION:
                    raise UnsupportedSchemaError(
                        f"БД {path} имеет версию схемы {version}, "
                        f"поддерживается {SCHEMA_VERSION}. Обновите "
                        f"приложение; файл не изменён.")
                _check_schema_tables(conn, version)
                if version == SCHEMA_VERSION:
                    return conn
            elif has_meta:
                raise StorageError(
                    f"В таблице meta нет schema_version ({path}); БД не изменена.")
        except sqlite3.DatabaseError as exc:
            if _is_busy_error(exc):
                raise DatabaseBusyError(
                    f"БД занята при чтении версии схемы ({path}).",
                    sqlite_errorcode=getattr(exc, "sqlite_errorcode", None)
                ) from exc
            raise StorageError(
                f"Не удалось прочитать служебные данные схемы ({path}): "
                f"{exc}. БД не изменена.") from exc

        conn.close()
        writer = None
        try:
            writer = sqlite3.connect(
                path, timeout=busy_timeout_ms / 1000.0, isolation_level=None)
            writer.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            writer.execute("PRAGMA foreign_keys = ON")
            while True:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    has_meta, row = Storage._read_version_row(writer)
                    if row is None:
                        if has_meta:
                            raise StorageError(
                                f"В таблице meta нет schema_version ({path}).")
                        foreign_tables = writer.execute(
                            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                            "LIMIT 1").fetchone()
                        if foreign_tables is not None:
                            raise StorageError(
                                f"Файл {path} существует, но не содержит схему "
                                f"{APP_NAME}. Создание поверх не выполнено — "
                                f"проверьте путь.")
                        for v in range(1, SCHEMA_VERSION + 1):
                            _MIGRATIONS[v](writer)
                            writer.execute(
                                "UPDATE meta SET value = ? "
                                "WHERE key = 'schema_version'", (str(v),))
                        writer.commit()
                        break
                    version = _parse_version_value(row[0])
                    if version > SCHEMA_VERSION:
                        raise UnsupportedSchemaError(
                            f"БД {path} имеет версию схемы {version}, "
                            f"поддерживается {SCHEMA_VERSION}. Файл не изменён.")
                    _check_schema_tables(writer, version)
                    if version == SCHEMA_VERSION:
                        writer.commit()
                        break
                    # BEGIN IMMEDIATE excludes writers between the separate reader's snapshot and the schema change.
                    _LOG.debug("Migration backup started schema=%d", version)
                    _backup_database(path, version, busy_timeout_ms)
                    _LOG.info("Migration backup verified schema=%d", version)
                    _MIGRATIONS[version + 1](writer)
                    writer.execute(
                        "UPDATE meta SET value = ? "
                        "WHERE key = 'schema_version'",
                        (str(version + 1),))
                    writer.commit()
                    _LOG.info("Migration committed schema=%d", version + 1)
                except Exception as exc:
                    if writer.in_transaction:
                        writer.rollback()
                    if isinstance(exc, StorageError):
                        raise
                    if _is_busy_error(exc):
                        raise DatabaseBusyError(
                            f"БД занята при миграции {path}: {exc}",
                            sqlite_errorcode=getattr(
                                exc, "sqlite_errorcode", None)) from exc
                    if isinstance(exc, sqlite3.DatabaseError):
                        raise MigrationError(
                            f"Ошибка миграции {path}: {exc}. "
                            f"Изменения текущего шага откачены.") from exc
                    raise
            writer.isolation_level = ""
            return writer
        except sqlite3.DatabaseError as exc:
            if writer is not None:
                writer.close()
            if _is_busy_error(exc):
                raise DatabaseBusyError(
                    f"БД занята при миграции {path}: {exc}",
                    sqlite_errorcode=getattr(exc, "sqlite_errorcode", None)
                ) from exc
            raise MigrationError(
                f"Ошибка миграции {path}: {exc}. БД не изменена.") from exc
        except Exception:
            if writer is not None:
                writer.close()
            raise

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StorageError("Соединение закрыто.")
        return self._conn

    @contextmanager
    def transaction(self, *, immediate: bool = False):
        conn = self._require_conn()
        if self._in_transaction or conn.in_transaction:
            raise StorageError(
                "Вложенные транзакции не поддерживаются: завершите "
                "внешнюю транзакцию прежде, чем открывать новую.")
        self._in_transaction = True
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            self._immediate_transaction = immediate
            try:
                yield self
            except BaseException:
                conn.rollback()
                _LOG.debug("Transaction rolled back")
                raise
            try:
                conn.commit()
            except BaseException:
                conn.rollback()
                _LOG.debug("Transaction rolled back")
                raise
        except Exception as exc:
            _log_db_error("transaction", exc)
            raise
        finally:
            # Reset transaction state even if committing or rolling back raises.
            self._in_transaction = False
            self._immediate_transaction = False

    @contextmanager
    def _write_scope(self):
        conn = self._require_conn()
        if self._in_transaction or conn.in_transaction:
            yield self
            return
        with self.transaction(immediate=True):
            yield self

    @contextmanager
    def _read_scope(self):
        conn = self._require_conn()
        if self._in_transaction or conn.in_transaction:
            yield self
            return
        conn.execute("BEGIN")
        try:
            yield self
        finally:
            if conn.in_transaction:
                conn.rollback()

    def backup_before_catalog_import(self, checkpoint: Callable[[], None] | None = None) -> Path:
        """A separate reader captures committed WAL pages while this connection holds the writer lock."""
        if not self._immediate_transaction:
            raise StorageError("Catalog backup requires BEGIN IMMEDIATE")
        candidate = self.path.with_name(f"{self.path.name}.import-{uuid4().hex}.bak")
        tmp = candidate.with_name(f".{candidate.name}.tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            _snapshot_to_temp(self.path, tmp, self.schema_version, self.busy_timeout_ms,
                              checkpoint)
            if checkpoint is not None:
                checkpoint()
            os.link(tmp, candidate)
            _fsync_dir(self.path.parent)
            _LOG.info("Catalog backup completed")
            return candidate
        finally:
            _unlink_private_tmp(tmp)

    def check_catalog_import_integrity(self) -> None:
        if self._require_conn().execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise StorageError("Foreign key violation after catalog import")

    @property
    def schema_version(self) -> int:
        row = self._require_conn().execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return int(row[0])

    @property
    def busy_timeout_ms(self) -> int:
        row = self._require_conn().execute(
            "PRAGMA busy_timeout").fetchone()
        return int(row[0])

    def plan_upload_temp(self, identifier, scope, basename) -> None:
        self._require_conn().execute(
            "INSERT INTO remote_upload_temps VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', NULL)",
            (identifier, *scope, basename))

    def update_upload_temp(self, identifier, state, metadata) -> None:
        result = self._require_conn().execute(
            "UPDATE remote_upload_temps SET state = ?, metadata = ? WHERE id = ?",
            (state, metadata, identifier))
        if result.rowcount != 1:
            raise StorageError("Remote upload registry entry is missing")

    def retire_upload_temp(self, identifier) -> None:
        self._require_conn().execute("DELETE FROM remote_upload_temps WHERE id = ?", (identifier,))

    def upload_temp(self, identifier, scope):
        return self._require_conn().execute(
            "SELECT id, basename, state, metadata FROM remote_upload_temps "
            "WHERE id = ? AND profile = ? AND host = ? AND port = ? "
            "AND account = ? AND host_key = ? AND directory = ?", (identifier, *scope)).fetchone()

    def upload_temps(self, scope, limit):
        return self._require_conn().execute(
            "SELECT id, basename, state, metadata FROM remote_upload_temps "
            "WHERE profile = ? AND host = ? AND port = ? "
            "AND account = ? AND host_key = ? AND directory = ? "
            "ORDER BY state = 'owned' DESC, rowid LIMIT ?", (*scope, limit)).fetchall()

    def get_settings(self) -> dict[str, str]:
        rows = self._require_conn().execute(
            "SELECT key, value FROM settings").fetchall()
        return dict(rows)

    def replace_settings(self, values: dict[str, str]) -> None:
        if not isinstance(values, dict) \
                or any(not isinstance(key, str) or not key
                       or not isinstance(value, str)
                       for key, value in values.items()):
            raise TypeError("settings: expected non-empty str keys and str values")
        conn = self._require_conn()
        conn.execute("DELETE FROM settings")
        conn.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            sorted(values.items()))

    def replace_owner_settings(self, owner: str,
                               values: dict[str, str], *,
                               ui_keys: frozenset[str] | None = None) -> None:
        if not isinstance(values, dict) \
                or any(not isinstance(key, str) or not key
                       or not isinstance(value, str)
                       for key, value in values.items()):
            raise TypeError("settings: expected non-empty str keys and str values")
        if any(is_secret_setting_key(key) for key in values):
            raise ValueError(
                "settings: секретоподобные ключи не допускаются в settings")
        if owner == "ui":
            keys = UI_SETTING_KEYS if ui_keys is None else ui_keys
            if not set(values) <= keys <= UI_SETTING_KEYS:
                raise ValueError("settings: ключ вне области владения UI")
            keys_to_replace = tuple(sorted(keys))
        elif owner == "editor":
            if any(not key.startswith(EDITOR_SETTING_PREFIX) for key in values):
                raise ValueError(
                    "settings: ключ редактора обязан начинаться с editor_")
        else:
            raise ValueError(f"settings: неизвестный владелец {owner!r}")

        conn = self._require_conn()
        with self._write_scope():
            if owner == "ui":
                placeholders = ", ".join("?" for _ in keys_to_replace)
                conn.execute(
                    f"DELETE FROM settings WHERE key IN ({placeholders})",
                    keys_to_replace)
            else:
                conn.execute(
                    "DELETE FROM settings WHERE substr(key, 1, ?) = ?",
                    (len(EDITOR_SETTING_PREFIX), EDITOR_SETTING_PREFIX))
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?)",
                sorted(values.items()))
            legacy_secret_keys = [
                r[0] for r in conn.execute(
                    "SELECT key FROM settings").fetchall()
                if is_secret_setting_key(r[0])
            ]
            if legacy_secret_keys:
                conn.executemany(
                    "DELETE FROM settings WHERE key = ?",
                    [(key,) for key in legacy_secret_keys])

    def add_folder(self, folder: Folder) -> None:
        if not isinstance(folder, Folder):
            raise TypeError("folder: ожидается Folder")
        try:
            self._require_conn().execute(
                "INSERT INTO folders (id, name, parent_id) "
                "VALUES (?, ?, ?)",
                (folder.id, folder.name, folder.parent_id))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Папка не сохранена: {exc}") from exc

    def add_server(self, server: Server) -> None:
        if not isinstance(server, Server):
            raise TypeError("server: ожидается Server")
        columns = ", ".join(_SERVER_COLUMNS)
        placeholders = ", ".join("?" for _ in _SERVER_COLUMNS)
        try:
            self._require_conn().execute(
                f"INSERT INTO servers ({columns}) VALUES ({placeholders})",
                (server.id, server.name, server.host, server.port,
                 server.username, server.auth_method.value, server.key_path,
                 server.folder_id, server.note, server.color,
                 server.initial_sftp_path, server.environment,
                 int(server.favorite)))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Сервер не сохранён: {exc}") from exc

    def get_server(self, server_id: str) -> Server | None:
        # Read the server and route in one snapshot so a concurrent commit cannot bypass the route guard.
        with self._read_scope():
            conn = self._require_conn()
            row = conn.execute(
                _SERVERS_SELECT + " WHERE id = ?", (server_id,)).fetchone()
            if row is None:
                return None
            return _server_from_row(
                row, _read_route_for_owner(conn, server_id))

    def list_servers(self) -> list[Server]:
        with self._read_scope():
            conn = self._require_conn()
            rows = conn.execute(
                _SERVERS_SELECT + " ORDER BY name").fetchall()
            route_map = _read_route_map(conn)
            return [_server_from_row(r, route_map.get(r[0], ()))
                    for r in rows]

    def list_folders(self) -> list[Folder]:
        rows = self._require_conn().execute(
            "SELECT id, name, parent_id FROM folders ORDER BY name"
        ).fetchall()
        return [Folder(id=r[0], name=r[1], parent_id=r[2]) for r in rows]

    def get_folder(self, folder_id: str) -> Folder | None:
        row = self._require_conn().execute(
            "SELECT id, name, parent_id FROM folders WHERE id = ?",
            (folder_id,)).fetchone()
        if row is None:
            return None
        return Folder(id=row[0], name=row[1], parent_id=row[2])

    def child_folders(self, folder_id: str | None) -> list[Folder]:
        rows = self._require_conn().execute(
            "SELECT id, name, parent_id FROM folders WHERE parent_id IS ? "
            "ORDER BY name", (folder_id,)).fetchall()
        return [Folder(id=r[0], name=r[1], parent_id=r[2]) for r in rows]

    def servers_in_folder(self, folder_id: str | None) -> list[Server]:
        with self._read_scope():
            conn = self._require_conn()
            rows = conn.execute(
                _SERVERS_SELECT + " WHERE folder_id IS ? ORDER BY name",
                (folder_id,)).fetchall()
            route_map = _read_route_map(conn)
            return [_server_from_row(r, route_map.get(r[0], ()))
                    for r in rows]

    def descendant_folder_ids(self, folder_id: str) -> list[str]:
        rows = self._require_conn().execute(
            "WITH RECURSIVE sub(id, depth) AS ("
            "SELECT id, 1 FROM folders WHERE parent_id = ? "
            "UNION ALL "
            "SELECT f.id, s.depth + 1 FROM folders f "
            "JOIN sub s ON f.parent_id = s.id"
            ") SELECT id FROM sub ORDER BY depth DESC",
            (folder_id,)).fetchall()
        return [r[0] for r in rows]

    def update_folder_parent(self, folder_id: str,
                             new_parent_id: str | None) -> None:
        try:
            cur = self._require_conn().execute(
                "UPDATE folders SET parent_id = ? WHERE id = ?",
                (new_parent_id, folder_id))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Папка не перемещена: {exc}") from exc
        if cur.rowcount == 0:
            raise StorageError(f"Папка не найдена: {folder_id}")

    def move_servers_to_folder(self, from_folder_id: str,
                               to_folder_id: str | None) -> None:
        try:
            self._require_conn().execute(
                "UPDATE servers SET folder_id = ? WHERE folder_id = ?",
                (to_folder_id, from_folder_id))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Серверы не перенесены: {exc}") from exc

    def delete_folder(self, folder_id: str) -> None:
        try:
            cur = self._require_conn().execute(
                "DELETE FROM folders WHERE id = ?", (folder_id,))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Папка не удалена: {exc}") from exc
        if cur.rowcount == 0:
            raise StorageError(f"Папка не найдена: {folder_id}")

    def update_folder_name(self, folder_id: str, name: str) -> None:
        cur = self._require_conn().execute(
            "UPDATE folders SET name = ? WHERE id = ?", (name, folder_id))
        if cur.rowcount == 0:
            raise StorageError(f"Папка не найдена: {folder_id}")

    def delete_server(self, server_id: str, *,
                      delete_profiles: bool = False) -> None:
        """Caller owns the transaction and must first check route dependencies."""
        self.prepare_servers_for_deletion(
            (server_id,), delete_profiles=delete_profiles)
        cur = self._require_conn().execute(
            "DELETE FROM servers WHERE id = ?", (server_id,))
        if cur.rowcount == 0:
            raise StorageError(f"Сервер не найден: {server_id}")

    def prepare_servers_for_deletion(self, server_ids,
                                     *, delete_profiles: bool = False) -> None:
        if not isinstance(delete_profiles, bool):
            raise TypeError("delete_profiles: ожидается bool")
        ids = tuple(sorted(set(server_ids)))
        if not ids:
            return
        conn = self._require_conn()
        ph = ", ".join("?" for _ in ids)
        incoming = conn.execute(
            f"SELECT DISTINCT server_id, hop_server_id FROM server_hops "
            f"WHERE hop_server_id IN ({ph}) AND server_id NOT IN ({ph})",
            (*ids, *ids)).fetchall()
        if incoming:
            raise StorageError(
                "Сервер используется как hop в другом маршруте; "
                "удаление запрещено без переназначения маршрута")
        has_profiles = conn.execute(
            f"SELECT 1 FROM tunnel_profiles WHERE server_id IN ({ph}) LIMIT 1",
            ids).fetchone() is not None
        if has_profiles and not delete_profiles:
            raise StorageError(
                "На сервере есть профили туннелей; удаление профилей "
                "требует явного параметра delete_profiles=True")
        conn.execute(
            f"DELETE FROM server_hops WHERE server_id IN ({ph})", ids)
        if has_profiles and delete_profiles:
            conn.execute(
                f"DELETE FROM tunnel_rules WHERE profile_id IN "
                f"(SELECT id FROM tunnel_profiles WHERE server_id IN ({ph}))",
                ids)
            conn.execute(
                f"DELETE FROM tunnel_profiles WHERE server_id IN ({ph})", ids)

    def get_route_hop_ids(self, server_id: str) -> tuple[str, ...]:
        return _read_route_for_owner(self._require_conn(), server_id)

    def set_route(self, server_id: str, hop_ids) -> None:
        if isinstance(hop_ids, (str, bytes)):
            raise ValidationError(
                "hop_ids: ожидается последовательность ID",
                code="route_hops_type", params={"owner": server_id})
        try:
            items = tuple(hop_ids)
        except TypeError as exc:
            raise ValidationError(
                "hop_ids: ожидается последовательность ID",
                code="route_hops_type", params={"owner": server_id}) from exc
        self.set_routes({server_id: items})

    def set_routes(self, updates: dict) -> None:
        if not isinstance(updates, dict):
            raise TypeError("updates: ожидается dict")
        conn = self._require_conn()
        with self._write_scope():
            all_ids = {r[0] for r in conn.execute(
                "SELECT id FROM servers").fetchall()}
            candidate = _read_route_map(conn)
            for owner, hops in updates.items():
                if not isinstance(owner, str) or owner not in all_ids:
                    raise ValidationError(
                        f"route: владелец маршрута {owner!r} не найден",
                        code="route_missing_owner",
                        params={"owner": owner})
                if isinstance(hops, (str, bytes)) \
                        or not hasattr(hops, "__iter__"):
                    raise ValidationError(
                        "route hops: ожидается последовательность ID",
                        code="route_hops_type", params={"owner": owner})
                candidate[owner] = tuple(hops)
            validate_route_graph(candidate, all_ids)
            try:
                for owner in updates:
                    hop_tuple = candidate[owner]
                    conn.execute(
                        "DELETE FROM server_hops WHERE server_id = ?",
                        (owner,))
                    conn.executemany(
                        "INSERT INTO server_hops "
                        "(server_id, position, hop_server_id) "
                        "VALUES (?, ?, ?)",
                        [(owner, pos, hop)
                         for pos, hop in enumerate(hop_tuple)])
            except sqlite3.IntegrityError as exc:
                raise StorageError(f"Маршрут не сохранён: {exc}") from exc

    def _insert_tunnel_rules(self, profile: TunnelProfile) -> None:
        conn = self._require_conn()
        conn.executemany(
            "INSERT INTO tunnel_rules (id, profile_id, position, kind, "
            "family, bind_address, bind_port, target_host, target_port) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(rule.id, profile.id, pos, rule.kind.value,
              rule.family.value, rule.bind_address, rule.bind_port,
              rule.target_host, rule.target_port)
             for pos, rule in enumerate(profile.rules)])

    def add_tunnel_profile(self, profile: TunnelProfile) -> None:
        if not isinstance(profile, TunnelProfile):
            raise TypeError("profile: ожидается TunnelProfile")
        conn = self._require_conn()
        with self._write_scope():
            if conn.execute("SELECT 1 FROM servers WHERE id = ?",
                            (profile.server_id,)).fetchone() is None:
                raise StorageError(
                    f"Сервер профиля туннеля не найден: {profile.server_id}")
            count = conn.execute(
                "SELECT COUNT(*) FROM tunnel_profiles WHERE server_id = ?",
                (profile.server_id,)).fetchone()[0]
            if count >= MAX_TUNNEL_PROFILES_PER_SERVER:
                raise ValidationError(
                    f"profiles: не более {MAX_TUNNEL_PROFILES_PER_SERVER} "
                    "профилей туннелей на сервер",
                    code="tunnel_profile_limit",
                    params={"limit": MAX_TUNNEL_PROFILES_PER_SERVER})
            try:
                conn.execute(
                    "INSERT INTO tunnel_profiles (id, server_id, name, "
                    "autostart, external_bind_approved) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (profile.id, profile.server_id, profile.name,
                     int(profile.autostart),
                     int(profile.external_bind_approved)))
                self._insert_tunnel_rules(profile)
            except sqlite3.IntegrityError as exc:
                raise StorageError(f"Профиль туннеля не сохранён: {exc}") from exc

    def update_tunnel_profile(self, profile: TunnelProfile) -> None:
        if not isinstance(profile, TunnelProfile):
            raise TypeError("profile: ожидается TunnelProfile")
        conn = self._require_conn()
        with self._write_scope():
            row = conn.execute(
                "SELECT server_id FROM tunnel_profiles WHERE id = ?",
                (profile.id,)).fetchone()
            if row is None or row[0] != profile.server_id:
                raise StorageError(
                    f"Профиль туннеля не найден или смена сервера запрещена: "
                    f"{profile.id}")
            try:
                conn.execute(
                    "UPDATE tunnel_profiles SET name = ?, autostart = ?, "
                    "external_bind_approved = ? WHERE id = ?",
                    (profile.name, int(profile.autostart),
                     int(profile.external_bind_approved), profile.id))
                conn.execute(
                    "DELETE FROM tunnel_rules WHERE profile_id = ?",
                    (profile.id,))
                self._insert_tunnel_rules(profile)
            except sqlite3.IntegrityError as exc:
                raise StorageError(
                    f"Профиль туннеля не обновлён: {exc}") from exc

    def delete_tunnel_profile(self, profile_id: str) -> None:
        conn = self._require_conn()
        with self._write_scope():
            conn.execute(
                "DELETE FROM tunnel_rules WHERE profile_id = ?",
                (profile_id,))
            cur = conn.execute(
                "DELETE FROM tunnel_profiles WHERE id = ?", (profile_id,))
            if cur.rowcount == 0:
                raise StorageError(
                    f"Профиль туннеля не найден: {profile_id}")

    def get_tunnel_profile(self, profile_id: str) -> TunnelProfile | None:
        with self._read_scope():
            conn = self._require_conn()
            row = conn.execute(
                "SELECT server_id FROM tunnel_profiles WHERE id = ?",
                (profile_id,)).fetchone()
            if row is None:
                return None
            for profile in _read_tunnel_profiles(conn, row[0]):
                if profile.id == profile_id:
                    return profile
            return None

    def list_tunnel_profiles(self, server_id: str) -> list[TunnelProfile]:
        with self._read_scope():
            return _read_tunnel_profiles(self._require_conn(), server_id)

    def catalog_snapshot(self) -> tuple[list[Folder], list[Server], list[TunnelProfile]]:
        with self._read_scope():
            folders = self.list_folders()
            servers = self.list_servers()
            owners = {row[0] for row in self._require_conn().execute(
                "SELECT DISTINCT server_id FROM tunnel_profiles")}
            if not owners <= {server.id for server in servers}:
                raise StorageError("Orphan tunnel profile in catalog")
            profiles = [profile for server in servers if server.id in owners
                        for profile in self.list_tunnel_profiles(server.id)]
        return folders, servers, profiles

    def autostart_tunnel_ids(self) -> tuple[tuple[str, str], ...]:
        rows = self._require_conn().execute(
            "SELECT server_id, id FROM tunnel_profiles WHERE autostart = 1 "
            "ORDER BY server_id, id")
        return tuple((row[0], row[1]) for row in rows)

    def connection_plan(self, server_id: str, *,
                        include_tunnels: bool = True) -> ConnectionPlan | None:
        with self._read_scope():
            conn = self._require_conn()
            target_row = conn.execute(
                _SERVERS_SELECT + " WHERE id = ?", (server_id,)).fetchone()
            if target_row is None:
                return None
            route_map = _read_route_map(conn)
            all_ids = {r[0] for r in conn.execute(
                "SELECT id FROM servers").fetchall()}
            sub_routes: dict[str, tuple[str, ...]] = {}
            stack = [server_id]
            while stack:
                node = stack.pop()
                if node in sub_routes:
                    continue
                node_hops = route_map.get(node, ())
                sub_routes[node] = node_hops
                stack.extend(node_hops)
            validate_route_graph(sub_routes, all_ids)
            hop_ids = route_map.get(server_id, ())
            needed = (server_id, *hop_ids)
            placeholders = ", ".join("?" for _ in needed)
            rows_by_id = {
                r[0]: r for r in conn.execute(
                    f"{_SERVERS_SELECT} WHERE id IN ({placeholders})",
                    needed).fetchall()
            }
            target_snap = _snapshot_from_row(rows_by_id[server_id])
            hop_snaps = tuple(
                _snapshot_from_row(rows_by_id[h]) for h in hop_ids)
            tunnels = (tuple(_read_tunnel_profiles(conn, server_id))
                       if include_tunnels else ())
            return ConnectionPlan(target=target_snap, hops=hop_snaps,
                                  tunnels=tunnels)

    def update_server(self, server: Server) -> None:
        if not isinstance(server, Server):
            raise TypeError("server: ожидается Server")
        assignments = ", ".join(f"{c} = ?" for c in _SERVER_COLUMNS
                                if c != "id")
        values = tuple(
            server.auth_method.value if c == "auth_method"
            else getattr(server, c)
            for c in _SERVER_COLUMNS if c != "id")
        try:
            cur = self._require_conn().execute(
                f"UPDATE servers SET {assignments} WHERE id = ?",
                values + (server.id,))
        except sqlite3.IntegrityError as exc:
            raise StorageError(f"Сервер не обновлён: {exc}") from exc
        if cur.rowcount == 0:
            raise StorageError(f"Сервер не найден: {server.id}")
