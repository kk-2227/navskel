import gettext as _gettext
import locale
import os
from pathlib import Path

from navskel.identity import DOMAIN, LANG_ENV

def _locale_dir(package_dir: Path) -> Path:
    checkout_locale = package_dir.parents[1] / "locale"
    if package_dir.parent.name == "src" and checkout_locale.is_dir():
        return checkout_locale
    return Path("/usr/share/locale")


LOCALE_DIR = _locale_dir(Path(__file__).resolve().parent)
_LOCALES = {
    "en": "en_US.UTF-8",
    "ru": "ru_RU.UTF-8",
}
_STARTUP_LOCALE = {
    name: os.environ.get(name) for name in ("LANGUAGE", "LC_MESSAGES")
}
_translation = _gettext.NullTranslations()
_language = "en"


def activate_language(language: str) -> None:
    global _translation, _language
    if language == "ru":
        _translation = _gettext.translation(
            DOMAIN, localedir=LOCALE_DIR, languages=["ru"], fallback=True)
    else:
        _translation = _gettext.NullTranslations()
        language = "en"
    _language = language


def current_language() -> str:
    return _language


def configure_language(environ=None, language=None) -> str:
    target = os.environ if environ is None else environ
    if language is None:
        language = "ru" if target.get(LANG_ENV) == "ru" else "en"
    target["LANGUAGE"] = language
    target["LC_MESSAGES"] = _LOCALES[language]
    activate_language(language)
    return language


def restore_startup_locale(environ: dict) -> None:
    for name, value in _STARTUP_LOCALE.items():
        environ[name] = "" if value is None else value


def apply_native_message_locale() -> None:
    try:
        locale.setlocale(locale.LC_MESSAGES, _LOCALES[_language])
    except locale.Error:
        pass


def gettext(message: str) -> str:
    return _translation.gettext(message)


def ngettext(singular: str, plural: str, number: int) -> str:
    return _translation.ngettext(singular, plural, number)


def pgettext(context: str, message: str) -> str:
    return _translation.pgettext(context, message)


_ = gettext
