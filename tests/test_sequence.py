"""Unit tests of core.sequence: the sequence model, its JSON form and the validation messages.

No Qt and no CAN needed:

    .venv313/Scripts/python.exe -m unittest tests.test_sequence -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.sequence import (  # noqa: E402
    FORMAT_NAME,
    IMAGE_NAMES,
    FlashSequence,
    MissingImageError,
    SequenceError,
    Step,
    default_sequence,
    describe_stage,
    load_sequence,
    missing_images,
    parse_hex,
    render_detail,
    render_pdu,
    save_sequence,
    sequence_from_dict,
    unmet_reason,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SEQ_DIR = os.path.join(ROOT, "sequences")


class FakeImage:
    """Just enough of core.flash_engine.FlashImage for the placeholders."""

    segments = (object(),)

    def __init__(self, crc: int, size: int, start: int) -> None:
        self.crc32, self.size, self.start_address = crc, size, start

    def block_count(self, chunk: int) -> int:
        return -(-self.size // chunk)


class FakeSettings:
    def __init__(self, **kw: Any) -> None:
        self.functional = True
        self.read_identification = True
        self.fingerprint_before_erase = False
        self.reset_on_failure = True
        self.functional_id = 0x441
        self.security_level = 5
        self.fingerprint = bytes.fromhex("00008B1A0603FFFFFFFF")
        self.app = FakeImage(0xEAACE6E9, 0x1FFF0, 0x10020000)
        self.driver = FakeImage(0x4AE88510, 0xE00, 0x08010A00)
        self.__dict__.update(kw)


def minimal(*steps: Dict[str, Any], **stage_kw: Any) -> Dict[str, Any]:
    stage: Dict[str, Any] = {"code": "A", "title": "Only stage", "steps": list(steps)}
    stage.update(stage_kw)
    return {"stages": [stage]}


def errors_of(data: Any) -> List[str]:
    try:
        sequence_from_dict(data)
    except SequenceError as exc:
        return exc.messages
    raise AssertionError("the sequence was accepted but should have been rejected")


class DefaultSequenceTests(unittest.TestCase):
    def test_default_sequence_is_the_16_stage_h_ota_flow(self) -> None:
        seq = default_sequence()
        self.assertEqual(seq.codes, ("P1", "P2", "P3", "P4") + tuple("ABCDEFGIJKLM"))
        self.assertEqual(len(seq.stages), 16)
        self.assertEqual(seq.stages[12].weight, 6.0)            # J: Transfer Data dominates the run time
        self.assertTrue(all(s.weight == 1.0 for i, s in enumerate(seq.stages) if i != 12))

    def test_json_round_trip_is_lossless(self) -> None:
        seq = default_sequence()
        data = json.loads(json.dumps(seq.to_dict()))
        self.assertEqual(data["format"], FORMAT_NAME)
        self.assertEqual(sequence_from_dict(data), seq)

    def test_save_and_load_a_file_with_options(self) -> None:
        seq = default_sequence()
        options = {"fingerprint": bytes.fromhex("0102"), "functional": False, "p2star_ms": 8000,
                   "security_level": 7}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.json")
            save_sequence(path, seq, options)
            with open(path, encoding="utf-8") as stream:
                raw = json.load(stream)
            self.assertEqual(raw["options"]["fingerprint"], "01 02")
            self.assertEqual(raw["options"]["p2star_ms"], 8000)
            loaded = load_sequence(path)
        self.assertEqual(loaded, seq)
        self.assertEqual(loaded.options, options)

    def test_committed_default_file_matches_the_built_in_flow(self) -> None:
        path = os.path.join(SEQ_DIR, "default_hota.json")
        if not os.path.isfile(path):
            self.skipTest("sequences/default_hota.json not present")
        self.assertEqual(load_sequence(path), default_sequence(),
                         "sequences/default_hota.json drifted from core.sequence.default_sequence()")

    def test_every_committed_sample_loads(self) -> None:
        if not os.path.isdir(SEQ_DIR):
            self.skipTest("no sequences directory")
        names = [n for n in os.listdir(SEQ_DIR) if n.endswith(".json")]
        for name in names:
            with self.subTest(name):
                load_sequence(os.path.join(SEQ_DIR, name))


class ValidationTests(unittest.TestCase):
    def test_minimal_sequence_is_accepted_and_header_is_optional(self) -> None:
        seq = sequence_from_dict(minimal({"type": "request", "pdu": "10 03"}))
        self.assertEqual(seq.name, "Imported sequence")
        self.assertEqual(seq.stages[0].steps[0].pdu, "10 03")
        self.assertEqual(seq.cleanup, ())

    def test_messages_point_at_the_faulty_element(self) -> None:
        msgs = errors_of({
            "stages": [
                {"code": "A", "title": "t", "steps": [{"type": "request", "pdu": "31 01 FF 0"}]},
                {"code": "B", "title": "t", "steps": [{"type": "requset", "pdu": "10 02"}]},
                {"code": "C", "title": "t", "steps": [
                    {"type": "transfer_data", "image": "flash"},
                    {"type": "delay"},
                    {"type": "request", "pdu": "10 02", "colour": 1},
                    {"type": "request", "pdu": "2E F1 5A {fingerprnt}"},
                    {"type": "request", "pdu": "10 02", "requires": ["nope"]},
                ]},
            ],
            "options": {"p2_ms": "fast", "bogus": 1},
        })
        text = "\n".join(msgs)
        self.assertIn("stages[0].steps[0].pdu: odd number of hex digits", text)
        self.assertIn("stages[1].steps[0].type: 'requset' is not valid here", text)
        self.assertIn("stages[2].steps[0].image: must be one of driver, app (got 'flash')", text)
        self.assertIn("stages[2].steps[1]: a 'delay' step needs 'ms'", text)
        self.assertIn("stages[2].steps[2]: unknown key 'colour'", text)
        self.assertIn("stages[2].steps[3].pdu: unknown placeholder {fingerprnt}", text)
        self.assertIn("stages[2].steps[4].requires: unknown condition 'nope'", text)
        self.assertIn("options.p2_ms: must be an integer", text)
        self.assertIn("options.bogus: unknown option", text)

    def test_structure_errors(self) -> None:
        self.assertIn("must contain a JSON object", errors_of([1, 2])[0])
        self.assertIn("stages: must be a non-empty list", "\n".join(errors_of({})))
        self.assertIn("unknown top-level key 'stage'", "\n".join(errors_of({"stage": [], "stages": [
            {"code": "A", "title": "t", "steps": []}]})))
        self.assertIn("is not a sequence file", "\n".join(errors_of({"format": "other", **minimal()})))
        self.assertIn("version: 2 is not supported", "\n".join(errors_of({"version": 2, **minimal()})))

    def test_duplicate_stage_codes_are_rejected(self) -> None:
        msgs = errors_of({"stages": [{"code": "A", "title": "one", "steps": []},
                                     {"code": "A", "title": "two", "steps": []}]})
        self.assertIn("stages[1].code: 'A' is already used by an earlier stage", msgs)

    def test_cleanup_only_allows_simple_steps(self) -> None:
        data = minimal({"type": "request", "pdu": "10 03"})
        data["cleanup"] = [{"type": "transfer_data", "image": "app"}]
        self.assertIn("cleanup[0].type: 'transfer_data' is not valid here", "\n".join(errors_of(data)))

    def test_request_rules(self) -> None:
        text = "\n".join(errors_of(minimal(
            {"type": "request", "pdu": "10 02", "expect": "50", "expect_nrc": ["24"]},
            {"type": "request", "pdu": "10 02", "informative": True, "expect_nrc": ["24"]},
            {"type": "request", "pdu": "22 F1 00", "routine_status": True},
            {"type": "request", "pdu": "10 02", "expect_nrc": [36]},
            {"type": "request", "pdu": "10 02", "expect": "xyz"},
        )))
        self.assertIn("'expect' and 'expect_nrc' exclude each other", text)
        self.assertIn("'informative' and 'expect_nrc' exclude each other", text)
        self.assertIn("routine_status: needs a routine control request", text)
        self.assertIn("expect_nrc: use hex strings of one byte", text)
        self.assertIn("steps[4].expect:", text)

    def test_numbers_levels_and_actions(self) -> None:
        text = "\n".join(errors_of(minimal(
            {"type": "security_access", "level": 6},
            {"type": "request_download", "image": "app", "address": "nonsense"},
            {"type": "request_download", "image": "app", "size": 0},
            {"type": "tester_present", "action": "pause"},
            {"type": "delay", "ms": -5},
            {"type": "delay", "ms": "10"},
        )))
        self.assertIn("level: must be an odd request-seed sub-function", text)
        self.assertIn("address: must be a 32 bit number", text)
        self.assertIn("size: must be a number from 1", text)
        self.assertIn('action: must be "start" or "stop"', text)
        self.assertEqual(text.count(".ms: must be an integer"), 2)

    def test_accepted_spellings(self) -> None:
        seq = sequence_from_dict(minimal(
            {"type": "request_download", "image": "app", "address": "0x10020000", "size": 16},
            {"type": "request", "pdu": "0x10, 0x03", "expect_nrc": "24"},
            {"type": "security_access", "level": "0x05"},
            {"type": "delay", "ms": 0},
            requires="functional"))
        steps = seq.stages[0].steps
        self.assertEqual((steps[0].address, steps[0].size), (0x10020000, 16))
        self.assertEqual(steps[1].expect_nrc, (0x24,))
        self.assertEqual(steps[2].level, 5)
        self.assertEqual(seq.stages[0].requires, ("functional",))

    def test_stage_field_rules(self) -> None:
        text = "\n".join(errors_of({"stages": [
            {"code": "", "title": "t", "steps": []},
            {"code": "WAYTOOLONGCODE", "title": "t", "steps": []},
            {"code": "X", "title": "", "steps": []},
            {"code": "Y", "title": "t", "steps": [], "weight": 0},
            {"code": "Z", "title": "t", "steps": "none"},
            {"code": "W", "title": "t", "steps": [], "colour": "red"},
        ]}))
        self.assertIn("stages[0].code: must be text of 1 to 8 characters", text)
        self.assertIn("stages[1].code: must be text of 1 to 8 characters", text)
        self.assertIn("stages[2].title: must be text of 1 to 60 characters", text)
        self.assertIn("stages[3].weight:", text)
        self.assertIn("stages[4].steps: must be a list", text)
        self.assertIn("stages[5]: unknown key 'colour'", text)

    def test_options_validation_and_types(self) -> None:
        seq = sequence_from_dict({**minimal(), "options": {
            "fingerprint": "AA BB", "functional": False, "p2star_ms": 5000, "security_level": 5}})
        self.assertEqual(seq.options, {"fingerprint": b"\xAA\xBB", "functional": False,
                                       "p2star_ms": 5000, "security_level": 5})
        text = "\n".join(errors_of({**minimal(), "options": {
            "fingerprint": "A", "functional": "yes", "p2star_ms": 5, "tester_present_ms": True,
            "read_identification": 1}}))
        self.assertIn("options.fingerprint:", text)
        self.assertIn("options.functional: must be true or false", text)
        self.assertIn("options.p2star_ms: must be an integer from 1000 to 60000", text)
        self.assertIn("options.tester_present_ms:", text)
        self.assertIn("options.read_identification: must be true or false", text)

    def test_file_level_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.json")
            with open(bad, "w", encoding="utf-8") as stream:
                stream.write('{\n  "stages": [\n    {"code": "A",, }\n  ]\n}\n')
            with self.assertRaises(SequenceError) as ctx:
                load_sequence(bad)
            self.assertIn("not valid JSON", ctx.exception.messages[0])
            self.assertIn("line 3", ctx.exception.messages[0])
            with self.assertRaises(SequenceError) as ctx:
                load_sequence(os.path.join(tmp, "missing.json"))
            self.assertIn("cannot read the file", ctx.exception.messages[0])
            binary = os.path.join(tmp, "bin.json")
            with open(binary, "wb") as stream:
                stream.write(b"\xff\xfe\x00\x80")
            with self.assertRaises(SequenceError):
                load_sequence(binary)

    def test_utf8_bom_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bom.json")
            with open(path, "wb") as stream:
                stream.write(b"\xef\xbb\xbf" + json.dumps(minimal({"type": "delay", "ms": 1})).encode("utf-8"))
            self.assertEqual(len(load_sequence(path).stages), 1)


class PlaceholderTests(unittest.TestCase):
    def test_hex_parsing(self) -> None:
        self.assertEqual(parse_hex("10 83"), b"\x10\x83")
        self.assertEqual(parse_hex("0x10,0x83"), b"\x10\x83")
        self.assertEqual(parse_hex("1083"), b"\x10\x83")
        for bad in ("", "1", "zz", "10 8"):
            with self.assertRaises(ValueError):
                parse_hex(bad)

    def test_render_pdu_resolves_placeholders(self) -> None:
        s = FakeSettings()
        self.assertEqual(render_pdu("2E F1 5A {fingerprint}", s), bytes.fromhex("2EF15A") + s.fingerprint)
        self.assertEqual(render_pdu("31 01 FF 01 00 04 {crc32:app}", s), bytes.fromhex("3101FF010004") + (0xEAACE6E9).to_bytes(4, "big"))
        self.assertEqual(render_pdu("34 00 44 {addr:app} {size:app}", s),
                         bytes.fromhex("340044") + (0x10020000).to_bytes(4, "big") + (0x1FFF0).to_bytes(4, "big"))

    def test_missing_image_is_reported_by_name(self) -> None:
        with self.assertRaises(MissingImageError) as ctx:
            render_pdu("31 01 FF 01 00 04 {crc32:driver}", FakeSettings(driver=None))
        self.assertEqual(ctx.exception.name, "driver")
        self.assertIn("Flash driver HEX is not selected", str(ctx.exception))

    def test_detail_texts(self) -> None:
        s = FakeSettings()
        self.assertEqual(render_detail("verified, CRC {crc32:app}", s), "verified, CRC EAACE6E9")
        self.assertEqual(render_detail("(global {fid})", s), "(global 0x441)")
        self.assertEqual(render_detail("version/variant {data}", s, b"\x01\x00"), "version/variant 01 00")
        # an image that is not there leaves the placeholder visible instead of failing
        self.assertEqual(render_detail("CRC {crc32:driver}", FakeSettings(driver=None)), "CRC {crc32:driver}")

    def test_image_names(self) -> None:
        self.assertEqual(IMAGE_NAMES, ("driver", "app"))


class ConditionTests(unittest.TestCase):
    def test_static_conditions_and_negation(self) -> None:
        from core.sequence import static_lookup
        lookup = static_lookup(FakeSettings(functional=False))
        self.assertEqual(unmet_reason(["functional"], lookup), "functional network messages are off")
        self.assertIsNone(unmet_reason(["!functional"], lookup))
        self.assertEqual(unmet_reason(["!identification"], lookup), "ECU identification is enabled")
        self.assertIsNone(unmet_reason(["driver", "identification"], lookup))

    def test_runtime_conditions_are_met_when_unknown(self) -> None:
        from core.sequence import static_lookup
        self.assertIsNone(unmet_reason(["in_programming", "!check_failed"], static_lookup(FakeSettings())))

    def test_missing_images_follow_the_conditions(self) -> None:
        seq = default_sequence()
        self.assertEqual(missing_images(seq, FakeSettings()), [])
        self.assertEqual(missing_images(seq, FakeSettings(app=None)), ["app"])
        # the flash driver stage needs the driver only while it will run, and it is skipped without one
        self.assertEqual(missing_images(seq, FakeSettings(driver=None)), [])
        custom = sequence_from_dict(minimal({"type": "request", "pdu": "31 01 FF 01 00 04 {crc32:driver}"}))
        self.assertEqual(missing_images(custom, FakeSettings(driver=None)), ["driver"])
        no_images = sequence_from_dict(minimal({"type": "request", "pdu": "10 03"}))
        self.assertEqual(missing_images(no_images, FakeSettings(app=None, driver=None)), [])


class DescribeTests(unittest.TestCase):
    def test_stage_text_comes_from_its_steps(self) -> None:
        seq = sequence_from_dict(minimal(
            {"type": "request", "pdu": "10 03"},
            {"type": "delay", "ms": 250},
            {"type": "functional", "pdu": "85 82"},
            {"type": "functional", "pdu": "28 81 01"},
            {"type": "security_access", "level": 7},
        ))
        text, enabled = describe_stage(seq.stages[0], FakeSettings())
        self.assertTrue(enabled)
        self.assertEqual(text, "10 03 -> wait 250 ms -> global 0x441: 85 82, 28 81 01 -> 27 07 -> seed, 27 08 -> key")

    def test_unmet_stage_is_disabled_with_the_reason(self) -> None:
        seq = sequence_from_dict(minimal({"type": "request", "pdu": "22 F1 00"}, requires="identification"))
        text, enabled = describe_stage(seq.stages[0], FakeSettings(read_identification=False))
        self.assertFalse(enabled)
        self.assertEqual(text, "ECU identification is disabled - skipped")

    def test_missing_image_text(self) -> None:
        seq = sequence_from_dict(minimal({"type": "request_download", "image": "app"},
                                         {"type": "transfer_data", "image": "app"}))
        text, enabled = describe_stage(seq.stages[0], FakeSettings(app=None))
        self.assertTrue(enabled)
        self.assertEqual(text, "no application HEX -> no application HEX")

    def test_steps_with_a_failing_condition_are_left_out(self) -> None:
        seq = sequence_from_dict(minimal(
            {"type": "request", "pdu": "2E F1 5A 00", "requires": ["fingerprint_before_erase"]},
            {"type": "request", "pdu": "31 01 FF 00"}))
        self.assertEqual(describe_stage(seq.stages[0], FakeSettings())[0], "31 01 FF 00")
        self.assertEqual(describe_stage(seq.stages[0], FakeSettings(fingerprint_before_erase=True))[0],
                         "2E F1 5A 00 -> 31 01 FF 00")

    def test_explicit_detail_wins(self) -> None:
        seq = sequence_from_dict(minimal({"type": "delay", "ms": 5}, detail="hand written ({fid})"))
        self.assertEqual(describe_stage(seq.stages[0], FakeSettings())[0], "hand written (0x441)")


class StepModelTests(unittest.TestCase):
    def test_step_images(self) -> None:
        self.assertEqual(Step("request", pdu="31 01 FF 01 00 04 {crc32:app}").images(), ["app"])
        self.assertEqual(Step("transfer_data", image="driver").images(), ["driver"])
        self.assertEqual(Step("request", pdu="10 03").images(), [])

    def test_sequence_helpers(self) -> None:
        seq = default_sequence()
        self.assertIsInstance(seq, FlashSequence)
        self.assertEqual(len(seq.titles), len(seq.stages))
        self.assertGreater(len(seq.all_steps()), len(seq.stages) - 1)


if __name__ == "__main__":
    unittest.main()
