import errno
import logging
import stat
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from navskel.logging_setup import timed_lock
from navskel.sftp_backend import DirectoryNameDecodeError, remote_file_backend
from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    SftpListingRequest,
    SftpListingResult,
    SftpState,
    make_sftp_error,
)
from navskel.sftp_paths import (
    parent_path,
    resolve_user_path,
    validate_canonical_path,
    validate_user_path,
)

if TYPE_CHECKING:
    from navskel.sftp_service import _Attempt

_LOG = logging.getLogger("navskel.sftp_service")
_LISTING_BATCH_SIZE = 250
_LISTING_MAX_ENTRIES = 100_000
_LISTING_PUBLISH_INTERVAL = 0.1


class _SftpListing:
    def navigate_to(self, path: str) -> SftpListingRequest:
        return self._submit_listing(path, resolve_relative=True)

    def navigate_up(self) -> SftpListingRequest:
        with timed_lock(self._lock, "SftpService._lock"):
            current = self._current_path
        target = parent_path(current) if current is not None else ""
        return self._submit_listing(target, resolve_relative=False)

    def navigate_home(self) -> SftpListingRequest:
        return self._submit_listing(".", resolve_relative=False)

    def refresh(self) -> SftpListingRequest:
        with timed_lock(self._lock, "SftpService._lock"):
            current = self._current_path
        target = current if current is not None else ""
        return self._submit_listing(target, resolve_relative=False)

    def _submit_listing(self, path: str,
                        resolve_relative: bool) -> SftpListingRequest:
        immediate_result = None
        with timed_lock(self._lock, "SftpService._lock"):
            self._navigation_generation += 1
            generation = self._generation_id
            current_path = self._current_path
            attempt = self._current_attempt_locked()
            if attempt is not None:
                attempt.pending_listing = None
                attempt.listing_outbox = None
                attempt.listing_done_delivered = False
        try:
            target = resolve_user_path(path, current_path) \
                if resolve_relative else validate_user_path(path)
        except SftpError as error:
            target = path if isinstance(path, str) else ""
            immediate_result = (None, error)
        with timed_lock(self._lock, "SftpService._lock"):
            request = SftpListingRequest(
                self.session_id, generation, self._navigation_generation,
                uuid4().hex, target)
            attempt = self._current_attempt_locked()
            if attempt is not None:
                attempt.latest_listing = request
            if immediate_result is None and (
                    self._state is not SftpState.CONNECTED
                    or attempt is None or self._close_requested):
                immediate_result = (
                    None, make_sftp_error(SftpErrorCode.LISTING_FAILED))
            if immediate_result is None:
                attempt.pending_listing = request
                attempt.operation_event.set()
        if immediate_result is not None:
            canonical, error = immediate_result
            self._queue_listing_publication(SftpListingResult(
                request.session_id, request.generation_id,
                request.navigation_generation, request.request_id,
                request.requested_path, canonical, done=True, error=error))
        return request

    def _listing_is_current_locked(self, attempt: "_Attempt",
                                   request: SftpListingRequest) -> bool:
        latest = attempt.latest_listing
        return not attempt.cancel_event.is_set() and not self._close_requested \
            and attempt.generation_id == self._generation_id \
            and request.navigation_generation == self._navigation_generation \
            and latest is not None and latest.request_id == request.request_id \
            and self._state is SftpState.CONNECTED

    def _listing_is_current(self, attempt: "_Attempt",
                            request: SftpListingRequest) -> bool:
        with timed_lock(self._lock, "SftpService._lock"):
            return self._listing_is_current_locked(attempt, request)

    @staticmethod
    def _path_error(error: Exception) -> SftpError:
        error_number = getattr(error, "errno", None)
        if error_number == errno.ENOENT:
            return make_sftp_error(SftpErrorCode.PATH_NOT_FOUND)
        if error_number in (errno.EACCES, errno.EPERM):
            return make_sftp_error(SftpErrorCode.PERMISSION_DENIED)
        if error_number == errno.ENOTDIR:
            return make_sftp_error(SftpErrorCode.NOT_A_DIRECTORY)
        return make_sftp_error(SftpErrorCode.LISTING_FAILED)

    def _run_listing(self, attempt: "_Attempt",
                     request: SftpListingRequest) -> None:
        started = time.monotonic()
        canonical = None
        directory = None
        connection_failed = False
        batch = []
        batch_index = 0
        total = 0
        truncated = False

        def emit(entries, *, done, error=None, was_truncated=False):
            nonlocal batch_index
            result = SftpListingResult(
                request.session_id, request.generation_id,
                request.navigation_generation, request.request_id,
                request.requested_path, canonical, tuple(entries), batch_index,
                done, was_truncated, error)
            if done:
                _LOG.log(logging.ERROR if error else logging.DEBUG,
                         "Directory listing result=%s entries=%d truncated=%s elapsed_ms=%.1f",
                         error.code.value if error else "completed", total, was_truncated,
                         (time.monotonic() - started) * 1000)
            batch_index += 1
            self._queue_listing_publication(result)

        files = remote_file_backend(attempt.sftp, attempt.transport)
        try:
            canonical = validate_canonical_path(
                files.normalize(request.requested_path))
            if not self._listing_is_current(attempt, request):
                return
            info = files.stat(canonical)
            if info.st_mode is None:
                raise make_sftp_error(SftpErrorCode.LISTING_FAILED)
            if not stat.S_ISDIR(info.st_mode):
                if self._listing_is_current(attempt, request):
                    emit((), done=True,
                         error=make_sftp_error(SftpErrorCode.NOT_A_DIRECTORY))
                return
            directory = files.open_directory(canonical)
            while self._listing_is_current(attempt, request):
                try:
                    entry = next(directory)
                except StopIteration:
                    break
                if not self._listing_is_current(attempt, request):
                    break
                if total >= _LISTING_MAX_ENTRIES:
                    truncated = True
                    break
                batch.append(entry)
                total += 1
                if len(batch) == _LISTING_BATCH_SIZE:
                    emit(batch, done=False)
                    batch = []
            if not self._listing_is_current(attempt, request):
                return
            emit(batch, done=True, was_truncated=truncated)
            with timed_lock(self._lock, "SftpService._lock"):
                if self._listing_is_current_locked(attempt, request):
                    self._current_path = canonical
                    self._current_path_generation = request.navigation_generation
        except SftpError as error:
            if self._listing_is_current(attempt, request):
                emit((), done=True, error=error)
        except DirectoryNameDecodeError:
            connection_failed = True
            if self._listing_is_current(attempt, request):
                emit((), done=True,
                     error=make_sftp_error(SftpErrorCode.LISTING_FAILED))
                with timed_lock(self._lock, "SftpService._lock"):
                    timer = attempt.listing_timer
                    attempt.listing_timer = None
                if timer is not None:
                    timer.cancel()
                self._dispatch_listing(attempt)
            self._fail_connected(attempt, make_sftp_error(SftpErrorCode.NETWORK),
                                 preserve_listing=True)
        except Exception as error:
            code = files.connection_error(error)
            if code is not None:
                connection_failed = True
                self._fail_connected(attempt, make_sftp_error(code))
            elif self._listing_is_current(attempt, request):
                emit((), done=True, error=self._path_error(error))
        finally:
            if directory is not None:
                try:
                    directory.close(remote=not connection_failed)
                except Exception as error:
                    code = files.connection_error(error)
                    if code is not None and not connection_failed:
                        self._fail_connected(attempt, make_sftp_error(code))
                    _LOG.error("SFTP directory close failed", exc_info=False)

    def _queue_listing_publication(self, result: SftpListingResult) -> None:
        if self._on_listing_result is None:
            return
        timer = None
        dispatch_now = False
        with timed_lock(self._lock, "SftpService._lock"):
            attempt = self._current_attempt_locked()
            latest = attempt.latest_listing if attempt is not None else None
            if attempt is None or latest is None or self._close_requested \
                    or result.generation_id != self._generation_id \
                    or result.navigation_generation != self._navigation_generation \
                    or result.request_id != latest.request_id \
                    or result.session_id != self.session_id \
                    or attempt.listing_done_delivered:
                return
            previous = attempt.listing_outbox
            if previous is not None \
                    and previous.request_id == result.request_id:
                result = replace(
                    result, entries=previous.entries + result.entries)
            attempt.listing_outbox = result
            if attempt.listing_scheduled:
                return
            attempt.listing_scheduled = True
            delay = max(0.0, _LISTING_PUBLISH_INTERVAL - (
                time.monotonic() - attempt.last_listing_publish))
            if delay == 0:
                dispatch_now = True
            else:
                timer = threading.Timer(
                    delay, self._dispatch_listing, args=(attempt,))
                timer.name = (
                    f"sftp-listing-{self.session_id[:8]}-"
                    f"g{attempt.generation_id}")
                timer.daemon = True
                attempt.listing_timer = timer
                self._helpers.add(timer)
        if dispatch_now:
            self._dispatch_listing(attempt)
        elif timer is not None:
            timer.start()

    def _dispatch_listing(self, attempt: "_Attempt") -> None:
        def deliver() -> None:
            with timed_lock(self._lock, "SftpService._lock"):
                latest = attempt.latest_listing
                result = attempt.listing_outbox
                attempt.listing_outbox = None
                attempt.listing_scheduled = False
                attempt.listing_timer = None
                if result is None or latest is None or self._close_requested \
                        or attempt.generation_id != self._generation_id \
                        or result.navigation_generation \
                        != self._navigation_generation \
                        or result.request_id != latest.request_id \
                        or result.session_id != self.session_id:
                    return
                attempt.last_listing_publish = time.monotonic()
                if result.done:
                    attempt.listing_done_delivered = True
            try:
                self._on_listing_result(result)
            except Exception:
                _LOG.error("SFTP listing callback failed", exc_info=False)

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP listing dispatch failed", exc_info=False)
