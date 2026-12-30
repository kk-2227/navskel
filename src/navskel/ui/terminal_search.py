import re
import weakref

from navskel.i18n import _

PCRE2_CASELESS = 0x00000008
PCRE2_MULTILINE = 0x00000400


class TerminalSearch:
    """Search bar of one terminal pane; plain text, ignoring case."""

    def __init__(self, terminal):
        from gi.repository import Gdk, Gtk, Pango

        self.terminal_ref = weakref.ref(terminal)
        self.bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.bar.add_css_class("terminal-search")
        self.bar.set_visible(False)
        self.entry = Gtk.Entry(
            hexpand=True, width_chars=5, placeholder_text=_("Find in terminal"))
        self.entry.connect("changed", lambda _entry: self._changed())
        self.bar.append(self.entry)
        self.missing = Gtk.Label(
            label=_("No matches"), ellipsize=Pango.EllipsizeMode.END, visible=False)
        self.bar.append(self.missing)
        self.previous = self._button("↑", _("Previous match"), self.find_previous)
        self.next = self._button("↓", _("Next match"), self.find_next)
        self.close_button = self._button("✕", _("Close search"), self.close)

        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

        def key_pressed(_controller, keyval, _keycode, state):
            if keyval == Gdk.KEY_Escape:
                self.close()
            elif keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
                if state & Gdk.ModifierType.SHIFT_MASK:
                    self.find_next()
                else:
                    self.find_previous()
            else:
                return False
            return True

        keys.connect("key-pressed", key_pressed)
        self.entry.add_controller(keys)
        self.keys = keys

    def _button(self, label, tooltip, action):
        from gi.repository import Gtk

        button = Gtk.Button(
            label=label, tooltip_text=tooltip, focus_on_click=False)
        button.connect("clicked", lambda _button: action())
        self.bar.append(button)
        return button

    def open(self) -> None:
        self.bar.set_visible(True)
        self.entry.grab_focus()

    def close(self) -> None:
        self.bar.set_visible(False)
        self._show_missing(False)
        terminal = self.terminal_ref()
        if terminal is not None:
            terminal.grab_focus()

    def find_previous(self) -> None:
        self._find("search_find_previous")

    def find_next(self) -> None:
        self._find("search_find_next")

    def _changed(self) -> None:
        from gi.repository import Vte

        terminal = self.terminal_ref()
        if terminal is None:
            return
        text = self.entry.get_text()
        regex = Vte.Regex.new_for_search(
            re.escape(text), -1, PCRE2_CASELESS | PCRE2_MULTILINE) if text else None
        terminal.search_set_regex(regex, 0)
        terminal.search_set_wrap_around(True)
        # Search continues from the selection, so each edit starts over from the end.
        terminal.unselect_all()
        self._find("search_find_previous")

    def _find(self, method) -> None:
        terminal = self.terminal_ref()
        if terminal is None:
            return
        found = not self.entry.get_text() or getattr(terminal, method)()
        self._show_missing(not found)

    def _show_missing(self, missing) -> None:
        self.missing.set_visible(missing)
