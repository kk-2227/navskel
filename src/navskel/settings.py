import json
import os
import sqlite3
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from navskel.identity import LANG_ENV

THEMES = ("system", "light", "dark")
TERMINAL_THEMES = ("dark", "follow")
LANGUAGES = ("en", "ru")
UI_SCALE_PRESETS = (100, 115, 130, 150, 175, 200)
DEFAULT_UI_SCALE = 115


def normalize_ui_scale(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_UI_SCALE
    return value if value in UI_SCALE_PRESETS else DEFAULT_UI_SCALE
_MAX_GEOMETRY = 16384
TERMINAL_FONT_MAX_LENGTH = 200
TERMINAL_FONT_MIN_PT = 6
TERMINAL_FONT_MAX_PT = 72
MAX_EXPANDED_FOLDERS = 5000

# Each settings writer owns its own keys so unrelated values survive a save.
UI_REQUIRED_KEYS = (
    "theme", "language", "window_width", "window_height",
    "hpane_position", "vpane_position", "bottom_position",
    "sftp_visible", "ui_scale",
)
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
UI_OPTIONAL_KEYS = ("terminal_theme", "terminal_font", "expanded_folders",
                    "logging_enabled", "logging_level")
UI_SETTING_KEYS = frozenset(UI_REQUIRED_KEYS + UI_OPTIONAL_KEYS)
LAYOUT_KEYS = frozenset(("window_width", "window_height", "hpane_position",
                         "vpane_position", "bottom_position", "sftp_visible",
                         "expanded_folders"))
EDITOR_SETTING_PREFIX = "editor_"

_SECRET_KEY_PARTS = (
    "password", "passphrase", "secret", "token", "credential",
    "private_key", "privatekey", "api_key",
)


def is_secret_setting_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.casefold()
    return any(part in lowered for part in _SECRET_KEY_PARTS)


def normalize_terminal_font(value):
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > TERMINAL_FONT_MAX_LENGTH:
        return None
    try:
        import gi

        gi.require_version("Pango", "1.0")
        from gi.repository import Pango

        desc = Pango.FontDescription.from_string(value)
    except Exception:
        return None
    if desc.get_size_is_absolute():
        return None
    points = desc.get_size() / Pango.SCALE
    if not TERMINAL_FONT_MIN_PT <= points <= TERMINAL_FONT_MAX_PT:
        return None
    return value


def _parse_expanded_folders(value):
    if not isinstance(value, str) or not value.strip():
        return ()
    try:
        items = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return ()
    if not isinstance(items, list) \
            or any(not isinstance(item, str) or not item for item in items):
        return ()
    result = []
    seen = set()
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
        if len(result) >= MAX_EXPANDED_FOLDERS:
            break
    return tuple(result)


@dataclass(frozen=True)
class UiSettings:
    theme: str = "system"
    language: str = "en"
    window_width: int = 1280
    window_height: int = 800
    hpane_position: int = 224
    vpane_position: int = 336
    bottom_position: int = 265
    sftp_visible: bool = False
    terminal_theme: str = "dark"
    terminal_font: str | None = None
    expanded_folders: tuple = ()
    ui_scale: int = DEFAULT_UI_SCALE
    logging_enabled: bool = False
    logging_level: str = "INFO"
    _source: Literal["explicit", "startup", "fallback"] = field(
        default="explicit", compare=False, repr=False)

    def __post_init__(self):
        if not isinstance(self.logging_enabled, bool) or self.logging_level not in LOG_LEVELS:
            raise ValueError("logging: invalid value")
        if self.theme not in THEMES:
            raise ValueError("theme: invalid value")
        if self.language not in LANGUAGES:
            raise ValueError("language: invalid value")
        for name in ("window_width", "window_height"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 1 <= value <= _MAX_GEOMETRY:
                raise ValueError(f"{name}: invalid value")
        for name in ("hpane_position", "vpane_position", "bottom_position"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 0 <= value <= _MAX_GEOMETRY:
                raise ValueError(f"{name}: invalid value")
        if not isinstance(self.sftp_visible, bool):
            raise ValueError("sftp_visible: invalid value")
        if self.terminal_theme not in TERMINAL_THEMES:
            raise ValueError("terminal_theme: invalid value")
        if self.terminal_font is not None \
                and (not isinstance(self.terminal_font, str)
                     or not self.terminal_font
                     or len(self.terminal_font) > TERMINAL_FONT_MAX_LENGTH):
            raise ValueError("terminal_font: invalid value")
        if isinstance(self.ui_scale, bool) or not isinstance(self.ui_scale, int) \
                or self.ui_scale not in UI_SCALE_PRESETS:
            raise ValueError("ui_scale: invalid value")
        if not isinstance(self.expanded_folders, tuple) \
                or len(self.expanded_folders) > MAX_EXPANDED_FOLDERS \
                or any(not isinstance(item, str) or not item
                       for item in self.expanded_folders):
            raise ValueError("expanded_folders: invalid value")

    def to_mapping(self) -> dict[str, str]:
        mapping = {
            "theme": self.theme,
            "language": self.language,
            "window_width": str(self.window_width),
            "window_height": str(self.window_height),
            "hpane_position": str(self.hpane_position),
            "vpane_position": str(self.vpane_position),
            "bottom_position": str(self.bottom_position),
            "sftp_visible": "1" if self.sftp_visible else "0",
            "ui_scale": str(self.ui_scale),
        }
        if self.logging_enabled or self.logging_level != "INFO":
            mapping["logging_enabled"] = "1" if self.logging_enabled else "0"
            mapping["logging_level"] = self.logging_level
        if self.terminal_theme != "dark":
            mapping["terminal_theme"] = self.terminal_theme
        if self.terminal_font is not None:
            mapping["terminal_font"] = self.terminal_font
        if self.expanded_folders:
            mapping["expanded_folders"] = json.dumps(
                list(self.expanded_folders))
        return mapping

    @classmethod
    def from_mapping(cls, values: dict[str, str]) -> "UiSettings":
        current = cls()
        converted = dict(current.to_mapping())
        level = values.get("logging_level")
        converted["logging_level"] = level if level in LOG_LEVELS else "INFO"
        converted["logging_enabled"] = level in LOG_LEVELS and values.get("logging_enabled") == "1"
        for key in UI_REQUIRED_KEYS:
            if key in values:
                converted[key] = values[key]
        converted["terminal_theme"] = values.get("terminal_theme", "dark")
        converted["terminal_font"] = normalize_terminal_font(
            values.get("terminal_font"))
        converted["expanded_folders"] = _parse_expanded_folders(
            values.get("expanded_folders"))
        for key in ("window_width", "window_height", "hpane_position",
                    "vpane_position", "bottom_position"):
            converted[key] = int(converted[key])
        if converted["sftp_visible"] not in ("0", "1"):
            raise ValueError("sftp_visible: invalid value")
        converted["sftp_visible"] = converted["sftp_visible"] == "1"
        try:
            converted["ui_scale"] = int(converted["ui_scale"])
        except (TypeError, ValueError):
            converted["ui_scale"] = DEFAULT_UI_SCALE
        converted["ui_scale"] = normalize_ui_scale(converted["ui_scale"])
        return cls(**converted)


def load_ui_settings(storage) -> UiSettings:
    return UiSettings.from_mapping(storage.get_settings())


def save_ui_settings(storage, settings: UiSettings) -> None:
    if not isinstance(settings, UiSettings):
        raise TypeError("settings: expected UiSettings")
    storage.replace_owner_settings("ui", settings.to_mapping())


def save_ui_changes(storage, settings: UiSettings, previous: UiSettings | None,
                    *, logging_edits: frozenset[str] = frozenset()) -> None:
    if previous is None:
        if settings._source == "fallback":
            return
        keys = LAYOUT_KEYS
        if settings._source == "explicit" and not storage.get_settings().keys() - {"ui_scale"}:
            keys = UI_SETTING_KEYS
    else:
        keys = frozenset(k for k in UI_SETTING_KEYS - LAYOUT_KEYS
                         if getattr(settings, k) != getattr(previous, k))
        if previous._source == "explicit":
            keys = keys | {"theme", "language", "terminal_theme", "terminal_font", "ui_scale"}
        logging_keys = {"logging_enabled", "logging_level"}
        if previous._source == "fallback":
            keys = keys | (logging_keys & logging_edits)
        if keys & logging_keys:
            if previous._source == "fallback":
                stored = storage.get_settings()
                verified = UiSettings.from_mapping({
                    k: v for k, v in stored.items() if k in logging_keys})
                settings = replace(settings, **{
                    k: getattr(verified, k) for k in logging_keys - keys})
            keys = keys | logging_keys
    if keys:
        storage.replace_owner_settings("ui", {
            k: v for k, v in settings.to_mapping().items() if k in keys}, ui_keys=keys)


def load_editor_settings(storage) -> dict[str, str]:
    return {k: v for k, v in storage.get_settings().items()
            if k.startswith(EDITOR_SETTING_PREFIX)
            and not is_secret_setting_key(k)}


def save_editor_settings(storage, values: dict[str, str]) -> None:
    storage.replace_owner_settings("editor", values)


def load_startup_settings(path=None, environ=None) -> UiSettings:
    if path is None:
        from navskel.storage import default_database_path

        path = default_database_path()
    settings = UiSettings(_source="startup")
    conn = None
    try:
        Path(path).stat()
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.1)
        conn.execute("PRAGMA busy_timeout = 100")
        from navskel.storage import SCHEMA_VERSION, _parse_version_value

        version, = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = _parse_version_value(version)
        if version > SCHEMA_VERSION:
            raise ValueError("unsupported schema")
        if version >= 4:
            values = dict(conn.execute("SELECT key, value FROM settings"))
            for key in (*UI_REQUIRED_KEYS, "terminal_theme"):
                if key in values:
                    try:
                        UiSettings.from_mapping({key: values[key]})
                    except (ValueError, TypeError, OverflowError):
                        del values[key]
            settings = replace(UiSettings.from_mapping(values), _source="startup")
    except FileNotFoundError:
        pass
    except Exception:
        settings = UiSettings(_source="fallback")
    finally:
        if conn is not None:
            conn.close()
    env = os.environ if environ is None else environ
    if LANG_ENV in env:
        settings = replace(
            settings,
            language="ru" if env.get(LANG_ENV) == "ru" else "en")
    return settings
