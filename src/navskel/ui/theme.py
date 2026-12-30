import logging

PALETTES = {
    "light": ("#101010", "#ffffff"),
    "dark": ("#ffffff", "#101010"),
}
_PREFER_DARK = "gtk-application-prefer-dark-theme"
_THEME_NAME = "gtk-theme-name"
_SCHEME_PROPERTY = "gtk-interface-color-scheme"
_GSETTINGS_SCHEMA = "org.gnome.desktop.interface"
_GSETTINGS_KEY = "color-scheme"
_PORTAL_NAME = "org.freedesktop.portal.Desktop"
_PORTAL_PATH = "/org/freedesktop/portal/desktop"
_PORTAL_INTERFACE = "org.freedesktop.portal.Settings"
_PORTAL_NAMESPACE = "org.freedesktop.appearance"

PORTAL_NO_PREFERENCE = 0
PORTAL_PREFER_DARK = 1
PORTAL_PREFER_LIGHT = 2
SOURCE_ORDER = ("gtk", "portal", "gsettings")

_log = logging.getLogger("navskel.ui.theme")


def normalize_scheme(value) -> str | None:
    if value in ("prefer-dark", PORTAL_PREFER_DARK, "1"):
        return "prefer-dark"
    if value in ("prefer-light", PORTAL_PREFER_LIGHT, "2"):
        return "prefer-light"
    return None


def normalize_portal_scheme(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    if value == PORTAL_PREFER_DARK:
        return "prefer-dark"
    if value in (PORTAL_NO_PREFERENCE, PORTAL_PREFER_LIGHT):
        return "prefer-light"
    return None


def scheme_to_dark(value) -> bool | None:
    scheme = normalize_scheme(value)
    if scheme is None:
        return None
    return scheme == "prefer-dark"


def read_gtk_scheme(gtk_settings=None) -> str | None:
    if gtk_settings is None:
        return None
    try:
        prop = gtk_settings.find_property(_SCHEME_PROPERTY)
        if prop is None:
            return None
        if not hasattr(prop, "value_type"):
            return gtk_settings.get_property(_SCHEME_PROPERTY)
        from gi.repository import Gdk, GObject, Gtk

        display = Gdk.Display.get_default()
        value = GObject.Value(prop.value_type)
        if display is not None and display.get_setting(_SCHEME_PROPERTY, value):
            scheme = Gtk.InterfaceColorScheme(value.get_enum())
            return {"dark": "prefer-dark", "light": "prefer-light"}.get(scheme.value_nick)
    except Exception:
        return None
    return None


def read_gio_scheme() -> str | None:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    source = Gio.SettingsSchemaSource.get_default()
    if source is None:
        return None
    schema = source.lookup(_GSETTINGS_SCHEMA, True)
    if schema is None or not schema.has_key(_GSETTINGS_KEY):
        return None
    settings = Gio.Settings.new_full(schema, None, None)
    return settings.get_string(_GSETTINGS_KEY)


class SystemScheme:
    def __init__(self):
        self._gtk = None
        self._portal = None
        self._portal_reachable = False
        self._gsettings = None
        self._listeners = []
        self._watched = False
        self._gsettings_watched = False
        self._portal_watched = False
        self._logged = False
        self._notified = None

    def report(self, source: str, value) -> None:
        if source == "portal":
            scheme = normalize_portal_scheme(value)
            self._portal_reachable = value is not None
            self._portal = scheme
        elif source == "gsettings":
            self._gsettings = normalize_scheme(value)
        elif source == "gtk":
            self._gtk = normalize_scheme(value)
        else:
            return
        _log.debug("source=%s scheme=%s", source, self.effective()[0])
        self._notify()

    def effective(self) -> tuple:
        if self._gtk is not None:
            return self._gtk, "gtk"
        if self._portal_reachable and self._portal is not None:
            return self._portal, "portal"
        if self._gsettings is not None:
            return self._gsettings, "gsettings"
        return None, "fallback"

    def on_change(self, callback) -> None:
        self._listeners.append(callback)

    def _notify(self) -> None:
        scheme, source = self.effective()
        if self._notified == (scheme, source):
            return
        self._notified = (scheme, source)
        if scheme is None and not self._logged:
            self._logged = True
            _log.info(
                "system colour scheme: no source reported a preference "
                "(decided by: %s)", source)
        for callback in list(self._listeners):
            try:
                callback(scheme, source)
            except Exception:
                from navskel.ui import log_failure

                log_failure("реакция на смену цветовой схемы ОС")

    def _start_gsettings_watch(self) -> None:
        if self._gsettings_watched:
            return
        self._gsettings_watched = True
        watch_gsettings_scheme(lambda value: self.report("gsettings", value))

    def _start_portal_watch(self) -> bool:
        if self._portal_watched:
            return True
        self._portal_watched = True

        def on_portal(value, namespace=_PORTAL_NAMESPACE):
            if namespace != _PORTAL_NAMESPACE and self._portal_reachable:
                return
            self.report("portal", value)
            if value is None:
                self._start_gsettings_watch()

        started = watch_portal_scheme(on_portal)
        return started

    def subscribe(self, gtk_settings=None) -> bool:
        if self._watched:
            return False
        self._watched = True
        self.report("gtk", read_gtk_scheme(gtk_settings))
        started = self._start_portal_watch()
        try:
            gio_value = read_gio_scheme()
        except Exception:
            gio_value = None
        self.report("gsettings", gio_value)
        if gio_value not in (None, "default") or not started:
            self._start_gsettings_watch()
        return True

    def refresh_portal(self) -> bool:
        if not self._portal_watched:
            return False
        return watch_portal_read(lambda value: self.report("portal", value))


def resolve_system_scheme(gtk_settings=None, gio_reader=None) -> tuple:
    scheme = normalize_scheme(read_gtk_scheme(gtk_settings))
    if scheme is not None:
        return scheme, "gtk"
    reader = read_gio_scheme if gio_reader is None else gio_reader
    try:
        scheme = normalize_scheme(reader())
    except Exception:
        scheme = None
    if scheme is not None:
        return scheme, "gsettings"
    return None, "fallback"


def _portal_proxy(callback, on_signal=None):
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    def on_ready(proxy, result):
        try:
            resolved = Gio.DBusProxy.new_for_bus_finish(result)
        except Exception:
            callback(None)
            return
        callback(resolved)

    try:
        Gio.DBusProxy.new_for_bus(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
            _PORTAL_NAME, _PORTAL_PATH, _PORTAL_INTERFACE, None, on_ready)
    except Exception:
        callback(None)


def _portal_read(proxy, callback) -> None:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    def on_read(source, result):
        try:
            value = source.call_finish(result)
            text = value.unpack()[0] if value is not None else None
        except Exception:
            text = None
        callback(text)

    try:
        proxy.call(
            "Read", GLib.Variant("(ss)", (_PORTAL_NAMESPACE, "color-scheme")),
            Gio.DBusCallFlags.NONE, 1000, None, on_read)
    except Exception:
        callback(None)


def watch_portal_read(callback) -> bool:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    started = {"flag": False}

    def on_proxy(proxy):
        if proxy is None:
            callback(None)
            return
        _portal_read(proxy, callback)

    try:
        Gio.DBusProxy.new_for_bus(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
            _PORTAL_NAME, _PORTAL_PATH, _PORTAL_INTERFACE, None,
            lambda proxy, result: _finish(proxy, result, on_proxy))
        started["flag"] = True
    except Exception:
        return False
    return started["flag"]


def _finish(proxy, result, callback):
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    try:
        resolved = Gio.DBusProxy.new_for_bus_finish(result)
    except Exception:
        resolved = None
    callback(resolved)


def watch_portal_scheme(callback) -> bool:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    def on_proxy(proxy):
        if proxy is None:
            callback(None, _PORTAL_NAMESPACE)
            return

        def on_signal(_proxy, _sender, signal, parameters):
            if signal != "SettingChanged":
                return
            try:
                namespace, key, value = parameters.unpack()
            except Exception:
                return
            if key != "color-scheme":
                return
            callback(value, str(namespace))

        try:
            proxy.connect("g-signal", on_signal)
        except Exception:
            pass
        try:
            proxy.connect(
                "notify::g-name-owner",
                lambda *_a: _portal_read(proxy, lambda value: callback(
                    value, _PORTAL_NAMESPACE)))
        except Exception:
            pass
        _portal_read(proxy, lambda value: callback(value, _PORTAL_NAMESPACE))

    try:
        Gio.DBusProxy.new_for_bus(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None,
            _PORTAL_NAME, _PORTAL_PATH, _PORTAL_INTERFACE, None,
            lambda proxy, result: _finish(proxy, result, on_proxy))
    except Exception:
        return False
    return True


def watch_gsettings_scheme(callback) -> bool:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio

    try:
        source = Gio.SettingsSchemaSource.get_default()
        schema = source.lookup(_GSETTINGS_SCHEMA, True) if source else None
        if schema is None or not schema.has_key(_GSETTINGS_KEY):
            return False
        settings = Gio.Settings.new_full(schema, None, None)
        settings.connect(
            f"changed::{_GSETTINGS_KEY}",
            lambda _s, _k: callback(settings.get_string(_GSETTINGS_KEY)))
    except Exception:
        return False
    return True


def apply_theme(theme: str, gtk_settings=None, system_scheme=None,
                gio_reader=None) -> bool:
    if gtk_settings is None:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        gtk_settings = Gtk.Settings.get_default()
    if theme == "system":
        if system_scheme is None:
            system_scheme, _source = resolve_system_scheme(
                gtk_settings, gio_reader)
        dark = scheme_to_dark(system_scheme) is True
    else:
        dark = theme == "dark"
    if gtk_settings.find_property(_SCHEME_PROPERTY) is not None:
        from gi.repository import Gtk

        gtk_settings.set_property(_THEME_NAME, "Adwaita")
        scheme = Gtk.InterfaceColorScheme.DARK if dark else Gtk.InterfaceColorScheme.LIGHT
        gtk_settings.set_property(_SCHEME_PROPERTY, scheme)
        return is_dark(gtk_settings)
    has_prefer_dark = gtk_settings.find_property(_PREFER_DARK) is not None
    if dark and not has_prefer_dark:
        theme_name = "Adwaita-dark"
    else:
        theme_name = "Adwaita"
    gtk_settings.set_property(_THEME_NAME, theme_name)
    if has_prefer_dark:
        gtk_settings.set_property(_PREFER_DARK, bool(dark))
    return is_dark(gtk_settings)


def is_dark(gtk_settings=None) -> bool:
    if gtk_settings is None:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        gtk_settings = Gtk.Settings.get_default()
    theme_name = str(gtk_settings.get_property(_THEME_NAME)).lower()
    if gtk_settings.find_property(_SCHEME_PROPERTY) is not None:
        scheme = gtk_settings.get_property(_SCHEME_PROPERTY)
        if scheme.value_nick in ("dark", "light"):
            return scheme.value_nick == "dark"
        return theme_name.endswith("-dark")
    return theme_name.endswith("-dark") or (
        gtk_settings.find_property(_PREFER_DARK) is not None
        and bool(gtk_settings.get_property(_PREFER_DARK)))


def apply_terminal_theme(terminal, gtk_settings=None,
                         terminal_theme="dark") -> None:
    import gi

    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk

    if terminal_theme not in ("dark", "follow"):
        raise ValueError("invalid terminal theme")
    follow = terminal_theme == "follow"
    application_dark = is_dark(gtk_settings)
    dark = application_dark if follow else True
    foreground, background = PALETTES["dark" if dark else "light"]

    def rgba(value):
        color = Gdk.RGBA()
        if not color.parse(value):
            raise ValueError("invalid terminal palette")
        return color

    terminal.set_colors(rgba(foreground), rgba(background), [])
    if follow or application_dark:
        terminal.set_color_cursor(None)
        terminal.set_color_cursor_foreground(None)
        terminal.set_color_highlight(None)
        terminal.set_color_highlight_foreground(None)
    else:
        from navskel.ui.app_css import DARK_PALETTE

        terminal.set_color_cursor(rgba(foreground))
        terminal.set_color_cursor_foreground(rgba(background))
        terminal.set_color_highlight(rgba(DARK_PALETTE["selection"]))
        terminal.set_color_highlight_foreground(rgba(foreground))

    parent = terminal.get_parent()
    while parent is not None:
        if parent.has_css_class("ssh-terminal-page"):
            parent.remove_css_class("terminal-dark")
            parent.remove_css_class("terminal-follow-theme")
            parent.add_css_class(
                "terminal-follow-theme" if follow else "terminal-dark")
        parent = parent.get_parent()


def _channel(value):
    value = value / 255.0
    return value / 12.92 if value <= 0.04045 \
        else ((value + 0.055) / 1.055) ** 2.4


def contrast_ratio(first: str, second: str) -> float:
    def luminance(color):
        raw = color.lstrip("#")
        red, green, blue = (_channel(int(raw[i:i + 2], 16))
                            for i in (0, 2, 4))
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    light = max(luminance(first), luminance(second))
    dark = min(luminance(first), luminance(second))
    return (light + 0.05) / (dark + 0.05)
