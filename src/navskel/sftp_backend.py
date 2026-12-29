from __future__ import annotations

from typing import Callable, Iterator, Protocol, runtime_checkable

from navskel.sftp import SftpEntry, SftpErrorCode
from navskel.paramiko_compat import (
    BackendChannelError,
    BackendSftpError,
    BoundedListingUnavailable,
    DirectoryNameDecodeError,
    ParamikoDirectory,
    ParamikoFileBackend,
    UPLOAD_WRITE_WINDOW,
    UploadStatusError,
    VerifiedUploadUnavailable,
    remote_file_backend,
    transfer_connection_error,
    verified_upload_opener,
)


class RemoteAttributes(Protocol):
    st_size: int | None
    st_uid: int | None
    st_gid: int | None
    st_mode: int | None
    st_atime: int | None
    st_mtime: int | None


@runtime_checkable
class ConfirmedUpload(Protocol):
    """One worker owns the exclusive handle and must confirm pending writes before a successful close."""

    def write(self, data: bytes) -> int:
        ...

    def flush(self) -> None:
        ...

    def ownership_attributes(self) -> RemoteAttributes | None:
        ...

    def close(self) -> None:
        ...

    def abort(self, observe: Callable[[RemoteAttributes | None], None] | None = None) -> None:
        ...


UploadOpener = Callable[[bytes], ConfirmedUpload]


class RemoteReadHandle(Protocol):
    def read(self, size: int = -1) -> bytes:
        ...

    def seek(self, offset: int) -> object:
        ...

    def readv(self, chunks, max_concurrent_prefetch_requests=None) -> Iterator[bytes]:
        ...

    def stat(self) -> RemoteAttributes:
        ...

    def close(self) -> None:
        ...


@runtime_checkable
class RemoteDirectory(Protocol):
    def __iter__(self) -> Iterator[SftpEntry]:
        ...

    def __next__(self) -> SftpEntry:
        ...

    def close(self, *, remote: bool = True) -> None:
        ...


class OrphanRemote(Protocol):
    def lstat(self, path) -> RemoteAttributes:
        ...

    def normalize(self, path) -> str:
        ...

    def remove(self, path) -> None:
        ...


@runtime_checkable
class RemoteFileBackend(Protocol):
    def lstat(self, path) -> RemoteAttributes:
        ...

    def stat(self, path) -> RemoteAttributes:
        ...

    def normalize(self, path) -> str:
        ...

    def mkdir(self, path) -> None:
        ...

    def rename(self, oldpath, newpath) -> None:
        ...

    def remove(self, path) -> None:
        ...

    def rmdir(self, path) -> None:
        ...

    def open(self, path, mode: str) -> RemoteReadHandle:
        ...

    def open_read(self, path) -> RemoteReadHandle:
        ...

    def listdir_attr(self, path):
        ...

    def open_directory(self, path) -> RemoteDirectory:
        ...

    def is_closed(self) -> bool:
        ...

    def connection_error(self, error: Exception) -> SftpErrorCode | None:
        ...


__all__ = [
    "BackendChannelError",
    "BackendSftpError",
    "BoundedListingUnavailable",
    "ConfirmedUpload",
    "DirectoryNameDecodeError",
    "OrphanRemote",
    "ParamikoDirectory",
    "ParamikoFileBackend",
    "RemoteAttributes",
    "RemoteDirectory",
    "RemoteFileBackend",
    "RemoteReadHandle",
    "UPLOAD_WRITE_WINDOW",
    "UploadOpener",
    "UploadStatusError",
    "VerifiedUploadUnavailable",
    "remote_file_backend",
    "transfer_connection_error",
    "verified_upload_opener",
]
