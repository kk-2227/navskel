import errno
import fcntl
import logging
import os
import re
import sqlite3
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from struct import Struct, error as StructError
from typing import TYPE_CHECKING, NamedTuple

from navskel.storage import Storage, StorageError

if TYPE_CHECKING:
    from navskel.sftp_backend import OrphanRemote, RemoteAttributes

_LOG = logging.getLogger(__name__)
_TEMP_NAME = re.compile(rb"\.[^/\x00]+\.part\.([0-9a-f]{32})")
_METADATA = Struct(">QIIII")
MAX_CANDIDATES = 100
_MAX_INSPECTED = 4 * MAX_CANDIDATES


class RemoteScope(NamedTuple):
    profile: str
    host: str
    port: int
    account: str
    host_key: bytes
    directory: bytes


class RegistryError(Exception):
    pass


def temp_identifier(name: bytes) -> str | None:
    match = _TEMP_NAME.fullmatch(name) if len(name) <= 255 else None
    return match[1].decode("ascii") if match else None


def file_metadata(attributes: "RemoteAttributes") -> bytes | None:
    fields = (attributes.st_size, attributes.st_uid, attributes.st_gid,
              attributes.st_mode, attributes.st_mtime)
    if any(value is None for value in fields) or not stat.S_ISREG(fields[3]):
        return None
    try:
        return _METADATA.pack(*fields)
    except (ValueError, OverflowError, TypeError, StructError):
        return None


@dataclass(frozen=True)
class OrphanCandidate:
    name: bytes
    metadata: bytes

    @property
    def size(self) -> int:
        return _METADATA.unpack(self.metadata)[0]

    @property
    def modified(self) -> int:
        return _METADATA.unpack(self.metadata)[-1]


@dataclass(frozen=True)
class OrphanListing:
    candidates: tuple[OrphanCandidate, ...]
    limited: bool = False
    active: bool = False
    unverified: bool = False


@dataclass(frozen=True)
class OrphanRemoval:
    removed: int = 0
    skipped: int = 0
    failed: int = 0
    uncertain: int = 0


@contextmanager
def _storage(path: Path):
    try:
        with Storage.open(path, busy_timeout_ms=250) as storage:
            yield storage
    except (sqlite3.Error, StorageError) as error:
        raise RegistryError() from error


class UploadRegistry:
    def __init__(self, path: Path):
        self.path = path
        self.locks = path.with_name(path.name + ".upload-locks")

    @contextmanager
    def _lease(self, identifier: str):
        try:
            self.locks.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = self.locks / identifier
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        except OSError as error:
            raise RegistryError() from error
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
            except OSError as error:
                raise RegistryError() from error
            else:
                yield lock_path
        finally:
            os.close(fd)

    @staticmethod
    def _retire(storage, identifier, lock_path):
        with storage.transaction():
            storage.retire_upload_temp(identifier)
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            _LOG.warning("Could not remove retired upload lease")

    def plan(self, scope: RemoteScope, basename: bytes):
        identifier = temp_identifier(basename)
        if identifier is None:
            raise RegistryError()
        return _UploadTemp(self, scope, basename, identifier)

    def discover(self, sftp: "OrphanRemote", scope: RemoteScope, current) -> OrphanListing:
        current()
        self._check_directory(sftp, scope.directory)
        candidates = []
        active = unverified = False
        with _storage(self.path) as storage:
            rows = storage.upload_temps(scope, _MAX_INSPECTED + 1)
            for identifier, name, _, _ in rows[:_MAX_INSPECTED]:
                current()
                if temp_identifier(name) != identifier:
                    unverified = True
                    continue
                with self._lease(identifier) as lock:
                    if lock is None:
                        active = True
                        continue
                    entry = storage.upload_temp(identifier, scope)
                    if entry is None:
                        continue
                    _, name, state, expected = entry
                    path = self._child(scope.directory, name)
                    observed = self._observe(sftp, path)
                    if observed is None:
                        self._retire(storage, identifier, lock)
                    elif state == "owned" and expected is not None and observed == expected:
                        candidates.append(OrphanCandidate(name, expected))
                        if len(candidates) == MAX_CANDIDATES:
                            return OrphanListing(tuple(candidates), True, active, unverified)
                    else:
                        unverified = True
        return OrphanListing(tuple(candidates), len(rows) > _MAX_INSPECTED, active, unverified)

    def remove(self, sftp: "OrphanRemote", scope: RemoteScope, candidates,
               current, connection_error):
        removed = skipped = failed = uncertain = 0
        with _storage(self.path) as storage:
            for index, candidate in enumerate(candidates):
                accounted = False
                identifier = temp_identifier(candidate.name)
                if identifier is None:
                    skipped += 1
                    continue
                try:
                    current()
                    with self._lease(identifier) as lock:
                        if lock is None:
                            skipped += 1
                            continue
                        entry = storage.upload_temp(identifier, scope)
                        if entry != (identifier, candidate.name, "owned", candidate.metadata):
                            skipped += 1
                            continue
                        self._check_directory(sftp, scope.directory)
                        path = self._child(scope.directory, candidate.name)
                        observed = self._observe(sftp, path)
                        if observed != candidate.metadata:
                            if observed is None:
                                self._retire(storage, identifier, lock)
                            skipped += 1
                            continue
                        with storage.transaction():
                            storage.update_upload_temp(identifier, "removing", candidate.metadata)
                        try:
                            current()
                        except Exception as error:
                            with storage.transaction():
                                storage.update_upload_temp(identifier, "owned", candidate.metadata)
                            return OrphanRemoval(removed, skipped + len(candidates) - index,
                                                 failed, uncertain), error
                        try:
                            sftp.remove(path)
                        except Exception as error:
                            if connection_error(error):
                                uncertain += 1
                                return OrphanRemoval(removed, skipped,
                                                     failed + len(candidates) - index - 1,
                                                     uncertain), error
                            with storage.transaction():
                                storage.update_upload_temp(identifier, "owned", candidate.metadata)
                            if getattr(error, "errno", None) == errno.ENOENT:
                                skipped += 1
                            else:
                                failed += 1
                        else:
                            removed += 1
                            accounted = True
                            self._retire(storage, identifier, lock)
                except (RegistryError, sqlite3.Error, StorageError):
                    return OrphanRemoval(removed, skipped,
                                         failed + len(candidates) - index - accounted,
                                         uncertain), RegistryError()
                except Exception as error:
                    if connection_error(error):
                        return OrphanRemoval(removed, skipped, failed + len(candidates) - index,
                                             uncertain), error
                    failed += 1
        return OrphanRemoval(removed, skipped, failed, uncertain), None

    @staticmethod
    def _child(directory, name):
        return directory.rstrip(b"/") + b"/" + name

    @staticmethod
    def _check_directory(sftp: "OrphanRemote", directory: bytes):
        info = sftp.lstat(directory)
        if info.st_mode is None or not stat.S_ISDIR(info.st_mode) \
                or sftp.normalize(directory).encode("utf-8") != directory:
            raise OSError(errno.ENOTDIR, "Remote directory changed")

    @staticmethod
    def _observe(sftp: "OrphanRemote", path: bytes) -> bytes | None:
        try:
            info = sftp.lstat(path)
        except OSError as error:
            if error.errno == errno.ENOENT:
                return None
            raise
        # Invalid attributes and a missing path have different meanings.
        return file_metadata(info) or b""


class _UploadTemp:
    def __init__(self, registry, scope, basename, identifier):
        self.registry = registry
        self.scope = scope
        self.basename = basename
        self.identifier = identifier
        self.metadata = None
        self._contexts = None

    def begin(self):
        with ExitStack() as stack:
            self._lock = stack.enter_context(self.registry._lease(self.identifier))
            if self._lock is None:
                raise FileExistsError(errno.EEXIST, "Upload lease already held")
            self._storage = stack.enter_context(_storage(self.registry.path))
            with self._storage.transaction():
                self._storage.plan_upload_temp(self.identifier, self.scope, self.basename)
            self._contexts = stack.pop_all()
        return self

    def record(self, metadata: bytes | None) -> None:
        self._update("owned", metadata)
        self.metadata = metadata

    def publishing(self) -> None:
        self._update("publishing", self.metadata)

    def matches(self, sftp: "OrphanRemote", path) -> bool:
        self.registry._check_directory(sftp, self.scope.directory)
        return self.metadata is not None and self.registry._observe(sftp, path) == self.metadata

    def _update(self, state, metadata):
        try:
            with self._storage.transaction():
                self._storage.update_upload_temp(self.identifier, state, metadata)
        except (sqlite3.Error, StorageError) as error:
            raise RegistryError() from error

    def close(self, *, retire: bool = False) -> None:
        if self._contexts is None:
            return
        try:
            if retire:
                self.registry._retire(self._storage, self.identifier, self._lock)
        except (sqlite3.Error, StorageError):
            _LOG.warning("Could not retire remote upload registry entry")
        finally:
            contexts, self._contexts = self._contexts, None
            try:
                contexts.close()
            except (OSError, sqlite3.Error, StorageError):
                _LOG.warning("Could not release remote upload registry resources")
