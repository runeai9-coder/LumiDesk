"""
ui/theme.py
===========
Shared visual system for Water Flow: dark-glass styling, amber/leaf accents,
fonts, icons, shadows, and small animation helpers.

The module is safe to import before a ``QApplication`` exists; functions that
need the GUI objects or font database degrade to sensible defaults.
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from PySide6.QtCore import QEasingCurve, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QGraphicsOpacityEffect, QWidget

try:
    import qtawesome as qta  # type: ignore
except Exception:  # pragma: no cover - qtawesome is in requirements, fallback below
    qta = None  # type: ignore[assignment]


AMBER = "#E8A33D"
AMBER_DEEP = "#B97A24"
LEAF = "#7FB069"
LEAF_DEEP = "#4F7D3A"
VIOLET = "#8B93F8"
RED = "#E35D5D"
TEAL = "#56CCF2"

_ROLE_COLORS = {
    "orchestrator": AMBER,
    "coder": LEAF,
    "backup": VIOLET,
    "vision": TEAL,
}

_STATE_COLORS = {
    "IDLE": "#6B5638",
    "LOADING": AMBER,
    "SWITCHING": AMBER,
    "ORCHESTRATOR_ACTIVE": AMBER,
    "CODER_ACTIVE": LEAF,
    "BACKUP_ACTIVE": VIOLET,
    "VISION_ACTIVE": TEAL,
    "ERROR": RED,
}

_THEMES: Dict[str, Dict[str, str]] = {
    "dark": {
        "window": "#15100B",
        "panel": "rgba(34, 26, 18, 0.92)",
        "panel_solid": "#221A12",
        "panel_alt": "rgba(52, 40, 26, 0.94)",
        "border": "rgba(232, 163, 61, 0.28)",
        "border_soft": "rgba(255, 246, 232, 0.12)",
        "text": "#FFF6E8",
        "text_dim": "#CBB99E",
        "input": "rgba(20, 15, 10, 0.92)",
        "button": "rgba(62, 47, 29, 0.95)",
        "button_hover": "rgba(88, 65, 38, 0.98)",
        "selection": "rgba(232, 163, 61, 0.35)",
    },
    "light": {
        "window": "#F4EFE6",
        "panel": "rgba(255, 252, 246, 0.94)",
        "panel_solid": "#FFFCF6",
        "panel_alt": "rgba(244, 235, 220, 0.96)",
        "border": "rgba(185, 122, 36, 0.35)",
        "border_soft": "rgba(58, 42, 18, 0.14)",
        "text": "#2A1D0E",
        "text_dim": "#6E5A3E",
        "input": "rgba(255, 255, 255, 0.96)",
        "button": "rgba(238, 222, 196, 0.98)",
        "button_hover": "rgba(232, 163, 61, 0.28)",
        "selection": "rgba(232, 163, 61, 0.30)",
    },
    "amber": {
        "window": "#241708",
        "panel": "rgba(54, 36, 14, 0.94)",
        "panel_solid": "#36240E",
        "panel_alt": "rgba(78, 52, 20, 0.96)",
        "border": "rgba(232, 163, 61, 0.55)",
        "border_soft": "rgba(255, 220, 160, 0.20)",
        "text": "#FFF1D6",
        "text_dim": "#E3C18F",
        "input": "rgba(31, 20, 7, 0.95)",
        "button": "rgba(92, 62, 24, 0.98)",
        "button_hover": "rgba(122, 82, 30, 1.0)",
        "selection": "rgba(232, 163, 61, 0.45)",
    },
}


def normalize_theme(theme: Optional[str]) -> str:
    value = str(theme or "dark").lower()
    return value if value in _THEMES else "dark"


def role_color(slot: Optional[str]) -> QColor:
    return QColor(_ROLE_COLORS.get(str(slot or "").lower(), AMBER))


def state_color(state: str) -> QColor:
    return QColor(_STATE_COLORS.get(str(state or "IDLE").upper(), _STATE_COLORS["IDLE"]))


def preferred_font_family() -> str:
    candidates = ("Inter", "Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI")
    try:
        families = set(QFontDatabase.families())
    except Exception:
        return candidates[-1]
    for candidate in candidates:
        if candidate in families:
            return candidate
    return candidates[-1]


def app_font(point_size: int = 13, bold: bool = False) -> QFont:
    font = QFont(preferred_font_family())
    font.setPointSize(point_size)
    font.setBold(bool(bold))
    return font


def build_stylesheet(theme: str = "dark") -> str:
    """Return the application-wide Qt stylesheet for one theme."""

    palette = _THEMES[normalize_theme(theme)]
    return f"""
* {{
    font-family: "{preferred_font_family()}";
    font-size: 13px;
    color: {palette['text']};
}}
QWidget {{
    background-color: {palette['window']};
    color: {palette['text']};
}}
QWidget#GlassPanel, QFrame#GlassPanel, QFrame#Card {{
    background-color: {palette['panel']};
    border: 1px solid {palette['border']};
    border-radius: 16px;
}}
QLabel#Heading {{
    font-size: 22px;
    font-weight: 700;
    color: {palette['text']};
}}
QLabel#Subheading {{
    font-size: 16px;
    font-weight: 700;
    color: {palette['text']};
}}
QLabel#Dim {{
    color: {palette['text_dim']};
}}
QPushButton {{
    background-color: {palette['button']};
    border: 1px solid {palette['border_soft']};
    border-radius: 10px;
    padding: 7px 12px;
    min-height: 22px;
}}
QPushButton:hover {{
    background-color: {palette['button_hover']};
    border-color: {palette['border']};
}}
QPushButton:pressed {{
    padding-top: 8px;
    padding-bottom: 6px;
}}
QPushButton#Primary {{
    background-color: {AMBER};
    color: #1C140A;
    border-color: {AMBER_DEEP};
    font-weight: 700;
}}
QPushButton#Primary:hover {{
    background-color: #F2B45C;
}}
QPushButton#Danger {{
    background-color: #7A2730;
    color: #FFF1F1;
    border-color: rgba(227, 93, 93, 0.6);
}}
QPushButton:disabled {{
    color: {palette['text_dim']};
    background-color: rgba(120, 110, 95, 0.18);
}}
QLineEdit, QTextEdit, QComboBox, QPlainTextEdit {{
    background-color: {palette['input']};
    border: 1px solid {palette['border_soft']};
    border-radius: 10px;
    padding: 7px 10px;
    selection-background-color: {palette['selection']};
}}
QLineEdit:focus, QTextEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: 1px solid {AMBER};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox QAbstractItemView {{
    background-color: {palette['panel_solid']};
    border: 1px solid {palette['border']};
    selection-background-color: {palette['selection']};
}}
QListWidget, QListView {{
    background-color: transparent;
    border: none;
    outline: none;
}}
QListWidget::item, QListView::item {{
    border-radius: 10px;
    padding: 7px 9px;
}}
QListWidget::item:selected, QListView::item:selected {{
    background-color: {palette['selection']};
}}
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {palette['border']};
    border-radius: 5px;
    min-height: 28px;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}
QScrollBar::handle:horizontal {{
    background: {palette['border']};
    border-radius: 5px;
    min-width: 28px;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}
QToolTip {{
    background-color: {palette['panel_solid']};
    color: {palette['text']};
    border: 1px solid {palette['border']};
    border-radius: 8px;
    padding: 6px 8px;
}}
QMenu {{
    background-color: {palette['panel_solid']};
    border: 1px solid {palette['border']};
    border-radius: 12px;
    padding: 6px;
}}
QMenu::item {{
    border-radius: 8px;
    padding: 7px 28px 7px 12px;
}}
QMenu::item:selected {{
    background-color: {palette['selection']};
}}
QMenu::separator {{
    height: 1px;
    background: {palette['border_soft']};
    margin: 5px 8px;
}}
QDialog {{
    background-color: {palette['window']};
}}
QProgressBar {{
    border: 1px solid {palette['border_soft']};
    border-radius: 7px;
    background-color: {palette['input']};
    text-align: center;
}}
QProgressBar::chunk {{
    background-color: {AMBER};
    border-radius: 6px;
}}
""".strip()


def apply_theme(target, theme: str = "dark") -> None:
    """Apply the stylesheet/font to a widget or QApplication-like object."""

    try:
        target.setStyleSheet(build_stylesheet(theme))
    except Exception:
        pass
    try:
        target.setFont(app_font(13))
    except Exception:
        pass


def add_shadow(
    widget: QWidget,
    blur_radius: int = 28,
    offset: Tuple[int, int] = (0, 8),
    alpha: int = 110,
) -> QGraphicsDropShadowEffect:
    effect = QGraphicsDropShadowEffect(widget)
    color = QColor(0, 0, 0)
    color.setAlpha(max(0, min(255, int(alpha))))
    effect.setColor(color)
    effect.setBlurRadius(int(blur_radius))
    effect.setOffset(int(offset[0]), int(offset[1]))
    widget.setGraphicsEffect(effect)
    return effect


def animate_fade(widget: QWidget, duration_ms: int = 190) -> None:
    """Fade a widget in.  Note: uses the graphics-effect slot."""

    from PySide6.QtCore import QPropertyAnimation

    effect = QGraphicsOpacityEffect(widget)
    effect.setOpacity(0.0)
    widget.setGraphicsEffect(effect)
    animation = QPropertyAnimation(effect, b"opacity", widget)
    animation.setDuration(max(60, int(duration_ms)))
    animation.setStartValue(0.0)
    animation.setEndValue(1.0)
    animation.setEasingCurve(QEasingCurve.OutCubic)
    animation.start()
    # Keep a Python reference so the animation object is not collected early.
    widget._waterflow_fade_animation = animation  # type: ignore[attr-defined]


_ICON_ALIASES = {
    "home": "mdi.home-variant",
    "ember": "mdi.fire",
    "models": "mdi.cube-outline",
    "notes": "mdi.note-outline",
    "history": "mdi.history",
    "skills": "mdi.cogs",
    "settings": "mdi.cog-outline",
    "stop": "mdi.stop-circle-outline",
    "send": "mdi.send",
    "mic": "mdi.microphone-outline",
    "search": "mdi.magnify",
    "folder": "mdi.folder-open-outline",
    "refresh": "mdi.refresh",
    "close": "mdi.close",
    "check": "mdi.check",
    "warning": "mdi.alert-outline",
    "play": "mdi.play-circle-outline",
    "download": "mdi.download-outline",
    "blender": "mdi.cube-scan",
    "shield": "mdi.shield-check-outline",
    "info": "mdi.information-outline",
}


def _fallback_icon(label: str, color: Optional[str], size: int) -> QIcon:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setBrush(QColor(color or AMBER))
    painter.setPen(Qt.NoPen)
    painter.drawRoundedRect(QRectF(2, 2, size - 4, size - 4), 7, 7)
    painter.setPen(QColor("#1C140A"))
    font = QFont(preferred_font_family(), max(9, size // 2))
    font.setBold(True)
    painter.setFont(font)
    letter = (label.strip()[:1].upper() or "?")
    painter.drawText(pixmap.rect(), Qt.AlignCenter, letter)
    painter.end()
    return QIcon(pixmap)


def app_icon(
    name: str,
    size: int = 22,
    color: Optional[str] = None,
) -> QIcon:
    """Return a consistent icon by semantic name (QtAwesome with fallback)."""

    icon_color = color or AMBER
    qtawesome_name = _ICON_ALIASES.get(str(name).lower(), str(name))
    if qta is not None:
        try:
            return qta.icon(qtawesome_name, color=icon_color, size=size)  # type: ignore[misc]
        except Exception:
            pass
    return _fallback_icon(str(name), icon_color, max(16, int(size)))


def make_ember_icon(size: int = 256) -> QIcon:
    """Draw the amber leaf/ember orb used for the app and tray icons."""

    size = max(16, int(size))
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)

    gradient = QLinearGradient(0, 0, size, size)
    gradient.setColorAt(0.0, QColor("#F2B45C"))
    gradient.setColorAt(0.55, QColor(AMBER))
    gradient.setColorAt(1.0, QColor(AMBER_DEEP))
    painter.setBrush(gradient)
    painter.setPen(Qt.NoPen)
    margin = max(2, size // 16)
    painter.drawEllipse(margin, margin, size - margin * 2, size - margin * 2)

    painter.setPen(QColor("#1C140A"))
    font = QFont(preferred_font_family(), max(10, size // 3))
    font.setBold(True)
    painter.setFont(font)
    painter.drawText(pixmap.rect(), Qt.AlignCenter, "🍁")
    painter.end()
    return QIcon(pixmap)


def centered_on_screen(widget: QWidget, screen=None) -> QPoint:
    """Return a top-center position for ``widget`` on the primary screen."""

    from PySide6.QtWidgets import QApplication

    target_screen = screen or QApplication.primaryScreen()
    if target_screen is None:
        return QPoint(0, 0)
    geometry = target_screen.availableGeometry()
    return QPoint(
        geometry.x() + max(0, (geometry.width() - widget.width()) // 2),
        geometry.y() + 12,
    )
