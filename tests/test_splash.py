"""Start-up splash screen (ui/splash.py): the loading animation and the progress hooks."""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from PyQt5.QtWidgets import QApplication  # noqa: E402

from ui import theme  # noqa: E402
from ui.splash import SplashScreen, Spinner, import_in_background  # noqa: E402

_app = QApplication.instance() or QApplication([])
ICON = os.path.join(ROOT, "icon", "canoe_icon.png")


class SpinnerTests(unittest.TestCase):
    def test_the_arc_turns_with_the_clock_not_with_repaints(self) -> None:
        spinner = Spinner(40)
        t0 = spinner._started
        self.assertAlmostEqual(spinner.angle(t0), 0.0)
        a = spinner.angle(t0 + 0.25)
        b = spinner.angle(t0 + 0.5)
        self.assertGreater(a, 0.0)
        self.assertGreater(b, a)
        full_turn = spinner.angle(t0 + 1 / 0.9)                                      # one full turn
        self.assertLess(min(full_turn, 360.0 - full_turn), 1e-6)
        self.assertTrue(all(0.0 <= spinner.angle(t0 + x) < 360.0 for x in (0.1, 3.7, 123.4)))

    def test_it_repaints_in_both_themes(self) -> None:
        spinner = Spinner(40)
        for name in theme.THEMES:
            theme.set_theme(name, _app, persist=False)
            image = spinner.grab().toImage()
            self.assertFalse(image.isNull())
        theme.set_theme("light", _app, persist=False)


class SplashTests(unittest.TestCase):
    def test_status_text_is_shown(self) -> None:
        splash = SplashScreen(ICON)
        splash.show()
        splash.set_status("Creating the UDS panel…")
        self.assertEqual(splash.status(), "Creating the UDS panel…")
        splash.close()

    def test_two_frames_a_moment_apart_differ(self) -> None:
        splash = SplashScreen(ICON)
        splash.show()
        first = splash.spinner.grab().toImage()
        time.sleep(0.2)
        second = splash.spinner.grab().toImage()
        self.assertNotEqual(first, second)
        splash.close()

    def test_finish_fades_out_and_closes(self) -> None:
        splash = SplashScreen(ICON)
        splash.show()
        splash.finish(fade_ms=30)
        deadline = time.monotonic() + 3.0
        while splash.isVisible() and time.monotonic() < deadline:
            _app.processEvents()
            time.sleep(0.01)
        self.assertFalse(splash.isVisible())


class BackgroundImportTests(unittest.TestCase):
    def test_imports_a_module(self) -> None:
        sys.modules.pop("colorsys", None)
        module = import_in_background("colorsys")
        self.assertTrue(hasattr(module, "rgb_to_hsv"))

    def test_runs_the_import_off_the_gui_thread(self) -> None:
        where = {}
        path = os.path.join(ROOT, "tests")
        name = "_splash_probe_module"
        with open(os.path.join(path, name + ".py"), "w", encoding="utf-8") as stream:
            stream.write("import threading\nTHREAD = threading.current_thread().name\n")
        sys.path.insert(0, path)
        try:
            module = import_in_background(name)
            where["thread"] = module.THREAD
        finally:
            sys.path.remove(path)
            sys.modules.pop(name, None)
            os.remove(os.path.join(path, name + ".py"))
        self.assertNotEqual(where["thread"], threading.main_thread().name)

    def test_a_failing_import_raises_in_the_caller(self) -> None:
        with self.assertRaises(ImportError):
            import_in_background("no_such_module_for_the_splash_test")


class ProgressHookTests(unittest.TestCase):
    def test_main_window_reports_what_it_is_building(self) -> None:
        from ui.main_window import MainWindow
        steps = []
        window = MainWindow(progress=steps.append)
        window.close()
        self.assertGreaterEqual(len(steps), 6)
        self.assertTrue(any("UDS" in s for s in steps))
        self.assertTrue(any("Software Download" in s for s in steps))


if __name__ == "__main__":
    unittest.main()
