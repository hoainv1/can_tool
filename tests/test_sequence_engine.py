"""The flash engine running custom (JSON) sequences against the PDU-level fake ECU.

    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_sequence_engine -v
"""
from __future__ import annotations

import os
import sys
import unittest
import zlib
from typing import Any, Dict, List, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core.flash_engine import (  # noqa: E402
    DEFAULT_SEQUENCE,
    FlashImage,
    FlashSettings,
    POST_PDUS,
    describe_stages,
)
from core.sequence import load_sequence, sequence_from_dict  # noqa: E402
from tests.test_flash_engine import EngineCase, H, pattern  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def seq(*stages: Dict[str, Any], cleanup: Tuple[Dict[str, Any], ...] = ()) :
    """Build a sequence from stage dicts (``code`` is generated when missing)."""
    out: List[Dict[str, Any]] = []
    for i, st in enumerate(stages, start=1):
        st = dict(st)
        st.setdefault("code", f"S{i}")
        st.setdefault("title", f"Stage {i}")
        out.append(st)
    return sequence_from_dict({"name": "test", "stages": out, "cleanup": list(cleanup)})


def one(*steps: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
    return {"steps": list(steps), **kw}


class SequenceEngineCase(EngineCase):
    def reply(self, request_hex: str, *responses: str) -> None:
        """Teach the fake ECU: requests starting with ``request_hex`` get ``responses``."""
        prefix = H(request_hex)
        replies = [H(r) for r in responses]
        self.t.rules.append(lambda p: list(replies) if p[:len(prefix)] == prefix else None)


class CustomFlowTests(SequenceEngineCase):
    def test_engine_uses_the_built_in_sequence_by_default(self) -> None:
        self.assertIs(self.make().sequence, DEFAULT_SEQUENCE)

    def test_stages_run_in_the_given_order_and_nothing_else_is_sent(self) -> None:
        self.reply("10 03", "50 03")
        sequence = seq(one({"type": "request", "pdu": "22 F1 00", "expect": "62 F1 00"}),
                       one({"type": "request", "pdu": "10 03", "expect": "50 03"}),
                       one({"type": "delay", "ms": 20}))
        eng = self.make(sequence)
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.phys, [H("22 F1 00"), H("10 03")])
        self.assertEqual(self.t.func, [])
        self.assertEqual(eng.stage_states, ["done"] * 3)
        self.assertEqual([i for i, s in self.events if s == "running"], [0, 1, 2])

    def test_log_uses_the_codes_and_labels_of_the_sequence(self) -> None:
        self.reply("10 03", "50 03")
        eng = self.make(seq({"code": "X9", "title": "My stage",
                             "steps": [{"type": "request", "pdu": "10 03", "label": "Go extended"}]}))
        self.assertTrue(self.run_engine(eng)[0])
        self.assertIn("=== [X9] My stage ===", self.logs)
        self.assertTrue(any(l.startswith("[X9] TX 0x7AC") and "(Go extended)" in l for l in self.logs))

    def test_a_sequence_needs_no_hex_files_unless_it_uses_them(self) -> None:
        self.reply("10 03", "50 03")
        eng = self.make(seq(one({"type": "request", "pdu": "10 03"})), app=None, driver=None)
        self.assertTrue(self.run_engine(eng)[0])

    def test_missing_image_stops_before_anything_is_sent(self) -> None:
        sequence = seq(one({"type": "request", "pdu": "10 03"}),
                       one({"type": "request_download", "image": "app"}))
        eng = self.make(sequence, app=None)
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("Application HEX is not selected", msg)
        self.assertEqual(self.t.phys, [])
        self.assertEqual(FlashSettings(driver=None).problems(sequence), ["Application HEX is not selected (or empty)."])

    def test_committed_default_file_gives_exactly_the_built_in_traffic(self) -> None:
        path = os.path.join(ROOT, "sequences", "default_hota.json")
        if not os.path.isfile(path):
            self.skipTest("sequences/default_hota.json not present")
        first = self.make()
        self.assertTrue(self.run_engine(first)[0])
        built_in = (list(self.t.phys), list(self.t.func_wo_tp()))
        self.t.phys.clear()
        self.t.func.clear()
        second = self.make(load_sequence(path))
        self.assertTrue(self.run_engine(second)[0])
        self.assertEqual((list(self.t.phys), list(self.t.func_wo_tp())), built_in)
        self.assertEqual(second.stage_states, first.stage_states)


class ConditionTests(SequenceEngineCase):
    def test_stage_condition_skips_the_stage(self) -> None:
        self.reply("10 03", "50 03")
        sequence = seq(one({"type": "functional", "pdu": "85 82"}, requires="functional"),
                       one({"type": "request", "pdu": "10 03"}))
        eng = self.make(sequence, functional=False)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(eng.stage_states, ["skipped", "done"])
        self.assertEqual(self.t.func, [])
        self.assertTrue(any("skipped (functional network messages are off)" in l for l in self.logs))

    def test_step_condition_leaves_the_step_out(self) -> None:
        self.reply("2E F1 5A", "6E F1 5A")
        self.reply("10 03", "50 03")
        sequence = seq(one({"type": "request", "pdu": "2E F1 5A AA", "requires": ["fingerprint_before_erase"]},
                           {"type": "request", "pdu": "10 03"}))
        self.assertTrue(self.run_engine(self.make(sequence))[0])
        self.assertEqual(self.t.phys, [H("10 03")])
        self.t.phys.clear()
        self.assertTrue(self.run_engine(self.make(sequence, fingerprint_before_erase=True))[0])
        self.assertEqual(self.t.phys, [H("2E F1 5A AA"), H("10 03")])

    def test_negated_condition(self) -> None:
        sequence = seq(one({"type": "delay", "ms": 1}, requires="!driver"))
        eng = self.make(sequence, driver=None)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(eng.stage_states, ["done"])
        eng2 = self.make(sequence)                       # a driver is selected -> condition fails
        self.assertTrue(self.run_engine(eng2)[0])
        self.assertEqual(eng2.stage_states, ["skipped"])


class RequestStepTests(SequenceEngineCase):
    def test_expected_nrc_is_a_pass(self) -> None:
        self.reply("31 01 FF 00", "7F 31 33")
        eng = self.make(seq(one({"type": "request", "pdu": "31 01 FF 00", "expect_nrc": ["33", "24"]})))
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertTrue(any("NRC 0x33 was expected" in l for l in self.logs))

    def test_other_nrc_fails_and_names_the_expected_one(self) -> None:
        self.reply("31 01 FF 00", "7F 31 22")
        eng = self.make(seq(one({"type": "request", "pdu": "31 01 FF 00", "expect_nrc": ["24"]})))
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("NRC 0x22", msg)
        self.assertIn("expected NRC 0x24", msg)
        self.assertEqual(eng.stage_states, ["failed"])

    def test_positive_answer_fails_when_a_nrc_was_expected(self) -> None:
        self.reply("10 03", "50 03 00 14 00 C8")
        eng = self.make(seq(one({"type": "request", "pdu": "10 03", "expect_nrc": ["22"], "label": "Must be refused"})))
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("Must be refused", msg)
        self.assertIn("negative response", msg)
        self.assertIn("NRC 0x22", msg)

    def test_expect_prefix_mismatch_fails(self) -> None:
        self.reply("10 03", "50 01")
        ok, msg = self.run_engine(self.make(seq(one({"type": "request", "pdu": "10 03", "expect": "50 03"}))))
        self.assertFalse(ok)
        self.assertIn("unexpected positive response 50 01", msg)

    def test_routine_status_failure_uses_the_what_and_hint_texts(self) -> None:
        self.reply("31 01 AB CD", "71 01 AB CD 02")
        step = {"type": "request", "pdu": "31 01 AB CD", "routine_status": True,
                "what": "self test", "hint": "battery low"}
        ok, msg = self.run_engine(self.make(seq(one(step))))
        self.assertFalse(ok)
        self.assertIn("self test reported failure, status 0x02 (battery low)", msg)

    def test_informative_negative_response_is_ignored(self) -> None:
        self.reply("22 F1 00", "7F 22 31")
        eng = self.make(seq(one({"type": "request", "pdu": "22 F1 00", "informative": True})))
        self.assertTrue(self.run_engine(eng)[0])
        self.assertTrue(any("ignored (informative stage)" in l for l in self.logs))

    def test_detail_text_is_shown_after_success(self) -> None:
        details: List[Tuple[int, str]] = []
        self.reply("22 F1 00", "62 F1 00 01 02")
        step = {"type": "request", "pdu": "22 F1 00", "expect": "62 F1 00", "detail": "version {data} on {fid}"}
        eng = self.make(seq(one(step)))
        eng.stage_detail.connect(lambda i, t: details.append((i, t)))
        self.assertTrue(self.run_engine(eng)[0])
        self.assertIn((0, "version 01 02 on 0x441"), details)

    def test_placeholders_are_resolved_on_the_wire(self) -> None:
        self.reply("31 01 FF 01", "71 01 FF 01 00")
        self.reply("2E F1 5A", "6E F1 5A")
        crc = (zlib.crc32(self.img.segments[0].data) & 0xFFFFFFFF).to_bytes(4, "big")
        eng = self.make(seq(one(
            {"type": "request", "pdu": "2E F1 5A {fingerprint}"},
            {"type": "request", "pdu": "31 01 FF 01 00 04 {crc32:app}", "routine_status": True},
            {"type": "request", "pdu": "31 01 FF 01 {size:app} {addr:app}"})),
            fingerprint=H("01 02 03"))
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.phys[0], H("2E F1 5A 01 02 03"))
        self.assertEqual(self.t.phys[1], H("31 01 FF 01 00 04") + crc)
        self.assertEqual(self.t.phys[2], H("31 01 FF 01") + (0x1FFF0).to_bytes(4, "big") + (0x10020000).to_bytes(4, "big"))


class DownloadStepTests(SequenceEngineCase):
    def setUp(self) -> None:
        super().setUp()
        self.small = FlashImage.from_bytes("Application", 0x10020000, pattern(2500, 7))

    def test_request_download_and_transfer_with_the_announced_block_length(self) -> None:
        self.t.maxlen = H("74 40 00 00 03 FA")
        sequence = seq(one({"type": "request_download", "image": "app"},
                           {"type": "transfer_data", "image": "app"},
                           {"type": "request", "pdu": "37", "expect": "77"}))
        ok, msg = self.run_engine(self.make(sequence, app=self.small))
        self.assertTrue(ok, msg)
        blocks = self.t.phys_of(0x36)
        self.assertEqual([len(b) - 2 for b in blocks], [1016, 1016, 468])
        self.assertEqual(b"".join(b[2:] for b in blocks), self.small.segments[0].data)
        self.assertEqual(self.t.phys[0], H("34 00 44 10 02 00 00") + H("00 00 09 C4"))

    def test_address_and_size_can_be_overridden_to_test_the_ecu(self) -> None:
        sequence = seq(one({"type": "request_download", "image": "app", "address": "0x10030000", "size": 16}))
        ok, msg = self.run_engine(self.make(sequence, app=self.small))
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.phys, [H("34 00 44 10 03 00 00 00 00 00 10")])

    def test_transfer_without_request_download_is_refused(self) -> None:
        eng = self.make(seq(one({"type": "transfer_data", "image": "app"})), app=self.small)
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("needs a successful request_download of 'app'", msg)
        self.assertEqual(self.t.phys_of(0x36), [])

    def test_progress_and_transfer_counters_follow_the_transfer_steps(self) -> None:
        seen: List[Tuple[int, int]] = []
        sequence = seq(one({"type": "request_download", "image": "app"}, {"type": "transfer_data", "image": "app"}))
        eng = self.make(sequence, app=self.small)
        eng.transfer_progress.connect(lambda done, total: seen.append((done, total)))
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(seen[-1], (2500, 2500))


class SecurityAndTesterPresentTests(SequenceEngineCase):
    def test_security_level_can_be_set_by_the_step(self) -> None:
        self.reply("27 07", "67 07 00 01 00 00")
        self.reply("27 08", "67 08")
        eng = self.make(seq(one({"type": "security_access", "level": 7})))
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.phys, [H("27 07"), H("27 08 00 00 00 04")])
        self.assertEqual(self.t.key_calls, [(H("00 01 00 00"), 7)])

    def test_security_level_defaults_to_the_page_option(self) -> None:
        self.reply("27 09", "67 09 00 00 00 01")
        self.reply("27 0A", "67 0A")
        ok, msg = self.run_engine(self.make(seq(one({"type": "security_access"})), security_level=9))
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.phys[0], H("27 09"))

    def test_tester_present_runs_only_between_start_and_stop(self) -> None:
        sequence = seq(one({"type": "delay", "ms": 120}),
                       one({"type": "tester_present", "action": "start"}, {"type": "delay", "ms": 300},
                           {"type": "tester_present", "action": "stop"}),
                       one({"type": "delay", "ms": 200}))
        eng = self.make(sequence)
        marks: List[int] = []
        eng.stage_changed.connect(lambda i, s: marks.append(len(self.t.func)) if s in ("running", "done") else None)
        self.assertTrue(self.run_engine(eng)[0])
        tp = [p for p, _ in self.t.func if p == H("3E 80")]
        self.assertGreaterEqual(len(tp), 3)
        # nothing was sent in the first and in the last stage
        self.assertEqual(marks[0], 0)                       # stage 1 running
        self.assertEqual(marks[1], 0)                       # stage 1 done
        self.assertEqual(marks[-1], marks[-2])              # stage 3 running == stage 3 done: no TP after stop


class CleanupTests(SequenceEngineCase):
    RESET_AFTER_FAILURE = {"type": "request", "pdu": "11 01", "label": "ECU Reset (cleanup)",
                           "requires": ["reset_on_failure", "in_programming", "!check_failed", "!reset_sent"]}

    def failing_flow(self, *middle: Dict[str, Any], cleanup=()):
        steps = [{"type": "request", "pdu": "10 02", "expect": "50 02"}] + list(middle) + [
            {"type": "request", "pdu": "22 F1 99", "expect": "62 F1 99"}]      # unknown to the fake ECU -> NRC 11
        return seq(one(*steps), cleanup=cleanup)

    def test_cleanup_reset_runs_when_the_ecu_is_in_the_programming_session(self) -> None:
        eng = self.make(self.failing_flow(cleanup=(self.RESET_AFTER_FAILURE,)))
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertEqual(self.t.phys[-1], H("11 01"))
        self.assertTrue(any("[cleanup]" in l and "ECU Reset (cleanup)" in l for l in self.logs))

    def test_cleanup_reset_is_not_sent_before_the_programming_session(self) -> None:
        sequence = seq(one({"type": "request", "pdu": "22 F1 99", "expect": "62 F1 99"}),
                       cleanup=(self.RESET_AFTER_FAILURE,))
        ok, _msg = self.run_engine(self.make(sequence))
        self.assertFalse(ok)
        self.assertEqual(self.t.phys_of(0x11), [])

    def test_no_cleanup_section_means_nothing_is_sent_after_a_failure(self) -> None:
        ok, _msg = self.run_engine(self.make(self.failing_flow()))
        self.assertFalse(ok)
        self.assertEqual(self.t.phys_of(0x11), [])

    def test_cleanup_reset_option_can_be_switched_off(self) -> None:
        eng = self.make(self.failing_flow(cleanup=(self.RESET_AFTER_FAILURE,)), reset_on_failure=False)
        ok, _msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertEqual(self.t.phys_of(0x11), [])

    def test_failed_check_step_blocks_the_cleanup_reset(self) -> None:
        self.reply("31 01 FF 01", "71 01 FF 01 05")
        check = {"type": "request", "pdu": "31 01 FF 01 00 04 {crc32:app}", "routine_status": True,
                 "check": True, "what": "check routine"}
        eng = self.make(seq(one({"type": "request", "pdu": "10 02", "expect": "50 02"}, check),
                            cleanup=(self.RESET_AFTER_FAILURE,)))
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("check routine reported failure", msg)
        self.assertEqual(self.t.phys_of(0x11), [])
        self.assertTrue(any("NOT reset" in l for l in self.logs))

    def test_a_reset_step_is_not_repeated_by_the_cleanup(self) -> None:
        self.t.rules.append(lambda p: [H("7F 11 22")] if p[:1] == b"\x11" and len(self.t.phys_of(0x11)) < 2 else None)
        sequence = seq(one({"type": "request", "pdu": "10 02", "expect": "50 02"},
                           {"type": "request", "pdu": "11 01", "expect": "51 01"}),
                       cleanup=(self.RESET_AFTER_FAILURE,))
        ok, _msg = self.run_engine(self.make(sequence))
        self.assertFalse(ok)
        self.assertEqual(len(self.t.phys_of(0x11)), 1)

    def test_network_restore_only_after_a_functional_message(self) -> None:
        restore = [{"type": "functional", "pdu": p.hex(" "), "label": "restore",
                    "requires": ["functional", "network_prepared"]} for p in POST_PDUS]
        fail = {"type": "request", "pdu": "22 F1 99", "expect": "62 F1 99"}
        # no functional message was sent -> nothing to restore
        ok, _ = self.run_engine(self.make(seq(one(fail), cleanup=tuple(restore))))
        self.assertFalse(ok)
        self.assertEqual(self.t.func_wo_tp(), [])
        # a functional message was sent -> the five restore frames go out, in order
        ok, _ = self.run_engine(self.make(seq(one({"type": "functional", "pdu": "85 82"}, fail),
                                              cleanup=tuple(restore))))
        self.assertFalse(ok)
        self.assertEqual(self.t.func_wo_tp(), [H("85 82")] + list(POST_PDUS))

    def test_user_stop_runs_the_cleanup(self) -> None:
        sequence = seq(one({"type": "functional", "pdu": "85 82"}, {"type": "delay", "ms": 5000}),
                       cleanup=({"type": "functional", "pdu": "85 81", "requires": ["network_prepared"]},))
        eng = self.make(sequence)
        from PyQt5.QtCore import QTimer
        ok, msg = self.run_engine(eng, timeout_s=10, after=lambda: QTimer.singleShot(150, eng.stop))
        self.assertFalse(ok)
        self.assertIn("Stopped by user", msg)
        self.assertEqual(self.t.func_wo_tp(), [H("85 82"), H("85 81")])


class ProgressTests(SequenceEngineCase):
    def test_stage_weights_set_the_share_of_the_overall_bar(self) -> None:
        sequence = seq(one({"type": "delay", "ms": 1}, weight=1.0), one({"type": "delay", "ms": 1}, weight=3.0))
        eng = self.make(sequence)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertIn(25.0, self.overall)                   # first stage = 1 of 4 parts
        self.assertEqual(self.overall[-1], 100.0)
        self.assertTrue(all(b >= a - 1e-9 for a, b in zip(self.overall, self.overall[1:])))

    def test_a_stage_without_steps_is_simply_done(self) -> None:
        eng = self.make(seq(one(), one({"type": "delay", "ms": 1})))
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(eng.stage_states, ["done", "done"])


class DescribeForSequenceTests(SequenceEngineCase):
    def test_describe_stages_uses_the_given_sequence(self) -> None:
        sequence = seq({"code": "Q1", "title": "Custom", "steps": [{"type": "request", "pdu": "10 03"}]})
        info = describe_stages(FlashSettings(), sequence)
        self.assertEqual([(i.code, i.title, i.detail, i.enabled) for i in info],
                         [("Q1", "Custom", "10 03", True)])
        self.assertEqual(len(describe_stages(FlashSettings())), 16)


if __name__ == "__main__":
    unittest.main()
