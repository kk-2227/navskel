from dataclasses import dataclass

from navskel.i18n import _
from navskel.models import MAX_ROUTE_HOPS, AuthMethod, Server
from navskel.ui.error_messages import validation_error_message

AUTH_LABELS = {
    AuthMethod.PASSWORD: _("Password"),
    AuthMethod.KEY_FILE: _("Key file"),
    AuthMethod.SSH_AGENT: _("SSH agent"),
}
LABEL_TO_AUTH = {label: method for method, label in AUTH_LABELS.items()}

_DEFAULT_PORT_TEXT = "22"
_PROBE_BASE = dict(name="name", host="host.example", username="user",
                   port=22, auth_method=AuthMethod.PASSWORD)

GENERAL_ERROR_FIELD = "__all__"


class KeyFileUnavailableError(Exception):
    pass


@dataclass(frozen=True)
class ServerFormData:
    name: str
    host: str
    port: str
    username: str
    auth_method: AuthMethod
    key_path: str
    folder_id: str | None
    note: str
    color: str
    environment: str
    initial_sftp_path: str
    hop_ids: tuple[str, ...] = ()
    route_server_id: str | None = None


def validate_hop_selection(hop_ids, *, candidates=None,
                           self_id: str | None = None) -> str | None:
    if isinstance(hop_ids, list):
        hop_ids = tuple(hop_ids)
    if not isinstance(hop_ids, tuple):
        return _("Route hops must be an ordered list of server IDs")
    if len(hop_ids) > MAX_ROUTE_HOPS:
        return _("A route cannot have more than %(limit)s hops") % {
            "limit": MAX_ROUTE_HOPS}
    seen = set()
    info = None
    if candidates is not None:
        info = {cid: has_own for cid, _label, has_own in candidates}
    for hid in hop_ids:
        if not isinstance(hid, str) or not hid:
            return _("Route hops must be an ordered list of server IDs")
        if hid == self_id:
            return _("A server cannot be used as a hop for itself")
        if hid in seen:
            return _("A hop is listed more than once in the route")
        seen.add(hid)
        if info is not None:
            if hid not in info:
                return _("A hop server was not found in the catalog")
            if info[hid]:
                return _("A hop with its own route cannot be used as a hop in another route")
    return None


def validate_form(data: ServerFormData, *, hop_candidates=None,
                  self_id: str | None = None, allow_missing_key: bool = False) -> dict:
    try:
        Server(**_PROBE_BASE)
    except ValueError:
        return {GENERAL_ERROR_FIELD: _("Internal form validation error")}

    errors: dict = {}

    def probe(field: str, value) -> None:
        try:
            Server(**{**_PROBE_BASE, field: value})
        except ValueError as exc:
            errors[field] = validation_error_message(exc)

    probe("name", data.name.strip())
    probe("host", data.host.strip())
    probe("username", data.username.strip())

    try:
        port = int(data.port.strip())
    except ValueError:
        errors["port"] = _("%(field)s: expected an integer") % {"field": "port"}
    else:
        probe("port", port)

    if not isinstance(data.auth_method, AuthMethod):
        errors["auth_method"] = _("auth_method: invalid value")

    if isinstance(data.auth_method, AuthMethod):
        if data.auth_method is AuthMethod.KEY_FILE:
            try:
                key_server = Server(**{**_PROBE_BASE, "auth_method": data.auth_method,
                                       "key_path": data.key_path.strip() or None})
                if key_server.needs_key and not allow_missing_key:
                    key_server.snapshot()
            except ValueError as exc:
                errors["key_path"] = validation_error_message(exc)

    probe("folder_id", data.folder_id)
    probe("note", data.note.strip() if data.note.strip() else None)
    probe("color", data.color.strip() if data.color.strip() else None)
    probe("environment",
          data.environment.strip() if data.environment.strip() else None)
    probe("initial_sftp_path",
          data.initial_sftp_path.strip()
          if data.initial_sftp_path.strip() else None)

    hop_error = validate_hop_selection(
        data.hop_ids, candidates=hop_candidates, self_id=self_id)
    if hop_error is not None:
        errors["hop_ids"] = hop_error
    return errors


def form_to_server_kwargs(data: ServerFormData, *, allow_missing_key: bool = False) -> dict:
    errors = validate_form(data, allow_missing_key=allow_missing_key)
    if errors:
        first = next(iter(errors.items()))
        raise ValueError(f"{first[0]}: {first[1]}")
    key_path = (data.key_path.strip()
                if data.auth_method is AuthMethod.KEY_FILE
                and data.key_path.strip() else None)
    return dict(
        name=data.name.strip(),
        host=data.host.strip(),
        port=int(data.port.strip()),
        username=data.username.strip(),
        auth_method=data.auth_method,
        key_path=key_path,
        folder_id=data.folder_id,
        note=data.note.strip() if data.note.strip() else None,
        color=data.color.strip() if data.color.strip() else None,
        environment=(data.environment.strip()
                     if data.environment.strip() else None),
        initial_sftp_path=(data.initial_sftp_path.strip()
                           if data.initial_sftp_path.strip() else None),
    )


def folder_display_paths(folders) -> list:
    by_id = {fid: (name, parent_id) for fid, name, parent_id in folders}

    def resolve(folder_id, visiting=frozenset()) -> str:
        if folder_id in visiting or folder_id not in by_id:
            return by_id[folder_id][0] if folder_id in by_id else ""
        name, parent_id = by_id[folder_id]
        if parent_id is None or parent_id not in by_id:
            return name
        parent_path = resolve(parent_id, visiting | {folder_id})
        return f"{parent_path} / {name}" if parent_path else name

    items = [(fid, resolve(fid)) for fid in by_id]
    items.sort(key=lambda item: (item[1].casefold(), item[0]))
    return items


def _initial_form_data(server_kwargs=None) -> ServerFormData:
    if server_kwargs is None:
        return ServerFormData(
            name="", host="", port=_DEFAULT_PORT_TEXT, username="",
            auth_method=AuthMethod.PASSWORD, key_path="", folder_id=None,
            note="", color="", environment="", initial_sftp_path="")
    raw_hops = server_kwargs.get("hop_ids") or ()
    hop_ids = tuple(raw_hops) if isinstance(raw_hops, (list, tuple)) else ()
    return ServerFormData(
        name=server_kwargs.get("name", ""),
        host=server_kwargs.get("host", ""),
        port=str(server_kwargs.get("port", 22)),
        username=server_kwargs.get("username", ""),
        auth_method=server_kwargs.get("auth_method", AuthMethod.PASSWORD),
        key_path=server_kwargs.get("key_path") or "",
        folder_id=server_kwargs.get("folder_id"),
        note=server_kwargs.get("note") or "",
        color=server_kwargs.get("color") or "",
        environment=server_kwargs.get("environment") or "",
        initial_sftp_path=server_kwargs.get("initial_sftp_path") or "",
        hop_ids=hop_ids)


def show_field_error(dialog, field: str, text: str) -> bool:
    name = (f"error-{field}" if field != GENERAL_ERROR_FIELD
            else "error-general")
    found = []
    def walk(w):
        if hasattr(w, "get_name") and w.get_name() == name:
            found.append(w)
        c = w.get_first_child() if hasattr(w, "get_first_child") else None
        while c is not None:
            walk(c)
            c = c.get_next_sibling()
    walk(dialog)
    if not found:
        return False
    found[0].set_text(text)
    return True


def clear_field_errors(dialog) -> None:
    for w in _all_widgets(dialog):
        if hasattr(w, "get_name") and (w.get_name() or "").startswith(
                "error-"):
            w.set_text("")


def _all_widgets(root):
    stack = [root]
    while stack:
        w = stack.pop()
        yield w
        c = w.get_first_child() if hasattr(w, "get_first_child") else None
        while c is not None:
            stack.append(c)
            c = c.get_next_sibling()


def editor_title(initial=None) -> str:
    if initial and initial.get("name"):
        return _("Server")
    return _("New server")


def open_server_editor(parent_window, folders, on_result,
                       initial=None, *, route_candidates=None,
                       self_id=None) -> object:
    Gtk = _gtk()
    data = _initial_form_data(initial)
    allow_missing_key = bool(initial and data.auth_method is AuthMethod.KEY_FILE and not data.key_path)

    dialog = Gtk.Dialog(
        title=editor_title(initial),
        transient_for=parent_window, modal=True)
    dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL,
                       _("Save"), Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_spacing(6)
    box.set_margin_start(12)
    box.set_margin_end(12)
    box.set_margin_top(12)
    box.set_margin_bottom(12)

    general_error = Gtk.Label(xalign=0, wrap=True)
    general_error.set_name("error-general")
    general_error.add_css_class("error")

    def hide_empty(label):
        label.set_visible(False)
        label.connect("notify::label", lambda w, _p: w.set_visible(bool(w.get_text())))

    hide_empty(general_error)
    box.append(general_error)

    grid = Gtk.Grid(column_spacing=8, row_spacing=4)
    box.append(grid)
    errors: dict = {}
    labels = {}

    def add_row(row: int, label: str, widget, field: str) -> None:
        lab = Gtk.Label(label=label, xalign=1)
        labels[field] = lab
        grid.attach(lab, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)
        err = Gtk.Label(xalign=0, wrap=True)
        err.set_name(f"error-{field}")
        err.add_css_class("error")
        grid.attach(err, 1, row + 1, 1, 1)
        hide_empty(err)
        errors[field] = err

    row = 0
    entry_name = Gtk.Entry(text=data.name)
    entry_name.set_name("entry-name")
    add_row(row, _("Name *"), entry_name, "name"); row += 2
    entry_host = Gtk.Entry(text=data.host)
    entry_host.set_name("entry-host")
    add_row(row, _("Host *"), entry_host, "host"); row += 2
    entry_port = Gtk.Entry(text=data.port, width_chars=8)
    entry_port.set_name("entry-port")
    add_row(row, _("Port"), entry_port, "port"); row += 2
    entry_user = Gtk.Entry(text=data.username)
    entry_user.set_name("entry-user")
    add_row(row, _("Username *"), entry_user, "username"); row += 2

    auth_names = list(LABEL_TO_AUTH)
    drop_auth = Gtk.DropDown.new_from_strings(auth_names)
    drop_auth.set_selected(auth_names.index(AUTH_LABELS[data.auth_method]))
    drop_auth.set_name("drop-auth")
    add_row(row, _("Authorization"), drop_auth, "auth_method"); row += 2

    row_key = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    entry_key = Gtk.Entry(text=data.key_path, hexpand=True)
    entry_key.set_name("entry-key")
    btn_key = Gtk.Button(label=_("Select…"),
                         tooltip_text=_("Select private key file"))
    btn_key.set_name("btn-key")
    row_key.append(entry_key)
    row_key.append(btn_key)
    add_row(row, _("Key"), row_key, "key_path"); row += 2
    pub_warning = Gtk.Label(
        label=_("This is a .pub file (public key). A private key is needed — "
                "usually a file without the .pub extension. Saving is allowed."),
        xalign=0, wrap=True, visible=False)
    pub_warning.set_name("warning-pub")
    pub_warning.add_css_class("warning")
    grid.attach(pub_warning, 1, row, 1, 1)
    row += 1
    choose_error = Gtk.Label(xalign=0, wrap=True, visible=False)
    choose_error.set_name("error-choose")
    choose_error.add_css_class("error")
    grid.attach(choose_error, 1, row, 1, 1)
    row += 1

    def sync_key_sensitivity(*_args):
        is_key_mode = (LABEL_TO_AUTH[auth_names[drop_auth.get_selected()]]
                       is AuthMethod.KEY_FILE)
        labels["key_path"].set_visible(is_key_mode)
        row_key.set_visible(is_key_mode)
        if not is_key_mode:
            errors["key_path"].set_text("")
        entry_key.set_sensitive(is_key_mode)
        btn_key.set_sensitive(is_key_mode)

    drop_auth.connect("notify::selected", sync_key_sensitivity)
    sync_key_sensitivity()

    display_paths = folder_display_paths(folders)
    folder_names = [_("— Root —")] + [path for _id, path in display_paths]
    drop_folder = Gtk.DropDown.new_from_strings(folder_names)
    if data.folder_id is not None:
        for i, (fid, _path) in enumerate(display_paths):
            if fid == data.folder_id:
                drop_folder.set_selected(i + 1)
                break
    drop_folder.set_name("drop-folder")
    add_row(row, _("Folder"), drop_folder, "folder_id"); row += 2

    candidates = list(route_candidates or [])
    addable = [(cid, label) for cid, label, has_own in candidates
               if not has_own and cid != self_id]
    label_by_id = {cid: label for cid, label, _has_own in candidates}
    selected_hops = [(hid, label_by_id.get(hid, hid))
                     for hid in data.hop_ids]

    use_hops = Gtk.Switch(active=bool(data.hop_ids), halign=Gtk.Align.START)
    use_hops.set_name("switch-route")
    switch_label = Gtk.Label(label=_("Use jump hosts"), xalign=0)
    switch_label.set_mnemonic_widget(use_hops)
    switch_row = Gtk.Box(spacing=8)
    switch_row.append(use_hops)
    switch_row.append(switch_label)
    grid.attach(switch_row, 1, row, 1, 1)
    row += 1
    route_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    route_box.set_name("box-route-hops")
    route_box.set_tooltip_text(_(
        "Order: from client to target."))
    list_hops = Gtk.ListBox()
    list_hops.set_name("list-route-hops")
    list_hops.set_selection_mode(Gtk.SelectionMode.SINGLE)
    hops_scroll = Gtk.ScrolledWindow()
    hops_scroll.set_name("scroll-route-hops")
    hops_scroll.set_min_content_height(44)
    hops_scroll.set_max_content_height(44)
    hops_scroll.set_child(list_hops)
    route_box.append(hops_scroll)

    controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
    candidate_labels = ([_("Select a jump host…")] + [label for _, label in addable]
                        if addable else [_("No available hop servers")])
    drop_hops = Gtk.DropDown.new_from_strings(candidate_labels)
    drop_hops.set_name("drop-route-hop")
    drop_hops.set_hexpand(True)
    drop_hops.set_sensitive(bool(addable))
    controls.append(drop_hops)
    btn_add = Gtk.Button(label="+", tooltip_text=_("Add hop"))
    btn_add.set_name("btn-route-add")
    btn_remove = Gtk.Button(label="−", tooltip_text=_("Remove selected hop"))
    btn_remove.set_name("btn-route-remove")
    btn_up = Gtk.Button(label="↑", tooltip_text=_("Move hop up"))
    btn_up.set_name("btn-route-up")
    btn_down = Gtk.Button(label="↓", tooltip_text=_("Move hop down"))
    btn_down.set_name("btn-route-down")
    for b in (btn_add, btn_remove, btn_up, btn_down):
        controls.append(b)
    route_box.append(controls)
    add_row(row, _("Jump hosts"), route_box, "hop_ids"); row += 2

    def sync_route(*_args):
        enabled = use_hops.get_active()
        route_box.set_visible(enabled)
        labels["hop_ids"].set_visible(enabled)
        if not enabled:
            errors["hop_ids"].set_text("")
        idx = drop_hops.get_selected() - 1
        btn_add.set_sensitive(enabled and 0 <= idx < len(addable)
                              and addable[idx] not in selected_hops
                              and len(selected_hops) < MAX_ROUTE_HOPS)

    use_hops.connect("notify::active", sync_route)
    drop_hops.connect("notify::selected", sync_route)

    def refresh_route_rows(select_index=None):
        child = list_hops.get_first_child()
        while child is not None:
            list_hops.remove(child)
            child = list_hops.get_first_child()
        for _hid, label in selected_hops:
            row_label = Gtk.Label(label=label, xalign=0)
            list_hops.append(row_label)
        if select_index is not None and 0 <= select_index < len(selected_hops):
            list_hops.select_row(list_hops.get_row_at_index(select_index))
        sync_route()

    def on_route_add(*_args):
        idx = drop_hops.get_selected() - 1
        if not use_hops.get_active() or not 0 <= idx < len(addable):
            return
        hid, label = addable[idx]
        trial = [hid_sel for hid_sel, _lbl in selected_hops] + [hid]
        err = validate_hop_selection(trial, candidates=candidates, self_id=self_id)
        if err:
            show_field_error(dialog, "hop_ids", err)
            return
        selected_hops.append((hid, label))
        refresh_route_rows(len(selected_hops) - 1)
        show_field_error(dialog, "hop_ids", "")

    def selected_row_index():
        row_widget = list_hops.get_selected_row()
        return row_widget.get_index() if row_widget is not None else -1

    def on_route_remove(*_args):
        idx = selected_row_index()
        if 0 <= idx < len(selected_hops):
            selected_hops.pop(idx)
            refresh_route_rows(min(idx, len(selected_hops) - 1))
            show_field_error(dialog, "hop_ids", "")

    def on_route_move(delta):
        idx = selected_row_index()
        new_idx = idx + delta
        if 0 <= idx < len(selected_hops) and 0 <= new_idx < len(selected_hops):
            selected_hops[idx], selected_hops[new_idx] = (
                selected_hops[new_idx], selected_hops[idx])
            refresh_route_rows(new_idx)

    btn_add.connect("clicked", on_route_add)
    btn_remove.connect("clicked", on_route_remove)
    btn_up.connect("clicked", lambda _b: on_route_move(-1))
    btn_down.connect("clicked", lambda _b: on_route_move(1))
    refresh_route_rows()

    entry_env = Gtk.Entry(text=data.environment)
    entry_env.set_name("entry-env")
    entry_env.set_tooltip_text(_(
        "Environment label, for example PRODUCTION (optional, up to 32 "
        "characters, no line breaks)"))
    add_row(row, _("Environment label"), entry_env, "environment"); row += 2
    entry_color = Gtk.Entry(text=data.color)
    entry_color.set_name("entry-color")
    entry_color.set_tooltip_text(_("Label color, for example #ff0000"))
    add_row(row, _("Color"), entry_color, "color"); row += 2
    entry_sftp = Gtk.Entry(text=data.initial_sftp_path)
    entry_sftp.set_name("entry-sftp")
    add_row(row, _("Initial SFTP path"), entry_sftp, "initial_sftp_path")
    row += 2
    entry_note = Gtk.Entry(text=data.note)
    entry_note.set_name("entry-note")
    add_row(row, _("Note"), entry_note, "note"); row += 2

    def current_form_data() -> ServerFormData:
        return ServerFormData(
            name=entry_name.get_text(),
            host=entry_host.get_text(),
            port=entry_port.get_text(),
            username=entry_user.get_text(),
            auth_method=LABEL_TO_AUTH[auth_names[drop_auth.get_selected()]],
            key_path=entry_key.get_text() if row_key.get_visible() else "",
            folder_id=(display_paths[drop_folder.get_selected() - 1][0]
                       if drop_folder.get_selected() > 0 else None),
            note=entry_note.get_text(),
            color=entry_color.get_text(),
            environment=entry_env.get_text(),
            initial_sftp_path=entry_sftp.get_text(),
            hop_ids=tuple(hid for hid, _lbl in selected_hops) if use_hops.get_active() else (),
        )

    def show_errors(found: dict) -> None:
        general_error.set_text(found.get(GENERAL_ERROR_FIELD, ""))
        for field, label in errors.items():
            label.set_text(found.get(field, ""))

    def on_key_changed(*_args):
        pub_warning.set_visible(row_key.get_visible() and entry_key.get_text().strip()
                                .endswith(".pub"))
        choose_error.set_visible(False)

    drop_auth.connect("notify::selected", on_key_changed)
    entry_key.connect("changed", on_key_changed)
    on_key_changed()

    def choose_key(*_args):
        file_dialog = Gtk.FileDialog(title=_("Select key file"))
        file_dialog.set_modal(True)
        file_dialog.open(dialog, None, on_key_chosen)

    def on_key_chosen(source, result):
        try:
            gfile = source.open_finish(result)
        except Exception as exc:
            dismissed = False
            matches = getattr(exc, "matches", None)
            if callable(matches):
                try:
                    quark = Gtk.dialog_error_quark()
                    dismissed = (
                        matches(quark, int(Gtk.DialogError.DISMISSED))
                        or matches(quark, int(Gtk.DialogError.CANCELLED)))
                except Exception:
                    dismissed = False
            if dismissed:
                return
            choose_error.set_text(_(
                "File chooser is unavailable. Enter the key path manually."))
            choose_error.set_visible(True)
            return
        if gfile is not None:
            entry_key.set_text(gfile.get_path() or "")

    btn_key.connect("clicked", choose_key)

    def on_response(dialog, response):
        if response == Gtk.ResponseType.OK:
            pending = current_form_data()
            found = validate_form(pending,
                                  hop_candidates=candidates, self_id=self_id,
                                  allow_missing_key=allow_missing_key)
            if use_hops.get_active() and not pending.hop_ids:
                found["hop_ids"] = _("Add a jump host or turn off jump hosts.")
            if found:
                show_errors(found)
                return
            dialog.set_sensitive(False)
            if data.hop_ids and not pending.hop_ids:
                from navskel.ui.catalog_menu import confirm_delete

                def confirmed(accepted):
                    if accepted:
                        on_result(pending)
                    else:
                        dialog.set_sensitive(True)

                confirm_delete(dialog, _("Remove the saved ProxyJump route and connect directly?"),
                               confirmed)
            else:
                on_result(pending)
            return
        on_result(None)
        dialog.destroy()

    dialog.connect("response", on_response)
    dialog.present()
    return dialog


def _gtk():
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    return Gtk
