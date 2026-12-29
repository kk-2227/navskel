import weakref

DEFAULT_SCALE = 1.0
MIN_SCALE = 0.5
MAX_SCALE = 2.0
SCALE_STEP = 0.1


def scale_for_scroll(scale: float, direction: int) -> float:
    if direction == 0:
        return scale
    steps = round((scale - MIN_SCALE) / SCALE_STEP)
    steps += 1 if direction > 0 else -1
    maximum = round((MAX_SCALE - MIN_SCALE) / SCALE_STEP)
    steps = max(0, min(maximum, steps))
    return round(MIN_SCALE + steps * SCALE_STEP, 1)


class TerminalZoomController:
    def __init__(self, terminal) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        self.terminal_ref = weakref.ref(terminal)
        self.scale = DEFAULT_SCALE
        self._disposed = False
        self.scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL)
        self.scroll_controller.set_propagation_phase(
            Gtk.PropagationPhase.CAPTURE)
        controller_ref = weakref.ref(self)

        def scrolled(event_controller, _delta_x, delta_y):
            controller = controller_ref()
            if controller is None:
                return False
            return controller.handle_scroll(
                delta_y, event_controller.get_current_event_state())

        self.scroll_controller.connect("scroll", scrolled)
        terminal.add_controller(self.scroll_controller)
        terminal.set_font_scale(self.scale)

    def handle_scroll(self, delta_y, modifiers) -> bool:
        from gi.repository import Gdk

        if self._disposed:
            return False
        relevant = (Gdk.ModifierType.CONTROL_MASK
                    | Gdk.ModifierType.SHIFT_MASK
                    | Gdk.ModifierType.ALT_MASK
                    | Gdk.ModifierType.SUPER_MASK
                    | Gdk.ModifierType.HYPER_MASK
                    | Gdk.ModifierType.META_MASK)
        if modifiers & relevant != Gdk.ModifierType.CONTROL_MASK:
            return False
        direction = 1 if delta_y < 0 else -1 if delta_y > 0 else 0
        if direction == 0:
            return False
        terminal = self.terminal_ref()
        if terminal is None:
            return True
        self.scale = scale_for_scroll(self.scale, direction)
        terminal.set_font_scale(self.scale)
        return True

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        terminal = self.terminal_ref()
        controller = self.scroll_controller
        self.scroll_controller = None
        if terminal is not None and controller is not None:
            terminal.remove_controller(controller)
