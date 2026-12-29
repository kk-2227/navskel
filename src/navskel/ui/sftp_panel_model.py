from dataclasses import dataclass
import logging
import queue
import threading

from navskel.logging_setup import timed_lock
from navskel.sftp import (
    SftpEntryKind,
    SftpError,
    SftpErrorCode,
    SftpListingRequest,
    SftpListingResult,
    make_sftp_error,
)
from navskel.ui.sftp_format import FormattedSftpEntry, format_sftp_entry
from navskel.ui.sftp_tab_state import SftpSortColumn, SftpTabSnapshot

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SftpPanelUpdate:
    revision: int
    session_id: str
    generation_id: int
    navigation_generation: int
    request_id: str
    canonical_path: str | None
    appended: tuple[FormattedSftpEntry, ...] = ()
    visible_indices: tuple[int, ...] = ()
    order: tuple[int, ...] | None = None
    done: bool = False
    truncated: bool = False
    error: SftpError | None = None
    owner_id: str = ""
    rows: tuple[FormattedSftpEntry, ...] | None = None
    evicted: bool = False


class ListingAccumulator:
    def __init__(self) -> None:
        self._bound: tuple[str, int] | None = None
        self._identity: tuple[str, int, int, str] | None = None
        self.canonical_path: str | None = None
        self.entries = []
        self.done = False
        self.truncated = False
        self.error: SftpError | None = None

    def bind(self, session_id: str, generation_id: int) -> None:
        self._bound = (session_id, generation_id)
        self._identity = None
        self._clear_listing()

    def restore(self, snapshot: SftpTabSnapshot) -> None:
        self.bind(snapshot.service_session_id, snapshot.generation_id)
        if snapshot.request_id is not None:
            self._identity = (
                snapshot.service_session_id,
                snapshot.generation_id,
                snapshot.navigation_generation,
                snapshot.request_id,
            )
        self.canonical_path = snapshot.canonical_path
        self.entries = list(snapshot.entries)
        self.done = snapshot.done
        self.truncated = snapshot.truncated
        self.error = snapshot.error

    def begin(self, request: SftpListingRequest) -> bool:
        if self._bound != (request.session_id, request.generation_id):
            return False
        self._identity = (
            request.session_id,
            request.generation_id,
            request.navigation_generation,
            request.request_id,
        )
        self._clear_listing()
        return True

    def accept(self, result: SftpListingResult) -> bool:
        identity = (
            result.session_id,
            result.generation_id,
            result.navigation_generation,
            result.request_id,
        )
        if self._bound != (result.session_id, result.generation_id) or self.done:
            return False
        if self._identity is None:
            self._identity = identity
        if identity != self._identity:
            return False
        if result.canonical_path is not None:
            self.canonical_path = result.canonical_path
        self.entries.extend(result.entries)
        if result.done:
            self.done = True
            self.truncated = result.truncated
            self.error = result.error
        return True

    def _clear_listing(self) -> None:
        self.canonical_path = None
        self.entries = []
        self.done = False
        self.truncated = False
        self.error = None


def _name_key(row: FormattedSftpEntry):
    return row.entry.display_name.casefold(), row.entry.raw_filename


def _row_key(row: FormattedSftpEntry, column: SftpSortColumn):
    entry = row.entry
    if column is SftpSortColumn.NAME:
        return _name_key(row)
    if column is SftpSortColumn.TYPE:
        type_order = {
            SftpEntryKind.FILE: 0,
            SftpEntryKind.SYMLINK: 1,
            SftpEntryKind.OTHER: 2,
            SftpEntryKind.DIRECTORY: 0,
        }
        return type_order[entry.kind], _name_key(row)
    if column is SftpSortColumn.SIZE:
        return entry.size is None, entry.size or 0, _name_key(row)
    return entry.mtime is None, entry.mtime or 0, _name_key(row)


def build_visible_order(
    rows: list[FormattedSftpEntry] | tuple[FormattedSftpEntry, ...],
    column: SftpSortColumn = SftpSortColumn.NAME,
    descending: bool = False,
    show_hidden: bool = False,
) -> tuple[int, ...]:
    visible = [
        index for index, row in enumerate(rows)
        if show_hidden or not row.hidden
    ]
    directories = [
        index for index in visible
        if rows[index].entry.kind is SftpEntryKind.DIRECTORY
    ]
    others = [
        index for index in visible
        if rows[index].entry.kind is not SftpEntryKind.DIRECTORY
    ]
    key = lambda index: _row_key(rows[index], column)
    directories.sort(key=key, reverse=descending)
    others.sort(key=key, reverse=descending)
    return tuple(directories + others)


def selection_positions(
    rows: list[FormattedSftpEntry] | tuple[FormattedSftpEntry, ...],
    order: tuple[int, ...],
    selected_raw: set[bytes] | frozenset[bytes],
) -> tuple[int, ...]:
    return tuple(
        position for position, source_index in enumerate(order)
        if rows[source_index].raw_filename in selected_raw
    )


class SftpPanelController:
    def __init__(self, dispatch, on_update) -> None:
        self._dispatch = dispatch
        self._on_update = on_update
        self._commands = queue.Queue(maxsize=128)
        self._lock = threading.Lock()
        self._revision = 0
        self._closed = False
        self._thread = threading.Thread(
            target=self._run,
            name="sftp-panel-controller",
            daemon=True,
        )
        self._thread.start()

    @property
    def worker_name(self) -> str:
        return self._thread.name

    @property
    def has_active_worker(self) -> bool:
        return self._thread.is_alive()

    @property
    def closed(self) -> bool:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            return self._closed

    def is_current(self, revision: int) -> bool:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            return not self._closed and revision == self._revision

    def bind(self, session_id: str, generation_id: int,
             owner_id: str = "") -> int:
        revision = self._advance_revision()
        self._put(("bind", revision, session_id, generation_id, owner_id))
        return revision

    def restore(self, snapshot: SftpTabSnapshot) -> int:
        revision = self._advance_revision()
        self._put(("restore", revision, snapshot))
        return revision

    def begin(self, request: SftpListingRequest, owner_id: str = "") -> int:
        revision = self._advance_revision()
        self._put(("begin", revision, request, owner_id))
        return revision

    def accept(self, result: SftpListingResult, owner_id: str = "") -> bool:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            if self._closed:
                return False
            revision = self._revision
        return self._put(("result", revision, result, owner_id), fallback=result)

    def set_display(self, column: SftpSortColumn, descending: bool,
                    show_hidden: bool, owner_id: str = "") -> int:
        revision = self._advance_revision()
        self._put(("display", revision, column, descending, show_hidden, owner_id))
        return revision

    def set_sort(self, column: SftpSortColumn, descending: bool) -> int:
        revision = self._advance_revision()
        self._put(("sort", revision, column, descending))
        return revision

    def set_show_hidden(self, show_hidden: bool) -> int:
        revision = self._advance_revision()
        self._put(("hidden", revision, show_hidden))
        return revision

    def submit_transfer_work(self, work) -> bool:
        return self._put(("transfer-work", 0, work))

    def close(self) -> None:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            if self._closed:
                return
            self._closed = True
            self._revision += 1
        while True:
            try:
                self._commands.get_nowait()
            except queue.Empty:
                break
        try:
            self._commands.put_nowait(("stop", self._revision))
        except queue.Full:
            return

    def _advance_revision(self) -> int:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            if self._closed:
                return self._revision
            self._revision += 1
            return self._revision

    def _put(self, command, fallback: SftpListingResult | None = None) -> bool:
        with timed_lock(self._lock, "SftpPanelController._lock"):
            if self._closed:
                return False
        try:
            self._commands.put_nowait(command)
            return True
        except queue.Full:
            revision = command[1]
            if fallback is not None:
                self._publish(SftpPanelUpdate(
                    revision=revision,
                    session_id=fallback.session_id,
                    generation_id=fallback.generation_id,
                    navigation_generation=fallback.navigation_generation,
                    request_id=fallback.request_id,
                    canonical_path=fallback.canonical_path,
                    done=True,
                    error=make_sftp_error(SftpErrorCode.LISTING_FAILED),
                ))
            return False

    def _publish(self, update: SftpPanelUpdate) -> None:
        revision = update.revision

        def deliver() -> bool:
            if not self.is_current(revision):
                return False
            try:
                self._on_update(update)
            except Exception:
                _LOG.error("SFTP panel update failed", exc_info=False)
            return False

        try:
            self._dispatch(deliver)
        except Exception:
            _LOG.error("SFTP panel dispatch failed", exc_info=False)

    def _command_failed(self, accumulator, revision, owner_id="") -> None:
        if accumulator._identity is None:
            _LOG.error("SFTP panel background command failed", exc_info=False)
            return
        accumulator.done = True
        accumulator.error = make_sftp_error(SftpErrorCode.LISTING_FAILED)
        session_id, generation_id, navigation_generation, request_id = (
            accumulator._identity)
        self._publish(SftpPanelUpdate(
            revision=revision,
            session_id=session_id,
            generation_id=generation_id,
            navigation_generation=navigation_generation,
            request_id=request_id,
            canonical_path=accumulator.canonical_path,
            done=True,
            error=accumulator.error,
            owner_id=owner_id,
        ))

    def _run(self) -> None:
        accumulator = ListingAccumulator()
        rows: list[FormattedSftpEntry] = []
        column = SftpSortColumn.NAME
        descending = False
        show_hidden = False
        owner_id = ""
        while True:
            command = self._commands.get()
            if command[0] == "stop":
                break
            revision = command[1]
            if self.closed:
                break
            kind = command[0]
            if kind == "transfer-work":
                command[2]()
                continue
            if kind != "result" and not self.is_current(revision):
                continue
            appended: tuple[FormattedSftpEntry, ...] = ()
            visible_indices: tuple[int, ...] = ()
            if kind == "bind":
                accumulator.bind(command[2], command[3])
                owner_id = command[4]
                rows = []
                continue
            if kind == "restore":
                snapshot = command[2]
                accumulator.restore(snapshot)
                rows = []
                owner_id = snapshot.owner_id
                column = snapshot.sort_column
                descending = snapshot.sort_descending
                show_hidden = snapshot.show_hidden
                if snapshot.request_id is None and not snapshot.entries:
                    continue
                try:
                    rows = [format_sftp_entry(entry) for entry in snapshot.entries]
                    order = build_visible_order(rows, column, descending, show_hidden)
                except Exception:
                    rows = []
                    self._command_failed(accumulator, revision, owner_id)
                    continue
                self._publish(SftpPanelUpdate(
                    revision=revision,
                    session_id=snapshot.service_session_id,
                    generation_id=snapshot.generation_id,
                    navigation_generation=snapshot.navigation_generation,
                    request_id=snapshot.request_id or "",
                    canonical_path=snapshot.canonical_path,
                    order=order,
                    done=snapshot.done,
                    truncated=snapshot.truncated,
                    error=snapshot.error,
                    owner_id=owner_id,
                    rows=tuple(rows),
                    evicted=snapshot.evicted,
                ))
                continue
            if kind == "begin":
                owner_id = command[3]
                request = command[2]
                if accumulator._bound != (request.session_id, request.generation_id):
                    accumulator.bind(request.session_id, request.generation_id)
                accumulator.begin(request)
                rows = []
                continue
            if kind in ("sort", "hidden", "display"):
                if kind == "display":
                    column, descending, show_hidden, owner_id = command[2:6]
                elif kind == "sort":
                    column, descending = command[2], command[3]
                else:
                    show_hidden = command[2]
            elif kind == "result":
                result = command[2]
                owner_id = command[3]
                if not accumulator.accept(result):
                    continue
                try:
                    appended = tuple(
                        format_sftp_entry(entry) for entry in result.entries)
                except Exception:
                    self._command_failed(accumulator, revision, owner_id)
                    continue
                first_index = len(rows)
                rows.extend(appended)
                visible_indices = tuple(
                    first_index + offset
                    for offset, row in enumerate(appended)
                    if show_hidden or not row.hidden
                )
            else:
                continue
            if accumulator._identity is None:
                continue
            session_id, generation_id, navigation_generation, request_id = (
                accumulator._identity)
            order = None
            try:
                if kind in ("sort", "hidden", "display") or accumulator.done:
                    order = build_visible_order(rows, column, descending, show_hidden)
            except Exception:
                self._command_failed(accumulator, revision, owner_id)
                continue
            self._publish(SftpPanelUpdate(
                revision=revision,
                session_id=session_id,
                generation_id=generation_id,
                navigation_generation=navigation_generation,
                request_id=request_id,
                canonical_path=accumulator.canonical_path,
                appended=appended if kind == "result" else (),
                visible_indices=visible_indices if kind == "result" else (),
                order=order,
                done=accumulator.done,
                truncated=accumulator.truncated,
                error=accumulator.error,
                owner_id=owner_id,
                rows=(tuple(rows) if kind in ("sort", "hidden", "display")
                      else None),
            ))
        rows.clear()
        accumulator.entries.clear()
