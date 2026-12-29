from navskel.i18n import _, ngettext
from navskel.sftp import (
    SftpHostKeyAction,
    SftpHostKeyKind,
    SftpHostKeyRequest,
)
from navskel.ui import log_failure

_MAX_SAVED_FINGERPRINTS = 5


class HostKeyDialog:
    def __init__(self, parent, request: SftpHostKeyRequest, on_action):
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        self.request = request
        self._on_action = on_action
        self._completed = False
        changed = request.kind is SftpHostKeyKind.CHANGED
        blocked = request.kind in (
            SftpHostKeyKind.BLOCKED, SftpHostKeyKind.UNSUPPORTED)
        self.window = Gtk.Window(
            title=_("SFTP host key is blocked by known_hosts") if blocked
            else _("SFTP host key has changed") if changed
            else _("Untrusted SFTP host key"),
            modal=True,
            transient_for=parent,
            default_width=640,
        )
        self.window.set_name(f"sftp-host-key-{request.request_id}")

        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        explanation_text = _(
            "Trust this SFTP host key only after verifying its fingerprint.")
        if request.kind is SftpHostKeyKind.BLOCKED:
            explanation_text = _(
                "A known_hosts marker entry blocks this host. "
                "Connection is blocked.")
        elif request.kind is SftpHostKeyKind.UNSUPPORTED:
            explanation_text = _(
                "known_hosts has an entry with an unsupported key type for "
                "this host. Connection is blocked.")
        elif changed:
            explanation_text = _(
                "The saved host key does not match the key presented by "
                "the server. Connection is blocked.")
        explanation = Gtk.Label(
            label=explanation_text,
            xalign=0,
            wrap=True,
        )
        content.append(explanation)
        if request.kind is SftpHostKeyKind.UNKNOWN \
                and request.saved_fingerprints:
            content.append(Gtk.Label(
                label=_(
                    "A key of another type is already saved for this server. "
                    "Verify the new key before trusting it."),
                xalign=0,
                wrap=True,
            ))

        details = Gtk.Grid(column_spacing=12, row_spacing=8)
        rows = [
            (_("Server"), request.host),
            (_("Port"), str(request.port)),
            (_("Key type"), request.algorithm),
        ]
        if request.hop_index is not None:
            rows.append((_("Jump hop"), str(request.hop_index + 1)))
        for row, (title, value) in enumerate(rows):
            details.attach(Gtk.Label(label=title, xalign=0), 0, row, 1, 1)
            details.attach(Gtk.Label(
                label=value, xalign=0, selectable=True, wrap=True),
                1, row, 1, 1)
        content.append(details)
        content.append(self._fingerprint_label(
            _("Fingerprint"), request.fingerprint))

        if changed or request.kind is SftpHostKeyKind.BLOCKED:
            content.append(Gtk.Label(
                label=_("Saved fingerprints"), xalign=0))
            for fingerprint in request.saved_fingerprints[
                    :_MAX_SAVED_FINGERPRINTS]:
                content.append(self._fingerprint_value(fingerprint))
            remaining = len(request.saved_fingerprints) \
                - _MAX_SAVED_FINGERPRINTS
            if remaining > 0:
                content.append(Gtk.Label(
                    label=ngettext(
                        "and %(count)d more", "and %(count)d more",
                        remaining) % {"count": remaining},
                    xalign=0,
                ))

        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
        )
        if request.kind is not SftpHostKeyKind.UNKNOWN:
            close = Gtk.Button(label=_("Close"))
            close.connect(
                "clicked", lambda _button: self.finish(SftpHostKeyAction.CANCEL))
            buttons.append(close)
            default = close
        else:
            once = Gtk.Button(label=_("Trust once"))
            once.connect(
                "clicked", lambda _button: self.finish(SftpHostKeyAction.ONCE))
            save = Gtk.Button(label=_("Trust and save"))
            save.connect(
                "clicked", lambda _button: self.finish(SftpHostKeyAction.SAVE))
            cancel = Gtk.Button(label=_("Cancel"))
            cancel.connect(
                "clicked", lambda _button: self.finish(SftpHostKeyAction.CANCEL))
            buttons.append(once)
            buttons.append(save)
            buttons.append(cancel)
            default = cancel
        content.append(buttons)
        self.window.set_child(content)

        self.window.set_default_widget(default)
        default.grab_focus()
        key_controller = Gtk.EventControllerKey()

        def key_pressed(_controller, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                self.finish(SftpHostKeyAction.CANCEL)
                return True
            return False

        key_controller.connect("key-pressed", key_pressed)
        self.window.add_controller(key_controller)
        self.window.connect("close-request", self._close_requested)
        self.window.present()

    @staticmethod
    def _fingerprint_value(fingerprint: str):
        from gi.repository import Gtk, Pango

        label = Gtk.Label(
            label=fingerprint,
            xalign=0,
            selectable=True,
            wrap=True,
            hexpand=True,
        )
        label.set_wrap_mode(Pango.WrapMode.CHAR)
        label.set_max_width_chars(72)
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_font_desc_new(
            Pango.FontDescription("monospace")))
        label.set_attributes(attributes)
        return label

    def _fingerprint_label(self, title: str, fingerprint: str):
        from gi.repository import Gtk

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.append(Gtk.Label(label=title, xalign=0))
        box.append(self._fingerprint_value(fingerprint))
        return box

    def _close_requested(self, _window) -> bool:
        self.finish(SftpHostKeyAction.CANCEL)
        return True

    def finish(self, action: SftpHostKeyAction) -> None:
        if self._completed:
            return
        self._completed = True
        self.window.hide()
        self.window.destroy()
        try:
            self._on_action(action)
        except Exception as exc:
            log_failure("решение доверия SFTP host key", exc)

    def cancel(self) -> None:
        self.finish(SftpHostKeyAction.CANCEL)


def show_host_key_dialog(parent, request: SftpHostKeyRequest,
                         on_action) -> HostKeyDialog:
    return HostKeyDialog(parent, request, on_action)
