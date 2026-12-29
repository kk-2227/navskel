from collections import OrderedDict
import logging
import os
import posixpath
from uuid import uuid4

from navskel.i18n import _, ngettext
from navskel.sftp import (
    SftpEntry,
    SftpEntryKind,
    SftpErrorCode,
    SftpOperationKind,
    SftpOperationRequest,
    SftpState,
    TransferDirection,
    TransferRequest,
    make_sftp_error,
)
from navskel.sftp_listing import safe_display_name
from navskel.sftp_queue import TRANSFER_QUEUE_CAPACITY
from navskel.sftp_transfers import prepare_transfer_batch
from navskel.ui.local_folder_state import LastLocalFolderState
from navskel.ui.sftp_panel_dialogs import _SftpPanelDialogs
from navskel.ui.sftp_panel_model import (
    SftpPanelController,
    SftpSortColumn,
    selection_positions,
)
from navskel.ui.sftp_panel_queue import _SftpPanelQueue
from navskel.ui.sftp_panel_orphans import _SftpPanelOrphans
from navskel.ui.sftp_tab_state import (
    SftpTabState,
    SftpTabStateStore,
    SftpTabStatus,
)
from navskel.ui.sftp_panel_table import (
    _SftpPanelTable,
    get_sftp_list_model_class as get_sftp_list_model_class,
    get_sftp_row_class as get_sftp_row_class,
)
from navskel.ui.sftp_panel_toolbar import _SftpPanelToolbar

class SftpPanel(_SftpPanelTable, _SftpPanelToolbar, _SftpPanelQueue, _SftpPanelDialogs,
                _SftpPanelOrphans):
    def __init__(self, *, local_folder_state=None) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import GLib, Gtk

        self._closed = False
        self._last_local_folder = local_folder_state or LastLocalFolderState()
        self._service = None
        self._state: SftpTabState | None = None
        self._states = SftpTabStateStore()
        self._on_connect = None
        self._on_transfer_update = None
        self._generation_id = None
        self._last_results = {}
        self._request_id = None
        self._canonical_path = None
        self._selected_raw: set[bytes] = set()
        self._rename_retry_for: bytes | None = None
        self._track_selection = True
        self._track_display = True
        self._done = False
        self._probe_column = None
        self.actions_button = None
        self._file_menu = None
        self._file_dialog = None
        self._orphan_dialog = None
        self._orphan_pending = None
        self._orphan_message = None
        self._file_dialog_owner = None
        self._transfer_dialog_owner = None
        self._transfer_cancellable = None
        self._tree_submission = None
        self.gtk_real_compare_calls = 0
        self._controller = SftpPanelController(GLib.idle_add, self._apply_update)
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

        self._build_toolbar(Gtk)

        self.truncated_banner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.truncated_banner.set_margin_start(6)
        self.truncated_banner.set_margin_end(6)
        self.truncated_banner.append(Gtk.Image(
            icon_name="dialog-warning-symbolic",
            tooltip_text=_("The listing is incomplete because the entry limit was reached.")))
        self.truncated_banner.append(Gtk.Label(
            label=_("The listing is incomplete because the entry limit was reached."),
            xalign=0,
            wrap=True,
            hexpand=True,
        ))
        self.truncated_banner.set_visible(False)
        self.widget.append(self.truncated_banner)

        self._build_operation_banner(Gtk)

        self._build_file_table(Gtk)

        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        self.stack.add_named(self._state_page(
            "dialog-information-symbolic", _("No file listing")), "no-data")
        self.stack.add_named(self._loading_page(
            _("Loading directory…"), spinner=True), "loading")
        self.stack.add_named(self._loading_page(
            _("Connecting to SFTP…"), spinner=True), "connecting")
        self.stack.add_named(self.scrolled, "files")
        self.empty_label = Gtk.Label(label=_("Directory is empty"), xalign=0)
        self.empty_page = self._state_page(
            "folder-open-symbolic", None, self.empty_label)
        self.empty_icon = self.empty_page.get_first_child()
        self.stack.add_named(self.empty_page, "empty")
        self.error_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.error_page = self._state_page(
            "dialog-error-symbolic", None, self.error_label)
        self.error_icon = self.error_page.get_first_child()
        self.retry_button = Gtk.Button(label=_("Retry"), halign=Gtk.Align.CENTER)
        self.retry_button.connect("clicked", self._connect_clicked)
        self.error_page.append(self.retry_button)
        self.stack.add_named(self.error_page, "error")
        self.connection_label = Gtk.Label(xalign=0, wrap=True)
        self.connection_page = self._state_page(
            "network-offline-symbolic", None, self.connection_label)
        self.connection_icon = self.connection_page.get_first_child()
        self.connect_button = Gtk.Button(label=_("Connect"), halign=Gtk.Align.CENTER)
        self.connect_button.connect("clicked", self._connect_clicked)
        self.connection_page.append(self.connect_button)
        self.stack.add_named(self.connection_page, "connection")
        unloaded_text = _("File data is not loaded. Refresh to load the directory.")
        self.unloaded_page = self._state_page(
            "folder-open-symbolic", unloaded_text)
        self.stack.add_named(self.unloaded_page, "unloaded")
        self.widget.append(self.stack)
        self._build_listing_status(Gtk)
        self.stack.set_visible_child_name("no-data")
        self._set_connected(False)

    def _state_page(self, icon_name, text, label=None):
        from gi.repository import Gtk

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        image = Gtk.Image(icon_name=icon_name, pixel_size=32, tooltip_text=text)
        box.append(image)
        box.append(label if label is not None else Gtk.Label(
            label=text, xalign=0, wrap=True))
        return box

    def _loading_page(self, text, *, spinner=False):
        from gi.repository import Gtk

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        translated = text
        if spinner:
            box.append(Gtk.Spinner(spinning=True, tooltip_text=translated))
        else:
            box.append(Gtk.Image(
                icon_name="dialog-information-symbolic", tooltip_text=translated))
        box.append(Gtk.Label(label=translated))
        return box

    def _resolve_state(self, service, owner_state=None):
        if owner_state is not None:
            return owner_state
        if service is None:
            return None
        return self._states.for_service(service.session_id)

    def bind_service(self, service, owner_state=None, on_connect=None,
                     on_transfer_update=None) -> None:
        if self._closed:
            return
        next_owner = owner_state.owner_id if owner_state is not None else (
            service.session_id if service is not None else None)
        current_owner = self._state.owner_id if self._state is not None else None
        if next_owner != current_owner or service is not self._service:
            self._dismiss_orphan_cleanup()
            self._dismiss_file_dialog()
            self._dismiss_file_menu()
            self._dismiss_transfer_dialog()
        if service is None:
            self._service = None
            self._state = None
            self._on_connect = None
            self._on_transfer_update = None
            self._generation_id = None
            self._request_id = None
            self._canonical_path = None
            self._selected_raw = set()
            self._done = False
            self._controller.bind("", -1)
            self._reset_model()
            self.stack.set_visible_child_name("no-data")
            self._set_connected(False)
            return
        state = self._resolve_state(service, owner_state)
        if state is None:
            state = SftpTabState(f"service:{service.session_id}", service.session_id)
        if state.service_session_id != service.session_id or not state.attempted:
            state.bind_service(service.session_id, service.generation_id)
        if not state.attempted and service.state is not SftpState.DISCONNECTED:
            state.apply_service_state(service.state, service.generation_id)
        self._states.register(state)
        self._service = service
        self._state = state
        self._on_connect = on_connect
        self._on_transfer_update = on_transfer_update
        self._generation_id = state.generation_id
        self._request_id = state.request_id
        self._canonical_path = state.canonical_path
        self._selected_raw = state.selected_raw
        self._done = state.done
        self._reset_model()
        self._restore_display_controls()
        self._set_connected(service.state is SftpState.CONNECTED)
        self._render_state(restoring=bool(state.entries))
        self._controller.bind(service.session_id, service.generation_id, state.owner_id)
        self._controller.restore(state.snapshot())

    def unbind_service(self, service, owner_state=None) -> None:
        state = self._resolve_state(service, owner_state)
        if state is not None:
            self.close_operation_dialogs(state.owner_id)
            self._states.remove(state)
        if service is self._service:
            self.bind_service(None)

    def begin_connection(self, service, owner_state) -> None:
        if self._closed:
            return
        previous_count = len(owner_state.entries)
        if not owner_state.begin_connection(service.generation_id + 1):
            return
        self._states.entries_changed(owner_state, previous_count)
        if service is self._service and owner_state is self._state:
            self._dismiss_orphan_cleanup()
            self._dismiss_transfer_dialog(owner_state.owner_id)
            self.bind_service(service, owner_state, self._on_connect,
                                  self._on_transfer_update)

    def accept_service_result(self, service, result, owner_state) -> bool:
        if self._closed or service is None:
            return False
        previous_count = len(owner_state.entries)
        previous_generation = owner_state.generation_id
        accepted = owner_state.apply_service_result(result)
        if not accepted:
            return False
        self._states.entries_changed(owner_state, previous_count)
        if service is self._service and owner_state is self._state:
            if previous_generation != result.generation_id:
                self.bind_service(service, owner_state, self._on_connect,
                                  self._on_transfer_update)
            else:
                self._sync_aliases()
                self._set_connected(service.state is SftpState.CONNECTED)
                self._render_state(restoring=False)
        return True

    def update_service_state(self, service, owner_state=None) -> None:
        if self._closed or service is not self._service:
            return
        state = self._resolve_state(service, owner_state)
        if state is None:
            return
        previous_count = len(state.entries)
        previous_generation = state.generation_id
        state.apply_service_state(service.state, service.generation_id)
        self._states.entries_changed(state, previous_count)
        if previous_generation != service.generation_id:
            self.bind_service(service, state, self._on_connect,
                                  self._on_transfer_update)
            return
        self._sync_aliases()
        self._set_connected(service.state is SftpState.CONNECTED)
        self._render_state(restoring=False)

    def _sync_aliases(self):
        state = self._state
        if state is None:
            return
        self._generation_id = state.generation_id
        self._request_id = state.request_id
        self._canonical_path = state.canonical_path
        self._selected_raw = state.selected_raw
        self._done = state.done

    def accept_listing(self, service, result, owner_state=None) -> bool:
        if self._closed or service is None:
            return False
        state = self._resolve_state(service, owner_state)
        if state is None or result.session_id != service.session_id \
                or result.generation_id != service.generation_id \
                or result.navigation_generation != service.navigation_generation:
            return False
        if state.request_id is None and self._last_results.get(
                (result.session_id, result.generation_id)) == (
                    result.navigation_generation, result.request_id):
            return False
        accepted = self._states.accept(state, result)
        if not accepted:
            return False
        self._last_results[(result.session_id, result.generation_id)] = (
            result.navigation_generation, result.request_id)
        self._update_operation_ui()
        if service is self._service and state is self._state:
            self._sync_aliases()
            if not self._controller.accept(result, state.owner_id):
                return False
            if not result.done and self.model.get_n_items() == 0:
                self.stack.set_visible_child_name("loading")
        return True

    def _connect_clicked(self, _button):
        callback = self._on_connect
        if callback is not None and not self._closed:
            callback()

    def _reset_model(self):
        self._rename_retry_for = None
        self._track_selection = False
        self.view.set_model(None)
        self.model.replace_rows((), ())
        self.model.set_parent_row(False)
        self.selection.unselect_all()
        self.view.set_model(self.selection)
        self._track_selection = True
        self.path_entry.set_text(self._canonical_path or "")
        self.truncated_banner.set_visible(False)
        self._update_status_line()

    def _render_state(self, *, restoring: bool):
        state = self._state
        if state is None:
            self.stack.set_visible_child_name("no-data")
            return
        if state.evicted:
            self.stack.set_visible_child_name("unloaded")
            return
        if state.status is SftpTabStatus.CONNECTING:
            self.stack.set_visible_child_name("connecting")
            return
        if state.status in (SftpTabStatus.DISCONNECTED, SftpTabStatus.CLOSING,
                            SftpTabStatus.CLOSED):
            text = _("Closing SFTP…") if state.status is SftpTabStatus.CLOSING \
                else _("SFTP is not connected")
            self.connection_label.set_text(text)
            self.connection_icon.set_tooltip_text(text)
            self.connect_button.set_label(
                _("Retry") if state.attempted else _("Connect"))
            self.connect_button.set_visible(
                state.status is SftpTabStatus.DISCONNECTED
                and self._on_connect is not None)
            self.stack.set_visible_child_name("connection")
            return
        if state.status is SftpTabStatus.ERROR:
            self._show_error(state.error)
            return
        if restoring or state.status is SftpTabStatus.LOADING:
            self.stack.set_visible_child_name("loading")
            return
        self.truncated_banner.set_visible(state.truncated)
        if self.model.get_n_items() > 0:
            self.stack.set_visible_child_name("files")
        else:
            empty_text = _("No visible files") if self.model.rows \
                else _("Directory is empty")
            self.empty_label.set_text(empty_text)
            self.empty_icon.set_tooltip_text(empty_text)
            self.stack.set_visible_child_name("empty")

    def _show_error(self, error):
        if error is None:
            self.stack.set_visible_child_name("no-data")
            return
        self.error_label.set_text(error.message)
        self.error_icon.set_tooltip_text(error.message)
        connected = self._service is not None \
            and self._service.state is SftpState.CONNECTED
        self.retry_button.set_visible(not connected and self._on_connect is not None)
        self.stack.set_visible_child_name("error")

    def _apply_update(self, update):
        service = self._service
        state = self._state
        if self._closed or service is None or state is None \
                or update.owner_id != state.owner_id \
                or update.session_id != service.session_id \
                or update.generation_id != service.generation_id \
                or update.navigation_generation != service.navigation_generation \
                or not self._controller.is_current(update.revision):
            return
        if update.request_id and state.request_id is not None \
                and update.request_id != state.request_id:
            return
        if update.request_id:
            self._request_id = update.request_id
        self._last_results[(update.session_id, update.generation_id)] = (
            update.navigation_generation, update.request_id)
        if update.canonical_path is not None:
            self._canonical_path = update.canonical_path
            if not self.path_entry.has_focus():
                self.path_entry.set_text(update.canonical_path)
        # Set the parent-row flag before replacing rows to avoid a second full model update.
        if update.rows is not None:
            self._pre_set_parent_row(len(update.order or ()))
            self._replace_rows(update.rows, update.order or ())
        else:
            if update.appended:
                expected = len(self.model.order) + len(update.visible_indices)
                self._pre_set_parent_row(expected)
                self.model.append_rows(update.appended, update.visible_indices)
            if update.order is not None:
                self._pre_set_parent_row(len(update.order))
                self._replace_order(update.order)
        self._update_parent_row()
        self._done = update.done
        self.truncated_banner.set_visible(update.truncated)
        if update.evicted:
            self.stack.set_visible_child_name("unloaded")
        elif update.error is not None:
            if state.error is None:
                state.error = update.error
                state.done = True
                state.status = SftpTabStatus.ERROR
            self._show_error(update.error)
        elif not update.request_id:
            self._render_state(restoring=False)
        elif update.done:
            if self.model.get_n_items() == 0:
                empty_text = (
                    _("No visible files") if self.model.rows else _("Directory is empty"))
                self.empty_label.set_text(empty_text)
                self.empty_icon.set_tooltip_text(empty_text)
                self.stack.set_visible_child_name("empty")
            else:
                self.stack.set_visible_child_name("files")
        elif self.model.get_n_items() == 0:
            self.stack.set_visible_child_name("loading")
        else:
            self.stack.set_visible_child_name("files")
        self._update_status_line()
        self._update_operation_ui()

    def close(self):
        if self._closed:
            return
        self._dismiss_file_dialog()
        self._dismiss_orphan_cleanup()
        self._dismiss_transfer_dialog()
        self._dismiss_file_menu()
        self._closed = True
        self._controller.close()
        self._states.clear()
        self.view.set_model(None)
        self.selection.set_model(None)
        self.model.cache.clear()
        self.model.rows.clear()
        self.model.order.clear()
        self._selected_raw.clear()
        self._last_results.clear()
        self._set_connected(False)

    @property
    def has_active_worker(self) -> bool:
        return self._controller.has_active_worker or self._last_local_folder.has_active_worker

    def close_when_window_hidden(self, window):
        from gi.repository import GLib

        def check_hidden():
            if not window.get_visible():
                self.close()
            return False

        GLib.idle_add(check_hidden)
        return False
