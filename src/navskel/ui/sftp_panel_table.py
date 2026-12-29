from collections import OrderedDict
import posixpath

from navskel.i18n import _, ngettext
from navskel.sftp import SftpEntry, SftpEntryKind, SftpState
from navskel.ui.sftp_panel_model import SftpSortColumn, selection_positions

_CACHE = {}
_WRAPPER_CACHE_LIMIT = 512


def get_sftp_row_class():
    row_class = _CACHE.get("row")
    if row_class is not None:
        return row_class
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import GObject

    class SftpEntryRow(GObject.Object):
        __gtype_name__ = "NavskelSftpEntryRow"

        def __init__(self, row=None):
            super().__init__()
            self.row = row
            self.is_parent = False
            entry = row.entry if row is not None else None
            self.entry = entry
            self.raw_filename = entry.raw_filename if entry is not None else b""
            self.filename = entry.filename if entry is not None else None
            self.kind = entry.kind if entry is not None else None
            self.undecodable = entry.undecodable if entry is not None else False
            self.is_symlink = entry.is_symlink if entry is not None else False
            self.name_text = row.name_text if row is not None else ""
            self.kind_text = row.kind_text if row is not None else ""
            self.size_text = row.size_text if row is not None else ""
            self.size_tooltip = row.size_tooltip if row is not None else None
            self.mode_text = row.mode_text if row is not None else ""
            self.mtime_text = row.mtime_text if row is not None else ""
            self.sort_name = entry.display_name.casefold() if entry is not None else ""
            self.kind_rank = ({
                SftpEntryKind.FILE: 0,
                SftpEntryKind.SYMLINK: 1,
                SftpEntryKind.OTHER: 2,
                SftpEntryKind.DIRECTORY: 0,
            }.get(entry.kind, 3) if entry is not None else 3)
            self.size_value = entry.size if entry is not None else None
            self.mtime_value = entry.mtime if entry is not None else None

    _CACHE["row"] = SftpEntryRow
    return SftpEntryRow


def get_sftp_list_model_class():
    model_class = _CACHE.get("model")
    if model_class is not None:
        return model_class
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GObject

    row_class = get_sftp_row_class()

    class SftpListModel(GObject.Object, Gio.ListModel):
        __gtype_name__ = "NavskelSftpListModel"

        def __init__(self, cache_limit=_WRAPPER_CACHE_LIMIT):
            super().__init__()
            self.rows = []
            self.order = []
            self.cache = OrderedDict()
            self.cache_limit = cache_limit
            self.get_item_calls = 0
            self.created_wrappers = 0
            self.parent_visible = False
            self.parent_row = None

        def do_get_item_type(self):
            return row_class

        def _display_count(self):
            return len(self.order) + (1 if self.parent_visible else 0)

        def _source_position(self, position):
            if self.parent_visible:
                if position == 0:
                    return None
                position -= 1
            if position < 0 or position >= len(self.order):
                return None
            return position

        def set_parent_row(self, visible: bool) -> None:
            visible = bool(visible)
            if visible == self.parent_visible:
                return
            old_count = self._display_count()
            self.parent_visible = visible
            self.items_changed(0, old_count, self._display_count())

        def ensure_parent_row(self):
            if self.parent_row is None:
                import stat as stat_module

                wrapper = row_class()
                wrapper.is_parent = True
                wrapper.name_text = ".."
                wrapper.raw_filename = b".."
                wrapper.kind = SftpEntryKind.DIRECTORY
                wrapper.entry = SftpEntry(
                    "..", b"..", "..", None,
                    stat_module.S_IFDIR | 0o755, None,
                    SftpEntryKind.DIRECTORY, False, False)
                wrapper.size_text = "—"
                wrapper.mode_text = "—"
                wrapper.mtime_text = "—"
                self.parent_row = wrapper
            return self.parent_row

        def do_get_n_items(self):
            return self._display_count()

        def do_get_item(self, position):
            source_position = self._source_position(position)
            if source_position is None:
                if self.parent_visible and position == 0:
                    self.get_item_calls += 1
                    return self.ensure_parent_row()
                return None
            self.get_item_calls += 1
            source_index = self.order[source_position]
            wrapper = self.cache.get(source_index)
            if wrapper is None:
                wrapper = row_class(self.rows[source_index])
                self.created_wrappers += 1
            self.cache[source_index] = wrapper
            self.cache.move_to_end(source_index)
            while len(self.cache) > self.cache_limit:
                self.cache.popitem(last=False)
            return wrapper

        def append_rows(self, appended, visible_indices):
            old_count = self._display_count()
            self.rows.extend(appended)
            self.order.extend(visible_indices)
            self.items_changed(old_count, 0, len(visible_indices))

        def apply_order(self, order):
            count = self._display_count()
            self.order = list(order)
            self.items_changed(0, count, self._display_count())

        def replace_rows(self, rows, order):
            old_count = self._display_count()
            self.rows = list(rows)
            self.order = list(order)
            self.cache.clear()
            self.items_changed(0, old_count, self._display_count())

        def row_at(self, position):
            source_position = self._source_position(position)
            if source_position is None:
                if self.parent_visible and position == 0:
                    return self.ensure_parent_row()
                return None
            return self.rows[self.order[source_position]]

    _CACHE["model"] = SftpListModel
    return SftpListModel


def _name_icon(row):
    from navskel.sftp import SftpEntryKind

    if row.is_parent or row.kind is SftpEntryKind.DIRECTORY:
        return "folder-symbolic"
    if row.kind is SftpEntryKind.SYMLINK:
        return "emblem-symbolic-link"
    return "text-x-generic-symbolic"


def _name_icon_kind(row):
    from navskel.sftp import SftpEntryKind

    if row.is_parent or row.kind is SftpEntryKind.DIRECTORY:
        return "folder"
    if row.kind is SftpEntryKind.SYMLINK:
        return None
    return "file"


class _SftpPanelTable:
    def _build_file_table(self, Gtk) -> None:
        self.model = get_sftp_list_model_class()()
        self.selection = Gtk.MultiSelection(model=self.model)
        self.selection.connect("selection-changed", self._selection_changed)
        self.view = Gtk.ColumnView(model=self.selection)
        self.view.set_name("sftp-file-table")
        self.view.set_enable_rubberband(True)
        self.view.connect("activate", self._activate_row)
        self._sort_columns = {}
        self._build_columns()
        self._install_file_controllers()
        self.view.get_sorter().connect("changed", self._header_sort_changed)
        row_class = get_sftp_row_class()
        self._probe_low = row_class()
        self._probe_high = row_class()
        self._probe_low.sort_name = "a"
        self._probe_high.sort_name = "b"
        self._probe_low.kind_rank = 0
        self._probe_high.kind_rank = 1
        self._probe_low.size_value = 1
        self._probe_high.size_value = 2
        self._probe_low.mtime_value = 1
        self._probe_high.mtime_value = 2

        scrolled = Gtk.ScrolledWindow(hexpand=True, vexpand=True)
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_margin_start(6)
        scrolled.set_margin_end(6)
        scrolled.set_margin_bottom(6)
        scrolled.set_child(self.view)
        self.scrolled = scrolled

    def _build_listing_status(self, Gtk) -> None:
        self.status_line = Gtk.Label(xalign=0)
        self.status_line.set_name("sftp-status-line")
        self.status_line.add_css_class("dim-label")
        self.status_line.set_margin_start(6)
        self.status_line.set_margin_end(6)
        self.status_line.set_margin_bottom(6)
        self.widget.append(self.status_line)
        self._update_status_line()

    def _apply_row_icon(self, image, row) -> None:
        from navskel.ui.app_css import icon_px
        from navskel.ui.catalog_icons import catalog_icon

        kind = _name_icon_kind(row)
        if kind is None:
            image.set_from_paintable(None)
            image.set_from_icon_name(_name_icon(row))
            image._sftp_texture = None
            return
        size = icon_px()
        scale = image.get_scale_factor() if hasattr(
            image, "get_scale_factor") else 1
        texture = catalog_icon(kind, size, scale)
        if getattr(image, "_sftp_texture", None) is not texture:
            image.set_pixel_size(size)
            image.set_from_paintable(texture)
            image._sftp_texture = texture

    def refresh_row_icons(self) -> None:
        from gi.repository import Gtk

        pending = [self.view]
        while pending:
            widget = pending.pop()
            row = getattr(widget, "_sftp_row", None)
            if row is not None and isinstance(widget, Gtk.Image):
                self._apply_row_icon(widget, row)
            child = widget.get_first_child()
            while child is not None:
                pending.append(child)
                child = child.get_next_sibling()

    def _build_columns(self):
        from gi.repository import Gtk

        columns = (
            ("name", _("Name"), "name_text", SftpSortColumn.NAME),
            ("size", _("Size"), "size_text", SftpSortColumn.SIZE),
            ("mode", _("Permissions"), "mode_text", None),
            ("mtime", _("Modified"), "mtime_text", SftpSortColumn.MTIME),
        )
        for name, title, attribute, sort_column in columns:
            factory = Gtk.SignalListItemFactory()
            if name == "name":
                from gi.repository import Pango

                def setup(_factory, item):
                    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                    image = Gtk.Image()
                    image.set_name("sftp-cell-icon")
                    image.set_property("accessible-role",
                                       Gtk.AccessibleRole.PRESENTATION)
                    box.append(image)
                    label = Gtk.Label(
                        xalign=0, ellipsize=Pango.EllipsizeMode.END)
                    label.set_name("sftp-cell-name")
                    box.append(label)
                    item.set_child(box)

                def bind(_factory, item, attr=attribute):
                    row = item.get_item()
                    box = item.get_child()
                    box._sftp_row_position = item.get_position()
                    image = box.get_first_child()
                    image._sftp_row = row
                    self._apply_row_icon(image, row)
                    label = image.get_next_sibling()
                    label.set_text(getattr(row, attr))
                    label.set_tooltip_text(
                        _("Parent directory") if row.is_parent else row.kind_text)

                factory.connect("setup", setup)
                factory.connect("bind", bind)
            else:
                def setup_cell(_factory, item, cell_name=f"sftp-cell-{name}"):
                    label = Gtk.Label(xalign=0)
                    label.set_name(cell_name)
                    item.set_child(label)

                factory.connect("setup", setup_cell)

                def bind(_factory, item, attr=attribute):
                    row = item.get_item()
                    label = item.get_child()
                    label._sftp_row_position = item.get_position()
                    label.set_text(getattr(row, attr))
                    label.set_tooltip_text(
                        row.size_tooltip if attr == "size_text" else None)

                factory.connect("bind", bind)
            column = Gtk.ColumnViewColumn.new(title, factory)
            column.set_id(name)
            column.set_resizable(True)
            if sort_column is SftpSortColumn.NAME:
                column.set_expand(True)
            else:
                column.set_fixed_width(150 if name == "mtime" else 120)
            if sort_column is not None:
                self._sort_columns[sort_column] = column

                def compare(left, right, _data, selected=sort_column):
                    if left is self._probe_low and right is self._probe_high:
                        self._probe_column = selected
                    else:
                        self.gtk_real_compare_calls += 1
                    left_value = self._sort_value(left, selected)
                    right_value = self._sort_value(right, selected)
                    return (left_value > right_value) - (left_value < right_value)

                column.set_sorter(Gtk.CustomSorter.new(compare))
            self.view.append_column(column)

    @staticmethod
    def _sort_value(row, column):
        if column is SftpSortColumn.NAME:
            return row.sort_name
        if column is SftpSortColumn.TYPE:
            return row.kind_rank
        if column is SftpSortColumn.SIZE:
            return row.size_value
        return row.mtime_value

    def _selected_entries(self) -> tuple:
        selected = self._selected_raw
        return tuple(self.model.rows[source_index].entry
                     for source_index in self.model.order
                     if self.model.rows[source_index].raw_filename in selected)

    def _download_selection(self):
        selected = self.selection.get_selection()
        if self.model.parent_visible:
            selected.remove(0)
        return selected

    def _install_file_controllers(self) -> None:
        from gi.repository import Gdk, Gtk

        shortcuts = Gtk.ShortcutController()
        shortcuts.set_scope(Gtk.ShortcutScope.LOCAL)
        shortcuts.set_name("shortcuts-sftp-files")
        for key, modifiers, action in (
                (Gdk.KEY_F2, Gdk.ModifierType.NO_MODIFIER_MASK, "rename"),
                (Gdk.KEY_Delete, Gdk.ModifierType.NO_MODIFIER_MASK, "delete"),
                (Gdk.KEY_Menu, Gdk.ModifierType.NO_MODIFIER_MASK, "menu"),
                (Gdk.KEY_F10, Gdk.ModifierType.SHIFT_MASK, "menu")):
            trigger = Gtk.KeyvalTrigger.new(key, modifiers)
            shortcut = Gtk.Shortcut.new(trigger, Gtk.CallbackAction.new(
                lambda *_args, selected=action: self._file_shortcut(selected)))
            shortcuts.add_shortcut(shortcut)
        self.view.add_controller(shortcuts)
        click = Gtk.GestureClick()
        click.set_button(3)
        click.connect("pressed", self._context_pressed)
        self.view.add_controller(click)

    def _file_shortcut(self, action) -> bool:
        if action == "rename":
            entries = self._selected_entries()
            if len(entries) == 1:
                state = self._state
                if (state is not None and not state.closed and state.error is None
                        and self._service is not None
                        and self._service.state is SftpState.CONNECTED
                        and (not state.done or not self._done
                             or len(self.model.rows) != len(state.entries))):
                    self._rename_retry_for = entries[0].raw_filename
                    self._update_status_line()
                    return True
                if self._rename_retry_for is not None:
                    self._rename_retry_for = None
                    self._update_status_line()
                self._open_rename()
        elif action == "delete":
            if self._selected_entries():
                self._open_delete()
        else:
            self._show_selected_menu()
        return True

    def _context_pressed(self, _gesture, _n_press, x, y) -> None:
        if not (self._can_mutate() or self._can_submit_transfer()):
            return
        position = self._row_position_at(x, y)
        if position is not None and not self.selection.is_selected(position):
            self.selection.unselect_all()
            self.selection.select_item(position, False)
        self._show_file_menu(self.view, x, y,
                             context_empty=position is None)

    def _row_position_at(self, x, y):
        widget = self.view.pick(x, y, 0)
        while widget is not None and widget is not self.view:
            position = getattr(widget, "_sftp_row_position", None)
            if position is not None:
                return position
            widget = widget.get_parent()
        return None

    def _show_selected_menu(self) -> None:
        if not (self._can_mutate() or self._can_submit_transfer()):
            return
        positions = [position for position in range(self.model.get_n_items())
                     if self.selection.is_selected(position)]
        if positions:
            x, y = self._row_rect(positions[0])
        else:
            x, y = 0, 0
        self._show_file_menu(self.view, x, y,
                             context_empty=not positions)

    def _row_rect(self, position) -> tuple[int, int]:
        pending = [self.view]
        while pending:
            widget = pending.pop()
            if getattr(widget, "_sftp_row_position", None) == position:
                translated = widget.translate_coordinates(self.view, 0, 0)
                if translated is not None:
                    return int(translated[-2]), int(translated[-1] + widget.get_height())
            child = widget.get_first_child()
            if child is not None:
                pending.append(child)
            sibling = widget.get_next_sibling()
            if sibling is not None:
                pending.append(sibling)
        return 0, 0

    def _activate_row(self, _view, position):
        service = self._service
        row = self.model.row_at(position)
        if service is None or service.state is not SftpState.CONNECTED \
                or row is None or self._canonical_path is None:
            return
        if getattr(row, "is_parent", False):
            self._navigate(lambda current: current.navigate_up())
            return
        entry = row.entry
        if entry.kind is not SftpEntryKind.DIRECTORY or entry.undecodable \
                or entry.is_symlink or entry.filename is None:
            return
        target = posixpath.join(self._canonical_path, entry.filename)
        self._navigate(lambda current: current.navigate_to(target))

    def _header_sort_changed(self, sorter, _change):
        if self._closed or not self._track_display or self._state is None:
            return
        self._probe_column = None
        ordering = int(sorter.compare(self._probe_low, self._probe_high))
        column = self._probe_column
        if column is None or ordering == 0:
            return
        state = self._state
        if state.set_display(column, ordering > 0, state.show_hidden):
            self._controller.set_display(
                state.sort_column, state.sort_descending, state.show_hidden,
                state.owner_id)
            if self.model.rows:
                self.stack.set_visible_child_name("loading")

    def _parent_row_visible_for(self, visible_count: int) -> bool:
        path = self._canonical_path
        at_root = path is None or path in ("", "/")
        return not at_root and visible_count > 0

    def _pre_set_parent_row(self, expected_visible: int) -> None:
        self.model.set_parent_row(
            self._parent_row_visible_for(expected_visible))

    def _update_parent_row(self) -> None:
        self.model.set_parent_row(
            self._parent_row_visible_for(len(self.model.order)))

    def _update_status_line(self) -> None:
        if self._rename_retry_for is not None:
            state = self._state
            if state is not None and state.error is None \
                    and self._selected_raw == {self._rename_retry_for}:
                self.status_line.set_text(_(
                    "The file list wasn't ready. Press F2 again to rename."))
                return
            self._rename_retry_for = None
        # Avoid scanning the row model when there is no selection to restore.
        visible = len(self.model.order)
        text = ngettext(
            "%(count)d object", "%(count)d objects", visible) % {"count": visible}
        if self._selected_raw:
            selected = tuple(
                row for row in self.model.rows
                if row.raw_filename in self._selected_raw)
            total_size = sum(
                row.entry.size for row in selected
                if row.entry.kind is SftpEntryKind.FILE
                and row.entry.size is not None)
            from navskel.ui.sftp_format import format_size

            text += " · " + _("Selected: %(count)d") % {"count": len(selected)}
            text += " · " + format_size(total_size)
        self.status_line.set_text(text)

    def _replace_rows(self, rows, order):
        had_focus = self._focus_is_in_table()
        self._track_selection = False
        self.view.set_model(None)
        self.model.replace_rows(rows, order)
        self.view.set_model(self.selection)
        self._restore_selection(order)
        self.scrolled.get_vadjustment().set_value(0)
        self._track_selection = True
        if had_focus:
            self.view.grab_focus()

    def _replace_order(self, order):
        had_focus = self._focus_is_in_table()
        self._track_selection = False
        self.view.set_model(None)
        self.model.apply_order(order)
        self.view.set_model(self.selection)
        self._restore_selection(order)
        self.scrolled.get_vadjustment().set_value(0)
        self._track_selection = True
        if had_focus:
            self.view.grab_focus()

    def _restore_selection(self, order):
        self.selection.unselect_all()
        offset = 1 if self.model.parent_visible else 0
        for position in selection_positions(
                self.model.rows, tuple(order), self._selected_raw):
            self.selection.select_item(position + offset, False)

    def _focus_is_in_table(self):
        root = self.widget.get_root()
        focus = root.get_focus() if root is not None else None
        while focus is not None:
            if focus is self.view:
                return True
            focus = focus.get_parent()
        return False

    def _selection_changed(self, _selection, position, count):
        if not self._track_selection or self._state is None:
            return
        for current in range(position, position + count):
            row = self.model.row_at(current)
            if row is None or getattr(row, "is_parent", False):
                continue
            if self.selection.is_selected(current):
                self._selected_raw.add(row.raw_filename)
            else:
                self._selected_raw.discard(row.raw_filename)
        self._state.set_selection(self._selected_raw)
        self._update_status_line()
        self._update_operation_ui()

    def selected_raw_filenames(self):
        return frozenset(self._selected_raw)
