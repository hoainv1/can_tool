"""Four CAN channels end to end: the worker (routing, stamping, neoVI sharing one Bus, failures), the Send and
UDS panels (which channel a frame goes out on) and the main window (labels, refusing a channel that is closed)."""
from __future__ import annotations

import os
import queue
import sys
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import can  # noqa: E402
from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from core import can_worker  # noqa: E402

_app = QApplication.instance() or QApplication([])


def cfg(bus, interface, channel, serial=None, bitrate=500000):
    out = {"bus": bus, "interface": interface, "channel": channel, "bitrate": bitrate}
    if serial:
        out["serial"] = serial
    return out


def frame(channel=None, arbitration_id=0x123, data=b"\x01\x02"):
    return can.Message(arbitration_id=arbitration_id, data=data, channel=channel, is_extended_id=False)


class FakeBus:
    """What python-can's Bus is to the worker: recv / send / shutdown."""

    NETIDS = {"HSCAN2": 2}

    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.sent = []
        self.inbox = queue.Queue()
        self.closed = False
        self.recv_error = None
        if kwargs["interface"] == "neovi":           # NeoViBus resolves the network names to ids, in order
            channels = kwargs["channel"] if isinstance(kwargs["channel"], list) else [kwargs["channel"]]
            self.channels = [c if isinstance(c, int) else self.NETIDS[c] for c in channels]

    def recv(self, timeout=None):
        if self.recv_error is not None:
            raise self.recv_error
        try:
            return self.inbox.get(timeout=min(timeout or 0.01, 0.02))
        except queue.Empty:
            return None

    def send(self, msg, timeout=None):
        self.sent.append(msg)

    def shutdown(self):
        self.closed = True


def wait_for(condition, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


class WorkerCase(unittest.TestCase):
    """CANWorker.run() on a plain thread, python-can's Bus replaced by FakeBus."""

    def start(self, configs, fail_open=None):
        """Start the worker; ``fail_open`` = index of the Bus() call that raises a CanError."""
        self.made = []
        self.received, self.errors = [], []
        self.gone = threading.Event()

        def make_bus(**kwargs):
            if fail_open is not None and len(self.made) == fail_open:
                raise can.CanError("boom")
            bus = FakeBus(kwargs)
            self.made.append(bus)
            return bus

        patcher = mock.patch.object(can_worker.can.interface, "Bus", make_bus)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.worker = can_worker.CANWorker(configs=configs)
        # direct connections: no event loop runs in these tests
        self.worker.message_received.connect(self.received.append, Qt.DirectConnection)
        self.worker.error_occurred.connect(self.errors.append, Qt.DirectConnection)
        self.worker.disconnected.connect(self.gone.set, Qt.DirectConnection)
        self.thread = threading.Thread(target=self.worker.run, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)

    def finish(self):
        self.worker.stop()
        self.thread.join(5)

    def connected(self, count):
        self.assertTrue(wait_for(lambda: len(self.worker.buses) == count), f"buses: {self.worker.buses}")


class WorkerTests(WorkerCase):
    def test_every_channel_gets_a_bus_and_frames_are_stamped_with_the_bus_number(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1", bitrate=500000), cfg(2, "pcan", "PCAN_USBBUS2", bitrate=250000)])
        self.connected(2)
        self.assertEqual(self.worker.buses, [1, 2])
        self.assertEqual([(b.kwargs["channel"], b.kwargs["bitrate"]) for b in self.made],
                         [("PCAN_USBBUS1", 500000), ("PCAN_USBBUS2", 250000)])
        self.made[1].inbox.put(frame(channel="PCAN_USBBUS2", arbitration_id=0x222))
        self.made[0].inbox.put(frame(channel="PCAN_USBBUS1", arbitration_id=0x111))
        self.assertTrue(wait_for(lambda: len(self.received) == 2))
        self.assertEqual(sorted((m.arbitration_id, m.channel) for m in self.received), [(0x111, 1), (0x222, 2)])

    def test_send_goes_to_the_bus_of_the_message_and_the_callers_message_is_not_touched(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1"), cfg(2, "pcan", "PCAN_USBBUS2")])
        self.connected(2)
        msg = frame(channel=2)
        self.assertTrue(self.worker.send(msg))
        self.assertEqual(len(self.made[0].sent), 0)
        self.assertEqual([m.channel for m in self.made[1].sent], ["PCAN_USBBUS2"])   # the hardware channel
        self.assertEqual(msg.channel, 2)                                             # the caller's frame is as it was
        self.assertTrue(self.worker.send(frame(channel=None)))                       # no channel = CAN1
        self.assertEqual(len(self.made[0].sent), 1)

    def test_a_channel_that_is_not_connected_refuses_quietly(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1")])
        self.connected(1)
        self.assertFalse(self.worker.send(frame(channel=3)))
        self.assertEqual(self.errors, [])
        self.assertEqual(self.made[0].sent, [])

    def test_the_old_single_channel_arguments_are_can1(self) -> None:
        self.made = []
        with mock.patch.object(can_worker.can.interface, "Bus", lambda **kw: self.made.append(FakeBus(kw)) or self.made[-1]):
            worker = can_worker.CANWorker("pcan", "PCAN_USBBUS1", 500000)
            self.assertEqual(worker.configs, [cfg(1, "pcan", "PCAN_USBBUS1")])
        with self.assertRaises(ValueError):
            can_worker.CANWorker(configs=[])

    def test_neovi_channels_of_one_device_share_one_bus(self) -> None:
        self.start([cfg(1, "neovi", "1", serial="VC1"), cfg(2, "neovi", "HSCAN2", serial="VC1")])
        self.connected(2)
        self.assertEqual(len(self.made), 1)
        kwargs = self.made[0].kwargs
        self.assertEqual((kwargs["channel"], kwargs["serial"]), ([1, "HSCAN2"], "VC1"))
        self.assertNotIn("bitrate", kwargs)
        bus = self.made[0]
        bus.inbox.put(frame(channel=2, arbitration_id=0x2))          # python-can reports the network id
        bus.inbox.put(frame(channel=1, arbitration_id=0x1))
        self.assertTrue(wait_for(lambda: len(self.received) == 2))
        self.assertEqual(sorted((m.arbitration_id, m.channel) for m in self.received), [(1, 1), (2, 2)])
        self.worker.send(frame(channel=2))
        self.worker.send(frame(channel=1))
        self.assertEqual([m.channel for m in bus.sent], [2, 1])      # the network id each channel lives on

    def test_a_bus_that_cannot_be_opened_names_its_channel_and_closes_the_others(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1"), cfg(2, "pcan", "PCAN_USBBUS2")], fail_open=1)
        self.assertTrue(self.gone.wait(3))
        self.assertEqual(len(self.errors), 1)
        self.assertIn("CAN2", self.errors[0])
        self.assertIn("boom", self.errors[0])
        self.assertTrue(self.made[0].closed)
        self.assertEqual(self.worker.buses, [])

    def test_a_single_channel_error_has_no_channel_prefix(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1")], fail_open=0)
        self.assertTrue(self.gone.wait(3))
        self.assertEqual(self.errors, ["CAN error: boom"])

    def test_a_reader_that_fails_stops_everything_and_says_which_channel(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1"), cfg(2, "pcan", "PCAN_USBBUS2")])
        self.connected(2)
        self.made[1].recv_error = OSError("cable pulled")
        self.assertTrue(self.gone.wait(3))
        self.assertEqual(len(self.errors), 1)
        self.assertIn("CAN2", self.errors[0])
        self.assertIn("OS error: cable pulled", self.errors[0])
        self.assertTrue(all(b.closed for b in self.made))

    def test_stop_closes_every_bus(self) -> None:
        self.start([cfg(1, "pcan", "PCAN_USBBUS1"), cfg(2, "kvaser", "0")])
        self.connected(2)
        self.worker.stop()
        self.assertTrue(self.gone.wait(3))
        self.assertTrue(all(b.closed for b in self.made))
        self.assertEqual(self.errors, [])
        self.assertFalse(self.worker.send(frame(channel=1)))


class SendPanelTests(unittest.TestCase):
    """Every transmit row has a CAN box; the frame goes out on the channel chosen in it."""

    def setUp(self) -> None:
        from ui.send_panel import SendPanel, _COL_CH
        self.col = _COL_CH
        self.panel = SendPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_enabled(True)

    def combo(self, row):
        return self.panel._table.cellWidget(row, self.col)

    def items(self, row):
        combo = self.combo(row)
        return [combo.itemText(i) for i in range(combo.count())]

    def test_before_anything_is_assigned_a_row_is_sent_on_can1(self) -> None:
        self.assertEqual(self.items(0), ["CAN1"])
        sent = []
        self.panel.send_requested.connect(sent.append)
        self.panel._emit_row(0)
        self.assertEqual(sent[0].channel, 1)

    def test_a_row_is_sent_on_the_channel_it_is_set_to(self) -> None:
        self.panel.set_channels([1, 2, 3])
        self.assertEqual(self.items(1), ["CAN1", "CAN2", "CAN3"])
        self.combo(1).setCurrentIndex(2)
        sent = []
        self.panel.send_requested.connect(sent.append)
        self.panel._emit_row(0)
        self.panel._emit_row(1)
        self.assertEqual([m.channel for m in sent], [1, 3])

    def test_a_row_keeps_its_channel_while_it_is_offered_and_falls_back_when_it_is_not(self) -> None:
        self.panel.set_channels([1, 2, 3])
        self.combo(0).setCurrentIndex(1)                       # CAN2
        self.panel.set_channels([2, 3])
        self.assertEqual((self.items(0), self.combo(0).currentData()), (["CAN2", "CAN3"], 2))
        self.panel.set_channels([1, 3])
        self.assertEqual(self.combo(0).currentData(), 1)       # CAN2 is gone: the first one
        self.panel.set_channels([])                            # nothing assigned yet: CAN1 again
        self.assertEqual(self.items(0), ["CAN1"])

    def test_new_rows_start_on_the_first_channel(self) -> None:
        self.panel.set_channels([2, 4])
        self.panel._on_add_row()
        last = self.panel._table.rowCount() - 1
        self.assertEqual(self.items(last), ["CAN2", "CAN4"])
        self.assertEqual(self.combo(last).currentData(), 2)


class UdsPanelTests(unittest.TestCase):
    """The UDS dialogue runs on one CAN channel: requests go out on it and only its frames are read."""

    def setUp(self) -> None:
        from ui.uds_panel import UDSPanel
        self.panel = UDSPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_enabled(True)
        self.sent, self.raw, self.responses = [], [], []
        self.panel.send_frame_requested.connect(self.sent.append)
        self.panel.raw_frame_received.connect(self.raw.append)
        self.panel.response_received.connect(self.responses.append)

    def choose(self, bus):
        self.panel.set_channels([1, 2, 3, 4])
        self.panel._bus_combo.setCurrentIndex(self.panel._bus_combo.findData(bus))

    def test_can1_is_the_channel_until_others_are_assigned(self) -> None:
        self.assertEqual(self.panel.bus, 1)
        self.panel.send_pdu(bytes([0x10, 0x01]))
        self.assertEqual([m.channel for m in self.sent], [1])

    def test_requests_flow_control_and_tester_present_go_out_on_the_selected_channel(self) -> None:
        self.choose(3)
        self.assertEqual(self.panel.bus, 3)
        self.panel.send_pdu(bytes([0x10, 0x01]))                            # single frame
        self.panel.send_pdu(bytes([0x2E, 0xF1, 0x90]) + bytes(range(12)))   # first frame; the rest waits for FC
        self.panel.send_functional_pdu(bytes([0x3E, 0x80]), tx_id=0x7DF)
        self.panel._send_tester_present()
        self.panel._send_fc()
        self.assertEqual(len(self.sent), 5)
        self.assertEqual({m.channel for m in self.sent}, {3})
        self.assertEqual({m.channel for m in self.panel._isotp_encode(bytes(20))}, {3})

    def test_only_frames_of_the_selected_channel_are_read(self) -> None:
        self.choose(2)
        self.panel.send_pdu(bytes([0x10, 0x01]))
        positive = bytes([0x02, 0x50, 0x01, 0xCC, 0xCC, 0xCC, 0xCC, 0xCC])
        rx = self.panel.rx_id
        self.panel.on_frame_received(frame(channel=1, arbitration_id=rx, data=positive))      # same ID, other channel
        self.panel.on_frame_received(frame(channel=None, arbitration_id=rx, data=positive))   # None means CAN1
        self.assertEqual((self.raw, self.responses), ([], []))
        self.panel.on_frame_received(frame(channel=2, arbitration_id=rx, data=positive))
        self.assertEqual(len(self.raw), 1)
        self.assertEqual(len(self.responses), 1)
        self.assertTrue(self.responses[0]["positive"])

    def test_the_selection_survives_set_channels_while_it_is_still_offered(self) -> None:
        self.choose(3)
        self.panel.set_channels([2, 3])
        self.assertEqual(self.panel.bus, 3)
        self.panel.set_channels([1, 2])
        self.assertEqual(self.panel.bus, 1)


class MainWindowChannelTests(unittest.TestCase):
    """The window passes the assigned channels on, labels the trace CANn and refuses a closed channel."""

    @classmethod
    def setUpClass(cls) -> None:
        from ui.main_window import MainWindow
        cls.win = MainWindow()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.win._connected = cls.win._running = False
        cls.win.close()

    def setUp(self) -> None:
        w = self.win
        w._last_cfgs = [cfg(1, "neovi", "1", serial="VC1"), cfg(2, "neovi", "HSCAN2", serial="VC1")]
        w._set_channels(w._last_cfgs)
        w._connected = w._running = True
        w._pending.clear()
        self.worker = mock.Mock()
        self.worker.buses = [1, 2]
        self.worker.send.return_value = True
        w._worker = self.worker
        self.added = []
        patcher = mock.patch.object(w._trace_model, "add_entry", lambda entry, decoded=None: self.added.append(entry))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.reset)

    def reset(self) -> None:
        w = self.win
        w._worker = None
        w._connected = w._running = False
        w._pending.clear()
        w._last_cfgs = []
        w._set_channels([])
        w._refresh_ui_state()

    def test_the_assigned_channels_are_offered_to_the_send_and_uds_panels(self) -> None:
        w = self.win
        from ui.send_panel import _COL_CH
        combo = w._send_panel._table.cellWidget(0, _COL_CH)
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], ["CAN1", "CAN2"])
        self.assertEqual([w._uds_panel._bus_combo.itemText(i) for i in range(w._uds_panel._bus_combo.count())],
                         ["CAN1", "CAN2"])

    def test_the_connection_card_names_every_channel(self) -> None:
        w = self.win
        w._refresh_ui_state()
        detail = w._sidebar._detail.text()
        self.assertIn("CAN1", detail)
        self.assertIn("CAN2", detail)
        self.assertIn("HSCAN2", detail)
        self.assertIn("CAN2", w._sb_state.text())

    def test_a_sent_frame_is_traced_with_its_channel_label(self) -> None:
        self.win._on_send_requested(frame(channel=2))
        self.win._on_send_requested(frame(channel=None))
        self.assertEqual([e.channel for e in self.added], ["CAN2", "CAN1"])
        self.assertEqual([c.args[0].channel for c in self.worker.send.call_args_list], [2, None])

    def test_a_received_frame_is_traced_with_its_channel_label(self) -> None:
        self.win._pending.extend([frame(channel=2), frame(channel=1)])
        self.win._flush_pending()
        self.assertEqual([e.channel for e in self.added], ["CAN2", "CAN1"])

    def test_a_channel_that_is_not_connected_is_refused_with_a_hint(self) -> None:
        self.win._on_send_requested(frame(channel=4))
        self.worker.send.assert_not_called()
        self.assertEqual(self.added, [])
        self.assertIn("CAN4", self.win.statusBar().currentMessage())
        self.assertIn("Connect", self.win.statusBar().currentMessage())


if __name__ == "__main__":
    unittest.main()
