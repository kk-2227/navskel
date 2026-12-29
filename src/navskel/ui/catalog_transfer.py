import os
from pathlib import Path
from threading import Event

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk

from navskel.catalog_json import (
    FORMAT_VERSION, CatalogJsonError, ImportPreview, apply_import, check_cancelled,
    export_catalog, preview_import,
)
from navskel.catalog_json_files import inspect_destination, publish_export
from navskel.i18n import _, ngettext


def _section(name):
    return {
        "root": _("Document"), "folders": _("Folders"), "servers": _("Servers"),
        "tunnel_profiles": _("Tunnel profiles"), "rules": _("Forwarding rules"),
        "routes": _("Jump routes"),
    }.get(name, "")


def _error_message(error, fallback: str) -> str:
    if not isinstance(error, CatalogJsonError):
        return fallback
    messages = {
        "nul_character": _("The %(field)s field contains a null character."),
        "ambiguous_identifier": _("Choose Create copies to give the folders and servers separate identities."),
        "ambiguous_match": _("These records have no unique match for replacement."),
        "ambiguous_folder": _("Choose Create copies to keep these records in the intended folders."),
        "ambiguous_gateway": _("Choose Create copies to keep the intended gateways for these connections."),
        "ambiguous_server": _("Choose Create copies to keep these tunnel profiles with their intended servers."),
        "gateway_in_use": _("Replacement would change the gateways used by these existing connections."),
        "server_has_local_profiles": _("Replacement would change the connection used by these local tunnel profiles."),
        "replace_confirmation": _("Confirm replacement of the listed records."),
        "cancelled": _("Catalog transfer cancelled."),
        "version": _("Unsupported catalog JSON version."),
        "encoding": _("Use a UTF-8 catalog JSON file."),
        "malformed": _("The file contains malformed JSON."),
        "duplicate_key": _("A JSON object contains a duplicate field."),
        "duplicate_id": _("More than one record has the same identifier."),
        "fields": _("Required fields are missing or have the wrong type."),
        "invalid_value": _("A record contains an invalid value."),
        "size": _("The catalog JSON exceeds the 16 MiB limit."),
        "complexity": _("The catalog JSON has too many objects or levels of nesting."),
        "missing_reference": _("A catalog reference points to a missing record."),
        "folder_cycle": _("Folder hierarchy contains a cycle."),
        "folder_depth": _("The folder hierarchy is too deep for the catalog tree."),
        "route_missing_hop": _("A route refers to a missing jump server."),
        "route_cycle": _("The jump routes contain a cycle."),
        "route_nested": _("A jump server has its own jump route."),
        "route_self": _("A server is listed as a jump in its own route."),
        "route_duplicate_hop": _("A route repeats a jump server."),
        "route_too_many_hops": _("A route has more than eight jumps."),
        "profile_limit": _("A server has too many tunnel profiles."),
        "key_required": _("A server requires a valid local key path."),
        "external_decision": _("Choose how to handle profiles with non-loopback binds."),
        "stale_source": _("The source file changed. Open it again for a new preview."),
        "stale_database": _("The catalog changed. Open the file again for a new preview."),
        "backup": _("Could not create a catalog backup. Import stopped."),
        "source_type": _("Select a regular local JSON file."),
        "destination_type": _("Select a regular destination outside the live catalog database files."),
        "stale_destination": _("The destination changed. Select it again to export."),
        "overwrite_confirmation": _("Confirm replacement of the destination file."),
    }
    message = messages.get(error.code, fallback)
    if error.code == "nul_character":
        field = {
            "host": _("Host"), "username": _("Username"), "key_path": _("Key"),
            "initial_sftp_path": _("Initial SFTP path"), "target_host": _("Target host"),
            "bind_address": _("Bind address"),
        }.get(error.field_name, _("Value"))
        message = message % {"field": field}
    if error.records:
        message += "\n" + ", ".join(_display(name) for name in error.records[:8])
    if error.row and error.section:
        return _("%(section)s, record %(row)d: %(error)s") % {
            "section": _section(error.section), "row": error.row, "error": message}
    return message


def _display(value: str, limit: int = 100) -> str:
    return value[:limit].replace("\n", " ").replace("\r", " ").replace("\x00", "")


class CatalogTransfer:
    def __init__(self, layout, run_task, reload_catalog):
        self.layout = layout
        self.run_task = run_task
        self.reload_catalog = reload_catalog
        self.dialog = None
        self.chooser = None
        self.cancel = None
        self.closed = False
        self.working = False
        self.button_label = layout.btn_import.get_label()
        self.button_tooltip = layout.btn_import.get_tooltip_text()
        self.menu = Gtk.Popover()
        items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.menu.set_child(items)
        self.import_item = Gtk.Button(label=_("Import from JSON…"), has_frame=False)
        self.ssh_import_item = Gtk.Button(label=_("Import from SSH config…"), has_frame=False)
        self.export_item = Gtk.Button(label=_("Export to JSON…"), has_frame=False)
        self.cancel_item = Gtk.Button(label=_("Cancel transfer"), has_frame=False, visible=False)
        for item, callback in ((self.import_item, lambda: self.open(False)),
                               (self.ssh_import_item, self.open_ssh_config),
                               (self.export_item, lambda: self.open(True)),
                               (self.cancel_item, self._cancel_work)):
            items.append(item)
            item.connect("clicked", lambda _button, action=callback: action())
        layout.btn_import.set_popover(self.menu)
        layout.btn_import.set_sensitive(True)

    def close(self):
        self.closed = True
        if self.cancel is not None:
            self.cancel.set()
        if self.chooser is not None:
            self.chooser.cancel()
            self.chooser = None
        if self.dialog is not None:
            dialog, self.dialog = self.dialog, None
            dialog.destroy()

    def _finish(self, message: str):
        if self.closed:
            return
        self.cancel = None
        self.layout.btn_import.set_label(self.button_label)
        self.layout.btn_import.set_tooltip_text(self.button_tooltip)
        self.layout.btn_import.set_sensitive(True)
        self.layout.btn_import.grab_focus()
        self.layout.status_label.set_text(message)

    def _dialog(self, title: str):
        dialog = Gtk.Dialog(title=title, transient_for=self.layout.window, modal=True,
                            destroy_with_parent=True)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        self.dialog = dialog
        return dialog

    def _response(self, dialog, callback):
        def respond(_dialog, response):
            if self.dialog is not dialog or self.closed:
                return
            self.dialog = None
            dialog.set_visible(False)
            try:
                callback(response)
            finally:
                dialog.destroy()
        dialog.connect("response", respond)

    def _cancel_work(self):
        self.menu.popdown()
        if self.working and self.cancel is not None:
            self.cancel.set()
            self.layout.btn_import.set_sensitive(False)
            self.layout.status_label.set_text(_("Cancelling catalog transfer…"))

    def open(self, export: bool):
        self.menu.popdown()
        if self.closed or self.cancel is not None:
            return
        self.cancel = Event()
        self.layout.btn_import.set_sensitive(False)
        if not export:
            self._choose(False, False)
            return
        dialog = self._dialog(_("Export catalog"))
        body = _dialog_body(dialog)
        include_keys = Gtk.CheckButton(label=_("Include SSH key file paths"))
        body.append(include_keys)
        body.append(_label(_("Only file paths are included. Private keys stay on this computer.")))
        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Choose destination…"), Gtk.ResponseType.ACCEPT)

        def selected(response):
            if response == Gtk.ResponseType.ACCEPT:
                self._choose(True, include_keys.get_active())
            else:
                self._finish(_("Catalog transfer cancelled."))

        self._response(dialog, selected)
        dialog.present()

    def open_ssh_config(self):
        self.menu.popdown()
        if self.closed or self.cancel is not None:
            return
        self.cancel = Event()
        self.layout.btn_import.set_sensitive(False)
        home = os.environ.get("HOME", "")
        if not home.startswith("/"):
            self._choose(False, False, ssh_config=True)
            return
        dialog = self._dialog(_("Import from SSH config"))
        _dialog_body(dialog).append(_label(_("Use your SSH configuration or choose a different file.")))
        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("Choose file…"), Gtk.ResponseType.APPLY)
        dialog.add_button(_("Open ~/.ssh/config"), Gtk.ResponseType.ACCEPT).add_css_class(
            "suggested-action")

        def selected(response):
            if response == Gtk.ResponseType.ACCEPT:
                self._preview_ssh_config(Path(home) / ".ssh" / "config")
            elif response == Gtk.ResponseType.APPLY:
                self._choose(False, False, ssh_config=True)
            else:
                self._finish(_("Catalog transfer cancelled."))

        self._response(dialog, selected)
        dialog.present()

    def _choose(self, export: bool, include_keys: bool, *, ssh_config: bool = False):
        title = (_("Import from SSH config") if ssh_config else
                 _("Export catalog") if export else _("Import catalog"))
        chooser = Gtk.FileDialog(title=title, modal=True)
        cancellable = Gio.Cancellable()
        self.chooser = cancellable

        def selected(source, result):
            if self.closed or self.chooser is not cancellable:
                return
            self.chooser = None
            try:
                file = source.save_finish(result) if export else source.open_finish(result)
            except GLib.Error as error:
                if error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED) \
                        or error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED):
                    self._finish(_("Catalog transfer cancelled."))
                else:
                    self._finish(_("Could not open the file chooser."))
                return
            path = file.get_path()
            if path is None:
                self._finish(_("Select a local filesystem path."))
            elif export:
                self._inspect_export(Path(path), include_keys)
            elif ssh_config:
                self._preview_ssh_config(Path(path))
            else:
                self._preview_import(Path(path))

        if export:
            chooser.set_initial_name("connections.json")
            chooser.save(self.layout.window, cancellable, selected)
        else:
            chooser.open(self.layout.window, cancellable, selected)

    def _work(self, name, status, worker, done, *, in_dialog=False):
        cancel = self.cancel
        self.working = True
        self.layout.btn_import.set_label(_("Cancel transfer"))
        self.layout.btn_import.set_tooltip_text(_("Cancel catalog transfer"))
        self.import_item.set_visible(False)
        self.ssh_import_item.set_visible(False)
        self.export_item.set_visible(False)
        self.cancel_item.set_visible(True)
        self.layout.btn_import.set_sensitive(not in_dialog)
        self.layout.status_label.set_text(status)

        def completed(result, error):
            if not self.closed and self.cancel is cancel:
                self.working = False
                self.layout.btn_import.set_sensitive(False)
                self.import_item.set_visible(True)
                self.ssh_import_item.set_visible(True)
                self.export_item.set_visible(True)
                self.cancel_item.set_visible(False)
                self.layout.btn_import.set_label(self.button_label)
                self.layout.btn_import.set_tooltip_text(self.button_tooltip)
                done(result, error)

        self.run_task(name, lambda storage: worker(storage, cancel), completed)

    def _inspect_export(self, path: Path, include_keys: bool):
        def worker(storage, cancel):
            check_cancelled(cancel)
            destination = inspect_destination(path, storage.path)
            check_cancelled(cancel)
            return destination

        def done(destination, error):
            if self.cancel.is_set():
                self._finish(_("Catalog transfer cancelled."))
            elif error is not None:
                self._finish(_error_message(error, _("Could not check the export destination.")))
            elif destination.needs_confirmation:
                dialog = self._dialog(_("Replace export file?"))
                dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
                dialog.add_button(_("Replace"), Gtk.ResponseType.ACCEPT)
                target = Gtk.Label(label=str(path), wrap=True, selectable=True,
                                   max_width_chars=60, margin_top=12, margin_bottom=12,
                                   margin_start=16, margin_end=16)
                dialog.get_content_area().append(target)

                def respond(response):
                    if response == Gtk.ResponseType.ACCEPT:
                        self._export(destination, include_keys, confirmed=True)
                    else:
                        self._finish(_("Catalog transfer cancelled."))

                self._response(dialog, respond)
                dialog.present()
            else:
                self._export(destination, include_keys)

        self._work("json-export-destination", _("Checking export destination…"),
                   worker, done)

    def _export(self, destination, include_keys: bool, *, confirmed: bool = False):
        def worker(storage, cancel):
            data = export_catalog(storage, include_key_paths=include_keys)
            return publish_export(destination, storage.path, data,
                                  replace_confirmed=confirmed, cancel=cancel)

        def done(durable, error):
            if error is not None:
                self._finish(_error_message(error, _("Could not export the catalog.")))
            elif durable:
                self._finish(_("Catalog exported."))
            else:
                self._finish(_("Catalog exported. Could not confirm directory synchronization."))

        self._work("json-export", _("Exporting catalog…"), worker, done)

    def _preview_import(self, path: Path):
        def done(preview, error):
            if self.cancel.is_set():
                self._finish(_("Catalog transfer cancelled."))
            elif error is not None:
                message = _error_message(error, _("Could not read the catalog JSON."))
                dialog = self._dialog(_("Import cannot continue"))
                dialog.add_button(_("Close"), Gtk.ResponseType.CLOSE)
                dialog.get_content_area().append(Gtk.Label(
                    label=message, wrap=True, max_width_chars=56, margin_top=12,
                    margin_bottom=12, margin_start=16, margin_end=16))
                self._response(dialog, lambda _response: self._finish(message))
                dialog.present()
            else:
                self._show_preview(preview)

        self._work("json-import-preview", _("Preparing catalog preview…"),
                   lambda storage, cancel: preview_import(storage, path, cancel), done)

    def _preview_ssh_config(self, path: Path):
        from navskel.ssh_config_import import read_config_import
        from navskel.ui.ssh_config_import import show_config_selection, source_error

        def done(source, error):
            if self.cancel.is_set():
                self._finish(_("Catalog transfer cancelled."))
            elif error is not None:
                message = source_error(error)
                dialog = self._dialog(_("Import cannot continue"))
                _dialog_body(dialog).append(_label(message))
                dialog.add_button(_("Close"), Gtk.ResponseType.CLOSE)
                dialog.add_button(_("Choose file…"), Gtk.ResponseType.ACCEPT)

                def respond(response):
                    if response == Gtk.ResponseType.ACCEPT:
                        self._choose(False, False, ssh_config=True)
                    else:
                        self._finish(message)

                self._response(dialog, respond)
                dialog.present()
            else:
                show_config_selection(self, source)

        self._work("ssh-config-read", _("Preparing SSH host preview…"),
                   lambda storage, cancel: read_config_import(storage, path, cancel), done)

    def apply_ssh_config(self, preview):
        from navskel.ssh_config_import import apply_config_import

        self._apply_plan("ssh-config-apply",
                         lambda storage, cancel: apply_config_import(storage, preview, cancel=cancel))

    def _show_preview(self, preview: ImportPreview):
        dialog = self._dialog(_("Import catalog"))
        dialog.set_default_size(590, -1)
        body = _dialog_body(dialog)
        filename = _label(preview.source.name)
        filename.add_css_class("title-3")
        body.append(filename)
        summary = Gtk.Grid(column_spacing=16, row_spacing=6)
        body.append(summary)
        for column, title in enumerate(("", _("Found"), _("Conflicts"), _("Add"), _("Skip"), _("Update"))):
            header = _label(title)
            header.add_css_class("heading")
            summary.attach(header, column, 0, 1, 1)
        cells = {}
        for row, name in enumerate(("folders", "servers", "routes", "tunnel_profiles"), 1):
            title = {"routes": _("Routes"), "tunnel_profiles": _("Tunnels")}.get(name, _section(name))
            summary.attach(_label(title), 0, row, 1, 1)
            cells[name] = [Gtk.Label(xalign=1) for _ in range(5)]
            for column, label in enumerate(cells[name], 1):
                summary.attach(label, column, row, 1, 1)
        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        body.append(controls)
        choices = ("skip", "copy", "replace")
        policy = Gtk.DropDown.new_from_strings([
            _("Skip existing records"), _("Create copies"), _("Replace existing records")])
        if preview.conflicts:
            controls.append(_label(_("When records already exist")))
            controls.append(policy)
            names = tuple(dict.fromkeys(c.source_name for c in preview.conflicts if c.source_name))
            if names:
                examples = ", ".join(_display(name, 37) for name in names[:3])
                controls.append(_label(_("Conflicting records: %(names)s") % {"names": examples}))
        external = Gtk.DropDown.new_from_strings([
            _("Choose how to handle these profiles"),
            _("Keep profiles with external bind approval off"),
            _("Skip these profiles")])
        bind_label = _label(_("Profiles with non-loopback binds"))
        controls.append(bind_label)
        controls.append(external)
        keys_heading = _label(_("SSH keys"))
        keys_heading.add_css_class("heading")
        keys_note = _label("")
        use_paths = Gtk.CheckButton(label=_("Use SSH key paths from the file"))
        key_button = Gtk.Button(label=_("Configure keys…"), halign=Gtk.Align.START)
        for item in (keys_heading, keys_note, use_paths, key_button):
            controls.append(item)
        warning = _label("")
        body.append(warning)
        details = Gtk.Expander(label=_("Details"))
        details_view = _scrolled_text("")
        details.set_child(details_view)
        body.append(details)

        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        accept = dialog.add_button(_("Import"), Gtk.ResponseType.ACCEPT)
        accept.add_css_class("suggested-action")
        local_paths = {}
        current = preview

        def update():
            for count in current.counts:
                for label, value in zip(cells[count.section],
                                        (count.found, count.conflicts, count.added, count.skipped, count.updated)):
                    label.set_text(str(value) if current.blocked is None or label in cells[count.section][:2]
                                   else "—")
            has_external = bool(current.external_profiles)
            bind_label.set_visible(has_external)
            external.set_visible(has_external)
            for item in (keys_heading, keys_note, key_button):
                item.set_visible(bool(current.key_paths))
            use_paths.set_visible(any(key.supplied_path is not None for key in current.key_paths))
            if current.missing_keys:
                count = current.missing_keys
                keys_note.set_text(ngettext(
                    "%(count)d server needs a local SSH key. You can configure it after import.",
                    "%(count)d servers need a local SSH key. You can configure them after import.",
                    count) % {"count": count})
            else:
                keys_note.set_text(_("SSH key paths are ready for this import."))
            can_import = current.blocked is None and (not has_external or current.external_policy is not None)
            accept.set_sensitive(can_import and not self.working)
            if current.blocked:
                message = _error_message(current.blocked, _("This import plan cannot be applied."))
            elif not any(count.added or count.updated for count in current.counts):
                message = _("There are no changes to apply.")
            else:
                message = ""
            warning.set_text(message)
            warning.set_visible(bool(message))
            details_view.get_child().get_buffer().set_text(_preview_text(current))

        def replan(*_args):
            if self.dialog is not dialog or self.working:
                return
            controls.set_sensitive(False)
            accept.set_sensitive(False)
            settings = dict(policy=choices[policy.get_selected()], accept_key_paths=use_paths.get_active(),
                            local_key_paths=local_paths.copy(), previous=current,
                            external_policy={1: "keep_disabled", 2: "skip"}.get(external.get_selected()))

            def worker(storage, cancel):
                return preview_import(storage, preview.source, cancel, **settings)

            def done(result, error):
                nonlocal current
                if self.cancel.is_set() or self.dialog is not dialog:
                    self._finish(_("Catalog transfer cancelled."))
                elif error is not None:
                    self.dialog = None
                    dialog.destroy()
                    self._finish(_error_message(error, _("Could not read the catalog JSON.")))
                else:
                    current = result
                    controls.set_sensitive(True)
                    update()

            self._work("json-import-replan", _("Updating import preview…"), worker, done, in_dialog=True)

        def configure(_button):
            self._configure_keys(dialog, current.key_paths, local_paths, replan)

        policy.connect("notify::selected", replan)
        external.connect("notify::selected", replan)
        use_paths.connect("toggled", replan)
        key_button.connect("clicked", configure)

        def respond(response):
            if response == Gtk.ResponseType.ACCEPT and accept.get_sensitive():
                if current.replacements:
                    self._confirm_replacement(current)
                else:
                    self._apply(current)
            elif self.working:
                self.cancel.set()
            else:
                self._finish(_("Catalog transfer cancelled."))

        self._response(dialog, respond)
        update()
        dialog.present()

    def _configure_keys(self, parent, keys, overrides, finished):
        dialog = Gtk.Dialog(title=_("Configure keys…"), transient_for=parent, modal=True,
                            destroy_with_parent=True)
        dialog.set_default_size(465, -1)
        body = _dialog_body(dialog)
        select = Gtk.DropDown.new_from_strings([_display(key.label) for key in keys])
        select.set_enable_search(True)
        body.append(_label(_("Server")))
        body.append(select)
        offered = _label("")
        chosen = _label("")
        body.append(offered)
        body.append(chosen)
        choose = Gtk.Button(label=_("Select key file"), halign=Gtk.Align.START)
        body.append(choose)
        dialog.add_button(_("Close"), Gtk.ResponseType.CLOSE)

        def update(*_args):
            key = keys[select.get_selected()]
            offered.set_text(_("Path in file: %(path)s") % {"path": _display(key.supplied_path, 200)}
                             if key.supplied_path else "")
            offered.set_visible(bool(key.supplied_path))
            path = overrides.get(key.server_id)
            chosen.set_text(_("Selected key: %(path)s") % {"path": _display(path, 200)}
                            if path else _("No key selected here."))

        def choose_file(_button):
            chooser = Gtk.FileDialog(title=_("Select key file"), modal=True)
            cancel = Gio.Cancellable()
            self.chooser = cancel
            server_id = keys[select.get_selected()].server_id

            def selected(file_dialog, result):
                if self.chooser is not cancel or self.closed:
                    return
                self.chooser = None
                try:
                    path = file_dialog.open_finish(result).get_path()
                except GLib.Error:
                    return
                if path is not None:
                    overrides[server_id] = path
                    update()

            chooser.open(dialog, cancel, selected)

        def close_keys(*_args):
            if self.chooser is not None:
                self.chooser.cancel()
                self.chooser = None
            dialog.destroy()
            finished()

        select.connect("notify::selected", update)
        choose.connect("clicked", choose_file)
        dialog.connect("response", close_keys)
        update()
        dialog.present()

    def _confirm_replacement(self, preview):
        dialog = self._dialog(_("Replace existing records?"))
        body = _dialog_body(dialog)
        if preview.removed_route_names:
            heading = _label(_("ProxyJump routes will be removed"))
            heading.add_css_class("heading")
            body.append(heading)
            body.append(_scrolled_text("\n\n".join(
                _("%(server)s: the existing ProxyJump route will be removed. "
                  "Future connections will be direct.") % {"server": _display(name, len(name))}
                for name in preview.removed_route_names)))
        body.append(_label(_("These existing records will be updated. Other records will stay as they are.")))
        body.append(_scrolled_text("\n".join(
            f"{_section(section)} · {_display(name)}" for section, name in preview.replacements)))
        body.append(_label(_("Records to replace: %(count)d") % {"count": len(preview.replacements)}))
        dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
        button = dialog.add_button(_("Replace"), Gtk.ResponseType.ACCEPT)
        button.add_css_class("destructive-action")

        def confirm(response):
            if response == Gtk.ResponseType.ACCEPT:
                self._apply(preview, replace_confirmed=True)
            else:
                self._finish(_("Catalog transfer cancelled."))

        self._response(dialog, confirm)
        dialog.present()

    def _apply(self, preview, *, replace_confirmed=False):
        def worker(storage, cancel):
            return apply_import(storage, preview, replace_confirmed=replace_confirmed, cancel=cancel)

        self._apply_plan("json-import-apply", worker)

    def _apply_plan(self, operation, worker):
        def done(backup, error):
            if isinstance(error, CatalogJsonError) and error.code == "cancelled":
                self._finish(_("Catalog transfer cancelled."))
            elif error is not None:
                self._finish(_error_message(error, _("Could not apply the catalog import.")))
            elif backup is None:
                self._finish(_("There are no changes to apply."))
            else:
                self._finish(_("Catalog imported. Backup: %(file)s") % {"file": backup.name})
                self.reload_catalog()

        self._work(operation, _("Importing catalog…"), worker, done)


def _label(text):
    return Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=57)


def _dialog_body(dialog):
    body = dialog.get_content_area()
    body.set_spacing(12)
    for side in ("top", "bottom", "start", "end"):
        getattr(body, f"set_margin_{side}")(16)
    return body


def _scrolled_text(text):
    view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
    view.get_buffer().set_text(text)
    scroll = Gtk.ScrolledWindow(min_content_height=120, vexpand=True)
    scroll.set_child(view)
    return scroll


def _preview_text(preview: ImportPreview) -> str:
    lines = [_("JSON version %(version)d") % {"version": FORMAT_VERSION}]
    for conflict in preview.conflicts[:100]:
        line = f"{_section(conflict.section)} · {_display(conflict.source_name)} [{_display(conflict.source_id)}]"
        if conflict.source_id != conflict.destination_id or conflict.source_name != conflict.destination_name:
            line += f" → {_display(conflict.destination_name)} [{_display(conflict.destination_id)}]"
        lines.append(line)
    if len(preview.conflicts) > 100:
        lines.append(_("Additional conflicts: %(count)d") % {"count": len(preview.conflicts) - 100})
    if preview.blocked is not None:
        lines.extend(_display(name) for name in preview.blocked.records)
    if preview.unknown_fields:
        lines.append(_("Unknown fields will be ignored."))
        names = dict(preview.unknown_names)
        for section, count in preview.unknown_fields:
            examples = ", ".join(names.get(section, ()))
            line = f"{_section(section)}: {count}"
            lines.append(f"{line} ({examples})" if examples else line)
    lines.extend(_display(name) for name in preview.external_profiles[:100])
    if preview.record_examples:
        lines.append(_("Records in the plan (up to 24 shown)"))
        lines.extend(f"{_section(section)} · {_display(name)}"
                     for section, name in preview.record_examples)
    return "\n".join(lines)
