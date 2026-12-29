import hashlib
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from uuid import uuid4

from navskel.catalog_json import MAX_BYTES, CatalogJsonError, catalog_operation, check_cancelled


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _stamp(info: os.stat_result) -> tuple:
    return (*_identity(info), info.st_mode, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink)


def read_source(path: Path, cancel: Event | None = None, *,
                max_bytes: int = MAX_BYTES) -> tuple[bytes, tuple]:
    check_cancelled(cancel)
    selected = path.lstat()
    if not stat.S_ISREG(selected.st_mode):
        raise CatalogJsonError("source_type")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if _stamp(selected) != _stamp(before):
            raise CatalogJsonError("stale_source")
        if before.st_size > max_bytes:
            raise CatalogJsonError("size")
        data = bytearray()
        while len(data) <= max_bytes:
            check_cancelled(cancel)
            chunk = stream.read(min(256 * 1024, max_bytes + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) > max_bytes:
            raise CatalogJsonError("size")
        after = os.fstat(stream.fileno())
        if _stamp(before) != _stamp(after) or _stamp(after) != _stamp(path.lstat()):
            raise CatalogJsonError("stale_source")
        return bytes(data), (_stamp(after), hashlib.sha256(data).digest())


@dataclass(frozen=True)
class ExportDestination:
    path: Path
    directory: tuple[int, int]
    existing: tuple | None

    @property
    def needs_confirmation(self) -> bool:
        return self.existing is not None


@contextmanager
def _directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield fd
    finally:
        os.close(fd)


def _destination_stat(fd: int, name: str):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_destination_type(info, database: Path, directory: tuple, name: str) -> None:
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise CatalogJsonError("destination_type")
    for suffix in ("", "-wal", "-shm", "-journal"):
        protected = database.with_name(database.name + suffix)
        if name == protected.name and directory == _identity(protected.parent.stat()):
            raise CatalogJsonError("destination_type")
        if info is not None:
            try:
                if _identity(info) == _identity(protected.stat()):
                    raise CatalogJsonError("destination_type")
            except FileNotFoundError:
                continue


def inspect_destination(path: Path, database: Path) -> ExportDestination:
    if not path.name:
        raise CatalogJsonError("destination_type")
    with _directory(path.parent) as fd:
        directory = _identity(os.fstat(fd))
        info = _destination_stat(fd, path.name)
        _check_destination_type(info, database, directory, path.name)
        return ExportDestination(path, directory, _stamp(info) if info is not None else None)


@catalog_operation("JSON export")
def publish_export(destination: ExportDestination, database: Path, data: bytes, *,
                   replace_confirmed: bool = False, cancel: Event | None = None) -> bool:
    if destination.needs_confirmation and not replace_confirmed:
        raise CatalogJsonError("overwrite_confirmation")
    check_cancelled(cancel)
    path = destination.path
    with _directory(path.parent) as fd:
        if _identity(os.fstat(fd)) != destination.directory:
            raise CatalogJsonError("stale_destination")
        tmp = f".catalog-export-{uuid4().hex}.tmp"
        writer = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        published = False
        cleaned = True
        try:
            with os.fdopen(writer, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                for offset in range(0, len(data), 256 * 1024):
                    check_cancelled(cancel)
                    stream.write(data[offset:offset + 256 * 1024])
                stream.flush()
                os.fsync(stream.fileno())
            check_cancelled(cancel)
            if _identity(path.parent.stat()) != destination.directory:
                raise CatalogJsonError("stale_destination")
            info = _destination_stat(fd, path.name)
            _check_destination_type(info, database, destination.directory, path.name)
            if (_stamp(info) if info is not None else None) != destination.existing:
                raise CatalogJsonError("stale_destination")
            if destination.needs_confirmation:
                os.replace(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                try:
                    os.link(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    raise CatalogJsonError("stale_destination") from None
            published = True
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass
            except OSError:
                if not published:
                    raise
                cleaned = False
        try:
            os.fsync(fd)
        except OSError:
            return False
    return cleaned
