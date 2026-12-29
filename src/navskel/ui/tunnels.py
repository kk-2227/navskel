from dataclasses import replace
import os
import termios

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")
from gi.repository import GLib, Gtk, Vte

from navskel.i18n import _
from navskel.models import AddressFamily, TunnelKind, TunnelProfile, TunnelRule
from navskel.ssh_tunnel import (
    CODE_AUTH_PREFLIGHT, CODE_RULE_FORWARD_FAILED, CODE_RULE_LISTENER_UNVERIFIED,
    CODE_STARTUP_TIMEOUT, TunnelPhase, WITHDRAWAL_UNVERIFIED,
    validate_tunnel_profile,
)
from navskel.storage import Storage
from navskel.tunnel_lifecycle import TunnelLifecycle
from navskel.ui.catalog_menu import confirm_delete
from navskel.ui.error_messages import validation_error_message


def _exposed(rules):
    return frozenset(rule for rule in rules
                     if rule.kind is TunnelKind.REMOTE or not rule.is_loopback)


def _kind_name(kind):
    return {
        TunnelKind.LOCAL: _("Local forwarding"),
        TunnelKind.REMOTE: _("Remote forwarding"),
        TunnelKind.DYNAMIC: _("Dynamic SOCKS"),
    }[kind]


def _endpoint(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _rule_label(rule):
    bind = _endpoint(rule.bind_address, rule.bind_port)
    path = (bind if rule.target_host is None else
            f"{bind} → {_endpoint(rule.target_host, rule.target_port)}")
    return f"{_kind_name(rule.kind)}   {path}"


def _rule_state(status, rule):
    if status.error and status.error.rule_id == rule.id:
        if status.phase is TunnelPhase.FAILED:
            return _("Failed")
    result = next((item for item in status.rules if item.rule_id == rule.id), None)
    if status.phase is TunnelPhase.ACTIVE and result and result.installed:
        if result.listener_verified and result.bind_address_guaranteed:
            return _("Installed · local listener verified")
        return _("Installed · SSH acknowledged, actual bind unverified")
    return {
        TunnelPhase.STARTING: _("Starting…"),
        TunnelPhase.STOPPING: _("Stopping…"),
        TunnelPhase.LOST: _("Connection lost"),
    }.get(status.phase, _("Stopped"))


def _label(text=""):
    return Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)


def _button(parent, label, clicked):
    button = Gtk.Button(label=label)
    button.connect("clicked", lambda _button: clicked())
    parent.append(button)
    return button


def _field(parent, label, widget):
    caption = Gtk.Label(label=label, xalign=0)
    caption.set_mnemonic_widget(widget)
    parent.append(caption)
    parent.append(widget)
    return widget


def _dialog(parent, title):
    dialog = Gtk.Dialog(title=title, transient_for=parent, modal=True,
                        destroy_with_parent=True, default_width=460)
    dialog.add_button(_("Cancel"), Gtk.ResponseType.CANCEL)
    dialog.add_button(_("Save"), Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)
    content = dialog.get_content_area()
    content.set_spacing(8)
    for side in ("top", "bottom", "start", "end"):
        getattr(content, f"set_margin_{side}")(12)
    return dialog, content


def _clear(box):
    while box.get_first_child() is not None:
        box.remove(box.get_first_child())


def _edit_rule(parent, rule, saved):
    dialog, body = _dialog(parent, _("Tunnel rule"))
    kinds = tuple(TunnelKind)
    families = tuple(AddressFamily)
    kind = _field(body, _("Forwarding type"),
                  Gtk.DropDown.new_from_strings([_kind_name(value) for value in kinds]))
    family = _field(body, _("Address family"),
                    Gtk.DropDown.new_from_strings([value.value for value in families]))
    bind = _field(body, _("Requested bind IP"), Gtk.Entry(
        placeholder_text=_("Empty uses loopback")))
    port = _field(body, _("Listen port"), Gtk.SpinButton.new_with_range(1, 65535, 1))
    target_fields = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    target = _field(target_fields, _("Target host"), Gtk.Entry())
    target_port = _field(target_fields, _("Target port"),
                         Gtk.SpinButton.new_with_range(1, 65535, 1))
    body.append(target_fields)
    error = _label()
    body.append(error)
    kind.connect("notify::selected", lambda *_args:
                 target_fields.set_visible(kinds[kind.get_selected()] is not TunnelKind.DYNAMIC))
    target_fields.set_visible(kinds[kind.get_selected()] is not TunnelKind.DYNAMIC)
    if rule:
        kind.set_selected(kinds.index(rule.kind))
        family.set_selected(families.index(rule.family))
        bind.set_text(rule.bind_address)
        port.set_value(rule.bind_port)
        target.set_text(rule.target_host or "")
        if rule.target_port is not None:
            target_port.set_value(rule.target_port)

    def respond(_dialog, response):
        if response == Gtk.ResponseType.OK:
            selected_kind = kinds[kind.get_selected()]
            dynamic = selected_kind is TunnelKind.DYNAMIC
            try:
                new_rule = TunnelRule(
                    kind=selected_kind, family=families[family.get_selected()],
                    bind_address=bind.get_text().strip() or None,
                    bind_port=port.get_value_as_int(),
                    target_host=None if dynamic else target.get_text(),
                    target_port=None if dynamic else target_port.get_value_as_int(),
                    **({"id": rule.id} if rule else {}))
            except ValueError as exc:
                error.set_text(validation_error_message(exc))
                return
            saved(new_rule)
        dialog.destroy()

    dialog.connect("response", respond)
    dialog.present()


def _edit_profile(parent, server_id, profile, saved):
    dialog, body = _dialog(parent, _("Tunnel profile"))
    name = _field(body, _("Profile name"), Gtk.Entry(text=profile.name if profile else ""))
    autostart = Gtk.CheckButton(label=_("Start this profile automatically on this device"),
                                active=bool(profile and profile.autostart))
    body.append(autostart)
    rules = list(profile.rules if profile else ())
    rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    scroll = Gtk.ScrolledWindow(min_content_height=120, propagate_natural_height=True,
                                max_content_height=260)
    scroll.set_child(rows)
    body.append(scroll)
    warning = Gtk.CheckButton(label=_("I approve the exposure of these rules"))
    body.append(_label(_(
        "Remote forwarding can expose a listener beyond loopback. "
        "The server controls the actual bind through GatewayPorts, PermitListen "
        "and AllowTcpForwarding."
    )))
    body.append(warning)
    warning.set_active(bool(profile and profile.external_bind_approved))

    def refresh():
        _clear(rows)
        warning.set_sensitive(bool(_exposed(rules)))
        for index, rule in enumerate(rules):
            row = Gtk.Box(spacing=6)
            description = _label(_rule_label(rule))
            description.set_hexpand(True)
            row.append(description)
            _button(row, _("Edit"), lambda i=index: edit(i))
            _button(row, _("Delete"), lambda i=index: remove(i))
            rows.append(row)

    def change(update):
        previous = _exposed(rules)
        update()
        if previous != _exposed(rules):
            warning.set_active(False)
        refresh()

    def remove(index):
        confirm_delete(dialog, _("Delete this rule from the profile?"),
                       lambda accepted: change(lambda: rules.pop(index)) if accepted else None)

    def edit(index=None):
        def apply(rule):
            if index is None:
                change(lambda: rules.append(rule))
            else:
                change(lambda: rules.__setitem__(index, rule))
        _edit_rule(dialog, rules[index] if index is not None else None, apply)

    _button(body, _("Add rule"), edit)
    error = _label()
    body.append(error)
    refresh()

    def respond(_dialog, response):
        if response == Gtk.ResponseType.OK:
            if _exposed(rules) and not warning.get_active():
                error.set_text(_("Approve the exposure of these rules before saving."))
                return
            try:
                values = dict(name=name.get_text(), rules=tuple(rules),
                              autostart=autostart.get_active(),
                              external_bind_approved=bool(_exposed(rules) and warning.get_active()))
                updated = (replace(profile, **values) if profile else
                           TunnelProfile(server_id=server_id, **values))
                validate_tunnel_profile(updated)
            except ValueError as exc:
                error.set_text(validation_error_message(exc))
                return
            saved(updated)
        dialog.destroy()

    dialog.connect("response", respond)
    dialog.present()


class TunnelWindow:
    def __init__(self, app, layout, path, database_task):
        self.parent = layout.window
        self.database_task = database_task
        self.app = app
        self.layout = layout
        self.lifecycle = TunnelLifecycle(path, GLib.idle_add, self.refresh)
        self.window = Gtk.Window(application=app, transient_for=self.parent,
                                 title=_("SSH tunnels"), hide_on_close=True,
                                 default_width=720, default_height=460)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{side}")(12)
        self.window.set_child(body)
        self.servers = _field(body, _("Connection"), Gtk.ComboBoxText())
        self.profiles = _field(body, _("Tunnel profile"), Gtk.ComboBoxText())
        self.data = {}
        self.busy = False
        self._profile_request = None
        self._profiles_in_flight = False
        self.input_windows = {}
        self.notice = _label()
        self.status = _label()
        body.append(self.notice)
        body.append(self.status)
        self.rules = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scroll = Gtk.ScrolledWindow(vexpand=True)
        scroll.set_child(self.rules)
        body.append(scroll)
        body.append(_label(_("An installed forwarding rule does not verify target reachability.")))
        actions = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE)
        body.append(actions)
        self.add = _button(actions, _("New profile"), lambda: self.edit(None))
        self.edit_button = _button(actions, _("Edit"), self.edit_selected)
        self.delete = _button(actions, _("Delete"), self.delete_selected)
        self.start = _button(actions, _("Start"), self.start_selected)
        self.stop = _button(actions, _("Stop"), self.stop_selected)
        self.restart = _button(actions, _("Restart"), lambda: self.stop_selected(restart=True))
        self.configure_key = _button(actions, _("Configure SSH key…"), self.configure_missing_key)
        self.configure_key.set_visible(False)
        self.retry = _button(actions, _("Retry recovery"), self.lifecycle.initialize)
        self.toolbar = Gtk.Button(label=_("SSH tunnels"))
        self.toolbar.set_name("toolbar-tunnels")
        self.toolbar.connect("clicked", lambda _button: self.open())
        layout.btn_settings.get_parent().insert_child_after(self.toolbar, layout.btn_settings.get_prev_sibling())
        self.servers.connect("changed", lambda _combo: self.load_profiles())
        self.profiles.connect("changed", lambda _combo: self.refresh())
        self.lifecycle.initialize(autostart=True)

    @property
    def selected(self):
        profile = self.data.get(self.profiles.get_active_id())
        if profile and profile.server_id == self.servers.get_active_id():
            return profile
        return None

    def open(self):
        self.window.present()
        previous = self.servers.get_active_id()

        def apply(servers, error):
            if error is not None:
                self.notice.set_text(_("Could not load tunnel profiles."))
                return
            self.servers.remove_all()
            for server_id, name in servers:
                self.servers.append(server_id, name)
            if previous is None or not self.servers.set_active_id(previous):
                self.servers.set_active(0)

        self.database_task("tunnel-servers", lambda db: tuple(
            (server.id, server.name) for server in db.list_servers()), apply)

    def load_profiles(self, preferred=None):
        server_id = self.servers.get_active_id()
        self._profile_request = (server_id, preferred) if server_id else None
        self.data = {}
        self.profiles.remove_all()
        self.refresh()
        self._fetch_profiles()

    def _fetch_profiles(self):
        request = self._profile_request
        if request is None or self._profiles_in_flight or self.lifecycle.closing:
            return
        server_id, preferred = request

        def apply(profiles, error):
            self._profiles_in_flight = False
            if request is not self._profile_request:
                self._fetch_profiles()
                return
            self._profile_request = None
            if error is not None:
                self.refresh()
                self.notice.set_text(_("Could not load tunnel profiles."))
            else:
                self.data = {profile.id: profile for profile in profiles}
                for profile in profiles:
                    self.profiles.append(profile.id, profile.name)
                if preferred is None or not self.profiles.set_active_id(preferred):
                    self.profiles.set_active(0)
                self.refresh()

        self._profiles_in_flight = True
        self.database_task("tunnel-profiles", lambda db: db.list_tunnel_profiles(server_id), apply)

    def edit_selected(self):
        profile = self.selected
        if profile is not None:
            self.edit(profile)

    def edit(self, profile):
        server_id = self.servers.get_active_id()
        if not server_id or (profile is not None and profile.server_id != server_id):
            return

        def save(updated):
            if self.lifecycle.closing or self.servers.get_active_id() != server_id:
                return
            operation = Storage.update_tunnel_profile if profile else Storage.add_tunnel_profile
            self._write(lambda db: operation(db, updated), updated.id)
        _edit_profile(self.window, server_id, profile, save)

    def delete_selected(self):
        profile = self.selected
        if profile is None:
            return
        profile_id = profile.id

        def delete(accepted):
            if (not accepted or self.lifecycle.closing
                    or self.servers.get_active_id() != profile.server_id):
                return
            attempt = self.lifecycle.attempts.get(profile_id)
            if attempt and (not attempt.clean or attempt.starting or attempt.stopping):
                self.notice.set_text(_("Stop the tunnel before deleting its profile."))
                return
            self.lifecycle.remove_queued_autostart(profile_id)
            self._write(lambda db: db.delete_tunnel_profile(profile_id))

        confirm_delete(self.window, _("Delete this tunnel profile and its rules?"),
                       delete)

    def _write(self, work, preferred=None):
        self.busy = True
        self.refresh()

        def done(_result, error):
            self.busy = False
            if error is not None:
                self.refresh()
                self.notice.set_text(validation_error_message(error))
            else:
                self.load_profiles(preferred)
        self.database_task("tunnel-write", work, done)

    def start_selected(self):
        profile = self.selected
        if profile is not None:
            self.manual_start(profile.server_id, profile.id)

    def stop_selected(self, *, restart=False):
        profile = self.selected
        if profile is not None:
            self.lifecycle.stop(profile.id, restart=restart)

    def manual_start(self, server_id, profile_id):
        slave = None
        window = None
        try:
            master, slave = os.openpty()
            try:
                settings = termios.tcgetattr(slave)
                settings[3] &= ~termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, settings)
                pty = Vte.Pty.new_foreign_sync(master)
            except BaseException:
                os.close(master)
                raise
            terminal = Vte.Terminal(vexpand=True)
            terminal.set_scrollback_lines(0)
            terminal.set_pty(pty)
            window = Gtk.Window(transient_for=self.parent, destroy_with_parent=True,
                                title=_("Tunnel authentication"),
                                default_width=640, default_height=300)
            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            content.append(_label(_("Use the OpenSSH prompt to authenticate this tunnel.")))
            content.append(terminal)
            _button(content, _("Cancel"), lambda: window.close())
            window.set_child(content)

            def cancel(_window):
                self.lifecycle.stop(profile_id)
                window.hide()
                return True

            window.connect("close-request", cancel)
            if self.lifecycle.start(server_id, profile_id, interactive=True, stdio_fd=slave):
                self.input_windows[profile_id] = (window, terminal)
                window.present()
                terminal.grab_focus()
                return
        except (OSError, GLib.Error):
            self.notice.set_text(_("Could not open the tunnel authentication terminal."))
        finally:
            if slave is not None:
                os.close(slave)
        if window is not None:
            window.destroy()

    def refresh(self):
        lifecycle = self.lifecycle
        for profile_id, (window, terminal) in tuple(self.input_windows.items()):
            attempt = lifecycle.attempts[profile_id]
            if not attempt.starting or attempt.stopping:
                terminal.set_input_enabled(False)
                window.hide()
            if attempt.clean and not attempt.starting and not attempt.stopping:
                window.destroy()
                del self.input_windows[profile_id]

        recovery = {
            "runtime": _("Tunnel runtime is locked or unavailable. Close other instances and retry recovery."),
            "recovery": _("Previous tunnel cleanup is unconfirmed. Retry recovery before starting tunnels."),
            "autostart_read": _("Could not read tunnel autostart settings. Open a profile to start it manually."),
        }.get(lifecycle.problem, "")
        automatic_failure = any(
            not attempt.interactive and (
                attempt.problem or attempt.status and attempt.status.phase is TunnelPhase.FAILED)
            for attempt in lifecycle.attempts.values())
        notice = recovery or (_("A tunnel could not start automatically. Select its profile for details.")
                              if automatic_failure else "")
        if lifecycle.initializing:
            notice = _("Checking for previous tunnel attempts…")
        self.notice.set_text(notice)
        self.toolbar.set_tooltip_text(notice or None)
        self.toolbar.set_label(_("SSH tunnels require attention")
                               if recovery or automatic_failure else _("SSH tunnels"))
        self.retry.set_visible(bool(recovery and not lifecycle.ready and not lifecycle.closing))
        self.retry.set_sensitive(not lifecycle.initializing)

        profile = self.selected
        attempt = lifecycle.attempts.get(profile.id) if profile else None
        idle = attempt is None or (attempt.clean and not attempt.starting and not attempt.stopping)
        editable = not self.busy and self._profile_request is None and not lifecycle.closing
        self.add.set_sensitive(editable and self.servers.get_active_id() is not None)
        self.edit_button.set_sensitive(editable and profile is not None)
        self.delete.set_sensitive(editable and profile is not None and idle
                                  and not lifecycle.initializing)
        self.start.set_sensitive(editable and profile is not None and idle
                                 and lifecycle.ready and lifecycle.has_start_slot)
        self.stop.set_sensitive(bool(attempt and not idle and not attempt.stopping
                                     and not self.busy))
        self.restart.set_sensitive(bool(editable and attempt and not idle
                                        and not attempt.starting and not attempt.stopping
                                        and attempt.status
                                        and attempt.status.phase is TunnelPhase.ACTIVE))
        _clear(self.rules)
        self.configure_key.set_visible(bool(attempt and attempt.missing_key is not None))
        self.status.set_text(self._describe(attempt) if profile else "")
        if profile:
            snapshot = profile
            if attempt and attempt.profile and (not idle or (
                    attempt.status and attempt.status.phase in (TunnelPhase.FAILED, TunnelPhase.LOST))):
                snapshot = attempt.profile
            if snapshot.rules != profile.rules:
                self.rules.append(_label(_("Showing rules from the last attempt. Start or restart to apply saved changes.")))
            for rule in snapshot.rules:
                state = _("Stopped")
                if attempt:
                    if attempt.stopping:
                        state = _("Stopping…")
                    elif attempt.status and attempt.profile and rule in attempt.profile.rules:
                        state = _rule_state(attempt.status, rule)
                    elif attempt.starting:
                        state = _("Starting…")
                    if self._cleanup_pending(attempt) and not attempt.stopping:
                        state = _("Cleanup incomplete")
                self.rules.append(_label(f"{_rule_label(rule)}\n{state}"))
        for server_id, profile_id in lifecycle.take_restarts():
            self.manual_start(server_id, profile_id)

    def configure_missing_key(self):
        profile = self.selected
        attempt = self.lifecycle.attempts.get(profile.id) if profile else None
        if attempt and attempt.missing_key is not None:
            from navskel.ui.app import edit_saved_server
            self.window.set_visible(False)
            edit_saved_server(self.app, self.layout, attempt.missing_key.server_id,
                              key_notice=self._describe(attempt))

    @staticmethod
    def _cleanup_pending(attempt):
        return (attempt.problem == "cleanup"
                or (not attempt.clean and not attempt.starting
                    and (attempt.status is None or attempt.status.phase is not TunnelPhase.ACTIVE)))

    @staticmethod
    def _describe(attempt):
        if attempt is None:
            return _("Stopped")
        if attempt.stopping:
            return _("Stopping…")
        status = attempt.status
        if TunnelWindow._cleanup_pending(attempt):
            message = _("Cleanup incomplete. Use Stop to retry.")
            if status and status.phase is TunnelPhase.LOST:
                return f"{_('Connection lost')}. {message}"
            return message
        if attempt.missing_key is not None:
            from navskel.ui.error_messages import missing_key_message
            return missing_key_message(attempt.missing_key.server_name)
        problem = {
            "autostart_input": _("Autostart requires unattended authentication. Start this profile manually."),
            "consent": _("Edit the profile and approve rule exposure before starting."),
            "profile_missing": _("The saved tunnel profile could not be found."),
            "start": _("Could not start the tunnel. Check the saved connection and rules."),
        }.get(attempt.problem)
        if problem:
            return problem
        if attempt.starting:
            return _("Starting…")
        if status is None:
            return _("Stopped")
        text = {
            TunnelPhase.STOPPED: _("Stopped"),
            TunnelPhase.ACTIVE: _("Forwarding rules installed"),
            TunnelPhase.FAILED: _("Tunnel startup failed"),
            TunnelPhase.LOST: _("Connection lost"),
            TunnelPhase.STARTING: _("Starting…"),
            TunnelPhase.STOPPING: _("Stopping…"),
        }[status.phase]
        if status.error and status.phase is TunnelPhase.FAILED:
            error = status.error
            if error.code == CODE_RULE_FORWARD_FAILED:
                text = _("Forwarding was refused. Check whether the port is in use and whether the server permits forwarding.")
            elif error.code == CODE_RULE_LISTENER_UNVERIFIED:
                text = _("The requested local listener could not be verified.")
            elif error.code == CODE_STARTUP_TIMEOUT:
                text = _("Tunnel startup timed out.")
            elif error.code == CODE_AUTH_PREFLIGHT:
                text = _("The selected key or SSH agent is unavailable.")
            if error.rule_index is not None:
                text += " " + _("Rule {number}.").format(number=error.rule_index + 1)
            if not attempt.interactive:
                text += " " + _("Check the connection and use Start for interactive authentication or host trust.")
        if status.remote_listener_withdrawal == WITHDRAWAL_UNVERIFIED \
                and status.phase in (TunnelPhase.STOPPED, TunnelPhase.LOST, TunnelPhase.FAILED):
            text += " " + _("Remote listener withdrawal is unverified.")
        return text

    def close(self):
        self.lifecycle.release()
        self.window.destroy()
