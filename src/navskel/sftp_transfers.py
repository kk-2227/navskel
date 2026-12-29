import ctypes
from dataclasses import dataclass
import errno
import logging
import os
import stat
import time
from unicodedata import normalize
from uuid import uuid4

from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    TransferDirection,
    TransferKind,
    TransferProgress,
    TransferRequest,
    TransferResult,
    TransferState,
    make_sftp_error,
)
from navskel.sftp_operations import (
    remote_child_path,
    validate_operation_parent,
    validate_remote_component,
    validate_remote_name,
)

TRANSFER_BLOCK_SIZE = 32768
TRANSFER_PUBLISH_INTERVAL = 0.1
TRANSFER_READV_BATCH = 64
SPEED_WINDOW_SECONDS = 1.5
SPEED_MIN_SPAN_SECONDS = 0.5
TEMP_PREFIX_MAX_BYTES = 216
TEMP_CREATE_ATTEMPTS = 3
_RENAME_NOREPLACE = 1
_HARDLINK_UNSUPPORTED = frozenset({
    errno.EPERM,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
    errno.EMLINK,
})
_LOG = logging.getLogger(__name__)


def temporary_transfer_name(raw_name: bytes) -> bytes:
    prefix = raw_name[:TEMP_PREFIX_MAX_BYTES]
    try:
        raw_name.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        while prefix:
            try:
                prefix.decode("utf-8")
                break
            except UnicodeDecodeError:
                prefix = prefix[:-1]
    return b"." + prefix + b".part." + uuid4().hex.encode("ascii")


def _rename_noreplace(directory_fd: int, source: bytes, target: bytes) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError:
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP)) from None
    renameat2.argtypes = [
        ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    if renameat2(directory_fd, source, directory_fd, target,
                 _RENAME_NOREPLACE) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))


@dataclass(eq=False)
class LocalSource:
    fd: int
    directory_fd: int
    size: int
    initial_info: os.stat_result

    def read(self, size: int) -> bytes:
        try:
            return os.read(self.fd, size)
        except OSError as error:
            raise local_transfer_error(error) from error

    def verify(self, name: bytes) -> None:
        try:
            current = os.stat(name, dir_fd=self.directory_fd, follow_symlinks=False)
        except OSError as error:
            raise local_transfer_error(error) from error
        initial = self.initial_info
        if not stat.S_ISREG(current.st_mode):
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns,
                current.st_ctime_ns) != (initial.st_dev, initial.st_ino, initial.st_size,
                                         initial.st_mtime_ns, initial.st_ctime_ns):
            raise make_sftp_error(SftpErrorCode.SOURCE_CHANGED)

    def close(self) -> None:
        for fd in (self.fd, self.directory_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        self.fd = -1
        self.directory_fd = -1


@dataclass(eq=False)
class LocalTarget:
    fd: int
    directory_fd: int
    raw_name: bytes
    temp_name: bytes
    size: int = 0
    published: bool = False

    def write(self, data: bytes) -> int:
        return os.write(self.fd, data)

    def publish(self) -> None:
        if self.published:
            return
        try:
            os.link(self.temp_name, self.raw_name,
                    src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd,
                    follow_symlinks=False)
        except OSError as error:
            if error.errno not in _HARDLINK_UNSUPPORTED:
                raise local_transfer_error(error) from None
            try:
                _rename_noreplace(self.directory_fd, self.temp_name, self.raw_name)
            except OSError as rename_error:
                raise local_transfer_error(rename_error) from None
            self.published = True
            return
        self.published = True
        try:
            os.unlink(self.temp_name, dir_fd=self.directory_fd)
        except OSError:
            _LOG.warning("Local temporary transfer cleanup failed after publication")

    def close(self, *, remove_partial: bool) -> bool:
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = -1
        if not remove_partial and not self.published:
            self.publish()
        removed = True
        if remove_partial:
            try:
                os.unlink(self.temp_name, dir_fd=self.directory_fd)
            except FileNotFoundError:
                pass
            except OSError:
                removed = False
        try:
            os.close(self.directory_fd)
        except OSError:
            pass
        self.directory_fd = -1
        return removed


def transfer_error_result(request: TransferRequest, error: SftpError, *,
                          transferred: int = 0, total: int = 0) -> TransferResult:
    return TransferResult(
        request.session_id, request.generation_id, request.transfer_id,
        request.owner_id, request.navigation_generation, request.direction,
        TransferState.FAILED, transferred, total, error)


def validate_transfer_request(request: TransferRequest) -> TransferRequest:
    if not isinstance(request, TransferRequest):
        raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
    for value in (request.session_id, request.transfer_id, request.owner_id):
        if not isinstance(value, str) or not value:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
    for value in (request.generation_id, request.navigation_generation):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
    if not isinstance(request.direction, TransferDirection):
        raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
    if not isinstance(request.kind, TransferKind):
        raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
    validate_operation_parent(request.parent_path)
    validate_remote_component(request.raw_name)
    if not isinstance(request.local_path, str) \
            or not os.path.isabs(request.local_path) or "\x00" in request.local_path:
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    try:
        local_bytes = os.fsencode(request.local_path)
    except UnicodeEncodeError:
        raise make_sftp_error(SftpErrorCode.INVALID_PATH) from None
    if request.kind is TransferKind.RECURSIVE_UPLOAD:
        if request.direction is not TransferDirection.UPLOAD:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        components = local_bytes.rstrip(b"/")[1:].split(b"/")
        if any(name in (b"", b".", b"..") for name in components):
            raise make_sftp_error(SftpErrorCode.INVALID_PATH)
        if components[-1] != request.raw_name:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
        try:
            validate_remote_name(request.raw_name.decode("utf-8"))
            request.parent_path.encode("utf-8")
        except UnicodeError:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME) from None
    elif request.kind is TransferKind.RECURSIVE_DOWNLOAD:
        if request.direction is not TransferDirection.DOWNLOAD:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        components = local_bytes.rstrip(b"/")[1:].split(b"/")
        if local_bytes != b"/" and (
                local_bytes.startswith(b"//")
                or any(name in (b"", b".", b"..") for name in components)):
            raise make_sftp_error(SftpErrorCode.INVALID_PATH)
        try:
            request.parent_path.encode("utf-8")
        except UnicodeError:
            raise make_sftp_error(SftpErrorCode.INVALID_PATH) from None
    elif request.direction is TransferDirection.UPLOAD:
        if os.path.basename(local_bytes) != request.raw_name:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
    elif not os.path.basename(local_bytes.rstrip(b"/")):
        raise make_sftp_error(SftpErrorCode.INVALID_PATH)
    remote_child_path(request.parent_path, request.raw_name)
    return request


def prepare_transfer_batch(requests: tuple[TransferRequest, ...]
                           ) -> tuple[tuple[TransferRequest, ...],
                                      tuple[bytes, bytes] | None]:
    if requests and requests[0].direction is TransferDirection.UPLOAD:
        requests = tuple(sorted(requests, key=lambda request: request.raw_name))
    names: dict[str, bytes] = {}
    for request in requests:
        raw_name = request.raw_name
        text = raw_name.decode("utf-8", errors="surrogateescape")
        key = normalize("NFC", normalize("NFC", text).casefold())
        if key in names:
            return (), (names[key], raw_name)
        names[key] = raw_name
    return requests, None


def local_transfer_error(error: OSError) -> SftpError:
    if error.errno in (errno.ENOSPC, errno.EDQUOT):
        return make_sftp_error(SftpErrorCode.LOCAL_NO_SPACE)
    if error.errno == errno.EEXIST:
        return make_sftp_error(SftpErrorCode.NAME_EXISTS)
    if error.errno in (errno.ENOENT, errno.ENOTDIR):
        return make_sftp_error(SftpErrorCode.PATH_NOT_FOUND)
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return make_sftp_error(SftpErrorCode.PERMISSION_DENIED)
    if error.errno in (errno.ELOOP, errno.EMLINK):
        return make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
    return make_sftp_error(SftpErrorCode.TRANSFER_FAILED)


def open_upload_source(request: TransferRequest) -> LocalSource:
    directory_fd = -1
    fd = -1
    try:
        local = os.fsencode(request.local_path)
        parent = os.path.dirname(local) or b"/"
        directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        fd = os.open(request.raw_name,
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     dir_fd=directory_fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        return LocalSource(fd, directory_fd, info.st_size, info)
    except SftpError:
        for current in (fd, directory_fd):
            if current >= 0:
                try:
                    os.close(current)
                except OSError:
                    pass
        raise
    except OSError as error:
        for current in (fd, directory_fd):
            if current >= 0:
                try:
                    os.close(current)
                except OSError:
                    pass
        raise local_transfer_error(error) from None


def open_download_target(request: TransferRequest) -> LocalTarget:
    directory_fd = -1
    fd = -1
    temp_name = None
    try:
        directory_fd = os.open(os.fsencode(request.local_path),
                               os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.stat(request.raw_name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise make_sftp_error(SftpErrorCode.NAME_EXISTS)
        for _attempt in range(TEMP_CREATE_ATTEMPTS):
            temp_name = temporary_transfer_name(request.raw_name)
            try:
                fd = os.open(temp_name,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                             | os.O_CLOEXEC,
                             0o600, dir_fd=directory_fd)
                break
            except FileExistsError:
                continue
        else:
            raise make_sftp_error(SftpErrorCode.NAME_EXISTS)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        return LocalTarget(fd, directory_fd, request.raw_name, temp_name)
    except SftpError:
        if fd >= 0 and temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=directory_fd)
            except OSError:
                pass
        for current in (fd, directory_fd):
            if current >= 0:
                try:
                    os.close(current)
                except OSError:
                    pass
        raise
    except OSError as error:
        if fd >= 0 and temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=directory_fd)
            except OSError:
                pass
        for current in (fd, directory_fd):
            if current >= 0:
                try:
                    os.close(current)
                except OSError:
                    pass
        raise local_transfer_error(error) from None


def write_all(writer, data: bytes, cancel_check=None) -> None:
    offset = 0
    while offset < len(data):
        if cancel_check is not None:
            cancel_check()
        written = writer(data[offset:])
        if cancel_check is not None:
            cancel_check()
        if written is None:
            written = len(data) - offset
        if isinstance(written, bool) or not isinstance(written, int) \
                or written <= 0 or written > len(data) - offset:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        offset += written


def copy_blocks(reader, writer, source_size: int, progress=None,
                cancel_check=None, *, limit_to_size: bool = False) -> int:
    transferred = 0
    while not limit_to_size or transferred < source_size:
        if cancel_check is not None:
            cancel_check()
        read_size = min(TRANSFER_BLOCK_SIZE, source_size - transferred) \
            if limit_to_size else TRANSFER_BLOCK_SIZE
        data = reader.read(read_size)
        if cancel_check is not None:
            cancel_check()
        if not isinstance(data, bytes):
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        if not data:
            break
        write_all(writer, data, cancel_check)
        transferred += len(data)
        if progress is not None:
            progress(transferred, source_size)
    if transferred != source_size:
        raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
    return transferred


def copy_download_blocks(reader, writer, source_size: int, progress=None,
                         cancel_check=None) -> int:
    transferred = 0
    while transferred < source_size:
        if cancel_check is not None:
            cancel_check()
        chunks = []
        offset = transferred
        while offset < source_size and len(chunks) < TRANSFER_READV_BATCH:
            size = min(TRANSFER_BLOCK_SIZE, source_size - offset)
            chunks.append((offset, size))
            offset += size
        for (expected_offset, expected_size), data in zip(
                chunks, reader.readv(
                    chunks, max_concurrent_prefetch_requests=TRANSFER_READV_BATCH)):
            if cancel_check is not None:
                cancel_check()
            if not isinstance(data, bytes) or expected_offset != transferred \
                    or len(data) != expected_size:
                raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
            write_all(writer, data, cancel_check)
            transferred += len(data)
            if progress is not None:
                progress(transferred, source_size)
    if transferred != source_size:
        raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
    return transferred


class TransferProgressFactory:
    def __init__(self, request: TransferRequest, *, clock=time.monotonic,
                 window: float = SPEED_WINDOW_SECONDS,
                 min_span: float = SPEED_MIN_SPAN_SECONDS) -> None:
        self.request = request
        self.clock = clock
        self.started = clock()
        self._window = window
        self._min_span = min_span
        self._samples: list[tuple[float, int]] = []

    def snapshot(self, state: TransferState, transferred: int,
                 total: int) -> TransferProgress:
        now = self.clock()
        self._samples.append((now, transferred))
        # A sample older than the rate window can anchor its left edge.
        while len(self._samples) > 2 \
                and now - self._samples[1][0] > self._window:
            self._samples.pop(0)
        first_time, first_bytes = self._samples[0]
        speed = None
        elapsed = now - first_time
        if elapsed >= self._min_span and transferred >= first_bytes:
            speed = (transferred - first_bytes) / elapsed
        return TransferProgress(
            self.request.session_id, self.request.generation_id,
            self.request.transfer_id, self.request.owner_id,
            self.request.navigation_generation, self.request.direction,
            state, transferred, total, speed)
