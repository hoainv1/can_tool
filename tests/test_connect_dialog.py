"""Connect dialog: channel dropdown for every interface python-can can list, driver warnings, neoVI serial."""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from PyQt5.QtWidgets import QApplication  # noqa: E402

from core import can_worker  # noqa: E402
from ui import connect_dialog  # noqa: E402

_app = QApplication.instance() or QApplication([])

NEOVI = [
    {"label": "ICS neoVI SN VC1234 - HS CAN 1", "channel": "1", "serial": "VC1234"},
    {"label": "ICS neoVI SN VC1234 - HS CAN 2", "channel": "HSCAN2", "serial": "VC1234"},
    {"label": "ICS neoVI SN VC9999 - HS CAN 1", "channel": "1", "serial": "VC9999"},
]
PCAN = [{"label": "PCAN_USBBUS1 - PCAN-USB (CAN FD)", "channel": "PCAN_USBBUS1", "serial": None},
        {"label": "PCAN_USBBUS2 - PCAN-USB", "channel": "PCAN_USBBUS2", "serial": None}]
VECTOR = [{"label": "2: VN5610A Channel 3 (CAN FD)", "channel": "2", "serial": None},
          {"label": "3: VN5610A Channel 4 (CAN FD)", "channel": "3", "serial": None}]


def dialog(found, last=None):
    """A ConnectDialog whose hardware search returns ``found`` = {interface: [entries]}."""
    with mock.patch.object(connect_dialog, "list_interface_channels", lambda iface: list(found.get(iface, []))):
        dlg = connect_dialog.ConnectDialog(None, last)
        dlg._found = found                       # for pick(): the later refresh needs the same answer
    return dlg


def pick(dlg, iface, found=None):
    """Select an interface in the dialog (hardware search answered by ``found``)."""
    keys = [k for _, k in connect_dialog.INTERFACES]
    with mock.patch.object(connect_dialog, "list_interface_channels",
                           lambda i: list((found if found is not None else dlg._found).get(i, []))):
        dlg.iface_combo.setCurrentIndex(keys.index(iface))


class DropdownTests(unittest.TestCase):
    def test_vector_lists_the_channels_and_cannot_be_typed(self) -> None:
        dlg = dialog({"vector": VECTOR})
        pick(dlg, "vector")
        self.assertFalse(dlg.channel_combo.isHidden())
        self.assertTrue(dlg.channel_edit.isHidden())
        self.assertFalse(dlg.channel_combo.isEditable())
        self.assertEqual([dlg.channel_combo.itemText(i) for i in range(dlg.channel_combo.count())],
                         [c["label"] for c in VECTOR])
        self.assertEqual(dlg.get_config()["channel"], "2")

    def test_vector_without_channel_blocks_ok_and_asks_for_the_driver(self) -> None:
        dlg = dialog({})
        pick(dlg, "vector")
        self.assertFalse(dlg._ok_btn.isEnabled())
        self.assertIn("Vector driver", dlg._warn_lbl.text())
        self.assertIn("not part of CAN Tool", dlg._warn_lbl.text())

    def test_neovi_has_a_dropdown_and_remembers_which_device(self) -> None:
        dlg = dialog({"neovi": NEOVI})
        self.assertEqual(dlg.get_config(), {"interface": "neovi", "channel": "1", "bitrate": 125000, "serial": "VC1234"})
        dlg.channel_combo.setCurrentIndex(2)
        cfg = dlg.get_config()
        self.assertEqual((cfg["channel"], cfg["serial"]), ("1", "VC9999"))

    def test_neovi_channel_can_also_be_typed(self) -> None:
        dlg = dialog({"neovi": NEOVI})
        self.assertTrue(dlg.channel_combo.isEditable())
        dlg.channel_combo.setEditText("HSCAN3")
        cfg = dlg.get_config()
        self.assertEqual(cfg["channel"], "HSCAN3")
        self.assertNotIn("serial", cfg)

    def test_other_detectable_interfaces_get_a_dropdown_too(self) -> None:
        dlg = dialog({"pcan": PCAN, "kvaser": [], "ixxat": [], "usb2can": []})
        for iface in ("pcan", "kvaser", "ixxat", "usb2can"):
            pick(dlg, iface)
            self.assertFalse(dlg.channel_combo.isHidden(), iface)
            self.assertTrue(dlg.channel_edit.isHidden(), iface)
        pick(dlg, "pcan")
        dlg.channel_combo.setCurrentIndex(1)
        self.assertEqual(dlg.get_config()["channel"], "PCAN_USBBUS2")

    def test_nothing_found_still_allows_typing_and_warns_about_the_driver(self) -> None:
        dlg = dialog({})
        pick(dlg, "pcan")
        self.assertTrue(dlg._ok_btn.isEnabled())
        self.assertEqual(dlg.get_config()["channel"], "PCAN_USBBUS1")          # the hint, editable
        self.assertIn("PEAK PCAN", dlg._warn_lbl.text())
        self.assertIn("install", dlg._warn_lbl.text())

    def test_interfaces_python_can_cannot_list_keep_the_text_box(self) -> None:
        dlg = dialog({})
        for iface in ("socketcan", "slcan", "virtual"):
            pick(dlg, iface)
            self.assertFalse(dlg.channel_edit.isHidden(), iface)
            self.assertTrue(dlg.channel_combo.isHidden(), iface)
        pick(dlg, "slcan")
        dlg.channel_edit.setText("COM7")
        self.assertEqual(dlg.get_config()["channel"], "COM7")
        self.assertTrue(dlg._warn_lbl.isHidden())

    def test_last_connection_is_selected_again(self) -> None:
        last = {"interface": "neovi", "channel": "HSCAN2", "bitrate": 500000, "serial": "VC1234"}
        dlg = dialog({"neovi": NEOVI}, last)
        self.assertEqual(dlg.channel_combo.currentIndex(), 1)
        self.assertEqual(dlg.get_config(), last)
        pcan = dialog({"pcan": PCAN}, {"interface": "pcan", "channel": "PCAN_USBBUS2", "bitrate": 250000})
        self.assertEqual(pcan.get_config()["channel"], "PCAN_USBBUS2")

    def test_last_channel_that_is_gone_is_kept_as_typed_text(self) -> None:
        dlg = dialog({"pcan": PCAN}, {"interface": "pcan", "channel": "PCAN_USBBUS7", "bitrate": 500000})
        self.assertEqual(dlg.get_config()["channel"], "PCAN_USBBUS7")


def use_channel(dlg, bus, found=None):
    """Select CAN``bus`` in the list and tick "Use this channel" (hardware search answered by ``found``)."""
    with mock.patch.object(connect_dialog, "list_interface_channels",
                           lambda i: list((found if found is not None else dlg._found).get(i, []))):
        dlg.channel_list.setCurrentRow(bus - 1)
        dlg.use_cb.setChecked(True)


class AssignChannelsTests(unittest.TestCase):
    """The four CAN channels CAN1 ... CAN4 and the hardware each one is assigned to."""

    def test_four_channels_are_listed_and_only_can1_is_in_use_at_first(self) -> None:
        dlg = dialog({"neovi": NEOVI})
        self.assertEqual(dlg.channel_list.count(), 4)
        self.assertEqual([dlg.channel_list.item(i).text().split("\n")[0] for i in range(4)],
                         ["CAN1", "CAN2", "CAN3", "CAN4"])
        self.assertEqual([c["bus"] for c in dlg.get_configs()], [1])
        self.assertEqual(dlg.get_configs()[0]["channel"], "1")
        self.assertIn("neovi", dlg.channel_list.item(0).text())
        for i in (1, 2, 3):
            self.assertTrue(dlg.channel_list.item(i).text().endswith("not used"))
        self.assertTrue(dlg._ok_btn.isEnabled())

    def test_a_channel_that_is_added_gets_the_next_free_hardware(self) -> None:
        dlg = dialog({"neovi": NEOVI})
        use_channel(dlg, 2)
        cfg = dlg.get_configs()[1]
        self.assertEqual((cfg["bus"], cfg["interface"], cfg["channel"], cfg["serial"]), (2, "neovi", "HSCAN2", "VC1234"))
        use_channel(dlg, 3)                                  # VC9999's network is the one left
        cfg = dlg.get_configs()[2]
        self.assertEqual((cfg["bus"], cfg["channel"], cfg["serial"]), (3, "1", "VC9999"))
        self.assertTrue(dlg._ok_btn.isEnabled())
        self.assertTrue(dlg._conflict_lbl.isHidden())

    def test_the_form_edits_the_channel_that_is_selected_and_the_others_keep_theirs(self) -> None:
        found = {"pcan": PCAN}
        dlg = dialog(found, {"interface": "pcan", "channel": "PCAN_USBBUS1", "bitrate": 500000})
        use_channel(dlg, 2)
        dlg.bitrate_combo.setCurrentText("250000")
        dlg.channel_list.setCurrentRow(0)                    # back to CAN1
        self.assertEqual(dlg.get_config()["channel"], "PCAN_USBBUS1")
        self.assertEqual(dlg.get_config()["bitrate"], 500000)
        dlg.channel_list.setCurrentRow(1)
        self.assertEqual((dlg.get_config()["channel"], dlg.get_config()["bitrate"]), ("PCAN_USBBUS2", 250000))
        self.assertEqual([(c["bus"], c["channel"], c["bitrate"]) for c in dlg.get_configs()],
                         [(1, "PCAN_USBBUS1", 500000), (2, "PCAN_USBBUS2", 250000)])

    def test_two_channels_on_the_same_hardware_block_ok_and_say_which(self) -> None:
        dlg = dialog({"pcan": PCAN}, {"interface": "pcan", "channel": "PCAN_USBBUS1", "bitrate": 500000})
        use_channel(dlg, 3)
        dlg.channel_combo.setCurrentIndex(0)                 # PCAN_USBBUS1 again
        self.assertFalse(dlg._ok_btn.isEnabled())
        self.assertFalse(dlg._conflict_lbl.isHidden())
        self.assertIn("CAN1 and CAN3", dlg._conflict_lbl.text())
        self.assertIn("same hardware", dlg.channel_list.item(0).text())
        dlg.channel_combo.setCurrentIndex(1)                 # PCAN_USBBUS2
        self.assertTrue(dlg._ok_btn.isEnabled())
        self.assertTrue(dlg._conflict_lbl.isHidden())

    def test_virtual_channels_may_share_a_hardware_channel(self) -> None:
        dlg = dialog({}, [{"bus": 1, "interface": "virtual", "channel": "0", "bitrate": 500000},
                          {"bus": 2, "interface": "virtual", "channel": "0", "bitrate": 500000}])
        self.assertTrue(dlg._ok_btn.isEnabled())

    def test_at_least_one_channel_has_to_be_in_use(self) -> None:
        dlg = dialog({"neovi": NEOVI})
        dlg.use_cb.setChecked(False)
        self.assertEqual(dlg.get_configs(), [])
        self.assertFalse(dlg._ok_btn.isEnabled())
        self.assertIn("at least one", dlg._conflict_lbl.text())
        self.assertFalse(dlg._editor.isEnabled())
        dlg.use_cb.setChecked(True)
        self.assertTrue(dlg._ok_btn.isEnabled())

    def test_a_channel_with_nothing_selected_blocks_ok(self) -> None:
        dlg = dialog({})
        pick(dlg, "slcan")
        dlg.channel_edit.setText("")
        self.assertFalse(dlg._ok_btn.isEnabled())
        self.assertIn("CAN1", dlg._conflict_lbl.text())

    def test_several_channels_from_the_last_connection_are_restored(self) -> None:
        last = [{"bus": 4, "interface": "pcan", "channel": "PCAN_USBBUS2", "bitrate": 250000},
                {"bus": 2, "interface": "neovi", "channel": "HSCAN2", "bitrate": 500000, "serial": "VC1234"}]
        dlg = dialog({"neovi": NEOVI, "pcan": PCAN}, last)
        self.assertEqual([c["bus"] for c in dlg.get_configs()], [2, 4])
        self.assertEqual(dlg.get_configs()[0], last[1])
        self.assertEqual(dlg.get_configs()[1], last[0])
        self.assertEqual(dlg.channel_list.currentRow(), 1)                 # CAN2: the first one in use
        self.assertEqual(dlg.get_config(), {k: v for k, v in last[1].items() if k != "bus"})
        dlg.channel_list.setCurrentRow(3)
        self.assertEqual(dlg.get_config()["channel"], "PCAN_USBBUS2")
        self.assertTrue(dlg.channel_list.item(0).text().endswith("not used"))

    def test_a_single_config_without_a_bus_is_can1(self) -> None:
        dlg = dialog({"pcan": PCAN}, {"interface": "pcan", "channel": "PCAN_USBBUS2", "bitrate": 250000})
        self.assertEqual(dlg.get_configs(), [{"interface": "pcan", "channel": "PCAN_USBBUS2", "bitrate": 250000, "bus": 1}])


class ListChannelsTests(unittest.TestCase):
    def detect(self, configs):
        return mock.patch.object(can_worker.can, "detect_available_configs", lambda interfaces=None: configs)

    def test_neovi_gives_two_networks_per_device(self) -> None:
        with self.detect([{"interface": "neovi", "serial": "VC1"}, {"interface": "neovi", "serial": "VC2"}]):
            out = can_worker.list_interface_channels("neovi")
        self.assertEqual([(c["channel"], c["serial"]) for c in out],
                         [("1", "VC1"), ("HSCAN2", "VC1"), ("1", "VC2"), ("HSCAN2", "VC2")])

    def test_pcan_label_names_device_and_fd(self) -> None:
        cfg = {"interface": "pcan", "channel": "PCAN_USBBUS1", "device_name": "PCAN-USB FD", "supports_fd": True}
        with self.detect([cfg]):
            out = can_worker.list_interface_channels("pcan")
        self.assertEqual(out, [{"label": "PCAN_USBBUS1 - PCAN-USB FD (CAN FD)", "channel": "PCAN_USBBUS1", "serial": None}])

    def test_kvaser_label_has_serial(self) -> None:
        cfg = {"interface": "kvaser", "channel": 0, "name": "Kvaser Leaf", "serial_number": 1234}
        with self.detect([cfg]):
            out = can_worker.list_interface_channels("kvaser")
        self.assertEqual(out[0]["channel"], "0")
        self.assertEqual(out[0]["label"], "0 - Kvaser Leaf (SN 1234)")

    def test_a_broken_driver_gives_an_empty_list(self) -> None:
        def boom(interfaces=None):
            raise OSError("driver not installed")
        with mock.patch.object(can_worker.can, "detect_available_configs", boom):
            self.assertEqual(can_worker.list_interface_channels("pcan"), [])

    def test_unlistable_interfaces_give_nothing(self) -> None:
        for iface in ("virtual", "socketcan", "slcan"):
            self.assertEqual(can_worker.list_interface_channels(iface), [])


class WorkerSerialTests(unittest.TestCase):
    def run_worker(self, interface, serial):
        worker = can_worker.CANWorker(interface, "1", 125000, serial=serial)
        seen = {}

        class FakeBus:
            def recv(self, timeout=None):
                worker._running = False
                return None

            def shutdown(self):
                pass

        def make_bus(**kwargs):
            seen.update(kwargs)
            return FakeBus()

        with mock.patch.object(can_worker.can.interface, "Bus", make_bus):
            worker.run()
        return seen

    def test_neovi_device_is_selected_by_serial(self) -> None:
        self.assertEqual(self.run_worker("neovi", "VC9999")["serial"], "VC9999")

    def test_no_serial_is_passed_when_not_chosen_or_not_neovi(self) -> None:
        self.assertNotIn("serial", self.run_worker("neovi", None))
        self.assertNotIn("serial", self.run_worker("pcan", "VC9999"))


if __name__ == "__main__":
    unittest.main()
