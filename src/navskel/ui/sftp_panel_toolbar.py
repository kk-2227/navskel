from navskel.i18n import _, ngettext
from navskel.sftp import SftpOperationKind, SftpState
from navskel.ui.sftp_tab_state import SftpTabStatus


class _SftpPanelToolbar:
    def _build_toolbar(self, Gtk) -> None:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_name("sftp-panel-toolbar")
        row.set_margin_start(6)
        row.set_margin_end(6)
        self.up_button = Gtk.Button(
            icon_name="go-up-symbolic", tooltip_text=_("Parent directory"))
        self.up_button.set_name("sftp-up")
        self.up_button.set_valign(Gtk.Align.CENTER)
        self.up_button.connect("clicked", self._navigate_up)
        row.append(self.up_button)
        self.refresh_button = Gtk.Button(
            icon_name="view-refresh-symbolic", tooltip_text=_("Refresh listing"))
        self.refresh_button.set_name("sftp-refresh")
        self.refresh_button.set_valign(Gtk.Align.CENTER)
        self.refresh_button.connect("clicked", self._refresh)
        row.append(self.refresh_button)
        self.path_entry = Gtk.Entry(placeholder_text=_("Path"), hexpand=True)
        self.path_entry.set_name("sftp-path-entry")
        self.path_entry.connect("activate", self._navigate_path)
        row.append(self.path_entry)
        self.upload_button = Gtk.Button(label=_("↑ Upload…"))
        self.upload_button.set_name("sftp-upload")
        self.upload_button.set_valign(Gtk.Align.CENTER)
        self.upload_button.set_tooltip_text(_("Upload"))
        self.upload_button.connect("clicked", lambda _b: self._open_upload())
        row.append(self.upload_button)
        self.download_button = Gtk.Button(label=_("↓ Download"))
        self.download_button.set_name("sftp-download")
        self.download_button.set_valign(Gtk.Align.CENTER)
        self.download_button.set_tooltip_text(_("Download"))
        self.download_button.connect("clicked", lambda _b: self._open_download())
        row.append(self.download_button)
        self.mkdir_button = Gtk.Button(label=_("+ Directory"))
        self.mkdir_button.set_name("sftp-mkdir")
        self.mkdir_button.set_valign(Gtk.Align.CENTER)
        self.mkdir_button.set_tooltip_text(_("Create directory"))
        self.mkdir_button.connect("clicked", lambda _b: self._open_mkdir())
        row.append(self.mkdir_button)
        self.hidden_button = Gtk.ToggleButton(
            label=_("Hidden files"), tooltip_text=_("Show hidden files"))
        self.hidden_button.set_name("sftp-hidden-toggle")
        self.hidden_button.connect("toggled", self._toggle_hidden)
        self.widget.append(row)

    def _build_operation_banner(self, Gtk) -> None:
        self.operation_banner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.operation_banner.set_margin_start(6)
        self.operation_banner.set_margin_end(6)
        self.operation_spinner = Gtk.Spinner(spinning=True)
        self.operation_icon = Gtk.Image(icon_name="dialog-error-symbolic")
        self.operation_banner.append(self.operation_spinner)
        self.operation_banner.append(self.operation_icon)
        self.operation_label = Gtk.Label(xalign=0, wrap=True, selectable=True)
        self.operation_banner.append(self.operation_label)
        self.operation_banner.set_visible(False)
        self.widget.append(self.operation_banner)

    def set_actions_button(self, button) -> None:
        self.actions_button = None

    def _update_operation_ui(self) -> None:
        state = self._state
        can_mutate = self._can_mutate()
        can_submit = self._can_submit_transfer()
        self.upload_button.set_sensitive(can_submit)
        self.download_button.set_sensitive(
            can_submit and not self._download_selection().is_empty())
        self.mkdir_button.set_sensitive(can_mutate)
        if state is None or self._closed:
            self.operation_banner.set_visible(False)
            return
        if self._orphan_pending is not None or self._orphan_message is not None:
            pending = self._orphan_pending is not None
            self.operation_label.set_text(
                _("Checking temporary upload files…") if pending else self._orphan_message)
            self.operation_spinner.set_visible(pending)
            self.operation_icon.set_visible(False)
            self.operation_banner.set_visible(True)
            return
        request = state.operation
        if request is not None:
            labels = {
                SftpOperationKind.MKDIR: _("Creating directory…"),
                SftpOperationKind.RENAME: _("Renaming item…"),
                SftpOperationKind.DELETE: _("Deleting selected items…"),
            }
            self.operation_label.set_text(labels[request.kind])
            self.operation_spinner.set_visible(True)
            self.operation_icon.set_visible(False)
            self.operation_banner.set_visible(True)
            return
        result = state.operation_result
        if result is not None and result.error is not None:
            if result.changed_count:
                succeeded = ngettext(
                    "%(count)d item succeeded", "%(count)d items succeeded",
                    result.success_count) % {"count": result.success_count}
                failed = ngettext(
                    "%(count)d item failed", "%(count)d items failed",
                    result.error_count) % {"count": result.error_count}
                text = _("Partial file operation: %(succeeded)s; %(failed)s.") % {
                    "succeeded": succeeded, "failed": failed,
                }
            else:
                text = result.error.message
            self.operation_label.set_text(text)
            self.operation_spinner.set_visible(False)
            self.operation_icon.set_visible(True)
            self.operation_icon.set_tooltip_text(text)
            self.operation_banner.set_visible(True)
            return
        self.operation_banner.set_visible(False)

    def _restore_display_controls(self):
        from gi.repository import Gtk

        state = self._state
        if state is None:
            return
        self._track_display = False
        self.hidden_button.set_active(state.show_hidden)
        self.hidden_button.set_tooltip_text(
            _("Hide hidden files") if state.show_hidden else _("Show hidden files"))
        column = self._sort_columns.get(state.sort_column)
        if column is not None:
            self.view.sort_by_column(
                column,
                Gtk.SortType.DESCENDING if state.sort_descending
                else Gtk.SortType.ASCENDING,
            )
        self._track_display = True

    def _set_connected(self, connected):
        state = self._state
        available = bool(connected and not self._closed and state is not None
                         and not state.closed
                         and state.status is not SftpTabStatus.CONNECTING)
        for widget in (self.path_entry, self.up_button, self.refresh_button):
            widget.set_sensitive(available)
        if not available and self._rename_retry_for is not None:
            self._rename_retry_for = None
            self._update_status_line()
        self._update_operation_ui()

    def _navigate_path(self, _entry):
        if self.path_entry.get_sensitive():
            self._navigate(lambda service: service.navigate_to(
                self.path_entry.get_text()))

    def _navigate_up(self, _button):
        if self.up_button.get_sensitive():
            self._navigate(lambda service: service.navigate_up())

    def _refresh(self, _button):
        if self.refresh_button.get_sensitive():
            self._navigate(lambda service: service.refresh())

    def _navigate(self, operation):
        service = self._service
        state = self._state
        if service is None or state is None \
                or service.state is not SftpState.CONNECTED:
            return
        request = operation(service)
        previous_count = len(state.entries)
        if not state.begin_listing(request):
            return
        self._dismiss_orphan_cleanup()
        self._dismiss_transfer_dialog(state.owner_id)
        self._states.entries_changed(state, previous_count)
        self._sync_aliases()
        self._controller.begin(request, state.owner_id)
        self._reset_model()
        self.stack.set_visible_child_name("loading")
        self._update_operation_ui()

    def _toggle_hidden(self, button):
        if not self._track_display or self._state is None:
            return
        button.set_tooltip_text(
            _("Hide hidden files") if button.get_active() else _("Show hidden files"))
        state = self._state
        if state.set_display(state.sort_column, state.sort_descending,
                             button.get_active()):
            self._controller.set_display(
                state.sort_column, state.sort_descending, state.show_hidden,
                state.owner_id)
            if self.model.rows:
                self.stack.set_visible_child_name("loading")
