"""Light / dark theme (ui/theme.py) and the new window frame (ui/shell.py + MainWindow)."""
from __future__ import annotations

import os
import re
import sys
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from PyQt5.QtCore import QSettings  # noqa: E402
from PyQt5.QtWidgets import QApplication, QLabel  # noqa: E402

from ui import theme  # noqa: E402

_app = QApplication.instance() or QApplication([])


class ThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._start = theme.name()
        self.addCleanup(lambda: theme.set_theme(self._start, _app, persist=False))

    def test_both_themes_define_the_same_valid_colours(self) -> None:
        light, dark = theme._TOKENS["light"], theme._TOKENS["dark"]
        self.assertEqual(set(light), set(dark))
        for table in (light, dark):
            for token, value in table.items():
                self.assertRegex(value, r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$", token)

    def test_global_stylesheet_has_no_unfilled_placeholder_in_either_theme(self) -> None:
        for name in theme.THEMES:
            theme.set_theme(name, _app, persist=False)
            self.assertIsNone(re.search(r"\{[a-z_0-9]+\}", theme.global_qss()), name)
            self.assertIn(theme.c("card"), theme.global_qss())

    def test_unknown_token_or_theme_is_an_error(self) -> None:
        with self.assertRaises(KeyError):
            theme.qss("color:{no_such_token};")
        with self.assertRaises(ValueError):
            theme.set_theme("purple", _app, persist=False)

    def test_switching_changes_colours_and_restyles_registered_widgets(self) -> None:
        theme.set_theme("light", _app, persist=False)
        label = QLabel("x")
        theme.styled(label, "color:{text_dim};")
        self.assertIn(theme._LIGHT["text_dim"], label.styleSheet())
        seen = []
        theme.changed_signal().connect(seen.append)
        theme.set_theme("dark", _app, persist=False)
        self.assertEqual(seen, ["dark"])
        self.assertIn(theme._DARK["text_dim"], label.styleSheet())
        self.assertEqual(theme.c("card"), theme._DARK["card"])

    def test_choice_is_remembered(self) -> None:
        settings = QSettings("CAN_Tool", "CAN_Tool")
        before = settings.value("ui/theme", None)
        self.addCleanup(lambda: settings.setValue("ui/theme", before) if before is not None else settings.remove("ui/theme"))
        theme.set_theme("dark", _app)
        self.assertEqual(theme.saved_theme(), "dark")
        theme.set_theme("light", _app)
        self.assertEqual(theme.saved_theme(), "light")

    def test_application_palette_follows_the_theme(self) -> None:
        theme.set_theme("dark", _app, persist=False)
        self.assertEqual(_app.palette().window().color().name().upper(), theme._DARK["card"])


class ShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from ui.main_window import MainWindow
        theme.set_theme("light", _app, persist=False)
        cls.win = MainWindow()
        cls.win.show()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.win.close()
        theme.set_theme("light", _app, persist=False)

    def test_navigation_shows_the_four_pages_with_a_matching_header(self) -> None:
        w = self.win
        titles = []
        for index in range(w._pages.count()):
            w._sidebar._buttons[index].click()
            self.assertEqual(w._pages.currentIndex(), index)
            self.assertEqual(w._sidebar.current(), index)
            titles.append(w._header_title.text())
        self.assertEqual(titles, ["Trace", "Signal Monitor", "UDS", "Software Download"])
        w._select_page(0)

    def test_every_page_is_the_widget_it_should_be(self) -> None:
        w = self.win
        self.assertIs(w._pages.widget(0), w._trace_page)
        self.assertIs(w._pages.widget(1), w._monitor_page)
        self.assertTrue(w._monitor_page.isAncestorOf(w._signal_monitor))
        self.assertIs(w._pages.widget(2), w._uds_panel)
        self.assertIs(w._pages.widget(3), w._software_download_page)

    def test_trace_tools_are_shown_on_the_trace_page_only(self) -> None:
        w = self.win
        w._select_page(0)
        self.assertTrue(w._tb_clear.isVisible() and w._tb_combine.isVisible())
        w._select_page(3)
        self.assertFalse(w._tb_clear.isVisible() or w._tb_combine.isVisible() or w._tb_delta_t.isVisible())
        self.assertTrue(w._sidebar._start_btn.isVisible())             # Start / Stop live in the sidebar
        w._select_page(0)

    def test_monitoring_a_signal_jumps_to_the_signal_monitor(self) -> None:
        w = self.win
        w._select_page(0)
        w._on_signal_monitored("Nope", 0x123)
        self.assertEqual(w._pages.currentIndex(), 1)
        w._select_page(0)

    def test_dbc_explorer_lives_in_the_trace_page(self) -> None:
        self.win._select_page(0)
        self.assertTrue(self.win._trace_page.isAncestorOf(self.win._dbc_explorer))

    def test_dbc_explorer_follows_to_the_signal_monitor_page(self) -> None:
        w = self.win
        w._select_page(1)
        self.assertTrue(w._monitor_page.isAncestorOf(w._dbc_explorer))
        self.assertTrue(w._dbc_explorer.isVisibleTo(w._monitor_page))
        self.assertTrue(w._dbc_explorer._tx_btn.isHidden())          # nothing to transmit from here
        w._select_page(0)
        self.assertTrue(w._trace_page.isAncestorOf(w._dbc_explorer))
        self.assertFalse(w._dbc_explorer._tx_btn.isHidden())

    def test_connection_card_follows_the_state(self) -> None:
        w = self.win
        w._connected, w._running = False, False
        w._refresh_ui_state()
        self.assertEqual(w._sidebar._connect_btn.text(), "Connect")
        self.assertEqual(w._sidebar._state.property("state"), "disconnected")
        w._connected, w._running = True, True
        w._last_cfgs = [{"bus": 1, "interface": "pcan", "channel": "PCAN_USBBUS1", "bitrate": 500000}]
        w._rx_count, w._tx_count = 7, 3
        w._refresh_ui_state()
        self.assertEqual(w._sidebar._connect_btn.text(), "Disconnect")
        self.assertEqual(w._sidebar._state.property("state"), "running")
        self.assertIn("PCAN_USBBUS1", w._sidebar._detail.text())
        self.assertIn("Rx 7", w._sidebar._counters.text())
        w._connected, w._running, w._rx_count, w._tx_count = False, False, 0, 0
        w._refresh_ui_state()

    def test_theme_switch_from_the_sidebar_and_the_menu_stay_in_step(self) -> None:
        w = self.win
        w._sidebar._theme_btn.click()                                  # -> dark
        self.assertEqual(theme.name(), "dark")
        self.assertTrue(w._theme_actions["dark"].isChecked())
        w._theme_actions["light"].trigger()                            # -> light via the menu
        self.assertEqual(theme.name(), "light")
        self.assertFalse(w._sidebar._theme_btn.isChecked())
        w._toggle_theme()
        self.assertEqual(theme.name(), "dark")
        self.assertTrue(w._sidebar._theme_btn.isChecked())
        w._toggle_theme()


def settle(seconds: float = 0.6) -> None:
    """Run the event loop for a while (the slide animation is clock-driven)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _app.processEvents()
        time.sleep(0.01)


class SidebarHandleTests(unittest.TestCase):
    """The handle between the navigation panel and the page hides / shows the panel."""

    @classmethod
    def setUpClass(cls) -> None:
        from ui.main_window import MainWindow, _SIDEBAR_KEY
        theme.set_theme("light", _app, persist=False)
        cls.key = _SIDEBAR_KEY
        cls.settings = QSettings("CAN_Tool", "CAN_Tool")
        cls.saved = cls.settings.value(_SIDEBAR_KEY, None)         # the real user's choice, put back afterwards
        cls.win = MainWindow()
        cls.win.resize(1400, 800)
        cls.win.show()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.win.close()
        if cls.saved is None:
            cls.settings.remove(cls.key)
        else:
            cls.settings.setValue(cls.key, cls.saved)

    def setUp(self) -> None:
        self.win._set_sidebar_visible(True, animate=False, persist=False)
        _app.processEvents()

    def test_handle_hides_the_panel_and_the_page_grows(self) -> None:
        w = self.win
        page_before = w._pages.width()
        self.assertTrue(w._sidebar.isVisible())
        w._sidebar_handle.click()
        settle()                                                    # let the slide animation finish
        self.assertFalse(w._sidebar.isVisible())
        self.assertEqual(w._sidebar_handle.text(), "›")
        self.assertGreater(w._pages.width(), page_before + 200)
        w._sidebar_handle.click()
        settle()
        self.assertTrue(w._sidebar.isVisible())
        self.assertEqual(w._sidebar.width(), 236)
        self.assertEqual(w._sidebar_handle.text(), "‹")

    def test_menu_action_and_handle_stay_in_step(self) -> None:
        w = self.win
        w._set_sidebar_visible(False, animate=False, persist=False)
        self.assertFalse(w._sidebar_action.isChecked())
        self.assertIn("Show", w._sidebar_handle.toolTip())
        w._sidebar_action.trigger()
        settle()
        self.assertTrue(w._sidebar_shown)
        self.assertTrue(w._sidebar_action.isChecked())
        self.assertIn("Hide", w._sidebar_handle.toolTip())

    def test_the_handle_stays_reachable_when_the_panel_is_hidden(self) -> None:
        w = self.win
        w._set_sidebar_visible(False, animate=False, persist=False)
        settle(0.2)
        self.assertTrue(w._sidebar_handle.isVisible())
        self.assertLess(w._sidebar_handle.x(), 40)                  # at the left edge of the window

    def test_choice_is_remembered_and_restored(self) -> None:
        from ui.main_window import MainWindow
        w = self.win
        w._set_sidebar_visible(False, animate=False)                # persists
        self.assertEqual(str(self.settings.value(self.key)).lower(), "true")
        second = MainWindow()
        try:
            self.assertFalse(second._sidebar_shown)
            self.assertFalse(second._sidebar_action.isChecked())
        finally:
            second.close()
        w._set_sidebar_visible(True, animate=False)
        self.assertEqual(str(self.settings.value(self.key)).lower(), "false")

    def test_pages_and_connection_state_still_work_with_the_panel_hidden(self) -> None:
        w = self.win
        w._set_sidebar_visible(False, animate=False, persist=False)
        w._select_page(3)
        self.assertEqual(w._pages.currentIndex(), 3)
        w._refresh_ui_state()                                        # the status bar still shows the state
        self.assertIn("Disconnected", w._sb_state.text())
        w._select_page(0)


if __name__ == "__main__":
    unittest.main()
