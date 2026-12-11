"""Colour themes (light / dark) and the application-wide stylesheet.

The look: a dark rounded navigation panel on the left, a rounded content card, soft accent colours,
pill-shaped buttons.  Nothing else in the UI hard-codes a colour: it asks this module.

* ``c("card")``                    the hex colour of a token in the current theme
* ``qss("color:{text_dim};")``     a stylesheet snippet with ``{token}`` placeholders filled in
* ``styled(widget, TEMPLATE)``     sets ``qss(TEMPLATE)`` on the widget and re-applies it when the theme changes
* ``on_change(callback)``          call ``callback()`` after a theme change (for colours computed at run time)
* ``set_theme("dark")``            switch the whole application; the choice is remembered

No widget code lives here, only strings, colours and the (tiny) change notifier.
"""
from __future__ import annotations

import os
import re
import tempfile
import weakref
from typing import Callable, Dict, List, Optional, Tuple

from PyQt5.QtCore import QObject, QSettings, pyqtSignal
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import QApplication

THEMES = ("light", "dark")
DEFAULT_THEME = "light"
_SETTINGS_KEY = "ui/theme"

# --------------------------------------------------------------------------
# Tokens.  Same names in both themes.
# --------------------------------------------------------------------------

_LIGHT: Dict[str, str] = {
    # the frame around everything, the navigation panel, the content card
    "outer": "#171A27", "sidebar": "#222538", "card": "#FFFFFF",
    "sidebar_text": "#EDEFFB", "sidebar_dim": "#8F94B3", "sidebar_hover": "#303451", "sidebar_card": "#2B2F4A",
    "frame_text": "#C9CCE3",                       # menu bar / status bar text on the outer frame
    # text and lines inside the card
    "text": "#1F2333", "text_dim": "#6B7089", "text_faint": "#9AA0B5", "border": "#E1E4EE", "border_strong": "#C9CEDD",
    "surface": "#F5F6FB", "surface_alt": "#ECEEF6", "input": "#FFFFFF",
    # accent (buttons, selection, focus)
    "accent": "#4C8DFF", "accent_hover": "#3A78EA", "accent_pressed": "#2E66D0", "accent_text": "#FFFFFF",
    "accent_soft": "#E4EEFF", "selection": "#D8E6FF", "selection_text": "#1F2333",
    # states
    "ok": "#1B9E5A", "ok_bg": "#E3F6EC", "ok_border": "#9ED9B9",
    "warn": "#B86E00", "warn_bg": "#FFF4DC", "warn_border": "#F0CF7A",
    "error": "#D63B4B", "error_bg": "#FDE8EA", "error_border": "#F2A6AE",
    "info": "#2F6FDB", "info_bg": "#E4EEFF", "info_border": "#A9C6F7",
    # state colours for text on the dark frame / navigation panel (dark in both themes)
    "ok_on_dark": "#4ADE95", "warn_on_dark": "#F2B84B", "error_on_dark": "#FF6B7A",
    "logo_bg": "#F2F4FB",
    # tables
    "header_bg": "#F0F2F8", "grid": "#E8EAF2", "row_alt": "#F8F9FD",
    # the four tile colours of the picture
    "tile_blue": "#4DA3FF", "tile_orange": "#FF8A65", "tile_yellow": "#FFC857", "tile_purple": "#A468F5",
    "shadow": "#10000000",
}

_DARK: Dict[str, str] = {
    "outer": "#0D0F17", "sidebar": "#141722", "card": "#1B1E2B",
    "sidebar_text": "#E8EAF6", "sidebar_dim": "#8087A6", "sidebar_hover": "#222639", "sidebar_card": "#1F2333",
    "frame_text": "#A7ABC4",
    "text": "#E7E9F4", "text_dim": "#9BA1BA", "text_faint": "#6E7490", "border": "#2B2F42", "border_strong": "#3A3F57",
    "surface": "#232736", "surface_alt": "#2A2F42", "input": "#161925",
    "accent": "#5B9BFF", "accent_hover": "#78AEFF", "accent_pressed": "#4685E8", "accent_text": "#0D1020",
    "accent_soft": "#26365A", "selection": "#2D4778", "selection_text": "#FFFFFF",
    "ok": "#4ADE95", "ok_bg": "#17352A", "ok_border": "#2C6B4F",
    "warn": "#F2B84B", "warn_bg": "#3A2F14", "warn_border": "#7A6228",
    "error": "#FF6B7A", "error_bg": "#3D1B21", "error_border": "#7D3640",
    "info": "#7FB0FF", "info_bg": "#1E2D4D", "info_border": "#3A5A94",
    "ok_on_dark": "#4ADE95", "warn_on_dark": "#F2B84B", "error_on_dark": "#FF6B7A",
    "logo_bg": "#E8EBF7",
    "header_bg": "#242839", "grid": "#2A2E40", "row_alt": "#1F2230",
    "tile_blue": "#4D93E8", "tile_orange": "#E8795A", "tile_yellow": "#E6B04A", "tile_purple": "#9358E0",
    "shadow": "#40000000",
}

_TOKENS: Dict[str, Dict[str, str]] = {"light": _LIGHT, "dark": _DARK}
assert set(_LIGHT) == set(_DARK), "both themes must define the same tokens"

_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")


class _Notifier(QObject):
    changed = pyqtSignal(str)


_notifier: Optional[_Notifier] = None
_current = DEFAULT_THEME
_styled: List[Tuple["weakref.ReferenceType", str]] = []
_callbacks: List[Callable[[], None]] = []


def _bus() -> _Notifier:
    global _notifier
    if _notifier is None:
        _notifier = _Notifier()
    return _notifier


# --------------------------------------------------------------------------
# Reading the theme
# --------------------------------------------------------------------------

def name() -> str:
    """'light' or 'dark'."""
    return _current


def is_dark() -> bool:
    return _current == "dark"


def tokens() -> Dict[str, str]:
    return dict(_TOKENS[_current])


def c(token: str) -> str:
    """Hex colour of ``token`` in the current theme (KeyError for an unknown token)."""
    return _TOKENS[_current][token]


def qcolor(token: str) -> QColor:
    return QColor(c(token))


_check_icons: Dict[str, str] = {}


def _check_icon() -> str:
    """Path of a small tick PNG in the 'accent text' colour (a stylesheet check box has no native tick)."""
    theme = _current
    if theme not in _check_icons or not os.path.isfile(_check_icons[theme]):
        from PyQt5.QtCore import QPointF, Qt
        from PyQt5.QtGui import QImage, QPainter, QPen
        image = QImage(32, 32, QImage.Format_ARGB32)
        image.fill(Qt.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.Antialiasing)
        pen = QPen(qcolor("accent_text"), 4.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline(QPointF(8, 17), QPointF(14, 23), QPointF(24, 10))
        painter.end()
        folder = os.path.join(tempfile.gettempdir(), "can_tool_theme")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"check_{theme}.png")
        image.save(path)
        _check_icons[theme] = path.replace("\\", "/")
    return _check_icons[theme]


def qss(template: str) -> str:
    """``template`` with every ``{token}`` replaced by its colour in the current theme."""
    table = _TOKENS[_current]

    def fill(match):
        key = match.group(1)
        return _check_icon() if key == "check_icon" else table[key]
    return _PLACEHOLDER.sub(fill, template)


def styled(widget, template: str) -> None:
    """Style ``widget`` with ``template`` now and again whenever the theme changes."""
    widget.setStyleSheet(qss(template))
    _styled[:] = [(ref, tpl) for ref, tpl in _styled if ref() is not None and ref() is not widget]
    _styled.append((weakref.ref(widget), template))


def on_change(callback: Callable[[], None]) -> None:
    """Run ``callback()`` after every theme change (use for colours that are computed at run time)."""
    _callbacks.append(callback)


def changed_signal():
    return _bus().changed


# --------------------------------------------------------------------------
# Switching
# --------------------------------------------------------------------------

def saved_theme() -> str:
    value = str(QSettings("CAN_Tool", "CAN_Tool").value(_SETTINGS_KEY, DEFAULT_THEME))
    return value if value in THEMES else DEFAULT_THEME


def set_theme(theme: str, app: Optional[QApplication] = None, persist: bool = True) -> None:
    """Switch the whole application to ``theme`` ('light' or 'dark')."""
    global _current
    if theme not in THEMES:
        raise ValueError(f"unknown theme {theme!r} (use one of {THEMES})")
    _current = theme
    app = app or QApplication.instance()
    if app is not None:
        app.setPalette(palette())
        app.setStyleSheet(global_qss())
    if persist:
        QSettings("CAN_Tool", "CAN_Tool").setValue(_SETTINGS_KEY, theme)
    live: List[Tuple["weakref.ReferenceType", str]] = []
    for ref, template in _styled:
        widget = ref()
        if widget is None:
            continue
        try:
            widget.setStyleSheet(qss(template))
        except RuntimeError:                  # the Qt object is gone (a closed dialog still referenced from Python)
            continue
        live.append((ref, template))
    _styled[:] = live
    for callback in list(_callbacks):
        try:
            callback()
        except RuntimeError:                  # a Qt object the callback touches is already deleted
            pass
    _bus().changed.emit(theme)


def toggle(app: Optional[QApplication] = None) -> str:
    set_theme("light" if _current == "dark" else "dark", app)
    return _current


def palette() -> QPalette:
    """A palette so that natively drawn parts (check marks, arrows ...) follow the theme."""
    p = QPalette()
    roles = {
        QPalette.Window: "card", QPalette.WindowText: "text", QPalette.Base: "input",
        QPalette.AlternateBase: "row_alt", QPalette.Text: "text", QPalette.Button: "surface",
        QPalette.ButtonText: "text", QPalette.ToolTipBase: "sidebar", QPalette.ToolTipText: "sidebar_text",
        QPalette.Highlight: "selection", QPalette.HighlightedText: "selection_text",
        QPalette.Link: "info", QPalette.BrightText: "error",
    }
    for role, token in roles.items():
        p.setColor(role, qcolor(token))
    p.setColor(QPalette.PlaceholderText, qcolor("text_faint"))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, qcolor("text_faint"))
    return p


# --------------------------------------------------------------------------
# The application-wide stylesheet
# --------------------------------------------------------------------------

_GLOBAL = """
QMainWindow, QDialog { background: {card}; }
QWidget#shell { background: {outer}; }
QFrame#card { background: {card}; border-radius: 16px; }
QFrame#sidebar { background: {sidebar}; border-radius: 16px; }
QLabel { background: transparent; }
QToolTip { background: {sidebar}; color: {sidebar_text}; border: 1px solid {border_strong}; padding: 4px 6px; }

/* menu bar and status bar sit on the outer frame */
QMenuBar { background: {outer}; color: {frame_text}; padding: 2px 8px; }
QMenuBar::item { background: transparent; padding: 4px 10px; border-radius: 6px; }
QMenuBar::item:selected { background: {sidebar_hover}; color: {sidebar_text}; }
QMenu { background: {card}; color: {text}; border: 1px solid {border_strong}; border-radius: 10px; padding: 6px; }
QMenu::item { padding: 6px 22px 6px 14px; border-radius: 6px; }
QMenu::item:selected { background: {accent_soft}; color: {text}; }
QMenu::item:disabled { color: {text_faint}; }
QMenu::separator { height: 1px; background: {border}; margin: 5px 8px; }
QStatusBar { background: {outer}; color: {frame_text}; }
QStatusBar QLabel { color: {frame_text}; }
QStatusBar::item { border: none; }

/* group boxes are small cards */
QGroupBox { background: transparent; border: 1px solid {border}; border-radius: 12px; margin-top: 12px; padding: 12px 8px 8px 8px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top left; left: 14px; padding: 0 6px; color: {text_dim}; background: {card}; }

/* buttons: pills */
QPushButton { background: {surface}; color: {text}; border: 1px solid {border_strong}; border-radius: 14px; padding: 4px 8px; min-height: 18px; }
QPushButton:hover { background: {accent_soft}; border-color: {accent}; }
QPushButton:pressed { background: {border}; }
QPushButton:disabled { color: {text_faint}; background: {surface}; border-color: {border}; }
QPushButton:default, QPushButton[primary="true"] { background: {accent}; color: {accent_text}; border: 1px solid {accent}; font-weight: 600; }
QPushButton:default:hover, QPushButton[primary="true"]:hover { background: {accent_hover}; border-color: {accent_hover}; }
QPushButton:default:pressed, QPushButton[primary="true"]:pressed { background: {accent_pressed}; }
QPushButton:default:disabled, QPushButton[primary="true"]:disabled { background: {surface_alt}; color: {text_faint}; border-color: {border}; }
QPushButton[compact="true"] { padding: 1px 6px; min-height: 0; border-radius: 10px; margin: 2px 6px; }
QPushButton[danger="true"] { color: {error}; border-color: {error_border}; background: {error_bg}; }

QToolBar { background: transparent; border: none; spacing: 6px; padding: 0; }
QToolBar::separator { background: {border}; width: 1px; margin: 6px 6px; }
QToolButton { background: {surface}; color: {text}; border: 1px solid {border}; border-radius: 14px; padding: 5px 14px; }
QToolButton:hover { background: {accent_soft}; border-color: {accent}; }
QToolButton:pressed { background: {border}; }
QToolButton:checked { background: {accent}; color: {accent_text}; border-color: {accent}; }
QToolButton:disabled { color: {text_faint}; background: transparent; border-color: transparent; }

/* inputs */
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit {
    background: {input}; color: {text}; border: 1px solid {border_strong}; border-radius: 8px; padding: 3px 5px;
    selection-background-color: {selection}; selection-color: {selection_text}; }
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus { border: 1px solid {accent}; }
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled, QTextEdit:disabled, QPlainTextEdit:disabled { color: {text_faint}; background: {surface}; }
QComboBox { padding-right: 24px; }
QComboBox[compact="true"] { padding: 1px 4px; padding-right: 22px; min-height: 0; border-radius: 10px; margin: 2px 6px; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox QAbstractItemView { background: {card}; color: {text}; border: 1px solid {border_strong}; border-radius: 8px; selection-background-color: {accent_soft}; selection-color: {text}; outline: none; }
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button { width: 16px; border: none; background: transparent; }
QCheckBox, QRadioButton { spacing: 8px; background: transparent; }
QCheckBox::indicator { width: 16px; height: 16px; border-radius: 5px; border: 1px solid {border_strong}; background: {input}; }
QCheckBox::indicator:checked { background: {accent}; border-color: {accent}; image: url({check_icon}); }
QCheckBox::indicator:disabled { background: {surface}; }

/* tables and trees */
QTableView, QTreeView, QListView, QTableWidget, QTreeWidget, QListWidget {
    background: {input}; alternate-background-color: {row_alt}; color: {text}; gridline-color: {grid};
    border: 1px solid {border}; border-radius: 10px; selection-background-color: {selection}; selection-color: {selection_text}; outline: none; }
QHeaderView::section { background: {header_bg}; color: {text_dim}; border: none; border-right: 1px solid {border}; border-bottom: 1px solid {border}; padding: 5px 8px; font-weight: 600; }
QTableCornerButton::section { background: {header_bg}; border: none; }

/* scroll bars: slim and rounded */
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: {border_strong}; border-radius: 4px; min-height: 28px; }
QScrollBar::handle:horizontal { background: {border_strong}; border-radius: 4px; min-width: 28px; }
QScrollBar::handle:hover { background: {text_faint}; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

/* tabs (inside pages, e.g. the UDS panel) */
QTabWidget::pane { border: 1px solid {border}; border-radius: 10px; top: -1px; background: {card}; }
QTabBar::tab { background: transparent; color: {text_dim}; padding: 6px 14px; margin-right: 2px; border-radius: 10px; }
QTabBar::tab:selected { background: {accent_soft}; color: {text}; font-weight: 600; }
QTabBar::tab:hover:!selected { background: {surface}; }

QProgressBar { background: {surface_alt}; border: none; border-radius: 8px; text-align: center; color: {text}; min-height: 16px; }
QProgressBar::chunk { background: {accent}; border-radius: 8px; }
QSplitter::handle { background: transparent; }
QSplitter::handle:hover { background: {border}; }
QScrollArea { border: none; background: transparent; }
QDialogButtonBox QPushButton { min-width: 72px; }
QMessageBox { background: {card}; }
"""


def global_qss() -> str:
    """The application-wide stylesheet for the current theme."""
    return qss(_GLOBAL)


def apply(app: QApplication, theme: Optional[str] = None) -> str:
    """Call once at start-up: Fusion style, the saved (or given) theme.  Returns the theme name."""
    app.setStyle("Fusion")
    chosen = theme or saved_theme()
    set_theme(chosen, app, persist=False)
    return chosen
