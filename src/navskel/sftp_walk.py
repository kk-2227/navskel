import errno
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from typing import BinaryIO, Callable, Iterator
from unicodedata import normalize

from navskel.sftp import SftpError, SftpErrorCode, TreeFailure, TreeSkip
from navskel.sftp_operations import validate_remote_component

MAX_TREE_DEPTH = 100
MAX_TREE_ENTRIES = 100_000
MAX_TREE_PATH_BYTES = 16 * 1024 * 1024
MAX_TREE_KEY_BYTES = 16 * 1024 * 1024
_SUPPORTS_DESCRIPTOR_WALK = (
    os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks and os.scandir in os.supports_fd)


class TreeWalkError(Exception):
    def __init__(self, reason: TreeFailure,
                 code: SftpErrorCode = SftpErrorCode.TRANSFER_FAILED,
                 node: "WalkEntry | None" = None):
        super().__init__(reason.value)
        self.reason = reason
        self.code = code
        self.node = node


@dataclass(eq=False, slots=True)
class WalkEntry:
    path: bytes
    parent: "WalkEntry | None"
    info: os.stat_result | None = None
    blocked: bool = False

    @property
    def name(self) -> bytes:
        return self.path.rsplit(b"/", 1)[-1]

    @property
    def directory(self) -> bool:
        return self.info is not None and stat.S_ISDIR(self.info.st_mode)


def _identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def local_walk_error(error: OSError, node: WalkEntry) -> TreeWalkError:
    if error.errno == errno.ENAMETOOLONG:
        return TreeWalkError(TreeFailure.LOCAL_NAME_TOO_LONG, node=node)
    if error.errno == errno.ENOENT:
        return TreeWalkError(TreeFailure.PATH_NOT_FOUND,
                             SftpErrorCode.PATH_NOT_FOUND, node)
    if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return TreeWalkError(TreeFailure.PERMISSION_DENIED,
                             SftpErrorCode.PERMISSION_DENIED, node)
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
        return TreeWalkError(TreeFailure.SOURCE_TYPE,
                             SftpErrorCode.UNSUPPORTED_TYPE, node)
    return TreeWalkError(TreeFailure.LOCAL_IO, node=node)


def _changed(node: WalkEntry) -> TreeWalkError:
    if node.parent is None:
        reason = TreeFailure.ROOT_CHANGED
    elif node.directory:
        reason = TreeFailure.BRANCH_CHANGED
    else:
        reason = TreeFailure.FILE_CHANGED
    return TreeWalkError(reason, node=node)


def _comparison_key(name: bytes) -> bytes:
    try:
        text = name.decode("utf-8")
    except UnicodeDecodeError:
        return name
    return normalize("NFC", normalize("NFC", text).casefold()).encode("utf-8")


class LocalTree:
    """All descriptors and snapshot entries stay on the calling worker."""

    def __init__(self, path: bytes, check: Callable[[], None],
                 discovered: Callable[[], None],
                 skipped: Callable[[TreeSkip, bool], None],
                 failed: Callable[[TreeWalkError, bool], None]):
        self.components = path.rstrip(b"/")[1:].split(b"/")
        self.check = check
        self.discovered = discovered
        self.skipped = skipped
        self.failed = failed
        self.root = WalkEntry(b"", None)
        self.entries = [self.root]
        self.path_bytes = 0
        self.entry_count = 0
        self.root_fd = -1
        self.mount = -1

    def _checked(self, call, *args, **kwargs):
        self.check()
        result = call(*args, **kwargs)
        self.check()
        return result

    @contextmanager
    def _fd(self, path: bytes, flags: int, parent: int | None = None
            ) -> Iterator[int]:
        self.check()
        fd = os.open(path, flags | os.O_CLOEXEC, dir_fd=parent)
        try:
            self.check()
            yield fd
        finally:
            os.close(fd)

    def _mount_id(self, fd: int, node: WalkEntry) -> int:
        try:
            self.check()
            with open(f"/proc/self/fdinfo/{fd}", "rb") as info:
                self.check()
                for line in info:
                    self.check()
                    if line.startswith(b"mnt_id:"):
                        return int(line.split()[1])
        except (OSError, ValueError, IndexError):
            raise TreeWalkError(TreeFailure.MOUNT_CHECK, node=node) from None
        raise TreeWalkError(TreeFailure.MOUNT_CHECK, node=node)

    @property
    def _directory_flags(self) -> int:
        return os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def _open_absolute_root(self) -> int:
        self.check()
        fd = os.open(b"/", self._directory_flags | os.O_CLOEXEC)
        try:
            for name in self.components:
                before = self._checked(os.stat, name, dir_fd=fd,
                                       follow_symlinks=False)
                if not stat.S_ISDIR(before.st_mode):
                    if self.root.info is not None:
                        raise _changed(self.root)
                    raise TreeWalkError(TreeFailure.SOURCE_TYPE,
                                        SftpErrorCode.UNSUPPORTED_TYPE, self.root)
                self.check()
                child = os.open(name, self._directory_flags | os.O_CLOEXEC,
                                dir_fd=fd)
                try:
                    after = self._checked(os.fstat, child)
                    if _identity(before) != _identity(after):
                        raise _changed(self.root)
                except BaseException:
                    os.close(child)
                    raise
                previous, fd = fd, child
                os.close(previous)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def verify_root(self) -> None:
        try:
            fd = self._open_absolute_root()
            try:
                info = self._checked(os.fstat, fd)
                if _identity(info) != _identity(self.root.info) \
                        or self._mount_id(fd, self.root) != self.mount:
                    raise _changed(self.root)
            finally:
                os.close(fd)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _changed(self.root) from None
            raise local_walk_error(error, self.root) from None

    def _match(self, node: WalkEntry, info: os.stat_result) -> None:
        expected = node.info
        if _identity(info) != _identity(expected) or (
                not node.directory and (info.st_size, info.st_mtime_ns)
                != (expected.st_size, expected.st_mtime_ns)):
            raise _changed(node)

    def _check_mount(self, node: WalkEntry, fd: int) -> bool:
        mount = self._mount_id(fd, node)
        return node.info.st_dev == self.root.info.st_dev and mount == self.mount

    def _add_entry(self, parent: WalkEntry | None, name: bytes,
                   depth: int) -> WalkEntry:
        path = b"/".join((parent.path, name)) if parent and parent.path else name
        if depth > MAX_TREE_DEPTH:
            raise TreeWalkError(TreeFailure.DEPTH_LIMIT)
        if self.entry_count == MAX_TREE_ENTRIES:
            raise TreeWalkError(TreeFailure.ENTRY_LIMIT)
        if self.path_bytes + len(path) > MAX_TREE_PATH_BYTES:
            raise TreeWalkError(TreeFailure.PATH_BUDGET)
        self.entry_count += 1
        self.path_bytes += len(path)
        self.discovered()
        return self.root if parent is None else WalkEntry(path, parent)

    def _children(self, fd: int, parent: WalkEntry, depth: int
                  ) -> tuple[list[WalkEntry], set[WalkEntry]]:
        groups: dict[bytes, WalkEntry] = {}
        collisions: set[WalkEntry] = set()
        children: list[WalkEntry] = []
        key_bytes = 0
        self.check()
        with os.scandir(fd) as iterator:
            while True:
                self.check()
                entry = next(iterator, None)
                self.check()
                if entry is None:
                    break
                name = os.fsencode(entry.name)
                child = self._add_entry(parent, name, depth)
                children.append(child)
                key = _comparison_key(name)
                other = groups.get(key)
                if other is None:
                    key_bytes += len(key)
                    if key_bytes > MAX_TREE_KEY_BYTES:
                        raise TreeWalkError(TreeFailure.KEY_BUDGET)
                    groups[key] = child
                else:
                    collisions.update((other, child))
        children.sort(key=lambda child: child.path)
        self.check()
        return children, collisions

    def _scan_child(self, fd: int, node: WalkEntry, depth: int,
                    collision: bool) -> None:
        name = node.name
        try:
            node.info = self._checked(os.stat, name, dir_fd=fd,
                                      follow_symlinks=False)
        except OSError as error:
            if collision:
                self.skipped(TreeSkip.NAME_COLLISION, True)
            else:
                self.failed(local_walk_error(error, node), True)
            return
        if collision:
            self.skipped(TreeSkip.NAME_COLLISION, node.directory)
            return
        try:
            validate_remote_component(name)
        except SftpError:
            self.skipped(TreeSkip.INVALID_NAME, node.directory)
            return
        if node.directory:
            try:
                name.decode("utf-8")
            except UnicodeDecodeError:
                self.skipped(TreeSkip.NON_UTF8_DIRECTORY, True)
                return
        elif not stat.S_ISREG(node.info.st_mode):
            reason = TreeSkip.SYMLINK if stat.S_ISLNK(node.info.st_mode) \
                else TreeSkip.UNSUPPORTED_TYPE
            self.skipped(reason, False)
            return

        flags = self._directory_flags if node.directory \
            else os.O_PATH | os.O_NOFOLLOW
        try:
            with self._fd(name, flags, fd) as child_fd:
                self._match(node, self._checked(os.fstat, child_fd))
                if not self._check_mount(node, child_fd):
                    self.skipped(TreeSkip.MOUNT_BOUNDARY, node.directory)
                    return
                if node.directory:
                    children, collisions = self._children(child_fd, node, depth + 1)
                    self.entries.append(node)
                    for child in children:
                        self._scan_child(child_fd, child, depth + 1, child in collisions)
                else:
                    self.entries.append(node)
        except TreeWalkError as error:
            if error.node is not node:
                raise
            self.failed(error, node.directory)
        except OSError as error:
            self.failed(local_walk_error(error, node), node.directory)

    def prepare(self) -> None:
        self._add_entry(None, b"", 0)
        if not all(hasattr(os, flag) for flag in (
                "O_PATH", "O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK")) \
                or not _SUPPORTS_DESCRIPTOR_WALK:
            raise TreeWalkError(TreeFailure.PLATFORM,
                                SftpErrorCode.UNSUPPORTED_TYPE, self.root)
        try:
            self.root_fd = self._open_absolute_root()
            self.root.info = self._checked(os.fstat, self.root_fd)
            self.mount = self._mount_id(self.root_fd, self.root)
            children, collisions = self._children(self.root_fd, self.root, 1)
        except OSError as error:
            raise local_walk_error(error, self.root) from None
        for child in children:
            self._scan_child(self.root_fd, child, 1, child in collisions)
        self.verify_root()

    def close(self) -> None:
        try:
            if self.root_fd >= 0:
                os.close(self.root_fd)
        finally:
            self.root_fd = -1
            self.entries.clear()

    def _relative_chain(self, node: WalkEntry) -> list[WalkEntry]:
        chain = []
        while node.parent is not None:
            chain.append(node)
            node = node.parent
        chain.reverse()
        return chain

    @contextmanager
    def _reopen(self, node: WalkEntry) -> Iterator[int]:
        self.verify_root()
        fd = self.root_fd
        try:
            for part in self._relative_chain(node):
                try:
                    self._match(part, self._checked(
                        os.stat, part.name, dir_fd=fd, follow_symlinks=False))
                    flags = self._directory_flags if part.directory \
                        else os.O_PATH | os.O_NOFOLLOW
                    self.check()
                    child = os.open(part.name, flags | os.O_CLOEXEC, dir_fd=fd)
                    try:
                        self._match(part, self._checked(os.fstat, child))
                        if not self._check_mount(part, child):
                            raise _changed(part)
                    except BaseException:
                        os.close(child)
                        raise
                except OSError as error:
                    if error.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise _changed(part) from None
                    raise local_walk_error(error, part) from None
                previous, fd = fd, child
                if previous != self.root_fd:
                    os.close(previous)
            yield fd
        finally:
            if fd != self.root_fd:
                os.close(fd)

    def verify_directory(self, node: WalkEntry) -> None:
        with self._reopen(node):
            self.check()

    @contextmanager
    def open_file(self, node: WalkEntry) -> Iterator[BinaryIO]:
        with self._reopen(node) as path_fd:
            try:
                self.check()
                fd = os.open(os.fsencode(f"/proc/self/fd/{path_fd}"),
                             os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
                try:
                    self._match(node, self._checked(os.fstat, fd))
                    stream = os.fdopen(fd, "rb", buffering=0)
                except BaseException:
                    os.close(fd)
                    raise
            except OSError as error:
                raise local_walk_error(error, node) from None
            with stream:
                yield stream

    def verify_file(self, node: WalkEntry, source: BinaryIO) -> None:
        with self._reopen(node):
            try:
                self._match(node, self._checked(os.fstat, source.fileno()))
            except OSError as error:
                raise local_walk_error(error, node) from None
