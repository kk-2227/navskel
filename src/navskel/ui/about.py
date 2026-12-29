from __future__ import annotations

from dataclasses import dataclass
import platform
from typing import TYPE_CHECKING

from navskel import __version__
from navskel.environment import library_version
from navskel.identity import APP_NAME, APPLICATION_ID
from navskel.i18n import _

if TYPE_CHECKING:
    from gi.repository import Gdk, Gtk

AUTHOR = "Alexander Stadnikov"
COPYRIGHT = f"Copyright © 2026 {AUTHOR}"
WEBSITE = "https://github.com/kk-2227/navskel"


def read_os_release() -> str:
    try:
        release = platform.freedesktop_os_release()
    except (OSError, UnicodeError):
        return ""
    return " ".join(filter(None, (release.get("NAME"),
                                  release.get("VERSION_ID") or release.get("VERSION"))))


@dataclass(frozen=True)
class SystemInformation:
    distribution: str
    architecture: str
    python: str
    gtk: str
    vte: str = ""
    paramiko: str = ""
    pygobject: str = ""
    display: str = ""

    @property
    def application(self) -> str:
        return f"{APP_NAME} {__version__}"

    def rows(self) -> tuple[tuple[str, str], ...]:
        fields = (
            (_("OS"), self.distribution),
            (_("Architecture"), self.architecture),
            ("Python", self.python),
            ("GTK", self.gtk),
            ("VTE", self.vte),
            ("Paramiko", self.paramiko),
            ("PyGObject", self.pygobject),
            (_("Display backend"), self.display),
        )
        return tuple((label, " ".join(value.split()) or _("Unavailable"))
                     for label, value in fields)

    def clipboard_text(self) -> str:
        return "\n".join((self.application, *(f"{label}: {value}"
                                              for label, value in self.rows())))


def collect_system_information(display: Gdk.Display, distribution: str,
                               paramiko_version: str) -> SystemInformation:
    import gi
    from gi.repository import Gtk

    try:
        gi.require_version("Vte", "3.91")
        from gi.repository import Vte

        vte = library_version(Vte)
    except (ImportError, ValueError, AttributeError):
        vte = ""

    backend = {
        "GdkWaylandDisplay": "Wayland",
        "GdkX11Display": "X11",
        "GdkBroadwayDisplay": "Broadway",
    }.get(type(display).__name__, "")
    return SystemInformation(
        distribution=distribution,
        architecture=platform.machine(),
        python=platform.python_version(),
        gtk=library_version(Gtk),
        vte=vte,
        paramiko=paramiko_version,
        pygobject=getattr(gi, "__version__", "") or "",
        display=backend,
    )


def _close_on_escape(window: Gtk.Window) -> None:
    from gi.repository import Gdk, Gtk

    keys = Gtk.EventControllerKey()

    def key_pressed(_controller, keyval, _keycode, _state):
        if keyval == Gdk.KEY_Escape:
            window.close()
            return True
        return False

    keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", key_pressed)
    window.add_controller(keys)


def _build_system_window(parent: Gtk.Window, info: SystemInformation) -> Gtk.Window:
    from gi.repository import Gtk

    title = _("System information")
    window = Gtk.Window(
        application=parent.get_application(), transient_for=parent,
        destroy_with_parent=True, modal=True, resizable=False, title=title)
    window.set_titlebar(Gtk.HeaderBar(title_widget=Gtk.Label(label=title)))
    _close_on_escape(window)

    content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=16, margin_bottom=12, margin_start=20, margin_end=20)
    window.set_child(content)
    application = Gtk.Label(label=info.application, xalign=0)
    application.add_css_class("title-3")
    content.append(application)

    grid = Gtk.Grid(column_spacing=20, row_spacing=6)
    content.append(grid)
    for row, (name, value) in enumerate(info.rows()):
        label = Gtk.Label(label=name, xalign=0)
        label.add_css_class("dim-label")
        grid.attach(label, 0, row, 1, 1)
        grid.attach(Gtk.Label(label=value, xalign=0, selectable=True),
                    1, row, 1, 1)

    actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    content.append(actions)
    copy = Gtk.Button(label=_("Copy system information"), halign=Gtk.Align.CENTER)
    copy.set_name("copy-system-information")
    actions.append(copy)
    feedback = Gtk.Label()
    feedback.add_css_class("dim-label")
    actions.append(feedback)

    def copy_information(_button):
        window.get_clipboard().set(info.clipboard_text())
        message = _("System information copied.")
        feedback.set_text(message)
        feedback.announce(message, Gtk.AccessibleAnnouncementPriority.LOW)

    copy.connect("clicked", copy_information)
    window.set_focus(copy)
    return window


def install_about(parent: Gtk.Window, help_button: Gtk.Button,
                  distribution: str, paramiko_version: str) -> None:
    from gi.repository import Gtk

    about: Gtk.AboutDialog | None = None
    system: Gtk.Window | None = None

    def close_with_parent(_window):
        if about is not None:
            about.destroy()

    def show_about(_button):
        nonlocal about
        if about is not None:
            about.present()
            return

        theme = Gtk.IconTheme.get_for_display(parent.get_display())
        about = Gtk.AboutDialog(
            application=parent.get_application(), transient_for=parent,
            destroy_with_parent=True, modal=True, program_name=APP_NAME,
            version=__version__, authors=[AUTHOR], copyright=COPYRIGHT,
            license_type=Gtk.License.MIT_X11, website=WEBSITE,
            website_label=WEBSITE,
            comments=_("SSH and SFTP connection manager for Linux."))
        if theme.has_icon(APPLICATION_ID):
            about.set_logo_icon_name(APPLICATION_ID)

        info_label = _("System information")
        info_icon = ("computer-symbolic" if theme.has_icon("computer-symbolic")
                     else "dialog-information-symbolic")
        system_button = Gtk.Button(icon_name=info_icon, tooltip_text=info_label)
        system_button.set_name("show-system-information")
        system_button.update_property([Gtk.AccessibleProperty.LABEL], [info_label])
        about.get_titlebar().pack_start(system_button)

        def restore_system_focus(_window):
            system_button.grab_focus()
            return False

        def release_system(_window):
            nonlocal system
            system = None

        def show_system(_button):
            nonlocal system
            if system is not None:
                system.present()
                return
            info = collect_system_information(parent.get_display(), distribution, paramiko_version)
            system = _build_system_window(about, info)
            system.connect("close-request", restore_system_focus)
            system.connect("unrealize", release_system)
            system.present()

        def release(_window):
            nonlocal about
            if system is not None:
                system.destroy()
            about = None

        def restore_focus(_window):
            help_button.grab_focus()
            return False

        system_button.connect("clicked", show_system)
        about.connect("close-request", restore_focus)
        about.connect("unrealize", release)
        _close_on_escape(about)
        about.present()

    help_button.connect("clicked", show_about)
    parent.connect("unrealize", close_with_parent)
