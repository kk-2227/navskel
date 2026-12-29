from dataclasses import dataclass, field
import os
import stat
import time
from typing import TYPE_CHECKING, Callable

from navskel.logging_setup import timed_lock
from navskel.sftp_backend import BoundedListingUnavailable, ParamikoDirectory
from navskel.sftp import SftpError, SftpErrorCode, TreeFailure, TreeSkip
from navskel.sftp_download_target import (
    DownloadDirectory, DownloadTarget, check_absent, download_target_error,
)
from navskel.sftp_operations import remote_child_path, validate_remote_component
from navskel.sftp_service_transfers import _LOG, _TreeRemoteError
from navskel.sftp_transfers import TRANSFER_PUBLISH_INTERVAL, copy_download_blocks
from navskel.sftp_tree_state import TreeRpc, TreeStopped
from navskel.sftp_walk import (
    MAX_TREE_DEPTH, MAX_TREE_ENTRIES, MAX_TREE_PATH_BYTES, TreeWalkError,
)

if TYPE_CHECKING:
    from navskel.sftp_service import SftpService, _Attempt, _TransferRun


def _valid_mode(mode: int | None) -> bool:
    return type(mode) is int and 0 <= mode <= 0xffffffff


@dataclass(slots=True)
class _Entry:
    name: bytes
    path: bytes
    parent: "_Entry | None"
    size: int | None = None
    mtime: int | None = None
    children: list["_Entry"] = field(default_factory=list)


class _BatchReader:
    def __init__(self, remote_file, rpc: Callable):
        self.file = remote_file
        self.rpc = rpc

    def readv(self, chunks, *, max_concurrent_prefetch_requests):
        def read(_sftp):
            if len(chunks) == 1:
                offset, size = chunks[0]
                self.file.seek(offset)
                return (self.file.read(size),)
            return tuple(self.file.readv(
                chunks, max_concurrent_prefetch_requests=max_concurrent_prefetch_requests))

        try:
            data = self.rpc(read)
        except _TreeRemoteError as error:
            if len(chunks) > 1 and not error.fatal:
                # An aborted readv can leave prefetch requests in flight; retire the channel.
                raise _TreeRemoteError(TreeFailure.CONNECTION, SftpErrorCode.PROTOCOL,
                                       fatal=True) from None
            raise
        if len(data) != len(chunks):
            raise TreeWalkError(TreeFailure.SIZE_MISMATCH, SftpErrorCode.TRANSFER_SIZE_MISMATCH)
        return data


class TreeDownload:
    def __init__(self, service: "SftpService", attempt: "_Attempt", run: "_TransferRun"):
        self.service = service
        self.attempt = attempt
        self.transfer = run
        self.tree = run.tree
        self.request = run.item.request
        self.target = DownloadTarget(self.request.local_path, self.check)
        self.path_bytes = 0
        self.last_progress = float("-inf")

    def check(self) -> None:
        self.service._check_tree_active(self.attempt, self.transfer)

    def rpc(self, call: Callable, *, cleanup=False):
        return self.service._tree_call(self.attempt, self.transfer, None, TreeRpc.IO,
                                       call, cleanup=cleanup)

    def progress(self, *, force=False) -> None:
        now = time.monotonic()
        if force or now - self.last_progress >= TRANSFER_PUBLISH_INTERVAL:
            self.last_progress = now
            self.service._tree_progress(self.attempt, self.transfer)

    def discover(self) -> None:
        with timed_lock(self.service._lock, "SftpService._lock"):
            if not self.service._tree_active_locked(self.attempt, self.transfer):
                raise TreeStopped()
            if self.tree.discovered >= MAX_TREE_ENTRIES:
                raise TreeWalkError(TreeFailure.ENTRY_LIMIT)
            self.tree.discovered += 1
        self.progress()

    def fail_entry(self, error: TreeWalkError | _TreeRemoteError, directory: bool,
                   *, scanning=False) -> None:
        with timed_lock(self.service._lock, "SftpService._lock"):
            if self.service._tree_can_account_locked(self.transfer):
                self.tree.fail(error.reason, error.code)
                if scanning:
                    self.tree.scan_incomplete = True
                else:
                    self.tree.complete_node(directory)

    def skip(self, reason: TreeSkip, *, incomplete=False) -> None:
        with timed_lock(self.service._lock, "SftpService._lock"):
            if self.service._tree_can_account_locked(self.transfer):
                if incomplete:
                    self.tree.scan_skip(reason, True)
                else:
                    self.tree.skipped[reason] += 1

    def verify_directories(self, entry: _Entry | None) -> None:
        ancestors = []
        while entry is not None:
            ancestors.append(entry)
            entry = entry.parent
        for directory in reversed(ancestors):
            info = self.rpc(lambda files: files.lstat(directory.path))
            if not _valid_mode(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                reason = TreeFailure.ROOT_CHANGED if directory.parent is None \
                    else TreeFailure.BRANCH_CHANGED
                raise TreeWalkError(reason, SftpErrorCode.UNSUPPORTED_TYPE)

    def list_children(self, directory: _Entry, depth: int) -> list[_Entry]:
        self.verify_directories(directory)
        try:
            listing = ParamikoDirectory(self.attempt.sftp, directory.path, bounded=True)
        except BoundedListingUnavailable:
            raise TreeWalkError(TreeFailure.DIRECTORY_LIST, SftpErrorCode.LISTING_FAILED) from None
        names = set()
        children = []
        lost = False
        try:
            while (item := self.rpc(lambda _: next(listing, None))) is not None:
                self.discover()
                info, name = item
                try:
                    validate_remote_component(name)
                except SftpError:
                    self.skip(TreeSkip.INVALID_NAME, incomplete=True)
                    continue
                if name in names:
                    self.skip(TreeSkip.NAME_COLLISION, incomplete=True)
                    continue
                path = directory.path + b"/" + name
                self.path_bytes += len(path)
                if self.path_bytes > MAX_TREE_PATH_BYTES:
                    raise TreeWalkError(TreeFailure.PATH_BUDGET)
                names.add(name)
                mode = info.st_mode
                if not _valid_mode(mode):
                    self.fail_entry(TreeWalkError(TreeFailure.SOURCE_TYPE), False, scanning=True)
                elif stat.S_ISLNK(mode):
                    self.skip(TreeSkip.SYMLINK)
                elif stat.S_ISDIR(mode):
                    if depth + 1 >= MAX_TREE_DEPTH:
                        self.fail_entry(TreeWalkError(TreeFailure.DEPTH_LIMIT), True, scanning=True)
                    else:
                        children.append(_Entry(name, path, directory))
                elif stat.S_ISREG(mode):
                    size = info.st_size
                    if type(size) is not int or not 0 <= size < 2**63:
                        self.fail_entry(TreeWalkError(TreeFailure.SIZE_MISMATCH), False, scanning=True)
                    else:
                        children.append(_Entry(name, path, directory, size, info.st_mtime))
                else:
                    self.skip(TreeSkip.UNSUPPORTED_TYPE)
        except _TreeRemoteError as error:
            lost = error.fatal
            if error.reason is TreeFailure.FILE_TRANSFER:
                raise TreeWalkError(TreeFailure.DIRECTORY_LIST, SftpErrorCode.LISTING_FAILED) from None
            raise
        finally:
            if lost:
                listing.close(remote=False)
            else:
                try:
                    self.rpc(lambda _: listing.close(), cleanup=True)
                except TreeStopped:
                    listing.close(remote=False)
        return children

    def scan(self, directory: _Entry, depth: int) -> bool:
        try:
            children = self.list_children(directory, depth)
        except (TreeWalkError, _TreeRemoteError) as error:
            self.fail_entry(error, True, scanning=True)
            if depth == 0 or error.reason in (TreeFailure.ENTRY_LIMIT, TreeFailure.PATH_BUDGET,
                                              TreeFailure.CONNECTION):
                raise
            return False
        for entry in children:
            self.check()
            if entry.size is not None or self.scan(entry, depth + 1):
                directory.children.append(entry)
        return True

    def totals(self, entry: _Entry) -> tuple[int, int, int]:
        self.check()
        if entry.size is not None:
            return 1, 0, entry.size
        files, directories, size = 0, 1, 0
        for child in entry.children:
            child_files, child_directories, child_size = self.totals(child)
            files += child_files
            directories += child_directories
            size += child_size
        return files, directories, size

    def commit(self, parent: DownloadDirectory, rpc: TreeRpc, call: Callable) -> None:
        self.target.verify(parent)
        with timed_lock(self.service._lock, "SftpService._lock"):
            if not self.service._tree_active_locked(self.attempt, self.transfer):
                raise TreeStopped()
            self.tree.rpc = rpc
        success = False
        try:
            call()
            success = True
        finally:
            with timed_lock(self.service._lock, "SftpService._lock"):
                if self.service._tree_can_account_locked(self.transfer):
                    self.tree.reply(rpc, success=success)

    @staticmethod
    def verify_file(entry: _Entry, info) -> None:
        mode = info.st_mode
        if not _valid_mode(mode) or not stat.S_ISREG(mode):
            raise TreeWalkError(TreeFailure.FILE_CHANGED, SftpErrorCode.UNSUPPORTED_TYPE)
        if type(info.st_size) is not int or info.st_size != entry.size:
            raise TreeWalkError(TreeFailure.SIZE_MISMATCH, SftpErrorCode.TRANSFER_SIZE_MISMATCH)
        if entry.mtime is not None and info.st_mtime != entry.mtime:
            raise TreeWalkError(TreeFailure.FILE_CHANGED)

    def copy_file(self, entry: _Entry, fd: int) -> None:
        self.verify_directories(entry.parent)
        self.verify_file(entry, self.rpc(lambda files: files.lstat(entry.path)))
        source = self.rpc(lambda files: files.open(entry.path, "rb"))
        lost = False
        start = self.tree.bytes_copied

        def copied(done: int, _size: int) -> None:
            with timed_lock(self.service._lock, "SftpService._lock"):
                if self.service._tree_can_account_locked(self.transfer):
                    self.tree.bytes_copied = start + done
            self.progress()

        try:
            self.verify_file(entry, self.rpc(lambda _: source.stat()))
            # Matching size and mtime do not rule out path replacement during OPEN.
            self.verify_directories(entry.parent)
            self.verify_file(entry, self.rpc(lambda files: files.lstat(entry.path)))
            copy_download_blocks(_BatchReader(source, self.rpc), lambda data: os.write(fd, data),
                                 entry.size, copied, cancel_check=self.check)
            if self.rpc(lambda _: source.read(1)) != b"":
                raise TreeWalkError(TreeFailure.SIZE_MISMATCH,
                                    SftpErrorCode.TRANSFER_SIZE_MISMATCH)
            self.verify_file(entry, self.rpc(lambda _: source.stat()))
        except _TreeRemoteError as error:
            lost = error.fatal
            raise
        finally:
            if not lost:
                try:
                    self.rpc(lambda _: source.close(), cleanup=True)
                except TreeStopped:
                    pass
        self.check()
        os.fsync(fd)
        if os.fstat(fd).st_size != entry.size:
            raise TreeWalkError(TreeFailure.SIZE_MISMATCH, SftpErrorCode.TRANSFER_SIZE_MISMATCH)
        self.verify_directories(entry.parent)
        self.verify_file(entry, self.rpc(lambda files: files.lstat(entry.path)))

    def download_file(self, entry: _Entry, parent: DownloadDirectory) -> None:
        with timed_lock(self.service._lock, "SftpService._lock"):
            if not self.service._tree_active_locked(self.attempt, self.transfer):
                raise TreeStopped()
            self.tree.node_active = True
        published = False
        try:
            with self.target.open_file(parent, entry.name) as fd:
                self.copy_file(entry, fd)
                self.commit(parent, TreeRpc.LINK_LOCAL,
                            lambda: self.target.publish(fd, parent, entry.name))
                published = True
        except OSError as error:
            mapped = download_target_error(error)
            if published:
                raise mapped from None
            self.fail_entry(mapped, False)
            if mapped.reason in (TreeFailure.NO_SPACE, TreeFailure.PLATFORM):
                raise mapped from None
        except SftpError as error:
            reason = TreeFailure.SIZE_MISMATCH if error.code is SftpErrorCode.TRANSFER_SIZE_MISMATCH \
                else TreeFailure.FILE_TRANSFER
            self.fail_entry(TreeWalkError(reason, error.code), False)
        except (TreeWalkError, _TreeRemoteError) as error:
            self.fail_entry(error, False)
            if error.reason in (TreeFailure.CONNECTION, TreeFailure.DESTINATION_CHANGED,
                                TreeFailure.ROOT_CHANGED):
                raise
        self.progress()

    def download_directory(self, entry: _Entry, parent: DownloadDirectory) -> None:
        try:
            self.verify_directories(entry)
            self.commit(parent, TreeRpc.MKDIR, lambda: os.mkdir(entry.name, 0o700, dir_fd=parent.fd))
        except (TreeWalkError, _TreeRemoteError, OSError) as error:
            mapped = download_target_error(error) if isinstance(error, OSError) else error
            self.fail_entry(mapped, True)
            if entry.parent is None or mapped.reason in (TreeFailure.CONNECTION,
                    TreeFailure.DESTINATION_CHANGED, TreeFailure.ROOT_CHANGED, TreeFailure.NO_SPACE):
                raise mapped from None
            return
        self.progress()
        with self.target.open_child(parent, entry.name) as directory:
            for child in entry.children:
                if child.size is None:
                    self.download_directory(child, directory)
                else:
                    self.download_file(child, directory)
            self.target.verify(directory)

    def run(self) -> None:
        error_code = connection_error = None
        reason = None
        try:
            self.progress()
            path = remote_child_path(self.request.parent_path, self.request.raw_name)
            root = _Entry(self.request.raw_name, path, None)
            self.path_bytes = len(path)
            self.discover()
            if self.path_bytes > MAX_TREE_PATH_BYTES:
                raise TreeWalkError(TreeFailure.PATH_BUDGET)
            with self.target.open() as parent:
                try:
                    check_absent(parent.fd, root.name)
                except TreeWalkError as error:
                    self.fail_entry(error, True, scanning=True)
                    raise
                self.scan(root, 0)
                files, directories, size = self.totals(root)
                with timed_lock(self.service._lock, "SftpService._lock"):
                    if not self.service._tree_active_locked(self.attempt, self.transfer) \
                            or not self.attempt.transfer_queue.mark_running(self.request.transfer_id):
                        raise TreeStopped()
                    self.tree.scan_complete = not self.tree.scan_incomplete
                    self.tree.files_total = files
                    self.tree.directories_total = directories
                    self.tree.bytes_total = size
                self.progress(force=True)
                self.download_directory(root, parent)
        except TreeStopped:
            error_code = SftpErrorCode.RECONNECT_REQUIRED
        except OSError as error:
            mapped = download_target_error(error)
            error_code, reason = mapped.code, mapped.reason
        except (TreeWalkError, _TreeRemoteError) as error:
            error_code, reason = error.code, error.reason
            if isinstance(error, _TreeRemoteError) and error.fatal:
                connection_error = error.code
        except Exception:
            error_code, reason = SftpErrorCode.TRANSFER_FAILED, TreeFailure.INTERNAL
            _LOG.error("Recursive download worker failed")
        finally:
            if reason is not None:
                with timed_lock(self.service._lock, "SftpService._lock"):
                    if self.service._tree_can_account_locked(self.transfer):
                        self.tree.stop_reason = reason
            self.service._finish_tree_worker(self.attempt, self.transfer, error_code, connection_error)
