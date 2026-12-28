"""State colours for light and dark palettes. Colour always comes with a word or a sign, never alone."""

from __future__ import annotations

from PySide6.QtGui import QColor, QPalette

# tone: (light text, light fill, dark text, dark fill)
TONES = {
    "danger": ("#9b1c1c", "#fbe3e3", "#ffb4ae", "#4d2020"),
    "warn": ("#774700", "#fcebc9", "#ffd083", "#463410"),
    "ok": ("#1c6033", "#dcf2e2", "#97ddab", "#1d3d29"),
    "info": ("#1a4f9c", "#dee9fb", "#abccff", "#1f3657"),
    "security": ("#5b2c91", "#ebe1f8", "#d6bdff", "#3b2a53"),
    "neutral": ("#474c54", "#e6e8eb", "#ccd1d8", "#3f434a"),
}
DIFF = {"+": ("#dcf5e2", "#1c3a27"), "-": ("#fde4e4", "#4a2323"), "@": ("#e3ebf8", "#263650"), "=": ("#cfd4dc", "#50565f")}


def is_dark(palette: QPalette) -> bool:
    return palette.color(QPalette.ColorRole.Base).lightnessF() < 0.5


def tone(palette: QPalette, name: str) -> tuple[QColor, QColor]:
    """(text, fill)"""
    row = TONES[name]
    return (QColor(row[2]), QColor(row[3])) if is_dark(palette) else (QColor(row[0]), QColor(row[1]))


def diff_fill(palette: QPalette, first: str) -> QColor | None:
    pair = DIFF.get(first)
    return QColor(pair[is_dark(palette)]) if pair else None


def _mix(a: QColor, b: QColor, share: float) -> QColor:
    return QColor.fromRgbF(*(x * share + y * (1 - share) for x, y in zip(a.getRgbF()[:3], b.getRgbF()[:3])))


def dim(palette: QPalette) -> QColor:
    """Secondary text: quieter than the main one, still above 4.5:1."""
    group = QPalette.ColorGroup.Active  # a list header is a disabled item, but not disabled text
    return _mix(palette.color(group, QPalette.ColorRole.Text), palette.color(group, QPalette.ColorRole.Base), 0.68)


def line(palette: QPalette) -> QColor:
    return _mix(palette.color(QPalette.ColorRole.Text), palette.color(QPalette.ColorRole.Window), 0.16)


def contrast(a: QColor, b: QColor) -> float:
    def luminance(c: QColor) -> float:
        parts = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in c.getRgbF()[:3]]
        return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2]

    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)
