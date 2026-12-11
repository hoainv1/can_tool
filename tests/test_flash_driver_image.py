"""A flash driver HEX is *read*, not assumed: address, size and CRC come from the file.

The recorded vFlash trace used a driver at 0x08010A00 (0xE00 B); ``DCSD_flashdrv_v2.6.hex`` is linked
for 0x08010200 (0x290 B).  The tester must follow whatever the HEX says (0x34 / 0x36 / 0x31 FF01 are
built from the image) and must not call a different driver address wrong - only a driver HEX that sits
in the application region (a swapped file) is suspicious.

    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_flash_driver_image -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zlib
from typing import List, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from core.flash_engine import (  # noqa: E402
    EXPECTED_APP_ADDRESS,
    FlashImage,
    FlashSettings,
    driver_placement_warning,
)
from core.intel_hex import load_intel_hex  # noqa: E402
from core.sequence import render_pdu  # noqa: E402
from tests import test_flash_engine as fe  # noqa: E402
from tests.hexgen import pattern_bytes, write_intel_hex  # noqa: E402
from ui import theme  # noqa: E402
from ui.software_download_page import SoftwareDownloadPage  # noqa: E402

V26_HEX = os.path.join(ROOT, "DCSD_flashdrv_v2.6.hex")

TRACE_DRIVER = (0x08010A00, 0xE00)    # swdownload_flow.md 4.2: the recorded trace
V26_DRIVER = (0x08010200, 0x290)      # DCSD_flashdrv_v2.6.hex
DRIVERS: Tuple[Tuple[int, int], ...] = (
    TRACE_DRIVER,
    V26_DRIVER,
    (0x08011000, 1),                  # one byte
    (0x08010200, 1016),               # exactly one 0x36 block
    (0x08010200, 1017),               # one byte more: two blocks
    (0x0801F000, 4096),
)


def _write_hex(directory: str, name: str, address: int, size: int, seed: int = 7) -> Tuple[str, bytes]:
    data = pattern_bytes(size, seed)
    path = os.path.join(directory, name)
    write_intel_hex(path, {address: data})
    return path, data


class HexToImageTests(unittest.TestCase):
    """The HEX file alone decides what the download requests contain."""

    def test_any_driver_address_and_size_is_taken_from_the_file(self) -> None:
        for address, size in DRIVERS:
            with self.subTest(address=f"0x{address:08X}", size=size), tempfile.TemporaryDirectory() as tmp:
                path, data = _write_hex(tmp, "drv.hex", address, size)
                hex_image = load_intel_hex(path)
                self.assertEqual(list(hex_image.warnings), [])
                self.assertEqual(hex_image.fill_bytes(None), 0)
                image = FlashImage.from_hex("Flash driver", hex_image, path)
                self.assertEqual(len(image.segments), 1)
                self.assertEqual((image.start_address, image.size), (address, size))
                self.assertEqual(image.end_address, address + size)
                self.assertEqual(image.crc32, zlib.crc32(data) & 0xFFFFFFFF)

                settings = FlashSettings(driver=image)
                self.assertEqual(
                    render_pdu("34 00 44 {addr:driver} {size:driver}", settings),
                    bytes([0x34, 0x00, 0x44]) + address.to_bytes(4, "big") + size.to_bytes(4, "big"))
                self.assertEqual(
                    render_pdu("31 01 FF 01 00 04 {crc32:driver}", settings),
                    bytes.fromhex("3101FF010004") + image.crc32.to_bytes(4, "big"))
                self.assertIsNone(driver_placement_warning(image))     # never judged by its address


@unittest.skipUnless(os.path.isfile(V26_HEX), "DCSD_flashdrv_v2.6.hex is not in the repository root")
class RealDriverV26Tests(unittest.TestCase):
    """The file the tester was reported with (a start address warning showed up for it)."""

    def test_the_v26_driver_is_one_clean_segment_at_0x08010200(self) -> None:
        hex_image = load_intel_hex(V26_HEX)
        self.assertEqual(list(hex_image.warnings), [])
        self.assertEqual(hex_image.fill_bytes(None), 0)
        image = FlashImage.from_hex("Flash driver", hex_image, V26_HEX)
        self.assertEqual(len(image.segments), 1)
        self.assertEqual((image.start_address, image.end_address - 1, image.size),
                         (0x08010200, 0x0801048F, 656))
        self.assertEqual(image.crc32, 0xACB20479)
        self.assertEqual(image.block_count(1016), 1)

        settings = FlashSettings(driver=image)
        self.assertEqual(render_pdu("34 00 44 {addr:driver} {size:driver}", settings),
                         bytes.fromhex("340044" "08010200" "00000290"))
        self.assertEqual(render_pdu("31 01 FF 01 00 04 {crc32:driver}", settings),
                         bytes.fromhex("3101FF010004" "ACB20479"))
        self.assertIsNone(driver_placement_warning(image))


class DriverPlacementWarningTests(unittest.TestCase):
    def test_only_a_driver_in_the_application_region_is_flagged(self) -> None:
        self.assertIsNone(driver_placement_warning(None))
        for address, _size in (TRACE_DRIVER, V26_DRIVER, (0x08000000, 16), (0x20000000, 16)):
            image = FlashImage.from_bytes("Flash driver", address, b"\x00" * 16)
            self.assertIsNone(driver_placement_warning(image), hex(address))
        swapped = FlashImage.from_bytes("Flash driver", EXPECTED_APP_ADDRESS, b"\x00" * 16)
        text = driver_placement_warning(swapped)
        self.assertIsNotNone(text)
        self.assertIn("0x10020000", text)
        self.assertIn("application HEX", text)


class DriverRequestsOnTheWireTests(fe.EngineCase):
    """The whole default flow with drivers of different geometry: stage F follows the image."""

    def test_stage_f_requests_follow_the_driver_hex(self) -> None:
        for address, size in DRIVERS:
            with self.subTest(address=f"0x{address:08X}", size=size):
                self.setUp()                                   # fresh fake ECU / logs for every driver
                data = pattern_bytes(size, 5)
                drv = FlashImage.from_bytes("Flash driver", address, data)
                eng = self.make(driver=drv)
                ok, msg = self.run_engine(eng)
                self.assertTrue(ok, msg)

                chunks: List[bytes] = [data[o:o + 1016] for o in range(0, size, 1016)]
                expected = ([bytes([0x34, 0x00, 0x44]) + address.to_bytes(4, "big") + size.to_bytes(4, "big")]
                            + [bytes([0x36, n]) + c for n, c in enumerate(chunks, start=1)]
                            + [fe.H("37"),
                               fe.H("31 01 FF 01 00 04") + (zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, "big")])
                phys = self.t.phys
                first = phys.index(expected[0])                # the driver's 0x34 (the application's comes later)
                self.assertEqual(phys[first:first + len(expected)], expected)
                self.assertEqual(phys[first + len(expected)], fe.H("31 01 FF 00"))   # then the erase
                self.assertTrue(any(f"addr 0x{address:08X}, size 0x{size:X} ({size} B)" in line
                                    for line in self.logs), self.logs[-8:])


class ImageInfoTests(unittest.TestCase):
    """What the Software Download page says under the HEX path of each slot."""

    GREEN = property(lambda self: theme.c("ok"))        # the theme tokens the info line uses
    ORANGE = property(lambda self: theme.c("warn"))

    def setUp(self) -> None:
        fe.qapp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.page = SoftwareDownloadPage()
        self.addCleanup(self.page.deleteLater)
        self.page._save_setting = lambda *a, **k: None          # never touch the user's saved settings
        self.page._images = {"driver": None, "app": None}       # ... nor depend on remembered HEX files
        self.page._image_notes = {"driver": [], "app": []}
        self.dialogs: List[Tuple[str, str]] = []
        self.page._warn = lambda title, text: self.dialogs.append((title, text))

    def load(self, key: str, address: int, size: int) -> None:
        path, _ = _write_hex(self.tmp.name, f"{key}_{address:08X}.hex", address, size)
        self.assertTrue(self.page.load_image(key, path), self.dialogs)

    def info(self, key: str) -> str:
        return self.page._rows[key].info.text()

    def colour(self, key: str) -> str:
        sheet = self.page._rows[key].info.styleSheet()
        return self.ORANGE if self.ORANGE in sheet else self.GREEN if self.GREEN in sheet else sheet

    def soft_warnings(self) -> List[str]:
        return self.page._soft_warnings(self.page._collect_settings())

    def test_a_driver_at_another_address_is_not_a_warning(self) -> None:
        for address, size in (V26_DRIVER, TRACE_DRIVER):
            with self.subTest(address=f"0x{address:08X}"):
                self.load("driver", address, size)
                self.assertTrue(self.info("driver").startswith(
                    f"0x{address:08X} - 0x{address + size - 1:08X}   {size} B"), self.info("driver"))
                self.assertNotIn("⚠", self.info("driver"))
                self.assertNotIn("differs", self.info("driver"))
                self.assertEqual(self.colour("driver"), self.GREEN)
                self.assertEqual([w for w in self.soft_warnings() if w.startswith("Flash driver")], [])

    def test_the_block_estimate_is_grammatical(self) -> None:
        self.load("driver", *V26_DRIVER)
        self.assertIn("~1 block of 1016 B", self.info("driver"))
        self.load("driver", 0x08010200, 1017)
        self.assertIn("~2 blocks of 1016 B", self.info("driver"))

    def test_a_driver_in_the_application_region_is_flagged(self) -> None:
        self.load("driver", EXPECTED_APP_ADDRESS, 64)
        self.assertEqual(self.colour("driver"), self.ORANGE)
        self.assertIn("application address 0x10020000", self.info("driver"))
        self.assertTrue(any(w.startswith("Flash driver: it starts at the application address")
                            for w in self.soft_warnings()), self.soft_warnings())

    def test_the_application_address_is_still_checked(self) -> None:
        self.load("app", EXPECTED_APP_ADDRESS, 64)
        self.assertEqual(self.colour("app"), self.GREEN)
        self.assertNotIn("differs", self.info("app"))
        self.assertEqual([w for w in self.soft_warnings() if w.startswith("Application")], [])

        self.load("app", 0x08010200, 64)           # a flash driver HEX in the application slot
        self.assertEqual(self.colour("app"), self.ORANGE)
        self.assertIn("start address differs from the expected 0x10020000", self.info("app"))
        self.assertIn("Application starts at 0x08010200 (expected 0x10020000).", self.soft_warnings())

    def test_clearing_a_slot_clears_its_info(self) -> None:
        self.load("driver", *V26_DRIVER)
        self.page.clear_image("driver")
        self.assertEqual(self.info("driver"), "")

    def test_gap_fill_in_an_application_is_information_not_a_warning(self) -> None:
        """The tool pads HEX holes with 0xFF into ONE segment (md 5.2) - that is normal, not a warning."""
        span = 0xD0000                                      # 0x10020000 .. 0x100EFFFF
        holes = ((0x4000, 500), (0x9000, 300), (0xC0000, 135))     # (offset, length): 935 B in total
        chunks, cursor = {}, 0
        for offset, length in holes + ((span, 0),):
            chunks[EXPECTED_APP_ADDRESS + cursor] = pattern_bytes(offset - cursor, 3)
            cursor = offset + length
        path = os.path.join(self.tmp.name, "app_with_holes.hex")
        write_intel_hex(path, chunks)

        self.assertTrue(self.page.load_image("app", path), self.dialogs)
        image = self.page.image("app")
        self.assertEqual(len(image.segments), 1)                        # ONE segment, holes padded
        self.assertEqual(image.size, span)
        self.assertEqual(image.end_address - image.start_address, image.size)
        self.assertEqual(image.segments[0].data[0x4000:0x4000 + 500], b"\xFF" * 500)
        self.assertIn("(incl. 935 B of 0xFF gap fill)", self.info("app"))
        self.assertNotIn("⚠", self.info("app"))
        self.assertNotIn("md 5.2", self.info("app"))
        self.assertEqual(self.colour("app"), self.GREEN)
        self.assertEqual([w for w in self.soft_warnings() if w.startswith("Application")], [])

        self.page.clear_image("app")                                    # ... and the note goes away
        self.load("app", EXPECTED_APP_ADDRESS, 64)
        self.assertNotIn("gap fill", self.info("app"))


if __name__ == "__main__":
    unittest.main()
