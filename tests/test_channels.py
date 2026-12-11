"""core.channels: logical CAN channels CAN1 ... CAN4, duplicate hardware and which channels share a Bus."""
from __future__ import annotations

import os
import sys
import types
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from core import channels  # noqa: E402
from core.channels import (  # noqa: E402
    MAX_BUSES, bus_label, describe_config, duplicate_pairs, group_configs, group_serial, is_bus,
    message_bus, normalize_configs, same_hardware,
)


def cfg(bus, interface, channel, serial=None, bitrate=500000):
    out = {"bus": bus, "interface": interface, "channel": channel, "bitrate": bitrate}
    if serial:
        out["serial"] = serial
    return out


class LabelTests(unittest.TestCase):
    def test_up_to_four_channels(self) -> None:
        self.assertEqual(MAX_BUSES, 4)
        self.assertEqual(channels.BUSES, (1, 2, 3, 4))

    def test_bus_label(self) -> None:
        self.assertEqual([bus_label(b) for b in (1, 2, 3, 4)], ["CAN1", "CAN2", "CAN3", "CAN4"])
        self.assertEqual(bus_label(None), "CAN1")
        self.assertEqual(bus_label("3"), "CAN3")
        self.assertEqual(bus_label("HSCAN2"), "HSCAN2")

    def test_is_bus_and_message_bus(self) -> None:
        self.assertTrue(is_bus(4))
        for value in (0, 5, None, "2", True, 2.0):
            self.assertFalse(is_bus(value), value)
        self.assertEqual(message_bus(types.SimpleNamespace(channel=3)), 3)
        self.assertEqual(message_bus(types.SimpleNamespace(channel=None)), 1)
        self.assertEqual(message_bus(types.SimpleNamespace(channel="HSCAN2")), 1)
        self.assertEqual(message_bus(object()), 1)

    def test_describe_config(self) -> None:
        text = describe_config(cfg(1, "pcan", "PCAN_USBBUS1"))
        self.assertIn("pcan", text)
        self.assertIn("PCAN_USBBUS1", text)
        self.assertIn("500000 bps", text)
        self.assertIn("SN VC1", describe_config(cfg(1, "neovi", "1", serial="VC1")))


class NormalizeTests(unittest.TestCase):
    def test_nothing_is_an_empty_list(self) -> None:
        self.assertEqual(normalize_configs(None), [])
        self.assertEqual(normalize_configs([]), [])

    def test_a_config_without_bus_is_can1(self) -> None:
        """The single-channel format of the versions before there were four channels."""
        old = {"interface": "pcan", "channel": "PCAN_USBBUS1", "bitrate": 500000}
        self.assertEqual(normalize_configs(old), [{**old, "bus": 1}])

    def test_a_list_is_sorted_by_bus_and_the_input_is_not_changed(self) -> None:
        a, b = cfg(3, "pcan", "PCAN_USBBUS3"), cfg(2, "pcan", "PCAN_USBBUS2")
        out = normalize_configs([a, b])
        self.assertEqual([c["bus"] for c in out], [2, 3])
        out[0]["bitrate"] = 1
        self.assertEqual(b["bitrate"], 500000)

    def test_bad_entries_are_dropped(self) -> None:
        good = cfg(1, "pcan", "PCAN_USBBUS1")
        junk = [good, cfg(1, "pcan", "PCAN_USBBUS9"), cfg(5, "pcan", "x"), cfg(0, "pcan", "x"),
                {"bus": "2", "interface": "pcan"}, "CAN2", None]
        self.assertEqual(normalize_configs(junk), [good])


class DuplicateTests(unittest.TestCase):
    def test_same_hardware_channel_twice_is_a_duplicate(self) -> None:
        configs = [cfg(1, "pcan", "PCAN_USBBUS1"), cfg(2, "pcan", "PCAN_USBBUS2"), cfg(3, "pcan", "pcan_usbbus1 ")]
        self.assertEqual(duplicate_pairs(configs), [(1, 3)])

    def test_other_interface_or_device_is_not(self) -> None:
        self.assertFalse(same_hardware(cfg(1, "pcan", "0"), cfg(2, "kvaser", "0")))
        self.assertFalse(same_hardware(cfg(1, "neovi", "1", "VC1"), cfg(2, "neovi", "1", "VC2")))
        self.assertTrue(same_hardware(cfg(1, "neovi", "1", "VC1"), cfg(2, "neovi", "1", "VC1")))

    def test_neovi_without_serial_may_be_any_device(self) -> None:
        self.assertTrue(same_hardware(cfg(1, "neovi", "1", "VC1"), cfg(2, "neovi", "1")))

    def test_virtual_channels_may_be_shared_on_purpose(self) -> None:
        self.assertEqual(duplicate_pairs([cfg(1, "virtual", "0"), cfg(2, "virtual", "0")]), [])


class GroupTests(unittest.TestCase):
    def buses(self, groups):
        return [[c["bus"] for c in g] for g in groups]

    def test_every_non_neovi_channel_is_a_bus_of_its_own(self) -> None:
        configs = [cfg(2, "pcan", "PCAN_USBBUS2"), cfg(1, "pcan", "PCAN_USBBUS1"), cfg(3, "vector", "0")]
        self.assertEqual(self.buses(group_configs(configs)), [[1], [2], [3]])

    def test_neovi_channels_of_one_device_share_a_bus(self) -> None:
        configs = [cfg(1, "neovi", "1", "VC1"), cfg(2, "pcan", "PCAN_USBBUS1"),
                   cfg(3, "neovi", "HSCAN2", "VC1"), cfg(4, "neovi", "1", "VC2")]
        groups = group_configs(configs)
        self.assertEqual(self.buses(groups), [[1, 3], [2], [4]])
        self.assertEqual([group_serial(g) for g in groups], ["VC1", None, "VC2"])

    def test_typed_neovi_channel_joins_the_only_named_device(self) -> None:
        groups = group_configs([cfg(1, "neovi", "1", "VC1"), cfg(2, "neovi", "HSCAN3")])
        self.assertEqual(self.buses(groups), [[1, 2]])
        self.assertEqual(group_serial(groups[0]), "VC1")

    def test_neovi_channels_without_any_serial_share_the_first_device(self) -> None:
        groups = group_configs([cfg(1, "neovi", "1"), cfg(2, "neovi", "HSCAN2")])
        self.assertEqual(self.buses(groups), [[1, 2]])
        self.assertIsNone(group_serial(groups[0]))

    def test_typed_neovi_channel_with_two_named_devices_stays_apart(self) -> None:
        groups = group_configs([cfg(1, "neovi", "1", "VC1"), cfg(2, "neovi", "1", "VC2"), cfg(3, "neovi", "HSCAN3")])
        self.assertEqual(self.buses(groups), [[1], [2], [3]])

    def test_empty(self) -> None:
        self.assertEqual(group_configs([]), [])


if __name__ == "__main__":
    unittest.main()
