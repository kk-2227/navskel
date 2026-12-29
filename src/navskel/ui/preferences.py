from dataclasses import replace

from navskel.i18n import _, pgettext
from navskel.identity import LOG_LEVEL_ENV
from navskel.settings import (
    DEFAULT_UI_SCALE,
    LOG_LEVELS,
    UI_SCALE_PRESETS,
    UiSettings,
    normalize_terminal_font,
    normalize_ui_scale,
)

_THEME_KEYS = ("system", "light", "dark")
_TERMINAL_THEME_KEYS = ("dark", "follow")
_LANGUAGE_KEYS = ("en", "ru")
_DEFAULT_FONT_DISPLAY = "Monospace 11"


def open_preferences(parent_window, current: UiSettings, on_result, runtime=None) -> object:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Pango", "1.0")
    from gi.repository import Gtk, Pango

    dialog = Gtk.Dialog(
        title=_("Settings"), transient_for=parent_window, modal=True)
    dialog.add_buttons(_("Cancel"), Gtk.ResponseType.CANCEL,
                       _("Save"), Gtk.ResponseType.OK)
    box = dialog.get_content_area()
    box.set_spacing(8)
    for method in ("set_margin_start", "set_margin_end",
                   "set_margin_top", "set_margin_bottom"):
        getattr(box, method)(12)

    grid = Gtk.Grid(column_spacing=8, row_spacing=8)
    box.append(grid)
    theme_label = Gtk.Label(label=_("Theme"), xalign=1)
    theme = Gtk.DropDown.new_from_strings(
        [_("System"), _("Light"), _("Dark")])
    theme.set_selected(_THEME_KEYS.index(current.theme))
    theme.set_name("drop-theme")
    grid.attach(theme_label, 0, 0, 1, 1)
    grid.attach(theme, 1, 0, 1, 1)

    language_label = Gtk.Label(label=_("Language"), xalign=1)
    language = Gtk.DropDown.new_from_strings([_("English"), _("Russian")])
    language.set_selected(_LANGUAGE_KEYS.index(current.language))
    language.set_name("drop-language")
    grid.attach(language_label, 0, 1, 1, 1)
    grid.attach(language, 1, 1, 1, 1)

    font_label = Gtk.Label(label=_("Terminal font"), xalign=1)
    font_button = Gtk.FontDialogButton(dialog=Gtk.FontDialog())
    font_button.set_name("font-terminal")
    font_button.set_font_desc(Pango.FontDescription.from_string(
        current.terminal_font or _DEFAULT_FONT_DISPLAY))
    font_reset = Gtk.Button(label=_("Reset to default"))
    font_reset.set_name("font-reset")
    grid.attach(font_label, 0, 2, 1, 1)
    grid.attach(font_button, 1, 2, 1, 1)
    grid.attach(font_reset, 2, 2, 1, 1)

    terminal_theme_label = Gtk.Label(label=_("Terminal"), xalign=1)
    terminal_theme = Gtk.DropDown.new_from_strings(
        [pgettext("terminal", "Dark"), _("Follow theme")])
    terminal_theme.set_selected(
        _TERMINAL_THEME_KEYS.index(current.terminal_theme))
    terminal_theme.set_name("drop-terminal-theme")
    grid.attach(terminal_theme_label, 0, 3, 1, 1)
    grid.attach(terminal_theme, 1, 3, 1, 1)

    scale_label = Gtk.Label(label=_("Interface scale"), xalign=1)
    scale = Gtk.DropDown.new_from_strings(
        [f"{percent} %" for percent in UI_SCALE_PRESETS])
    scale.set_selected(
        UI_SCALE_PRESETS.index(
            normalize_ui_scale(getattr(current, "ui_scale", DEFAULT_UI_SCALE))))
    scale.set_name("drop-ui-scale")
    grid.attach(scale_label, 0, 4, 1, 1)
    grid.attach(scale, 1, 4, 1, 1)

    grid.attach(Gtk.Separator(), 0, 5, 3, 1)
    title = Gtk.Label(label=_("Logging"), xalign=0)
    title.add_css_class("heading")
    grid.attach(title, 0, 6, 3, 1)
    active = runtime.settings if runtime else None
    initial_enabled = active.enabled if active else current.logging_enabled
    initial_level = active.level if active else current.logging_level
    switch = Gtk.Switch(active=initial_enabled, halign=Gtk.Align.START)
    switch.set_name("logging-enabled")
    level = Gtk.DropDown.new_from_strings(LOG_LEVELS)
    level.set_name("logging-level")
    level.set_selected(LOG_LEVELS.index(initial_level))
    edited = set()
    switch.connect("notify::active", lambda *_: edited.add("enabled"))
    level.connect("notify::selected", lambda *_: edited.add("level"))
    for row, text, control in ((7, _("Enable logging"), switch),
                               (8, _("Log level"), level)):
        label = Gtk.Label(label=text, xalign=1)
        label.set_mnemonic_widget(control)
        grid.attach(label, 0, row, 1, 1)
        grid.attach(control, 1, row, 1, 1)
    folder = Gtk.Button(label=_("Open log folder"))
    folder.set_name("logging-folder")
    grid.attach(folder, 2, 8, 1, 1)
    status = Gtk.Label(xalign=0, wrap=True, max_width_chars=52)
    status.set_name("logging-status")
    box.append(status)

    def refresh(force=True):
        if not runtime:
            status.set_visible(False)
            return
        actual = runtime.settings
        source = {"environment": LOG_LEVEL_ENV,
                  "cli --debug": "--debug", "cli --log-level": "--log-level"}.get(actual.level_source)
        saved = current.logging_level
        if not current.logging_enabled:
            saved = _("Off") + " / " + saved
        if current._source == "fallback":
            saved = _("Unavailable")
        text = _("Current: {state} · Saved: {saved}").format(
            state=actual.level if actual.enabled else _("Off"), saved=saved)
        if source:
            text += "\n" + _("Temporary override: {source}").format(source=source)
        status.set_text(text)
        status.set_visible(bool(force or source or current._source == "fallback"
                                or actual.enabled != current.logging_enabled
                                or actual.level != current.logging_level))

    dialog.refresh_logging = refresh
    refresh(False)
    debug = Gtk.Label(label=_("DEBUG records additional diagnostic information and increases log file size."),
                      wrap=True, xalign=0, max_width_chars=52)
    debug.add_css_class("dim-label")
    box.append(debug)

    def update_debug(*_args):
        debug.set_visible(LOG_LEVELS[level.get_selected()] == "DEBUG")

    level.connect("notify::selected", update_debug)
    update_debug()
    folder.connect("clicked", lambda *_: _open_log_folder(dialog, error))

    hint = Gtk.Label(
        label=_("Language changes take effect after restarting the application."),
        xalign=0, wrap=True)
    hint.set_name("language-restart-hint")
    hint.add_css_class("dim-label")
    box.append(hint)
    error = Gtk.Label(xalign=0, wrap=True)
    error.set_name("error-general")
    error.add_css_class("error")
    box.append(error)

    font_state = {"value": current.terminal_font}
    applying = {"flag": False}

    def on_font_notify(_button, _pspec):
        if applying["flag"]:
            return
        desc = font_button.get_font_desc()
        font_state["value"] = desc.to_string() if desc is not None else None

    def on_font_reset(_button):
        font_state["value"] = None
        applying["flag"] = True
        try:
            font_button.set_font_desc(Pango.FontDescription.from_string(
                _DEFAULT_FONT_DISPLAY))
        finally:
            applying["flag"] = False

    font_button.connect("notify::font-desc", on_font_notify)
    font_reset.connect("clicked", on_font_reset)
    applying["flag"] = False

    def on_response(dialog, response):
        if response != Gtk.ResponseType.OK:
            on_result(None)
            dialog.destroy()
            return
        selected = LOG_LEVELS[level.get_selected()]
        enabled = switch.get_active()
        dialog.logging_request = None
        dialog.logging_edits = frozenset("logging_" + key for key in edited)
        if runtime and edited:
            dialog.logging_request = (enabled, selected)
        updated = replace(
            current,
            logging_enabled=enabled if "enabled" in edited else current.logging_enabled,
            logging_level=selected if "level" in edited else current.logging_level,
            theme=_THEME_KEYS[theme.get_selected()],
            language=_LANGUAGE_KEYS[language.get_selected()],
            terminal_theme=_TERMINAL_THEME_KEYS[terminal_theme.get_selected()],
            ui_scale=UI_SCALE_PRESETS[scale.get_selected()],
            terminal_font=normalize_terminal_font(font_state["value"]))
        dialog.set_sensitive(False)
        on_result(updated)

    dialog.connect("response", on_response)
    dialog.present()
    return dialog


def show_preferences_error(dialog, text: str) -> None:
    if dialog is None:
        return
    dialog.set_sensitive(True)
    child = dialog.get_first_child()
    stack = [child] if child is not None else []
    while stack:
        widget = stack.pop()
        if widget.get_name() == "error-general":
            widget.set_text(text)
            return
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()


def _open_log_folder(dialog, error):
    from gi.repository import Gio, GLib, Gtk
    from navskel.logging_setup import default_state_directory

    directory = Gio.File.new_for_path(str(default_state_directory()))
    error.set_text("")

    def launched(launcher, result):
        try:
            launcher.launch_finish(result)
        except GLib.Error:
            error.set_text(_("Could not open the log folder."))

    def checked(file, result):
        try:
            info = file.query_info_finish(result)
            if info.get_file_type() == Gio.FileType.DIRECTORY:
                Gtk.FileLauncher.new(file).launch(dialog, None, launched)
                return
        except GLib.Error:
            pass
        error.set_text(_("The log folder does not exist or is inaccessible."))

    directory.query_info_async("standard::type", Gio.FileQueryInfoFlags.NONE,
                               GLib.PRIORITY_DEFAULT, None, checked)
