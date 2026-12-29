from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CatalogDrag:
    node_id: str
    is_folder: bool
    parent_id: str | None


def drag_from_node(node, search_active: bool = False) -> CatalogDrag | None:
    if search_active or node is None:
        return None
    if getattr(node, "section", "catalog") != "catalog" \
            or getattr(node, "is_virtual", False):
        return None
    node_id = getattr(node, "node_id", None)
    if not isinstance(node_id, str) or not node_id:
        return None
    parent_id = getattr(node, "parent_id", None)
    if parent_id is not None and not isinstance(parent_id, str):
        return None
    return CatalogDrag(node_id, bool(node.is_folder), parent_id)


def can_drop(drag: CatalogDrag | None, target, ancestor_ids=(),
             search_active: bool = False) -> bool:
    if drag is None or search_active:
        return False
    if target is None:
        return True
    if getattr(target, "section", "catalog") != "catalog" \
            or getattr(target, "is_virtual", False) or not target.is_folder:
        return False
    if drag.is_folder and drag.node_id in set(ancestor_ids):
        return False
    return True


class CatalogDndController:
    def __init__(self, view, is_search_active, on_move) -> None:
        self._view = view
        self._is_search_active = is_search_active
        self._on_move = on_move
        self._install_root_target()

    def _gtk_modules(self):
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        return Gdk, Gtk

    def _install_root_target(self) -> None:
        from navskel.ui.catalog import get_catalog_node_class

        Gdk, Gtk = self._gtk_modules()
        target = Gtk.DropTarget.new(get_catalog_node_class(),
                                    Gdk.DragAction.MOVE)
        target.set_name("catalog-root-drop-target")
        target.connect("accept", self._on_root_accept)
        target.connect("drop", self._on_root_drop)
        self._view.add_controller(target)

    def setup_row(self, list_item, row_widget) -> None:
        from navskel.ui.catalog import get_catalog_node_class

        Gdk, Gtk = self._gtk_modules()
        source = Gtk.DragSource()
        source.set_name("catalog-drag-source")
        source.set_actions(Gdk.DragAction.MOVE)
        source.connect("prepare", self._on_prepare, list_item)
        row_widget.add_controller(source)

        target = Gtk.DropTarget.new(get_catalog_node_class(),
                                    Gdk.DragAction.MOVE)
        target.set_name("catalog-row-drop-target")
        target.connect("accept", self._on_row_accept, list_item)
        target.connect("drop", self._on_row_drop, list_item)
        row_widget.add_controller(target)

    def _on_prepare(self, _source, _x, _y, list_item):
        _Gdk, _Gtk = self._gtk_modules()
        from gi.repository import Gdk

        row = list_item.get_item()
        node = row.get_item() if row is not None else None
        if drag_from_node(node, self._is_search_active()) is None:
            return None
        return Gdk.ContentProvider.new_for_value(node)

    def _on_row_accept(self, target, drop, list_item) -> bool:
        node, _ancestor_ids = self._row_target(list_item)
        target_valid = node is not None and node.is_folder \
            and getattr(node, "section", "catalog") == "catalog" \
            and not getattr(node, "is_virtual", False)
        return (target_valid and not self._is_search_active()
                and drop.get_formats().match(target.get_formats()))

    def _on_root_accept(self, target, drop) -> bool:
        return (not self._is_search_active()
                and drop.get_formats().match(target.get_formats()))

    def _root_position_valid(self, x, y) -> bool:
        from navskel.ui.catalog import is_empty_area, is_row_widget

        _Gdk, Gtk = self._gtk_modules()
        picked = self._view.pick(x, y, Gtk.PickFlags.DEFAULT)
        return is_empty_area(picked, self._view, is_row_widget)

    def _row_target(self, list_item):
        row = list_item.get_item()
        if row is None:
            return None, ()
        node = row.get_item()
        ancestor_ids = []
        current = row
        while current is not None:
            item = current.get_item()
            if item is not None:
                ancestor_ids.append(item.node_id)
            current = current.get_parent()
        return node, ancestor_ids

    def _on_row_drop(self, _target, value, _x, _y, list_item) -> bool:
        node, ancestor_ids = self._row_target(list_item)
        if node is None:
            return False
        return self._finish_drop(value, node, ancestor_ids, node.node_id)

    def _on_root_drop(self, _target, value, x, y) -> bool:
        if not self._root_position_valid(x, y):
            return False
        return self._finish_drop(value, None, (), None)

    def _finish_drop(self, value, target, ancestor_ids, target_id) -> bool:
        if self._is_search_active():
            return False
        drag = drag_from_node(value)
        if not can_drop(drag, target, ancestor_ids, search_active=False):
            return False
        if drag.parent_id == target_id:
            return True
        try:
            self._on_move(drag.node_id, drag.is_folder, target_id)
        except Exception:
            from navskel.ui import log_failure

            log_failure("drag-and-drop каталога")
            return False
        return True


def install_catalog_dnd(view, is_search_active, on_move) -> CatalogDndController:
    from navskel.ui.catalog import set_row_dnd_setup

    controller = CatalogDndController(view, is_search_active, on_move)
    set_row_dnd_setup(controller.setup_row)
    return controller
