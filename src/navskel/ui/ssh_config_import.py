from collections.abc import Callable
from typing import TYPE_CHECKING

from gi.repository import Gio, GLib, GObject, Gtk, Pango

from navskel.catalog_json import CatalogJsonError
from navskel.i18n import _
from navskel.models import AuthMethod, Server
from navskel.ssh_config_import import (
    ConfigHost, ConfigImport, ConfigPreview, GatewayDecision, KeyIssue, Notice, plan_config_import,
)
from navskel.ui.catalog_transfer import _dialog_body, _display, _error_message, _label
from navskel.ui.server_editor import folder_display_paths

if TYPE_CHECKING:
    from navskel.ui.catalog_transfer import CatalogTransfer


def source_error(error: Exception) -> str:
    if isinstance(error, CatalogJsonError):
        messages = {
            "ssh_config_missing": _("The SSH configuration file was not found."),
            "ssh_config_unreadable": _("The SSH configuration file could not be opened for reading."),
            "ssh_config_type": _("Choose a regular local SSH configuration file."),
            "ssh_config_size": _("The SSH configuration is too large to import."),
            "ssh_config_encoding": _("The SSH configuration must be a UTF-8 text file."),
            "ssh_config_controls": _("The SSH configuration contains a null or other control character."),
            "ssh_config_syntax": _("Line %(line)d is not a supported SSH configuration line."),
        }
        if error.code == "ssh_config_syntax":
            return messages[error.code] % {"line": error.row}
        if error.code in messages:
            return messages[error.code]
    return _error_message(error, _("Could not read the SSH configuration."))


def _notice_text(notice: Notice) -> str:
    messages = {
        "patterns": _("Wildcard or negated Host patterns are not imported."),
        "match": _("Match conditions are not evaluated."),
        "ignored": _("An option outside the import subset was ignored."),
        "include": _("An Include directive was skipped."),
        "proxy_command": _("ProxyCommand is unsupported, including when combined with ProxyJump."),
        "unsupported": _("An unsupported option may change how this host connects."),
        "conditional_values": _("A wildcard or Match block may change how this host connects."),
        "first_value": _("A repeated option differs. The first value is kept."),
        "invalid_value": _("An option has an unsupported value or quoting."),
        "invalid_endpoint": _("The address, username or port is invalid or missing."),
        "unsupported_auth": _("An authentication option cannot be represented."),
        "multiple_keys": _("Several IdentityFile values are set. Choose a key after import."),
        "unsupported_key": _("This IdentityFile path cannot be used. Choose a key after import."),
        "too_many_hops": _("ProxyJump has more than eight hops."),
        "invalid_jump": _("ProxyJump contains an invalid address, user or port."),
        "repeated_jump": _("ProxyJump repeats a gateway or points back to the destination."),
        "missing_gateway": _("ProxyJump refers to a gateway without an exact Host entry."),
        "unavailable_gateway": _("A ProxyJump gateway has unsupported or ambiguous settings."),
        "nested_jump": _("A gateway has its own ProxyJump. Nested routes and cycles are unsupported."),
    }
    message = messages[notice.code]
    if notice.detail:
        message += f" ({notice.detail})"
    if notice.alias:
        message = f"{notice.alias} · {message}"
    if notice.line:
        message = _("Line %(line)d — %(message)s") % {"line": notice.line, "message": message}
    return message


def _auth_text(server: Server, key_issue: KeyIssue | None = None) -> str:
    if server.auth_method is AuthMethod.PASSWORD:
        return _("Password")
    if server.auth_method is AuthMethod.SSH_AGENT:
        return _("SSH agent")
    if key_issue == "multiple_keys":
        return _("Several IdentityFile values are set. Choose a key after import.")
    if server.needs_key:
        return _("SSH key to configure after import")
    return _("SSH key: %(path)s") % {"path": server.key_path}


class _DetailRow(GObject.Object):
    def __init__(self, text: str, children: Callable[[], list["_DetailRow"]] | None = None, *,
                 key: str | None = None):
        super().__init__()
        self.text = text
        self.children = children
        self.key = key


def _detail_store(rows):
    model = Gio.ListStore(item_type=_DetailRow)
    model.splice(0, 0, rows)
    return model


def _detail_list(root):
    model = Gtk.TreeListModel.new(
        root, False, False, lambda row: _detail_store(row.children()) if row.children else None)
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item):
        label = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                          max_width_chars=95, selectable=True)
        item.set_child(Gtk.TreeExpander(child=label))

    def bind(_factory, item):
        expander = item.get_child()
        row = item.get_item()
        expander.set_list_row(row)
        expander.get_child().set_text(row.get_item().text)

    def unbind(_factory, item):
        item.get_child().set_list_row(None)

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    factory.connect("unbind", unbind)
    return Gtk.ListView(model=Gtk.NoSelection(model=model), factory=factory,
                        show_separators=True)


def _notice_groups(source: ConfigImport) -> list[_DetailRow]:
    with_alias = {(n.line, n.code) for n in source.notices if n.alias}
    notices = sorted({n for n in source.notices if n.alias or (n.line, n.code) not in with_alias},
                     key=lambda n: (not n.alias, n.line, n.alias, n.code, n.detail))
    page_size = 100
    if len(notices) <= page_size:
        return [_DetailRow(_notice_text(notice)) for notice in notices]
    return [
        _DetailRow(_("Notices %(first)d–%(last)d") % {
            "first": start + 1, "last": min(start + page_size, len(notices))},
            lambda start=start: [_DetailRow(_notice_text(n))
                                 for n in notices[start:start + page_size]])
        for start in range(0, len(notices), page_size)
    ]


def _gateway_row(gateway, owners, title, action, key_issue=None):
    text = _("%(action)s %(gateway)s · %(user)s · port %(port)d · dependent hosts: %(count)d") % {
        "action": title, "gateway": gateway.name, "user": gateway.username,
        "port": gateway.port, "count": len(owners)}

    def children():
        endpoint = _("Address: %(address)s") % {"address": gateway.host}
        return [_DetailRow(action), _DetailRow(endpoint), _DetailRow(_auth_text(gateway, key_issue)),
                *(_DetailRow(owner) for owner in owners)]

    return _DetailRow(text, children, key=gateway.id)


def _gateway_action(dep: GatewayDecision) -> str:
    if dep.can_add and dep.existing is not None:
        return _("Add a gateway or use the matching catalog gateway")
    if dep.existing is not None:
        return _("Use the matching catalog gateway")
    if dep.can_add:
        return _("Add this gateway")
    return _("The catalog entry differs. Choose copies or deselect the dependent hosts.")


def _plan_details(preview: ConfigPreview) -> list[_DetailRow]:
    rows = [_gateway_row(dep.gateway, dep.owners, _("Required gateway"), _gateway_action(dep),
                         dep.key_issue) for dep in preview.dependencies]
    rows.extend(_gateway_row(entry.gateway, entry.owners, _("Reused gateway"),
                             _("Using the existing gateway"))
                for entry in preview.reused)

    if preview.additions:
        def additions():
            result = []
            for item in preview.additions:
                server = item.server
                text = f"{server.name} · {_auth_text(server, item.key_issue)}"
                if item.hop_names:
                    text += " · " + _("ProxyJump: %(route)s") % {"route": " → ".join(item.hop_names)}
                result.append(_DetailRow(text))
            return result

        rows.append(_DetailRow(_("Hosts to add (%(count)d)") % {"count": len(preview.additions)},
                               additions, key="additions"))

    if preview.skipped_hosts:
        rows.append(_DetailRow(_("Hosts to skip (%(count)d)") % {"count": preview.skipped}, lambda: [
            _DetailRow(f"{alias} · " + _("Existing record — unchanged"))
            for alias in preview.skipped_hosts], key="skipped"))

    if preview.conflicts:
        def conflicts():
            messages = {
                "ambiguous_local": _("Several catalog entries use this alias."),
                "changed_address": _("The alias exists with a different address."),
                "changed_port": _("The alias exists with a different port."),
                "changed_user": _("The alias exists with a different username."),
                "changed_auth": _("The alias exists with different authentication or key settings."),
                "changed_route": _("The alias exists with a different route."),
                "deferred_match": _("The alias exists and still needs a local key."),
                "equivalent": _("An equivalent host already exists."),
                "other_alias": _("The same address and port are used by %(name)s."),
                "copy_name": _("New alias in the catalog: %(name)s."),
            }
            return [
                _DetailRow(f"{c.alias} · " + (messages[c.code] % {"name": c.other_name}
                                            if c.other_name else messages[c.code]))
                for c in preview.conflicts]

        rows.append(_DetailRow(_("Catalog matches (%(count)d)") % {
            "count": len({c.alias for c in preview.conflicts})}, conflicts, key="conflicts"))
    return rows


class _HostRow(GObject.Object):
    selected = GObject.Property(type=bool, default=False)

    def __init__(self, host: ConfigHost):
        super().__init__()
        self.host = host
        self.values = (host.server.name, host.server.host, host.server.username,
                       str(host.server.port), " → ".join(host.hop_names) or _("Direct"))
        self.search_text = " ".join(self.values).casefold()


_COLUMNS = (15, 18, 12, 5, 13)


def _columns(values, sizes, *, heading=False):
    row = Gtk.Box(spacing=10, margin_top=3, margin_bottom=3, margin_start=6, margin_end=6)
    if heading:
        control = Gtk.Box(width_request=24)
    else:
        control = Gtk.CheckButton(width_request=24)
    row.append(control)
    labels = []
    for value, width, group in zip(values, _COLUMNS, sizes):
        label = Gtk.Label(label=value, xalign=0)
        if heading:
            label.add_css_class("heading")
        else:
            label.set_width_chars(width)
            label.set_max_width_chars(width)
            label.set_ellipsize(Pango.EllipsizeMode.END)
        group.add_widget(label)
        row.append(label)
        labels.append(label)
    labels[-1].set_hexpand(True)
    return row, control, labels


def _host_list(model, sizes):
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item):
        row, item.check, item.labels = _columns(("",) * len(_COLUMNS), sizes)
        item.set_child(row)

    def bind(_factory, item):
        data = item.get_item()
        for label, value in zip(item.labels, data.values):
            label.set_text(value)
            label.set_tooltip_text(value)
        item.check.update_property([Gtk.AccessibleProperty.LABEL], [data.values[0]])
        item.binding = data.bind_property(
            "selected", item.check, "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        hint = (_("Route gateway with its own address, user and port")
                if data.host.generated else None)
        item.get_child().set_tooltip_text(hint)
        item.check.set_tooltip_text(hint)

    def unbind(_factory, item):
        item.binding.unbind()
        item.binding = None

    factory.connect("setup", setup)
    factory.connect("bind", bind)
    factory.connect("unbind", unbind)
    return Gtk.ListView(model=Gtk.NoSelection(model=model), factory=factory,
                        show_separators=True)


def show_config_selection(transfer: "CatalogTransfer", source: ConfigImport) -> None:
    dialog = transfer._dialog(_("Import from SSH config"))
    dialog.set_default_size(820, 540)
    body = _dialog_body(dialog)
    body.set_spacing(8)
    filename = Gtk.Label(label=_display(source.source.name), xalign=0,
                         ellipsize=Pango.EllipsizeMode.END)
    filename.add_css_class("title-3")
    body.append(filename)

    rows = {_item.server.id: _HostRow(_item) for _item in source.hosts}
    store = Gio.ListStore(item_type=_HostRow)
    store.splice(0, 0, list(rows.values()))
    search = Gtk.SearchEntry(placeholder_text=_("Search hosts"), hexpand=True)
    query = Gtk.CustomFilter.new(lambda row: search.get_text().casefold().strip() in row.search_text)
    search.connect("search-changed", lambda *_: query.changed(Gtk.FilterChange.DIFFERENT))
    filtered = Gtk.FilterListModel(model=store, filter=query)
    toolbar = Gtk.Box(spacing=8)
    toolbar.append(search)
    select = Gtk.Button(label=_("Select all"), sensitive=bool(rows))
    deselect = Gtk.Button(label=_("Deselect all"), sensitive=bool(rows))
    toolbar.append(select)
    toolbar.append(deselect)
    body.append(toolbar)

    host_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    sizes = [Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _column in _COLUMNS]
    header, _header_control, _header_labels = _columns(
        (_("Host alias"), _("Address"), _("Username"), _("Port"), _("ProxyJump")), sizes,
        heading=True)
    host_box.append(header)
    host_box.append(Gtk.Separator())
    scroll = Gtk.ScrolledWindow(vexpand=True, min_content_height=156,
                                hscrollbar_policy=Gtk.PolicyType.NEVER)
    scroll.set_child(_host_list(filtered, sizes))
    host_box.append(scroll)
    host_box.add_css_class("view")
    body.append(host_box)
    if not rows:
        body.append(_label(_("This file contains no SSH hosts that can be imported.")))

    folders = folder_display_paths((f.id, f.name, f.parent_id) for f in source.catalog.folders)
    folder = Gtk.DropDown.new_from_strings([_("— Root —"), *(_display(name) for _, name in folders)])
    folder.set_hexpand(True)
    policy = Gtk.DropDown.new_from_strings([_("Skip existing records"), _("Create copies")])
    options = Gtk.Box(spacing=8)
    options.append(_label(_("Destination folder")))
    options.append(folder)
    options.append(policy)
    body.append(options)

    use_keys = Gtk.CheckButton(label=_("Use SSH key paths from the file"),
                               visible=any(row.host.server.key_path for row in rows.values()))
    body.append(use_keys)
    summary = _label("")
    summary.set_max_width_chars(90)
    body.append(summary)
    requirement = _label("")
    requirement.set_max_width_chars(90)
    requirement.set_visible(False)
    body.append(requirement)
    actions = Gtk.Box(spacing=8, visible=False)
    add = Gtk.Button(label=_("Add required gateways"))
    reuse_button = Gtk.Button(label=_("Use compatible catalog gateways"))
    actions.append(add)
    actions.append(reuse_button)
    body.append(actions)

    details = Gtk.Expander(label=_("Details"))
    notice_rows = ([_DetailRow(_("Source file notices"), lambda: _notice_groups(source))]
                   if source.notices else [])
    detail_root = _detail_store(notice_rows)
    detail_scroll = Gtk.ScrolledWindow(min_content_height=160,
                                       hscrollbar_policy=Gtk.PolicyType.NEVER)
    detail_list = _detail_list(detail_root)
    detail_tree = detail_list.get_model().get_model()
    detail_scroll.set_child(detail_list)
    details.set_child(detail_scroll)
    body.append(details)
    dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
    accept = dialog.add_button(_("Import"), Gtk.ResponseType.ACCEPT)
    accept.add_css_class("suggested-action")
    accept.set_sensitive(False)

    selection = set()
    reuse = set()
    current: ConfigPreview | None = None
    queued = False
    bulk = False
    revision = 0
    expanded_details = set()

    def count_text():
        return _("Selected hosts: %(count)d") % {"count": len(selection)}

    def display_details(rows):
        old_count = detail_root.get_n_items() - len(notice_rows)
        for index in range(old_count):
            row = detail_tree.get_child_row(index)
            key = row.get_item().key
            if row.get_expanded():
                expanded_details.add(key)
            else:
                expanded_details.discard(key)
        detail_root.splice(0, old_count, rows)
        for index, row in enumerate(rows):
            if row.key in expanded_details:
                detail_tree.get_child_row(index).set_expanded(True)
        details.set_visible(bool(rows or notice_rows))

    def dependency_text(dep):
        values = {"host": _display(dep.owners[0], 48), "gateway": _display(dep.gateway.name, 48)}
        if not dep.can_add and dep.existing is None:
            return _("%(host)s requires %(gateway)s, but the catalog entry differs. Choose copies or deselect this host.") % values
        if dep.existing is not None:
            return _("%(host)s requires %(gateway)s. You can use the matching catalog gateway.") % values
        return _("%(host)s requires the jump server %(gateway)s.") % values

    def update(preview):
        display_details(_plan_details(preview))

        summary_text = count_text()
        if selection and not preview.dependencies:
            summary_text += "   ·   " + _("To add: %(add)d   ·   To skip: %(skip)d") % {
                "add": len(preview.changes.servers), "skip": preview.skipped}
        if preview.conflicts:
            summary_text += "   ·   " + _("Catalog matches: %(count)d") % {
                "count": len({c.alias for c in preview.conflicts})}
        summary.set_text(summary_text)

        message = ""
        if preview.dependencies:
            message = dependency_text(preview.dependencies[0])
            if len(preview.dependencies) > 1 or len(preview.dependencies[0].owners) > 1:
                message += " " + _("See Details for all required gateways.")
        elif preview.deferred:
            message = _("Hosts awaiting local key setup: %(count)d") % {"count": preview.deferred}
        elif selection and not preview.changes.servers:
            message = _("There are no changes to apply.")
        requirement.set_text(message)
        requirement.set_visible(bool(message))
        add.set_visible(any(dep.can_add for dep in preview.dependencies))
        reuse_button.set_visible(any(dep.existing is not None for dep in preview.dependencies))
        actions.set_visible(add.get_visible() or reuse_button.get_visible())
        accept.set_sensitive(bool(selection) and not preview.dependencies)

    def calculate():
        nonlocal queued
        queued = False
        if transfer.closed or transfer.dialog is not dialog:
            return GLib.SOURCE_REMOVE
        started = revision
        destination = folder.get_selected()
        settings = dict(
            folder_id=folders[destination - 1][0] if destination else None,
            policy="copy" if policy.get_selected() else "skip",
            use_keys=use_keys.get_active(), reuse=frozenset(reuse))
        selected = frozenset(selection)

        def done(preview, error):
            nonlocal current
            if transfer.cancel.is_set() or transfer.dialog is not dialog:
                transfer._finish(_("Catalog transfer cancelled."))
            elif revision != started:
                schedule()
            elif error is not None:
                requirement.set_text(_error_message(error, _("This import plan cannot be applied.")))
                requirement.set_visible(True)
            else:
                current = preview
                update(preview)

        transfer._work("ssh-config-plan", _("Updating import preview…"),
                       lambda _storage, cancel: plan_config_import(
                           source, selected, cancel=cancel, **settings), done, in_dialog=True)
        return GLib.SOURCE_REMOVE

    def schedule():
        nonlocal queued
        if not queued and not transfer.working and transfer.dialog is dialog:
            queued = True
            GLib.idle_add(calculate)

    def changed(*_args):
        nonlocal revision, current
        revision += 1
        current = None
        accept.set_sensitive(False)
        actions.set_visible(False)
        requirement.set_visible(False)
        summary.set_text(count_text())
        display_details([])
        schedule()

    def set_selection(ids, value):
        nonlocal bulk
        bulk = True
        try:
            for server_id in ids:
                rows[server_id].selected = value
        finally:
            bulk = False
        changed()

    def deselect_all(_button):
        reuse.clear()
        set_selection(rows, False)

    def add_gateways(_button):
        if current is not None:
            set_selection([d.gateway.id for d in current.dependencies if d.can_add], True)

    def selected(row, _prop):
        if row.selected:
            selection.add(row.host.server.id)
        else:
            selection.discard(row.host.server.id)
            reuse.discard(row.host.server.id)
        if not bulk:
            changed()

    def change_policy(*_args):
        reuse.clear()
        changed()

    def approve_reuse(_button):
        if current is not None:
            reuse.update(dep.gateway.id for dep in current.dependencies
                         if dep.existing is not None)
            changed()

    for row in rows.values():
        row.connect("notify::selected", selected)
    select.connect("clicked", lambda _: set_selection(rows, True))
    deselect.connect("clicked", deselect_all)
    add.connect("clicked", add_gateways)
    reuse_button.connect("clicked", approve_reuse)
    policy.connect("notify::selected", change_policy)
    folder.connect("notify::selected", change_policy)
    use_keys.connect("toggled", change_policy)

    def respond(response):
        if response == Gtk.ResponseType.ACCEPT and current is not None and accept.get_sensitive():
            transfer.apply_ssh_config(current)
        elif transfer.working:
            transfer.cancel.set()
        else:
            transfer._finish(_("Catalog transfer cancelled."))

    transfer._response(dialog, respond)
    changed()
    dialog.present()
