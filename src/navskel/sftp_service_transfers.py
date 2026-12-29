import errno
import logging
import os
import stat
import time
from dataclasses import replace
from typing import TYPE_CHECKING, BinaryIO, Callable

from navskel.logging_setup import timed_lock
from navskel.sftp_backend import (
    BackendSftpError,
    ConfirmedUpload,
    UploadOpener,
    UploadStatusError,
    VerifiedUploadUnavailable,
    remote_file_backend,
    transfer_connection_error,
    verified_upload_opener,
)
from navskel.sftp_orphans import RegistryError, file_metadata
from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    SftpState,
    TransferDirection,
    TransferProgress,
    TransferPartialState,
    TransferRequest,
    TransferResult,
    TransferState,
    TreeFailure,
    TreeSkip,
    make_sftp_error,
)
from navskel.sftp_operations import remote_child_path
from navskel.sftp_queue import TERMINAL_STATES, QueueItemState
from navskel.sftp_tree_state import TreeRpc, TreeStopped
from navskel.sftp_walk import LocalTree, TreeWalkError, WalkEntry, local_walk_error
from navskel.sftp_transfers import (
    TEMP_CREATE_ATTEMPTS,
    TRANSFER_PUBLISH_INTERVAL,
    TransferProgressFactory,
    copy_blocks,
    copy_download_blocks,
    local_transfer_error,
    open_download_target,
    open_upload_source,
    temporary_transfer_name,
    transfer_error_result,
)

if TYPE_CHECKING:
    from navskel.sftp_service import _Attempt, _TransferRun

_LOG = logging.getLogger("navskel.sftp_service")


class _TreeRemoteError(Exception):
    def __init__(self, reason: TreeFailure, code: SftpErrorCode, *, fatal=False,
                 diagnose=False, primary_code: SftpErrorCode | None = None):
        super().__init__(reason.value)
        self.reason = reason
        self.code = code
        self.fatal = fatal
        self.diagnose = diagnose
        self.primary_code = primary_code


def _tree_remote_error(error: Exception, rpc: TreeRpc) -> _TreeRemoteError:
    if (connection_code := transfer_connection_error(error)) is not None:
        return _TreeRemoteError(TreeFailure.CONNECTION, connection_code, fatal=True)
    if isinstance(error, OSError) and error.errno == errno.ENAMETOOLONG:
        return _TreeRemoteError(TreeFailure.REMOTE_NAME_TOO_LONG,
                                SftpErrorCode.TRANSFER_FAILED)
    if isinstance(error, OSError):
        code = _remote_transfer_error(error).code
    elif isinstance(error, SftpError):
        code = error.code
    else:
        code = SftpErrorCode.TRANSFER_FAILED
    reason = {
        SftpErrorCode.PATH_NOT_FOUND: TreeFailure.PATH_NOT_FOUND,
        SftpErrorCode.PERMISSION_DENIED: TreeFailure.PERMISSION_DENIED,
        SftpErrorCode.NAME_EXISTS: TreeFailure.NAME_EXISTS,
        SftpErrorCode.TRANSFER_SIZE_MISMATCH: TreeFailure.SIZE_MISMATCH,
        SftpErrorCode.REMOTE_NO_SPACE: TreeFailure.NO_SPACE,
    }.get(code, TreeFailure.MKDIR if rpc is TreeRpc.MKDIR else TreeFailure.FILE_TRANSFER)
    return _TreeRemoteError(reason, code, diagnose=(
        isinstance(error, OSError) and error.errno is None))


def _remote_transfer_error(error: Exception) -> SftpError:
    if isinstance(error, SftpError):
        if error.code is not SftpErrorCode.OPERATION_FAILED:
            return error
    elif isinstance(error, OSError):
        mapped = local_transfer_error(error)
        if mapped.code is SftpErrorCode.LOCAL_NO_SPACE:
            return make_sftp_error(SftpErrorCode.REMOTE_NO_SPACE)
        if mapped.code is not SftpErrorCode.TRANSFER_FAILED:
            return mapped
    return make_sftp_error(SftpErrorCode.REMOTE_TRANSFER_FAILED)


class _SftpTransfers:
    @staticmethod
    def _verified_upload_opener(sftp) -> UploadOpener:
        try:
            return verified_upload_opener(sftp)
        except VerifiedUploadUnavailable:
            raise make_sftp_error(SftpErrorCode.VERIFIED_UPLOAD_UNAVAILABLE) from None

    def _tree_progress(self, attempt: "_Attempt", run: "_TransferRun") -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            request = run.item.request
            tree = run.tree
            progress = TransferProgress(
                request.session_id, request.generation_id, request.transfer_id,
                request.owner_id, request.navigation_generation, request.direction,
                TransferState(run.item.state.value), tree.bytes_copied, tree.bytes_total,
                tree_progress=tree.progress())
        self._queue_transfer_progress(attempt, run, progress)

    def _run_tree_upload(self, attempt: "_Attempt", run: "_TransferRun") -> None:
        tree = run.tree
        request = run.item.request
        connection_error = None
        error_code = None

        def check() -> None:
            self._check_tree_active(attempt, run)

        def discovered() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if not self._tree_active_locked(attempt, run):
                    raise TreeStopped()
                tree.discovered += 1

        def skipped(reason: TreeSkip, incomplete: bool) -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if not self._tree_can_account_locked(run):
                    return
                tree.scan_skip(reason, incomplete)

        def scan_failed(error: TreeWalkError, incomplete: bool) -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if not self._tree_can_account_locked(run):
                    return
                tree.fail(error.reason, error.code)
                tree.scan_incomplete |= incomplete

        local = LocalTree(os.fsencode(request.local_path), check, discovered,
                          skipped, scan_failed)
        prepared = False
        try:
            self._tree_progress(attempt, run)
            open_upload = self._tree_call(
                attempt, run, None, TreeRpc.IO,
                lambda _: self._verified_upload_opener(attempt.sftp))
            local.prepare()
            files = directories = total_bytes = 0
            for entry in local.entries:
                check()
                if entry.directory:
                    directories += 1
                else:
                    files += 1
                    total_bytes += entry.info.st_size
            with timed_lock(self._lock, "SftpService._lock"):
                if not self._tree_active_locked(attempt, run) \
                        or not attempt.transfer_queue.mark_running(request.transfer_id):
                    raise TreeStopped()
                tree.scan_complete = not tree.scan_incomplete
                tree.files_total = files
                tree.directories_total = directories
                tree.bytes_total = total_bytes
                prepared = True
            self._tree_progress(attempt, run)
            root = remote_child_path(request.parent_path, request.raw_name)
            for node in local.entries:
                check()
                ancestor = node.parent
                while ancestor is not None and not ancestor.blocked:
                    ancestor = ancestor.parent
                if ancestor is not None:
                    with timed_lock(self._lock, "SftpService._lock"):
                        if self._tree_can_account_locked(run):
                            tree.prune(node.directory)
                    node.blocked = True
                else:
                    self._tree_upload_node(attempt, run, local, root, node, open_upload)
                self._tree_progress(attempt, run)
            local.verify_root()
        except TreeStopped:
            error_code = SftpErrorCode.RECONNECT_REQUIRED
        except TreeWalkError as error:
            error_code = error.code
            with timed_lock(self._lock, "SftpService._lock"):
                if self._tree_can_account_locked(run):
                    if not prepared and error.node is local.root:
                        tree.fail(error.reason, error.code)
                    tree.stop_reason = error.reason
        except _TreeRemoteError as error:
            error_code = error.primary_code or error.code
            if error.fatal:
                connection_error = error.code
                with timed_lock(self._lock, "SftpService._lock"):
                    if self._tree_can_account_locked(run):
                        tree.stop_reason = TreeFailure.CONNECTION
        except Exception:
            error_code = SftpErrorCode.TRANSFER_FAILED
            with timed_lock(self._lock, "SftpService._lock"):
                if self._tree_can_account_locked(run):
                    tree.stop_reason = TreeFailure.INTERNAL
            _LOG.error("Recursive upload worker failed")
        finally:
            try:
                local.close()
            except OSError:
                error_code = SftpErrorCode.TRANSFER_FAILED
                with timed_lock(self._lock, "SftpService._lock"):
                    if self._tree_can_account_locked(run):
                        tree.stop_reason = TreeFailure.LOCAL_IO
            self._finish_tree_worker(attempt, run, error_code, connection_error)

    def _finish_tree_worker(self, attempt: "_Attempt", run: "_TransferRun",
                            error_code: SftpErrorCode | None,
                            connection_error: SftpErrorCode | None) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            if run.forced_close:
                connection_error = connection_error or SftpErrorCode.RECONNECT_REQUIRED
            elif not self._tree_can_account_locked(run) \
                    and run.item.state is QueueItemState.CANCELLING \
                    and not self._close_requested:
                connection_error = SftpErrorCode.CANCEL_TIMEOUT
            if connection_error is not None:
                attempt.cancel_event.set()
            accepted, timer = self._finish_tree_locked(attempt, run, error_code)
        self._announce_transfer_end(attempt, accepted, timer)
        if connection_error is not None:
            self._fail_connected(attempt, make_sftp_error(connection_error), tree_failure=True)

    def _tree_call(self, attempt: "_Attempt", run: "_TransferRun",
                   local: LocalTree | None, rpc: TreeRpc, call: Callable, *,
                   cleanup: bool = False, begin_file: bool = False,
                   checkpoint_on_close: bool = False):
        if not cleanup and local is not None:
            local.verify_root()
        with timed_lock(self._lock, "SftpService._lock"):
            sftp = attempt.sftp
            if cleanup:
                connected = self._state is SftpState.CONNECTED \
                    and not self._close_requested and not attempt.cancel_event.is_set()
                checkpoint = checkpoint_on_close and self._close_requested \
                    and self._state is SftpState.CLOSING and run.upload_temp is not None
                allowed = sftp is not None and attempt.transfer_run is run \
                    and (connected or checkpoint) and not run.forced_close \
                    and self._tree_can_account_locked(run) \
                    and attempt.generation_id == self._generation_id
            else:
                allowed = self._tree_active_locked(attempt, run)
            if not allowed or sftp is None:
                raise TreeStopped()
            if rpc is TreeRpc.MKDIR or begin_file:
                run.tree.node_active = True
            transport = attempt.transport
            files = remote_file_backend(sftp, transport)
            if files.is_closed():
                raise _TreeRemoteError(TreeFailure.CONNECTION, SftpErrorCode.NETWORK,
                                       fatal=True)
            run.tree.rpc = rpc
        try:
            result = call(files)
        except Exception as error:
            mapped = _tree_remote_error(error, rpc)
            with timed_lock(self._lock, "SftpService._lock"):
                if ((mapped.diagnose and not isinstance(error, UploadStatusError))
                    or mapped.code is SftpErrorCode.PROTOCOL) \
                        and files.is_closed():
                    # The call entered Paramiko. Closure alone cannot tell whether it sent.
                    code = (SftpErrorCode.RECONNECT_REQUIRED if run.forced_close
                            or attempt.cancel_event.is_set() or self._close_requested
                            else SftpErrorCode.NETWORK)
                    mapped = _TreeRemoteError(TreeFailure.CONNECTION, code, fatal=True)
                if self._tree_can_account_locked(run):
                    run.tree.reply(rpc, success=False, unknown=mapped.fatal)
                interrupted = rpc is TreeRpc.IO and mapped.fatal \
                    and run.forced_close and run.item.state is QueueItemState.CANCELLING
            if interrupted:
                raise TreeStopped() from error
            raise mapped from error
        with timed_lock(self._lock, "SftpService._lock"):
            if self._tree_can_account_locked(run):
                run.tree.reply(rpc, success=True)
        return result

    def _tree_upload_node(self, attempt: "_Attempt", run: "_TransferRun",
                          local: LocalTree, root: bytes, node: WalkEntry,
                          open_upload: UploadOpener) -> None:
        target = b"/".join((root, node.path)) if node.path else root
        try:
            if node.directory:
                local.verify_directory(node)
                self._tree_change_path(
                    attempt, run, local, TreeRpc.MKDIR, target,
                    lambda files: files.mkdir(target))
            else:
                with local.open_file(node) as source:
                    self._tree_upload_file(attempt, run, local, node, source, target,
                                           open_upload)
        except TreeWalkError as error:
            if error.node is local.root:
                raise
            if error.node is not None and error.node.directory:
                error.node.blocked = True
            node.blocked = True
            self._tree_node_failed(run, node, error.reason, error.code)
        except _TreeRemoteError as error:
            node.blocked = True
            if error.fatal:
                with timed_lock(self._lock, "SftpService._lock"):
                    active = run.tree.node_active
                if active:
                    self._tree_node_failed(run, node, error.reason, error.code)
                raise
            self._tree_node_failed(run, node, error.reason, error.code)
            if node is local.root:
                raise

    def _tree_node_failed(self, run: "_TransferRun", node: WalkEntry,
                          reason: TreeFailure, code: SftpErrorCode) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            if self._tree_can_account_locked(run):
                run.tree.fail(reason, code)
                run.tree.complete_node(node.directory)

    def _tree_change_path(self, attempt: "_Attempt", run: "_TransferRun",
                          local: LocalTree, rpc: TreeRpc, target: bytes,
                          call: Callable) -> None:
        try:
            self._tree_call(attempt, run, local, rpc, call)
        except _TreeRemoteError as error:
            if error.diagnose:
                try:
                    self._tree_call(attempt, run, local, TreeRpc.IO,
                                    lambda files: files.lstat(target))
                except (TreeStopped, TreeWalkError):
                    raise error from None
                except _TreeRemoteError as diagnosis:
                    if diagnosis.fatal:
                        raise diagnosis from None
                else:
                    raise _TreeRemoteError(
                        TreeFailure.NAME_EXISTS, SftpErrorCode.NAME_EXISTS) from None
            raise

    def _tree_upload_file(self, attempt: "_Attempt", run: "_TransferRun",
                          local: LocalTree, node: WalkEntry, source: BinaryIO,
                          target: bytes, open_upload: UploadOpener) -> None:
        tree = run.tree
        temp = None
        remote_file = None
        connection_failed = False
        primary_code = None
        last_progress = 0.0
        already_copied = tree.bytes_copied
        total = node.info.st_size

        def rpc(kind: TreeRpc, call: Callable, **kwargs):
            return self._tree_call(attempt, run, local, kind, call,
                                   **kwargs)

        def progress(done: int, _total: int) -> None:
            nonlocal last_progress
            with timed_lock(self._lock, "SftpService._lock"):
                if self._tree_can_account_locked(run):
                    tree.bytes_copied = already_copied + done
            now = time.monotonic()
            if now - last_progress >= TRANSFER_PUBLISH_INTERVAL:
                last_progress = now
                self._tree_progress(attempt, run)

        try:
            try:
                rpc(TreeRpc.IO, lambda files: files.lstat(target), begin_file=True)
            except _TreeRemoteError as error:
                if error.code is not SftpErrorCode.PATH_NOT_FOUND:
                    raise
            else:
                raise _TreeRemoteError(TreeFailure.NAME_EXISTS, SftpErrorCode.NAME_EXISTS)
            parent = target.rsplit(b"/", 1)[0]
            for index in range(TEMP_CREATE_ATTEMPTS):
                temp = b"/".join((parent, temporary_transfer_name(node.name)))
                try:
                    self._plan_upload_temp(attempt, run, temp)
                    remote_file = rpc(TreeRpc.OPEN_TEMP, lambda _: open_upload(temp))
                    break
                except _TreeRemoteError as error:
                    self._release_upload_temp(run, retire=not error.fatal)
                    if error.diagnose:
                        try:
                            rpc(TreeRpc.IO, lambda files: files.lstat(temp))
                        except _TreeRemoteError as diagnosis:
                            if diagnosis.code is not SftpErrorCode.PATH_NOT_FOUND:
                                raise
                            try:
                                rpc(TreeRpc.IO, lambda files: files.lstat(target))
                            except _TreeRemoteError as final:
                                if final.code is not SftpErrorCode.PATH_NOT_FOUND:
                                    raise
                                raise error from None
                            raise _TreeRemoteError(
                                TreeFailure.NAME_EXISTS, SftpErrorCode.NAME_EXISTS) from None
                    elif error.code is not SftpErrorCode.NAME_EXISTS:
                        raise
                    if index == TEMP_CREATE_ATTEMPTS - 1:
                        raise _TreeRemoteError(
                            TreeFailure.NAME_EXISTS, SftpErrorCode.NAME_EXISTS) from None
            if run.upload_temp is not None:
                self._record_upload_attributes(
                    run, rpc(TreeRpc.IO, lambda _: remote_file.ownership_attributes()))
            transferred = copy_blocks(
                source, lambda data: rpc(TreeRpc.IO, lambda _: remote_file.write(data)),
                total, progress, cancel_check=local.check, limit_to_size=True)
            rpc(TreeRpc.IO, lambda _: remote_file.flush())
            if run.upload_temp is not None:
                self._record_upload_attributes(
                    run, rpc(TreeRpc.IO, lambda _: remote_file.ownership_attributes()))
            rpc(TreeRpc.IO, lambda _: remote_file.close())
            remote_file = None
            size = rpc(TreeRpc.IO, lambda files: files.stat(temp)).st_size
            if size != transferred or size != total:
                raise _TreeRemoteError(TreeFailure.SIZE_MISMATCH,
                                       SftpErrorCode.TRANSFER_SIZE_MISMATCH)
            local.verify_file(node, source)
            if run.upload_temp is not None:
                self._prepare_registered_publication(
                    run, lambda: rpc(TreeRpc.IO, lambda files: run.upload_temp.matches(files, temp)))
            self._tree_change_path(attempt, run, local, TreeRpc.RENAME, target,
                                   lambda files: files.rename(temp, target))
            self._release_upload_temp(run, retire=True)
        except _TreeRemoteError as error:
            primary_code = error.code
            connection_failed = error.fatal
            with timed_lock(self._lock, "SftpService._lock"):
                active = tree.node_active
            if active:
                self._tree_node_failed(run, node, error.reason, error.code)
            if error.fatal:
                raise
        except OSError as error:
            failure = local_walk_error(error, node)
            primary_code = failure.code
            self._tree_node_failed(run, node, failure.reason, failure.code)
        except SftpError as error:
            primary_code = error.code
            if error.code is SftpErrorCode.TRANSFER_SIZE_MISMATCH:
                self._tree_node_failed(run, node, TreeFailure.FILE_CHANGED, error.code)
            else:
                self._tree_node_failed(run, node, TreeFailure.FILE_TRANSFER, error.code)
        except TreeWalkError as error:
            primary_code = error.code
            if error.node is local.root:
                raise
            if error.node is not None and error.node.directory:
                error.node.blocked = True
            self._tree_node_failed(run, node, error.reason, error.code)
        finally:
            try:
                if remote_file is not None and not connection_failed:
                    try:
                        rpc(TreeRpc.IO, lambda _: self._abort_upload(run, remote_file),
                            cleanup=True, checkpoint_on_close=True)
                    except TreeStopped:
                        _LOG.debug("Recursive upload handle cleanup unavailable")
                    except _TreeRemoteError as error:
                        connection_failed = error.fatal
                        if error.fatal:
                            raise
                if tree.owns_temp and not connection_failed:
                    try:
                        if run.upload_temp is None or rpc(
                                TreeRpc.IO, lambda files: run.upload_temp.matches(files, temp),
                                cleanup=True):
                            rpc(TreeRpc.REMOVE_TEMP, lambda files: files.remove(temp), cleanup=True)
                            self._release_upload_temp(run, retire=True)
                    except TreeStopped:
                        _LOG.debug("Recursive upload temporary cleanup unavailable")
                    except _TreeRemoteError as error:
                        if error.fatal:
                            raise
                        if error.code is SftpErrorCode.PATH_NOT_FOUND:
                            self._release_upload_temp(run, retire=True)
                            with timed_lock(self._lock, "SftpService._lock"):
                                if self._tree_can_account_locked(run):
                                    tree.owns_temp = False
                        else:
                            _LOG.error("Recursive upload temporary cleanup failed")
            except _TreeRemoteError as cleanup_error:
                cleanup_error.primary_code = primary_code
                raise
            finally:
                self._release_upload_temp(run)
                with timed_lock(self._lock, "SftpService._lock"):
                    if self._tree_can_account_locked(run) and tree.owns_temp:
                        tree.remaining_temps += 1
                        tree.owns_temp = False

    def _register_local_cleanup(self, attempt: "_Attempt", run: "_TransferRun",
                                target) -> None:
        cleanup_fd = os.dup(target.directory_fd)
        with timed_lock(self._lock, "SftpService._lock"):
            active = attempt.transfer_run is run \
                and run.local_cleanup_fd is None \
                and not self._close_requested \
                and not attempt.cancel_event.is_set()
            if active:
                run.local_temp_name = target.temp_name
                run.local_cleanup_fd = cleanup_fd
        if not active:
            try:
                os.close(cleanup_fd)
            except OSError:
                _LOG.error("Local transfer cleanup descriptor close failed")
            raise make_sftp_error(SftpErrorCode.CANCELLED)

    def _release_local_cleanup(self, run: "_TransferRun", *,
                               remove: bool) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            cleanup_fd = run.local_cleanup_fd
            temp_name = run.local_temp_name
            run.local_cleanup_fd = None
            run.local_temp_name = None
        if cleanup_fd is None:
            return True
        removed = True
        if remove and temp_name is not None:
            try:
                os.unlink(temp_name, dir_fd=cleanup_fd)
            except FileNotFoundError:
                pass
            except OSError:
                removed = False
                _LOG.error("Local temporary transfer cleanup failed after close")
        try:
            os.close(cleanup_fd)
        except OSError:
            _LOG.error("Local transfer cleanup descriptor close failed")
        return removed

    def _cleanup_local_after_stop(self, attempts) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            runs = [attempt.transfer_run for attempt in attempts
                    if attempt.transfer_run is not None
                    and attempt.transfer_run.local_cleanup_fd is not None]
        for run in runs:
            self._release_local_cleanup(run, remove=True)

    def _plan_upload_temp(self, attempt: "_Attempt", run: "_TransferRun", path: bytes) -> None:
        if self._upload_registry is None:
            return
        directory, basename = path.rsplit(b"/", 1)
        try:
            run.upload_temp = self._upload_registry.plan(
                self._remote_scope(attempt, directory or b"/"), basename).begin()
        except (RegistryError, FileExistsError):
            raise make_sftp_error(SftpErrorCode.UPLOAD_REGISTRY_FAILED) from None

    @staticmethod
    def _release_upload_temp(run: "_TransferRun", *, retire: bool = False) -> None:
        if run.upload_temp is not None:
            run.upload_temp.close(retire=retire)
            run.upload_temp = None

    @staticmethod
    def _record_upload_attributes(run: "_TransferRun", attributes) -> None:
        try:
            run.upload_temp.record(file_metadata(attributes) if attributes is not None else None)
        except RegistryError:
            raise make_sftp_error(SftpErrorCode.UPLOAD_REGISTRY_FAILED) from None

    def _abort_upload(self, run: "_TransferRun", remote_file) -> None:
        if run.upload_temp is None:
            remote_file.abort()
        else:
            def observe(attributes):
                try:
                    self._record_upload_attributes(run, attributes)
                except SftpError:
                    _LOG.warning("Could not checkpoint aborted upload attributes")

            remote_file.abort(observe=observe)

    @staticmethod
    def _prepare_registered_publication(run: "_TransferRun", matches) -> None:
        if run.upload_temp.metadata is not None and not matches():
            raise make_sftp_error(SftpErrorCode.REMOTE_TRANSFER_FAILED)
        try:
            run.upload_temp.publishing()
        except RegistryError:
            raise make_sftp_error(SftpErrorCode.UPLOAD_REGISTRY_FAILED) from None

    def _open_remote_temp(self, attempt: "_Attempt", run: "_TransferRun", request: TransferRequest,
                          open_upload: UploadOpener
                          ) -> tuple[ConfirmedUpload, bytes]:
        for create_attempt in range(TEMP_CREATE_ATTEMPTS):
            temp_name = temporary_transfer_name(request.raw_name)
            temp_path = remote_child_path(request.parent_path, temp_name)
            self._plan_upload_temp(attempt, run, temp_path)
            self._check_transfer_active(attempt, run)
            try:
                return open_upload(temp_path), temp_path
            except OSError as error:
                self._release_upload_temp(
                    run, retire=isinstance(error, UploadStatusError) or error.errno == errno.EEXIST)
                if error.errno == errno.EEXIST:
                    if create_attempt == TEMP_CREATE_ATTEMPTS - 1:
                        raise make_sftp_error(SftpErrorCode.NAME_EXISTS) from None
                    continue
                if error.errno is not None or transfer_connection_error(
                        error, attempt.sftp, attempt.transport) is not None:
                    raise
                try:
                    self._operation_lstat(
                        attempt, request.parent_path.encode("utf-8"), temp_name)
                except SftpError as stat_error:
                    if stat_error.code is not SftpErrorCode.PATH_NOT_FOUND:
                        raise
                    try:
                        self._operation_lstat(
                            attempt, request.parent_path.encode("utf-8"),
                            request.raw_name)
                    except SftpError as final_error:
                        if final_error.code is SftpErrorCode.PATH_NOT_FOUND:
                            raise error
                        raise
                    raise make_sftp_error(SftpErrorCode.NAME_EXISTS) from None
                if create_attempt == TEMP_CREATE_ATTEMPTS - 1:
                    raise make_sftp_error(SftpErrorCode.NAME_EXISTS) from None
        raise make_sftp_error(SftpErrorCode.NAME_EXISTS)

    def _publish_remote_temp(self, attempt: "_Attempt",
                             request: TransferRequest, temp_path) -> None:
        final_path = remote_child_path(request.parent_path, request.raw_name)
        sftp = attempt.sftp
        transport = attempt.transport
        files = remote_file_backend(sftp, transport)
        if sftp is None or files.is_closed():
            raise EOFError
        try:
            files.rename(temp_path, final_path)
        except Exception as error:
            if transfer_connection_error(error, sftp, transport) is not None:
                raise make_sftp_error(SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN) from error
            if not isinstance(error, OSError) or error.errno is not None:
                raise
            try:
                self._operation_lstat(
                    attempt, request.parent_path.encode("utf-8"), request.raw_name)
            except Exception as diagnosis:
                # A failed diagnostic cannot invalidate the server's explicit RENAME rejection.
                raise _remote_transfer_error(error) from diagnosis
            raise make_sftp_error(SftpErrorCode.NAME_EXISTS) from error

    @staticmethod
    def _verify_download_source(expected, current) -> None:
        if current.st_mode is None or not stat.S_ISREG(current.st_mode):
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        if current.st_size != expected.st_size:
            raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
        if expected.st_mtime is not None and current.st_mtime != expected.st_mtime:
            raise make_sftp_error(SftpErrorCode.SOURCE_CHANGED)

    def _run_transfer_operation(
            self, attempt: "_Attempt", run: "_TransferRun") -> None:
        request = run.item.request
        factory = TransferProgressFactory(request)
        with timed_lock(self._lock, "SftpService._lock"):
            attempt.transfer_factory = factory
        remote_path = remote_child_path(request.parent_path, request.raw_name)
        remote_temp_path = None
        remote_file = None
        local_source = None
        local_target = None
        remote_created = False
        opening_remote_temp = False
        sftp = attempt.sftp
        transport = attempt.transport
        files = remote_file_backend(sftp, transport)
        succeeded = False
        transferred = 0
        total = 0
        result = None
        fatal_error = None
        last_progress = 0.0

        def check_download() -> None:
            self._check_transfer_active(attempt, run)
            if files.is_closed():
                raise EOFError

        def publish(done, size):
            nonlocal last_progress, transferred
            transferred = done
            now = time.monotonic()
            if now - last_progress < TRANSFER_PUBLISH_INTERVAL:
                return
            last_progress = now
            self._queue_transfer_progress(
                attempt, run, factory.snapshot(TransferState.RUNNING, done, size))

        self._queue_transfer_progress(
            attempt, run, factory.snapshot(TransferState.PREPARING, 0, 0))
        try:
            self._check_transfer_active(attempt, run)
            if sftp is None or files.is_closed():
                raise EOFError
            if request.direction is TransferDirection.UPLOAD:
                open_upload = self._verified_upload_opener(sftp)
                _LOG.debug("Transfer local read open")
                local_source = open_upload_source(request)
                total = local_source.size
                try:
                    self._operation_lstat(
                        attempt, request.parent_path.encode("utf-8"),
                        request.raw_name)
                except SftpError as error:
                    if error.code is not SftpErrorCode.PATH_NOT_FOUND:
                        raise
                else:
                    raise make_sftp_error(SftpErrorCode.NAME_EXISTS)
                self._start_copying(attempt, run, factory, total)
                _LOG.debug("Transfer remote write open")
                self._check_transfer_active(attempt, run)
                opening_remote_temp = True
                run.remote_partial = TransferPartialState.POSSIBLE
                remote_file, remote_temp_path = self._open_remote_temp(
                    attempt, run, request, open_upload)
                opening_remote_temp = False
                remote_created = True
                run.remote_partial = TransferPartialState.LEFT
                if run.upload_temp is not None:
                    self._record_upload_attributes(run, remote_file.ownership_attributes())
                _LOG.debug("Transfer write started expected_bytes=%d", total)
                transferred = copy_blocks(
                    local_source, remote_file.write, total, publish,
                    cancel_check=lambda: self._check_transfer_active(attempt, run))
                remote_file.flush()
                self._check_transfer_active(attempt, run)
                if run.upload_temp is not None:
                    self._record_upload_attributes(run, remote_file.ownership_attributes())
                remote_file.close()
                remote_file = None
                self._check_transfer_active(attempt, run)
                destination_size = files.stat(remote_temp_path).st_size
                local_source.verify(request.raw_name)
            else:
                info = self._operation_lstat(
                    attempt, request.parent_path.encode("utf-8"), request.raw_name)
                if info.st_mode is None or not stat.S_ISREG(info.st_mode):
                    raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
                total = info.st_size
                self._start_copying(attempt, run, factory, total)
                check_download()
                remote_file = files.open_read(remote_path)
                self._verify_download_source(info, remote_file.stat())
                self._verify_download_source(info, files.lstat(remote_path))
                _LOG.debug("Transfer local write open")
                local_target = open_download_target(request)
                self._register_local_cleanup(attempt, run, local_target)
                _LOG.debug("Transfer write started expected_bytes=%d", total)
                def write_local(data: bytes) -> int:
                    try:
                        return local_target.write(data)
                    except OSError as error:
                        raise local_transfer_error(error) from error

                transferred = copy_download_blocks(
                    remote_file, write_local, total, publish,
                    cancel_check=check_download)
                check_download()
                if remote_file.read(1) != b"":
                    raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
                self._verify_download_source(info, remote_file.stat())
                remote_file.close()
                remote_file = None
                check_download()
                try:
                    os.fsync(local_target.fd)
                    destination_size = os.fstat(local_target.fd).st_size
                except OSError as error:
                    raise local_transfer_error(error) from error
                check_download()
                self._verify_download_source(info, files.lstat(remote_path))
            if destination_size != transferred or destination_size != total:
                raise make_sftp_error(SftpErrorCode.TRANSFER_SIZE_MISMATCH)
            if run.upload_temp is not None:
                self._prepare_registered_publication(
                    run, lambda: run.upload_temp.matches(files, remote_temp_path))
            self._begin_transfer_publication(attempt, run)
            if request.direction is TransferDirection.UPLOAD:
                self._publish_remote_temp(attempt, request, remote_temp_path)
                remote_created = False
                run.remote_partial = TransferPartialState.NONE
                self._release_upload_temp(run, retire=True)
            else:
                local_target.publish()
            result = TransferResult(
                request.session_id, request.generation_id, request.transfer_id,
                request.owner_id, request.navigation_generation, request.direction,
                TransferState.SUCCEEDED, transferred, total)
            succeeded = self._claim_transfer_success(attempt, run, result)
            if not succeeded:
                result = None
                raise make_sftp_error(SftpErrorCode.CANCELLED)
        except Exception as error:
            if isinstance(error, SftpError):
                mapped = _remote_transfer_error(error)
                if mapped.code is SftpErrorCode.CANCELLED:
                    mapped = make_sftp_error(SftpErrorCode.RECONNECT_REQUIRED)
                elif error.__cause__ is not None and mapped.code in (
                        SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN,
                        SftpErrorCode.REMOTE_TRANSFER_FAILED):
                    code = transfer_connection_error(error.__cause__, sftp, transport)
                    if code is not None:
                        fatal_error = make_sftp_error(code)
            else:
                code = transfer_connection_error(error, sftp, transport)
                fatal_error = make_sftp_error(code) if code is not None else None
                if fatal_error is not None:
                    mapped = fatal_error
                elif isinstance(error, (OSError, BackendSftpError)):
                    mapped = _remote_transfer_error(error)
                else:
                    mapped = make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
            _LOG.debug("SFTP transfer failure: code=%s exception=%s errno=%s",
                       mapped.code.value, type(error).__name__, getattr(error, "errno", None))
            result = transfer_error_result(
                request, mapped, transferred=transferred, total=total)
        with timed_lock(self._lock, "SftpService._lock"):
            run.finishing = True
            state = run.item.state
        if state is QueueItemState.CANCELLING:
            result = TransferResult(
                request.session_id, request.generation_id, request.transfer_id,
                request.owner_id, request.navigation_generation, request.direction,
                TransferState.CANCELLED, transferred, total)
        elif state in TERMINAL_STATES:
            result = None
        if fatal_error is None and files.is_closed():
            fatal_error = make_sftp_error(SftpErrorCode.NETWORK)
        if remote_file is not None and fatal_error is None:
            try:
                if request.direction is TransferDirection.UPLOAD:
                    self._abort_upload(run, remote_file)
                else:
                    remote_file.close()
            except Exception as error:
                code = transfer_connection_error(error, sftp, transport)
                if code is not None:
                    fatal_error = make_sftp_error(code)
                _LOG.error("SFTP transfer file close failed", exc_info=False)
        if local_source is not None:
            local_source.close()
        if local_target is not None:
            local_removed = local_target.close(remove_partial=not succeeded)
            if not succeeded and not local_removed and result is not None:
                result = replace(
                    result, partial_state=TransferPartialState.LEFT)
        self._release_local_cleanup(run, remove=False)
        remote_removed = False
        removal_unknown = False
        if remote_created and not succeeded and fatal_error is None \
                and (result is None or result.error is None
                     or result.error.code is not SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN):
            try:
                remote_removed = self._cleanup_remote_partial(attempt, remote_temp_path, run)
                if remote_removed:
                    self._release_upload_temp(run, retire=True)
            except Exception as error:
                code = transfer_connection_error(error, sftp, transport)
                if code is not None:
                    fatal_error = make_sftp_error(code)
                    removal_unknown = True
        if result is not None and not succeeded:
            if removal_unknown or (opening_remote_temp and fatal_error is not None) or (
                    result.error is not None
                    and result.error.code is SftpErrorCode.REMOTE_PUBLICATION_UNKNOWN):
                result = replace(result, partial_state=TransferPartialState.POSSIBLE)
            elif remote_created:
                result = replace(result, partial_state=TransferPartialState.REMOVED
                                 if remote_removed else TransferPartialState.LEFT)
        with timed_lock(self._lock, "SftpService._lock"):
            forced = run.forced_close
            attempt.transfer_factory = None
        if forced and state is QueueItemState.CANCELLING:
            fatal_error = make_sftp_error(SftpErrorCode.RECONNECT_REQUIRED)
        if fatal_error is None and files.is_closed():
            fatal_error = make_sftp_error(SftpErrorCode.NETWORK)
        if fatal_error is not None:
            attempt.cancel_event.set()
        if result is not None:
            self._finish_transfer(attempt, run, result)
        if fatal_error is not None:
            self._fail_connected(attempt, fatal_error)

    def _cleanup_remote_partial(self, attempt: "_Attempt", remote_path,
                                run: "_TransferRun") -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            cleanup = attempt.sftp is not None \
                and self._state is SftpState.CONNECTED \
                and not self._close_requested \
                and not attempt.cancel_event.is_set()
        if not cleanup:
            return False
        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            if run.upload_temp is not None and not run.upload_temp.matches(files, remote_path):
                return False
            files.remove(remote_path)
            return True
        except Exception as error:
            if transfer_connection_error(error, attempt.sftp, attempt.transport) is not None:
                raise
            if getattr(error, "errno", None) == errno.ENOENT:
                return True
            _LOG.error("SFTP partial transfer cleanup failed", exc_info=False)
            return False
