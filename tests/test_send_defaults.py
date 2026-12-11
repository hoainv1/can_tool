"""Default rows of the Trace page's "Transmit CAN Messages" table."""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from tests.test_flash_engine import qapp  # noqa: E402
from ui.send_panel import SendPanel  # noqa: E402


class DefaultRowTests(unittest.TestCase):
    def setUp(self) -> None:
        qapp()
        self.panel = SendPanel()
        self.addCleanup(self.panel.deleteLater)

    def test_the_four_default_messages_and_their_data(self) -> None:
        table = self.panel._table
        self.assertEqual(table.rowCount(), 4)
        rows = [(table.item(r, 0).text(), table.item(r, 1).text(), table.item(r, 3).text(), table.item(r, 4).text())
                for r in range(4)]
        self.assertEqual(rows, [
            ("NM_TGW", "43F", "8", "FF FF 3F FF 00 00 00 FF"),
            ("TGW_A1", "302", "8", "00 02 00 00 00 00 00 00"),
            ("TGW_3I", "32F", "3", "00 00 00"),
            ("CBC_I2", "2FA", "8", "00 00 00 00 00 00 00 00"),
        ])

    def test_the_frames_that_are_sent_carry_those_bytes(self) -> None:
        sent = []
        self.panel.send_requested.connect(sent.append)
        self.panel.set_enabled(True)
        for row in (0, 1):
            self.panel._emit_row(row)
        self.assertEqual([(m.arbitration_id, bytes(m.data)) for m in sent], [
            (0x43F, bytes.fromhex("FFFF3FFF000000FF")),
            (0x302, bytes.fromhex("0002000000000000")),
        ])

    def test_a_new_row_still_starts_with_zeros(self) -> None:
        self.panel._on_add_row()
        table = self.panel._table
        self.assertEqual(table.item(table.rowCount() - 1, 4).text(), "00 00 00 00 00 00 00 00")


if __name__ == "__main__":
    unittest.main()
