import logging
import sys
import traceback

from navskel.i18n import _

_log = logging.getLogger("navskel.ui")


def log_failure(context: str, exc: BaseException | None = None) -> None:
    if exc is None:
        exc = sys.exc_info()[1]
    if exc is None:
        _log.error("%s", context)
        return
    stack = "\n".join(f"{frame.f_code.co_name}:{line}"
                      for frame, line in traceback.walk_tb(exc.__traceback__))
    _log.error("%s: %s\n%s", context, type(exc).__name__, stack.rstrip())

STATUS_READY = _("Ready")
