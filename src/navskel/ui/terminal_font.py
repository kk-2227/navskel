def apply_terminal_font(terminal, font: str | None) -> None:
    import gi

    gi.require_version("Pango", "1.0")
    gi.require_version("Vte", "3.91")
    from gi.repository import Pango, Vte

    if not isinstance(terminal, Vte.Terminal):
        raise TypeError("terminal: expected Vte.Terminal")
    if font is None:
        terminal.set_font(None)
        return
    terminal.set_font(Pango.FontDescription.from_string(font))
