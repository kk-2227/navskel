UI_SCALE_PRESETS = (100, 115, 130, 150, 175, 200)
DEFAULT_UI_SCALE = 115

_current = DEFAULT_UI_SCALE


def normalize_ui_scale(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_UI_SCALE
    return value if value in UI_SCALE_PRESETS else DEFAULT_UI_SCALE


def set_scale(percent) -> int:
    global _current
    _current = normalize_ui_scale(percent)
    return _current


def current_scale() -> int:
    return _current


def factor() -> float:
    return _current / 100.0


def px(value: float) -> int:
    return max(1, int(round(float(value) * _current / 100.0)))
