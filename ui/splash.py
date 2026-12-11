"""Start-up splash screen with a loading animation.

``SplashScreen`` is a small frameless rounded window (logo, name, what is being loaded, a spinning ring).
It only needs PyQt5, so it can be shown before the heavy modules are imported.

The ring is drawn from the clock, not from a tick counter, so it turns at the same speed however often it
is repainted.  While a module is being imported in a worker thread (``import_in_background``) the GUI
thread keeps running and the ring keeps turning; while the main window is being built (in the GUI thread)
every ``set_status`` call repaints it.
"""
from __future__ import annotations

import importlib
import os
import threading
import time
from typing import Optional

from PyQt5.QtCore import QEasingCurve, QPropertyAnimation, QRectF, Qt, QTimer
from PyQt5.QtGui import QColor, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget, QFrame

from ui import theme

TURNS_PER_SECOND = 0.9
_SPLASH_QSS = """
QFrame#splashCard { background: {sidebar}; border: 1px solid {sidebar_hover}; border-radius: 20px; }
QLabel#splashLogo { background: {logo_bg}; border-radius: 14px; }
QLabel#splashTitle { color: {sidebar_text}; font-size: 20pt; font-weight: 700; }
QLabel#splashSub { color: {sidebar_dim}; font-size: 9pt; }
QLabel#splashStatus { color: {sidebar_dim}; font-size: 9pt; }
"""


class Spinner(QWidget):
    """A ring with a bright arc that turns; ``angle()`` follows the clock."""

    def __init__(self, size: int = 46, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._started = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self.update)
        self._timer.start()

    def angle(self, now: Optional[float] = None) -> float:
        """Degrees (0 - 360) the arc has turned, a pure function of the elapsed time."""
        elapsed = (time.monotonic() if now is None else now) - self._started
        return (elapsed * TURNS_PER_SECOND * 360.0) % 360.0

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width = max(3.0, self.width() / 11.0)
        rect = QRectF(width, width, self.width() - 2 * width, self.height() - 2 * width)
        ring = QColor(theme.c("sidebar_hover"))
        painter.setPen(QPen(ring, width, Qt.SolidLine, Qt.RoundCap))
        painter.drawEllipse(rect)
        arc = QPen(theme.qcolor("accent"), width, Qt.SolidLine, Qt.RoundCap)
        painter.setPen(arc)
        # Qt angles: 1/16 degree, counter-clockwise from 3 o'clock -> negative start turns clockwise
        painter.drawArc(rect, int((90 - self.angle()) * 16), -100 * 16)
        painter.end()


class SplashScreen(QWidget):
    """Frameless, rounded, translucent loading window."""

    def __init__(self, icon_path: str = "", title: str = "CAN Tool", subtitle: str = "Analysis · UDS · Flashing") -> None:
        super().__init__(None, Qt.SplashScreen | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setFixedSize(420, 270)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        card = QFrame()
        card.setObjectName("splashCard")
        outer.addWidget(card)
        column = QVBoxLayout(card)
        column.setContentsMargins(28, 26, 28, 24)
        column.setSpacing(4)

        logo = QLabel()
        logo.setObjectName("splashLogo")
        logo.setFixedSize(64, 64)
        logo.setAlignment(Qt.AlignCenter)
        if icon_path and os.path.isfile(icon_path):
            logo.setPixmap(QPixmap(icon_path).scaled(50, 50, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        name = QLabel(title)
        name.setObjectName("splashTitle")
        sub = QLabel(subtitle)
        sub.setObjectName("splashSub")
        self.spinner = Spinner(46)
        self._status = QLabel("Starting…")
        self._status.setObjectName("splashStatus")
        self._status.setAlignment(Qt.AlignCenter)

        column.addWidget(logo, 0, Qt.AlignHCenter)
        column.addSpacing(6)
        column.addWidget(name, 0, Qt.AlignHCenter)
        column.addWidget(sub, 0, Qt.AlignHCenter)
        column.addStretch(1)
        column.addWidget(self.spinner, 0, Qt.AlignHCenter)
        column.addSpacing(6)
        column.addWidget(self._status)
        theme.styled(self, _SPLASH_QSS)

        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            self.move(area.center().x() - self.width() // 2, area.center().y() - self.height() // 2)

    def status(self) -> str:
        return self._status.text()

    def set_status(self, text: str) -> None:
        """Say what is being loaded and repaint right away (safe to call from the GUI thread while it is busy)."""
        self._status.setText(text)
        self.repaint()
        QApplication.processEvents()

    def finish(self, window: Optional[QWidget] = None, fade_ms: int = 180) -> None:
        """Fade out and close; ``window`` (the main window) is raised behind it first."""
        if window is not None:
            window.raise_()
        self.spinner._timer.stop()
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(fade_ms)
        self._fade.setStartValue(1.0)
        self._fade.setEndValue(0.0)
        self._fade.setEasingCurve(QEasingCurve.OutQuad)
        self._fade.finished.connect(self.close)
        self._fade.start()


def import_in_background(module: str, splash: Optional[SplashScreen] = None, poll_ms: int = 10):
    """Import ``module`` in a worker thread; the GUI thread keeps animating the splash meanwhile.

    Returns the module.  If the import fails in the worker it is repeated here so the caller gets the
    normal traceback.  (Importing only defines classes and functions; no widget is created by it.)
    """
    result: dict = {}

    def work() -> None:
        try:
            result["module"] = importlib.import_module(module)
        except BaseException as exc:                  # noqa: BLE001 - re-raised below, in the GUI thread
            result["error"] = exc

    thread = threading.Thread(target=work, name=f"import-{module}", daemon=True)
    thread.start()
    while thread.is_alive():
        QApplication.processEvents()
        thread.join(poll_ms / 1000.0)
    if "error" in result:
        return importlib.import_module(module)         # same error, with a traceback from this thread
    return result["module"]
