from collections import OrderedDict
from dataclasses import dataclass, replace
from enum import Enum

from navskel.sftp import (
    SftpEntry,
    SftpError,
    SftpErrorCode,
    SftpListingRequest,
    SftpListingResult,
    SftpOperationKind,
    SftpOperationRequest,
    SftpOperationResult,
    SftpResult,
    SftpState,
    TransferDirection,
    TransferKind,
    TransferProgress,
    TransferRequest,
    TransferResult,
    TransferState,
)
from navskel.sftp_queue import QueueItemState

MAX_ENTRIES_PER_TAB = 100_000
MAX_ENTRIES_TOTAL = 200_000

TRANSFER_JOURNAL_SEEN_LIMIT = 20
TRANSFER_JOURNAL_UNSEEN_LIMIT = 100
TRANSFER_JOURNAL_COLLAPSED_LIMIT = 200

_RECORD_STATE_BY_PROGRESS = {
    TransferState.PREPARING: QueueItemState.PREPARING,
    TransferState.RUNNING: QueueItemState.RUNNING,
    TransferState.CANCELLING: QueueItemState.CANCELLING,
}
_RECORD_STATE_BY_RESULT = {
    TransferState.SUCCEEDED: QueueItemState.SUCCEEDED,
    TransferState.FAILED: QueueItemState.FAILED,
    TransferState.CANCELLED: QueueItemState.CANCELLED,
    TransferState.CANCEL_FAILED: QueueItemState.CANCEL_FAILED,
}
_TRANSFER_RECORD_OPEN = frozenset({
    QueueItemState.QUEUED,
    QueueItemState.PREPARING,
    QueueItemState.RUNNING,
    QueueItemState.CANCELLING,
})


@dataclass(frozen=True, slots=True)
class SftpTransferRecord:
    request: TransferRequest
    state: QueueItemState
    progress: TransferProgress | None = None
    result: TransferResult | None = None
    unseen: bool = False

    @property
    def transfer_id(self) -> str:
        return self.request.transfer_id

    @property
    def open(self) -> bool:
        return self.state in _TRANSFER_RECORD_OPEN


class SftpTabStatus(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    LOADING = "loading"
    FILES = "files"
    EMPTY = "empty"
    ERROR = "error"
    TRUNCATED = "truncated"
    CLOSING = "closing"
    CLOSED = "closed"


class SftpSortColumn(Enum):
    NAME = "name"
    TYPE = "type"
    SIZE = "size"
    MTIME = "mtime"


@dataclass(frozen=True, slots=True)
class SftpTabSnapshot:
    owner_id: str
    service_session_id: str
    generation_id: int
    navigation_generation: int
    request_id: str | None
    canonical_path: str | None
    entries: tuple[SftpEntry, ...]
    selected_raw: frozenset[bytes]
    sort_column: SftpSortColumn
    sort_descending: bool
    show_hidden: bool
    status: SftpTabStatus
    done: bool
    truncated: bool
    error: SftpError | None
    evicted: bool
    revision: int
    operation: SftpOperationRequest | None = None
    operation_result: SftpOperationResult | None = None
    operation_error: SftpError | None = None
    transfer: TransferRequest | None = None
    transfer_progress: TransferProgress | None = None
    transfer_result: TransferResult | None = None
    transfer_journal: tuple[SftpTransferRecord, ...] = ()
    journal_overflow: int = 0


class SftpTabState:
    def __init__(self, owner_id: str, service_session_id: str = "") -> None:
        self.owner_id = owner_id
        self.service_session_id = service_session_id
        self.generation_id = 0
        self.navigation_generation = 0
        self.request_id: str | None = None
        self.canonical_path: str | None = None
        self.entries: list[SftpEntry] = []
        self.selected_raw: set[bytes] = set()
        self.sort_column = SftpSortColumn.NAME
        self.sort_descending = False
        self.show_hidden = False
        self.status = SftpTabStatus.DISCONNECTED
        self.done = False
        self.truncated = False
        self.error: SftpError | None = None
        self.evicted = False
        self.attempted = False
        self.revision = 0
        self.operation: SftpOperationRequest | None = None
        self.operation_result: SftpOperationResult | None = None
        self.operation_error: SftpError | None = None
        self._operation_refresh_pending = False
        self.transfer: TransferRequest | None = None
        self.transfer_progress: TransferProgress | None = None
        self.transfer_result: TransferResult | None = None
        self._transfer_refresh_pending = False
        self.transfer_journal: list[SftpTransferRecord] = []
        self.pending_transfer_batch: tuple[TransferRequest, ...] = ()
        self.journal_overflow = 0
        self._journal_collapsed_ids: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._transfer_id_sequence = 0

    def _next_transfer_id(self) -> str:
        self._transfer_id_sequence += 1
        return str(self._transfer_id_sequence)

    @property
    def closed(self) -> bool:
        return self.status in (SftpTabStatus.CLOSING, SftpTabStatus.CLOSED)

    def bind_service(self, service_session_id: str, generation_id: int) -> None:
        if self.closed:
            return
        if self.service_session_id != service_session_id:
            self.service_session_id = service_session_id
            self.generation_id = generation_id
            self._clear_listing(clear_path=True)
            self.status = SftpTabStatus.DISCONNECTED
            self.attempted = False
        else:
            self.generation_id = generation_id
        self.revision += 1

    def begin_connection(self, generation_id: int) -> bool:
        if self.closed or self.status is SftpTabStatus.CONNECTING:
            return False
        self.attempted = True
        self.generation_id = generation_id
        self.error = None
        self.operation = None
        self.operation_result = None
        self.operation_error = None
        self._operation_refresh_pending = False
        self._clear_listing(clear_path=False)
        self.status = SftpTabStatus.CONNECTING
        self.revision += 1
        return True

    def apply_service_result(self, result: SftpResult) -> bool:
        if self.closed or result.session_id != self.service_session_id \
                or result.generation_id < self.generation_id:
            return False
        if result.generation_id > self.generation_id:
            self._clear_listing(clear_path=False)
        self.generation_id = result.generation_id
        self.attempted = self.attempted or result.state is not SftpState.DISCONNECTED
        if result.state is SftpState.CONNECTING:
            self.status = SftpTabStatus.CONNECTING
            self.error = None
        elif result.state is SftpState.CONNECTED:
            if not self.entries and not self.done:
                self.status = SftpTabStatus.LOADING
            self.error = None
        elif result.state is SftpState.FAILED:
            if self.transfer is not None:
                self.transfer = None
                self.transfer_progress = None
                self._transfer_refresh_pending = False
            self.status = SftpTabStatus.ERROR
            self.error = result.error
            self.done = True
        elif result.state is SftpState.DISCONNECTED:
            self.error = result.error
            if result.error is not None \
                    and result.error.code is SftpErrorCode.CANCELLED:
                self.status = SftpTabStatus.ERROR
                self.done = True
                self.attempted = True
            else:
                self.status = SftpTabStatus.DISCONNECTED
        elif result.state is SftpState.CLOSING:
            self.status = SftpTabStatus.CLOSING
        elif result.state is SftpState.CLOSED:
            self.status = SftpTabStatus.CLOSED
        else:
            return False
        self.revision += 1
        return True

    def apply_service_state(self, state: SftpState, generation_id: int) -> bool:
        return self.apply_service_result(SftpResult(
            self.service_session_id, generation_id, state, self.error))

    def begin_operation(self, request: SftpOperationRequest) -> bool:
        if self.closed or self.evicted or self.operation is not None \
                or self.transfer is not None \
                or not self.done or self.canonical_path is None \
                or request.session_id != self.service_session_id \
                or request.generation_id != self.generation_id \
                or request.owner_id != self.owner_id \
                or request.navigation_generation != self.navigation_generation \
                or request.parent_path != self.canonical_path:
            return False
        self.operation = request
        self.operation_result = None
        self.operation_error = None
        self._operation_refresh_pending = False
        self.revision += 1
        return True

    def accept_operation(self, result: SftpOperationResult) -> bool:
        request = self.operation
        if self.closed or request is None \
                or (result.session_id, result.generation_id,
                    result.operation_id, result.owner_id,
                    result.navigation_generation, result.parent_path,
                    result.kind) != (
                        self.service_session_id, self.generation_id,
                        request.operation_id, self.owner_id,
                        request.navigation_generation, request.parent_path,
                        request.kind):
            return False
        self.operation = None
        self.operation_result = result
        self.operation_error = result.error
        if result.kind is SftpOperationKind.DELETE:
            self.selected_raw.intersection_update(result.remaining_names)
        elif result.changed_count and result.selected_raw is not None:
            self.selected_raw.clear()
            self.selected_raw.add(result.selected_raw)
        self._operation_refresh_pending = bool(
            result.changed_count and not self.evicted
            and self.canonical_path == request.parent_path
            and self.navigation_generation == request.navigation_generation)
        self.revision += 1
        return True

    def take_operation_refresh(self) -> bool:
        refresh = self._operation_refresh_pending and not self.evicted \
            and self.operation is None and self.canonical_path is not None
        self._operation_refresh_pending = False
        return refresh

    def begin_transfer(self, request: TransferRequest) -> bool:
        if self.closed or self.evicted or self.operation is not None \
                or not self.done or self.canonical_path is None \
                or request.session_id != self.service_session_id \
                or request.generation_id != self.generation_id \
                or request.owner_id != self.owner_id \
                or request.navigation_generation != self.navigation_generation \
                or request.parent_path != self.canonical_path:
            return False
        identity = (request.session_id, request.transfer_id)
        if self._journal_find(*identity) is not None \
                or identity in self._journal_collapsed_ids:
            return False
        active_slot = self.transfer is None
        if active_slot:
            self.transfer = request
            self.transfer_progress = None
            self.transfer_result = None
            self._transfer_refresh_pending = False
        self.transfer_journal.append(SftpTransferRecord(
            request,
            QueueItemState.PREPARING if active_slot else QueueItemState.QUEUED))
        self._journal_enforce_limits()
        self.revision += 1
        return True

    def begin_cancel_transfer(self, transfer_id: str) -> bool:
        request = self.transfer
        if self.closed or request is None or request.transfer_id != transfer_id:
            return False
        progress = self.transfer_progress
        if progress is not None and progress.state is TransferState.CANCELLING:
            return False
        transferred = progress.bytes_transferred if progress is not None else 0
        total = progress.total_bytes if progress is not None else 0
        self.transfer_progress = TransferProgress(
            request.session_id, request.generation_id, request.transfer_id,
            request.owner_id, request.navigation_generation, request.direction,
            TransferState.CANCELLING, transferred, total,
            tree_progress=progress.tree_progress if progress is not None else None)
        record = self._journal_find(request.session_id, transfer_id)
        if record is not None and record.result is None:
            self._journal_replace(replace(
                record,
                state=QueueItemState.CANCELLING,
                progress=self.transfer_progress))
        self.revision += 1
        return True

    def finish_batch_submission(self, requests: tuple[TransferRequest, ...],
                                accepted: bool) -> None:
        if self.pending_transfer_batch is not requests:
            return
        self.pending_transfer_batch = ()
        if not accepted or self.closed:
            return
        active_slot = self.transfer is None \
            and requests[0].generation_id == self.generation_id \
            and requests[0].session_id == self.service_session_id \
            and (requests[0].kind is TransferKind.FILE
                 or self.status is not SftpTabStatus.ERROR) \
            and not any(record.open and (
                            record.request.kind is TransferKind.FILE
                            or record.request.generation_id == self.generation_id)
                        for record in self.transfer_journal)
        for request in requests:
            self.transfer_journal.append(SftpTransferRecord(
                request,
                QueueItemState.PREPARING if active_slot else QueueItemState.QUEUED))
            if active_slot:
                self.transfer = request
                self.transfer_progress = None
                self.transfer_result = None
                self._transfer_refresh_pending = False
                active_slot = False
        self.revision += 1

    def _pending_transfer_request(self, session_id: str,
                                  transfer_id: str) -> TransferRequest | None:
        return next((request for request in self.pending_transfer_batch
                     if request.session_id == session_id
                     and request.transfer_id == transfer_id), None)

    def _admit_batch_from_event(self, event: TransferProgress | TransferResult) -> None:
        request = self._pending_transfer_request(event.session_id, event.transfer_id)
        if request is not None and request.kind is not TransferKind.FILE:
            if event.session_id != self.service_session_id \
                    or (isinstance(event, TransferResult) and event.tree_summary is None):
                return
        if request is not None and (event.generation_id, event.owner_id,
                                    event.navigation_generation, event.direction) == (
                request.generation_id, request.owner_id,
                request.navigation_generation, request.direction):
            self.finish_batch_submission(self.pending_transfer_batch, True)

    def accept_transfer_progress(self, progress: TransferProgress) -> bool:
        if self.closed or progress.generation_id != self.generation_id:
            return False
        self._admit_batch_from_event(progress)
        record = self._journal_find(progress.session_id, progress.transfer_id)
        if record is None or record.result is not None:
            return False
        if record.request.kind is not TransferKind.FILE and (
                progress.session_id != self.service_session_id
                or record.request.generation_id != progress.generation_id
                or (record.state is not QueueItemState.QUEUED
                    and self.transfer != record.request)):
            return False
        if progress.generation_id != self.generation_id \
                or progress.state not in _RECORD_STATE_BY_PROGRESS:
            return False
        if (progress.owner_id, progress.navigation_generation,
                progress.direction) != (
                    record.request.owner_id,
                    record.request.navigation_generation,
                    record.request.direction):
            return False
        if record.progress is not None \
                and record.progress.state is TransferState.CANCELLING \
                and progress.state is not TransferState.CANCELLING:
            return False
        if record.state is QueueItemState.QUEUED:
            if self.transfer is not None:
                return False
            self.transfer = record.request
            self.transfer_progress = None
            self.transfer_result = None
        record = replace(record,
                         state=_RECORD_STATE_BY_PROGRESS[progress.state],
                         progress=progress)
        self._journal_replace(record)
        if self.transfer is not None \
                and self.transfer.transfer_id == progress.transfer_id \
                and self.transfer.session_id == progress.session_id:
            self.transfer_progress = progress
        self.revision += 1
        return True

    def accept_transfer(self, result: TransferResult) -> bool:
        if self.closed:
            return False
        if result.state not in _RECORD_STATE_BY_RESULT:
            return False
        self._admit_batch_from_event(result)
        record = self._journal_find(result.session_id, result.transfer_id)
        if record is None or record.result is not None:
            return False
        if result.generation_id > self.generation_id \
                or result.generation_id != record.request.generation_id \
                or result.owner_id != record.request.owner_id \
                or result.navigation_generation \
                != record.request.navigation_generation \
                or result.direction != record.request.direction:
            return False
        request = record.request
        summary = result.tree_summary
        if request.kind is not TransferKind.FILE:
            if summary is None or result.session_id != self.service_session_id:
                return False
            if (request.direction is TransferDirection.UPLOAD
                    and result.generation_id == self.generation_id
                    and (summary.created_directories or summary.published_files
                         or summary.unknown_mkdir or summary.unknown_publication
                         or summary.remaining_temps or summary.possible_temps)
                    and not self.evicted and self.canonical_path == request.parent_path
                    and self.navigation_generation == request.navigation_generation):
                self._transfer_refresh_pending = True
        record = replace(record,
                         state=_RECORD_STATE_BY_RESULT[result.state],
                         result=result, unseen=True)
        self._journal_replace(record)
        request = self.transfer
        if request is not None \
                and request.transfer_id == result.transfer_id \
                and request.session_id == result.session_id:
            self.transfer = None
            self.transfer_result = result
            self.transfer_progress = TransferProgress(
                result.session_id, result.generation_id, result.transfer_id,
                result.owner_id, result.navigation_generation, result.direction,
                result.state, result.bytes_transferred, result.total_bytes)
            if request.kind is TransferKind.FILE:
                self._transfer_refresh_pending = bool(
                    result.state is TransferState.SUCCEEDED
                    and result.direction is TransferDirection.UPLOAD
                    and not self.evicted and self.canonical_path == request.parent_path
                    and self.navigation_generation == request.navigation_generation
                    and not self._transfer_refresh_pending)
        self._journal_enforce_limits()
        self.revision += 1
        return True

    def _journal_find(self, session_id: str,
                      transfer_id: str) -> SftpTransferRecord | None:
        for record in self.transfer_journal:
            if record.request.session_id == session_id \
                    and record.request.transfer_id == transfer_id:
                return record
        return None

    def _journal_replace(self, record: SftpTransferRecord) -> None:
        for index, current in enumerate(self.transfer_journal):
            if current.request.session_id == record.request.session_id \
                    and current.request.transfer_id == record.request.transfer_id:
                self.transfer_journal[index] = record
                return

    def journal_holds(self, session_id: str, transfer_id: str) -> bool:
        identity = (session_id, transfer_id)
        return self._journal_find(*identity) is not None \
            or identity in self._journal_collapsed_ids \
            or self._pending_transfer_request(*identity) is not None

    def _journal_collapse(self, record: SftpTransferRecord) -> None:
        identity = (record.request.session_id, record.transfer_id)
        self._journal_collapsed_ids[identity] = None
        self._journal_collapsed_ids.move_to_end(identity)
        while len(self._journal_collapsed_ids) > TRANSFER_JOURNAL_COLLAPSED_LIMIT:
            self._journal_collapsed_ids.popitem(last=False)

    def mark_transfers_seen(self, transfer_ids) -> bool:
        ids = set(transfer_ids)
        changed = False
        for index, record in enumerate(self.transfer_journal):
            if record.unseen and record.transfer_id in ids:
                self.transfer_journal[index] = replace(record, unseen=False)
                changed = True
        if changed:
            self._journal_enforce_limits()
            self.revision += 1
        return changed

    def clear_journal_overflow(self) -> None:
        if self.journal_overflow:
            self.journal_overflow = 0
            self.revision += 1

    def _journal_enforce_limits(self) -> None:
        journal = self.transfer_journal
        seen_records = [record for record in journal
                        if record.result is not None and not record.unseen]
        excess = len(seen_records) - TRANSFER_JOURNAL_SEEN_LIMIT
        for seen in seen_records[:max(0, excess)]:
            for index, record in enumerate(journal):
                if record is seen:
                    del journal[index]
                    self._journal_collapse(record)
                    break
        unseen = sum(1 for record in journal
                     if record.result is not None and record.unseen)
        overflow = unseen - TRANSFER_JOURNAL_UNSEEN_LIMIT
        for _ in range(max(0, overflow)):
            for index, record in enumerate(journal):
                if record.result is not None and record.unseen:
                    del journal[index]
                    self._journal_collapse(record)
                    self.journal_overflow += 1
                    break

    @property
    def transfer_queue_open(self) -> bool:
        return bool(self.pending_transfer_batch) or any(
            record.open for record in self.transfer_journal)

    @property
    def transfer_queue_open_count(self) -> int:
        return sum(1 for record in self.transfer_journal if record.open)

    @property
    def has_unseen_transfers(self) -> bool:
        return self.journal_overflow > 0 or any(
            record.unseen for record in self.transfer_journal)

    def take_transfer_refresh(self) -> bool:
        refresh = self._transfer_refresh_pending and not self.evicted \
            and self.canonical_path is not None
        self._transfer_refresh_pending = False
        return refresh

    def begin_listing(self, request: SftpListingRequest, *,
                      preserve_operation: bool = False) -> bool:
        if self.closed or request.session_id != self.service_session_id \
                or request.generation_id != self.generation_id:
            return False
        self.navigation_generation = request.navigation_generation
        self.request_id = request.request_id
        self._clear_entries()
        self.canonical_path = None
        self.done = False
        self.truncated = False
        self.error = None
        if not preserve_operation:
            self.operation_result = None
            self.operation_error = None
        self._operation_refresh_pending = False
        self.evicted = False
        self.status = SftpTabStatus.LOADING
        self.revision += 1
        return True

    def accept_listing(self, result: SftpListingResult) -> bool:
        if self.closed or self.evicted or self.done \
                or result.session_id != self.service_session_id \
                or result.generation_id != self.generation_id:
            return False
        if self.request_id is not None and (
                self.navigation_generation,
                self.request_id,
        ) != (result.navigation_generation, result.request_id):
            return False
        self.navigation_generation = result.navigation_generation
        self.request_id = result.request_id
        if result.canonical_path is not None:
            self.canonical_path = result.canonical_path
        remaining = MAX_ENTRIES_PER_TAB - len(self.entries)
        self.entries.extend(result.entries[:max(0, remaining)])
        overflow = len(result.entries) > max(0, remaining)
        if result.done:
            self.done = True
            self.truncated = result.truncated
            self.error = result.error
        if overflow:
            self.done = True
            self.truncated = True
        if self.done and self.error is None:
            self.selected_raw.intersection_update(
                item.raw_filename for item in self.entries)
        if self.done:
            if self.error is not None:
                self.status = SftpTabStatus.ERROR
            elif self.truncated:
                self.status = SftpTabStatus.TRUNCATED
            elif self.entries:
                self.status = SftpTabStatus.FILES
            else:
                self.status = SftpTabStatus.EMPTY
        else:
            self.status = SftpTabStatus.LOADING
        self.revision += 1
        return True

    def set_selection(self, selected_raw) -> None:
        if self.closed:
            return
        values = set(selected_raw)
        self.selected_raw.clear()
        self.selected_raw.update(values)
        self.revision += 1

    def set_display(self, column: SftpSortColumn, descending: bool,
                    show_hidden: bool) -> bool:
        if self.closed:
            return False
        values = (column, bool(descending), bool(show_hidden))
        if values == (self.sort_column, self.sort_descending, self.show_hidden):
            return False
        self.sort_column, self.sort_descending, self.show_hidden = values
        self.revision += 1
        return True

    def snapshot(self) -> SftpTabSnapshot:
        return SftpTabSnapshot(
            owner_id=self.owner_id,
            service_session_id=self.service_session_id,
            generation_id=self.generation_id,
            navigation_generation=self.navigation_generation,
            request_id=self.request_id,
            canonical_path=self.canonical_path,
            entries=tuple(self.entries),
            selected_raw=frozenset(self.selected_raw),
            sort_column=self.sort_column,
            sort_descending=self.sort_descending,
            show_hidden=self.show_hidden,
            status=self.status,
            done=self.done,
            truncated=self.truncated,
            error=self.error,
            evicted=self.evicted,
            revision=self.revision,
            operation=self.operation,
            operation_result=self.operation_result,
            operation_error=self.operation_error,
            transfer=self.transfer,
            transfer_progress=self.transfer_progress,
            transfer_result=self.transfer_result,
            transfer_journal=tuple(self.transfer_journal),
            journal_overflow=self.journal_overflow,
        )

    def evict(self) -> None:
        if self.closed:
            return
        self._clear_entries()
        self.done = True
        self.truncated = False
        self.error = None
        self.evicted = True
        self.status = SftpTabStatus.EMPTY
        self.revision += 1

    def begin_close(self) -> None:
        if self.status is not SftpTabStatus.CLOSED:
            self.status = SftpTabStatus.CLOSING
            self.revision += 1

    def close(self) -> None:
        self._clear_listing(clear_path=True)
        self.selected_raw.clear()
        self.transfer_journal.clear()
        self.pending_transfer_batch = ()
        self._journal_collapsed_ids.clear()
        self.journal_overflow = 0
        self.status = SftpTabStatus.CLOSED
        self.revision += 1

    def _clear_entries(self) -> None:
        self.entries.clear()

    def _clear_listing(self, *, clear_path: bool) -> None:
        self._clear_entries()
        self.request_id = None
        self.navigation_generation = 0
        if clear_path:
            self.canonical_path = None
        self.done = False
        self.truncated = False
        self.error = None
        self.evicted = False
        self.operation = None
        self.operation_result = None
        self.operation_error = None
        self._operation_refresh_pending = False
        self.transfer = None
        self.transfer_progress = None
        self.transfer_result = None
        self._transfer_refresh_pending = False


class SftpTabStateStore:
    def __init__(self, total_limit: int = MAX_ENTRIES_TOTAL) -> None:
        self._states: OrderedDict[str, SftpTabState] = OrderedDict()
        self._total_limit = total_limit
        self._total_entries = 0

    @property
    def total_entries(self) -> int:
        return self._total_entries

    @property
    def owner_ids(self) -> tuple[str, ...]:
        return tuple(self._states)

    def register(self, state: SftpTabState) -> SftpTabState:
        previous = self._states.get(state.owner_id)
        if previous is state:
            self._states.move_to_end(state.owner_id)
            return state
        if previous is not None:
            self.remove(previous)
        self._states[state.owner_id] = state
        self._total_entries += len(state.entries)
        self.enforce_limits(protected=state.owner_id)
        return state

    def get(self, owner_id: str, *, touch: bool = False) -> SftpTabState | None:
        state = self._states.get(owner_id)
        if state is not None and touch:
            self._states.move_to_end(owner_id)
        return state

    def for_service(self, service_session_id: str) -> SftpTabState | None:
        return next((state for state in self._states.values()
                     if state.service_session_id == service_session_id), None)

    def accept(self, state: SftpTabState, result: SftpListingResult) -> bool:
        if self._states.get(state.owner_id) is not state:
            return False
        before = len(state.entries)
        accepted = state.accept_listing(result)
        if not accepted:
            return False
        self._total_entries += len(state.entries) - before
        self.enforce_limits(protected=state.owner_id)
        return True

    def entries_changed(self, state: SftpTabState, previous_count: int) -> None:
        if self._states.get(state.owner_id) is not state:
            return
        self._total_entries += len(state.entries) - previous_count
        self.enforce_limits(protected=state.owner_id)

    def enforce_limits(self, *, protected: str | None = None) -> None:
        while self._total_entries > self._total_limit:
            owner_id = next((key for key, state in self._states.items()
                             if key != protected and state.entries), None)
            if owner_id is None:
                break
            state = self._states[owner_id]
            self._total_entries -= len(state.entries)
            state.evict()

    def remove(self, state: SftpTabState) -> None:
        if self._states.get(state.owner_id) is not state:
            state.close()
            return
        self._total_entries -= len(state.entries)
        del self._states[state.owner_id]
        state.close()

    def clear(self) -> None:
        states = tuple(self._states.values())
        self._states.clear()
        self._total_entries = 0
        for state in states:
            state.close()
