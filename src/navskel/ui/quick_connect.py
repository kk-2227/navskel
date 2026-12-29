from dataclasses import replace

from navskel.i18n import _
from navskel.models import AuthMethod, Server
from navskel.ui.server_editor import (
    ServerFormData,
    folder_display_paths,
    form_to_server_kwargs,
    validate_form,
)


def _connect_form(data: ServerFormData) -> ServerFormData:
    if data.name.strip():
        return data
    return replace(
        data, name=f"{data.username.strip()}@{data.host.strip()}")


def validate_quick_form(data: ServerFormData, *, for_save: bool = False) -> dict:
    return validate_form(_connect_form(data) if not for_save else data)


def quick_form_to_server_kwargs(
        data: ServerFormData, *, for_save: bool = False) -> dict:
    return form_to_server_kwargs(
        _connect_form(data) if not for_save else data)


def quick_form_to_snapshot(data: ServerFormData):
    return Server(**quick_form_to_server_kwargs(data)).snapshot()


def collect_saved_routes(servers) -> list[tuple[str, str]]:
    names = {s.id: s.name for s in servers}
    result = []
    for server in sorted(servers, key=lambda s: (s.name.casefold(), s.id)):
        hops = getattr(server, "hop_ids", ())
        if not hops:
            continue
        hop_labels = ""
        for index, hid in enumerate(hops):
            if index:
                hop_labels += ", "
            hop_labels += names.get(hid, "?")
        result.append((server.id, f"{server.name} ({hop_labels})"))
    return result


def open_quick_connect(parent_window, folders, on_result,
                       initial=None, *, saved_routes=None) -> object:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    from navskel.ui.server_editor import _initial_form_data

    data = _initial_form_data(initial)
    dialog = Gtk.Dialog(
        title=_("Quick connect"), transient_for=parent_window, modal=True)
    dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL,
                       _("Save"), Gtk.ResponseType.APPLY,
                       _("Connect"), Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_spacing(6)
    for method in ("set_margin_start", "set_margin_end",
                   "set_margin_top", "set_margin_bottom"):
        getattr(box, method)(12)

    general_error = Gtk.Label(xalign=0, wrap=True)
    general_error.set_name("error-general")
    general_error.add_css_class("error")
    box.append(general_error)
    grid = Gtk.Grid(column_spacing=8, row_spacing=4)
    box.append(grid)
    errors = {}

    def add_row(row, label, widget, field):
        lab = Gtk.Label(label=label, xalign=1)
        grid.attach(lab, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)
        err = Gtk.Label(xalign=0, wrap=True)
        err.set_name(f"error-{field}")
        err.add_css_class("error")
        grid.attach(err, 1, row + 1, 1, 1)
        errors[field] = err

    row = 0
    entry_name = Gtk.Entry(text=data.name)
    entry_name.set_name("entry-name")
    add_row(row, _("Name (required to save)"), entry_name, "name")
    row += 2
    entry_host = Gtk.Entry(text=data.host)
    entry_host.set_name("entry-host")
    add_row(row, _("Host *"), entry_host, "host")
    row += 2
    entry_port = Gtk.Entry(text=data.port, width_chars=8)
    entry_port.set_name("entry-port")
    add_row(row, _("Port"), entry_port, "port")
    row += 2
    entry_user = Gtk.Entry(text=data.username)
    entry_user.set_name("entry-user")
    add_row(row, _("Username *"), entry_user, "username")
    row += 2

    from navskel.ui.server_editor import AUTH_LABELS, LABEL_TO_AUTH

    auth_names = list(LABEL_TO_AUTH)
    drop_auth = Gtk.DropDown.new_from_strings(auth_names)
    drop_auth.set_selected(auth_names.index(AUTH_LABELS[data.auth_method]))
    drop_auth.set_name("drop-auth")
    add_row(row, _("Authorization"), drop_auth, "auth_method")
    row += 2

    entry_key = Gtk.Entry(text=data.key_path, hexpand=True)
    entry_key.set_name("entry-key")
    add_row(row, _("Key"), entry_key, "key_path")
    row += 2
    pub_warning = Gtk.Label(
        label=_("This is a .pub file (public key). A private key is needed — "
                "usually a file without the .pub extension. Saving is allowed."),
        xalign=0, wrap=True, visible=False)
    pub_warning.set_name("warning-pub")
    pub_warning.add_css_class("warning")
    grid.attach(pub_warning, 1, row, 1, 1)
    row += 1

    def sync_key_sensitivity(*_args):
        is_key_mode = (LABEL_TO_AUTH[auth_names[drop_auth.get_selected()]]
                       is AuthMethod.KEY_FILE)
        entry_key.set_sensitive(is_key_mode)

    drop_auth.connect("notify::selected", sync_key_sensitivity)
    sync_key_sensitivity()
    entry_key.connect(
        "changed", lambda entry: pub_warning.set_visible(
            entry.get_text().strip().endswith(".pub")))
    pub_warning.set_visible(data.key_path.strip().endswith(".pub"))

    display_paths = folder_display_paths(folders)
    folder_names = [_("— Root —")] + [path for _id, path in display_paths]
    drop_folder = Gtk.DropDown.new_from_strings(folder_names)
    if data.folder_id is not None:
        for index, (folder_id, _path) in enumerate(display_paths):
            if folder_id == data.folder_id:
                drop_folder.set_selected(index + 1)
                break
    drop_folder.set_name("drop-folder")
    add_row(row, _("Folder"), drop_folder, "folder_id")
    row += 2

    saved_routes_list = list(saved_routes or [])
    route_choices = [_("Direct (use fields above)")] + [
        label for _sid, label in saved_routes_list]
    drop_route = Gtk.DropDown.new_from_strings(route_choices)
    drop_route.set_selected(0)
    drop_route.set_name("drop-saved-route")
    add_row(row, _("Saved route"), drop_route, "route_server_id")

    def current_form_data():
        idx = drop_route.get_selected()
        route_id = (saved_routes_list[idx - 1][0]
                    if 1 <= idx <= len(saved_routes_list) else None)
        return ServerFormData(
            name=entry_name.get_text(),
            host=entry_host.get_text(),
            port=entry_port.get_text(),
            username=entry_user.get_text(),
            auth_method=LABEL_TO_AUTH[auth_names[drop_auth.get_selected()]],
            key_path=entry_key.get_text(),
            folder_id=(display_paths[drop_folder.get_selected() - 1][0]
                       if drop_folder.get_selected() > 0 else None),
            note="", color="", environment="", initial_sftp_path="",
            route_server_id=route_id)

    def show_errors(found):
        general_error.set_text(found.get("__all__", ""))
        for field, label in errors.items():
            label.set_text(found.get(field, ""))

    def on_response(dialog, response):
        if response not in (Gtk.ResponseType.OK, Gtk.ResponseType.APPLY):
            on_result(None, None)
            dialog.destroy()
            return
        current = current_form_data()
        for_save = response == Gtk.ResponseType.APPLY
        use_saved_route = not for_save and current.route_server_id is not None
        found = ({} if use_saved_route
                 else validate_quick_form(current, for_save=for_save))
        if found:
            show_errors(found)
            return
        if for_save:
            dialog.set_sensitive(False)
            on_result("save", current)
            return
        dialog.destroy()
        on_result("connect", current)

    dialog.connect("response", on_response)
    dialog.present()
    return dialog
