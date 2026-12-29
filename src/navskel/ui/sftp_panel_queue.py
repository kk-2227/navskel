import os
from threading import Event

from navskel.i18n import _
from navskel.sftp import (
    SftpErrorCode,
    SftpState,
    TransferDirection,
    TransferKind,
    TransferRequest,
    make_sftp_error,
)
from navskel.sftp_listing import safe_display_name
from navskel.sftp_transfers import prepare_transfer_batch


class _SftpPanelQueue:
    def _can_submit_transfer(self) -> bool:
        state = self._state
        return bool(not self._closed and self._service is not None
                    and self._service.state is SftpState.CONNECTED
                    and state is not None and not state.closed
                    and not state.evicted and state.done and self._done
                    and state.canonical_path is not None
                    and self._canonical_path == state.canonical_path
                    and self._request_id == state.request_id
                    and len(self.model.rows) == len(state.entries)
                    and state.operation is None and not state.pending_transfer_batch)

    def _transfer_context(self):
        state = self._state
        return self._service, state, state.generation_id, state.navigation_generation

    def _same_transfer_context(self, context) -> bool:
        service, state, generation, navigation = context
        return not self._closed and not state.closed \
            and self._service is service and self._state is state \
            and state.generation_id == generation \
            and state.navigation_generation == navigation

    def _transfer_context_is_current(self, context) -> bool:
        return self._same_transfer_context(context) and self._can_submit_transfer()

    def _tree_transfer_capacity(self, kind=TransferKind.RECURSIVE_UPLOAD) -> int:
        service, state, generation, navigation = self._transfer_context()
        if service.generation_id != generation \
                or service.navigation_generation != navigation \
                or service.current_path != state.canonical_path:
            return 0
        capacity = getattr(service, "transfer_admissible_capacity", None)
        return capacity(kind=kind) if callable(capacity) else 0

    def _check_transfer_context(self, context) -> bool:
        if self._transfer_context_is_current(context):
            return True
        service, state, generation, _navigation = context
        if not self._closed and not state.closed and self._service is service \
                and self._state is state and state.generation_id == generation:
            self.status_line.set_text(_(
                "The file list changed or is busy. Try selecting the files again."))
        return False

    def _report_transfer_capacity(self, count: int, free: int) -> None:
        self.status_line.set_text(_(
            "Selected: %(selected)d. Free transfer slots: %(free)d.") % {
                "selected": count, "free": free})

    def _reject_oversized_selection(self, count: int) -> None:
        context = self._transfer_context()

        def finished(free):
            if self._check_transfer_context(context):
                if free is not None:
                    self._report_transfer_capacity(count, free)
                else:
                    self.status_line.set_text(
                        make_sftp_error(SftpErrorCode.TRANSFER_FAILED).message)

        self._run_transfer_work(context[0].transfer_admissible_capacity, finished)

    def _run_transfer_work(self, work, finished) -> bool:
        from gi.repository import GLib
        from navskel.ui import log_failure

        def run():
            try:
                result = work()
            except Exception as exc:
                log_failure("подготовка пакета передач SFTP", exc)
                GLib.idle_add(finished, None)
            else:
                GLib.idle_add(finished, result)

        if self._controller.submit_transfer_work(run):
            return True
        self.status_line.set_text(make_sftp_error(SftpErrorCode.OPERATION_BUSY).message)
        return False

    def _start_transfer(self, direction, items) -> None:
        context = self._transfer_context()
        service, state, generation, navigation = context
        on_update = self._on_transfer_update
        requests = tuple(TransferRequest(
            service.session_id, generation, state._next_transfer_id(),
            state.owner_id, navigation, state.canonical_path, direction,
            raw_name, local_path) for raw_name, local_path in items)

        def prepared(result):
            if not self._check_transfer_context(context):
                return
            if result is None:
                self.status_line.set_text(make_sftp_error(SftpErrorCode.TRANSFER_FAILED).message)
                return
            ordered, conflict = result
            if conflict is not None:
                first, second = map(safe_display_name, conflict)
                self.status_line.set_text(_(
                    "Conflicting names in the selection: %(first)s and %(second)s.") % {
                        "first": first, "second": second})
                return
            state.pending_transfer_batch = ordered
            self._update_operation_ui()

            def submitted(result):
                error, free = result or (SftpErrorCode.TRANSFER_FAILED, None)
                state.finish_batch_submission(ordered, error is None)
                if self._closed or state.closed:
                    return
                if error is None:
                    path = ordered[0].local_path
                    if direction is TransferDirection.UPLOAD:
                        self._last_local_folder.remember_file(path)
                    else:
                        self._last_local_folder.remember_folder(path)
                    if callable(on_update):
                        on_update()
                if self._state is state:
                    self._update_operation_ui()
                    if error is SftpErrorCode.OPERATION_BUSY and free is not None:
                        self._report_transfer_capacity(len(items), free)
                    elif error is not None:
                        self.status_line.set_text(make_sftp_error(error).message)

            if not self._run_transfer_work(
                    lambda: service.submit_transfers(ordered), submitted):
                state.finish_batch_submission(ordered, False)
                self._update_operation_ui()

        self._run_transfer_work(lambda: prepare_transfer_batch(requests), prepared)

    def _start_folder_upload(self, context, path: str) -> None:
        try:
            raw_name = os.path.basename(os.fsencode(path).rstrip(b"/"))
        except (TypeError, UnicodeError):
            self.status_line.set_text(make_sftp_error(SftpErrorCode.INVALID_PATH).message)
            return
        self._start_tree_transfer(context, path, raw_name, TransferDirection.UPLOAD,
                                  TransferKind.RECURSIVE_UPLOAD)

    def _start_tree_transfer(self, context, path: str, raw_name: bytes,
                             direction: TransferDirection, kind: TransferKind) -> None:
        service, state, generation, navigation = context
        request = TransferRequest(
            service.session_id, generation, state._next_transfer_id(),
            state.owner_id, navigation, state.canonical_path, direction, raw_name, path, kind)
        requests = (request,)
        on_update = self._on_transfer_update
        invalidated = Event()
        submission = (state.owner_id, invalidated)
        self._tree_submission = submission
        state.pending_transfer_batch = requests
        self._update_operation_ui()

        def submit():
            if invalidated.is_set():
                return SftpErrorCode.CANCELLED, None
            return service.submit_transfers(requests)

        def submitted(result):
            if self._tree_submission is submission:
                self._tree_submission = None
            error, free = result or (SftpErrorCode.TRANSFER_FAILED, None)
            state.finish_batch_submission(requests, error is None)
            if self._closed or state.closed:
                return
            if error is None and callable(on_update):
                on_update()
            if self._state is state and self._service is service:
                self._update_operation_ui()
            if not self._same_transfer_context(context) \
                    or service.generation_id != generation or invalidated.is_set():
                return
            if error is None:
                self._last_local_folder.remember_folder(path)
            elif error is SftpErrorCode.OPERATION_BUSY and free is not None:
                self._report_transfer_capacity(1, free)
            else:
                self.status_line.set_text(make_sftp_error(error).message)

        if not self._run_transfer_work(submit, submitted):
            self._tree_submission = None
            state.finish_batch_submission(requests, False)
            self._update_operation_ui()

    def accept_transfer_progress(self, service, progress, owner_state=None) -> bool:
        if self._closed or service is None \
                or progress.session_id != service.session_id \
                or progress.generation_id != service.generation_id:
            return False
        state = self._resolve_state(service, owner_state)
        if state is None or not state.accept_transfer_progress(progress):
            return False
        if service is self._service and state is self._state:
            self._sync_aliases()
        self._update_operation_ui()
        return True

    def accept_transfer(self, service, result, owner_state=None) -> bool:
        if self._closed or service is None:
            return False
        state = self._resolve_state(service, owner_state)
        if state is None or result.session_id != service.session_id:
            return False
        # An older generation may complete an item only while this tab still owns it.
        if result.generation_id != service.generation_id \
                and not state.journal_holds(result.session_id,
                                            result.transfer_id):
            return False
        if not state.accept_transfer(result):
            return False
        if service is self._service and state is self._state:
            self._sync_aliases()
        self._update_operation_ui()
        if state.take_transfer_refresh() \
                and service.state is SftpState.CONNECTED \
                and service.generation_id == result.generation_id \
                and service.navigation_generation == result.navigation_generation \
                and service.current_path == state.canonical_path:
            request = service.refresh()
            previous_count = len(state.entries)
            if state.begin_listing(request, preserve_operation=True):
                self._states.entries_changed(state, previous_count)
                if service is self._service and state is self._state:
                    self._sync_aliases()
                    self._controller.begin(request, state.owner_id)
                    self._reset_model()
                    self.stack.set_visible_child_name("loading")
                self._update_operation_ui()
        return True
