"""Decoding / encoding of NM_TGW (0x43F, multiplexed) and TGW_A1 (0x302) with the project's DBC files, and the
Trace window's signal editor, which must change only the bits of the signal that was edited."""
from __future__ import annotations

import os
import random
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from core.dbc_handler import DBCHandler  # noqa: E402
from tests.test_flash_engine import qapp  # noqa: E402
from ui.send_panel import SendPanel  # noqa: E402

DBC_FILES = [os.path.join(ROOT, "dbc", name) for name in ("PNN28_E2A_R2_BHCAN.dbc", "PNN28_E2A_R4_BHCAN.dbc")]
NM_TGW, TGW_A1 = 0x43F, 0x302
NM_RAW = bytes.fromhex("FFFF3FFF000000FF")
A1_RAW = bytes.fromhex("0002000000000000")


def loaded(path: str) -> DBCHandler:
    handler = DBCHandler()
    ok, message = handler.load(path)
    assert ok, message
    return handler


@unittest.skipUnless(all(os.path.isfile(p) for p in DBC_FILES), "the project DBC files are not present")
class CodecTests(unittest.TestCase):
    def test_both_messages_decode_to_their_signals(self) -> None:
        for path in DBC_FILES:
            h = loaded(path)
            nm = h.decode(NM_TGW, NM_RAW)
            self.assertEqual({k: nm[k] for k in ("NM_Mode", "NM_Successor", "NM_Ud_Launch", "NM_Sleep_Ack",
                                                 "NM_Sleep_Ind", "NM_Ud_Srv", "Nw_Id")},
                             {"NM_Mode": 255, "NM_Successor": 255, "NM_Ud_Launch": 63, "NM_Sleep_Ack": 0,
                              "NM_Sleep_Ind": 0, "NM_Ud_Srv": 255, "Nw_Id": 255}, path)
            self.assertEqual(h.decode(TGW_A1, A1_RAW)["TGW_DISP_STAT"], 2, path)
            self.assertEqual(h.get_message_name(NM_TGW), "NM_TGW")

    def test_decoded_values_encode_back_to_the_same_bytes(self) -> None:
        for path in DBC_FILES:
            h = loaded(path)
            for msg_id, raw in ((NM_TGW, NM_RAW), (TGW_A1, A1_RAW)):
                self.assertEqual(h.encode(msg_id, h.decode(msg_id, raw)), raw, (path, msg_id))

    def test_the_multiplexed_groups_decode_and_encode(self) -> None:
        h = loaded(DBC_FILES[1])
        for selector, extra in ((2, {"WakeupRsn_TGW", "WakeupCnt"}),
                                (15, {"Awake_NwSt", "Awake_Diag_Actv", "Awake_TGW_Phone_Call"})):
            raw = bytearray(NM_RAW)
            raw[3] = selector
            decoded = h.decode(NM_TGW, bytes(raw))
            self.assertTrue(extra <= set(decoded), selector)
            self.assertEqual(h.encode(NM_TGW, decoded), bytes(raw))

    def test_selector_without_a_group_decodes_the_plain_signals_only(self) -> None:
        decoded = loaded(DBC_FILES[1]).decode(NM_TGW, NM_RAW)               # NM_Ud_Srv = FF: no group
        self.assertFalse({"WakeupCnt", "Awake_NwSt"} & set(decoded))


@unittest.skipUnless(os.path.isfile(DBC_FILES[1]), "the project DBC file is not present")
class PatchSignalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.h = loaded(DBC_FILES[1])                       # parsing the DBC takes a moment: once per class

    def test_editing_a_plain_signal_keeps_every_other_bit_even_the_selector(self) -> None:
        self.assertEqual(self.h.patch_signal(NM_TGW, NM_RAW, "NM_Mode", 5), bytes.fromhex("05FF3FFF000000FF"))
        self.assertEqual(self.h.patch_signal(NM_TGW, NM_RAW, "Nw_Id", 0x12), bytes.fromhex("FFFF3FFF00000012"))

    def test_editing_a_multiplexed_signal_selects_its_own_group(self) -> None:
        patched = self.h.patch_signal(NM_TGW, NM_RAW, "Awake_NwSt", 1)       # group 15, bit 32
        self.assertEqual(patched, bytes.fromhex("FFFF3F0F010000FF"))
        patched = self.h.patch_signal(NM_TGW, NM_RAW, "WakeupCnt", 7)        # group 2, byte 5
        self.assertEqual(patched, bytes.fromhex("FFFF3F0200070" "0FF"))

    def test_the_selector_itself_can_be_set_to_any_value(self) -> None:
        self.assertEqual(self.h.patch_signal(NM_TGW, NM_RAW, "NM_Ud_Srv", 0x0F), bytes.fromhex("FFFF3F0F000000FF"))
        self.assertEqual(self.h.patch_signal(NM_TGW, bytes(8), "NM_Ud_Srv", 0xFF), bytes.fromhex("000000FF00000000"))

    def test_a_signal_group_that_is_already_selected_is_left_alone(self) -> None:
        raw = bytes.fromhex("FFFF3F0F000000FF")
        self.assertEqual(self.h.patch_signal(NM_TGW, raw, "Awake_Diag_Actv", 1), bytes.fromhex("FFFF3F0F020000FF"))

    def test_short_data_is_padded_to_the_message_length(self) -> None:
        self.assertEqual(self.h.patch_signal(TGW_A1, b"", "TGW_DISP_STAT", 2), A1_RAW)

    def test_values_that_do_not_fit_are_refused_with_a_reason(self) -> None:
        self.assertIsNone(self.h.patch_signal(TGW_A1, A1_RAW, "HSW_RQ_TGW", 4))            # 2 bit: 0...3
        self.assertIn("does not fit", self.h.last_encode_error)
        self.assertIsNone(self.h.patch_signal(TGW_A1, A1_RAW, "HSW_RQ_TGW", -1))
        self.assertIsNone(self.h.patch_signal(TGW_A1, A1_RAW, "No_Such", 1))
        self.assertIn("not part of", self.h.last_encode_error)
        absent = next(i for i in range(0x7FF, 0, -1) if self.h.get_message(i) is None)
        self.assertIsNone(self.h.patch_signal(absent, A1_RAW, "HSW_RQ_TGW", 1))
        self.assertIn("No DBC message", self.h.last_encode_error)

    def test_bit_layout_agrees_with_cantools_for_every_plain_message(self) -> None:
        """patch_signal on zero bytes == cantools packing that one signal, for all signals of all
        non-multiplexed messages (little and big endian, signed and unsigned, scaled)."""
        rng = random.Random(7)
        checked = 0
        for msg in self.h.get_all_messages():
            if msg.is_multiplexed():
                continue
            for sig in msg.signals:
                if getattr(sig, "is_float", False):
                    continue
                low = -(1 << (sig.length - 1)) if sig.is_signed else 0
                high = (1 << (sig.length - 1)) - 1 if sig.is_signed else (1 << sig.length) - 1
                raw = rng.choice((low, high, rng.randint(low, high)))
                value = raw if (sig.scale == 1 and sig.offset == 0) else raw * sig.scale + sig.offset
                want = msg.encode({s.name: (s.offset if s is not sig else value) for s in msg.signals},
                                  padding=False, strict=False)
                got = self.h.patch_signal(msg.frame_id, bytes(msg.length), sig.name, value)
                self.assertEqual(got, want, f"{msg.name}.{sig.name}")
                checked += 1
        self.assertGreater(checked, 200)

    def test_big_endian_bit_numbering(self) -> None:
        sig = SimpleNamespace(byte_order="big_endian", start=11, length=12)
        self.assertEqual(DBCHandler._bit_positions(sig), list(reversed([11, 10, 9, 8, 23, 22, 21, 20, 19, 18, 17, 16])))
        single = SimpleNamespace(byte_order="big_endian", start=7, length=8)
        self.assertEqual(DBCHandler._bit_positions(single), [0, 1, 2, 3, 4, 5, 6, 7])


@unittest.skipUnless(os.path.isfile(DBC_FILES[1]), "the project DBC file is not present")
class SignalEditorTests(unittest.TestCase):
    """The Trace page: select a transmit row, edit a signal value, look at the data bytes."""

    def setUp(self) -> None:
        self.app = qapp()
        self.panel = SendPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_dbc(loaded(DBC_FILES[1]))

    def edit(self, row: int, signal: str, value) -> str:
        self.panel._table.setCurrentCell(row, 0)
        self.app.processEvents()
        table = self.panel._sig_table
        names = {table.item(r, 0).text(): r for r in range(table.rowCount())}
        table.item(names[signal], 1).setText(str(value))
        self.app.processEvents()
        return self.panel._table.item(row, 4).text()

    def test_the_default_rows_show_their_signals(self) -> None:
        self.panel._table.setCurrentCell(0, 0)
        table = self.panel._sig_table
        shown = {table.item(r, 0).text(): table.item(r, 1).text() for r in range(table.rowCount())}
        self.assertEqual((shown["NM_Mode"], shown["NM_Ud_Srv"], shown["Nw_Id"]), ("255", "255", "255"))
        self.panel._table.setCurrentCell(1, 0)
        self.assertEqual(self.panel._sig_label.text().split("(")[0].strip(), "TGW_A1")

    def test_editing_nm_mode_no_longer_changes_the_selector_byte(self) -> None:
        self.assertEqual(self.edit(0, "NM_Mode", 5), "05 FF 3F FF 00 00 00 FF")
        self.assertEqual(self.edit(0, "Nw_Id", 18), "05 FF 3F FF 00 00 00 12")

    def test_editing_tgw_a1(self) -> None:
        self.assertEqual(self.edit(1, "FL_HS_RQ_TGW", 3), "00 02 30 00 00 00 00 00")

    def test_a_value_that_does_not_fit_is_reported_and_the_data_is_unchanged(self) -> None:
        self.assertEqual(self.edit(1, "HSW_RQ_TGW", 9), "00 02 00 00 00 00 00 00")
        self.assertIn("Cannot encode", self.panel._sig_label.text())


if __name__ == "__main__":
    unittest.main()
