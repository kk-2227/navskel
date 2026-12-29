from navskel.i18n import _
from navskel.ui.app_css import icon_px
from navskel.ui.catalog_icons import catalog_icon

_cache: dict = {}

ROW_INDENT = 14
ROW_INDENT_EXTRA = 2
ICON_GAP = 7
MAX_DEPTH_CLASS = 5
ROW_LEFT = 8
THEME_EXPANDER_AREA = 20
THEME_LEAF_AREA = 16
THEME_INDENT = 12
ICON_BASE_X = 28
ICON_STEP_FOLDER = 14
ICON_STEP_LEAF = 12


def icon_margin_start(depth: int, leaf: bool, scale_percent: int) -> int:
    from navskel.ui.scale import px

    step = ICON_STEP_LEAF if leaf else ICON_STEP_FOLDER
    target = int(round((ICON_BASE_X + step * depth) * scale_percent / 100.0))
    area = THEME_LEAF_AREA if leaf else THEME_EXPANDER_AREA
    return max(0, target - px(ROW_LEFT) - area - THEME_INDENT * depth)


def get_catalog_node_class():
    """Define the GObject type lazily so importing the module does not initialize GTK."""
    node_class = _cache.get("CatalogNode")
    if node_class is None:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gio, GObject

        class CatalogNode(GObject.Object):
            __gtype_name__ = "NavskelCatalogNode"

            def __init__(self, node_id: str, name: str, is_folder: bool,
                         parent_id: str | None = None, *, favorite: bool = False,
                         section: str = "catalog", is_virtual: bool = False):
                super().__init__()
                self.node_id = node_id
                self.name = name
                self.is_folder = is_folder
                self.parent_id = parent_id
                self.favorite = favorite
                self.section = section
                self.is_virtual = is_virtual
                self.node_key = (section, node_id)
                self.children = (
                    Gio.ListStore(item_type=CatalogNode)
                    if is_folder else None
                )

        node_class = CatalogNode
        _cache["CatalogNode"] = node_class
    return node_class


def _create_func(item):
    return item.children if item.is_folder else None


def _row_icon_kind(node) -> str:
    if node.is_virtual:
        return "star"
    if node.is_folder:
        return "folder"
    return "server"


def build_catalog_tree():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    node_class = get_catalog_node_class()
    from gi.repository import Gio

    root_store = Gio.ListStore(item_type=node_class)
    tree_model = Gtk.TreeListModel.new(
        root_store, False, False, _create_func)
    selection = Gtk.SingleSelection(model=tree_model)
    selection.set_autoselect(False)

    factory = Gtk.SignalListItemFactory()

    def on_setup(_factory, list_item):
        expander = Gtk.TreeExpander()
        # GTK supplies a Boolean indent toggle; row spacing completes the per-level offset.
        try:
            expander.set_property("indent-for-depth", True)
        except Exception:
            from navskel.ui import log_failure

            log_failure("отступ уровня дерева каталога")
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        box.set_name("catalog-row-box")
        icon = Gtk.Image(pixel_size=icon_px())
        icon.set_name("catalog-row-icon")
        icon.set_property("accessible-role", Gtk.AccessibleRole.PRESENTATION)
        box.append(icon)
        label = Gtk.Label(xalign=0)
        label.set_name("catalog-name")
        box.append(label)
        box._catalog_count = None
        expander.set_child(box)
        list_item.set_child(expander)
        gesture = Gtk.GestureClick(button=3)
        gesture.set_name("gesture-row-menu")

        def on_pressed(g, n_press, x, y):
            row = list_item.get_item()
            node = row.get_item() if row is not None else None
            if _row_menu_handler is None or node is None:
                return
            g.set_state(Gtk.EventSequenceState.CLAIMED)
            try:
                _row_menu_handler(node, expander, x, y)
            except Exception:
                from navskel.ui import log_failure

                log_failure("меню строки каталога")

        gesture.connect("pressed", on_pressed)
        expander.add_controller(gesture)
        if _row_dnd_setup is not None:
            try:
                _row_dnd_setup(list_item, expander)
            except Exception:
                from navskel.ui import log_failure

                log_failure("установка drag-and-drop строки каталога")

    def on_bind(_factory, list_item):
        expander = list_item.get_child()
        row = list_item.get_item()
        expander.set_list_row(row)
        node = row.get_item()
        if node.is_virtual:
            accessible = _("Favorite servers")
        elif node.favorite:
            accessible = _("Favorite server")
        else:
            accessible = _("Not a favorite server")
        box = expander.get_child()
        icon = box.get_first_child()
        label = icon.get_next_sibling()
        count = box._catalog_count
        device_scale = expander.get_scale_factor() if hasattr(
            expander, "get_scale_factor") else 1
        size = icon_px()
        icon.set_pixel_size(size)
        texture = catalog_icon(_row_icon_kind(node), size, device_scale)
        if getattr(icon, "_catalog_texture", None) is not texture:
            icon.set_from_paintable(texture)
            icon._catalog_texture = texture
        if node.favorite and not node.is_folder and not node.is_virtual:
            label.set_text(f"★ {node.name}")
        else:
            label.set_text(node.name)
        label.set_tooltip_text(accessible)
        label.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"{accessible}: {node.name}"])
        if node.is_virtual:
            if count is None:
                spacer = Gtk.Box(hexpand=True)
                box.append(spacer)
                count = Gtk.Label(xalign=1)
                count.set_name("catalog-count")
                count.add_css_class("dim-label")
                count.set_property(
                    "accessible-role", Gtk.AccessibleRole.PRESENTATION)
                box.append(count)
                box._catalog_count = count
            favorites = len(node.children) if node.children is not None else 0
            count.set_text(str(favorites))
            count.set_visible(True)
        elif count is not None:
            count.set_visible(False)
            count.set_text("")
        depth = row.get_depth()
        classes = ["catalog-row"]
        if depth == 0:
            classes.append("catalog-row-top")
        if not node.is_folder:
            classes.append("catalog-row-leaf")
        if getattr(box, "_catalog_classes", None) != classes:
            box.set_css_classes(classes)
            box._catalog_classes = classes
        from navskel.ui.scale import current_scale

        margin = icon_margin_start(
            depth, not node.is_folder, current_scale())
        if getattr(box, "_catalog_margin", None) != margin:
            box.set_margin_start(margin)
            box._catalog_margin = margin

    def on_unbind(_factory, list_item):
        expander = list_item.get_child()
        expander.set_list_row(None)
        box = expander.get_child()
        icon = box.get_first_child()
        label = icon.get_next_sibling()
        icon.clear()
        icon._catalog_texture = None
        label.set_tooltip_text(None)
        label.set_text("")
        count = box._catalog_count
        if count is not None:
            count.set_visible(False)
            count.set_text("")

    def on_teardown(_factory, list_item):
        list_item.set_child(None)

    factory.connect("setup", on_setup)
    factory.connect("bind", on_bind)
    factory.connect("unbind", on_unbind)
    factory.connect("teardown", on_teardown)

    view = Gtk.ListView(model=selection, factory=factory)
    view.set_name("catalog-tree")
    return view, root_store, tree_model, selection


def _entry_to_node(entry, parent_id=None):
    node_class = get_catalog_node_class()
    actual_parent = entry.folder_id if entry.section == "favorites" \
        and not entry.is_folder else parent_id
    node = node_class(
        entry.id, entry.name, entry.is_folder, actual_parent,
        favorite=entry.favorite, section=entry.section,
        is_virtual=entry.is_virtual)
    if entry.is_folder and entry.children:
        for child in entry.children:
            node.children.append(_entry_to_node(child, entry.id))
    return node


_row_menu_handler = None


def set_row_menu_handler(handler) -> None:
    global _row_menu_handler
    _row_menu_handler = handler


_row_dnd_setup = None


def set_row_dnd_setup(handler) -> None:
    global _row_dnd_setup
    _row_dnd_setup = handler


def build_catalog_store(data):
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio

    node_class = get_catalog_node_class()
    root = Gio.ListStore(item_type=node_class)
    for entry in data:
        root.append(_entry_to_node(entry))
    return root


def _node_key(item):
    return getattr(item, "node_key", (
        getattr(item, "section", "catalog"), item.node_id))


def _capture_tree_state(tree_model, selection):
    selected_key = None
    row = selection.get_selected_item() if selection is not None else None
    if row is not None and row.get_item() is not None:
        selected_key = _node_key(row.get_item())
    expanded_keys = set()
    known_folder_keys = set()
    for i in range(tree_model.get_n_items()):
        row = tree_model.get_item(i)
        if row is None:
            continue
        item = row.get_item()
        if item is None or not item.is_folder:
            continue
        key = _node_key(item)
        known_folder_keys.add(key)
        if row.get_expanded():
            expanded_keys.add(key)
    return selected_key, expanded_keys, known_folder_keys


def _restore_tree_state(tree_model, selection, selected_id, expanded_ids,
                        known_folder_keys=None, expand_all=False):
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    selected_position = Gtk.INVALID_LIST_POSITION
    i = 0
    while i < tree_model.get_n_items():
        row = tree_model.get_item(i)
        item = row.get_item() if row is not None else None
        if item is None:
            i += 1
            continue
        key = _node_key(item)
        is_new_virtual = getattr(item, "is_virtual", False) \
            and known_folder_keys is not None and key not in known_folder_keys
        if item.is_folder and (expand_all or key in expanded_ids
                               or is_new_virtual) and not row.get_expanded():
            row.set_expanded(True)
        if (key == selected_id if isinstance(selected_id, tuple)
                else item.node_id == selected_id):
            selected_position = i
        i += 1
    if selection is not None:
        selection.set_selected(selected_position)


def refresh_catalog_store(root_store, tree_model, selection, data,
                          extra_expand=(), *, state=None,
                          expand_all=False) -> None:
    if state is None:
        state = _capture_tree_state(tree_model, selection)
    selected_id, expanded_ids = state[:2]
    known_folder_keys = state[2] if len(state) > 2 else None
    expanded_ids = set(expanded_ids)
    expanded_ids |= {
        node_id if isinstance(node_id, tuple) else ("catalog", node_id)
        for node_id in extra_expand}
    autoexpand = tree_model.get_autoexpand()
    try:
        nodes = [_entry_to_node(entry) for entry in data]
        selection.set_model(None)
        try:
            if expand_all:
                tree_model.set_autoexpand(True)
            root_store.splice(0, root_store.get_n_items(), nodes)
        finally:
            selection.set_model(tree_model)
        _restore_tree_state(
            tree_model, selection, selected_id, expanded_ids,
            known_folder_keys=known_folder_keys, expand_all=expand_all)
    finally:
        if expand_all:
            tree_model.set_autoexpand(autoexpand)


def expanded_folder_ids(tree_model) -> tuple:
    ids = []
    for i in range(tree_model.get_n_items()):
        row = tree_model.get_item(i)
        item = row.get_item() if row is not None else None
        if item is None or not item.is_folder:
            continue
        if getattr(item, "is_virtual", False):
            continue
        if _node_key(item)[0] != "catalog":
            continue
        if row.get_expanded():
            ids.append(item.node_id)
    return tuple(ids)


def select_node_by_id(tree_model, selection, node_id,
                      section="catalog") -> bool:
    for i in range(tree_model.get_n_items()):
        row = tree_model.get_item(i)
        item = row.get_item() if row is not None else None
        if item is not None and item.node_id == node_id and (
                section is None or _node_key(item)[0] == section):
            selection.set_selected(i)
            return True
    return False


def expand_node_by_id(tree_model, node_id, section="catalog") -> bool:
    for i in range(tree_model.get_n_items()):
        row = tree_model.get_item(i)
        item = row.get_item() if row is not None else None
        if item is not None and item.node_id == node_id and (
                section is None or _node_key(item)[0] == section):
            if not item.is_folder:
                return False
            if not row.get_expanded():
                row.set_expanded(True)
            return True
    return False


def choose_catalog_page(state: str, n_roots: int) -> str:
    if state == "loading":
        return "loading"
    if state == "error":
        return "error"
    return "tree" if n_roots > 0 else "empty"


def install_tree_shortcuts(view, handler, on_error=None) -> None:
    Gtk = _gtk()
    from gi.repository import Gdk

    controller = Gtk.ShortcutController()
    controller.set_scope(Gtk.ShortcutScope.LOCAL)
    controller.set_name("shortcuts-catalog")
    for key, action in ((Gdk.KEY_F2, "rename"),
                        (Gdk.KEY_Delete, "delete"),
                        (Gdk.KEY_Menu, "menu")):
        trigger = Gtk.KeyvalTrigger.new(key, Gdk.ModifierType.NO_MODIFIER_MASK)
        shortcut = Gtk.Shortcut.new(trigger,
                                    Gtk.CallbackAction.new(
                                        lambda *a, act=action:
                                        _dispatch(handler, act, on_error)))
        controller.add_shortcut(shortcut)
    trigger = Gtk.KeyvalTrigger.new(Gdk.KEY_F10, Gdk.ModifierType.SHIFT_MASK)
    shortcut = Gtk.Shortcut.new(trigger, Gtk.CallbackAction.new(
        lambda *a: _dispatch(handler, "menu", on_error)))
    controller.add_shortcut(shortcut)
    view.add_controller(controller)


def _dispatch(handler, action: str, on_error=None) -> bool:
    from navskel.ui import log_failure

    try:
        handler(action)
    except Exception:
        log_failure(f"клавиша каталога: {action}")
        if on_error is not None:
            try:
                on_error()
            except Exception:
                log_failure("статус после ошибки клавиши каталога")
    return True


def is_empty_area(picked, view, is_row) -> bool:
    widget = picked
    while widget is not None and widget is not view:
        if is_row(widget):
            return False
        widget = widget.get_parent()
    return True


def is_row_widget(widget) -> bool:
    Gtk = _gtk()
    from gi.repository import GObject

    return (isinstance(widget, Gtk.TreeExpander)
            or GObject.type_name(widget.__gtype__) == "GtkListItemWidget")


def _gtk():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    return Gtk
