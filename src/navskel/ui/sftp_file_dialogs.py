from navskel.i18n import _, ngettext
from navskel.sftp import SftpError
from navskel.sftp_operations import validate_remote_name
from navskel.ui import log_failure


def delete_confirmation_text(count: int, has_directory: bool) -> str:
    if has_directory:
        return ngettext(
            "Delete %(count)d selected item and all directory contents recursively?",
            "Delete %(count)d selected items and all directory contents recursively?",
            count,
        ) % {"count": count}
    return ngettext(
        "Delete %(count)d selected item?",
        "Delete %(count)d selected items?",
        count,
    ) % {"count": count}


class SftpNameDialog:
    def __init__(self, parent, title: str, initial: str, on_result) -> None:
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        self._on_result = on_result
        self._completed = False
        self.window = Gtk.Window(
            title=title,
            modal=True,
            transient_for=parent,
            default_width=420,
        )
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=16,
            margin_bottom=16,
            margin_start=16,
            margin_end=16,
        )
        self.entry = Gtk.Entry(text=initial, activates_default=True, hexpand=True)
        self.entry.set_name("sftp-file-name")
        self.entry.connect("activate", self._save)
        content.append(self.entry)
        error_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.error_icon = Gtk.Image(icon_name="dialog-error-symbolic")
        self.error_label = Gtk.Label(
            xalign=0,
            wrap=True,
            selectable=True,
            label=_("Enter one name without slashes or control characters; "
                    "maximum 255 UTF-8 bytes."),
        )
        error_box.append(self.error_icon)
        error_box.append(self.error_label)
        error_box.set_visible(False)
        self.error_box = error_box
        content.append(error_box)
        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
        )
        self.save_button = Gtk.Button(label=_("Save"))
        self.save_button.connect("clicked", self._save)
        cancel_button = Gtk.Button(label=_("Cancel"))
        cancel_button.connect("clicked", lambda _button: self.cancel())
        buttons.append(self.save_button)
        buttons.append(cancel_button)
        content.append(buttons)
        self.window.set_child(content)
        self.window.set_default_widget(self.save_button)
        key_controller = Gtk.EventControllerKey()

        def key_pressed(_controller, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                self.cancel()
                return True
            return False

        key_controller.connect("key-pressed", key_pressed)
        self.window.add_controller(key_controller)
        self.window.connect("close-request", self._close_requested)
        self.window.present()
        self.entry.grab_focus()
        self.entry.select_region(0, -1)

    def _save(self, _button=None) -> None:
        if self._completed:
            return
        name = self.entry.get_text()
        try:
            validate_remote_name(name)
        except SftpError:
            self.error_box.set_visible(True)
            self.entry.add_css_class("error")
            return
        self._finish(name)

    def _close_requested(self, _window) -> bool:
        self.cancel()
        return True

    def _finish(self, name: str | None) -> None:
        if self._completed:
            return
        self._completed = True
        self.window.hide()
        self.window.destroy()
        try:
            self._on_result(name)
        except Exception as exc:
            log_failure("SFTP file name dialog", exc)

    def cancel(self) -> None:
        self._finish(None)


class SftpDeleteDialog:
    def __init__(self, parent, count: int, has_directory: bool, on_result) -> None:
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        self._on_result = on_result
        self._completed = False
        self.window = Gtk.Window(
            title=_("Delete SFTP items"),
            modal=True,
            transient_for=parent,
            default_width=480,
        )
        content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            margin_top=18,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        content.append(Gtk.Label(
            label=delete_confirmation_text(count, has_directory),
            xalign=0,
            wrap=True,
            selectable=True,
        ))
        buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=8,
            halign=Gtk.Align.END,
        )
        delete_button = Gtk.Button(label=_("Delete"))
        delete_button.add_css_class("destructive-action")
        delete_button.connect("clicked", lambda _button: self._finish(True))
        self.cancel_button = Gtk.Button(label=_("Cancel"))
        self.cancel_button.connect("clicked", lambda _button: self.cancel())
        buttons.append(delete_button)
        buttons.append(self.cancel_button)
        content.append(buttons)
        self.window.set_child(content)
        self.window.set_default_widget(self.cancel_button)
        key_controller = Gtk.EventControllerKey()

        def key_pressed(_controller, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                self.cancel()
                return True
            return False

        key_controller.connect("key-pressed", key_pressed)
        self.window.add_controller(key_controller)
        self.window.connect("close-request", self._close_requested)
        self.window.present()
        self.cancel_button.grab_focus()

    def _close_requested(self, _window) -> bool:
        self.cancel()
        return True

    def _finish(self, accepted: bool) -> None:
        if self._completed:
            return
        self._completed = True
        self.window.hide()
        self.window.destroy()
        try:
            self._on_result(accepted)
        except Exception as exc:
            log_failure("SFTP deletion confirmation", exc)

    def cancel(self) -> None:
        self._finish(False)
