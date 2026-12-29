import errno
import logging
import socket
import stat
from typing import TYPE_CHECKING

from navskel.logging_setup import timed_lock
from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    SftpOperationKind,
    SftpOperationRequest,
    SftpOperationResult,
    SftpState,
    make_sftp_error,
)
from navskel.sftp_backend import (
    BackendChannelError,
    BackendSftpError,
    remote_file_backend,
)
from navskel.sftp_operations import (
    SftpOperationCounter,
    operation_error_result,
    remote_child_path,
    validate_operation_request,
)

if TYPE_CHECKING:
    from navskel.sftp_service import _Attempt

_LOG = logging.getLogger("navskel.sftp_service")


class _SftpCrud:
    def submit_operation(
            self, request: SftpOperationRequest) -> SftpOperationResult | None:
        if not isinstance(request, SftpOperationRequest):
            raise make_sftp_error(SftpErrorCode.OPERATION_FAILED)
        try:
            validate_operation_request(request)
        except SftpError as error:
            return operation_error_result(request, error)
        if request.kind is SftpOperationKind.RENAME \
                and request.names[0] == request.new_name:
            counter = SftpOperationCounter(request)
            counter.record_success()
            return counter.finish()
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            error = None
            if request.session_id != self.session_id \
                    or request.generation_id != self._generation_id \
                    or self._state is not SftpState.CONNECTED \
                    or attempt is None or self._close_requested:
                error = make_sftp_error(SftpErrorCode.OPERATION_FAILED)
            elif attempt.pending_operation is not None \
                    or attempt.active_operation is not None \
                    or attempt.orphan_job is not None \
                    or attempt.operation_outbox is not None \
                    or self._transfers_pending_locked(attempt):
                error = make_sftp_error(SftpErrorCode.OPERATION_BUSY)
            if error is not None:
                return operation_error_result(request, error)
            attempt.pending_operation = request
            attempt.operation_event.set()
        return None

    def _check_operation_active(self, attempt: "_Attempt",
                                request: SftpOperationRequest) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            active = not attempt.cancel_event.is_set() \
                and not self._close_requested \
                and attempt.generation_id == self._generation_id \
                and attempt.active_operation is request \
                and self._state is SftpState.CONNECTED
        if not active:
            raise make_sftp_error(SftpErrorCode.CANCELLED)

    @staticmethod
    def _operation_path_error(error: Exception) -> SftpError:
        error_number = getattr(error, "errno", None)
        if error_number == errno.ENOENT:
            return make_sftp_error(SftpErrorCode.PATH_NOT_FOUND)
        if error_number in (errno.EACCES, errno.EPERM, errno.EROFS):
            return make_sftp_error(SftpErrorCode.PERMISSION_DENIED)
        if error_number == errno.ENOTDIR:
            return make_sftp_error(SftpErrorCode.NOT_A_DIRECTORY)
        if error_number == errno.EEXIST:
            return make_sftp_error(SftpErrorCode.NAME_EXISTS)
        if error_number == errno.ENOTEMPTY:
            return make_sftp_error(SftpErrorCode.DIRECTORY_NOT_EMPTY)
        if error_number == errno.EINVAL:
            return make_sftp_error(SftpErrorCode.INVALID_NAME)
        return make_sftp_error(SftpErrorCode.OPERATION_FAILED)

    def _run_operation(self, attempt: "_Attempt",
                       request: SftpOperationRequest) -> None:
        counter = SftpOperationCounter(request)
        current_name = request.names[0]
        fatal_error = None
        try:
            for name in request.names:
                current_name = name
                self._check_operation_active(attempt, request)
                try:
                    if request.kind is SftpOperationKind.MKDIR:
                        self._mkdir_one(attempt, request, name)
                        counter.record_change()
                        counter.record_success()
                    elif request.kind is SftpOperationKind.RENAME:
                        self._rename_one(attempt, request, counter)
                    else:
                        self._delete_one(attempt, request, name, counter)
                        counter.record_success()
                except SftpError as error:
                    if error.code is SftpErrorCode.CANCELLED:
                        raise
                    counter.record_error(name, error)
                except (socket.timeout, TimeoutError, EOFError,
                        BackendChannelError):
                    raise
                except Exception as error:
                    counter.record_error(
                        name, self._operation_path_error(error))
        except SftpError as error:
            if error.code is SftpErrorCode.CANCELLED:
                return
            fatal_error = error
        except (socket.timeout, TimeoutError):
            fatal_error = make_sftp_error(SftpErrorCode.TIMEOUT)
        except EOFError:
            fatal_error = make_sftp_error(SftpErrorCode.NETWORK)
        except BackendChannelError:
            fatal_error = make_sftp_error(SftpErrorCode.PROTOCOL)
        except Exception:
            fatal_error = make_sftp_error(SftpErrorCode.OPERATION_FAILED)
        if fatal_error is not None:
            counter.record_error(current_name, fatal_error)
        result = counter.finish()
        self._finish_operation(attempt, request, result)
        if fatal_error is not None:
            self._fail_connected(attempt, fatal_error)

    def _operation_lstat(self, attempt: "_Attempt", parent: bytes, name: bytes):
        path = self._child_bytes(parent, name)
        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            return files.lstat(path)
        except OSError as error:
            if getattr(error, "errno", None) == errno.ENOENT:
                raise make_sftp_error(SftpErrorCode.PATH_NOT_FOUND) from None
            raise
        except BackendSftpError:
            attributes = files.listdir_attr(parent)
            present = False
            for attr in attributes:
                filename = attr.filename
                if isinstance(filename, str):
                    filename = filename.encode("utf-8", "surrogateescape")
                if filename == name:
                    present = True
                    break
            if not present:
                raise make_sftp_error(SftpErrorCode.PATH_NOT_FOUND) from None
            raise make_sftp_error(SftpErrorCode.OPERATION_FAILED) from None

    def _mkdir_one(self, attempt: "_Attempt", request: SftpOperationRequest,
                   name: bytes) -> None:
        destination = remote_child_path(request.parent_path, name)
        self._check_operation_active(attempt, request)
        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            files.mkdir(destination)
        except OSError as error:
            if getattr(error, "errno", None) is not None:
                raise
            try:
                self._operation_lstat(
                    attempt, request.parent_path.encode("utf-8"), name)
            except SftpError:
                raise error
            raise make_sftp_error(SftpErrorCode.NAME_EXISTS) from None

    def _rename_one(self, attempt: "_Attempt", request: SftpOperationRequest,
                    counter: SftpOperationCounter) -> None:
        source = remote_child_path(request.parent_path, request.names[0])
        destination = remote_child_path(request.parent_path, request.new_name)
        self._check_operation_active(attempt, request)
        self._operation_lstat(
            attempt, request.parent_path.encode("utf-8"), request.names[0])
        self._check_operation_active(attempt, request)
        try:
            self._operation_lstat(
                attempt, request.parent_path.encode("utf-8"), request.new_name)
        except SftpError as error:
            if error.code is not SftpErrorCode.PATH_NOT_FOUND:
                raise
        else:
            raise make_sftp_error(SftpErrorCode.NAME_EXISTS)
        self._check_operation_active(attempt, request)
        remote_file_backend(attempt.sftp, attempt.transport).rename(source, destination)
        counter.record_change()
        counter.record_success()

    def _delete_one(self, attempt: "_Attempt", request: SftpOperationRequest,
                    name: bytes, counter: SftpOperationCounter) -> None:
        path = remote_child_path(request.parent_path, name)
        self._check_operation_active(attempt, request)
        info = self._operation_lstat(
            attempt, request.parent_path.encode("utf-8"), name)
        mode = info.st_mode
        if mode is None:
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        if not stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
            self._delete_non_directory(attempt, request, path, mode)
            counter.record_change()
            return
        directories = [[path, None]]
        connection_failed = False
        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            while directories:
                self._check_operation_active(attempt, request)
                current_path, directory = directories[-1]
                if directory is None:
                    directory = files.open_directory(current_path)
                    directories[-1][1] = directory
                try:
                    entry = next(directory)
                except StopIteration:
                    directory.close()
                    directories.pop()
                    self._check_operation_active(attempt, request)
                    self._rmdir_one(attempt, current_path)
                    counter.record_change()
                    continue
                child_path = self._child_bytes(current_path, entry.raw_filename)
                self._check_operation_active(attempt, request)
                child_info = self._operation_lstat(
                    attempt, current_path, entry.raw_filename)
                child_mode = child_info.st_mode
                if child_mode is None:
                    raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
                if stat.S_ISDIR(child_mode) and not stat.S_ISLNK(child_mode):
                    directories.append([child_path, None])
                    continue
                self._delete_non_directory(
                    attempt, request, child_path, child_mode)
                counter.record_change()
        except (socket.timeout, TimeoutError, EOFError, BackendChannelError):
            connection_failed = True
            raise
        finally:
            for _directory_path, directory in reversed(directories):
                if directory is None:
                    continue
                try:
                    directory.close(remote=not connection_failed
                                    and not attempt.cancel_event.is_set())
                except Exception:
                    _LOG.error("SFTP mutation directory close failed",
                               exc_info=False)

    def _rmdir_one(self, attempt: "_Attempt", path: bytes) -> None:
        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            files.rmdir(path)
        except OSError as error:
            if getattr(error, "errno", None) is not None:
                raise
            directory = files.open_directory(path)
            try:
                next(directory)
            except StopIteration:
                raise error
            else:
                raise make_sftp_error(
                    SftpErrorCode.DIRECTORY_NOT_EMPTY) from None
            finally:
                try:
                    directory.close()
                except Exception:
                    _LOG.error("SFTP rmdir check close failed", exc_info=False)

    @staticmethod
    def _child_bytes(parent: bytes, name: bytes) -> bytes:
        if not isinstance(name, bytes) or name in (b"", b".", b"..") \
                or b"/" in name or b"\x00" in name:
            raise make_sftp_error(SftpErrorCode.INVALID_NAME)
        return parent.rstrip(b"/") + b"/" + name

    def _delete_non_directory(self, attempt: "_Attempt",
                              request: SftpOperationRequest, path: bytes,
                              mode: int) -> None:
        if not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
            raise make_sftp_error(SftpErrorCode.UNSUPPORTED_TYPE)
        self._check_operation_active(attempt, request)
        remote_file_backend(attempt.sftp, attempt.transport).remove(path)

    def _finish_operation(self, attempt: "_Attempt",
                          request: SftpOperationRequest,
                          result: SftpOperationResult) -> None:
        with timed_lock(self._lock, "SftpService._lock"):
            if attempt.active_operation is not request \
                    or attempt.generation_id != self._generation_id \
                    or self._close_requested \
                    or (result.session_id, result.generation_id,
                        result.operation_id, result.owner_id,
                        result.navigation_generation, result.parent_path,
                        result.kind) != (
                            self.session_id, request.generation_id,
                            request.operation_id, request.owner_id,
                            request.navigation_generation, request.parent_path,
                            request.kind):
                return
            attempt.active_operation = None
            attempt.operation_outbox = result
        _LOG.log(logging.ERROR if result.error_count or result.error else logging.INFO,
                 "SFTP operation=%s status=%s succeeded=%d failed=%d reason=%s",
                 result.kind.value, result.status.value, result.success_count, result.error_count,
                 result.error.code.value if result.error else "none")
        self._dispatch_operation_result(attempt, result)

    def _dispatch_operation_result(self, attempt: "_Attempt",
                                   result: SftpOperationResult) -> None:
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.operation_outbox is not result \
                        or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or result.session_id != self.session_id \
                        or result.generation_id != self._generation_id:
                    return
                attempt.operation_outbox = None
            try:
                self._on_operation_result(result)
            except Exception:
                _LOG.error("SFTP operation callback failed", exc_info=False)

        if self._on_operation_result is None:
            with timed_lock(self._lock, "SftpService._lock"):
                if attempt.operation_outbox is result:
                    attempt.operation_outbox = None
            return
        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP operation dispatch failed", exc_info=False)
