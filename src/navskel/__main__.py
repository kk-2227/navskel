import sys

from navskel.i18n import configure_language
from navskel.identity import APP_DIR_NAME


def main(argv=None) -> int:
    from navskel.settings import load_startup_settings

    settings = load_startup_settings()
    configure_language(language=settings.language)
    from navskel.ui.app import main as app_main

    return app_main(argv, ui_settings=settings)


if __name__ == "__main__":
    sys.exit(main([APP_DIR_NAME, *sys.argv[1:]]))
