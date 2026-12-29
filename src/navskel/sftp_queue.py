from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import logging
import threading
from types import MappingProxyType
from typing import Mapping

from navskel.logging_setup import timed_lock
from navskel.sftp import (
    SftpError,
    SftpErrorCode,
    TransferKind,
    TransferRequest,
    TransferResult,
    TransferState,
    TreeTransferSummary,
    make_sftp_error,
)

TRANSFER_QUEUE_CAPACITY = 100
_LOG = logging.getLogger(__name__)


class QueueItemState(Enum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    CANCEL_FAILED = "cancel_failed"


TERMINAL_STATES = frozenset({
    QueueItemState.SUCCEEDED,
    QueueItemState.FAILED,
    QueueItemState.CANCELLED,
    QueueItemState.CANCEL_FAILED,
})
ACTIVE_STATES = frozenset({
    QueueItemState.PREPARING,
    QueueItemState.RUNNING,
    QueueItemState.CANCELLING,
})

ALLOWED_TRANSITIONS: Mapping[QueueItemState, frozenset[QueueItemState]] = \
    MappingProxyType({
        QueueItemState.QUEUED: frozenset({
            QueueItemState.PREPARING,
            QueueItemState.CANCELLED,
            QueueItemState.FAILED,
        }),
        QueueItemState.PREPARING: frozenset({
            QueueItemState.RUNNING,
            QueueItemState.CANCELLING,
            QueueItemState.FAILED,
        }),
        QueueItemState.RUNNING: frozenset({
            QueueItemState.CANCELLING,
            QueueItemState.SUCCEEDED,
            QueueItemState.FAILED,
        }),
        QueueItemState.CANCELLING: frozenset({
            QueueItemState.CANCELLED,
            QueueItemState.CANCEL_FAILED,
        }),
        QueueItemState.SUCCEEDED: frozenset(),
        QueueItemState.FAILED: frozenset(),
        QueueItemState.CANCELLED: frozenset(),
        QueueItemState.CANCEL_FAILED: frozenset(),
    })

_RESULT_STATES: Mapping[TransferState, QueueItemState] = MappingProxyType({
    TransferState.SUCCEEDED: QueueItemState.SUCCEEDED,
    TransferState.FAILED: QueueItemState.FAILED,
    TransferState.CANCELLED: QueueItemState.CANCELLED,
    TransferState.CANCEL_FAILED: QueueItemState.CANCEL_FAILED,
})


def allows_transition(source: QueueItemState, target: QueueItemState) -> bool:
    if not isinstance(source, QueueItemState) \
            or not isinstance(target, QueueItemState):
        return False
    return target in ALLOWED_TRANSITIONS[source]


def _item_result(request: TransferRequest, state: TransferState, *,
                 error: SftpError | None = None, admitted: bool = False
                 ) -> TransferResult:
    return TransferResult(
        request.session_id, request.generation_id, request.transfer_id,
        request.owner_id, request.navigation_generation, request.direction,
        state, error=error, tree_summary=TreeTransferSummary()
        if admitted and request.kind is not TransferKind.FILE else None)


def _identity(value) -> tuple:
    return (value.session_id, value.generation_id, value.transfer_id,
            value.owner_id, value.navigation_generation, value.direction)


@dataclass(eq=False, repr=False)
class QueueItem:
    request: TransferRequest
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _state: QueueItemState = QueueItemState.QUEUED
    _result: TransferResult | None = None

    @property
    def item_id(self) -> str:
        return self.request.transfer_id

    @property
    def state(self) -> QueueItemState:
        return self._state

    @property
    def terminal_result(self) -> TransferResult | None:
        return self._result

    def __repr__(self) -> str:
        return f"<QueueItem {self.item_id} {self._state.value}>"


class TransferQueue:
    """Queue operations are atomic and never call back into the caller while holding the lock."""

    def __init__(self, session_id: str, *,
                 capacity: int = TRANSFER_QUEUE_CAPACITY) -> None:
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id: non-empty string expected")
        if isinstance(capacity, bool) or not isinstance(capacity, int) \
                or capacity < 1:
            raise ValueError("capacity: positive integer expected")
        self._session_id = session_id
        self._capacity = capacity
        self._lock = threading.Lock()
        self._queued: dict[str, QueueItem] = {}
        self._active: QueueItem | None = None
        self._results: deque[TransferResult] = deque()

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def queued_ids(self) -> tuple[str, ...]:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return tuple(self._queued)

    @property
    def queued_count(self) -> int:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return len(self._queued)

    @property
    def active(self) -> QueueItem | None:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return self._active

    @property
    def open_count(self) -> int:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return self._open_locked()

    @property
    def free_capacity(self) -> int:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return self._capacity - self._open_locked()

    @property
    def admissible_capacity(self) -> int:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return self._admissible_capacity_locked()

    def _admissible_capacity_locked(self) -> int:
        if len(self._results) >= self._capacity:
            return 0
        return self._capacity - self._open_locked()

    @property
    def result_count(self) -> int:
        with timed_lock(self._lock, "TransferQueue._lock"):
            return len(self._results)

    def _open_locked(self) -> int:
        return len(self._queued) + (self._active is not None)

    def _holds_locked(self, item_id: str) -> bool:
        active = self._active
        return item_id in self._queued \
            or (active is not None and active.item_id == item_id) \
            or any(result.transfer_id == item_id for result in self._results)

    @staticmethod
    def _transition_locked(item: QueueItem, target: QueueItemState) -> bool:
        if target not in ALLOWED_TRANSITIONS[item._state]:
            return False
        item._state = target
        return True

    def _complete_locked(self, item: QueueItem, target: QueueItemState,
                         result: TransferResult) -> bool:
        if not self._transition_locked(item, target):
            return False
        item._result = result
        if self._active is item:
            self._active = None
        self._results.append(result)
        return True

    def enqueue(self, request: TransferRequest) -> TransferResult | None:
        if not isinstance(request, TransferRequest) \
                or not isinstance(request.transfer_id, str) \
                or not request.transfer_id:
            raise make_sftp_error(SftpErrorCode.TRANSFER_FAILED)
        with timed_lock(self._lock, "TransferQueue._lock"):
            if request.session_id != self._session_id \
                    or self._holds_locked(request.transfer_id):
                _LOG.warning("Transfer rejected reason=identity_conflict")
                return _item_result(
                    request, TransferState.FAILED,
                    error=make_sftp_error(SftpErrorCode.TRANSFER_FAILED))
            if self._admissible_capacity_locked() == 0:
                _LOG.warning("Transfer rejected reason=operation_busy")
                return _item_result(
                    request, TransferState.FAILED,
                    error=make_sftp_error(SftpErrorCode.OPERATION_BUSY))
            self._queued[request.transfer_id] = QueueItem(request)
        return None

    def enqueue_many(self, requests: tuple[TransferRequest, ...]
                     ) -> tuple[SftpErrorCode | None, int]:
        with timed_lock(self._lock, "TransferQueue._lock"):
            free = self._admissible_capacity_locked()
            ids = {request.transfer_id for request in requests}
            held_ids = {result.transfer_id for result in self._results}
            if self._active is not None:
                held_ids.add(self._active.item_id)
            if not requests or len(ids) != len(requests) or any(
                    request.session_id != self._session_id
                    or not request.transfer_id for request in requests) \
                    or not ids.isdisjoint(self._queued) or not ids.isdisjoint(held_ids):
                return SftpErrorCode.TRANSFER_FAILED, free
            if len(requests) > free:
                return SftpErrorCode.OPERATION_BUSY, free
            self._queued.update({request.transfer_id: QueueItem(request)
                                 for request in requests})
            return None, free

    def take_next(self) -> QueueItem | None:
        with timed_lock(self._lock, "TransferQueue._lock"):
            if self._active is not None or not self._queued:
                return None
            item = self._queued[next(iter(self._queued))]
            if not self._transition_locked(item, QueueItemState.PREPARING):
                return None
            del self._queued[item.item_id]
            self._active = item
            return item

    def cancel(self, item_id: str) -> bool:
        if not isinstance(item_id, str) or not item_id:
            return False
        with timed_lock(self._lock, "TransferQueue._lock"):
            item = self._queued.get(item_id)
            if item is not None:
                cancelled = _item_result(
                    item.request, TransferState.CANCELLED, admitted=True)
                if not self._complete_locked(
                        item, QueueItemState.CANCELLED, cancelled):
                    return False
                del self._queued[item_id]
                _LOG.debug("Transfer queue cancel state=cancelled")
                return True
            item = self._active
            if item is None or item.item_id != item_id \
                    or not self._transition_locked(
                        item, QueueItemState.CANCELLING):
                return False
            item.cancel_event.set()
            _LOG.debug("Transfer queue cancel state=cancelling")
            return True

    def mark_running(self, item_id: str) -> bool:
        with timed_lock(self._lock, "TransferQueue._lock"):
            item = self._active
            if item is None or item.item_id != item_id:
                return False
            running = self._transition_locked(item, QueueItemState.RUNNING)
            if running:
                _LOG.debug("Transfer queue state=running")
            return running

    def finish(self, item_id: str, result: TransferResult) -> bool:
        with timed_lock(self._lock, "TransferQueue._lock"):
            item = self._active
            if item is None or item.item_id != item_id \
                    or not isinstance(result, TransferResult):
                return False
            target = _RESULT_STATES.get(result.state)
            if target is None or _identity(result) != _identity(item.request):
                return False
            return self._complete_locked(item, target, result)

    def fail_all_queued(self, error: SftpError) -> tuple[TransferResult, ...]:
        if not isinstance(error, SftpError):
            raise TypeError("error: SftpError expected")
        with timed_lock(self._lock, "TransferQueue._lock"):
            results = []
            for item_id in list(self._queued):
                item = self._queued[item_id]
                failed = _item_result(
                    item.request, TransferState.FAILED, error=error, admitted=True)
                if not self._complete_locked(
                        item, QueueItemState.FAILED, failed):
                    continue
                del self._queued[item_id]
                results.append(failed)
            return tuple(results)

    def take_results(self) -> tuple[TransferResult, ...]:
        with timed_lock(self._lock, "TransferQueue._lock"):
            results = tuple(self._results)
            self._results.clear()
            return results

    def get(self, item_id: str) -> QueueItem | None:
        if not isinstance(item_id, str):
            return None
        with timed_lock(self._lock, "TransferQueue._lock"):
            item = self._queued.get(item_id)
            if item is None and self._active is not None \
                    and self._active.item_id == item_id:
                item = self._active
            return item
