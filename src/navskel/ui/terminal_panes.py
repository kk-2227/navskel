import weakref

from navskel.i18n import _
from navskel.ui import log_failure
from navskel.ui.tab_secrets import TabSecrets

MIN_PANE_WIDTH = 200
MIN_PANE_HEIGHT = 90

# Physical left-hand keys, matched by keycode so that any layout works.
PANE_SHORTCUTS = {
    "e": "split-right",
    "d": "split-down",
    "x": "maximize",
    "w": "close",
    "a": "focus-previous",
    "s": "focus-next",
    "f": "find",
}


def pane_accelerator(action: str) -> str:
    for letter, name in PANE_SHORTCUTS.items():
        if name == action:
            return f"<Control><Shift>{letter}"
    raise ValueError(action)


def install_pane_shortcuts(terminal, session):
    from gi.repository import Gdk, Gtk

    from navskel.ui.ssh_tab import _latin_letter_keycodes

    terminal_ref = weakref.ref(terminal)
    session_ref = weakref.ref(session)
    cached = None
    symbols = {letter: (ord(letter), ord(letter.upper()))
               for letter in PANE_SHORTCUTS}

    def key_pressed(_controller, keyval, keycode, state):
        nonlocal cached
        modifiers = state & (
            Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK
            | Gdk.ModifierType.HYPER_MASK | Gdk.ModifierType.META_MASK)
        if modifiers != (Gdk.ModifierType.CONTROL_MASK
                         | Gdk.ModifierType.SHIFT_MASK):
            return False
        target, owner = terminal_ref(), session_ref()
        if target is None or owner is None or owner.group is None:
            return False
        if cached is None:
            cached = {letter: _latin_letter_keycodes(target.get_display(), values)
                      for letter, values in symbols.items()}
        for letter, action in PANE_SHORTCUTS.items():
            if keycode in cached[letter] \
                    or (not cached[letter] and keyval in symbols[letter]):
                owner.group.run_action(owner, action)
                return True
        return False

    controller = Gtk.EventControllerKey()
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("key-pressed", key_pressed)
    terminal.add_controller(controller)
    return controller


def tab_target(keyval, control, shift, alt, current, count):
    """Return the page selected by a tab shortcut, or None to pass the key on."""
    from gi.repository import Gdk

    if count < 2:
        return None
    if control and not alt:
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab):
            return (current + (-1 if shift else 1)) % count
        if not shift and keyval == Gdk.KEY_Page_Up:
            return (current - 1) % count
        if not shift and keyval == Gdk.KEY_Page_Down:
            return (current + 1) % count
    if alt and not control and not shift \
            and Gdk.KEY_1 <= keyval <= Gdk.KEY_9:
        number = keyval - Gdk.KEY_1
        return number if number < count else None
    return None


def focus_current_terminal(notebook, sessions) -> None:
    page = notebook.get_nth_page(notebook.get_current_page())
    for session in sessions:
        if page is not None and session.page is page:
            session.group.active.terminal.grab_focus()
            break


def install_window_view(layout, sessions):
    """Connect the server list and full screen toggles to their shortcuts."""
    from gi.repository import Gdk, Gtk

    from navskel.ui.ssh_tab import _latin_letter_keycodes

    window = layout.window
    sidebar, fullscreen = layout.sidebar_toggle, layout.fullscreen_toggle
    symbols = (Gdk.KEY_b, Gdk.KEY_B)
    keycodes = None

    def sidebar_toggled(button):
        panel = layout.catalog_panel
        focus = window.get_focus()
        inside = focus is not None and focus.is_ancestor(panel)
        panel.set_visible(button.get_active())
        if inside and not button.get_active():
            focus_current_terminal(layout.notebook, sessions())

    def fullscreen_toggled(button):
        if button.get_active() != window.is_fullscreen():
            window.fullscreen() if button.get_active() else window.unfullscreen()

    def fullscreen_changed(_window, _pspec):
        active = window.is_fullscreen()
        fullscreen.set_active(active)
        fullscreen.set_icon_name(
            "view-restore-symbolic" if active else "view-fullscreen-symbolic")

    def key_pressed(_controller, keyval, keycode, state):
        nonlocal keycodes
        modifiers = state & (
            Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK
            | Gdk.ModifierType.HYPER_MASK | Gdk.ModifierType.META_MASK)
        if keyval == Gdk.KEY_F11 and not modifiers:
            fullscreen.set_active(not fullscreen.get_active())
            return True
        if modifiers != (Gdk.ModifierType.CONTROL_MASK
                         | Gdk.ModifierType.SHIFT_MASK):
            return False
        if keycodes is None:
            keycodes = _latin_letter_keycodes(window.get_display(), symbols)
        if keycode in keycodes or (not keycodes and keyval in symbols):
            # Without tabs the button that brings the list back is not shown.
            sidebar.set_active(not sidebar.get_active()
                               or layout.notebook.get_n_pages() == 0)
            return True
        return False

    sidebar.connect("toggled", sidebar_toggled)
    fullscreen.connect("toggled", fullscreen_toggled)
    window.connect("notify::fullscreened", fullscreen_changed)
    controller = Gtk.EventControllerKey()
    controller.set_name("view-shortcuts")
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("key-pressed", key_pressed)
    window.add_controller(controller)
    return controller


def install_tab_shortcuts(window, notebook, sessions):
    from gi.repository import Gdk, Gtk

    def key_pressed(_controller, keyval, _keycode, state):
        if state & (Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.HYPER_MASK
                    | Gdk.ModifierType.META_MASK):
            return False
        target = tab_target(
            keyval, bool(state & Gdk.ModifierType.CONTROL_MASK),
            bool(state & Gdk.ModifierType.SHIFT_MASK),
            bool(state & Gdk.ModifierType.ALT_MASK),
            notebook.get_current_page(), notebook.get_n_pages())
        if target is None:
            return False
        notebook.set_current_page(target)
        focus_current_terminal(notebook, sessions())
        return True

    controller = Gtk.EventControllerKey()
    controller.set_name("tab-shortcuts")
    controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    controller.connect("key-pressed", key_pressed)
    window.add_controller(controller)
    return controller


def format_tab_tooltip(snapshot, route_plan) -> str:
    from navskel.ui.ssh_tab import format_connection_label

    lines = [snapshot.environment] if snapshot.environment else []
    lines.append(format_connection_label(snapshot))
    if route_plan.hops:
        lines.append(_("ProxyJump: %(route)s") % {
            "route": " → ".join(hop.name for hop in route_plan.hops)})
    return "\n".join(lines)


class PaneHeader:
    def __init__(self, session):
        from gi.repository import Gtk

        self.box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.box.add_css_class("terminal-pane-header")
        self.box.set_visible(False)
        # The cell is wider than the dot so that its tooltip is easy to reach.
        self.indicator = Gtk.Box(
            hexpand=False, accessible_role=Gtk.AccessibleRole.IMG)
        self.indicator.add_css_class("terminal-pane-state")
        self.indicator.append(Gtk.Box(
            hexpand=True, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER))
        self.box.append(self.indicator)
        self._state = None
        self.actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6,
            hexpand=True, halign=Gtk.Align.END)
        self.box.append(self.actions)
        self.maximize = Gtk.Button(focus_on_click=False)
        self.maximize.set_name(f"ssh-pane-maximize-{session.session_id}")
        self.maximize.connect(
            "clicked", lambda _button: session.group.toggle_maximized(session))
        self.box.append(self.maximize)
        close = Gtk.Button(
            label="✕", focus_on_click=False, tooltip_text=_("Close pane"))
        close.set_name(f"ssh-pane-close-{session.session_id}")
        close.connect("clicked", lambda _button: session.request_close())
        self.box.append(close)

    def show_state(self, state, text) -> None:
        from gi.repository import Gtk

        if state != self._state:
            if self._state is not None:
                self.indicator.remove_css_class(self._state)
            self.indicator.add_css_class(state)
            self._state = state
        self.indicator.set_tooltip_text(text)
        self.indicator.update_property([Gtk.AccessibleProperty.LABEL], [text])

    def update(self, split, active, maximized) -> None:
        self.box.set_visible(split)
        for name, enabled in (("split", split), ("active", split and active)):
            for widget in (self.box, self.box.get_parent()):
                if enabled:
                    widget.add_css_class(name)
                else:
                    widget.remove_css_class(name)
        self.maximize.set_icon_name(
            "view-restore-symbolic" if maximized else "view-fullscreen-symbolic")
        self.maximize.set_tooltip_text(
            _("Restore panes") if maximized else _("Maximize pane"))


def build_pane(session, header):
    from gi.repository import Gtk

    pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    pane.set_name(f"ssh-pane-{session.session_id}")
    pane.add_css_class("ssh-terminal-page")
    pane.add_css_class("terminal-pane")
    pane.append(header.box)
    pane.append(session.terminal_search.bar)
    pane.append(session.terminal)
    focus = Gtk.EventControllerFocus()
    focus.connect("enter", lambda _controller: session.group.activate(session))
    pane.add_controller(focus)
    return pane


class PaneGroup:
    """Notebook page that lays out one or more independent SSH sessions."""

    def __init__(self, notebook):
        self.notebook = notebook
        self.secrets = TabSecrets(notebook)
        self.page = None
        self.sessions = []
        self.active = None
        self.maximized = False
        self._restored_sizes = {}
        self._root = None
        self._tab_actions = None
        self._rearranging = False
        self._confirmation = None
        self._confirmation_token = None

    def build(self, session, color_marker) -> None:
        from gi.repository import Gtk

        self.page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.page.set_name(f"ssh-page-{session.session_id}")
        self.page.add_css_class("ssh-terminal-page")
        self._root = session.pane
        self.page.append(self._root)
        self.sessions.append(session)
        self.active = session

        tab = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tab.set_tooltip_text(
            format_tab_tooltip(session.snapshot, session.route_plan))
        tab.append(Gtk.Label(label=session.snapshot.name))
        if color_marker is not None:
            tab.append(color_marker)
        self._tab_actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tab.append(self._tab_actions)
        close = Gtk.Button(label="✕")
        close.set_name(f"ssh-close-{session.session_id}")
        close.connect("clicked", lambda _button: self.request_close())
        tab.append(close)
        self._refresh()
        self.notebook.append_page(self.page, tab)
        self.notebook.set_current_page(self.notebook.get_n_pages() - 1)

    @property
    def is_split(self) -> bool:
        return len(self.sessions) > 1

    def is_current(self) -> bool:
        return self.page is not None \
            and self.notebook.get_current_page() == self.notebook.page_num(self.page)

    def ordered_sessions(self) -> list:
        from gi.repository import Gtk

        by_pane = {session.pane: session for session in self.sessions}
        result = []

        def visit(widget):
            if isinstance(widget, Gtk.Paned):
                visit(widget.get_start_child())
                visit(widget.get_end_child())
            elif widget in by_pane:
                result.append(by_pane[widget])

        visit(self._root)
        return result

    def run_action(self, session, action) -> None:
        if session not in self.sessions:
            return
        if action == "split-right":
            session.request_split(False)
        elif action == "split-down":
            session.request_split(True)
        elif action == "maximize":
            self.toggle_maximized(session)
        elif action == "close":
            session.request_close()
        elif action == "focus-next":
            self.focus_relative(session, 1)
        elif action == "focus-previous":
            self.focus_relative(session, -1)
        elif action == "find":
            session.terminal_search.open()
        else:
            raise ValueError(action)

    def can_split(self, session, vertical) -> bool:
        size = self._pane_size(session, vertical)
        minimum = MIN_PANE_HEIGHT if vertical else MIN_PANE_WIDTH
        return size == 0 or size >= 2 * minimum

    def _pane_size(self, session, vertical) -> int:
        if self.maximized and session in self._restored_sizes:
            return self._restored_sizes[session][int(vertical)]
        return session.pane.get_height() if vertical else session.pane.get_width()

    def insert(self, session, source, vertical) -> None:
        from gi.repository import Gtk

        size = self._pane_size(source, vertical)
        if self.maximized:
            self._set_maximized(False)
        paned = Gtk.Paned(
            orientation=Gtk.Orientation.VERTICAL if vertical
            else Gtk.Orientation.HORIZONTAL,
            hexpand=True, vexpand=True, wide_handle=True)
        paned.add_css_class("terminal-split")
        self._release_focus()
        self._rearranging = True
        try:
            self._replace(source.pane, paned)
            paned.set_start_child(source.pane)
            paned.set_end_child(session.pane)
            for prefix in ("start", "end"):
                getattr(paned, f"set_resize_{prefix}_child")(True)
                getattr(paned, f"set_shrink_{prefix}_child")(False)
            if size > 0:
                paned.set_position(size // 2)
            self.sessions.append(session)
        finally:
            self._rearranging = False
        self.active = session
        self._refresh()

    def _release_focus(self) -> bool:
        # GtkPaned warns when a focused descendant is reparented.
        root = self.notebook.get_root()
        focus = root.get_focus() if root is not None else None
        if focus is None or not focus.is_ancestor(self._root):
            return False
        root.set_focus(None)
        return True

    def _replace(self, old, new) -> None:
        parent = old.get_parent()
        if old is self._root:
            parent.remove(old)
            parent.append(new)
            self._root = new
        elif parent.get_start_child() is old:
            position = parent.get_position()
            parent.set_start_child(new)
            parent.set_position(position)
        else:
            position = parent.get_position()
            parent.set_end_child(new)
            parent.set_position(position)

    def remove(self, session) -> None:
        if session not in self.sessions:
            return
        if not self.is_split:
            self.sessions.clear()
            self.active = None
            self.cancel_confirmation()
            self.secrets.close()
            number = self.notebook.page_num(self.page)
            if number >= 0:
                self.notebook.remove_page(number)
            return
        had_focus = self._release_focus()
        was_active = session is self.active
        keep_maximized = self.maximized and not was_active
        self._rearranging = True
        try:
            self._set_maximized(False)
            paned = session.pane.get_parent()
            sibling = paned.get_end_child() \
                if paned.get_start_child() is session.pane \
                else paned.get_start_child()
            paned.set_start_child(None)
            paned.set_end_child(None)
            self._replace(paned, sibling)
            self.sessions.remove(session)
            self._restored_sizes.pop(session, None)
        finally:
            self._rearranging = False
        if was_active:
            self.active = next(
                item for item in self.ordered_sessions()
                if item.pane is sibling or item.pane.is_ancestor(sibling))
        if keep_maximized and self.is_split:
            self._set_maximized(True)
        self._refresh()
        if was_active:
            self.active._bind_selected_sftp_panel()
        if had_focus and self.is_current():
            self.active.terminal.grab_focus()

    def activate(self, session) -> None:
        if self._rearranging or session is self.active \
                or session not in self.sessions:
            return
        was_maximized = self.maximized
        if was_maximized:
            self._set_maximized(False)
        self.active = session
        if was_maximized:
            self._set_maximized(True)
        self._refresh()
        session._bind_selected_sftp_panel()

    def focus_relative(self, session, step) -> None:
        order = self.ordered_sessions()
        if len(order) < 2:
            return
        target = order[(order.index(session) + step) % len(order)]
        self.activate(target)
        target.terminal.grab_focus()

    def toggle_maximized(self, session) -> None:
        if not self.is_split:
            return
        if not self.maximized:
            # Hidden panes lose their allocation, so remember it for later splits.
            self._restored_sizes = {
                item: (item.pane.get_width(), item.pane.get_height())
                for item in self.sessions}
        self.activate(session)
        self._set_maximized(not self.maximized)
        self._refresh()
        session.terminal.grab_focus()

    def _set_maximized(self, maximized) -> None:
        # Hiding siblings keeps every divider position for the restore.
        previous, self._rearranging = self._rearranging, True
        try:
            for item in self.sessions:
                widget = item.pane
                while widget is not self._root:
                    widget.set_visible(True)
                    widget = widget.get_parent()
            self.maximized = bool(maximized)
            if not maximized:
                return
            widget = self.active.pane
            while widget is not self._root:
                paned = widget.get_parent()
                for child in (paned.get_start_child(), paned.get_end_child()):
                    child.set_visible(child is widget)
                widget = paned
        finally:
            self._rearranging = previous

    def _refresh(self) -> None:
        for session in self.sessions:
            session.place_actions(None if self.is_split else self._tab_actions)
            session.update_pane_header(
                split=self.is_split, active=session is self.active,
                maximized=self.maximized)

    def request_close(self) -> None:
        if not self.sessions or self._confirmation_token is not None:
            return
        if not self.is_split:
            self.sessions[0].request_close()
            return
        sessions = list(self.sessions)
        if any(item._window_closing for item in sessions):
            return
        transfers = any(item._has_pending_transfers() for item in sessions)
        running = [item for item in sessions if item.is_process_running()]
        if not transfers and not running:
            self._stop_all()
            return
        identities = {item: item._shutdown_identity() for item in sessions}
        token = self._confirmation_token = object()

        def confirmed(accepted):
            if self._confirmation_token is not token:
                return
            self._confirmation_token = self._confirmation = None
            if not accepted or any(item._window_closing for item in self.sessions):
                return
            changed = any(identities.get(item) != item._shutdown_identity()
                          for item in self.sessions)
            if changed or (not transfers and any(
                    item._has_pending_transfers() for item in self.sessions)):
                self.request_close()
            else:
                self._stop_all()

        source = self.active
        try:
            if transfers:
                dialog = source._confirm_transfer_close(
                    self.notebook.get_root(), confirmed)
            else:
                dialog = source.confirm_process_close(
                    confirmed,
                    _("Close the tab and terminate all its SSH processes?"))
            if self._confirmation_token is token:
                self._confirmation = dialog
        except Exception as exc:
            confirmed(False)
            log_failure("подтверждение закрытия панелей SSH", exc)

    def cancel_confirmation(self) -> None:
        dialog, self._confirmation = self._confirmation, None
        self._confirmation_token = None
        if dialog is not None:
            dialog.cancel()

    def _stop_all(self) -> None:
        for session in list(self.sessions):
            session._begin_tab_stop()
