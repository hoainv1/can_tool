"""Unit tests for core/intel_hex.py (and the tests/hexgen.py helper they rely on).

Run from the repository root:

    python -m unittest tests.test_intel_hex -v
"""
from __future__ import annotations

import copy
import dataclasses
import inspect
import os
import pathlib
import pickle
import random
import re
import shutil
import struct
import sys
import tempfile
import time
import unittest
import zlib
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:  # allow "python tests/test_intel_hex.py" as well
    sys.path.insert(0, _ROOT)

from core import intel_hex  # noqa: E402
from core.intel_hex import (  # noqa: E402
    HexFormatError,
    HexImage,
    Segment,
    crc32_ieee,
    load_intel_hex,
    parse_intel_hex,
)
from tests.hexgen import (  # noqa: E402
    EOF_RECORD,
    build_intel_hex,
    hex_record,
    pattern_bytes,
    write_intel_hex,
)

EOF = EOF_RECORD

# Numbers from swdownload_flow.md section 4: flash driver (RAM) and application segment.
DRIVER_ADDR = 0x08010A00
DRIVER_SIZE = 0xE00  # 3584
APP_ADDR = 0x10020000
APP_SIZE = 0x1FFF0  # 131056


# ---------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------
def data_rec(offset, data):
    return hex_record(0, offset, data)


def linear_rec(upper):
    """Type 04 record: base address = upper << 16."""
    return hex_record(4, 0, upper.to_bytes(2, "big"))


def segment_rec(value):
    """Type 02 record: base address = value << 4."""
    return hex_record(2, 0, value.to_bytes(2, "big"))


def make_text(*records, eol="\n"):
    return eol.join(records) + eol


def parse_records(*records):
    """Parse the records (an EOF record is appended)."""
    return parse_intel_hex(make_text(*(records + (EOF,))))


OVERLAP_RE = re.compile(r"(\d+) byte\(s\) were overwritten .*\(lowest address 0x([0-9A-F]{8})\)")


def overlap_info(image):
    """(overwritten bytes, lowest overwritten address) taken from the warnings, or None."""
    for warning in image.warnings:
        match = OVERLAP_RE.search(warning)
        if match:
            return int(match.group(1)), int(match.group(2), 16)
    return None


def reference_parse(text):
    """Slow per byte reference parser (the way the old page did it); only types 00/01/02/04.

    Returns ``(blocks, overwritten_bytes, lowest_overwritten_address)``.
    """
    memory = {}
    overwritten = 0
    lowest = None
    base = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        body = bytes.fromhex(line[1:])
        count, offset, rtype = body[0], (body[1] << 8) | body[2], body[3]
        data = body[4:4 + count]
        if rtype == 0:
            for i, value in enumerate(data):
                addr = base + offset + i
                if addr in memory:
                    overwritten += 1
                    if lowest is None or addr < lowest:
                        lowest = addr
                memory[addr] = value
        elif rtype == 1:
            break
        elif rtype == 2:
            base = int.from_bytes(data, "big") << 4
        elif rtype == 4:
            base = int.from_bytes(data, "big") << 16
    blocks = []
    for addr in sorted(memory):
        if blocks and addr == blocks[-1][0] + len(blocks[-1][1]):
            blocks[-1][1].append(memory[addr])
        else:
            blocks.append((addr, bytearray([memory[addr]])))
    return [(addr, bytes(data)) for addr, data in blocks], overwritten, lowest


def crc32_bitwise(data, crc=0):
    """CRC-32 IEEE 802.3 computed bit by bit: reflected 0x04C11DB7 = 0xEDB88320."""
    crc ^= 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xEDB88320 if crc & 1 else crc >> 1
    return crc ^ 0xFFFFFFFF


class HexTestCase(unittest.TestCase):
    def assert_hex_error(self, text, line, *needles):
        """parse_intel_hex(text) must raise HexFormatError mentioning ``line`` (None = no line)."""
        with self.assertRaises(HexFormatError) as ctx:
            parse_intel_hex(text)
        exc = ctx.exception
        self.assertEqual(exc.line, line, str(exc))
        if line is None:
            self.assertFalse(str(exc).startswith("line "), str(exc))
        else:
            self.assertTrue(str(exc).startswith("line %d: " % line), str(exc))
        for needle in needles:
            self.assertIn(needle.lower(), str(exc).lower())
        return exc

    def make_dir(self):
        path = tempfile.mkdtemp(prefix="intel_hex_test_")
        self.addCleanup(shutil.rmtree, path, True)
        return path


# ---------------------------------------------------------------------------------------
# the helper module itself (other test modules trust it)
# ---------------------------------------------------------------------------------------
class HexgenTests(unittest.TestCase):
    def test_pattern_bytes_is_deterministic_and_sized(self):
        for n in (0, 1, 31, 32, 33, 100, 1000):
            data = pattern_bytes(n)
            self.assertEqual(len(data), n)
            self.assertEqual(data, pattern_bytes(n))
            self.assertEqual(data, pattern_bytes(n, 1))
        self.assertEqual(pattern_bytes(0), b"")

    def test_pattern_bytes_seeds_differ_and_prefix_is_stable(self):
        self.assertNotEqual(pattern_bytes(64, 1), pattern_bytes(64, 2))
        self.assertEqual(pattern_bytes(10, 5), pattern_bytes(100, 5)[:10])
        self.assertGreater(len(set(pattern_bytes(1024, 3))), 200)  # looks random, not constant

    def test_pattern_bytes_leaves_global_random_state_alone(self):
        state = random.getstate()
        pattern_bytes(5000, 7)
        self.assertEqual(random.getstate(), state)

    def test_pattern_bytes_rejects_negative_size(self):
        with self.assertRaises(ValueError):
            pattern_bytes(-1)

    def test_hex_record_known_values(self):
        self.assertEqual(hex_record(1, 0), ":00000001FF")
        self.assertEqual(hex_record(4, 0, b"\x00\x01"), ":020000040001F9")
        self.assertEqual(
            hex_record(0, 0x0100, bytes.fromhex("214601360121470136007EFE09D21901")),
            ":10010000214601360121470136007EFE09D2190140")  # the classic Wikipedia record

    def test_hex_record_validation(self):
        with self.assertRaises(ValueError):
            hex_record(0, 0, b"\x00" * 256)
        with self.assertRaises(ValueError):
            hex_record(0, 0x10000, b"\x00")
        with self.assertRaises(ValueError):
            hex_record(0x100, 0, b"")

    def test_build_minimal_file(self):
        self.assertEqual(
            build_intel_hex({0x100: b"\x01\x02\x03"}, eol="\n"),
            ":020000040000FA\n:03010000010203F6\n:00000001FF\n")
        self.assertEqual(build_intel_hex({}, eol="\n"), ":00000001FF\n")
        self.assertEqual(build_intel_hex({0x100: b""}, eol="\n"), ":00000001FF\n")

    def test_build_default_eol_is_crlf_and_applies_to_every_line(self):
        text = build_intel_hex({0: b"\x00"})
        self.assertTrue(text.endswith("\r\n"))
        self.assertEqual(text.count("\r\n"), text.count("\n"))
        self.assertEqual(build_intel_hex({0: b"\x00"}, eol="\n").count("\r"), 0)

    def test_build_records_are_valid_split_and_never_cross_64k(self):
        data = pattern_bytes(0x30000 + 123, 4)
        text = build_intel_hex({0xFFF5: data}, record_len=32, eol="\n")
        base = 0
        placed = bytearray(0x10000 + 0x30000 + 0x1000)
        for line in text.splitlines():
            self.assertTrue(line.startswith(":"))
            body = bytes.fromhex(line[1:])
            self.assertEqual(sum(body) & 0xFF, 0, line)  # checksum
            self.assertEqual(len(body), body[0] + 5, line)  # length field
            offset, rtype = (body[1] << 8) | body[2], body[3]
            if rtype == 4:
                base = int.from_bytes(body[4:6], "big") << 16
            elif rtype == 0:
                self.assertLessEqual(body[0], 32)
                self.assertLessEqual(offset + body[0], 0x10000, "record crosses 64 KiB: " + line)
                placed[base + offset:base + offset + body[0]] = body[4:-1]
            else:
                self.assertEqual(rtype, 1)
        self.assertEqual(bytes(placed[0xFFF5:0xFFF5 + len(data)]), data)

    def test_build_emits_extended_address_when_upper_bits_change(self):
        text = build_intel_hex({0xFFF8: bytes(16)}, eol="\n")
        self.assertEqual(text.splitlines(), [
            ":020000040000FA",
            data_rec(0xFFF8, bytes(8)),
            ":020000040001F9",
            data_rec(0x0000, bytes(8)),
            EOF,
        ])
        # the same upper bits twice -> no second extended record
        text = build_intel_hex([(0x20000, b"\x01"), (0x20010, b"\x02")], eol="\n")
        self.assertEqual(sum(1 for ln in text.splitlines() if ln[7:9] == "04"), 1)

    def test_build_segment_mode(self):
        text = build_intel_hex({0x12340: b"\xAA\xBB"}, segment_mode=True, eol="\n")
        self.assertEqual(text.splitlines(), [":020000021000EC", data_rec(0x2340, b"\xAA\xBB"), EOF])
        text = build_intel_hex({0xFFF8: bytes(16)}, segment_mode=True, eol="\n")
        self.assertEqual(text.splitlines(), [
            ":020000020000FC", data_rec(0xFFF8, bytes(8)),
            ":020000021000EC", data_rec(0, bytes(8)), EOF])
        with self.assertRaises(ValueError):
            build_intel_hex({0xFFFF8: bytes(16)}, segment_mode=True)  # leaves the first MiB

    def test_build_start_linear_record(self):
        text = build_intel_hex({0: b"\x01"}, start_linear=0x08010A00, eol="\n")
        self.assertEqual(text.splitlines()[-2:], [":0400000508010A00E4", EOF])

    def test_build_keeps_the_given_order_and_accepts_mappings_and_pairs(self):
        pairs = [(0x200, b"\x02"), (0x100, b"\x01")]
        self.assertEqual(build_intel_hex(pairs, eol="\n"),
                         build_intel_hex(dict(pairs), eol="\n"))
        self.assertEqual(build_intel_hex(pairs, eol="\n").splitlines()[1:3],
                         [data_rec(0x200, b"\x02"), data_rec(0x100, b"\x01")])
        # bytearray / memoryview data are fine too
        self.assertEqual(build_intel_hex({0: bytearray(b"\x01")}, eol="\n"),
                         build_intel_hex({0: b"\x01"}, eol="\n"))

    def test_build_validation(self):
        for bad in (0, 256, -1):
            with self.assertRaises(ValueError):
                build_intel_hex({0: b"\x00"}, record_len=bad)
        with self.assertRaises(ValueError):
            build_intel_hex({-1: b"\x00"})
        with self.assertRaises(ValueError):
            build_intel_hex({0xFFFFFFFF: b"\x00\x00"})

    def test_build_record_len_one_and_255(self):
        for record_len in (1, 255):
            data = pattern_bytes(1000, record_len)
            image = parse_intel_hex(build_intel_hex({0x4000: data}, record_len=record_len))
            self.assertEqual(image.blocks, (Segment(0x4000, data),))

    def test_write_intel_hex_writes_the_text_byte_for_byte(self):
        folder = tempfile.mkdtemp(prefix="intel_hex_test_")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "x.hex")
        blocks = {0x1000: pattern_bytes(100)}
        write_intel_hex(path, blocks, record_len=8, eol="\r\n")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(),
                             build_intel_hex(blocks, record_len=8, eol="\r\n").encode("ascii"))


# ---------------------------------------------------------------------------------------
# parsing: valid files
# ---------------------------------------------------------------------------------------
class ParseValidTests(HexTestCase):
    WIKIPEDIA = (
        ":10010000214601360121470136007EFE09D2190140\n"
        ":100110002146017E17C20001FF5F16002148011928\n"
        ":10012000194E79234623965778239EDA3F01B2CAA7\n"
        ":100130003F0156702B5E712B722B732146013421C7\n"
        ":00000001FF\n")

    def test_classic_example_without_extended_address_record(self):
        image = parse_intel_hex(self.WIKIPEDIA)
        expected = bytes.fromhex(
            "214601360121470136007EFE09D21901" "2146017E17C20001FF5F160021480119"
            "194E79234623965778239EDA3F01B2CA" "3F0156702B5E712B722B732146013421")
        self.assertEqual(image.blocks, (Segment(0x100, expected),))
        self.assertEqual(image.total_bytes, 64)
        self.assertEqual((image.start_address, image.end_address), (0x100, 0x140))
        self.assertEqual(image.warnings, ())
        self.assertEqual(image.path, "")
        self.assertFalse(image.is_empty)

    def test_path_is_stored(self):
        self.assertEqual(parse_intel_hex(self.WIKIPEDIA, path="a/b.hex").path, "a/b.hex")

    def test_extended_linear_address(self):
        data = bytes(range(16))
        image = parse_records(linear_rec(0x0801), data_rec(0x0A00, data))
        self.assertEqual(image.blocks, (Segment(DRIVER_ADDR, data),))

    def test_extended_segment_address(self):
        data = bytes(range(16))
        image = parse_records(segment_rec(0x1000), data_rec(0x0010, data))
        self.assertEqual(image.blocks, (Segment(0x10010, data),))
        image = parse_records(segment_rec(0x2345), data_rec(0x0010, data))
        self.assertEqual(image.blocks, (Segment(0x23460, data),))

    def test_segment_and_linear_records_replace_each_other(self):
        a, b, c = b"\x0A" * 4, b"\x0B" * 4, b"\x0C" * 4
        image = parse_records(
            linear_rec(0x0001), segment_rec(0x0010), data_rec(0x0000, a),  # base 0x100, not 0x10100
            linear_rec(0x0002), data_rec(0x0000, b),  # base 0x20000
            segment_rec(0x0020), linear_rec(0x0003), data_rec(0x0010, c))  # base 0x30000 only
        self.assertEqual(image.blocks, (
            Segment(0x100, a), Segment(0x20000, b), Segment(0x30010, c)))

    def test_default_base_is_zero_and_base_persists_across_records(self):
        image = parse_records(data_rec(0x10, b"\x01"), linear_rec(5), data_rec(0x10, b"\x02"),
                              data_rec(0x11, b"\x03"))
        self.assertEqual(image.blocks, (Segment(0x10, b"\x01"), Segment(0x50010, b"\x02\x03")))

    def test_lowercase_hex_is_accepted(self):
        text = build_intel_hex({0x08010A00: pattern_bytes(100)}, eol="\n").lower()
        self.assertIn(":00000001ff", text)
        self.assertEqual(parse_intel_hex(text).blocks[0].data, pattern_bytes(100))

    def test_mixed_crlf_lf_and_cr_line_endings(self):
        a, b, c = pattern_bytes(16, 1), pattern_bytes(16, 2), pattern_bytes(16, 3)
        text = (linear_rec(0) + "\r\n" + data_rec(0, a) + "\n" + data_rec(0x10, b) + "\r"
                + data_rec(0x20, c) + "\r\n" + EOF + "\n")
        self.assertEqual(parse_intel_hex(text).blocks, (Segment(0, a + b + c),))

    def test_blank_and_whitespace_lines_and_padding(self):
        a = pattern_bytes(16)
        text = ("\n\n   \n\t\n  " + data_rec(0x10, a) + "  \t\n\n" + "\r\n\r\n   " + EOF + "  \n\n\n")
        image = parse_intel_hex(text)
        self.assertEqual(image.blocks, (Segment(0x10, a),))
        self.assertEqual(image.warnings, ())

    def test_byte_order_mark(self):
        a = pattern_bytes(16)
        image = parse_intel_hex("﻿" + make_text(data_rec(0, a), EOF))
        self.assertEqual(image.blocks, (Segment(0, a),))

    def test_only_eof_gives_an_empty_image(self):
        for text in (EOF, EOF + "\n", EOF + "\r\n", EOF.lower(), "\n\n" + EOF):
            image = parse_intel_hex(text)
            self.assertTrue(image.is_empty)
            self.assertEqual(image.blocks, ())
            self.assertEqual(image.total_bytes, 0)
            self.assertIsNone(image.start_address)
            self.assertIsNone(image.end_address)
            self.assertEqual(image.segments(), [])
            self.assertEqual(image.fill_bytes(), 0)
            self.assertEqual(image.warnings, ())

    def test_start_address_records_are_ignored(self):
        a = pattern_bytes(16)
        image = parse_records(
            hex_record(3, 0, bytes.fromhex("00001234")),  # CS:IP
            linear_rec(0x0801),
            hex_record(5, 0, bytes.fromhex("12345678")),  # must not change the base
            data_rec(0x0A00, a),
            hex_record(5, 0, bytes.fromhex("08010A00")))
        self.assertEqual(image.blocks, (Segment(DRIVER_ADDR, a),))
        self.assertEqual(image.warnings, ())

    def test_start_linear_record_written_by_the_generator_is_ignored(self):
        data = pattern_bytes(300)
        image = parse_intel_hex(build_intel_hex({0x4000: data}, start_linear=0x4000))
        self.assertEqual(image.blocks, (Segment(0x4000, data),))

    def test_zero_length_data_records_are_ignored(self):
        a, b = pattern_bytes(16, 1), pattern_bytes(16, 2)
        image = parse_records(data_rec(0x100, a), data_rec(0x5000, b""), data_rec(0x110, b))
        self.assertEqual(image.blocks, (Segment(0x100, a + b),))  # not split by the empty record
        self.assertTrue(parse_records(data_rec(0x100, b"")).is_empty)

    def test_adjacent_records_merge_and_gaps_split(self):
        a, b, c = pattern_bytes(16, 1), pattern_bytes(16, 2), pattern_bytes(16, 3)
        image = parse_records(data_rec(0x100, a), data_rec(0x110, b), data_rec(0x121, c))
        self.assertEqual(image.blocks, (Segment(0x100, a + b), Segment(0x121, c)))

    def test_unsorted_records_are_sorted_and_touching_runs_merged(self):
        parts = [pattern_bytes(16, i) for i in range(4)]
        # file order: block 3, block 1, block 0, block 2 -> one block 0x1000..0x1040
        image = parse_records(*[data_rec(0x1000 + 16 * i, parts[i]) for i in (3, 1, 0, 2)])
        self.assertEqual(image.blocks, (Segment(0x1000, b"".join(parts)),))
        self.assertEqual(image.warnings, ())

    def test_descending_order_file(self):
        parts = [pattern_bytes(16, 10 + i) for i in range(50)]
        records = [data_rec(0x2000 + 16 * i, parts[i]) for i in reversed(range(50))]
        image = parse_records(*records)
        self.assertEqual(image.blocks, (Segment(0x2000, b"".join(parts)),))

    def test_records_crossing_64k_boundaries(self):
        # the generator splits at the boundary; blocks on both sides join into ONE block
        data = pattern_bytes(0x200, 8)
        image = parse_intel_hex(build_intel_hex({0x1FF00: data}))
        self.assertEqual(image.blocks, (Segment(0x1FF00, data),))
        self.assertEqual(image.warnings, ())
        # a record that itself runs over the boundary just continues linearly (HEX386)
        a, b = pattern_bytes(16, 1), pattern_bytes(8, 2)
        image = parse_records(linear_rec(1), data_rec(0xFFF8, a), linear_rec(2), data_rec(8, b))
        self.assertEqual(image.blocks, (Segment(0x1FFF8, a + b),))
        self.assertEqual(image.warnings, ())

    def test_segment_mode_record_over_the_segment_end_warns_and_continues_linearly(self):
        a = pattern_bytes(16, 1)
        image = parse_records(segment_rec(0x1000), data_rec(0xFFF8, a))
        self.assertEqual(image.blocks, (Segment(0x1FFF8, a),))
        self.assertEqual(len(image.warnings), 1)
        self.assertIn("64 KiB", image.warnings[0])
        self.assertIn("line 2", image.warnings[0])

    def test_highest_possible_address(self):
        a = pattern_bytes(8)
        image = parse_records(linear_rec(0xFFFF), data_rec(0xFFF8, a))
        self.assertEqual(image.blocks, (Segment(0xFFFFFFF8, a),))
        self.assertEqual(image.end_address, 1 << 32)

    def test_data_after_eof_is_ignored_with_a_warning(self):
        a, b = pattern_bytes(16, 1), pattern_bytes(16, 2)
        text = make_text(linear_rec(0), data_rec(0, a), EOF, "garbage", data_rec(0x100, b), "")
        image = parse_intel_hex(text)
        self.assertEqual(image.blocks, (Segment(0, a),))
        self.assertEqual(len(image.warnings), 1)
        self.assertIn("2 non-blank line(s) after the EOF", image.warnings[0])
        self.assertIn("line 4", image.warnings[0])

    def test_only_blank_lines_after_eof_do_not_warn(self):
        image = parse_intel_hex(make_text(data_rec(0, b"\x01"), EOF, "", "  ", "\t"))
        self.assertEqual(image.warnings, ())

    def test_parse_returns_independent_immutable_results(self):
        image = parse_intel_hex(self.WIKIPEDIA)
        self.assertIsInstance(image.blocks, tuple)
        self.assertIsInstance(image.warnings, tuple)
        self.assertIsInstance(image.blocks[0].data, bytes)
        self.assertEqual(parse_intel_hex(self.WIKIPEDIA).blocks, image.blocks)

    def test_roundtrip_with_segment_mode(self):
        data = pattern_bytes(0x1200, 21)
        image = parse_intel_hex(build_intel_hex({0x0FF00: data}, segment_mode=True))
        self.assertEqual(image.blocks, (Segment(0x0FF00, data),))
        self.assertEqual(image.warnings, ())

    def test_roundtrip_with_many_blocks_in_any_order(self):
        blocks = [(0x30000, pattern_bytes(40, 1)), (0x100, pattern_bytes(17, 2)),
                  (0xFFF0, pattern_bytes(48, 3)), (0x08010A00, pattern_bytes(1000, 4))]
        image = parse_intel_hex(build_intel_hex(blocks, record_len=7))
        self.assertEqual(image.blocks, tuple(Segment(a, d) for a, d in sorted(blocks)))

    def test_text_type_is_checked(self):
        with self.assertRaises(TypeError):
            parse_intel_hex(self.WIKIPEDIA.encode("ascii"))


# ---------------------------------------------------------------------------------------
# parsing: invalid files
# ---------------------------------------------------------------------------------------
class ParseErrorTests(HexTestCase):
    GOOD = data_rec(0x100, bytes(range(16)))

    def bad_in_line_5(self, bad, *needles, eol="\n"):
        """A file whose 5th line is ``bad``; lines 1..4 are fine (blank lines count)."""
        text = eol.join(["", linear_rec(0), "  ", self.GOOD, bad, EOF]) + eol
        return self.assert_hex_error(text, 5, *needles)

    def test_checksum_error(self):
        bad = self.GOOD[:-2] + "%02X" % ((int(self.GOOD[-2:], 16) + 1) & 0xFF)
        exc = self.bad_in_line_5(bad, "checksum")
        self.assertIn("0x%s" % self.GOOD[-2:], str(exc))  # tells what was expected

    def test_checksum_error_in_data_byte(self):
        bad = self.GOOD[:12] + "%02X" % (int(self.GOOD[12:14], 16) ^ 0x01) + self.GOOD[14:]
        self.bad_in_line_5(bad, "checksum")

    def test_length_field_larger_than_the_record(self):
        bad = hex_record(0, 0x100, bytes(range(8)))
        bad = ":10" + bad[3:]  # claims 16 data bytes, carries 8
        self.bad_in_line_5(bad, "length")

    def test_length_field_smaller_than_the_record(self):
        bad = ":04" + self.GOOD[3:]  # claims 4 data bytes, carries 16
        self.bad_in_line_5(bad, "length")

    def test_extra_bytes_after_the_checksum(self):
        self.bad_in_line_5(self.GOOD + "00", "length")

    def test_odd_number_of_hex_digits(self):
        self.bad_in_line_5(self.GOOD[:-1], "odd number of hex digits")
        self.bad_in_line_5(self.GOOD + "0", "odd number of hex digits")

    def test_record_too_short(self):
        self.bad_in_line_5(":", "too short")
        self.bad_in_line_5(":00", "too short")
        self.bad_in_line_5(":00000001", "too short")  # checksum missing

    def test_missing_colon(self):
        exc = self.bad_in_line_5(self.GOOD[1:], "does not start with ':'")
        self.assertNotIn("S-record", str(exc))
        self.bad_in_line_5("garbage", "does not start with ':'")
        self.bad_in_line_5("; comment", "does not start with ':'")

    def test_colon_not_at_the_start_of_the_line(self):
        self.bad_in_line_5("x" + self.GOOD, "does not start with ':'")

    def test_motorola_s_record_gets_a_hint(self):
        self.bad_in_line_5("S1130000285F245F2212226A000424290008237C2A", "S-record")

    def test_non_hex_characters(self):
        exc = self.bad_in_line_5(self.GOOD[:10] + "G" + self.GOOD[11:], "invalid character")
        self.assertIn("'G'", str(exc))
        self.assertIn("column 11", str(exc))
        self.bad_in_line_5(self.GOOD[:10] + "１" + self.GOOD[11:], "invalid character")
        self.bad_in_line_5(self.GOOD[:10] + "\x00" + self.GOOD[11:], "invalid character")

    def test_embedded_whitespace_is_not_accepted(self):
        self.bad_in_line_5(self.GOOD[:9] + " " + self.GOOD[9:], "invalid character")
        self.bad_in_line_5(self.GOOD[:11] + "\t" + self.GOOD[11:], "invalid character")

    def test_unknown_record_types(self):
        for rtype in (0x06, 0x07, 0x10, 0xFF):
            with self.subTest(rtype=rtype):
                self.bad_in_line_5(hex_record(rtype, 0, b"\x00\x00"),
                                   "unsupported record type 0x%02X" % rtype)

    def test_wrong_data_length_for_address_records(self):
        cases = [(2, 1), (2, 3), (4, 0), (4, 4), (3, 2), (3, 8), (5, 0), (5, 2)]
        for rtype, length in cases:
            with self.subTest(rtype=rtype, length=length):
                self.bad_in_line_5(hex_record(rtype, 0, bytes(length)),
                                   "type %02d" % rtype, "must carry")

    def test_eof_record_with_data(self):
        text = make_text(self.GOOD, hex_record(1, 0, b"\x00"))
        self.assert_hex_error(text, 2, "end of file record", "must carry 0")

    def test_missing_eof_record(self):
        text = make_text(linear_rec(0), self.GOOD)  # nothing follows the data
        exc = self.assert_hex_error(text, 2, "EOF", "truncated")
        self.assertIn(":00000001FF", str(exc))

    def test_missing_eof_reports_the_last_non_blank_line(self):
        text = make_text(linear_rec(0), self.GOOD, "", "  ", "")
        self.assert_hex_error(text, 2, "truncated")

    def test_file_cut_in_the_middle_of_a_record(self):
        # 20 digits after the ':' = 10 bytes, the record declares 16 data bytes
        self.assert_hex_error(make_text(linear_rec(0), self.GOOD[:21]), 2, "length")
        # an odd cut position is reported as an odd number of digits
        self.assert_hex_error(make_text(linear_rec(0), self.GOOD[:20]), 2, "odd number")

    def test_every_proper_prefix_of_a_record_is_rejected(self):
        # a file cut anywhere inside its last record must never be accepted as complete
        for cut in range(1, len(self.GOOD)):
            with self.subTest(cut=cut):
                with self.assertRaises(HexFormatError) as ctx:
                    parse_intel_hex(make_text(linear_rec(0), self.GOOD[:cut]))
                self.assertEqual(ctx.exception.line, 2)
        # ... and the complete record without an EOF record is rejected too
        with self.assertRaises(HexFormatError):
            parse_intel_hex(make_text(linear_rec(0), self.GOOD))

    def test_empty_and_whitespace_only_text_has_no_eof(self):
        for text in ("", "\n", "  \r\n \r\n"):
            with self.subTest(text=text):
                self.assert_hex_error(text, None, "EOF")

    def test_data_record_runs_past_the_32_bit_address_space(self):
        a = bytes(8)
        text = make_text(linear_rec(0xFFFF), data_rec(0xFFFC, a), EOF)
        self.assert_hex_error(text, 2, "32 bit", "0xFFFFFFFC")
        text = make_text(linear_rec(0xFFFF), data_rec(0xFFFF, bytes(2)), EOF)
        self.assert_hex_error(text, 2, "32 bit")
        # one byte at the very last address is fine
        self.assertEqual(parse_records(linear_rec(0xFFFF), data_rec(0xFFFF, b"\x07")).blocks,
                         (Segment(0xFFFFFFFF, b"\x07"),))

    def test_error_before_eof_wins_over_anything_after_it(self):
        text = make_text(self.GOOD[:-1], EOF)
        self.assert_hex_error(text, 1, "odd")

    def test_garbage_after_eof_is_not_validated(self):
        parse_intel_hex(make_text(self.GOOD, EOF, ":zz", "not hex", self.GOOD[:-1]))

    def test_line_numbers_count_every_physical_line(self):
        bad = self.GOOD[:-2] + "00" if not self.GOOD.endswith("00") else self.GOOD[:-2] + "01"
        for eol in ("\n", "\r\n", "\r"):
            with self.subTest(eol=repr(eol)):
                text = eol.join(["", "", linear_rec(0), "", self.GOOD, bad, EOF]) + eol
                self.assert_hex_error(text, 6, "checksum")
        # line 1 empty, 2 extended address, 3 empty, 4 good record, 5 bad record
        mixed = "\n" + linear_rec(0) + "\r\n\r\n" + self.GOOD + "\r" + bad + "\n" + EOF
        self.assert_hex_error(mixed, 5, "checksum")

    def test_error_in_the_very_first_line(self):
        self.assert_hex_error("zzz\n" + EOF, 1, "does not start with ':'")

    def test_text_starting_with_a_bom_keeps_line_numbers(self):
        self.assert_hex_error("﻿" + make_text(self.GOOD, "oops", EOF), 2)

    def test_binary_junk_is_reported_as_such(self):
        exc = self.assert_hex_error("��\x00\x01 junk\n" + EOF, 1, "binary")
        self.assertIsInstance(exc, ValueError)

    def test_hex_format_error_basics(self):
        exc = HexFormatError("boom")
        self.assertIsInstance(exc, ValueError)
        self.assertIsNone(exc.line)
        self.assertEqual(str(exc), "boom")
        exc = HexFormatError("boom", 12)
        self.assertEqual(str(exc), "line 12: boom")
        self.assertEqual((exc.line, exc.reason), (12, "boom"))
        for clone in (pickle.loads(pickle.dumps(exc)), copy.copy(exc), copy.deepcopy(exc)):
            self.assertEqual((str(clone), clone.line, clone.reason), (str(exc), 12, "boom"))


# ---------------------------------------------------------------------------------------
# overlapping records
# ---------------------------------------------------------------------------------------
class OverlapTests(HexTestCase):
    def test_later_record_wins_on_partial_overlap(self):
        image = parse_records(data_rec(0x100, b"\xAA" * 16), data_rec(0x108, b"\xBB" * 16))
        self.assertEqual(image.blocks, (Segment(0x100, b"\xAA" * 8 + b"\xBB" * 16),))
        self.assertEqual(overlap_info(image), (8, 0x108))
        self.assertEqual(len(image.warnings), 1)

    def test_later_means_later_in_the_file_not_higher_address(self):
        image = parse_records(data_rec(0x108, b"\xBB" * 16), data_rec(0x100, b"\xAA" * 16))
        self.assertEqual(image.blocks, (Segment(0x100, b"\xAA" * 16 + b"\xBB" * 8),))
        self.assertEqual(overlap_info(image), (8, 0x108))

    def test_record_inside_an_earlier_record(self):
        image = parse_records(data_rec(0x100, b"\x11" * 0x40), data_rec(0x110, b"\x22" * 8))
        expected = b"\x11" * 0x10 + b"\x22" * 8 + b"\x11" * (0x40 - 0x18)
        self.assertEqual(image.blocks, (Segment(0x100, expected),))
        self.assertEqual(overlap_info(image), (8, 0x110))

    def test_earlier_record_inside_a_later_record(self):
        image = parse_records(data_rec(0x110, b"\x22" * 8), data_rec(0x100, b"\x11" * 0x40))
        self.assertEqual(image.blocks, (Segment(0x100, b"\x11" * 0x40),))
        self.assertEqual(overlap_info(image), (8, 0x110))

    def test_identical_duplicate_record(self):
        a = pattern_bytes(16)
        image = parse_records(data_rec(0x100, a), data_rec(0x100, a))
        self.assertEqual(image.blocks, (Segment(0x100, a),))
        self.assertEqual(overlap_info(image), (16, 0x100))

    def test_three_overlapping_records_in_a_chain(self):
        image = parse_records(data_rec(0x00, b"\x01" * 16), data_rec(0x08, b"\x02" * 16),
                              data_rec(0x10, b"\x03" * 16))
        self.assertEqual(image.blocks,
                         (Segment(0, b"\x01" * 8 + b"\x02" * 8 + b"\x03" * 16),))
        self.assertEqual(overlap_info(image), (16, 0x08))

    def test_touching_runs_and_an_overlapping_run_in_one_cluster(self):
        # records 1 and 2 touch (one run); record 3 overlaps both
        image = parse_records(data_rec(0x00, b"\x01" * 16), data_rec(0x10, b"\x02" * 16),
                              data_rec(0x08, b"\x03" * 16))
        self.assertEqual(image.blocks, (Segment(0, b"\x01" * 8 + b"\x03" * 16 + b"\x02" * 8),))
        self.assertEqual(overlap_info(image), (16, 0x08))

    def test_overlaps_in_separate_clusters_are_added_up(self):
        image = parse_records(
            data_rec(0x1000, b"\x01" * 8), data_rec(0x1004, b"\x02" * 8),  # 4 bytes at 0x1004
            data_rec(0x5000, b"\xEE" * 8),  # no overlap
            data_rec(0x0100, b"\x03" * 8), data_rec(0x0106, b"\x04" * 8))  # 2 bytes at 0x106
        self.assertEqual(image.blocks, (
            Segment(0x100, b"\x03" * 6 + b"\x04" * 8),
            Segment(0x1000, b"\x01" * 4 + b"\x02" * 8),
            Segment(0x5000, b"\xEE" * 8)))
        self.assertEqual(overlap_info(image), (6, 0x106))  # lowest overwritten address

    def test_segment_and_linear_addressing_of_the_same_byte_overlap(self):
        image = parse_records(
            linear_rec(1), data_rec(0x10, b"\x01" * 8),  # 0x10010
            segment_rec(0x1000), data_rec(0x10, b"\x02" * 8))  # 0x10010 again
        self.assertEqual(image.blocks, (Segment(0x10010, b"\x02" * 8),))
        self.assertEqual(overlap_info(image), (8, 0x10010))

    def test_overlap_across_an_extended_address_record(self):
        image = parse_records(
            linear_rec(0), data_rec(0xFFF8, b"\x01" * 16),  # 0xFFF8..0x10008 (one record)
            linear_rec(1), data_rec(0x0000, b"\x02" * 8))  # 0x10000..0x10008
        self.assertEqual(image.blocks, (Segment(0xFFF8, b"\x01" * 8 + b"\x02" * 8),))
        self.assertEqual(overlap_info(image), (8, 0x10000))

    def test_touching_records_in_any_order_do_not_warn(self):
        a, b = pattern_bytes(16, 1), pattern_bytes(16, 2)
        image = parse_records(data_rec(0x10, b), data_rec(0x00, a))
        self.assertEqual(image.blocks, (Segment(0, a + b),))
        self.assertEqual(image.warnings, ())

    def test_overlap_and_data_after_eof_both_warn(self):
        text = make_text(data_rec(0, b"\x01" * 4), data_rec(2, b"\x02" * 4), EOF, "junk")
        image = parse_intel_hex(text)
        self.assertEqual(len(image.warnings), 2)
        self.assertEqual(overlap_info(image), (2, 2))
        self.assertTrue(any("after the EOF" in w for w in image.warnings))

    def test_random_files_match_the_per_byte_reference(self):
        rng = random.Random(20240607)
        for trial in range(60):
            records = []
            for _ in range(rng.randrange(1, 70)):
                if rng.random() < 0.2:
                    if rng.random() < 0.5:
                        records.append(linear_rec(rng.choice([0, 1, 2])))
                    else:
                        records.append(segment_rec(rng.choice([0, 0x1000, 0x2000])))
                else:
                    offset = rng.choice([rng.randrange(0, 0x60), rng.randrange(0xFFA0, 0x10000),
                                         rng.randrange(0x7FF0, 0x8010)])
                    length = rng.randrange(0, 41)
                    records.append(data_rec(offset, bytes(rng.randrange(256) for _ in range(length))))
            text = make_text(*(records + [EOF]), eol=rng.choice(["\n", "\r\n"]))
            blocks, overwritten, lowest = reference_parse(text)
            image = parse_intel_hex(text)
            with self.subTest(trial=trial):
                self.assertEqual([(b.address, b.data) for b in image.blocks], blocks)
                self.assertEqual(overlap_info(image),
                                 (overwritten, lowest) if overwritten else None)
                # the result never has overlapping or touching blocks
                for prev, nxt in zip(image.blocks, image.blocks[1:]):
                    self.assertLess(prev.end, nxt.address)

    def test_random_non_overlapping_files_match_the_reference(self):
        rng = random.Random(99)
        for trial in range(20):
            addr = 0
            blocks = []
            for _ in range(rng.randrange(1, 12)):
                addr += rng.choice([0, 0, 1, 7, 100, 0xFFFF, 0x10000, 0x12345])
                data = pattern_bytes(rng.randrange(1, 500), rng.randrange(1000))
                blocks.append((addr, data))
                addr += len(data)
            text = build_intel_hex(blocks, record_len=rng.choice([1, 5, 16, 32, 255]))
            expected, overwritten, _ = reference_parse(text)
            self.assertEqual(overwritten, 0)
            with self.subTest(trial=trial):
                image = parse_intel_hex(text)
                self.assertEqual([(b.address, b.data) for b in image.blocks], expected)
                self.assertEqual(image.warnings, ())


# ---------------------------------------------------------------------------------------
# Segment / HexImage objects
# ---------------------------------------------------------------------------------------
class SegmentAndImageTests(unittest.TestCase):
    def test_segment_properties_equality_and_immutability(self):
        seg = Segment(0x1000, b"\x01\x02\x03")
        self.assertEqual((seg.address, seg.data, seg.size, seg.end), (0x1000, b"\x01\x02\x03", 3, 0x1003))
        self.assertEqual(seg, Segment(0x1000, b"\x01\x02\x03"))
        self.assertNotEqual(seg, Segment(0x1001, b"\x01\x02\x03"))
        self.assertEqual(hash(seg), hash(Segment(0x1000, b"\x01\x02\x03")))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            seg.address = 0
        self.assertTrue(dataclasses.is_dataclass(seg))
        self.assertEqual([f.name for f in dataclasses.fields(Segment)], ["address", "data"])

    def test_segment_coerces_bytearray_and_rejects_junk(self):
        self.assertEqual(Segment(0, bytearray(b"ab")).data, b"ab")
        self.assertIs(type(Segment(0, bytearray(b"ab")).data), bytes)
        self.assertEqual(Segment(0, memoryview(b"ab")).data, b"ab")
        self.assertEqual(Segment(0, b"").size, 0)
        for bad in (5, "abc", None):
            with self.assertRaises(TypeError):
                Segment(0, bad)  # Segment(0, 5) must not silently mean 5 zero bytes
        with self.assertRaises(ValueError):
            Segment(-1, b"x")

    def test_segment_repr_stays_small(self):
        seg = Segment(APP_ADDR, bytes(4 * 1024 * 1024))
        text = repr(seg)
        self.assertLess(len(text), 120)
        self.assertIn("0x10020000", text)
        self.assertIn("4194304", text)
        self.assertIn("Segment(address=0x00000100, size=2, data=aabb)",
                      repr(Segment(0x100, b"\xAA\xBB")))

    def test_empty_image_properties(self):
        image = HexImage([])
        self.assertTrue(image.is_empty)
        self.assertEqual(image.blocks, ())
        self.assertEqual(image.total_bytes, 0)
        self.assertIsNone(image.start_address)
        self.assertIsNone(image.end_address)
        self.assertEqual((image.path, image.warnings), ("", ()))
        self.assertEqual(image.segments(), [])
        self.assertEqual(image.segments(max_gap=0), [])
        self.assertEqual(image.fill_bytes(), 0)
        self.assertIn("empty", repr(image))

    def test_image_properties(self):
        image = HexImage([Segment(0x2000, b"\x02" * 8), Segment(0x1000, b"\x01" * 16)],
                         path="x.hex", warnings=["w1", "w2"])
        self.assertEqual(image.blocks, (Segment(0x1000, b"\x01" * 16), Segment(0x2000, b"\x02" * 8)))
        self.assertEqual(image.total_bytes, 24)  # the gap is not counted
        self.assertEqual((image.start_address, image.end_address), (0x1000, 0x2008))
        self.assertFalse(image.is_empty)
        self.assertEqual((image.path, image.warnings), ("x.hex", ("w1", "w2")))
        self.assertIsInstance(image.blocks, tuple)
        self.assertIsInstance(image.warnings, tuple)
        self.assertIn("x.hex", repr(image))

    def test_constructor_merges_touching_and_drops_empty_blocks(self):
        image = HexImage([Segment(0x10, b"BB"), Segment(0x0E, b"AA"), Segment(0x12, b"CC"),
                          Segment(0x500, b""), Segment(0x20, b"D")])
        self.assertEqual(image.blocks, (Segment(0x0E, b"AABBCC"), Segment(0x20, b"D")))
        self.assertEqual(image.total_bytes, 7)

    def test_constructor_rejects_overlapping_blocks(self):
        with self.assertRaises(ValueError):
            HexImage([Segment(0x10, b"AAAA"), Segment(0x12, b"BB")])
        with self.assertRaises(ValueError):
            HexImage([Segment(0x10, b"AAAA"), Segment(0x10, b"B")])

    def test_constructor_accepts_any_sequence_and_keeps_keyword_only_arguments(self):
        image = HexImage((Segment(0, b"x"),), path="p")
        self.assertEqual(image.blocks, (Segment(0, b"x"),))
        with self.assertRaises(TypeError):
            HexImage([], "positional path")  # noqa  (path/warnings are keyword only)

    def test_public_signatures(self):
        def params(func):
            return [(p.name, p.kind, p.default) for p in inspect.signature(func).parameters.values()]

        keyword_only = inspect.Parameter.KEYWORD_ONLY
        positional = inspect.Parameter.POSITIONAL_OR_KEYWORD
        empty = inspect.Parameter.empty
        self.assertEqual(params(HexImage.__init__), [
            ("self", positional, empty), ("blocks", positional, empty),
            ("path", keyword_only, ""), ("warnings", keyword_only, ())])
        self.assertEqual(params(HexImage.segments), [
            ("self", positional, empty), ("max_gap", positional, None),
            ("fill", positional, 0xFF), ("max_bytes", positional, 64 * 1024 * 1024)])
        self.assertEqual(params(HexImage.fill_bytes), [
            ("self", positional, empty), ("max_gap", positional, None)])
        self.assertEqual(params(parse_intel_hex), [
            ("text", positional, empty), ("path", keyword_only, "")])
        self.assertEqual(params(load_intel_hex), [("path", positional, empty)])
        self.assertEqual(params(crc32_ieee), [("data", positional, empty), ("crc", positional, 0)])
        for name in ("HexFormatError", "Segment", "HexImage", "parse_intel_hex",
                     "load_intel_hex", "crc32_ieee"):
            self.assertIn(name, intel_hex.__all__)
        for prop in ("total_bytes", "start_address", "end_address", "is_empty"):
            self.assertIsInstance(getattr(HexImage, prop), property)
        for prop in ("size", "end"):
            self.assertIsInstance(getattr(Segment, prop), property)


# ---------------------------------------------------------------------------------------
# segments() / fill_bytes()
# ---------------------------------------------------------------------------------------
class SegmentsTests(unittest.TestCase):
    @staticmethod
    def image(*blocks):
        return HexImage([Segment(addr, data) for addr, data in blocks])

    def test_single_block_is_returned_as_is(self):
        data = pattern_bytes(100)
        image = self.image((0x1000, data))
        self.assertEqual(image.segments(), [Segment(0x1000, data)])
        self.assertEqual(image.segments(max_gap=0), [Segment(0x1000, data)])
        self.assertEqual(image.fill_bytes(), 0)

    def test_none_gives_one_segment_with_ff_fill(self):
        a, b, c = pattern_bytes(16, 1), pattern_bytes(8, 2), pattern_bytes(4, 3)
        image = self.image((0x1000, a), (0x1020, b), (0x1100, c))
        segments = image.segments()
        self.assertEqual(len(segments), 1)
        seg = segments[0]
        self.assertEqual(seg.address, 0x1000)
        self.assertEqual(seg.size, 0x1104 - 0x1000)  # highest address + 1 - lowest address (md 5.2)
        self.assertEqual(seg.end, image.end_address)
        expected = bytearray(b"\xFF" * seg.size)
        for addr, data in ((0x1000, a), (0x1020, b), (0x1100, c)):
            expected[addr - 0x1000:addr - 0x1000 + len(data)] = data
        self.assertEqual(seg.data, bytes(expected))
        self.assertEqual(image.fill_bytes(), seg.size - image.total_bytes)
        self.assertEqual(image.fill_bytes(), (0x1020 - 0x1010) + (0x1100 - 0x1028))

    def test_custom_fill_value(self):
        image = self.image((0, b"\x01"), (4, b"\x02"))
        self.assertEqual(image.segments()[0].data, b"\x01\xFF\xFF\xFF\x02")
        self.assertEqual(image.segments(fill=0x00)[0].data, b"\x01\x00\x00\x00\x02")
        self.assertEqual(image.segments(None, 0xA5)[0].data, b"\x01\xA5\xA5\xA5\x02")
        for bad in (-1, 256):
            with self.assertRaises(ValueError):
                image.segments(fill=bad)

    def test_max_gap_splits_and_merges(self):
        a, b, c = pattern_bytes(16, 1), pattern_bytes(16, 2), pattern_bytes(16, 3)
        # gaps: 0x10 bytes (0x10..0x20) and 0xD0 bytes (0x30..0x100)
        image = self.image((0x0000, a), (0x0020, b), (0x0100, c))
        self.assertEqual(image.segments(max_gap=0), [Segment(0, a), Segment(0x20, b), Segment(0x100, c)])
        self.assertEqual(image.segments(max_gap=0x0F), [Segment(0, a), Segment(0x20, b), Segment(0x100, c)])
        two = [Segment(0, a + b"\xFF" * 16 + b), Segment(0x100, c)]
        self.assertEqual(image.segments(max_gap=0x10), two)  # a gap of exactly max_gap merges
        self.assertEqual(image.segments(max_gap=0xCF), two)
        merged = Segment(0, a + b"\xFF" * 16 + b + b"\xFF" * 0xD0 + c)
        self.assertEqual(image.segments(max_gap=0xD0), [merged])  # now the big gap merges too
        self.assertEqual(image.segments(max_gap=10 ** 6), [merged])
        self.assertEqual(image.segments(), [merged])

    def test_fill_bytes_matches_segments_for_every_max_gap(self):
        rng = random.Random(5)
        for trial in range(25):
            addr, blocks = rng.randrange(0, 100), []
            for _ in range(rng.randrange(1, 9)):
                data = pattern_bytes(rng.randrange(1, 40), rng.randrange(100))
                blocks.append((addr, data))
                addr += len(data) + rng.randrange(1, 60)
            image = self.image(*blocks)
            for max_gap in (None, 0, 1, 5, 17, 30, 59, 60, 1000):
                with self.subTest(trial=trial, max_gap=max_gap):
                    segments = image.segments(max_gap)
                    self.assertEqual(image.fill_bytes(max_gap),
                                     sum(s.size for s in segments) - image.total_bytes)
                    # the segments cover every block, in order, and keep the data bytes
                    for prev, nxt in zip(segments, segments[1:]):
                        self.assertLess(prev.end, nxt.address)
                        if max_gap is not None:
                            self.assertGreater(nxt.address - prev.end, max_gap)
                    for addr, data in blocks:
                        owner = [s for s in segments if s.address <= addr < s.end]
                        self.assertEqual(len(owner), 1)
                        off = addr - owner[0].address
                        self.assertEqual(owner[0].data[off:off + len(data)], data)

    def test_negative_max_gap_is_rejected(self):
        image = self.image((0, b"a"), (10, b"b"))
        with self.assertRaises(ValueError):
            image.segments(max_gap=-1)
        with self.assertRaises(ValueError):
            image.fill_bytes(-1)

    def test_max_bytes_guard_for_far_apart_regions(self):
        # md numbers: driver (RAM) and application selected in the same file by mistake
        image = self.image((DRIVER_ADDR, pattern_bytes(DRIVER_SIZE, 1)),
                           (APP_ADDR, pattern_bytes(APP_SIZE, 2)))
        size = (APP_ADDR + APP_SIZE) - DRIVER_ADDR
        self.assertEqual(size, 134411760)
        with self.assertRaises(HexFormatError) as ctx:
            image.segments()
        message = str(ctx.exception)
        self.assertIsNone(ctx.exception.line)
        self.assertIn("134,411,760", message)  # how big it would be
        self.assertIn("0x08010A00", message)  # first address
        self.assertIn("0x1003FFEF", message)  # last address
        self.assertIn("0x08011800", message)  # the gap starts here ...
        self.assertIn("0x10020000", message)  # ... and ends here
        with self.assertRaises(HexFormatError):
            image.segments(max_gap=size - 1)  # still merged into one segment
        # allowed when the caller does not merge across the gap, or raises the limit
        self.assertEqual([s.size for s in image.segments(max_gap=0x1000)], [DRIVER_SIZE, APP_SIZE])
        self.assertEqual(len(image.segments(max_bytes=size)), 1)
        self.assertEqual(image.fill_bytes(), size - DRIVER_SIZE - APP_SIZE)

    def test_max_bytes_boundary(self):
        image = self.image((0, b"a" * 100), (900, b"b" * 100))  # one segment of 1000 bytes
        self.assertEqual(image.segments(max_bytes=1000)[0].size, 1000)
        with self.assertRaises(HexFormatError) as ctx:
            image.segments(max_bytes=999)
        self.assertIn("1,000 bytes", str(ctx.exception))
        # the limit applies to every resulting segment, not just to merged ones
        with self.assertRaises(HexFormatError):
            self.image((0, b"a" * 100)).segments(max_bytes=99)
        self.assertEqual(len(self.image((0, b"a" * 100)).segments(max_bytes=100)), 1)

    def test_guard_fires_before_anything_big_is_allocated(self):
        image = self.image((0, b"\x01" * 4), (0xF0000000, b"\x02" * 4))  # 3.75 GiB apart
        with self.assertRaises(HexFormatError) as ctx:
            image.segments()
        self.assertIn("4,026,531,844 bytes", str(ctx.exception))  # 0xF0000004
        self.assertEqual(image.fill_bytes(), 0xF0000000 - 4)  # computed without building anything
        self.assertEqual(image.fill_bytes(0), 0)
        self.assertEqual([s.address for s in image.segments(max_gap=0)], [0, 0xF0000000])

    def test_segments_are_independent_of_each_other(self):
        image = self.image((0, b"a" * 4), (0x100, b"b" * 4))
        first, second = image.segments(), image.segments()
        self.assertEqual(first, second)
        self.assertIsNot(first, second)

    def test_segments_from_parsed_file_with_big_gap_inside_the_limit(self):
        a, b = pattern_bytes(0x100, 1), pattern_bytes(0x100, 2)
        image = parse_intel_hex(build_intel_hex({0x08000000: a, 0x08100000: b}))
        seg, = image.segments()  # 1 MiB gap, well below the 64 MiB limit
        self.assertEqual((seg.address, seg.size), (0x08000000, 0x100000 + 0x100))
        self.assertEqual(seg.data[:0x100], a)
        self.assertEqual(seg.data[-0x100:], b)
        self.assertEqual(seg.data[0x100:-0x100], b"\xFF" * (0x100000 - 0x100))


# ---------------------------------------------------------------------------------------
# the numbers of swdownload_flow.md
# ---------------------------------------------------------------------------------------
class MdNumbersTests(HexTestCase):
    def check_single_segment(self, address, size, seed):
        data = pattern_bytes(size, seed)
        image = parse_intel_hex(build_intel_hex({address: data}))
        self.assertEqual(len(image.blocks), 1)
        segments = image.segments()
        self.assertEqual(len(segments), 1)
        seg = segments[0]
        self.assertEqual((seg.address, seg.size), (address, size))
        self.assertEqual(seg.data, data)
        self.assertEqual(seg.end, address + size)
        crc = crc32_ieee(seg.data)
        self.assertEqual(crc, zlib.crc32(data) & 0xFFFFFFFF)
        return seg, crc

    def test_flash_driver_image(self):
        seg, crc = self.check_single_segment(DRIVER_ADDR, DRIVER_SIZE, 41)
        self.assertEqual(DRIVER_SIZE, 3584)
        # the $34 request of the trace: 34 00 44 08 01 0A 00 00 00 0E 00
        pdu = bytes([0x34, 0x00, 0x44]) + struct.pack(">II", seg.address, seg.size)
        self.assertEqual(pdu, bytes.fromhex("3400440801 0A0000000E00".replace(" ", "")))
        # block split of md 5.3: 1016 bytes per $36, last block 536 bytes
        self.assertEqual(divmod(seg.size, 1016), (3, 536))
        self.assertEqual(struct.pack(">I", crc), crc.to_bytes(4, "big"))

    def test_application_image(self):
        seg, crc = self.check_single_segment(APP_ADDR, APP_SIZE, 42)
        self.assertEqual(APP_SIZE, 131056)
        pdu = bytes([0x34, 0x00, 0x44]) + struct.pack(">II", seg.address, seg.size)
        self.assertEqual(pdu, bytes.fromhex("34004410020000" "0001FFF0"))
        self.assertEqual(divmod(seg.size, 1016), (128, 1008))  # 129 blocks, last one 1008 bytes

    def test_application_with_holes_is_one_segment_filled_with_ff(self):
        blocks = [
            (APP_ADDR, pattern_bytes(0x8000, 11)),
            (APP_ADDR + 0x8100, pattern_bytes(0x4000, 12)),  # 0x100 byte hole in front
            (APP_ADDR + APP_SIZE - 0xF0, pattern_bytes(0xF0, 13)),  # big hole in front
        ]
        expected = bytearray(b"\xFF" * APP_SIZE)
        for addr, data in blocks:
            expected[addr - APP_ADDR:addr - APP_ADDR + len(data)] = data
        image = parse_intel_hex(build_intel_hex(blocks))
        self.assertEqual(len(image.blocks), 3)
        seg, = image.segments()
        self.assertEqual((seg.address, seg.size), (APP_ADDR, APP_SIZE))  # highest + 1 - lowest
        self.assertEqual(seg.data, bytes(expected))
        self.assertEqual(image.fill_bytes(), APP_SIZE - image.total_bytes)
        self.assertEqual(crc32_ieee(seg.data), zlib.crc32(bytes(expected)) & 0xFFFFFFFF)
        # md 5.2: if a hex has big gaps it MAY be split into several segments
        self.assertEqual(len(image.segments(max_gap=0x1000)), 2)

    def test_driver_and_application_in_one_file_cannot_be_merged_by_mistake(self):
        text = build_intel_hex({DRIVER_ADDR: pattern_bytes(DRIVER_SIZE), APP_ADDR: pattern_bytes(APP_SIZE)})
        image = parse_intel_hex(text)
        with self.assertRaises(HexFormatError):
            image.segments()
        self.assertEqual([(s.address, s.size) for s in image.segments(max_gap=0)],
                         [(DRIVER_ADDR, DRIVER_SIZE), (APP_ADDR, APP_SIZE)])


# ---------------------------------------------------------------------------------------
# CRC
# ---------------------------------------------------------------------------------------
class Crc32Tests(unittest.TestCase):
    def test_standard_check_value_and_empty_input(self):
        self.assertEqual(crc32_ieee(b"123456789"), 0xCBF43926)
        self.assertEqual(crc32_ieee(b""), 0)
        self.assertEqual(crc32_ieee(b"", 0x12345678), 0x12345678)

    def test_equals_zlib_and_the_bitwise_definition(self):
        for n, seed in ((1, 1), (100, 2), (3584, 3), (5000, 4)):
            data = pattern_bytes(n, seed)
            self.assertEqual(crc32_ieee(data), zlib.crc32(data) & 0xFFFFFFFF)
            self.assertEqual(crc32_ieee(data), crc32_bitwise(data))

    def test_result_is_an_unsigned_32_bit_int(self):
        for seed in range(20):
            crc = crc32_ieee(pattern_bytes(33, seed))
            self.assertIsInstance(crc, int)
            self.assertTrue(0 <= crc <= 0xFFFFFFFF)

    def test_can_be_computed_in_pieces(self):
        data = pattern_bytes(10000, 8)
        whole = crc32_ieee(data)
        crc = 0
        for start in range(0, len(data), 1016):  # one $36 block at a time
            crc = crc32_ieee(data[start:start + 1016], crc)
        self.assertEqual(crc, whole)
        self.assertEqual(crc32_ieee(b"6789", crc32_ieee(b"12345")), 0xCBF43926)

    def test_accepts_bytearray_and_memoryview(self):
        data = pattern_bytes(64)
        self.assertEqual(crc32_ieee(bytearray(data)), crc32_ieee(data))
        self.assertEqual(crc32_ieee(memoryview(data)), crc32_ieee(data))


# ---------------------------------------------------------------------------------------
# load_intel_hex()
# ---------------------------------------------------------------------------------------
class LoadTests(HexTestCase):
    def write_bytes(self, name, raw):
        path = os.path.join(self.make_dir(), name)
        with open(path, "wb") as handle:
            handle.write(raw)
        return path

    def test_loads_a_file_written_with_crlf(self):
        folder = self.make_dir()
        path = os.path.join(folder, "app.hex")
        data = pattern_bytes(5000, 6)
        write_intel_hex(path, {APP_ADDR: data})
        with open(path, "rb") as handle:
            self.assertIn(b"\r\n", handle.read())
        image = load_intel_hex(path)
        self.assertEqual(image.blocks, (Segment(APP_ADDR, data),))
        self.assertEqual(image.path, path)
        self.assertEqual(image.warnings, ())

    def test_loads_lf_files_and_files_without_a_final_newline(self):
        text = build_intel_hex({0x100: pattern_bytes(40)}, eol="\n").rstrip("\n")
        path = self.write_bytes("lf.hex", text.encode("ascii"))
        self.assertEqual(load_intel_hex(path).blocks, (Segment(0x100, pattern_bytes(40)),))

    def test_utf8_byte_order_mark_is_accepted(self):
        text = build_intel_hex({0x100: pattern_bytes(40)})
        path = self.write_bytes("bom.hex", b"\xef\xbb\xbf" + text.encode("ascii"))
        image = load_intel_hex(path)
        self.assertEqual(image.blocks, (Segment(0x100, pattern_bytes(40)),))
        self.assertEqual(image.warnings, ())

    def test_accepts_pathlike(self):
        path = self.write_bytes("p.hex", build_intel_hex({0: b"\x01"}).encode("ascii"))
        image = load_intel_hex(pathlib.Path(path))
        self.assertEqual(image.blocks, (Segment(0, b"\x01"),))
        self.assertEqual(image.path, path)
        self.assertIsInstance(image.path, str)

    def test_missing_file_raises_oserror(self):
        folder = self.make_dir()
        with self.assertRaises(OSError):
            load_intel_hex(os.path.join(folder, "does_not_exist.hex"))
        with self.assertRaises(OSError):
            load_intel_hex(folder)  # a directory

    def test_empty_file_has_no_eof_record(self):
        path = self.write_bytes("empty.hex", b"")
        with self.assertRaises(HexFormatError) as ctx:
            load_intel_hex(path)
        self.assertIn("EOF", str(ctx.exception))

    def test_file_with_only_the_eof_record(self):
        path = self.write_bytes("eof.hex", b":00000001FF\r\n")
        image = load_intel_hex(path)
        self.assertTrue(image.is_empty)

    def test_undecodable_bytes_become_a_format_error_with_a_line_number(self):
        good = data_rec(0x10, b"\x01\x02")
        raw = (good + "\r\n" + good + "\r\n").encode("ascii") + b":10\xff\xfe00\r\n" + EOF.encode("ascii")
        path = self.write_bytes("bad.hex", raw)
        with self.assertRaises(HexFormatError) as ctx:
            load_intel_hex(path)
        self.assertEqual(ctx.exception.line, 3)
        self.assertIn("line 3", str(ctx.exception))
        self.assertIn("invalid character", str(ctx.exception))

    def test_binary_file_is_rejected_in_line_1(self):
        path = self.write_bytes("fw.bin", bytes(range(256)) * 4)
        with self.assertRaises(HexFormatError) as ctx:
            load_intel_hex(path)
        self.assertEqual(ctx.exception.line, 1)

    def test_utf16_file_gets_a_clear_message(self):
        text = build_intel_hex({0x100: pattern_bytes(16)})
        for encoding in ("utf-16", "utf-16-be"):
            raw = b"\xfe\xff" + text.encode("utf-16-be") if encoding == "utf-16-be" else text.encode(encoding)
            path = self.write_bytes("u16.hex", raw)
            with self.assertRaises(HexFormatError) as ctx:
                load_intel_hex(path)
            self.assertEqual(ctx.exception.line, 1)
            self.assertIn("UTF-16", str(ctx.exception))

    def test_oversized_file_is_refused(self):
        path = self.write_bytes("big.hex", build_intel_hex({0: bytes(200)}).encode("ascii"))
        with mock.patch.object(intel_hex, "MAX_FILE_BYTES", 100):
            with self.assertRaises(HexFormatError) as ctx:
                load_intel_hex(path)
        self.assertIn("larger than", str(ctx.exception))
        self.assertEqual(len(load_intel_hex(path).blocks), 1)  # fine again with the real limit

    def test_file_exactly_at_the_size_limit_is_accepted(self):
        raw = build_intel_hex({0: bytes(4)}).encode("ascii")
        path = self.write_bytes("limit.hex", raw)
        with mock.patch.object(intel_hex, "MAX_FILE_BYTES", len(raw)):
            self.assertEqual(len(load_intel_hex(path).blocks), 1)
        with mock.patch.object(intel_hex, "MAX_FILE_BYTES", len(raw) - 1):
            with self.assertRaises(HexFormatError):
                load_intel_hex(path)


# ---------------------------------------------------------------------------------------
# speed
# ---------------------------------------------------------------------------------------
class PerformanceTests(unittest.TestCase):
    MiB = 1024 * 1024

    def test_four_mib_image_parses_quickly(self):
        data = pattern_bytes(4 * self.MiB, 77)
        text = build_intel_hex({0x10000000: data}, record_len=16)  # ~262k records, CRLF
        self.assertGreater(text.count("\n"), 262144)
        start = time.perf_counter()
        image = parse_intel_hex(text)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2.0, "parsing 4 MiB took %.2f s" % elapsed)
        self.assertEqual(image.blocks, (Segment(0x10000000, data),))
        self.assertEqual(image.warnings, ())

    def test_four_mib_image_with_gaps_and_several_blocks(self):
        blocks = [(0x08000000 + i * 0x100000, pattern_bytes(0x100000 - 0x400, i)) for i in range(4)]
        text = build_intel_hex(blocks, record_len=32, eol="\n")
        start = time.perf_counter()
        image = parse_intel_hex(text)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2.0, "parsing took %.2f s" % elapsed)
        self.assertEqual(image.blocks, tuple(Segment(a, d) for a, d in blocks))
        start = time.perf_counter()
        seg, = image.segments()
        self.assertLess(time.perf_counter() - start, 2.0)
        self.assertEqual(seg.size, 3 * 0x100000 + 0x100000 - 0x400)

    def test_scattered_and_overlapping_records_do_not_need_per_byte_loops(self):
        size = 1 * self.MiB
        first, second = pattern_bytes(size, 1), pattern_bytes(size, 2)
        # every 16 byte record is written twice in a row (second copy wins): 131072 runs
        pairs = []
        for off in range(0, size, 16):
            pairs.append((0x20000000 + off, first[off:off + 16]))
            pairs.append((0x20000000 + off, second[off:off + 16]))
        text = build_intel_hex(pairs)
        start = time.perf_counter()
        image = parse_intel_hex(text)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 3.0, "overlap handling took %.2f s" % elapsed)
        self.assertEqual(image.blocks, (Segment(0x20000000, second),))
        self.assertEqual(overlap_info(image), (size, 0x20000000))

    def test_descending_record_order_is_sorted_quickly(self):
        size = 1 * self.MiB
        data = pattern_bytes(size, 3)
        records = [(0x30000000 + off, data[off:off + 16]) for off in range(size - 16, -1, -16)]
        text = build_intel_hex(records)
        start = time.perf_counter()
        image = parse_intel_hex(text)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 3.0, "sorting took %.2f s" % elapsed)
        self.assertEqual(image.blocks, (Segment(0x30000000, data),))
        self.assertEqual(image.warnings, ())


if __name__ == "__main__":
    unittest.main()
