import logging
import os
from uuid import uuid4

from navskel.i18n import _
from navskel.sftp import (
    SftpEntryKind,
    SftpErrorCode,
    SftpOperationKind,
    SftpOperationRequest,
    SftpState,
    TransferDirection,
    TransferKind,
    make_sftp_error,
)
from navskel.sftp_queue import TRANSFER_QUEUE_CAPACITY

_LOG = logging.getLogger("navskel.ui.sftp_panel")


class _SftpPanelDialogs:
    def _can_mutate(self) -> bool:
        state = self._state
        return bool(not self._closed and self._service is not None
                    and self._service.state is SftpState.CONNECTED
                    and state is not None and not state.closed
                    and not state.evicted and state.done and self._done
                    and state.canonical_path is not None
                    and self._canonical_path == state.canonical_path
                    and self._request_id == state.request_id
                    and len(self.model.rows) == len(state.entries)
                    and state.operation is None
                    and not state.transfer_queue_open)

    def _show_file_menu(self, anchor, x, y, *, context_empty=False) -> None:
        from gi.repository import Gdk, GLib, Gtk

        can_mutate = self._can_mutate()
        can_submit = self._can_submit_transfer()
        if not (can_mutate or can_submit):
            return
        self._dismiss_file_menu()
        context = self._transfer_context()
        entries = () if context_empty else self._selected_entries()
        popover = Gtk.Popover()
        popover.set_name("sftp-file-menu")
        popover.set_parent(anchor)
        popover.set_position(Gtk.PositionType.BOTTOM)
        popover.set_has_arrow(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        items = (
            (_("Create directory"), self._open_mkdir, can_mutate),
            (_("Rename"), self._open_rename, can_mutate and len(entries) == 1),
            (_("Delete"), self._open_delete, can_mutate and bool(entries)),
            (_("Upload"), self._open_upload, can_mutate and can_submit),
            (_("Upload folder..."), self._open_upload_folder,
             can_submit and self._tree_transfer_capacity() > 0),
            (_("Download"), self._open_download,
             can_mutate and can_submit and bool(entries)),
        )
        if getattr(self._service, "orphan_cleanup_available", False):
            items += ((_("Clean up temporary uploads…"), self._open_orphan_cleanup,
                       self._can_scan_orphans()),)
        for label, callback, sensitive in items:
            button = Gtk.Button(label=label, sensitive=sensitive)
            button.set_has_frame(False)

            def activate(_button, selected=callback):
                popover.popdown()
                GLib.idle_add(self._run_menu_action, selected, context)

            button.connect("clicked", activate)
            box.append(button)
        popover.set_child(box)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover.connect("closed", lambda current: GLib.idle_add(
            self._unparent_file_menu, current))
        self._file_menu = popover
        popover.popup()

    def _run_menu_action(self, callback, context) -> bool:
        if self._same_transfer_context(context):
            callback()
        return False

    def _unparent_file_menu(self, popover) -> bool:
        if popover.get_parent() is not None:
            popover.unparent()
        if self._file_menu is popover:
            self._file_menu = None
        return False

    def _dismiss_file_menu(self) -> None:
        if self._file_menu is not None:
            self._file_menu.popdown()

    def _open_mkdir(self) -> None:
        if not self._can_mutate():
            return
        from navskel.ui.sftp_file_dialogs import SftpNameDialog

        self._open_name_dialog(
            SftpNameDialog, _("Create SFTP directory"), "", None, None)

    def _open_rename(self) -> None:
        entries = self._selected_entries()
        if not self._can_mutate() or len(entries) != 1:
            return
        from navskel.ui.sftp_file_dialogs import SftpNameDialog

        entry = entries[0]
        initial = entry.filename if entry.filename is not None else ""
        self._open_name_dialog(
            SftpNameDialog, _("Rename SFTP item"), initial,
            entry.raw_filename, entry.raw_filename)

    def _open_name_dialog(self, dialog_class, title, initial,
                          old_raw, rename_raw) -> None:
        state = self._state
        service = self._service
        if state is None or service is None:
            return
        self._dismiss_file_dialog()
        owner_id = state.owner_id
        had_focus = self._focus_is_in_table()

        def finished(name):
            if self._file_dialog_owner != owner_id:
                return
            self._file_dialog = None
            self._file_dialog_owner = None
            if self._state is not state or self._service is not service:
                return
            if had_focus:
                self.view.grab_focus()
            if name is None:
                return
            encoded = name.encode("utf-8")
            if rename_raw is not None and encoded == rename_raw:
                return
            kind = SftpOperationKind.RENAME if old_raw is not None \
                else SftpOperationKind.MKDIR
            names = (old_raw,) if old_raw is not None else (encoded,)
            self._start_operation(
                kind, names, new_name=encoded if old_raw is not None else None)

        self._file_dialog_owner = owner_id
        self._file_dialog = dialog_class(
            self.widget.get_root(), title, initial, finished)

    def _open_delete(self) -> None:
        entries = self._selected_entries()
        if not self._can_mutate() or not entries:
            return
        from navskel.ui.sftp_file_dialogs import SftpDeleteDialog

        state = self._state
        service = self._service
        owner_id = state.owner_id
        had_focus = self._focus_is_in_table()
        self._dismiss_file_dialog()
        names = tuple(entry.raw_filename for entry in entries)
        has_directory = any(entry.kind is SftpEntryKind.DIRECTORY
                            for entry in entries)

        def finished(accepted):
            if self._file_dialog_owner != owner_id:
                return
            self._file_dialog = None
            self._file_dialog_owner = None
            if self._state is not state or self._service is not service:
                return
            if had_focus:
                self.view.grab_focus()
            if accepted:
                self._start_operation(SftpOperationKind.DELETE, names)

        self._file_dialog_owner = owner_id
        self._file_dialog = SftpDeleteDialog(
            self.widget.get_root(), len(names), has_directory, finished)

    def _open_upload(self) -> None:
        if self._can_submit_transfer():
            self._choose_transfer_file(TransferDirection.UPLOAD)

    def _open_upload_folder(self) -> None:
        if self._can_submit_transfer() and self._tree_transfer_capacity() > 0:
            self._choose_transfer_file(TransferDirection.UPLOAD, folder_upload=True)

    def _open_download(self) -> None:
        if not self._can_submit_transfer():
            return
        selected = self._download_selection()
        count = selected.get_size()
        if not count:
            return
        if count > TRANSFER_QUEUE_CAPACITY:
            self._reject_oversized_selection(count)
            return
        entries = tuple(self.model.row_at(selected.get_nth(i)).entry
                        for i in range(count))
        if count == 1 and entries[0].kind is SftpEntryKind.DIRECTORY:
            free = self._tree_transfer_capacity(TransferKind.RECURSIVE_DOWNLOAD)
            if free:
                self._choose_transfer_file(TransferDirection.DOWNLOAD, entries)
            else:
                self._report_transfer_capacity(1, free)
        elif all(entry.kind is SftpEntryKind.FILE for entry in entries):
            self._choose_transfer_file(TransferDirection.DOWNLOAD, entries)
        else:
            self.status_line.set_text(_(
                "Select regular files or one folder to download."))

    def _choose_transfer_file(self, direction, entries=(), *, folder_upload=False) -> None:
        _LOG.debug("Transfer file chooser open: direction=%s", direction.value)
        if not self._can_submit_transfer():
            _LOG.debug("Transfer file chooser close: direction=%s reason=busy",
                       direction.value)
            return
        from gi.repository import Gio, Gtk
        from navskel.ui import log_failure

        context = self._transfer_context()
        multiple = direction is TransferDirection.UPLOAD and not folder_upload
        folder_download = (direction is TransferDirection.DOWNLOAD and len(entries) == 1
                           and entries[0].kind is SftpEntryKind.DIRECTORY)
        state = context[1]
        parent_path = state.canonical_path
        owner_id = state.owner_id
        self._dismiss_transfer_dialog()
        dialog = Gtk.FileDialog(
            title=_("Select a folder to upload") if folder_upload
            else _("Select files to upload") if multiple
            else _("Select a download folder"))
        dialog.set_modal(True)
        initial_folder = self._last_local_folder.initial_folder()
        set_initial_folder = getattr(dialog, "set_initial_folder", None)
        if initial_folder is not None and callable(set_initial_folder):
            set_initial_folder(Gio.File.new_for_path(initial_folder))
        cancellable = Gio.Cancellable()
        self._transfer_dialog_owner = owner_id
        self._transfer_cancellable = cancellable

        def chosen(source, result):
            _LOG.debug("Transfer file chooser callback entry: direction=%s",
                       direction.value)
            if self._transfer_cancellable is not cancellable:
                _LOG.debug("Transfer file chooser callback exit: stale=1")
                return
            self._transfer_dialog_owner = None
            self._transfer_cancellable = None
            _LOG.debug("Transfer file chooser close: direction=%s", direction.value)
            try:
                finish = source.open_multiple_finish if multiple \
                    else source.select_folder_finish
                selected = finish(result)
            except Exception as exc:
                dismissed = False
                matches = getattr(exc, "matches", None)
                if callable(matches):
                    try:
                        dismissed = matches(Gio.io_error_quark(),
                                            Gio.IOErrorEnum.CANCELLED) or matches(
                            Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED) or matches(
                            Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED)
                    except Exception:
                        dismissed = False
                if not dismissed:
                    if not folder_upload:
                        log_failure("выбор локального файла SFTP", exc)
                    if self._transfer_context_is_current(context):
                        self.status_line.set_text(_("Could not open the file chooser."))
                return
            if selected is None:
                return
            if folder_upload:
                if not self._same_transfer_context(context) \
                        or state.canonical_path != parent_path:
                    return
                if not self._can_submit_transfer():
                    self.status_line.set_text(
                        make_sftp_error(SftpErrorCode.OPERATION_BUSY).message)
                    return
                free = self._tree_transfer_capacity()
                if not free:
                    self._report_transfer_capacity(1, free)
                    return
                path = selected.get_path()
                if path is None:
                    self.status_line.set_text(_("Select only local files or folders."))
                    return
                self._start_folder_upload(context, path)
                return
            if not self._check_transfer_context(context):
                return
            if multiple:
                count = selected.get_n_items()
                if count > TRANSFER_QUEUE_CAPACITY:
                    self._reject_oversized_selection(count)
                    return
                paths = tuple(selected.get_item(i).get_path() for i in range(count))
                items = tuple((os.path.basename(os.fsencode(path)), path)
                              for path in paths if path is not None)
                if len(items) != count:
                    self.status_line.set_text(_("Select only local files or folders."))
                    return
            else:
                path = selected.get_path()
                if path is None:
                    self.status_line.set_text(_("Select only local files or folders."))
                    return
                if folder_download:
                    self._start_tree_transfer(context, path, entries[0].raw_filename,
                                              direction, TransferKind.RECURSIVE_DOWNLOAD)
                    return
                items = tuple((entry.raw_filename, path) for entry in entries)
            if items:
                self._start_transfer(direction, items)
            _LOG.debug("Transfer file chooser callback exit: direction=%s",
                       direction.value)

        try:
            show = dialog.open_multiple if multiple \
                else dialog.select_folder
            show(self.widget.get_root(), cancellable, chosen)
        except Exception as exc:
            self._dismiss_transfer_dialog(owner_id)
            if not folder_upload:
                log_failure("открытие диалога передачи SFTP", exc)
            self.status_line.set_text(_("Could not open the file chooser."))

    def _dismiss_transfer_dialog(self, owner_id=None) -> None:
        submission = self._tree_submission
        if submission is not None and (owner_id is None or submission[0] == owner_id):
            self._tree_submission = None
            submission[1].set()
        if owner_id is not None and self._transfer_dialog_owner != owner_id:
            return
        cancellable = self._transfer_cancellable
        self._transfer_dialog_owner = None
        self._transfer_cancellable = None
        if cancellable is not None:
            _LOG.debug("Transfer file chooser close: reason=dismissed")
            cancellable.cancel()

    def _start_operation(self, kind, names, *, new_name=None) -> None:
        service = self._service
        state = self._state
        if not self._can_mutate() or service is None or state is None:
            return
        request = SftpOperationRequest(
            session_id=service.session_id,
            generation_id=service.generation_id,
            operation_id=uuid4().hex,
            owner_id=state.owner_id,
            navigation_generation=state.navigation_generation,
            parent_path=state.canonical_path,
            kind=kind,
            names=tuple(names),
            new_name=new_name,
        )
        if not state.begin_operation(request):
            return
        self._sync_aliases()
        self._update_operation_ui()
        immediate = service.submit_operation(request)
        if immediate is not None:
            self.accept_operation(service, immediate, state)

    def _dismiss_file_dialog(self, owner_id=None) -> None:
        dialog = self._file_dialog
        owner = self._file_dialog_owner
        if dialog is None or owner_id is not None and owner != owner_id:
            return
        self._file_dialog = None
        self._file_dialog_owner = None
        dialog.cancel()

    def close_operation_dialogs(self, owner_id) -> None:
        if self._state is not None and self._state.owner_id == owner_id:
            self._dismiss_orphan_cleanup()
            self._dismiss_file_menu()
        self._dismiss_file_dialog(owner_id)
        self._dismiss_transfer_dialog(owner_id)

    def accept_operation(self, service, result, owner_state=None) -> bool:
        if self._closed or service is None:
            return False
        state = self._resolve_state(service, owner_state)
        if state is None or result.session_id != service.session_id \
                or result.generation_id != service.generation_id:
            return False
        if not state.accept_operation(result):
            return False
        if service is self._service and state is self._state:
            self._sync_aliases()
        self._update_operation_ui()
        if state.take_operation_refresh() \
                and service.state is SftpState.CONNECTED \
                and service.navigation_generation == result.navigation_generation \
                and service.current_path == result.parent_path \
                and state.canonical_path == result.parent_path:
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
