"""
CAN Tool — Entry point
A CANalyzer-like CAN bus analysis tool supporting:
  - ICS ValueCAN, Vector, PCAN, Kvaser, SocketCAN, Virtual
  - DBC import for message/signal decoding
  - Trace window (Timestamp, Channel, ID, Name, Dir, DLC, Length, Data)
  - Message window (latest value per message ID)
  - Send panel with one-shot and periodic transmit
"""
import sys
import os

# Ensure project root is on the path
sys.path.insert(0, os.path.dirname(__file__))

from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QFont, QIcon
from PyQt5.QtCore import Qt

# Only PyQt5-based light modules here: the heavy ones (pyqtgraph, cantools, python-can ...) are imported
# after the splash screen is on screen.
from typing import TYPE_CHECKING

from ui import theme
from ui.splash import SplashScreen, import_in_background

if TYPE_CHECKING:     # never true at run time: it lets PyInstaller see the module that main() imports by name
    import ui.main_window  # noqa: F401

_ICON_PATH = os.path.join(os.path.dirname(__file__), "icon", "canoe_icon.png")


def main() -> None:
    app = QApplication(sys.argv)
    app.setWindowIcon(QIcon(_ICON_PATH))

    # Consistent UI font
    app.setFont(QFont("Segoe UI", 9))

    # Fusion style + the saved light / dark theme (View > Theme switches it, the choice is remembered)
    theme.apply(app)

    # High-DPI support
    app.setAttribute(Qt.AA_UseHighDpiPixmaps)

    # Loading animation while the application starts
    splash = SplashScreen(_ICON_PATH)
    splash.show()
    splash.set_status("Loading libraries…")
    main_window = import_in_background("ui.main_window", splash)       # the ring keeps turning meanwhile

    splash.set_status("Building the window…")
    window = main_window.MainWindow(progress=splash.set_status)
    window.show()
    splash.finish(window)
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
