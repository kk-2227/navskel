import re
import weakref
from dataclasses import dataclass

from navskel.i18n import _, ngettext
from navskel.ui import log_failure


@dataclass(frozen=True)
class PasteClassification:
    multiline: bool
    line_count: int


def classify_paste_text(text: str) -> PasteClassification:
    if not text:
        return PasteClassification(multiline=False, line_count=0)
    lines = re.split(r"\r\n|\r|\n", text)
    if lines[-1] == "" and re.search(r"\r|\n", text):
        lines.pop()
    return PasteClassification(multiline=bool(re.search(r"\r|\n", text)),
                               line_count=len(lines))


def _dialog_dismissed(error, Gtk) -> bool:
    matches = getattr(error, "matches", None)
    if not callable(matches):
        return False
    from gi.repository import Gio

    if matches(Gio.io_error_quark(), int(Gio.IOErrorEnum.CANCELLED)):
        return True
    return any(matches(quark, int(code)) for quark, code in (
        (Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED),
        (Gtk.DialogError.quark(), Gtk.DialogError.CANCELLED),
    ))


def confirm_multiline_paste(parent, line_count, cancellable, callback,
                            dialog_factory=None) -> None:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    factory = Gtk.AlertDialog if dialog_factory is None else dialog_factory
    message = ngettext(
        "Paste text with line breaks?\nLines: %(count)s",
        "Paste text with line breaks?\nLines: %(count)s",
        line_count,
    ) % {"count": line_count}
    dialog = factory(message=message)
    dialog.set_buttons([_("Paste"), _("Cancel")])
    dialog.set_cancel_button(1)
    dialog.set_default_button(1)

    def done(source, result):
        try:
            accepted = source.choose_finish(result) == 0
        except Exception as exc:
            if not _dialog_dismissed(exc, Gtk):
                log_failure("подтверждение вставки в терминал", exc)
            accepted = False
        callback(accepted)

    dialog.choose(parent, cancellable, done)


class TerminalUsabilityController:
    def __init__(self, terminal, tab, confirm_paste=confirm_multiline_paste):
        self.terminal_ref = weakref.ref(terminal)
        self.tab_ref = weakref.ref(tab)
        self._confirm_paste = confirm_paste
        self._serial = 0
        self._pending = False
        self._cancellable = None
        self._dialog_open = False
        self.menu_controller = None
        self.copy_action = None
        self.paste_action = None
        self._install_menu()

    @property
    def menu(self):
        terminal = self.terminal_ref()
        if terminal is None:
            return None
        menu = terminal.get_context_menu()
        if menu is not None:
            return menu
        from gi.repository import Gtk

        child = terminal.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.PopoverMenu):
                return child
            child = child.get_next_sibling()
        return None

    def _install_menu(self) -> None:
        import gi

        gi.require_version("Vte", "3.91")
        from gi.repository import Gio, GLib, Vte

        from navskel.ui.terminal_panes import pane_accelerator

        terminal = self.terminal_ref()
        controller_ref = weakref.ref(self)
        menu_model = Gio.Menu()
        menu_model.append(_("Copy"), "terminal.copy")
        menu_model.append(_("Paste"), "terminal.paste")
        find = Gio.MenuItem.new(_("Find…"), "terminal.find")
        find.set_attribute_value(
            "accel", GLib.Variant("s", pane_accelerator("find")))
        menu_model.append_item(find)
        self._append_pane_items(menu_model)
        terminal.set_context_menu_model(menu_model)

        actions = Gio.SimpleActionGroup()
        self.copy_action = Gio.SimpleAction.new("copy", None)
        self.paste_action = Gio.SimpleAction.new("paste", None)

        def copy(_action, _parameter):
            controller = controller_ref()
            if controller is None:
                return
            target = controller.terminal_ref()
            if target is not None and target.get_has_selection():
                target.copy_clipboard_format(Vte.Format.TEXT)
                target.grab_focus()

        def paste(_action, _parameter):
            controller = controller_ref()
            target = controller.terminal_ref() if controller is not None else None
            if controller is not None:
                controller.paste()
            if target is not None:
                target.grab_focus()

        self.copy_action.connect("activate", copy)
        self.paste_action.connect("activate", paste)
        actions.add_action(self.copy_action)
        actions.add_action(self.paste_action)
        for name in ("find", *self.pane_actions):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", self._pane_action_handler(name))
            actions.add_action(action)
        terminal.insert_action_group("terminal", actions)

        def selection_changed(_terminal):
            controller = controller_ref()
            target = controller.terminal_ref() if controller is not None else None
            if controller is not None and target is not None:
                controller.copy_action.set_enabled(target.get_has_selection())

        terminal.connect("selection-changed", selection_changed)
        self.copy_action.set_enabled(bool(terminal.get_has_selection()))

    pane_actions = ("split-right", "split-down", "maximize", "close")

    def _append_pane_items(self, menu_model) -> None:
        from gi.repository import Gio, GLib

        from navskel.ui.terminal_panes import pane_accelerator

        section = Gio.Menu()
        for name, label in zip(self.pane_actions, (
                _("Split right"), _("Split down"),
                _("Maximize or restore pane"), _("Close pane"))):
            item = Gio.MenuItem.new(label, f"terminal.{name}")
            item.set_attribute_value(
                "accel", GLib.Variant("s", pane_accelerator(name)))
            section.append_item(item)
        menu_model.append_section(None, section)

    def _pane_action_handler(self, name):
        tab_ref = self.tab_ref

        def activate(_action, _parameter):
            tab = tab_ref()
            group = getattr(tab, "group", None)
            if group is not None:
                group.run_action(tab, name)

        return activate

    def _valid(self, serial, attempt_id, state) -> bool:
        tab = self.tab_ref()
        return (serial == self._serial and tab is not None
                and not tab._page_removed and not tab._window_closing
                and attempt_id == tab._attempt_id and state == tab.state)

    def cancel(self) -> None:
        self._serial += 1
        self._pending = False
        self._dialog_open = False
        cancellable = self._cancellable
        self._cancellable = None
        if cancellable is not None:
            cancellable.cancel()
        if self.menu is not None:
            self.menu.popdown()

    def dispose(self) -> None:
        self.cancel()

    def paste(self, primary=False) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        terminal = self.terminal_ref()
        tab = self.tab_ref()
        if terminal is None or tab is None or self._pending \
                or self._dialog_open or tab._page_removed \
                or tab._window_closing:
            return
        self._serial += 1
        serial = self._serial
        attempt_id = tab._attempt_id
        state = tab.state
        display = terminal.get_display()
        clipboard = display.get_primary_clipboard() if primary \
            else display.get_clipboard()
        cancellable = Gio.Cancellable()
        self._cancellable = cancellable
        self._pending = True

        def read_ready(source, result):
            if serial != self._serial:
                return
            self._pending = False
            self._cancellable = None
            if not self._valid(serial, attempt_id, state):
                return
            try:
                text = source.read_text_finish(result)
            except Exception as exc:
                log_failure("чтение буфера для вставки", exc)
                return
            if not text or not self._valid(serial, attempt_id, state):
                return
            classification = classify_paste_text(text)
            if not classification.multiline:
                try:
                    if primary:
                        terminal.paste_primary()
                    else:
                        terminal.paste_clipboard()
                except Exception as exc:
                    log_failure("вставка в терминал", exc)
                return
            self._confirm_text(text, classification.line_count, primary,
                               serial, attempt_id, state, cancellable)

        try:
            clipboard.read_text_async(cancellable, read_ready)
        except Exception as exc:
            self._pending = False
            self._cancellable = None
            log_failure("запрос буфера для вставки", exc)

    def _confirm_text(self, text, line_count, primary, serial, attempt_id,
                      state, cancellable) -> None:
        terminal = self.terminal_ref()
        tab = self.tab_ref()
        if terminal is None or tab is None or self._dialog_open:
            return
        self._dialog_open = True
        self._cancellable = cancellable

        def confirmed(accepted):
            was_valid = self._valid(serial, attempt_id, state)
            self._dialog_open = False
            self._cancellable = None
            if not accepted or not was_valid:
                return
            try:
                terminal.paste_text(text)
            except Exception as exc:
                log_failure("подтверждённая вставка в терминал", exc)
                return
            if self._valid(serial, attempt_id, state):
                terminal.grab_focus()

        try:
            self._confirm_paste(tab.notebook.get_root(), line_count,
                                cancellable, confirmed)
        except Exception as exc:
            self._dialog_open = False
            self._cancellable = None
            log_failure("диалог вставки в терминал", exc)
