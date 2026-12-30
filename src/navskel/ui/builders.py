from navskel.i18n import _, ngettext, pgettext
from navskel.sftp import (
    TransferDirection,
    TransferKind,
    TransferPartialState,
    TransferProgress,
    TransferState,
)
from navskel.sftp_queue import QueueItemState
from navskel.ui.catalog import build_catalog_tree
from navskel.ui.local_folder_state import LastLocalFolderState
from navskel.ui.layout import (
    DEFAULT_POLICY,
    SftpPanelState,
    LayoutPolicy,
    sftp_visibility,
)
from navskel.ui.sftp_format import (
    format_transfer_stats, format_tree_progress, format_tree_result,
)
from navskel.ui.sftp_tab_state import SftpTabStatus

WINDOW_MAX_FRACTION = 0.85

_css_provider = None
_css_state = {"dark": None, "scale": None, "terminal_theme": "dark"}

DEFAULT_TREE_WIDTH = 224


def _ensure_css(terminal_theme=None) -> None:
    global _css_provider
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    from navskel.ui import scale as scale_module
    from navskel.ui.app_css import build_css
    from navskel.ui.theme import is_dark

    display = Gdk.Display.get_default()
    if display is None:
        return
    dark = is_dark()
    percent = scale_module.current_scale()
    if terminal_theme is not None:
        _css_state["terminal_theme"] = terminal_theme
    terminal_theme = _css_state["terminal_theme"]
    state = {"dark": dark, "scale": percent,
             "terminal_theme": terminal_theme}
    if _css_provider is not None and _css_state == state:
        return
    if _css_provider is None:
        _css_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(
            display, _css_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _css_provider.load_from_string(
        build_css(dark, percent, terminal_theme=terminal_theme))
    _css_state.update(state)


def _ensure_transfer_bar_css() -> None:
    _ensure_css()


def _ensure_catalog_css() -> None:
    _ensure_css()


def refresh_app_css(terminal_theme=None) -> None:
    _css_state["dark"] = None
    _css_state["scale"] = None
    _ensure_css(terminal_theme)


def _gtk():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    return Gtk


STATUS_SUCCESS_MS = 6000


class MainLayout:
    def __init__(self, policy: LayoutPolicy, ui_settings=None) -> None:
        self.policy: LayoutPolicy = policy
        self.window: object | None = None
        self.hpane: object | None = None
        self.vpane: object | None = None
        self.bottom_group: object | None = None
        self.queue_panel: object | None = None
        self.sftp_toggle: object | None = None
        self.notebook: object | None = None
        self.sessions_stack: object | None = None
        self.status_label: object | None = None
        self.status_row: object | None = None
        self._status_expiry = None
        self.catalog_panel: object | None = None
        self.sidebar_toggle: object | None = None
        self.fullscreen_toggle: object | None = None
        self.tree_list: object | None = None
        self.tree_root: object | None = None
        self.tree_model: object | None = None
        self.tree_selection: object | None = None
        self.search_entry: object | None = None
        self.catalog_stack: object | None = None
        self.catalog_caption: object | None = None
        self.catalog_total: object | None = None
        self.sftp_strip: object | None = None
        self.transfer_strip_arrow: object | None = None
        self.transfer_strip_file: object | None = None
        self.transfer_strip_stats: object | None = None
        self.transfer_strip_progress: object | None = None
        self.transfer_strip_cancel: object | None = None
        self.transfer_indicator: object | None = None
        self._hidden_transfer_counts = [0, 0]
        self._hidden_transfer_notice = None
        self.transfer_queue_view: object | None = None
        self.transfer_queue_store: object | None = None
        self.transfer_queue_rows: int = 0
        self._transfer_queue_state: object | None = None
        self._transfer_queue_sized_rows = -1
        self._transfer_queue_row_height = policy.queue_row_height
        self._transfer_queue_header_height = policy.queue_header_height
        self._transfer_queue_content_height = -1
        self.sftp_connection_dot: object | None = None
        self.sftp_server_name: object | None = None
        self.transfers_counter: object | None = None
        self.transfers_idle_label: object | None = None
        self.transfers_content: object | None = None
        self._transfer_display: tuple | None = None
        self.sftp_panel: object | None = None
        self.last_local_folder = LastLocalFolderState()
        self.btn_connect: object | None = None
        self.btn_quick_connect: object | None = None
        self.btn_folder: object | None = None
        self.btn_import: object | None = None
        self.btn_settings: object | None = None
        self.btn_help: object | None = None
        self.btn_collapse: object | None = None
        self.btn_close: object | None = None
        self._sftp_state: SftpPanelState = (
            SftpPanelState.EXPANDED
            if ui_settings is not None and ui_settings.sftp_visible
            else SftpPanelState.COLLAPSED)
        self._applying: bool = False
        self.has_active_operation: bool = False
        self.has_unseen_result: bool = False
        self._saved_vpane_position: int = (
            ui_settings.vpane_position if ui_settings is not None
            else policy.default_vpane_position())
        self._clamp_guard: bool = False

    def clamp_hpane_position(self, position: int) -> int:
        return self.policy.clamp_tree_width(position)

    def effective_tree_width(self, saved_position: int) -> int:
        from navskel.ui import scale as scale_module

        if saved_position == DEFAULT_TREE_WIDTH:
            return int(round(DEFAULT_TREE_WIDTH * scale_module.factor()))
        return saved_position

    def set_ui_scale(self, percent) -> None:
        from navskel.ui import scale as scale_module
        from navskel.ui.catalog_icons import invalidate

        previous = scale_module.current_scale()
        current = scale_module.set_scale(percent)
        refresh_app_css()
        invalidate()
        paned = self.hpane
        if paned is not None and previous != current:
            try:
                position = paned.get_position()
                if position == int(round(DEFAULT_TREE_WIDTH
                                         * previous / 100.0)):
                    paned.set_position(self.policy.clamp_tree_width(
                        int(round(DEFAULT_TREE_WIDTH * current / 100.0))))
            except Exception:
                from navskel.ui import log_failure

                log_failure("ширина сайдбара при смене масштаба")

    def on_hpane_position(self, paned, _pspec) -> None:
        if self._clamp_guard:
            return
        self._clamp_guard = True
        try:
            position = paned.get_position()
            clamped = self.clamp_hpane_position(position)
            if clamped != position:
                paned.set_position(clamped)
        finally:
            self._clamp_guard = False

    def set_sftp_state(self, state: SftpPanelState) -> None:
        if self._applying:
            return
        self._sftp_state = SftpPanelState(state)
        self._apply_sftp_state()

    def _apply_sftp_state(self) -> None:
        if self._applying:
            return
        self._applying = True
        try:
            self._apply_sftp_state_inner()
        finally:
            self._applying = False

    def _apply_sftp_state_inner(self) -> None:
        visibility = sftp_visibility(self._sftp_state, self.has_active_operation,
                                     self.has_unseen_result)
        total = self.vpane.get_height()
        if visibility.sftp_panel:
            position = self._saved_vpane_position
            if total > 0:
                position = self.policy.clamp_paned_position(
                    position,
                    self.policy.terminal_min_height,
                    total,
                    self.policy.bottom_min_height,
                )
            if self.sftp_strip is not None \
                    and self._transfer_strip_parent() is self.vpane:
                self.vpane.set_end_child(None)
            self.vpane.set_end_child(self.bottom_group)
            self._set_bottom_end_child(self.queue_panel)
            self._place_strip_in_section()
            self._update_transfers_section(visibility)
            self.vpane.set_position(position)
        else:
            if self.vpane.get_end_child() is self.bottom_group:
                self._saved_vpane_position = self.vpane.get_position()
            if visibility.transfer_strip:
                if self.sftp_strip is not None \
                        and self._transfer_strip_parent() is not self.vpane:
                    self._strip_unparent()
                self.vpane.set_end_child(self.sftp_strip)
                if hasattr(self.sftp_strip, "set_visible"):
                    self.sftp_strip.set_visible(True)
                if total > 0:
                    position = self.policy.clamp_paned_position(
                        total - self.policy.transfer_strip_height,
                        self.policy.terminal_min_height,
                        total,
                        self.policy.transfer_strip_height,
                    )
                    self.vpane.set_position(position)
            else:
                if self.sftp_strip is not None \
                        and self._transfer_strip_parent() is self.vpane:
                    self.vpane.set_end_child(None)
                self._place_strip_in_section()
                self._update_transfers_section(visibility)
                self.vpane.set_end_child(None)
        self._sync_transfer_queue_visibility()
        if visibility.sftp_panel:
            state = self._selected_transfer_state()
            if state is not None:
                self.update_transfer_queue(state)
        self.update_transfer_indicator(self._selected_transfer_state())
        if (self.sftp_toggle is not None
                and self.sftp_toggle.get_active() != visibility.sftp_panel):
            self.sftp_toggle.set_active(visibility.sftp_panel)
        if visibility.sftp_panel:
            owner = getattr(self.notebook, "sftp_panel_owner", None)
            handler = getattr(owner, "_on_sftp_panel_shown", None)
            if callable(handler):
                handler()

    def _strip_unparent(self) -> None:
        unparent = getattr(self.sftp_strip, "unparent", None)
        if callable(unparent):
            unparent()

    def _place_strip_in_section(self) -> None:
        content = self.transfers_content
        if self.sftp_strip is None or content is None:
            return
        if self._transfer_strip_parent() is not content:
            self._strip_unparent()
            append = getattr(content, "append", None)
            if callable(append):
                append(self.sftp_strip)

    def _update_transfers_section(self, visibility) -> None:
        self._sync_transfer_queue_visibility()
        idle = self.transfers_idle_label
        if idle is not None and hasattr(idle, "set_visible"):
            idle.set_visible(not visibility.transfer_strip
                             and self.transfer_queue_rows == 0)
        self._sync_transfer_strip_visibility(visibility)

    def _transfer_strip_shown(self, visibility) -> bool:
        if not visibility.transfer_strip:
            return False
        view = self.transfer_queue_view
        if visibility.sftp_panel and view is not None and view.get_visible():
            return False
        return True

    def _sync_transfer_strip_visibility(self, visibility=None) -> None:
        if visibility is None:
            visibility = sftp_visibility(
                self._sftp_state, self.has_active_operation,
                self.has_unseen_result)
        if self.sftp_strip is not None \
                and hasattr(self.sftp_strip, "set_visible"):
            self.sftp_strip.set_visible(self._transfer_strip_shown(visibility))

    def _transfer_strip_parent(self):
        getter = getattr(self.sftp_strip, "get_parent", None)
        return getter() if callable(getter) else None

    def _set_bottom_end_child(self, child) -> None:
        setter = getattr(self.bottom_group, "set_end_child", None)
        if callable(setter):
            setter(child)

    def update_status_row(self, *_args) -> None:
        from gi.repository import GLib

        from navskel.ui import STATUS_READY

        if self._status_expiry is not None:
            GLib.source_remove(self._status_expiry)
            self._status_expiry = None
        message = self.status_label.get_text() not in ("", STATUS_READY)
        self.status_row.get_last_child().set_visible(message)
        self.status_label.set_visible(message)
        self.status_row.set_visible(
            message or self.transfer_indicator.get_visible())

    def clear_status(self) -> None:
        self.status_label.set_text("")

    def expire_status(self) -> None:
        """Hide the current success message after a few seconds."""
        from gi.repository import GLib

        def expire():
            self._status_expiry = None
            self.clear_status()
            return GLib.SOURCE_REMOVE

        self.update_status_row()
        self._status_expiry = GLib.timeout_add(STATUS_SUCCESS_MS, expire)

    def set_catalog_counts(self, total_servers: int, found=None) -> None:
        label = self.catalog_total
        if label is None:
            return
        try:
            total = str(int(total_servers))
            label.set_text(total if found is None else f"{int(found)} / {total}")
        except Exception:
            from navskel.ui import log_failure

            log_failure("счётчик серверов каталога")

    def set_has_active_operation(self, active: bool) -> None:
        active = bool(active)
        if active != self.has_active_operation:
            self.has_active_operation = active
            self._apply_sftp_state()

    def cancel_current_transfer(self) -> bool:
        owner = getattr(self.notebook, "sftp_panel_owner", None)
        cancel = getattr(owner, "cancel_current_transfer", None)
        return bool(callable(cancel) and cancel())

    def cancel_journal_transfer(self, transfer_id) -> bool:
        owner = getattr(self.notebook, "sftp_panel_owner", None)
        cancel = getattr(owner, "cancel_journal_transfer", None)
        return bool(callable(cancel) and cancel(transfer_id))

    def _selected_transfer_state(self):
        owner = getattr(self.notebook, "sftp_panel_owner", None)
        return getattr(owner, "sftp_tab_state", None)

    def _sync_transfer_queue_visibility(self) -> None:
        view = self.transfer_queue_view
        if view is None:
            return
        visible = self._sftp_state is SftpPanelState.EXPANDED \
            and self.transfer_queue_rows > 0 \
            and self._transfer_queue_state is not None \
            and self._selected_transfer_state() is self._transfer_queue_state
        view.set_visible(visible)

    def _populate_transfer_queue(self, state) -> tuple[list, int]:
        records = list(getattr(state, "transfer_journal", ()) or ())
        wanted = []
        unseen_rendered = []
        for record in records:
            wanted.append((("transfer", record.transfer_id),
                           self._transfer_queue_fields(record, state)))
            if record.result is not None and record.unseen:
                unseen_rendered.append(record.transfer_id)
        overflow = int(getattr(state, "journal_overflow", 0) or 0)
        if overflow > 0:
            wanted.append((("more",), dict(
                transfer_id="",
                arrow="…",
                transfer_text=_("%(count)d more") % {"count": overflow},
                status_text="",
                fraction=0.0,
                cancellable=False,
                active=False,
                more_count=overflow)))
        store = self.transfer_queue_store
        current = [store.get_item(index) for index in range(store.get_n_items())]
        current_keys = [_transfer_queue_row_key(item) for item in current]
        existing = dict(zip(current_keys, current))
        keys = [key for key, _fields in wanted]
        row_class = _get_transfer_queue_row_class()
        rows = []
        for key, fields in wanted:
            item = existing.get(key)
            if item is None:
                item = row_class(**fields)
            else:
                for name, value in fields.items():
                    if getattr(item, name) != value:
                        setattr(item, name, value)
            rows.append(item)
        prefix = 0
        while prefix < len(current_keys) and prefix < len(keys) \
                and current_keys[prefix] == keys[prefix]:
            prefix += 1
        suffix = 0
        while suffix < len(current_keys) - prefix \
                and suffix < len(keys) - prefix \
                and current_keys[-1 - suffix] == keys[-1 - suffix]:
            suffix += 1
        store.splice(prefix, len(current_keys) - prefix - suffix,
                     rows[prefix:len(keys) - suffix])
        self.transfer_queue_rows = len(wanted)
        self._sync_transfer_queue_size()
        return unseen_rendered, overflow

    def _sync_transfer_queue_size(self, remeasure: bool = False) -> None:
        rows = self.transfer_queue_rows
        if rows == self._transfer_queue_sized_rows and not remeasure:
            return
        self._transfer_queue_sized_rows = rows
        scrolled = self.transfer_queue_view
        if scrolled is None:
            return
        if remeasure and rows > 0:
            table = scrolled.get_child()
            header = table.get_first_child()
            list_view = header.get_next_sibling() if header is not None else None
            first_row = list_view.get_first_child() \
                if list_view is not None else None
            orientation = _gtk().Orientation.VERTICAL
            if header is not None:
                self._transfer_queue_header_height = max(
                    1, header.measure(orientation, -1)[1])
            if first_row is not None:
                self._transfer_queue_row_height = max(
                    self._transfer_queue_row_height,
                    first_row.measure(orientation, -1)[1])
        visible_rows = min(rows, self.policy.queue_max_visible_rows)
        height = self._transfer_queue_header_height \
            + visible_rows * self._transfer_queue_row_height if rows > 0 else 0
        max_height = self._transfer_queue_header_height \
            + self.policy.queue_max_visible_rows \
            * self._transfer_queue_row_height
        if max_height != getattr(scrolled, "_queue_max_content_height", -1):
            scrolled.set_max_content_height(max_height)
            scrolled._queue_max_content_height = max_height
        if height != self._transfer_queue_content_height:
            scrolled.set_min_content_height(height)
            self._transfer_queue_content_height = height
            self._sync_transfer_queue_paned_positions()

    def _sync_transfer_queue_paned_positions(self) -> None:
        if self._sftp_state is not SftpPanelState.EXPANDED \
                or self.queue_panel is None:
            return
        orientation = _gtk().Orientation.VERTICAL
        queue_height = max(
            self.policy.queue_min_height,
            self.queue_panel.measure(orientation, -1)[0])
        bottom_total = self.bottom_group.get_height()
        if bottom_total > 0:
            self.bottom_group.set_position(self.policy.clamp_paned_position(
                self.bottom_group.get_position(), self.policy.sftp_min_height,
                bottom_total, queue_height))
        total = self.vpane.get_height()
        if total > 0:
            self.vpane.set_position(self.policy.clamp_paned_position(
                self.vpane.get_position(), self.policy.terminal_min_height,
                total, self.policy.sftp_min_height + queue_height))

    def _transfer_queue_is_shown(self, state) -> bool:
        view = self.transfer_queue_view
        return bool(view is not None
                    and self._sftp_state is SftpPanelState.EXPANDED
                    and self._selected_transfer_state() is state
                    and self._transfer_queue_state is state
                    and view.get_visible() and view.get_mapped())

    def update_transfer_queue(self, state) -> None:
        if self.transfer_queue_store is None \
                or self._selected_transfer_state() is not state:
            return
        self._transfer_queue_state = state
        unseen_rendered, overflow = self._populate_transfer_queue(state)
        self._sync_transfer_queue_visibility()
        self._sync_transfer_strip_visibility()
        if self._transfer_queue_is_shown(state):
            if unseen_rendered:
                state.mark_transfers_seen(unseen_rendered)
            if overflow > 0:
                state.clear_journal_overflow()
        idle = self.transfers_idle_label
        if idle is not None and hasattr(idle, "set_visible"):
            idle.set_visible(self.transfer_queue_rows == 0
                             and not self.has_active_operation)
        self._set_has_unseen_result(bool(
            getattr(state, "has_unseen_transfers", False)))

    def _on_transfer_queue_map(self, _widget) -> None:
        state = self._selected_transfer_state()
        if state is not None:
            self.update_transfer_queue(state)
            self._sync_transfer_queue_size(remeasure=True)

    def clear_transfer_queue(self) -> None:
        self._transfer_queue_state = None
        if self.transfer_queue_store is not None:
            self.transfer_queue_store.splice(
                0, self.transfer_queue_store.get_n_items(), [])
        self.transfer_queue_rows = 0
        self._sync_transfer_queue_size()
        if self.transfer_queue_view is not None:
            self.transfer_queue_view.set_visible(False)
        if self.transfer_indicator is not None:
            self.transfer_indicator.set_visible(False)
            self.transfer_indicator.set_text("")
        self._transfer_display = None
        self.has_active_operation = False
        self.has_unseen_result = False
        self._apply_sftp_state()

    def _set_has_unseen_result(self, unseen: bool) -> None:
        unseen = bool(unseen)
        if unseen != self.has_unseen_result:
            self.has_unseen_result = unseen
            self._apply_sftp_state()

    def _transfer_queue_fields(self, record, state) -> dict:
        arrow, transfer_text = self._transfer_display_from(record.request)
        if record.state is QueueItemState.QUEUED:
            status_text, fraction, active = _("Queued"), 0.0, False
        else:
            value = record.result or record.progress
            if value is None:
                value = TransferProgress(
                    record.request.session_id,
                    record.request.generation_id,
                    record.request.transfer_id, record.request.owner_id,
                    record.request.navigation_generation,
                    record.request.direction,
                    TransferState.PREPARING, 0, 0)
            status_text, fraction = self._transfer_presentation(
                value, record.progress, record.result, record.request)
            active = record.state in (QueueItemState.PREPARING,
                                      QueueItemState.RUNNING,
                                      QueueItemState.CANCELLING)
        current = record.request.kind is TransferKind.FILE \
            or (record.request.generation_id == state.generation_id
                and not state.closed
                and (record.state is QueueItemState.QUEUED
                     or record.request == state.transfer))
        return dict(
            transfer_id=record.transfer_id,
            arrow=arrow,
            transfer_text=transfer_text,
            status_text=status_text,
            fraction=-1.0 if fraction is None else fraction,
            cancellable=current and record.open
            and record.state is not QueueItemState.CANCELLING,
            active=current and active,
            more_count=0)

    def update_transfer_indicator(self, state) -> None:
        label = self.transfer_indicator
        if label is None:
            return
        count = int(getattr(state, "transfer_queue_open_count", 0) or 0)
        label.set_visible(count > 0)
        label.set_text(ngettext(
            "Transfer: %(count)d", "Transfers: %(count)d", count)
            % {"count": count} if count > 0 else "")

    def _update_sftp_header(self, state, server_name) -> None:
        label = self.sftp_server_name
        if label is not None:
            label.set_text(server_name or "")
        dot = self.sftp_connection_dot
        if dot is None:
            return
        status = state.status
        if status is SftpTabStatus.CONNECTING:
            color, text = (0.95, 0.75, 0.20), _("SFTP: connecting…")
        elif status in (SftpTabStatus.LOADING, SftpTabStatus.FILES,
                        SftpTabStatus.EMPTY, SftpTabStatus.TRUNCATED):
            color, text = (0.30, 0.72, 0.38), _("SFTP: connected")
        else:
            color, text = (0.55, 0.55, 0.58), _("SFTP: disconnected")
        dot._sftp_dot_rgb = color
        dot.set_tooltip_text(text)
        draw = getattr(dot, "queue_draw", None)
        if callable(draw):
            draw()

    def _transfer_display_from(self, request) -> tuple[str, str]:
        arrow = "↑" if request.direction is TransferDirection.UPLOAD else "↓"
        name = request.raw_name.decode("utf-8", errors="replace")
        if request.direction is TransferDirection.UPLOAD:
            destination = request.parent_path
        else:
            destination = request.local_path
        return arrow, f"{name} → {destination}"

    def update_transfer(self, state, server_name=None) -> None:
        if self.transfer_strip_file is None:
            return
        self._update_sftp_header(state, server_name)
        request = state.transfer
        progress = state.transfer_progress
        result = state.transfer_result
        value = progress or result
        if value is None and request is not None:
            value = TransferProgress(
                request.session_id, request.generation_id, request.transfer_id,
                request.owner_id, request.navigation_generation, request.direction,
                TransferState.PREPARING, 0, 0)
        cancelling = progress is not None \
            and progress.state is TransferState.CANCELLING
        self.transfer_strip_cancel.set_visible(request is not None)
        self.transfer_strip_cancel.set_sensitive(
            request is not None and not cancelling)
        counter = self.transfers_counter
        if counter is not None:
            counter.set_visible(request is not None)
            if request is not None:
                counter.set_text(ngettext(
                    "%(count)d in progress",
                    "%(count)d transfers in progress", 1) % {"count": 1})
        if value is None:
            self._transfer_display = None
            self._set_has_unseen_result(bool(
                getattr(state, "has_unseen_transfers", False)))
            self.set_has_active_operation(False)
            return
        identity = (state.owner_id, value.transfer_id)
        if request is not None:
            self._transfer_display = (identity, self._transfer_display_from(request))
        display = self._transfer_display
        arrow = file_text = ""
        if display is not None and display[0] == identity:
            arrow, file_text = display[1]
        self.transfer_strip_arrow.set_text(arrow)
        self.transfer_strip_arrow.set_tooltip_text(
            _("Upload") if value.direction is TransferDirection.UPLOAD
            else _("Download"))
        self.transfer_strip_file.set_text(file_text)
        self.transfer_strip_file.set_tooltip_text(file_text)
        status_text, fraction = self._transfer_presentation(
            value, progress, result, request)
        self.transfer_strip_stats.set_text(status_text)
        self.transfer_strip_stats.set_tooltip_text(status_text)
        self.transfer_strip_progress.set_visible(True)
        if fraction is None:
            self.transfer_strip_progress.pulse()
        else:
            self.transfer_strip_progress.set_fraction(fraction)
        self._set_has_unseen_result(bool(
            getattr(state, "has_unseen_transfers", False)))
        self.set_has_active_operation(
            request is not None
            or bool(getattr(state, "transfer_queue_open", False)))

    @staticmethod
    def _transfer_presentation(value, progress, result, request):
        if result is not None and result.tree_summary is not None:
            return format_tree_result(result), float(result.state is TransferState.SUCCEEDED)
        if request is not None and request.kind is not TransferKind.FILE:
            return format_tree_progress(value)
        fraction = value.bytes_transferred / value.total_bytes \
            if value.total_bytes > 0 else 0.0
        return (MainLayout._transfer_stats_text(value, progress, result),
                max(0.0, min(1.0, fraction)))

    @staticmethod
    def _transfer_stats_text(value, progress, result) -> str:
        if value.state is TransferState.PREPARING:
            return _("Preparing")
        if value.state is TransferState.CANCELLING:
            return _("Cancelling")
        if value.state is TransferState.SUCCEEDED:
            return _("Done")
        if value.state is TransferState.CANCELLED:
            if result is not None \
                    and result.partial_state is TransferPartialState.REMOVED:
                return _("Cancelled; incomplete remote file removed")
            if result is not None \
                    and result.partial_state is TransferPartialState.LEFT:
                if result.direction is TransferDirection.UPLOAD:
                    return _("Cancelled; incomplete remote file left")
                return _("Cancelled; local partial file could not be removed")
            if result is not None and result.partial_state is TransferPartialState.POSSIBLE:
                return _("Cancelled. A temporary remote file may remain")
            return _("Cancelled")
        if value.state is TransferState.CANCEL_FAILED:
            text = _("Cancellation failed / timed out")
            if result is not None and result.error is not None:
                text += " · " + result.error.message
        elif result is not None and result.error is not None:
            text = _("Error: %(message)s") % {"message": result.error.message}
        else:
            return format_transfer_stats(
                value.bytes_transferred, value.total_bytes,
                progress.bytes_per_second if progress is not None else None)
        if result is not None:
            if result.partial_state is TransferPartialState.POSSIBLE:
                text += " · " + _("A temporary remote file may remain")
            elif result.partial_state is TransferPartialState.LEFT:
                text += " · " + (_("Incomplete remote file left")
                                 if result.direction is TransferDirection.UPLOAD else
                                 _("Local partial file could not be removed"))
        return text

    def set_sftp_visible(self, visible: bool) -> None:
        self.set_sftp_state(
            SftpPanelState.EXPANDED if visible else SftpPanelState.COLLAPSED)

    def is_sftp_visible(self) -> bool:
        return self._sftp_state == SftpPanelState.EXPANDED

    def record_hidden_transfer(self, succeeded: bool) -> None:
        from gi.repository import GLib

        self._hidden_transfer_counts[0 if succeeded else 1] += 1
        if self._hidden_transfer_notice is not None:
            return

        def display():
            self._hidden_transfer_notice = None
            completed, failed = self._hidden_transfer_counts
            self._hidden_transfer_counts[:] = (0, 0)
            text = ""
            if completed:
                text = ngettext(
                    "%(count)d transfer completed", "%(count)d transfers completed",
                    completed) % {"count": completed}
            if failed:
                failure = ngettext(
                    "%(count)d transfer failed", "%(count)d transfers failed",
                    failed) % {"count": failed}
                text = f"{text} · {failure}" if text else failure
            if self.status_label is not None:
                self.status_label.set_text(text)
            return GLib.SOURCE_REMOVE

        self._hidden_transfer_notice = GLib.timeout_add(350, display)

    def begin_window_shutdown(self) -> None:
        from gi.repository import GLib

        if self._hidden_transfer_notice is not None:
            GLib.source_remove(self._hidden_transfer_notice)
            self._hidden_transfer_notice = None
        if self._status_expiry is not None:
            GLib.source_remove(self._status_expiry)
            self._status_expiry = None
        self.window.get_child().set_sensitive(False)
        if self.status_label is not None:
            self.status_label.set_text(_("Finishing background work…"))

    def get_sftp_state(self) -> SftpPanelState:
        return self._sftp_state


def _build_toolbar(layout: MainLayout):
    Gtk = _gtk()
    from gi.repository import Gio

    bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
    bar.add_css_class("toolbar")
    bar.set_name("app-toolbar")

    def button(label: str, tooltip: str) -> object:
        btn = Gtk.Button(label=label, tooltip_text=tooltip)
        btn.set_sensitive(False)
        return btn

    layout.btn_connect = button(_("+ New connection"), _("New connection"))
    layout.btn_connect.set_sensitive(True)
    layout.btn_connect.add_css_class("suggested-action")
    layout.btn_connect.set_name("toolbar-connect")
    layout.btn_quick_connect = button(_("Quick connect"), _("Quick connect"))
    layout.btn_quick_connect.set_sensitive(True)
    layout.btn_quick_connect.set_name("toolbar-quick-connect")
    layout.btn_quick_connect.get_child().set_wrap(True)
    layout.btn_quick_connect.get_child().set_justify(Gtk.Justification.CENTER)
    layout.btn_folder = button(_("+ New folder"), _("New folder"))
    layout.btn_folder.set_sensitive(True)
    layout.btn_folder.set_name("toolbar-folder")
    layout.btn_import = Gtk.MenuButton(
        label=_("Import/export"), tooltip_text=_("Import and export connections"),
        sensitive=False)
    layout.btn_import.set_name("toolbar-import")
    layout.btn_settings = button(_("Settings"), _("Application settings"))
    layout.btn_settings.set_sensitive(True)
    layout.btn_settings.set_name("toolbar-settings")
    help_label = _("Help")
    layout.btn_help = Gtk.Button(tooltip_text=_("About the application"))
    layout.btn_help.set_name("toolbar-help")
    help_content = Gtk.Box(spacing=6)
    help_icon = Gio.ThemedIcon.new_from_names(
        ["help-about-symbolic", "dialog-information-symbolic"])
    help_content.append(Gtk.Image.new_from_gicon(help_icon))
    help_content.append(Gtk.Label(label=help_label))
    layout.btn_help.set_child(help_content)
    layout.btn_help.update_property([Gtk.AccessibleProperty.LABEL], [help_label])
    bar.append(layout.btn_connect)
    bar.append(layout.btn_quick_connect)
    bar.append(layout.btn_folder)
    bar.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
    bar.append(layout.btn_import)
    bar.append(layout.btn_settings)
    bar.append(layout.btn_help)

    bar.append(Gtk.Box(hexpand=True))

    toggle = Gtk.ToggleButton(
        label="SFTP",
        tooltip_text=_(
            "Show/hide the SFTP and transfer queue panels "
            "(hiding a panel does not cancel transfers)"),
        active=False)
    toggle.connect("toggled", lambda b: layout.set_sftp_visible(b.get_active()))
    bar.append(toggle)
    layout.sftp_toggle = toggle
    return bar


def _build_catalog_panel(layout: MainLayout):
    Gtk = _gtk()
    _ensure_catalog_css()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_name("catalog-panel")
    box.set_size_request(layout.policy.tree_min_width, -1)

    search = Gtk.SearchEntry(
        placeholder_text=_("Search servers…"),
        tooltip_text=_("Search by name, host, or username"))
    search.set_name("catalog-search")
    search.set_sensitive(False)
    box.append(search)
    layout.search_entry = search

    caption_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    caption_row.set_name("catalog-caption-row")
    caption = Gtk.Label(label=_("SERVERS"), xalign=0)
    caption.set_name("catalog-caption")
    caption_row.append(caption)
    caption_row.append(Gtk.Box(hexpand=True))
    total = Gtk.Label(xalign=1)
    total.set_name("catalog-caption-count")
    total.set_property("accessible-role", Gtk.AccessibleRole.PRESENTATION)
    caption_row.append(total)
    box.append(caption_row)
    layout.catalog_caption = caption
    layout.catalog_total = total

    scrolled = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
    scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_size_request(layout.policy.tree_min_width, -1)
    view, root_store, tree_model, selection = build_catalog_tree()
    view.set_size_request(layout.policy.tree_min_width, -1)
    scrolled.set_name("catalog-tree-scrolled")
    scrolled.set_child(view)
    layout.tree_list = view
    layout.tree_root = root_store
    layout.tree_model = tree_model
    layout.tree_selection = selection

    stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.NONE)
    stack.add_named(scrolled, "tree")
    loading = Gtk.Label(label=_("Loading catalog…"),
                        vexpand=True, hexpand=True, wrap=True)
    loading.add_css_class("dim-label")
    stack.add_named(loading, "loading")
    empty = Gtk.Label(
        label=_("Catalog is empty.\nAdd a server with the "
                "\"+ New connection\" button."),
        vexpand=True, hexpand=True, wrap=True,
        justify=Gtk.Justification.CENTER)
    empty.add_css_class("dim-label")
    stack.add_named(empty, "empty")
    error_page = Gtk.Label(
        label=_("Could not load the catalog.\n"
                "See the status bar for details."),
        vexpand=True, hexpand=True, wrap=True,
        justify=Gtk.Justification.CENTER)
    error_page.add_css_class("dim-label")
    stack.add_named(error_page, "error")
    def _sync_page(*_args):
        has_query = bool(search.get_text())
        has_rows = root_store.get_n_items() > 0
        stack.set_visible_child_name(
            "tree" if has_rows or has_query else "empty")

    root_store.connect("notify::n-items", _sync_page)
    stack.set_visible_child_name("loading")
    layout.catalog_stack = stack
    box.append(stack)
    return box


def _build_sessions_area(layout: MainLayout):
    Gtk = _gtk()
    stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.NONE)
    stack.set_name("sessions-stack")
    placeholder = Gtk.Label(
        label=_("No open sessions."),
        vexpand=True, hexpand=True)
    placeholder.add_css_class("dim-label")
    stack.add_named(placeholder, "empty")

    notebook = Gtk.Notebook(scrollable=True)
    notebook.set_size_request(-1, layout.policy.terminal_min_height)
    notebook.add_css_class("sessions-notebook")
    notebook.set_name("sessions-notebook")
    stack.add_named(notebook, "tabs")

    def _sync_pages(*_args):
        has_tabs = notebook.get_n_pages() > 0
        stack.set_visible_child_name("tabs" if has_tabs else "empty")
        if not has_tabs and layout.sidebar_toggle is not None:
            layout.sidebar_toggle.set_active(True)

    notebook.connect("page-added", _sync_pages)
    notebook.connect("page-removed", _sync_pages)
    _sync_pages()

    def icon_toggle(icon: str, name: str, label: str, tooltip: str) -> object:
        btn = Gtk.ToggleButton(icon_name=icon, tooltip_text=tooltip)
        btn.set_name(name)
        btn.add_css_class("flat")
        btn.set_focus_on_click(False)
        btn.update_property([Gtk.AccessibleProperty.LABEL], [label])
        return btn

    layout.sidebar_toggle = icon_toggle(
        "sidebar-show-symbolic", "sidebar-toggle", _("Server list"),
        _("Show or hide the server list (Ctrl+Shift+B)"))
    layout.sidebar_toggle.set_active(True)
    layout.fullscreen_toggle = icon_toggle(
        "view-fullscreen-symbolic", "fullscreen-toggle", _("Full screen"),
        _("Full screen (F11)"))
    notebook.set_action_widget(layout.sidebar_toggle, Gtk.PackType.START)
    notebook.set_action_widget(layout.fullscreen_toggle, Gtk.PackType.END)

    layout.sessions_stack = stack
    layout.notebook = notebook
    return stack


def _build_sftp_panel(layout: MainLayout):
    Gtk = _gtk()
    from gi.repository import Pango

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_name("sftp-panel-root")
    box.set_size_request(-1, layout.policy.sftp_min_height)

    header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    header.set_name("sftp-panel-header")
    header.set_margin_start(6)
    header.set_margin_end(6)
    header.set_margin_top(6)
    title = Gtk.Label(label=_("SERVER FILES"), xalign=0)
    title.add_css_class("caption")
    title.set_name("sftp-panel-title")
    header.append(title)

    from navskel.ui.sftp_panel import SftpPanel

    panel = SftpPanel(local_folder_state=layout.last_local_folder)
    dot = Gtk.DrawingArea()
    dot.set_name("sftp-connection-dot")
    dot.set_size_request(8, 8)
    dot.set_valign(Gtk.Align.CENTER)
    dot._sftp_dot_rgb = (0.55, 0.55, 0.58)
    dot.set_tooltip_text(_("SFTP: disconnected"))

    def draw_dot(_area, context, width, height):
        context.set_source_rgb(*getattr(dot, "_sftp_dot_rgb",
                                         (0.55, 0.55, 0.58)))
        context.arc(width / 2.0, height / 2.0, min(width, height) / 2.0,
                    0.0, 2.0 * 3.141592653589793)
        context.fill()

    dot.set_draw_func(draw_dot)
    header.append(dot)
    server_name = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
    server_name.set_name("sftp-server-name")
    header.append(server_name)
    header.append(Gtk.Box(hexpand=True))
    header.append(panel.hidden_button)
    btn_collapse = Gtk.Button(
        label="—", tooltip_text=_(
            "Collapse the SFTP panel "
            "(an active transfer leaves a status strip)"))
    btn_collapse.set_name("sftp-collapse")
    btn_collapse.connect(
        "clicked", lambda _b: layout.set_sftp_state(SftpPanelState.COLLAPSED))
    btn_close = Gtk.Button(
        label="✕", tooltip_text=_(
            "Close the entire SFTP panel, including the transfer queue"))
    btn_close.set_name("sftp-close")
    btn_close.connect(
        "clicked", lambda _b: layout.set_sftp_state(SftpPanelState.HIDDEN))
    header.append(btn_collapse)
    header.append(btn_close)
    layout.btn_collapse = btn_collapse
    layout.btn_close = btn_close
    layout.sftp_connection_dot = dot
    layout.sftp_server_name = server_name
    box.append(header)
    box.append(panel.widget)
    layout.sftp_panel = panel
    layout.notebook.sftp_panel = panel
    return box


_transfer_queue_row_class = None


def _get_transfer_queue_row_class():
    global _transfer_queue_row_class
    if _transfer_queue_row_class is not None:
        return _transfer_queue_row_class
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GObject

    class TransferQueueRow(GObject.Object):
        __gtype_name__ = "NavskelTransferQueueRow"

        transfer_id = GObject.Property(type=str, default="")
        arrow = GObject.Property(type=str, default="")
        transfer_text = GObject.Property(type=str, default="")
        status_text = GObject.Property(type=str, default="")
        fraction = GObject.Property(type=float, default=0.0)
        cancellable = GObject.Property(type=bool, default=False)
        active = GObject.Property(type=bool, default=False)
        more_count = GObject.Property(type=int, default=0)

        def __init__(self, *, transfer_id="", arrow="", transfer_text="",
                     status_text="", fraction=0.0, cancellable=False,
                     active=False, more_count=0):
            super().__init__()
            self.transfer_id = transfer_id
            self.arrow = arrow
            self.transfer_text = transfer_text
            self.status_text = status_text
            self.fraction = fraction
            self.cancellable = cancellable
            self.active = active
            self.more_count = more_count

    _transfer_queue_row_class = TransferQueueRow
    return TransferQueueRow


def _transfer_queue_row_key(item) -> tuple:
    if item.more_count:
        return ("more",)
    return ("transfer", item.transfer_id)


def _unbind_transfer_queue_row(_factory, item) -> None:
    current = getattr(item, "_row_notify", None)
    if current is not None:
        current[0].disconnect(current[1])
        item._row_notify = None


def _bind_transfer_queue_row(item, update) -> None:
    _unbind_transfer_queue_row(None, item)
    row = item.get_item()
    item._row_notify = (row, row.connect("notify", lambda *_args: update()))
    update()


def _build_transfer_queue(layout: MainLayout):
    Gtk = _gtk()
    from gi.repository import Gio, Pango

    row_class = _get_transfer_queue_row_class()
    store = Gio.ListStore(item_type=row_class)
    selection = Gtk.NoSelection(model=store)
    view = Gtk.ColumnView(model=selection)
    view.set_name("sftp-transfer-queue")

    arrow_factory = Gtk.SignalListItemFactory()

    def setup_arrow(_factory, item):
        label = Gtk.Label(xalign=0)
        label.set_name("sftp-queue-arrow")
        item.set_child(label)

    def bind_arrow(_factory, item):
        row = item.get_item()
        label = item.get_child()
        _bind_transfer_queue_row(item, lambda: label.set_text(row.arrow))

    arrow_factory.connect("setup", setup_arrow)
    arrow_factory.connect("bind", bind_arrow)
    arrow_factory.connect("unbind", _unbind_transfer_queue_row)
    arrow_column = Gtk.ColumnViewColumn.new("", arrow_factory)
    arrow_column.set_fixed_width(28)
    view.append_column(arrow_column)

    file_factory = Gtk.SignalListItemFactory()

    def setup_file(_factory, item):
        from gi.repository import Pango as _Pango

        label = Gtk.Label(xalign=0, hexpand=True,
                          ellipsize=_Pango.EllipsizeMode.MIDDLE)
        label.set_name("sftp-queue-file")
        item.set_child(label)

    def bind_file(_factory, item):
        row = item.get_item()
        label = item.get_child()

        def update():
            label.set_text(row.transfer_text)
            label.set_tooltip_text(row.transfer_text or None)

        _bind_transfer_queue_row(item, update)

    file_factory.connect("setup", setup_file)
    file_factory.connect("bind", bind_file)
    file_factory.connect("unbind", _unbind_transfer_queue_row)
    file_column = Gtk.ColumnViewColumn.new(_("Transfer"), file_factory)
    file_column.set_expand(True)
    view.append_column(file_column)

    status_factory = Gtk.SignalListItemFactory()

    def setup_status(_factory, item):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        progress = Gtk.ProgressBar(show_text=False)
        progress.set_name("sftp-queue-progress")
        progress.add_css_class("transfer-progress")
        progress.set_visible(False)
        box.append(progress)
        label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        label.set_name("sftp-queue-status")
        box.append(label)
        item.set_child(box)

    def bind_status(_factory, item):
        row = item.get_item()
        box = item.get_child()
        progress = box.get_first_child()
        label = progress.get_next_sibling()

        def update():
            progress.set_visible(row.active)
            if row.active:
                if row.fraction < 0:
                    progress.pulse()
                else:
                    progress.set_fraction(row.fraction)
            label.set_text(row.status_text)
            label.set_tooltip_text(row.status_text or None)

        _bind_transfer_queue_row(item, update)

    status_factory.connect("setup", setup_status)
    status_factory.connect("bind", bind_status)
    status_factory.connect("unbind", _unbind_transfer_queue_row)
    status_column = Gtk.ColumnViewColumn.new(_("Status"), status_factory)
    status_column.set_fixed_width(220)
    view.append_column(status_column)

    cancel_factory = Gtk.SignalListItemFactory()

    def setup_cancel(_factory, item):
        button = Gtk.Button(label=pgettext("transfer", "Cancel"))
        button.set_name("sftp-queue-cancel")
        button.add_css_class("flat")
        button.set_valign(Gtk.Align.CENTER)
        button.connect(
            "clicked",
            lambda _button, owner=layout: owner.cancel_journal_transfer(
                getattr(_button, "_transfer_queue_id", "")))
        item.set_child(button)

    def bind_cancel(_factory, item):
        row = item.get_item()
        button = item.get_child()
        button._transfer_queue_id = row.transfer_id

        def update():
            button.set_visible(row.cancellable)
            button.set_sensitive(row.cancellable)

        _bind_transfer_queue_row(item, update)

    cancel_factory.connect("setup", setup_cancel)
    cancel_factory.connect("bind", bind_cancel)
    cancel_factory.connect("unbind", _unbind_transfer_queue_row)
    cancel_column = Gtk.ColumnViewColumn.new("", cancel_factory)
    cancel_column.set_fixed_width(110)
    view.append_column(cancel_column)

    scrolled = Gtk.ScrolledWindow()
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    scrolled.set_propagate_natural_height(True)
    scrolled.set_child(view)
    scrolled.set_visible(False)
    scrolled.connect("map", layout._on_transfer_queue_map)
    layout.transfer_queue_view = scrolled
    layout.transfer_queue_store = store
    return scrolled


def _build_transfer_strip(layout: MainLayout):
    Gtk = _gtk()
    from gi.repository import Pango

    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    box.set_size_request(-1, layout.policy.transfer_strip_height)
    box.set_margin_start(6)
    box.set_margin_end(6)
    arrow = Gtk.Label()
    arrow.set_name("sftp-transfer-arrow")
    box.append(arrow)
    file_label = Gtk.Label(xalign=0, hexpand=True,
                           ellipsize=Pango.EllipsizeMode.MIDDLE)
    file_label.set_name("sftp-transfer-file")
    box.append(file_label)
    progress = Gtk.ProgressBar(show_text=False)
    progress.set_name("sftp-transfer-strip-progress")
    progress.set_size_request(180, -1)
    progress.set_valign(Gtk.Align.CENTER)
    progress.set_visible(False)
    box.append(progress)
    stats = Gtk.Label()
    stats.set_name("sftp-transfer-stats")
    box.append(stats)
    cancel = Gtk.Button(label=pgettext("transfer", "Cancel"))
    cancel.set_tooltip_text(_("Cancel the current transfer"))
    cancel.set_name("sftp-transfer-cancel")
    cancel.set_valign(Gtk.Align.CENTER)
    cancel.add_css_class("flat")
    cancel.set_visible(False)
    cancel.connect("clicked", lambda _button: layout.cancel_current_transfer())
    box.append(cancel)
    layout.transfer_strip_arrow = arrow
    layout.transfer_strip_file = file_label
    layout.transfer_strip_stats = stats
    layout.transfer_strip_progress = progress
    layout.transfer_strip_cancel = cancel
    return box


def _build_queue_panel(layout: MainLayout):
    Gtk = _gtk()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    box.set_name("sftp-transfers-section")
    box.set_size_request(-1, layout.policy.queue_min_height)
    box.set_margin_start(6)
    box.set_margin_end(6)

    header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    caption = Gtk.Label(label=_("TRANSFERS"), xalign=0)
    caption.add_css_class("caption")
    caption.set_name("sftp-transfers-caption")
    header.append(caption)
    header.append(Gtk.Box(hexpand=True))
    counter = Gtk.Label()
    counter.set_name("sftp-transfer-counter")
    counter.add_css_class("dim-label")
    counter.set_visible(False)
    header.append(counter)
    box.append(header)

    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    content.set_name("sftp-transfers-content")
    idle = Gtk.Label(label=_("No transfers"), xalign=0)
    idle.set_name("sftp-idle-line")
    idle.add_css_class("dim-label")
    content.append(idle)
    box.append(content)
    layout.transfers_counter = counter
    layout.transfers_idle_label = idle
    layout.transfers_content = content
    return box


def _window_monitor(window):
    display = window.get_display()
    if display is None:
        return None
    surface = window.get_surface()
    if surface is not None:
        monitor = display.get_monitor_at_surface(surface)
        if monitor is not None:
            return monitor
    monitors = display.get_monitors()
    return monitors.get_item(0) if monitors.get_n_items() else None


def clamp_window_size(window, width: int, height: int,
                      policy: LayoutPolicy = DEFAULT_POLICY) -> tuple[int, int]:
    width = max(policy.min_width, width)
    height = max(policy.min_height, height)
    monitor = _window_monitor(window)
    if monitor is not None:
        geometry = monitor.get_geometry()
        width = min(width, max(
            policy.min_width, int(geometry.width * WINDOW_MAX_FRACTION)))
        height = min(height, max(
            policy.min_height, int(geometry.height * WINDOW_MAX_FRACTION)))
    return width, height


def build_main_window(app, policy: LayoutPolicy = DEFAULT_POLICY,
                      ui_settings=None) -> MainLayout:
    Gtk = _gtk()
    from navskel.settings import UiSettings
    from navskel.identity import APP_NAME
    from navskel.ui import STATUS_READY

    ui_settings = ui_settings or UiSettings()
    layout = MainLayout(policy, ui_settings)
    _ensure_transfer_bar_css()
    window = Gtk.ApplicationWindow(application=app, title=APP_NAME)
    window.set_name("app-window")
    width, height = clamp_window_size(
        window, ui_settings.window_width, ui_settings.window_height, policy)
    window.set_default_size(width, height)
    window.set_size_request(policy.min_width, policy.min_height)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
    root.set_name("app-root")
    root.append(_build_toolbar(layout))

    from navskel.ui import scale as scale_module

    scale_module.set_scale(getattr(ui_settings, "ui_scale", None))
    _ensure_css()
    body = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    body.set_name("app-hpane")
    body.set_wide_handle(True)
    layout.catalog_panel = _build_catalog_panel(layout)
    body.set_start_child(layout.catalog_panel)
    body.set_position(policy.clamp_tree_width(
        layout.effective_tree_width(ui_settings.hpane_position)))
    body.set_shrink_start_child(False)
    body.set_shrink_end_child(False)
    body.set_resize_start_child(False)
    body.set_resize_end_child(True)

    body.connect("notify::position", layout.on_hpane_position)
    layout.hpane = body

    right = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
    right.set_name("app-vpane")
    right.set_wide_handle(True)
    right.set_start_child(_build_sessions_area(layout))
    right.set_shrink_start_child(False)
    right.set_shrink_end_child(False)

    bottom = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
    bottom.set_name("app-bottom")
    bottom.set_wide_handle(True)
    bottom.set_start_child(_build_sftp_panel(layout))
    layout.queue_panel = _build_queue_panel(layout)
    bottom.set_end_child(layout.queue_panel)
    bottom.set_shrink_start_child(False)
    bottom.set_shrink_end_child(False)
    bottom.set_position(ui_settings.bottom_position)
    layout.bottom_group = bottom
    layout.sftp_strip = _build_transfer_strip(layout)
    layout.transfers_content.append(layout.sftp_strip)
    layout.sftp_strip.set_visible(False)
    layout.transfers_content.append(_build_transfer_queue(layout))
    layout.notebook.main_layout = layout

    right.set_end_child(bottom if layout.is_sftp_visible() else None)
    right.set_position(ui_settings.vpane_position)
    layout.vpane = right

    body.set_end_child(right)
    root.append(body)

    status = Gtk.Label(label=STATUS_READY, xalign=0)
    status.add_css_class("statusbar")
    status.set_name("app-statusbar")
    status.set_hexpand(True)
    status.set_margin_start(6)
    status.set_margin_end(6)
    status.set_margin_top(6)
    status.set_margin_bottom(6)
    indicator = Gtk.Label(xalign=0)
    indicator.set_name("transfer-indicator")
    indicator.add_css_class("statusbar")
    indicator.add_css_class("dim-label")
    indicator.set_margin_start(6)
    indicator.set_margin_top(6)
    indicator.set_margin_bottom(6)
    indicator.set_visible(False)
    status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
    status_row.set_name("app-statusbar-row")
    status_row.append(indicator)
    status_row.append(status)
    layout.status_label = status
    layout.transfer_indicator = indicator
    dismiss = Gtk.Button(icon_name="window-close-symbolic",
                         tooltip_text=_("Hide message"))
    dismiss.set_name("app-statusbar-dismiss")
    dismiss.add_css_class("flat")
    dismiss.set_focus_on_click(False)
    dismiss.connect("clicked", lambda _button: layout.clear_status())
    status_row.append(dismiss)
    layout.status_row = status_row
    status.connect("notify::label", layout.update_status_row)
    indicator.connect("notify::visible", layout.update_status_row)
    layout.update_status_row()
    root.append(status_row)

    window.set_child(root)
    layout.window = window
    window.connect("close-request", layout.sftp_panel.close_when_window_hidden)
    if layout.is_sftp_visible():
        layout._apply_sftp_state()
    return layout


def restore_layout_geometry(layout: MainLayout) -> None:
    size = layout.window.get_default_size()
    width, height = clamp_window_size(
        layout.window, size.width, size.height, layout.policy)
    if (width, height) != (size.width, size.height):
        layout.window.set_default_size(width, height)
    if not layout.is_sftp_visible():
        return
    policy = layout.policy
    total = layout.vpane.get_height()
    if total > 0:
        layout.vpane.set_position(policy.clamp_paned_position(
            layout.vpane.get_position(), policy.terminal_min_height, total,
            policy.bottom_min_height))
    bottom_total = layout.bottom_group.get_height()
    if bottom_total > 0:
        layout.bottom_group.set_position(policy.clamp_paned_position(
            layout.bottom_group.get_position(), policy.sftp_min_height,
            bottom_total, policy.queue_min_height))
