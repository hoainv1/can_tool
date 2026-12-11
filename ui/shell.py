"""The frame of the main window: the dark rounded navigation panel (pages, connection card, theme switch).

Only widgets live here; the MainWindow decides what the buttons do.
"""
from __future__ import annotations

import os
from typing import List, Optional

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QPixmap
from PyQt5.QtWidgets import (
    QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from ui import theme

SIDEBAR_WIDTH = 236

_SIDEBAR_QSS = """
QFrame#sidebar { background: {sidebar}; border-radius: 16px; }
QLabel#logo { background: {logo_bg}; border-radius: 10px; }
QLabel#brand { color: {sidebar_text}; font-size: 15pt; font-weight: 700; }
QLabel#brandSub { color: {sidebar_dim}; font-size: 8pt; }
QLabel#navHeading { color: {sidebar_dim}; font-size: 8pt; font-weight: 700; padding: 10px 4px 2px 4px; }
QPushButton[nav="true"] { background: transparent; border: none; border-radius: 10px; color: {sidebar_text};
                          text-align: left; padding: 9px 12px; font-size: 10pt; }
QPushButton[nav="true"]:hover { background: {sidebar_hover}; }
QPushButton[nav="true"]:checked { background: {accent}; color: {accent_text}; font-weight: 600; }
QFrame#sidebarCard { background: {sidebar_card}; border-radius: 14px; }
QLabel#cardTitle { color: {sidebar_text}; font-size: 10pt; font-weight: 700; }
QLabel#cardState { color: {sidebar_dim}; font-size: 9pt; font-weight: 600; }
QLabel#cardState[state="running"] { color: {ok_on_dark}; }
QLabel#cardState[state="paused"] { color: {warn_on_dark}; }
QLabel#cardState[state="disconnected"] { color: {error_on_dark}; }
QLabel#cardDetail { color: {sidebar_dim}; font-size: 8pt; }
QPushButton#themeToggle { background: transparent; color: {sidebar_dim}; border: 1px solid {sidebar_hover};
                          border-radius: 12px; padding: 4px 10px; font-size: 8pt; }
QPushButton#themeToggle:hover { background: {sidebar_hover}; color: {sidebar_text}; }
QPushButton#themeToggle:checked { color: {sidebar_text}; border-color: {accent}; }
"""


class NavSidebar(QFrame):
    """Brand, the page list, a connection card and the light / dark switch."""

    page_selected = pyqtSignal(int)
    connect_clicked = pyqtSignal()
    start_clicked = pyqtSignal()
    stop_clicked = pyqtSignal()
    theme_toggled = pyqtSignal(bool)          # True = dark

    def __init__(self, icon_path: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setFixedWidth(SIDEBAR_WIDTH)
        self._buttons: List[QPushButton] = []
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 16, 14, 14)
        root.setSpacing(4)

        # ---- brand
        brand = QHBoxLayout()
        brand.setSpacing(10)
        logo = QLabel()
        logo.setObjectName("logo")
        if icon_path and os.path.isfile(icon_path):
            logo.setPixmap(QPixmap(icon_path).scaled(30, 30, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        logo.setAlignment(Qt.AlignCenter)
        logo.setFixedSize(40, 40)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        name = QLabel("CAN Tool")
        name.setObjectName("brand")
        sub = QLabel("Analysis · UDS · Flashing")
        sub.setObjectName("brandSub")
        titles.addWidget(name)
        titles.addWidget(sub)
        brand.addWidget(logo)
        brand.addLayout(titles, 1)
        root.addLayout(brand)

        heading = QLabel("PAGES")
        heading.setObjectName("navHeading")
        root.addWidget(heading)
        self._nav_layout = QVBoxLayout()
        self._nav_layout.setSpacing(3)
        root.addLayout(self._nav_layout)
        root.addStretch(1)

        # ---- connection card
        card = QFrame()
        card.setObjectName("sidebarCard")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(14, 12, 14, 14)
        cv.setSpacing(3)
        title = QLabel("Connection")
        title.setObjectName("cardTitle")
        self._state = QLabel("○ Disconnected")
        self._state.setObjectName("cardState")
        self._state.setProperty("state", "disconnected")
        self._detail = QLabel("No interface connected")
        self._detail.setObjectName("cardDetail")
        self._detail.setWordWrap(True)
        self._counters = QLabel("Rx 0  ·  Tx 0")
        self._counters.setObjectName("cardDetail")
        self._connect_btn = QPushButton("Connect")
        self._connect_btn.setProperty("primary", True)
        self._connect_btn.setCursor(Qt.PointingHandCursor)
        self._connect_btn.clicked.connect(self.connect_clicked)
        cv.addWidget(title)
        cv.addWidget(self._state)
        cv.addWidget(self._detail)
        cv.addWidget(self._counters)
        cv.addSpacing(8)

        # Start / Stop the measurement (enabled by the MainWindow according to the connection state)
        self._start_btn = QPushButton("▶  Start")
        self._stop_btn = QPushButton("■  Stop")
        self._start_btn.setToolTip("Start measurement  [F5]")
        self._stop_btn.setToolTip("Stop measurement  [F6]")
        run_row = QHBoxLayout()
        run_row.setSpacing(8)
        for btn, sig in ((self._start_btn, self.start_clicked), (self._stop_btn, self.stop_clicked)):
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(sig)
            btn.setEnabled(False)
            run_row.addWidget(btn, 1)
        cv.addLayout(run_row)
        cv.addSpacing(4)
        cv.addWidget(self._connect_btn)
        root.addWidget(card)

        self._theme_btn = QPushButton()
        self._theme_btn.setObjectName("themeToggle")
        self._theme_btn.setCheckable(True)
        self._theme_btn.setCursor(Qt.PointingHandCursor)
        self._theme_btn.toggled.connect(self._on_theme_button)
        root.addSpacing(6)
        root.addWidget(self._theme_btn)
        self.set_dark(theme.is_dark())

        theme.styled(self, _SIDEBAR_QSS)

    # ---- pages ------------------------------------------------------------

    def add_page(self, label: str, glyph: str = "") -> int:
        button = QPushButton(f"{glyph}   {label}" if glyph else label)
        button.setProperty("nav", True)
        button.setCheckable(True)
        button.setCursor(Qt.PointingHandCursor)
        index = len(self._buttons)
        self._buttons.append(button)
        self._group.addButton(button, index)
        self._nav_layout.addWidget(button)
        button.clicked.connect(lambda _checked=False, i=index: self.page_selected.emit(i))
        if index == 0:
            button.setChecked(True)
        return index

    def select(self, index: int) -> None:
        if 0 <= index < len(self._buttons):
            self._buttons[index].setChecked(True)

    def current(self) -> int:
        return self._group.checkedId()

    # ---- connection card ----------------------------------------------------

    def set_connection(self, state: str, headline: str, detail: str, connected: bool) -> None:
        """``state``: 'running', 'paused' or 'disconnected' (colours the headline)."""
        self._state.setText(headline)
        self._state.setProperty("state", state)
        self._state.style().unpolish(self._state)
        self._state.style().polish(self._state)
        self._detail.setText(detail)
        self._connect_btn.setText("Disconnect" if connected else "Connect")

    def set_run_enabled(self, can_start: bool, can_stop: bool) -> None:
        self._start_btn.setEnabled(can_start)
        self._stop_btn.setEnabled(can_stop)

    def set_counters(self, rx: int, tx: int) -> None:
        self._counters.setText(f"Rx {rx}  ·  Tx {tx}")

    # ---- theme switch -------------------------------------------------------

    def set_dark(self, dark: bool) -> None:
        self._theme_btn.blockSignals(True)
        self._theme_btn.setChecked(dark)
        self._theme_btn.setText("☾  Dark theme" if dark else "☀  Light theme")
        self._theme_btn.blockSignals(False)

    def _on_theme_button(self, dark: bool) -> None:
        self._theme_btn.setText("☾  Dark theme" if dark else "☀  Light theme")
        self.theme_toggled.emit(dark)
