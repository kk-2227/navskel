from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
import stat
from typing import Callable, Iterator

from navskel.sftp import SftpErrorCode, TreeFailure
from navskel.sftp_transfers import local_transfer_error
from navskel.sftp_walk import TreeWalkError

_DIRECTORY_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def check_absent(parent_fd: int, name: bytes) -> None:
    try:
        os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise TreeWalkError(TreeFailure.NAME_EXISTS, SftpErrorCode.NAME_EXISTS)


def download_target_error(error: OSError) -> TreeWalkError:
    reason = {
        errno.EEXIST: TreeFailure.NAME_EXISTS,
        errno.ENOENT: TreeFailure.PATH_NOT_FOUND,
        errno.ENOTDIR: TreeFailure.DESTINATION_CHANGED,
        errno.ELOOP: TreeFailure.DESTINATION_CHANGED,
        errno.ENOSPC: TreeFailure.NO_SPACE,
        errno.EDQUOT: TreeFailure.NO_SPACE,
        errno.EACCES: TreeFailure.PERMISSION_DENIED,
        errno.EPERM: TreeFailure.PERMISSION_DENIED,
        errno.EROFS: TreeFailure.PERMISSION_DENIED,
        errno.ENAMETOOLONG: TreeFailure.LOCAL_NAME_TOO_LONG,
        errno.EOPNOTSUPP: TreeFailure.PLATFORM,
    }.get(error.errno, TreeFailure.LOCAL_IO)
    return TreeWalkError(reason, local_transfer_error(error).code)


def _identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _mount_id(fd: int) -> int:
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as source:
            for line in source:
                if line.startswith(b"mnt_id:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        raise TreeWalkError(TreeFailure.MOUNT_CHECK) from None
    raise TreeWalkError(TreeFailure.MOUNT_CHECK)


@dataclass(frozen=True, slots=True)
class DownloadDirectory:
    fd: int
    name: bytes
    identity: tuple[int, int, int]
    parent: "DownloadDirectory | None" = None


class DownloadTarget:
    def __init__(self, path: str, check: Callable[[], None]):
        self.components = tuple(os.fsencode(path).strip(b"/").split(b"/")) \
            if path != "/" else ()
        self.check = check
        self.root: DownloadDirectory | None = None
        self.mount_id: int | None = None

    @contextmanager
    def _open_root(self) -> Iterator[int]:
        self.check()
        fd = os.open(b"/", _DIRECTORY_FLAGS)
        try:
            for component in self.components:
                self.check()
                child = os.open(component, _DIRECTORY_FLAGS, dir_fd=fd)
                previous, fd = fd, child
                os.close(previous)
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def open(self) -> Iterator[DownloadDirectory]:
        with self._open_root() as fd:
            self.root = DownloadDirectory(fd, b"", _identity(os.fstat(fd)))
            self.mount_id = _mount_id(fd)
            yield self.root

    def verify(self, directory: DownloadDirectory) -> None:
        """Reject replacement of any current link; writes only use retained fds."""
        try:
            with self._open_root() as fd:
                if _identity(os.fstat(fd)) != self.root.identity \
                        or _mount_id(fd) != self.mount_id:
                    raise TreeWalkError(TreeFailure.DESTINATION_CHANGED)
            while directory.parent is not None:
                self.check()
                info = os.stat(directory.name, dir_fd=directory.parent.fd,
                               follow_symlinks=False)
                if _identity(info) != directory.identity:
                    raise TreeWalkError(TreeFailure.DESTINATION_CHANGED)
                directory = directory.parent
        except (FileNotFoundError, NotADirectoryError):
            raise TreeWalkError(TreeFailure.DESTINATION_CHANGED) from None

    @contextmanager
    def open_child(self, parent: DownloadDirectory, name: bytes) -> Iterator[DownloadDirectory]:
        self.check()
        before = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
        fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent.fd)
        try:
            identity = _identity(os.fstat(fd))
            if identity != _identity(before) or _mount_id(fd) != self.mount_id:
                raise TreeWalkError(TreeFailure.DESTINATION_CHANGED)
            yield DownloadDirectory(fd, name, identity, parent)
        finally:
            os.close(fd)

    @contextmanager
    def open_file(self, parent: DownloadDirectory, name: bytes) -> Iterator[int]:
        self.verify(parent)
        check_absent(parent.fd, name)
        self.check()
        # An unnamed inode cannot be replaced, redirected or left as a .part.
        fd = os.open(b".", os.O_WRONLY | os.O_TMPFILE | os.O_CLOEXEC,
                     0o600, dir_fd=parent.fd)
        try:
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def publish(fd: int, parent: DownloadDirectory, name: bytes) -> None:
        os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=parent.fd, follow_symlinks=True)
