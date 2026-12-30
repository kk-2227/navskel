from navskel.i18n import _
from navskel.sftp import SftpAuthAction, SftpAuthKind, SftpAuthRequest
from navskel.ui import log_failure


class SftpAuthDialog:
    def __init__(self, parent, request: SftpAuthRequest, on_action,
                 *, shared=False):
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        self.request = request
        self._on_action = on_action
        self._completed = False
        passphrase = request.kind is SftpAuthKind.PASSPHRASE
        if shared:
            title = _("Key passphrase") if passphrase else _("Server password")
        else:
            title = _("SFTP key passphrase") if passphrase else _("SFTP password")
        self.window = Gtk.Window(
            title=title,
            modal=True,
            transient_for=parent,
            default_width=480,
        )
        self.window.set_name(f"sftp-auth-{request.request_id}")
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        explanation = _(
            "Enter the passphrase for the selected private key."
        ) if passphrase else (
            _("Enter the server password.") if shared
            else _("Enter the SFTP password."))
        content.append(Gtk.Label(label=explanation, xalign=0, wrap=True))
        if shared:
            content.append(Gtk.Label(
                label=_("Kept in memory until this tab is closed; used for new "
                        "panes, SFTP and reconnecting."),
                xalign=0,
                wrap=True,
            ))
        if request.retry:
            content.append(Gtk.Label(
                label=_("Authentication failed. Try again.") if shared else _(
                    "Authentication failed. Try again "
                    "(attempt %(attempt)d of %(maximum)d).") % {
                        "attempt": request.attempt,
                        "maximum": request.max_attempts,
                    },
                xalign=0,
                wrap=True,
            ))

        details = Gtk.Grid(column_spacing=12, row_spacing=8)
        rows = [
            (_("Server"), request.host),
            (_("Port"), str(request.port)),
            (_("Username"), request.username),
        ]
        if request.hop_index is not None:
            rows.append((_("Jump hop"), str(request.hop_index + 1)))
        for row, (title, value) in enumerate(rows):
            details.attach(Gtk.Label(label=title, xalign=0), 0, row, 1, 1)
            details.attach(Gtk.Label(
                label=value, xalign=0, selectable=True, wrap=True),
                1, row, 1, 1)
        content.append(details)

        self.entry = Gtk.PasswordEntry(
            activates_default=True,
            hexpand=True,
        )
        self.entry.set_name(f"sftp-auth-secret-{request.request_id}")
        content.append(self.entry)
        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
        )
        submit = Gtk.Button(label=_("Retry") if request.retry else _("Connect"))
        submit.connect("clicked", self._submitted)
        cancel = Gtk.Button(label=_("Cancel"))
        cancel.connect(
            "clicked", lambda _button: self.finish(SftpAuthAction.CANCEL))
        buttons.append(submit)
        buttons.append(cancel)
        content.append(buttons)
        self.window.set_child(content)
        self.window.set_default_widget(submit)

        key_controller = Gtk.EventControllerKey()

        def key_pressed(_controller, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                self.finish(SftpAuthAction.CANCEL)
                return True
            return False

        key_controller.connect("key-pressed", key_pressed)
        self.window.add_controller(key_controller)
        self.window.connect("close-request", self._close_requested)
        self.window.present()
        self.window.set_focus(self.entry)

    def _submitted(self, _button) -> None:
        self.finish(SftpAuthAction.SUBMIT)

    def _close_requested(self, _window) -> bool:
        self.finish(SftpAuthAction.CANCEL)
        return True

    def finish(self, action: SftpAuthAction) -> None:
        if self._completed:
            return
        self._completed = True
        secret = self.entry.get_text() \
            if action is SftpAuthAction.SUBMIT else None
        self.entry.set_text("")
        self.window.hide()
        self.window.destroy()
        try:
            self._on_action(action, secret)
        except Exception as exc:
            log_failure("решение аутентификации SFTP", exc)
        finally:
            secret = None

    def cancel(self) -> None:
        self.finish(SftpAuthAction.CANCEL)


def show_sftp_auth_dialog(parent, request: SftpAuthRequest,
                          on_action, *, shared=False) -> SftpAuthDialog:
    return SftpAuthDialog(parent, request, on_action, shared=shared)
