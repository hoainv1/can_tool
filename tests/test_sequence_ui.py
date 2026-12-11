"""The Software Download page's sequence import / save feature (offscreen Qt).

    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_sequence_ui -v

The page never writes the user's saved settings here (``_save_setting`` is stubbed) and the
public ``import_sequence`` / ``save_sequence`` methods are used instead of the file dialogs.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from typing import Any, Dict, List, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt5.QtCore import QEventLoop, QTimer  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from core.flash_engine import DEFAULT_SEQUENCE, FlashImage  # noqa: E402
from core.sequence import load_sequence  # noqa: E402
from tests.test_flash_engine import FakeTransport, H, pattern, qapp  # noqa: E402
from ui.software_download_page import SoftwareDownloadPage  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


class FakePanel(FakeTransport):
    """The UDS panel as the page uses it, on top of the PDU-level fake ECU."""

    def is_ready(self) -> bool:
        return True

    def has_seed_key_dll(self) -> bool:
        return False


def sequence_json(**extra: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "name": "UI test sequence",
        "description": "three stages",
        "stages": [
            {"code": "Q1", "title": "Open session", "steps": [
                {"type": "request", "pdu": "10 03", "expect": "50 03"}]},
            {"code": "Q2", "title": "Read id", "steps": [
                {"type": "request", "pdu": "22 F1 00", "expect": "62 F1 00"}]},
            {"code": "Q3", "title": "Pause", "steps": [{"type": "delay", "ms": 10}]},
        ],
        "cleanup": [],
    }
    data.update(extra)
    return data


class SequenceUiCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = qapp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.page = SoftwareDownloadPage()
        self.addCleanup(self.page.deleteLater)
        self.page._save_setting = lambda *a, **k: None          # never touch the user's saved settings
        self.page._images = {"driver": None, "app": None}       # ... nor depend on remembered HEX files
        self.page._refresh_cards()
        self.page.show_result_dialog = False
        self.warnings: List[Tuple[str, str]] = []
        self.page._warn = lambda title, text: self.warnings.append((title, text))
        self.logs: List[str] = []
        self.page._log = self.logs.append

    def write(self, name: str, data: Any) -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def titles(self) -> List[str]:
        return [c.title() for c in self.page._flow.cards]

    def codes(self) -> List[str]:
        return [c._badge.text() for c in self.page._flow.cards]


class ImportTests(SequenceUiCase):
    def test_starts_with_the_built_in_flow(self) -> None:
        self.assertIs(self.page.sequence, DEFAULT_SEQUENCE)
        self.assertEqual(len(self.page._flow.cards), 16)
        self.assertIn("built-in", self.page._seq_lbl.text())

    def test_import_replaces_the_flow_diagram(self) -> None:
        path = self.write("a.json", sequence_json())
        self.assertTrue(self.page.import_sequence(path))
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.titles(), ["Open session", "Read id", "Pause"])
        self.assertEqual(self.codes(), ["Q1", "Q2", "Q3"])
        self.assertEqual(len(self.page._flow.arrows), 2)
        self.assertEqual(self.page.sequence.name, "UI test sequence")
        self.assertIn("UI test sequence", self.page._seq_lbl.text())
        self.assertIn("a.json", self.page._seq_lbl.text())
        self.assertEqual([self.page.stage_state(i) for i in range(3)], ["pending"] * 3)
        self.assertEqual(self.page._flow.cards[0].detail(), "10 03")
        self.assertTrue(any("SEQUENCE IMPORTED" in l for l in self.logs))
        self.assertTrue(self.page._flow.cards[0]._badge.toolTip().startswith("Sequence stage Q1"))

    def test_options_in_the_file_are_applied_to_the_page(self) -> None:
        opts = {"fingerprint": "AA BB CC", "read_identification": False, "functional": False,
                "fingerprint_before_erase": True, "reset_on_failure": False,
                "p2star_ms": 7000, "tester_present_ms": 2500,
                "security_level": 7, "p2_ms": 900, "functional_gap_ms": 20}
        self.assertTrue(self.page.import_sequence(self.write("o.json", sequence_json(options=opts))))
        p = self.page
        self.assertEqual(p._fp_edit.text(), "AA BB CC")
        self.assertFalse(p._ident_cb.isChecked())
        self.assertFalse(p._func_cb.isChecked())
        self.assertTrue(p._fp_again_cb.isChecked())
        self.assertFalse(p._reset_cb.isChecked())
        self.assertEqual((p._p2s_spin.value(), p._tp_spin.value()), (7000, 2500))
        s = p._collect_settings()
        self.assertEqual((s.security_level, s.p2_ms, s.functional_gap_ms), (7, 900, 20))
        self.assertEqual(s.fingerprint, bytes.fromhex("AABBCC"))
        self.assertTrue(any("options applied" in l for l in self.logs))

    def test_importing_does_not_overwrite_the_saved_page_settings(self) -> None:
        saved: List[Tuple[str, Any]] = []
        self.page._save_setting = lambda key, value: saved.append((key, value))
        self.page.import_sequence(self.write("o.json", sequence_json(options={"functional": False, "p2star_ms": 5000})))
        self.assertEqual(saved, [])

    def test_a_file_without_options_leaves_the_widgets_alone(self) -> None:
        self.page._fp_edit.setText("01 02")
        self.page._extra_options = {"security_level": 9}
        self.assertTrue(self.page.import_sequence(self.write("n.json", sequence_json())))
        self.assertEqual(self.page._fp_edit.text(), "01 02")
        self.assertEqual(self.page._extra_options, {})

    def test_invalid_file_is_refused_with_every_problem_and_nothing_changes(self) -> None:
        bad = sequence_json()
        bad["stages"][0]["steps"][0]["pdu"] = "10 0"
        bad["stages"][1]["steps"][0]["type"] = "requset"
        path = self.write("bad.json", bad)
        self.assertFalse(self.page.import_sequence(path))
        self.assertEqual(len(self.warnings), 1)
        title, text = self.warnings[0]
        self.assertEqual(title, "Import Sequence Failed")
        self.assertIn(path, text)
        self.assertIn("stages[0].steps[0].pdu", text)
        self.assertIn("stages[1].steps[0].type", text)
        self.assertIs(self.page.sequence, DEFAULT_SEQUENCE)
        self.assertEqual(len(self.page._flow.cards), 16)

    def test_not_json_is_refused_with_the_position(self) -> None:
        self.assertFalse(self.page.import_sequence(self.write("x.json", '{"stages": [,]}')))
        self.assertIn("not valid JSON", self.warnings[0][1])
        self.assertFalse(self.page.import_sequence(os.path.join(self.tmp.name, "nope.json")))
        self.assertIn("cannot read the file", self.warnings[1][1])

    def test_a_long_error_list_is_shortened(self) -> None:
        stages = [{"code": f"S{i}", "title": "t", "steps": [{"type": "bogus"}]} for i in range(30)]
        self.assertFalse(self.page.import_sequence(self.write("many.json", {"stages": stages})))
        self.assertIn("and 15 more", self.warnings[0][1])

    def test_default_button_restores_the_built_in_flow(self) -> None:
        self.page.import_sequence(self.write("a.json", sequence_json(options={"security_level": 9})))
        self.assertEqual(len(self.page._flow.cards), 3)
        self.page.use_default_sequence()
        self.assertIs(self.page.sequence, DEFAULT_SEQUENCE)
        self.assertEqual(len(self.page._flow.cards), 16)
        self.assertEqual(self.page._extra_options, {})
        self.assertIn("built-in", self.page._seq_lbl.text())

    def test_committed_samples_import(self) -> None:
        for name in ("default_hota.json", "example_negative_tests.json"):
            with self.subTest(name):
                path = os.path.join(ROOT, "sequences", name)
                if not os.path.isfile(path):
                    self.skipTest(f"{name} not present")
                self.assertTrue(self.page.import_sequence(path), self.warnings)
                self.assertEqual(len(self.page._flow.cards), len(load_sequence(path).stages))
        self.page.import_sequence(os.path.join(ROOT, "sequences", "default_hota.json"))
        self.assertEqual(self.codes(), list(DEFAULT_SEQUENCE.codes))


class SaveTests(SequenceUiCase):
    def test_saved_default_flow_contains_the_current_options(self) -> None:
        p = self.page
        p._fp_edit.setText("DE AD BE EF")
        p._func_cb.setChecked(False)
        p._p2s_spin.setValue(9000)
        p._tp_spin.setValue(3000)
        path = os.path.join(self.tmp.name, "saved.json")
        self.assertTrue(p.save_sequence(path))
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
        self.assertEqual(raw["format"], "stla-dcsd-sequence")
        self.assertEqual(raw["options"]["fingerprint"], "DE AD BE EF")
        self.assertFalse(raw["options"]["functional"])
        self.assertEqual((raw["options"]["p2star_ms"], raw["options"]["tester_present_ms"]), (9000, 3000))
        self.assertEqual(len(raw["stages"]), 16)
        loaded = load_sequence(path)
        self.assertEqual(loaded, DEFAULT_SEQUENCE)
        self.assertEqual(loaded.options["fingerprint"], bytes.fromhex("DEADBEEF"))
        self.assertTrue(any("SEQUENCE SAVED" in l for l in self.logs))

    def test_an_imported_sequence_is_saved_back_and_imports_identically(self) -> None:
        self.page.import_sequence(self.write("a.json", sequence_json(options={"security_level": 7, "p2_ms": 800})))
        path = os.path.join(self.tmp.name, "again.json")
        self.assertTrue(self.page.save_sequence(path))
        first = self.page.sequence
        self.page.use_default_sequence()
        self.assertTrue(self.page.import_sequence(path))
        self.assertEqual(self.page.sequence, first)
        s = self.page._collect_settings()
        self.assertEqual((s.security_level, s.p2_ms), (7, 800))

    def test_unwritable_target_reports_the_error(self) -> None:
        shown: List[str] = []
        import ui.software_download_page as mod
        original = mod.QMessageBox.critical
        mod.QMessageBox.critical = staticmethod(lambda parent, title, text: shown.append(text))
        try:
            ok = self.page.save_sequence(os.path.join(self.tmp.name, "no_such_dir", "x.json"))
        finally:
            mod.QMessageBox.critical = original
        self.assertFalse(ok)
        self.assertIn("Cannot save the sequence", shown[0])


class RunningStateTests(SequenceUiCase):
    def test_buttons_are_disabled_while_a_download_runs(self) -> None:
        p = self.page
        buttons = (p._seq_import_btn, p._seq_save_btn, p._seq_default_btn)
        self.assertTrue(all(b.isEnabled() for b in buttons))
        p._set_running(True)
        self.assertFalse(any(b.isEnabled() for b in buttons))
        p._set_running(False)
        self.assertTrue(all(b.isEnabled() for b in buttons))

    def test_import_is_refused_while_running(self) -> None:
        self.page._engine = types.SimpleNamespace(running=True)
        self.assertFalse(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertEqual(self.warnings[0][0], "Import Sequence")
        self.assertIs(self.page.sequence, DEFAULT_SEQUENCE)
        self.page.use_default_sequence()                     # silently ignored while running
        self.page._engine = None


class ExecuteTests(SequenceUiCase):
    """Execute really runs the imported sequence (on the fake ECU)."""

    def setUp(self) -> None:
        super().setUp()
        self.panel = FakePanel()
        self.page.bind_uds_panel(self.panel)
        self.page._frames_cb.setChecked(False)

    def run_page(self, timeout_s: float = 15.0) -> Tuple[bool, str]:
        loop = QEventLoop()
        box: List[Tuple[bool, str]] = []
        self.page.download_finished.connect(lambda ok, msg: (box.append((ok, msg)), loop.quit()))
        QTimer.singleShot(int(timeout_s * 1000), loop.quit)
        self.assertTrue(self.page.start_download(confirm=False), self.warnings)
        loop.exec_()
        self.assertTrue(box, "the download did not finish")
        return box[0]

    def test_imported_sequence_runs_without_hex_files_or_seed_key_dll(self) -> None:
        self.panel.rules.append(lambda p: [H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        self.assertIsNone(self.page.image("app"))
        ok, msg = self.run_page()
        self.assertTrue(ok, msg)
        self.assertEqual(self.warnings, [])
        self.assertEqual(self.panel.phys, [H("10 03"), H("22 F1 00")])
        self.assertEqual([self.page.stage_state(i) for i in range(3)], ["done"] * 3)
        self.assertEqual(self.page.overall_percent(), 100.0)
        self.assertTrue(any("sequence 'UI test sequence'" in l for l in self.logs))

    def test_the_download_log_shows_raw_can_frames_only(self) -> None:
        """No decoded text (NRC names, 'waiting', block counters, EXEC START/END ...) in the log."""
        import re
        del self.page._log                      # use the page's real _log (the fixture replaces it)
        self.panel.rules.append(lambda p: [H("7F 10 78"), H("50 03")] if p[:2] == H("10 03") else None)
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        ok, msg = self.run_page()                # NRC 0x78 then 50 03: the engine "logs" both
        self.assertTrue(ok, msg)
        for direction, arb_id, data in (("Tx", 0x7AC, b"\x02\x10\x03"), ("Rx", 0x52C, b"\x02\x50\x03")):
            self.page._log_frame(types.SimpleNamespace(arbitration_id=arb_id, data=data, channel=1,
                                                       dlc=len(data)), direction)
        self.page._flush_log()

        lines = self.page.log_text().splitlines()
        self.assertEqual(len(lines), 2, lines)
        trace = re.compile(r"^\s*\d+\.\d{6} +\S+ [0-9A-F]{3} +(Tx|Rx) d \d( [0-9A-F]{2})*$")
        self.assertTrue(all(trace.match(l) for l in lines), lines)
        self.assertEqual(self.page._log_view.toPlainText().splitlines(), lines)    # what is on screen
        shown = self.page._log_view.toPlainText()
        for text in ("NRC", "waiting", "requestCorrectlyReceivedResponsePending", "[J]", "EXEC", "==="):
            self.assertNotIn(text, shown)

    def test_a_failing_step_marks_its_box_and_reports_the_message(self) -> None:
        # the fake ECU does not know 10 03 -> NRC 11
        self.assertTrue(self.page.import_sequence(self.write("a.json", sequence_json())))
        ok, msg = self.run_page()
        self.assertFalse(ok)
        self.assertIn("NRC 0x11", msg)
        self.assertEqual(self.page.stage_state(0), "failed")
        self.assertEqual(self.page.stage_state(1), "pending")

    def test_the_default_flow_still_needs_the_application_hex(self) -> None:
        self.page.start_download(confirm=False)
        self.assertEqual(self.warnings[0][0], "Cannot Start")
        self.assertIn("Application HEX is not selected", self.warnings[0][1])

    def test_a_sequence_with_security_access_needs_the_dll(self) -> None:
        data = sequence_json()
        data["stages"].append({"code": "Q4", "title": "Unlock", "steps": [{"type": "security_access"}]})
        self.page.import_sequence(self.write("sec.json", data))
        self.page.start_download(confirm=False)
        self.assertEqual(self.warnings[0][0], "Seed-Key DLL Missing")

    def test_a_sequence_that_uses_an_image_needs_it_selected(self) -> None:
        data = sequence_json()
        data["stages"][0]["steps"] = [{"type": "request_download", "image": "driver"}]
        self.page.import_sequence(self.write("drv.json", data))
        self.page.start_download(confirm=False)
        self.assertEqual(self.warnings[0][0], "Cannot Start")
        self.assertIn("Flash driver HEX is not selected", self.warnings[0][1])
        # ... and with the image selected the page accepts it
        self.page._images["driver"] = FlashImage.from_bytes("Flash driver", 0x08010A00, pattern(300))
        self.warnings.clear()
        ok, msg = self.run_page()
        self.assertTrue(ok, msg)


if __name__ == "__main__":
    unittest.main()
