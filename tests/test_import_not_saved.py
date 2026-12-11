"""Importing a sequence must leave nothing behind: no copy of the file, no saved path or folder, no saved
option values (not even through a later, unrelated change), and the next start is the built-in flow."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from typing import Dict, List
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from PyQt5.QtCore import QSettings  # noqa: E402

from core.flash_engine import DEFAULT_SEQUENCE  # noqa: E402
from tests.test_flash_engine import qapp  # noqa: E402
from tests.test_sequence_ui import sequence_json  # noqa: E402
from ui import software_download_page as page_module  # noqa: E402
from ui.software_download_page import SoftwareDownloadPage  # noqa: E402

OPTIONS = {"fingerprint": "AA BB CC", "read_identification": False, "functional": False,
           "fingerprint_before_erase": True, "reset_on_failure": False,
           "p2star_ms": 7000, "tester_present_ms": 2500}


def tree(folder: str) -> List[str]:
    return sorted(os.path.relpath(os.path.join(d, f), folder) for d, _s, files in os.walk(folder) for f in files)


class ImportLeavesNothingBehind(unittest.TestCase):
    def setUp(self) -> None:
        self.app = qapp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ini = os.path.join(self.tmp.name, "settings", "isolated.ini")      # a private QSettings store
        os.makedirs(os.path.dirname(self.ini))
        self.source_dir = os.path.join(self.tmp.name, "user_files")
        os.makedirs(self.source_dir)
        self.source = os.path.join(self.source_dir, "mine.json")
        import json
        with open(self.source, "w", encoding="utf-8") as stream:
            json.dump(sequence_json(options=OPTIONS), stream)

        def private_settings(_page=None) -> QSettings:
            return QSettings(self.ini, QSettings.IniFormat)

        patcher = mock.patch.object(SoftwareDownloadPage, "_qs", private_settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = SoftwareDownloadPage()
        self.addCleanup(self.page.deleteLater)
        self.page.show_result_dialog = False
        self.page._warn = lambda *_a: None
        self.page._log = lambda *_a: None
        self.page._images = {"driver": None, "app": None}
        self.private = private_settings

    def stored(self) -> Dict[str, object]:
        qs = self.private()
        qs.sync()
        return {key: qs.value(key) for key in qs.allKeys()}

    def import_with_dialog(self) -> None:
        """The real Import Sequence button path (file dialog answered)."""
        with mock.patch.object(page_module.QFileDialog, "getOpenFileName", return_value=(self.source, "")):
            self.page._on_import_sequence()

    def test_the_import_dialog_path_stores_nothing(self) -> None:
        before = self.stored()
        self.import_with_dialog()
        self.assertEqual(self.page.sequence.name, "UI test sequence")                # it did import ...
        self.assertEqual(self.stored(), before)                                       # ... and stored nothing
        self.assertFalse(any("seq" in key.lower() or "json" in key.lower() for key in self.stored()))

    def test_no_file_is_created_or_copied_anywhere_near(self) -> None:
        files_before = tree(self.tmp.name)
        self.import_with_dialog()
        self.assertEqual(tree(self.tmp.name), files_before)                           # nothing new on disk
        with open(self.source, "rb") as stream:                                       # and the file is untouched
            self.assertIn(b"UI test sequence", stream.read())

    def test_imported_option_values_are_not_saved_by_a_later_unrelated_change(self) -> None:
        self.import_with_dialog()
        self.assertEqual(self.page._p2s_spin.value(), 7000)                           # applied to the page
        self.page._tp_spin.setValue(3333)                                             # the user changes ONE option
        saved = self.stored()
        self.assertEqual(saved.get("swdl/tp_ms"), 3333)                               # that one is saved ...
        for key in ("swdl/p2star_ms", "swdl/opt_ident", "swdl/opt_functional",
                    "swdl/opt_fp_again", "swdl/opt_reset_on_failure", "swdl/fingerprint"):
            self.assertNotIn(key, saved, key)                                         # ... the imported ones are not

    def test_the_next_start_is_the_built_in_flow_with_the_users_own_settings(self) -> None:
        self.page._p2s_spin.setValue(9000)                                            # the user's own choice
        self.import_with_dialog()
        again = SoftwareDownloadPage()
        self.addCleanup(again.deleteLater)
        self.assertIs(again.sequence, DEFAULT_SEQUENCE)
        self.assertEqual(again._p2s_spin.value(), 9000)                               # not the imported 7000
        self.assertNotEqual(again._fp_edit.text(), "AA BB CC")

    def test_saving_still_remembers_its_folder_and_import_does_not_change_it(self) -> None:
        self.page.save_sequence(os.path.join(self.tmp.name, "out.json"))              # save() is a user action
        self.page._qs().setValue("swdl/seq_dir", self.tmp.name)
        before = self.stored()
        self.import_with_dialog()
        self.assertEqual(self.stored().get("swdl/seq_dir"), before.get("swdl/seq_dir"))


if __name__ == "__main__":
    unittest.main()
