from collections import deque
import errno
import inspect
import logging
import os
from struct import unpack_from
from threading import Lock
from typing import Callable
from weakref import WeakValueDictionary

import paramiko
from paramiko.sftp import (
    CMD_ATTRS, CMD_FSTAT, CMD_OPEN, CMD_STATUS, CMD_WRITE, SFTP_FLAG_CREATE, SFTP_FLAG_EXCL,
    SFTP_FLAG_TRUNC, SFTP_FLAG_WRITE, SFTP_NO_SUCH_FILE, SFTP_OK,
    SFTP_PERMISSION_DENIED, int64,
)
from paramiko.sftp_attr import SFTPAttributes
from paramiko.sftp_client import (
    CMD_CLOSE,
    CMD_HANDLE,
    CMD_NAME,
    CMD_OPENDIR,
    CMD_READDIR,
    Message,
)

from navskel.sftp import SftpErrorCode

REVIEWED_PARAMIKO_VERSIONS = ("3.5.1", "4.0.0", "5.0.0", "5.1.0")
PRIVATE_PARAMIKO_NAMES = frozenset({
    "SFTPClient._request",
    "SFTPAttributes._from_msg",
})
PRIVATE_UPLOAD_PARAMIKO_NAMES = frozenset({
    "SFTPClient._async_request",
    "SFTPClient._read_packet",
    "SFTPClient._lock",
    "SFTPClient._expecting",
})
UPLOAD_WRITE_WINDOW = 512
_UPLOAD_BLOCK_SIZE = 32768
_LOG = logging.getLogger(__name__)
_unsupported_logged = False
_bounded_unavailable_logged = False
_upload_unavailable_logged = False
SftpAttributes = SFTPAttributes


class DirectoryNameDecodeError(Exception):
    pass


class BoundedListingUnavailable(Exception):
    pass


def _signature_matches(target, expected) -> bool:
    try:
        parameters = tuple(inspect.signature(target).parameters.values())
    except (TypeError, ValueError):
        return False
    if tuple(item.name for item in parameters) != expected:
        return False
    if expected and expected[-1] == "args":
        return parameters[-1].kind is inspect.Parameter.VAR_POSITIONAL \
            and all(item.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
                    for item in parameters[:-1])
    return all(item.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
               for item in parameters)


# Bounded listings depend on API shape rather than the upload version allowlist.
def private_listing_supported() -> bool:
    request = getattr(paramiko.SFTPClient, "_request", None)
    from_msg = getattr(SFTPAttributes, "_from_msg", None)
    return request is not None and from_msg is not None \
        and _signature_matches(request, ("self", "t", "args")) \
        and _signature_matches(from_msg, ("msg", "filename", "longname"))


def _listing_refusal_reason() -> tuple[str, str]:
    request = getattr(paramiko.SFTPClient, "_request", None)
    if request is None:
        return "method missing", "_request"
    from_msg = getattr(SFTPAttributes, "_from_msg", None)
    if from_msg is None:
        return "method missing", "_from_msg"
    if not _signature_matches(request, ("self", "t", "args")):
        return "signature mismatch", "_request"
    if not _signature_matches(from_msg, ("msg", "filename", "longname")):
        return "signature mismatch", "_from_msg"
    return "unsupported", "private_listing_supported"


def _log_unsupported_once(reason: str, check: str) -> None:
    global _unsupported_logged
    if not _unsupported_logged:
        _LOG.warning(
            "Raw Paramiko listing adapter unavailable (reason=%s, check=%s, paramiko_version=%s); "
            "using public fallback",
            reason, check, getattr(paramiko, "__version__", None))
        _unsupported_logged = True


def _log_bounded_unavailable_once(reason: str, check: str) -> None:
    global _bounded_unavailable_logged
    if not _bounded_unavailable_logged:
        _LOG.warning(
            "Paramiko bounded listing unavailable (reason=%s, check=%s, paramiko_version=%s); "
            "refusing bounded listing without listdir_attr fallback",
            reason, check, getattr(paramiko, "__version__", None))
        _bounded_unavailable_logged = True


class _PrivateDirectory:
    def __init__(self, sftp, path, *, bounded=False):
        self._sftp = sftp
        self._path = path
        self._handle = None
        self._entries = deque()
        self._closed = False
        self._bounded = bounded

    def __iter__(self):
        return self

    def __next__(self):
        empty_packets = 0
        while not self._entries:
            if self._closed or not self._read_packet():
                raise StopIteration
            if self._bounded and not self._entries:
                empty_packets += 1
                if empty_packets > 2:
                    raise paramiko.SFTPError("Repeated empty directory packets")
        return self._entries.popleft()

    def _read_packet(self) -> bool:
        if self._handle is None:
            response_type, message = self._sftp._request(CMD_OPENDIR, self._path)
            if response_type != CMD_HANDLE:
                raise paramiko.SFTPError("Expected handle")
            self._handle = message.get_string()
        try:
            response_type, message = self._sftp._request(
                CMD_READDIR, self._handle)
        except EOFError:
            self.close()
            return False
        if response_type != CMD_NAME:
            raise paramiko.SFTPError("Expected name response")
        count = message.get_int()
        # Even empty filename/longname and attributes require three uint32s.
        if self._bounded and (not count or count > len(message.get_remainder()) // 12):
            raise paramiko.SFTPError("Invalid directory entry count")
        for _index in range(count):
            raw_filename = message.get_string()
            message.get_string()
            attr = SFTPAttributes._from_msg(message)
            if raw_filename not in (b".", b".."):
                self._entries.append((attr, raw_filename))
        return True

    def close(self, *, remote=True) -> None:
        if self._closed:
            return
        self._closed = True
        handle = self._handle
        self._handle = None
        self._entries.clear()
        if remote and handle is not None:
            self._sftp._request(CMD_CLOSE, handle)


class _PublicDirectory:
    def __init__(self, sftp, path):
        self._sftp = sftp
        self._path = path
        self._entries = None

    def __iter__(self):
        return self

    def __next__(self):
        if self._entries is None:
            try:
                attributes = self._sftp.listdir_attr(self._path)
                self._entries = deque(
                    (attr, attr.filename.encode("utf-8")) for attr in attributes)
            except (UnicodeDecodeError, UnicodeEncodeError):
                raise DirectoryNameDecodeError(
                    "Directory contains a name that Paramiko cannot decode") from None
        if not self._entries:
            raise StopIteration
        return self._entries.popleft()

    def close(self, *, remote=True) -> None:
        self._entries = ()


class ParamikoDirectory:
    def __new__(cls, sftp, path, *, bounded=False):
        if private_listing_supported():
            return _PrivateDirectory(sftp, path, bounded=bounded)
        if bounded:
            # The public APIs either buffer the full listing or cannot close an abandoned handle.
            reason, check = _listing_refusal_reason()
            _log_bounded_unavailable_once(reason, check)
            raise BoundedListingUnavailable()
        reason, check = _listing_refusal_reason()
        _log_unsupported_once(reason, check)
        return _PublicDirectory(sftp, path)


class VerifiedUploadUnavailable(Exception):
    pass


class UploadProtocolError(paramiko.SSHException):
    """The channel cannot be reused after an unconfirmed upload exchange."""


class UploadStatusError(OSError):
    pass


def _upload_gate_failure(sftp) -> tuple[str, str] | None:
    if getattr(paramiko, "__version__", None) not in REVIEWED_PARAMIKO_VERSIONS:
        return "version not in the reviewed list", "__version__"
    if not isinstance(sftp, paramiko.SFTPClient):
        return "not an SFTPClient", "type(sftp)"
    if not _signature_matches(getattr(sftp, "_async_request", None),
                              ("fileobj", "t", "args")):
        return "signature mismatch", "_async_request"
    if not _signature_matches(getattr(sftp, "_read_packet", None), ()):
        return "signature mismatch", "_read_packet"
    if not isinstance(getattr(sftp, "_lock", None), Lock):
        return "structure or type mismatch", "_lock"
    if not isinstance(getattr(sftp, "_expecting", None), WeakValueDictionary):
        return "structure or type mismatch", "_expecting"
    return None


def _log_upload_unavailable_once(reason: str, check: str) -> None:
    global _upload_unavailable_logged
    if not _upload_unavailable_logged:
        _LOG.warning(
            "Verified SFTP upload unavailable (reason=%s, check=%s, paramiko_version=%s, "
            "reviewed_versions=%s)",
            reason, check, getattr(paramiko, "__version__", None), REVIEWED_PARAMIKO_VERSIONS)
        _upload_unavailable_logged = True


def verified_upload_opener(sftp: paramiko.SFTPClient) -> Callable[[bytes], "ParamikoUpload"]:
    failure = _upload_gate_failure(sftp)
    if failure is not None:
        reason, check = failure
        _log_upload_unavailable_once(reason, check)
        raise VerifiedUploadUnavailable()
    return lambda path: ParamikoUpload(sftp, path)


def _sftp_string(data: bytes, start: int) -> tuple[bytes, int]:
    if len(data) - start < 4:
        raise UploadProtocolError("Truncated SFTP string length")
    size, = unpack_from(">I", data, start)
    start += 4
    end = start + size
    if end > len(data):
        raise UploadProtocolError("Truncated SFTP string")
    return data[start:end], end


def _status_error(data: bytes) -> UploadStatusError | None:
    if len(data) < 4:
        raise UploadProtocolError("Missing SFTP status code")
    code, = unpack_from(">I", data)
    text, end = _sftp_string(data, 4)
    _language, end = _sftp_string(data, end)
    if end != len(data):
        raise UploadProtocolError("Unexpected fields in SFTP status")
    if code == SFTP_OK:
        return None
    number = {SFTP_NO_SUCH_FILE: errno.ENOENT,
              SFTP_PERMISSION_DENIED: errno.EACCES}.get(code)
    return UploadStatusError(number, text.decode("utf-8", errors="replace"))


class ParamikoUpload:
    def __init__(self, sftp: paramiko.SFTPClient, path: bytes):
        self._sftp = sftp
        self._pending: set[int] = set()
        self._offset = 0
        self._handle: bytes | None = None
        self._write_error: UploadStatusError | None = None
        with sftp._lock:
            if sftp._expecting:
                raise UploadProtocolError("SFTP channel has outstanding requests before upload")
        self._send(CMD_OPEN, path, SFTP_FLAG_WRITE | SFTP_FLAG_CREATE
                   | SFTP_FLAG_TRUNC | SFTP_FLAG_EXCL, SFTPAttributes())
        kind, data = self._receive()
        if kind == CMD_STATUS and (error := _status_error(data)) is not None:
            raise error
        if kind != CMD_HANDLE:
            raise UploadProtocolError("Expected SFTP upload handle")
        handle, end = _sftp_string(data, 0)
        if len(handle) > 256 or end != len(data):
            raise UploadProtocolError("Invalid SFTP upload handle")
        self._handle = handle

    def _send(self, kind: int, *args: bytes | int | SFTPAttributes) -> None:
        try:
            request = self._sftp._async_request(self, kind, *args)
        except (EOFError, TimeoutError, paramiko.SSHException):
            raise
        except OSError as error:
            raise ConnectionError("Could not send SFTP upload request") from error
        except Exception as error:
            raise UploadProtocolError("Could not submit SFTP upload request") from error
        self._pending.add(request)

    def _receive(self) -> tuple[int, bytes]:
        try:
            kind, data = self._sftp._read_packet()
        except (EOFError, TimeoutError, paramiko.SSHException):
            raise
        except OSError as error:
            raise ConnectionError("Could not read SFTP upload reply") from error
        except Exception as error:
            raise UploadProtocolError("Could not read SFTP upload reply") from error
        if len(data) < 4:
            raise UploadProtocolError("Missing SFTP upload reply ID")
        request, = unpack_from(">I", data)
        with self._sftp._lock:
            expecting = self._sftp._expecting
            if request not in self._pending or expecting.get(request) is not self:
                raise UploadProtocolError("Unexpected SFTP upload reply ID")
            del expecting[request]
        self._pending.remove(request)
        return kind, data[4:]

    def _receive_status(self) -> UploadStatusError | None:
        kind, data = self._receive()
        if kind != CMD_STATUS:
            raise UploadProtocolError("Expected SFTP upload status")
        return _status_error(data)

    def _acknowledge_write(self) -> None:
        if (error := self._receive_status()) is not None:
            self._write_error = error
            raise error

    def write(self, data: bytes) -> int:
        if self._handle is None:
            raise ValueError("Upload handle is closed")
        if self._write_error is not None:
            raise self._write_error
        if len(self._pending) >= UPLOAD_WRITE_WINDOW:
            self._acknowledge_write()
        block = data[:_UPLOAD_BLOCK_SIZE]
        self._send(CMD_WRITE, self._handle, int64(self._offset), block)
        self._offset += len(block)
        return len(block)

    def flush(self) -> None:
        # Drain every submitted WRITE because there is no local write buffer.
        if self._write_error is not None:
            raise self._write_error
        while self._pending:
            self._acknowledge_write()

    def ownership_attributes(self) -> SFTPAttributes | None:
        """Read attributes of the exclusive handle with no WRITEs in flight."""
        if self._handle is None or self._pending:
            raise UploadProtocolError("Upload ownership check requires an idle handle")
        self._send(CMD_FSTAT, self._handle)
        kind, data = self._receive()
        if kind == CMD_STATUS and _status_error(data) is not None:
            return None
        if kind != CMD_ATTRS or len(data) < 4:
            raise UploadProtocolError("Expected SFTP upload attributes")
        flags, = unpack_from(">I", data)
        # Ownership requires all four standard SFTP v3 attribute groups.
        if flags & 0x0F != 0x0F:
            return None
        if len(data) < 32 or (flags == 0x0F and len(data) != 32):
            raise UploadProtocolError("Invalid SFTP upload attributes")
        info = SFTPAttributes()
        (info.st_size, info.st_uid, info.st_gid, info.st_mode,
         info.st_atime, info.st_mtime) = unpack_from(">QIIIII", data, 4)
        return info

    def close(self) -> None:
        if self._handle is None:
            raise ValueError("Upload handle is closed")
        if self._write_error is not None:
            raise self._write_error
        if self._pending:
            raise UploadProtocolError("Cannot close upload with unverified WRITEs")
        self._close_handle()

    def abort(self, observe=None) -> None:
        # Rejected WRITE replies still permit cleanup; missing or malformed replies do not.
        if self._handle is None:
            return
        while self._pending:
            self._receive_status()
        if observe is not None:
            observe(self.ownership_attributes())
        self._close_handle()

    def _close_handle(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            self._send(CMD_CLOSE, handle)
            if (error := self._receive_status()) is not None:
                raise error


_CONNECTION_ERRNOS = frozenset({
    errno.EBADF, errno.ECONNABORTED, errno.ECONNRESET, errno.EHOSTUNREACH,
    errno.ENETDOWN, errno.ENETRESET, errno.ENETUNREACH, errno.ENOTCONN,
    errno.EPIPE, errno.ESHUTDOWN, errno.ETIMEDOUT,
})


class BackendSftpError(Exception):
    pass


class BackendChannelError(Exception):
    pass


def _neutral_client_error(error: Exception) -> Exception:
    if isinstance(error, paramiko.SFTPError):
        return BackendSftpError(str(error))
    return BackendChannelError(str(error))


def transfer_connection_error(error: Exception, sftp=None, transport=None
                              ) -> SftpErrorCode | None:
    if isinstance(error, UploadStatusError):
        return None
    number = getattr(error, "errno", None)
    if isinstance(error, TimeoutError) or number == errno.ETIMEDOUT:
        return SftpErrorCode.TIMEOUT
    if isinstance(error, (EOFError, ConnectionError)) or number in _CONNECTION_ERRNOS:
        return SftpErrorCode.NETWORK
    if number is not None:
        # A specific server status remains known if the channel then drops.
        return None
    if ParamikoFileBackend(sftp, transport).is_closed():
        return SftpErrorCode.NETWORK
    if isinstance(error, (paramiko.SSHException, BackendChannelError)):
        return SftpErrorCode.PROTOCOL
    return None


class _BoundaryDirectory:
    def __init__(self, managed):
        self._managed = managed

    def __iter__(self):
        return self

    def __next__(self):
        try:
            return next(self._managed)
        except (paramiko.SFTPError, paramiko.SSHException) as error:
            raise _neutral_client_error(error) from None

    def close(self, *, remote: bool = True) -> None:
        try:
            self._managed.close(remote=remote)
        except (paramiko.SFTPError, paramiko.SSHException) as error:
            raise _neutral_client_error(error) from None


class ParamikoFileBackend:
    def __init__(self, sftp, transport=None):
        self._client = sftp
        self._transport = transport

    @staticmethod
    def _invoke(func, *args):
        try:
            return func(*args)
        except (paramiko.SFTPError, paramiko.SSHException) as error:
            raise _neutral_client_error(error) from None

    def lstat(self, path):
        return self._invoke(self._client.lstat, path)

    def stat(self, path):
        return self._invoke(self._client.stat, path)

    def normalize(self, path):
        return self._invoke(self._client.normalize, path)

    def mkdir(self, path) -> None:
        self._invoke(self._client.mkdir, path)

    def rename(self, oldpath, newpath) -> None:
        self._invoke(self._client.rename, oldpath, newpath)

    def remove(self, path) -> None:
        self._invoke(self._client.remove, path)

    def rmdir(self, path) -> None:
        self._invoke(self._client.rmdir, path)

    def open(self, path, mode: str):
        return self._invoke(self._client.open, path, mode)

    def open_read(self, path):
        return self.open(path, "rb")

    def listdir_attr(self, path):
        return self._invoke(self._client.listdir_attr, path)

    def open_directory(self, path):
        from navskel.sftp_listing import ManagedDirectory
        return _BoundaryDirectory(
            self._invoke(ManagedDirectory, self._client, path))

    def is_closed(self) -> bool:
        sftp, transport = self._client, self._transport
        get_channel = getattr(sftp, "get_channel", None)
        channel = get_channel() if get_channel is not None else None
        return bool(getattr(channel, "closed", False) or (
            transport is not None and not transport.is_active()))

    def connection_error(self, error: Exception) -> SftpErrorCode | None:
        return transfer_connection_error(error, self._client, self._transport)


def remote_file_backend(sftp, transport=None) -> ParamikoFileBackend:
    return ParamikoFileBackend(sftp, transport)
