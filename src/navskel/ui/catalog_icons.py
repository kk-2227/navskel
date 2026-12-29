import math

ICON_SIZE = 16
ICON_KINDS = ("folder", "server", "star", "file")

DARK_COLORS = {
    "folder": (169, 183, 200),
    "server": (169, 175, 183),
    "star": (194, 175, 138),
    "file": (164, 180, 203),
}
LIGHT_COLORS = {
    "folder": (91, 111, 134),
    "server": (107, 113, 123),
    "star": (176, 141, 60),
    "file": (88, 106, 130),
}

_surface_cache: dict = {}
_texture_cache: dict = {}


def icon_colors(dark: bool = True) -> dict:
    return DARK_COLORS if dark else LIGHT_COLORS


def _set_rgb(context, color, alpha=1.0):
    context.set_source_rgba(color[0] / 255.0, color[1] / 255.0,
                            color[2] / 255.0, alpha)


def _rounded_rect(context, x, y, width, height, radius):
    radius = min(radius, width / 2.0, height / 2.0)
    context.new_sub_path()
    context.arc(x + width - radius, y + radius, radius,
                -math.pi / 2.0, 0.0)
    context.arc(x + width - radius, y + height - radius, radius,
                0.0, math.pi / 2.0)
    context.arc(x + radius, y + height - radius, radius,
                math.pi / 2.0, math.pi)
    context.arc(x + radius, y + radius, radius, math.pi, 1.5 * math.pi)
    context.close_path()


def _draw_folder(context, color):
    _set_rgb(context, color)
    _rounded_rect(context, 1.0, 1.0, 7.0, 4.0, 1.2)
    context.fill()
    _rounded_rect(context, 1.0, 3.5, 14.0, 11.0, 1.6)
    context.fill()


def _draw_server(context, color):
    _set_rgb(context, color)
    context.set_line_width(1.3)
    context.set_line_join(1)
    context.set_line_cap(1)
    _rounded_rect(context, 1.65, 1.65, 12.7, 8.7, 1.2)
    context.stroke()
    context.move_to(8.0, 10.4)
    context.line_to(8.0, 13.2)
    context.stroke()
    context.move_to(5.0, 13.6)
    context.line_to(11.0, 13.6)
    context.stroke()


def _draw_star(context, color):
    _set_rgb(context, color)
    centre_x, centre_y = 8.0, 8.6
    outer, inner = 6.6, 2.8
    points = []
    for index in range(10):
        radius = outer if index % 2 == 0 else inner
        angle = -math.pi / 2.0 + index * math.pi / 5.0
        points.append((centre_x + radius * math.cos(angle),
                       centre_y + radius * math.sin(angle)))
    context.move_to(*points[0])
    for point in points[1:]:
        context.line_to(*point)
    context.close_path()
    context.fill()


def _draw_file(context, color):
    _set_rgb(context, color)
    _rounded_rect(context, 3.0, 1.5, 10.0, 13.0, 1.4)
    context.fill()
    context.set_source_rgba(0.0, 0.0, 0.0, 0.28)
    context.set_line_width(1.0)
    context.set_line_cap(1)
    context.move_to(5.2, 5.0)
    context.line_to(10.8, 5.0)
    context.stroke()


_DRAWERS = {
    "folder": _draw_folder,
    "server": _draw_server,
    "star": _draw_star,
    "file": _draw_file,
}


def icon_surface(kind: str, *, dark: bool = True, size: int = ICON_SIZE,
                 device_scale: int = 1):
    if kind not in _DRAWERS:
        raise ValueError(f"unknown icon kind: {kind!r}")
    size = max(8, int(size))
    device_scale = max(1, int(device_scale))
    key = (kind, bool(dark), size, device_scale)
    surface = _surface_cache.get(key)
    if surface is not None:
        return surface
    import cairo

    pixels = size * device_scale
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, pixels, pixels)
    context = cairo.Context(surface)
    context.scale(pixels / float(ICON_SIZE), pixels / float(ICON_SIZE))
    _DRAWERS[kind](context, icon_colors(dark)[kind])
    surface.flush()
    _surface_cache[key] = surface
    return surface


def icon_texture(kind: str, *, dark: bool = True, size: int = ICON_SIZE,
                 device_scale: int = 1):
    size = max(8, int(size))
    device_scale = max(1, int(device_scale))
    key = (kind, bool(dark), size, device_scale)
    texture = _texture_cache.get(key)
    if texture is not None:
        return texture
    import gi

    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib

    surface = icon_surface(kind, dark=dark, size=size,
                           device_scale=device_scale)
    pixels = size * device_scale
    texture = Gdk.MemoryTexture.new(
        pixels, pixels, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
        GLib.Bytes(surface.get_data()), surface.get_stride())
    _texture_cache[key] = texture
    return texture


def invalidate() -> None:
    _surface_cache.clear()
    _texture_cache.clear()
    _theme_state["dark"] = None


_theme_state = {"dark": None, "hooked": False}


def _detect_dark(gtk_settings) -> bool:
    if gtk_settings is None:
        return True
    try:
        from navskel.ui.theme import is_dark

        return is_dark(gtk_settings)
    except Exception:
        return True


def _hook_settings(gtk_settings) -> None:
    if _theme_state["hooked"]:
        return

    def reset(*_args):
        _theme_state["dark"] = None

    try:
        gtk_settings.connect("notify::gtk-theme-name", reset)
        property_name = "gtk-interface-color-scheme"
        if gtk_settings.find_property(property_name) is None:
            property_name = "gtk-application-prefer-dark-theme"
        gtk_settings.connect(f"notify::{property_name}", reset)
        _theme_state["hooked"] = True
    except Exception:
        from navskel.ui import log_failure

        log_failure("подписка на смену темы для значков каталога")


def is_dark_theme(gtk_settings=None) -> bool:
    if gtk_settings is not None:
        return _detect_dark(gtk_settings)
    cached = _theme_state["dark"]
    if cached is not None:
        return cached
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    settings = Gtk.Settings.get_default()
    _hook_settings(settings)
    dark = _detect_dark(settings)
    _theme_state["dark"] = dark
    return dark


def catalog_icon(kind: str, size: int = ICON_SIZE, device_scale: int = 1,
                 *, dark: bool | None = None):
    if dark is None:
        dark = is_dark_theme()
    return icon_texture(kind, dark=dark, size=size,
                        device_scale=device_scale)
