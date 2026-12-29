from navskel.i18n import _, ngettext
from navskel.ui.error_messages import validation_error_message


MENU_SPEC = {
    "server": [
        ("cat.open", _("Open"), False),
        ("cat.edit", _("Edit"), True),
        ("cat.duplicate", _("Duplicate"), True),
        ("cat.move", _("Move to…"), True),
        ("cat.delete", _("Delete"), True),
    ],
    "folder": [
        ("cat.new-server", _("New connection"), True),
        ("cat.new-folder", _("New folder"), True),
        ("cat.new-root-folder", _("New root folder"), True),
        ("cat.rename", _("Rename"), True),
        ("cat.move", _("Move to…"), True),
        ("cat.delete", _("Delete"), True),
    ],
    "empty": [
        ("cat.new-server", _("New connection"), True),
        ("cat.new-folder", _("New folder"), True),
    ],
    "favorites": [],
}


def menu_spec(row_kind: str, open_enabled: bool = False,
              favorite: bool = False) -> list:
    items = list(MENU_SPEC[row_kind])
    if row_kind == "server":
        label = _("Remove from favorites") if favorite else _(
            "Add to favorites")
        items.insert(2, ("cat.favorite", label, True))
    if open_enabled and row_kind == "server":
        items = [(a, l, True if a == "cat.open" else e)
                 for a, l, e in items]
    return items


def move_targets(display_paths, folder_id=None,
                 forbidden_ids=()) -> list:
    targets = [(None, _("Root"))]
    for fid, path in display_paths:
        if fid in forbidden_ids:
            continue
        targets.append((fid, path))
    return targets


def build_menu(row_kind: str, open_enabled: bool = False,
               favorite: bool = False):
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GLib

    menu = Gio.Menu()
    for action, label, enabled in menu_spec(
            row_kind, open_enabled=open_enabled, favorite=favorite):
        item = Gio.MenuItem.new(label, f"win.{action}")
        item.set_attribute_value(
            "enabled", GLib.Variant.new_boolean(enabled))
        menu.append_item(item)
    return menu


def show_context_menu(view, row_kind: str, x: int, y: int,
                      action_group=None, open_enabled: bool = False,
                      favorite: bool = False) -> object:
    Gtk = _gtk()
    from gi.repository import Gdk

    if not open_enabled and action_group is not None:
        open_action = action_group.lookup_action("cat.open")
        open_enabled = open_action is not None and open_action.get_enabled()
    if favorite:
        model = build_menu(
            row_kind, open_enabled=open_enabled, favorite=True)
    else:
        model = build_menu(row_kind, open_enabled=open_enabled)
    popover = Gtk.PopoverMenu.new_from_model(model)
    popover.set_name("catalog-context-menu")
    if action_group is not None:
        popover.insert_action_group("win", action_group)
    popover.set_parent(view)
    popover.set_position(Gtk.PositionType.BOTTOM)
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
    popover.set_pointing_to(rect)
    popover.connect("closed", _on_popover_closed)
    popover.popup()
    return popover


def _on_popover_closed(popover) -> None:
    # Defer unparenting until activation completes or GTK can lose the action.
    from gi.repository import GLib

    GLib.idle_add(_unparent_popover, popover)


def _unparent_popover(popover) -> bool:
    if popover.get_parent() is not None:
        popover.unparent()
    return False


def confirm_delete(parent, text: str, on_result) -> None:
    Gtk = _gtk()

    alert = Gtk.AlertDialog(message=text)
    alert.set_buttons([_("Delete"), _("Cancel")])
    alert.set_cancel_button(1)
    alert.set_default_button(1)

    def done(source, result):
        try:
            index = source.choose_finish(result)
        except Exception as exc:
            _on_choose_error(exc, Gtk, on_result)
            return
        on_result(index == 0)

    alert.choose(parent, None, done)


def _dialog_dismissed(exc, gtk) -> bool:
    matches = getattr(exc, "matches", None)
    if not callable(matches):
        return False
    quark = gtk.dialog_error_quark()
    return any(matches(quark, int(code)) for code in
               (gtk.DialogError.DISMISSED, gtk.DialogError.CANCELLED))


def _on_choose_error(exc, gtk, on_result) -> None:
    if not _dialog_dismissed(exc, gtk):
        from navskel.ui import log_failure

        log_failure("подтверждение удаления", exc)
    on_result(False)


def rename_folder_dialog(parent, current: str, on_result,
                         title: str = _("Rename folder")) -> None:
    Gtk = _gtk()

    dialog = Gtk.Dialog(title=title, transient_for=parent,
                        modal=True)
    dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL,
                       _("Save"), Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_spacing(6)
    box.set_margin_start(12)
    box.set_margin_end(12)
    box.set_margin_top(12)
    entry = Gtk.Entry(text=current)
    entry.set_name("entry-rename")
    box.append(entry)
    err = Gtk.Label(xalign=0)
    err.set_name("error-rename")
    err.add_css_class("error")
    box.append(err)
    entry.set_activates_default(True)

    def on_response(dlg, response):
        if response == Gtk.ResponseType.OK:
            from navskel.models import Folder
            try:
                Folder(name=entry.get_text())
            except ValueError as exc:
                err.set_text(validation_error_message(exc))
                return
            on_result(entry.get_text(), dlg)
            return
        on_result(None, dlg)

    dialog.connect("response", on_response)
    dialog.present()


def move_folder_dialog(parent, targets, on_result) -> None:
    Gtk = _gtk()

    dialog = Gtk.Dialog(title=_("Move to…"), transient_for=parent,
                        modal=True)
    dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL,
                       _("Move"), Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_spacing(6)
    box.set_margin_start(12)
    box.set_margin_end(12)
    box.set_margin_top(12)
    drop = Gtk.DropDown.new_from_strings([label for _i, label in targets])
    drop.set_name("drop-move")
    box.append(drop)

    def on_response(dlg, response):
        if response == Gtk.ResponseType.OK:
            on_result(True, targets[drop.get_selected()][0])
            dlg.destroy()
            return
        on_result(False, None)
        dlg.destroy()

    dialog.connect("response", on_response)
    dialog.present()
    return dialog


def format_cascade_count(count) -> str:
    folders = ngettext(
        "%(count)s folder", "%(count)s folders", count.folders
    ) % {"count": count.folders}
    servers = ngettext(
        "%(count)s server", "%(count)s servers", count.servers
    ) % {"count": count.servers}
    return _("%(folders)s, %(servers)s") % {
        "folders": folders, "servers": servers,
    }


def _gtk():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    return Gtk
