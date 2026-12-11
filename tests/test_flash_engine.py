"""Unit tests of core.flash_engine with a PDU-level fake UDS transport.

The fake ECU answers like the recorded FBL trace (swdownload_flow.md section 4); tests
tweak it to inject negative responses, silence, bad status bytes, ...

Run from the repository root:
    QT_QPA_PLATFORM=offscreen .venv313/Scripts/python.exe -m unittest tests.test_flash_engine -v
"""
from __future__ import annotations

import os
import re
import unittest
import zlib
from typing import Callable, Dict, List, Optional, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEventLoop, QObject, QTimer, pyqtSignal  # noqa: E402
from PyQt5.QtWidgets import QApplication  # noqa: E402

from core.flash_engine import (  # noqa: E402
    DEFAULT_FINGERPRINT,
    POST_PDUS,
    PRE_PDUS,
    PRE_PROGRAMMING_SEQUENCE,
    PRE_STAGES,
    S_ERASE,
    S_FINGERPRINT,
    S_IDENTIFICATION,
    S_PRE_COMMTX,
    S_PRE_DOWNLOAD,
    S_PRE_DTC,
    S_PRE_FAILSAFE,
    S_PRE_SESSION,
    S_PRECONDITIONS,
    S_REQUEST_DOWNLOAD,
    S_RESET,
    S_SECURITY,
    S_SESSION,
    S_TRANSFER_DATA,
    S_TRANSFER_EXIT,
    S_VERIFY,
    STAGE_CODES,
    STAGE_TITLES,
    FlashEngine,
    FlashImage,
    FlashSettings,
    describe_stages,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
H_OTA_MD = os.path.join(ROOT, "sw_download_doc", "H-OTA_Programming_Flow.md")
_APP = None


def qapp() -> QApplication:
    global _APP
    _APP = QApplication.instance() or QApplication([])
    return _APP


def pattern(n: int, seed: int = 1) -> bytes:
    out = bytearray()
    x = seed
    for _ in range(n):
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        out.append((x >> 16) & 0xFF)
    return bytes(out)


def H(text: str) -> bytes:
    return bytes.fromhex(text.replace(" ", ""))


class FakeTransport(QObject):
    """Duck-typed stand-in for ui.uds_panel.UDSPanel working on PDU level."""

    response_received = pyqtSignal(object)
    request_timeout = pyqtSignal(str)
    tx_id = 0x7AC
    rx_id = 0x52C

    SILENT = "silent"

    def __init__(self) -> None:
        super().__init__()
        self.phys: List[bytes] = []
        self.func: List[Tuple[bytes, Optional[int]]] = []
        self.cancel_calls = 0
        self.send_ok = True
        self.func_ok = True
        self.emit_timeouts = True      # emulate the panel's own timeout timer for silent requests
        self.key: Optional[bytes] = H("00 00 00 04")
        self.seed = H("00 01 00 00")
        self.maxlen = H("74 40 00 00 03 FA")
        self.rules: List[Callable[[bytes], Optional[List[object]]]] = []
        self.timing: List[Tuple[int, int]] = []
        self.key_calls: List[Tuple[bytes, int]] = []

    # --- ECU model ---------------------------------------------------------------
    def ecu(self, pdu: bytes) -> List[object]:
        for rule in self.rules:
            out = rule(pdu)
            if out is not None:
                return out
        s = pdu[0]
        if pdu[:4] == H("31 01 FF 03"):
            return [H("71 01 FF 03 00")]
        if pdu[:2] == H("10 02"):
            return [H("7F 10 78"), H("50 02 00 14 00 C8")]
        if pdu[:3] == H("22 F1 00"):
            return [H("62 F1 00 01 00 00 02")]
        if pdu[:2] == H("27 05"):
            return [bytes([0x67, 0x05]) + self.seed]
        if pdu[:2] == H("27 06"):
            return [H("67 06")]
        if pdu[:3] == H("2E F1 5A"):
            return [H("6E F1 5A")]
        if s == 0x34:
            return [self.maxlen]
        if s == 0x36:
            return [H("7F 36 78"), bytes([0x76, pdu[1]])]
        if s == 0x37:
            return [H("77")]
        if pdu[:4] == H("31 01 FF 01"):
            return [H("71 01 FF 01 00")]
        if pdu[:4] == H("31 01 FF 00"):
            return [H("7F 31 78"), H("71 01 FF 00 00")]
        if pdu[:2] == H("11 01"):
            return [H("7F 11 78"), H("51 01")]
        return [bytes([0x7F, s, 0x11])]

    # --- UDSPanel-like API -------------------------------------------------------------
    def _emit(self, pdu: bytes) -> None:
        pending = pdu[0] == 0x7F and len(pdu) >= 3 and pdu[2] == 0x78
        req = pdu[1] if pdu[0] == 0x7F else (pdu[0] - 0x40) & 0xFF
        self.response_received.emit({"pdu": pdu, "positive": pdu[0] != 0x7F, "pending": pending,
                                    "request_sid": req, "response_sid": pdu[0],
                                    "nrc": pdu[2] if pdu[0] == 0x7F and len(pdu) > 2 else None})

    def send_pdu(self, pdu, expected_sid=None, timeout_ms=None, pending_timeout_ms=None) -> bool:
        if not self.send_ok:
            return False
        pdu = bytes(pdu)
        self.phys.append(pdu)
        self.timing.append((timeout_ms, pending_timeout_ms))
        replies = self.ecu(pdu)
        if replies == [self.SILENT]:
            if self.emit_timeouts:
                QTimer.singleShot(int(timeout_ms or 50), lambda: self.request_timeout.emit("No response (timeout)"))
            return True
        for i, r in enumerate(replies):
            QTimer.singleShot(1 + 2 * i, lambda r=bytes(r): self._emit(r))
        return True

    def send_functional_pdu(self, pdu, tx_id=None) -> bool:
        if not self.func_ok:
            return False
        self.func.append((bytes(pdu), tx_id))
        return True

    def calculate_security_key(self, seed, level):
        self.key_calls.append((bytes(seed), level))
        return self.key

    def cancel_request(self) -> None:
        self.cancel_calls += 1

    # --- helpers -------------------------------------------------------------------------
    def phys_of(self, sid: int) -> List[bytes]:
        return [p for p in self.phys if p[0] == sid]

    def func_pdus(self) -> List[bytes]:
        return [p for p, _ in self.func]

    def func_wo_tp(self) -> List[bytes]:
        return [p for p, _ in self.func if p != H("3E 80")]


def fast_settings(**kw) -> FlashSettings:
    kw.setdefault("p2_ms", 80)
    kw.setdefault("p2star_ms", 400)
    kw.setdefault("tester_present_ms", 50)
    kw.setdefault("functional_gap_ms", 1)
    return FlashSettings(**kw)


def md_images(driver_size: int = 0xE00, app_size: int = 0x1FFF0) -> Tuple[FlashImage, FlashImage]:
    return (FlashImage.from_bytes("Flash driver", 0x08010A00, pattern(driver_size, 2)),
            FlashImage.from_bytes("Application", 0x10020000, pattern(app_size, 3)))


class EngineCase(unittest.TestCase):
    def setUp(self) -> None:
        self.app = qapp()
        self.t = FakeTransport()
        self.drv, self.img = md_images()
        self.events: List[Tuple[int, str]] = []
        self.overall: List[float] = []
        self.logs: List[str] = []
        self.result: Optional[Tuple[bool, str]] = None
        self.engine: Optional[FlashEngine] = None

    def make(self, sequence=None, **kw) -> FlashEngine:
        kw.setdefault("app", self.img)
        kw.setdefault("driver", self.drv)
        eng = FlashEngine(self.t, fast_settings(**kw), sequence=sequence)
        eng.stage_changed.connect(lambda i, s: self.events.append((i, s)))
        eng.overall_progress.connect(self.overall.append)
        eng.log_line.connect(self.logs.append)
        self.engine = eng
        return eng

    def run_engine(self, eng: Optional[FlashEngine] = None, timeout_s: float = 30.0,
                   after: Optional[Callable[[], None]] = None) -> Tuple[bool, str]:
        eng = eng or self.engine
        loop = QEventLoop()
        box: List[Tuple[bool, str]] = []
        eng.finished.connect(lambda ok, msg: (box.append((ok, msg)), loop.quit()))
        QTimer.singleShot(int(timeout_s * 1000), loop.quit)
        if after:
            after()
        eng.start()
        loop.exec_()
        self.assertTrue(box, "engine did not finish within %.0f s\nlast log: %s" % (timeout_s, self.logs[-5:]))
        self.result = box[0]
        # let queued deferred calls drain so late frames would show up in the counters
        for _ in range(5):
            self.app.processEvents()
        return box[0]

    def states(self) -> Dict[int, str]:
        return {i: s for i, s in enumerate(self.engine.stage_states)}


# ---------------------------------------------------------------------------------------------
class HappyPathTests(EngineCase):
    def test_exact_wire_sequence_matches_md_section_4(self) -> None:
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)

        # collapse the 36 runs
        seq: List[str] = []
        for p in self.t.phys:
            if p[0] == 0x36:
                if seq and seq[-1].startswith("36"):
                    seq[-1] = "36x%d" % (int(seq[-1][3:]) + 1)
                else:
                    seq.append("36x1")
            else:
                seq.append(p.hex(" ").upper())
        drv_crc = zlib.crc32(self.drv.segments[0].data) & 0xFFFFFFFF
        app_crc = zlib.crc32(self.img.segments[0].data) & 0xFFFFFFFF
        expected = [
            "31 01 FF 03",
            "10 02",
            "22 F1 00",
            "27 05",
            "27 06 00 00 00 04",
            "2E F1 5A 00 00 8B 1A 06 03 FF FF FF FF",
            "34 00 44 08 01 0A 00 00 00 0E 00",          # md 4.2: addr 0x08010A00 size 0xE00
            "36x4",                                       # md 4.2: 4 blocks
            "37",
            "31 01 FF 01 00 04 " + drv_crc.to_bytes(4, "big").hex(" ").upper(),
            "31 01 FF 00",                                # md 4.3
            "34 00 44 10 02 00 00 00 01 FF F0",           # md 4.4: addr 0x10020000 size 0x1FFF0
            "36x129",                                     # md 4.4: 129 blocks
            "37",
            "31 01 FF 01 00 04 " + app_crc.to_bytes(4, "big").hex(" ").upper(),
            "11 01",
        ]
        self.assertEqual(seq, expected)
        # functional frames: md 4.1 preparation then 4.5 restore, plus Tester Present in between
        self.assertEqual(self.t.func_wo_tp(), list(PRE_PDUS) + list(POST_PDUS))
        self.assertTrue(all(tx == 0x441 for _, tx in self.t.func))
        self.assertEqual(self.engine.stage_states, ["done"] * len(STAGE_TITLES))
        self.assertEqual(self.t.cancel_calls, 0)

    def test_pre_programming_sequence_is_figure_3_in_order(self) -> None:
        """CS-11825 4.1.1 / Figure 3: four global messages, one stage each, in this order, before 31 01 FF 03."""
        # the constants are pinned literally (not derived from the code under test)
        expected = [H("10 83"), H("85 82"), H("31 81 FF 05"), H("28 81 01")]
        self.assertEqual([step.pdu for step in PRE_PROGRAMMING_SEQUENCE], expected)
        self.assertEqual(list(PRE_PDUS), expected)
        self.assertEqual(PRE_STAGES, (S_PRE_SESSION, S_PRE_DTC, S_PRE_FAILSAFE, S_PRE_COMMTX))
        self.assertEqual(S_PRECONDITIONS, S_PRE_COMMTX + 1)
        self.assertEqual(STAGE_TITLES[:5], ("Extended Diagnostic Session", "DTC Setting Off",
                                            "Disable Fail Safe Reaction", "Disable Message Transmission",
                                            "Preconditions"))
        self.assertEqual(STAGE_CODES[:5], ("P1", "P2", "P3", "P4", "A"))

        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)

        # on the wire: the first four functional frames, all on 0x441, all before the first physical request
        self.assertEqual([p for p, _ in self.t.func[:4]], expected)
        self.assertTrue(all(tx == 0x441 for _, tx in self.t.func[:4]))
        self.assertEqual(self.t.phys[0], H("31 01 FF 03"))

        # each service is its own stage: running P1..P4 and then A, strictly in that order, all done
        running = [i for i, st in self.events if st == "running"]
        self.assertEqual(running[:5], list(PRE_STAGES) + [S_PRECONDITIONS])
        self.assertEqual([self.engine.stage_states[i] for i in PRE_STAGES], ["done"] * 4)

        # the log shows every step under its own stage tag, with its Figure 3 service name
        tx_lines = [l for l in self.logs if "Pre-Programming" in l and " TX 0x441 " in l]
        self.assertEqual(len(tx_lines), 4)
        for n, (stage, step, line) in enumerate(zip(PRE_STAGES, PRE_PROGRAMMING_SEQUENCE, tx_lines), start=1):
            self.assertTrue(line.startswith(f"[{STAGE_CODES[stage]}] "), line)
            self.assertIn(f"Pre-Programming {n}/4 - {step.service} - {step.title}", line)
            self.assertIn(step.pdu.hex(" ").upper(), line)
            self.assertIn(f"=== [{STAGE_CODES[stage]}] {STAGE_TITLES[stage]} ===", self.logs)

        # the stage card names the Figure 3 service and the request (idle text, see describe_stages)
        info = describe_stages(eng.settings)
        for stage, step in zip(PRE_STAGES, PRE_PROGRAMMING_SEQUENCE):
            self.assertEqual(info[stage].detail,
                             f"{step.service}: {step.pdu.hex(' ').upper()}  (global 0x441, no response)")

    def test_pre_programming_stages_skipped_without_functional_messages(self) -> None:
        eng = self.make(functional=False)
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertEqual(self.t.func_wo_tp(), [])
        self.assertEqual(self.t.phys[0], H("31 01 FF 03"))
        self.assertEqual([eng.stage_states[i] for i in PRE_STAGES], ["skipped"] * 4)
        self.assertEqual(eng.stage_states[S_PRECONDITIONS], "done")
        self.assertFalse([l for l in self.logs if "Pre-Programming" in l])

    def test_block_sizes_counters_and_remainders(self) -> None:
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        blocks = self.t.phys_of(0x36)
        sizes = [len(b) - 2 for b in blocks]
        self.assertEqual(sizes[:3], [1016, 1016, 1016])
        self.assertEqual(sizes[3], 536)               # md 5.3: driver remainder
        self.assertEqual(sizes[4:-1], [1016] * 128)
        self.assertEqual(sizes[-1], 1008)             # md 5.3: app remainder
        self.assertEqual([b[1] for b in blocks[:4]], [1, 2, 3, 4])
        self.assertEqual([b[1] for b in blocks[4:]], list(range(1, 130)))   # 0x01..0x81
        # reassembled data equals the images
        self.assertEqual(b"".join(b[2:] for b in blocks[:4]), self.drv.segments[0].data)
        self.assertEqual(b"".join(b[2:] for b in blocks[4:]), self.img.segments[0].data)

    def test_block_counter_wraps_ff_to_00(self) -> None:
        big = FlashImage.from_bytes("Application", 0x10020000, pattern(300 * 1016 + 5, 9))   # 301 blocks
        self.img = big
        eng = self.make(driver=None)
        ok, msg = self.run_engine(eng, timeout_s=60)
        self.assertTrue(ok, msg)
        counters = [b[1] for b in self.t.phys_of(0x36)]
        self.assertEqual(len(counters), 301)
        self.assertEqual(counters[:3], [1, 2, 3])
        self.assertEqual(counters[254], 0xFF)
        self.assertEqual(counters[255], 0x00, "md 5.4: the counter wraps FF -> 00")
        self.assertEqual(counters[256], 0x01)
        self.assertEqual(counters[-1], (301 % 256))

    def test_timeouts_are_passed_to_the_transport(self) -> None:
        eng = self.make(p2_ms=1234, p2star_ms=9876)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(set(self.t.timing), {(1234, 9876)})

    def test_progress_is_monotonic_and_ends_at_100(self) -> None:
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(self.overall[0], 0.0)
        self.assertEqual(self.overall[-1], 100.0)
        self.assertTrue(all(b >= a - 1e-9 for a, b in zip(self.overall, self.overall[1:])))

    def test_stages_advance_strictly_forward(self) -> None:
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        running = [i for i, s in self.events if s == "running"]
        self.assertEqual(running, sorted(running))
        self.assertEqual(len(running), len(set(running)))
        self.assertEqual(self.engine.stage_states.count("failed"), 0)

    def test_tester_present_runs_between_fingerprint_and_reset(self) -> None:
        # slow the ECU down a little so several TP periods elapse
        orig = self.t.ecu

        def slow(pdu):
            return orig(pdu)
        eng = self.make(tester_present_ms=50)
        # make the erase take a while: delay all responses to 31 01 FF 00
        def erase_rule(pdu):
            if pdu[:4] == H("31 01 FF 00"):
                return [H("7F 31 78"), H("7F 31 78"), H("7F 31 78"), H("71 01 FF 00 00")]
            return None
        self.t.rules.append(erase_rule)
        self.assertTrue(self.run_engine(eng)[0])
        tps = [i for i, (p, _) in enumerate(self.t.func) if p == H("3E 80")]
        self.assertTrue(tps, "Tester Present 3E 80 must be sent while downloading")
        self.assertTrue(all(tx == 0x441 for p, tx in self.t.func if p == H("3E 80")))

    def test_security_level_and_key_come_from_the_transport(self) -> None:
        self.t.seed = H("12 34 56 78")
        self.t.key = H("AA BB CC DD")
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(self.t.key_calls, [(H("12 34 56 78"), 0x05)])
        self.assertIn(H("27 06 AA BB CC DD"), self.t.phys)

    def test_all_zero_seed_means_already_unlocked(self) -> None:
        self.t.seed = H("00 00 00 00")
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(self.t.key_calls, [])
        self.assertEqual([p for p in self.t.phys if p[:2] == H("27 06")], [])

    def test_max_block_length_other_than_md(self) -> None:
        self.t.maxlen = H("74 20 0F FA")        # 2-byte length format, 0x0FFA = 4090
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        blocks = self.t.phys_of(0x36)
        self.assertEqual(len(blocks[0]) - 2, 4088)
        self.assertEqual(len(blocks[0]), 4090)

    def test_huge_max_block_length_is_clamped_to_isotp_limit(self) -> None:
        self.t.maxlen = H("74 40 00 01 00 00")  # 65536 -> cannot be sent with a 12 bit ISO-TP length
        eng = self.make()
        self.assertTrue(self.run_engine(eng)[0])
        self.assertTrue(all(len(b) <= 4095 for b in self.t.phys_of(0x36)))
        self.assertEqual(len(self.t.phys_of(0x36)[0]), 4095)

    def test_engine_can_run_twice(self) -> None:
        eng = self.make(driver=None)
        self.assertTrue(self.run_engine(eng)[0])
        first = list(self.t.phys)
        self.t.phys.clear()
        self.t.func.clear()
        self.events.clear()
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(self.t.phys, first)
        self.assertEqual(eng.stage_states[S_PRE_DOWNLOAD], "skipped")      # no driver: skipped on both runs


class OptionTests(EngineCase):
    def test_no_driver_skips_pre_download_validation(self) -> None:
        eng = self.make(driver=None)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(eng.stage_states[S_PRE_DOWNLOAD], "skipped")
        self.assertEqual(len(self.t.phys_of(0x34)), 1)
        self.assertEqual(len(self.t.phys_of(0x37)), 1)

    def test_identification_can_be_disabled(self) -> None:
        eng = self.make(read_identification=False)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(eng.stage_states[S_IDENTIFICATION], "skipped")
        self.assertEqual(self.t.phys_of(0x22), [])

    def test_identification_negative_response_is_not_fatal(self) -> None:
        self.t.rules.append(lambda p: [H("7F 22 31")] if p[0] == 0x22 else None)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)
        self.assertEqual(eng.stage_states[S_IDENTIFICATION], "done")
        self.assertTrue(any("ignored (informative stage)" in l for l in self.logs))

    def test_fingerprint_can_be_repeated_before_erase(self) -> None:
        eng = self.make(fingerprint_before_erase=True)
        self.assertTrue(self.run_engine(eng)[0])
        fp = [i for i, p in enumerate(self.t.phys) if p[:3] == H("2E F1 5A")]
        erase = [i for i, p in enumerate(self.t.phys) if p[:4] == H("31 01 FF 00")]
        self.assertEqual(len(fp), 2)
        self.assertEqual(len(erase), 1)
        self.assertEqual(fp[1] + 1, erase[0], "the repeated E must come immediately before the erase")

    def test_custom_fingerprint_is_sent(self) -> None:
        fp = H("01 02 03 04 05 06 07 08 09 0A")
        eng = self.make(fingerprint=fp)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertIn(H("2E F1 5A") + fp, self.t.phys)

    def test_functional_messages_can_be_disabled(self) -> None:
        eng = self.make(functional=False)
        self.assertTrue(self.run_engine(eng)[0])
        self.assertEqual(self.t.func_wo_tp(), [])
        # Tester Present then goes out physically (tx_id None -> panel default id)
        tps = [(p, tx) for p, tx in self.t.func if p == H("3E 80")]
        self.assertTrue(all(tx is None for _, tx in tps))

    def test_default_fingerprint_matches_md(self) -> None:
        self.assertEqual(DEFAULT_FINGERPRINT, H("00 00 8B 1A 06 03 FF FF FF FF"))


class FailureTests(EngineCase):
    """Every failure stops the flow, reports the cause and cleans up the network / ECU."""

    def assert_cleanup(self, expect_reset: bool, expect_post: bool = True) -> None:
        resets = self.t.phys_of(0x11)
        self.assertEqual(len(resets), 1 if expect_reset else 0, [p.hex(" ") for p in self.t.phys[-4:]])
        if expect_post:
            self.assertEqual(self.t.func_wo_tp(), list(PRE_PDUS) + list(POST_PDUS))
        self.assertEqual(self.t.cancel_calls, 1)

    def fail_with(self, key_prefix: bytes, response: bytes, **kw):
        self.t.rules.append(lambda p: [response] if p[:len(key_prefix)] == key_prefix else None)
        eng = self.make(**kw)
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        return msg

    def test_precondition_status_fails_before_the_ecu_enters_the_fbl(self) -> None:
        msg = self.fail_with(H("31 01 FF 03"), H("71 01 FF 03 02"))
        self.assertIn("preconditions", msg)
        self.assertIn("0x02", msg)
        self.assertEqual(self.engine.stage_states[S_PRECONDITIONS], "failed")
        self.assertEqual(self.engine.stage_states[S_SESSION], "pending")
        self.assert_cleanup(expect_reset=False)          # still in the application: no 11 01

    def test_programming_session_nrc22_mentions_battery(self) -> None:
        msg = self.fail_with(H("10 02"), H("7F 10 22"))
        self.assertIn("NRC 0x22", msg)
        self.assertIn("battery", msg)
        self.assertEqual(self.engine.stage_states[S_SESSION], "failed")
        self.assert_cleanup(expect_reset=False)

    def test_invalid_key_hint_names_the_seed_key_dll(self) -> None:
        msg = self.fail_with(H("27 06"), H("7F 27 35"))
        self.assertIn("NRC 0x35", msg)
        self.assertIn("seed-key DLL", msg)
        self.assertEqual(self.engine.stage_states[S_SECURITY], "failed")
        self.assert_cleanup(expect_reset=True)           # ECU is in the FBL -> reset

    def test_missing_key_stops_before_sending_a_key(self) -> None:
        self.t.key = None
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("seed-key DLL", msg)
        self.assertEqual([p for p in self.t.phys if p[:2] == H("27 06")], [])

    def test_fingerprint_rejected(self) -> None:
        msg = self.fail_with(H("2E F1 5A"), H("7F 2E 22"))
        self.assertEqual(self.engine.stage_states[S_FINGERPRINT], "failed")
        self.assertIn("NRC 0x22", msg)
        self.assert_cleanup(expect_reset=True)

    def test_flash_driver_check_failure_does_not_reset_the_ecu(self) -> None:
        # status byte != 0 in a POSITIVE response (CS-11825 L-1)
        first = {"n": 0}

        def rule(p):
            if p[:4] == H("31 01 FF 01"):
                return [H("71 01 FF 01 01")]
            return None
        self.t.rules.append(rule)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("check routine reported failure", msg)
        self.assertEqual(eng.stage_states[S_PRE_DOWNLOAD], "failed")
        self.assertEqual(eng.stage_states[S_ERASE], "pending")
        self.assertEqual(self.t.phys_of(0x11), [], "never reset into an unverified image")
        self.assertEqual(self.t.func_wo_tp(), list(PRE_PDUS) + list(POST_PDUS), "network is still restored")
        self.assertTrue(any("NOT reset" in l for l in self.logs))

    def test_erase_failure_status_is_detected(self) -> None:
        msg = self.fail_with(H("31 01 FF 00"), H("71 01 FF 00 02"))
        self.assertIn("erase routine reported failure", msg)
        self.assertEqual(self.engine.stage_states[S_ERASE], "failed")
        self.assert_cleanup(expect_reset=True)

    def test_erase_nrc22_hints_at_the_flash_driver(self) -> None:
        msg = self.fail_with(H("31 01 FF 00"), H("7F 31 22"))
        self.assertIn("flash driver", msg)

    def test_response_without_status_byte_cannot_be_verified(self) -> None:
        msg = self.fail_with(H("31 01 FF 01"), H("71 01 FF 01"))
        self.assertIn("no status byte", msg)

    def test_application_check_failure_does_not_reset(self) -> None:
        calls = {"n": 0}

        def rule(p):
            if p[:4] == H("31 01 FF 01"):
                calls["n"] += 1
                return [H("71 01 FF 01 00")] if calls["n"] == 1 else [H("71 01 FF 01 01")]
            return None
        self.t.rules.append(rule)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertEqual(eng.stage_states[S_VERIFY], "failed")
        self.assertEqual(eng.stage_states[S_PRE_DOWNLOAD], "done")
        self.assertEqual(self.t.phys_of(0x11), [])

    def test_transfer_data_nrc_stops_with_block_number(self) -> None:
        def rule(p):
            if p[0] == 0x36 and p[1] == 5 and len(p) > 100 and self.t.phys_of(0x34).__len__() == 2:
                return [H("7F 36 72")]
            return None
        self.t.rules.append(rule)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("block 5/129", msg)
        self.assertIn("NRC 0x72", msg)
        self.assertEqual(eng.stage_states[S_TRANSFER_DATA], "failed")
        self.assert_cleanup(expect_reset=True)
        # it really stopped: no 36 after the failing block, then the cleanup reset
        last36 = max(i for i, p in enumerate(self.t.phys) if p[0] == 0x36)
        self.assertEqual(self.t.phys[last36][1], 5)

    def test_wrong_block_counter_echo_is_detected(self) -> None:
        def rule(p):
            if p[0] == 0x36 and p[1] == 2:
                return [H("76 03")]
            return None
        self.t.rules.append(rule)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("block counter mismatch", msg)

    def test_unusable_max_block_length(self) -> None:
        self.t.maxlen = H("74 40 00 00 00 02")
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("max block length", msg)

    def test_reset_failure_is_reported_and_no_second_reset_is_sent(self) -> None:
        msg = self.fail_with(H("11 01"), H("7F 11 22"))
        self.assertEqual(self.engine.stage_states[S_RESET], "failed")
        self.assertEqual(len(self.t.phys_of(0x11)), 1, "the reset was already sent; cleanup must not repeat it")

    def test_silence_ends_with_timeout_message(self) -> None:
        self.t.rules.append(lambda p: [FakeTransport.SILENT] if p[0] == 0x37 else None)
        eng = self.make(driver=None)
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("no response", msg)
        self.assertIn("Transfer Exit", msg)

    def test_watchdog_catches_a_transport_that_never_reports_a_timeout(self) -> None:
        # the real panel cannot detect a lost ISO-TP flow control: the engine's watchdog must
        self.t.emit_timeouts = False
        self.t.rules.append(lambda p: [FakeTransport.SILENT] if p[0] == 0x37 else None)
        eng = self.make(driver=None, p2_ms=50)
        ok, msg = self.run_engine(eng, timeout_s=15)
        self.assertFalse(ok)
        self.assertIn("watchdog", msg)

    def test_send_failure_aborts_with_a_clear_message(self) -> None:
        eng = self.make()
        orig = self.t.send_pdu

        def flaky(pdu, **kw):
            if bytes(pdu)[:2] == H("27 05"):
                return False
            return orig(pdu, **kw)
        self.t.send_pdu = flaky
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("could not be sent", msg)

    def test_functional_send_failure_aborts(self) -> None:
        self.t.func_ok = False
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("functional frame could not be sent", msg)
        # the very first Figure 3 step (P1) is the one that failed; nothing after it ran
        self.assertEqual(eng.stage_states[S_PRE_SESSION], "failed")
        self.assertEqual([eng.stage_states[i] for i in (S_PRE_DTC, S_PRE_FAILSAFE, S_PRE_COMMTX, S_PRECONDITIONS)],
                         ["pending"] * 4)
        self.assertEqual(self.t.phys, [])

    def test_missing_application_image(self) -> None:
        eng = FlashEngine(self.t, fast_settings(app=None))
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("Application", msg)
        self.assertEqual(self.t.phys, [])

    def test_negative_response_for_another_service_is_ignored(self) -> None:
        self.t.rules.append(lambda p: [H("7F 99 22"), H("71 01 FF 03 00")] if p[:4] == H("31 01 FF 03") else None)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)

    def test_unexpected_positive_response_is_ignored_until_the_right_one_arrives(self) -> None:
        self.t.rules.append(lambda p: [H("50 03"), H("71 01 FF 03 00")] if p[:4] == H("31 01 FF 03") else None)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)

    def test_many_pending_responses_are_fine(self) -> None:
        self.t.rules.append(lambda p: [H("7F 31 78")] * 10 + [H("71 01 FF 00 00")] if p[:4] == H("31 01 FF 00") else None)
        eng = self.make()
        ok, msg = self.run_engine(eng)
        self.assertTrue(ok, msg)

    def test_wrong_status_in_programming_session_response(self) -> None:
        msg = self.fail_with(H("10 02"), H("50 03 00 14 00 C8"))
        # 50 03 is not the expected 50 02: ignored, then the watchdog/timeout ends the request
        self.assertIn("no response", msg)


class StopTests(EngineCase):
    def test_stop_during_transfer_cleans_up(self) -> None:
        eng = self.make()
        state = {"stopped": False}
        orig = self.t.send_pdu

        def hook(pdu, **kw):
            r = orig(pdu, **kw)
            if bytes(pdu)[0] == 0x36 and len(self.t.phys_of(0x36)) == 10 and not state["stopped"]:
                state["stopped"] = True
                QTimer.singleShot(0, eng.stop)
            return r
        self.t.send_pdu = hook
        ok, msg = self.run_engine(eng)
        self.assertFalse(ok)
        self.assertIn("Stopped by user", msg)
        self.assertEqual(self.t.cancel_calls, 1)
        self.assertEqual(len(self.t.phys_of(0x11)), 1)                  # ECU is in the FBL -> reset
        self.assertEqual(self.t.func_wo_tp(), list(PRE_PDUS) + list(POST_PDUS))
        n_tp = len([1 for p, _ in self.t.func if p == H("3E 80")])
        for _ in range(8):
            QTimer.singleShot(0, lambda: None)
            self.app.processEvents()
        self.assertEqual(len([1 for p, _ in self.t.func if p == H("3E 80")]), n_tp, "TP must stop after the run")
        self.assertLess(len(self.t.phys_of(0x36)), 20)

    def test_stop_while_idle_is_harmless(self) -> None:
        eng = self.make()
        eng.stop()
        self.assertFalse(eng.running)

    def test_second_stop_interrupts_the_cleanup(self) -> None:
        # silence for the cleanup reset so the cleanup would otherwise wait
        eng = self.make()
        self.t.emit_timeouts = False

        def rule(p):
            if p[:2] == H("11 01"):
                return [FakeTransport.SILENT]
            return None
        self.t.rules.append(rule)
        orig = self.t.send_pdu
        flags = {"stop1": False}

        def hook(pdu, **kw):
            r = orig(pdu, **kw)
            pdu = bytes(pdu)
            if pdu[0] == 0x36 and len(self.t.phys_of(0x36)) == 3 and not flags["stop1"]:
                flags["stop1"] = True
                QTimer.singleShot(0, eng.stop)
            if pdu[:2] == H("11 01"):
                QTimer.singleShot(20, eng.stop)       # user presses Stop again during the cleanup
            return r
        self.t.send_pdu = hook
        ok, msg = self.run_engine(eng, timeout_s=10)
        self.assertFalse(ok)
        self.assertIn("cleanup interrupted", msg)

    def test_stop_failure_marks_running_stage_failed(self) -> None:
        eng = self.make()
        orig = self.t.send_pdu
        flags = {"done": False}

        def hook(pdu, **kw):
            r = orig(pdu, **kw)
            if bytes(pdu)[0] == 0x36 and len(self.t.phys_of(0x36)) == 2 and not flags["done"]:
                flags["done"] = True
                QTimer.singleShot(0, eng.stop)
            return r
        self.t.send_pdu = hook
        self.run_engine(eng)
        self.assertEqual(eng.stage_states[S_PRE_DOWNLOAD], "failed")


class DescribeStagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.drv, self.img = md_images()

    @staticmethod
    def _md_boxes() -> List[Tuple[str, List[str]]]:
        """(title, further rows) of every box of the flow diagram in H-OTA_Programming_Flow.md."""
        with open(H_OTA_MD, encoding="utf-8") as stream:
            text = stream.read()
        boxes = []
        for m in re.finditer(r"^┌─+┐\n(.*?)^└─+┘$", text, re.M | re.S):
            rows = re.findall(r"^│\s*(.*?)\s*│$", m.group(1), re.M)
            boxes.append((rows[0], rows[1:]))
        return boxes

    def test_titles_match_the_h_ota_markdown_exactly(self) -> None:
        if not os.path.isfile(H_OTA_MD):
            self.skipTest("sw_download_doc/H-OTA_Programming_Flow.md not present")
        # a stage's title is the first line inside its box (a box may hold further rows)
        names = [title for title, _ in self._md_boxes()]
        self.assertEqual(len(names), len(STAGE_TITLES))
        self.assertEqual(tuple(names), STAGE_TITLES)

    def test_markdown_splits_figure_3_into_its_own_boxes_in_order(self) -> None:
        if not os.path.isfile(H_OTA_MD):
            self.skipTest("sw_download_doc/H-OTA_Programming_Flow.md not present")
        boxes = self._md_boxes()
        # the four Figure 3 boxes come first, each marked "Global Message" with its request bytes ...
        for (title, rows), step in zip(boxes[:4], PRE_PROGRAMMING_SEQUENCE):
            self.assertEqual(title, step.title)
            self.assertEqual(len(rows), 1, title)
            self.assertTrue(rows[0].startswith("Global Message"), rows[0])
            self.assertTrue(rows[0].endswith(step.pdu.hex(" ").upper()), rows[0])
        # ... and Preconditions (31 01 FF 03) is the box right after them
        self.assertEqual(boxes[4][0], "Preconditions")

    def test_markdown_maps_preconditions_to_ecu_reset_onto_figure_4_without_h(self) -> None:
        if not os.path.isfile(H_OTA_MD):
            self.skipTest("sw_download_doc/H-OTA_Programming_Flow.md not present")
        boxes = self._md_boxes()[len(PRE_STAGES):]            # Preconditions .. ECU Reset
        # Figure 4 order A..M, with step H (SWIL 2) left out
        letters = [rows[0][0] for _, rows in boxes]
        self.assertEqual("".join(letters), "ABCDEFGIJKLM")
        self.assertEqual([t for t, _ in boxes], list(STAGE_TITLES[S_PRECONDITIONS:]))
        for (title, rows), code in zip(boxes, "ABCDEFGIJKLM"):
            self.assertTrue(rows[0].startswith(code + "  "), (title, rows))
        # every box names the request(s) of its Figure 4 step (pinned literally, hex as in the figure)
        want = {
            "A": ["31 01 FF 03"], "B": ["10 02"], "C": ["22 F1 00"], "D": ["27 05", "27 06"],
            "E": ["2E F1 5A"], "F": ["Optional"], "G": ["31 01 FF 00"], "I": ["(34)"],
            "J": ["(36)"], "K": ["(37)"], "L": ["31 01 FF 01"], "M": ["11 01"],
        }
        for (title, rows), code in zip(boxes, "ABCDEFGIJKLM"):
            joined = " | ".join(rows)
            for needle in want[code]:
                self.assertIn(needle, joined, f"step {code} ({title})")
        self.assertNotIn("SWIL) 2", " ".join(r for _, rows in boxes for r in rows))

    def test_codes_are_figure_3_then_figure_4_letters(self) -> None:
        # Figure 4 step H (Download Software Interlock 2) is not part of the flow
        self.assertEqual(STAGE_CODES, ("P1", "P2", "P3", "P4") + tuple("ABCDEFGIJKLM"))
        self.assertEqual(len(STAGE_CODES), len(STAGE_TITLES))
        self.assertEqual(len(STAGE_TITLES), 16)
        self.assertNotIn("Post-Erase Validation", STAGE_TITLES)

    def test_details_for_the_md_images(self) -> None:
        info = describe_stages(FlashSettings(app=self.img, driver=self.drv))
        self.assertEqual(len(info), len(STAGE_TITLES))
        self.assertEqual([s.index for s in info], list(range(len(STAGE_TITLES))))
        self.assertEqual([s.code for s in info], list(STAGE_CODES))
        by = {s.index: s for s in info}
        # P1..P4: the Figure 3 services, global on 0x441
        for stage, step in zip(PRE_STAGES, PRE_PROGRAMMING_SEQUENCE):
            self.assertEqual(by[stage].detail,
                             f"{step.service}: {step.pdu.hex(' ').upper()}  (global 0x441, no response)")
            self.assertTrue(by[stage].enabled)
        self.assertEqual(by[S_PRECONDITIONS].detail, "31 01 FF 03")
        self.assertEqual(by[S_SESSION].detail, "10 02")
        self.assertEqual(by[S_IDENTIFICATION].detail, "22 F1 00")
        self.assertEqual(by[S_FINGERPRINT].detail, "2E F1 5A 00 00 8B 1A 06 03 FF FF FF FF")
        self.assertIn("x4", by[S_PRE_DOWNLOAD].detail)
        self.assertEqual(by[S_ERASE].detail, "31 01 FF 00")
        self.assertEqual(by[S_REQUEST_DOWNLOAD].detail, "34 00 44 10 02 00 00 00 01 FF F0")
        self.assertIn("x129", by[S_TRANSFER_DATA].detail)
        self.assertEqual(by[S_TRANSFER_EXIT].detail, "37")
        self.assertTrue(by[S_VERIFY].detail.startswith("31 01 FF 01 00 04 "))
        self.assertIn("11 01", by[S_RESET].detail)

    def test_disabled_options_show_as_not_enabled(self) -> None:
        info = describe_stages(FlashSettings(app=self.img, driver=None, read_identification=False))
        self.assertFalse(info[S_IDENTIFICATION].enabled)
        self.assertFalse(info[S_PRE_DOWNLOAD].enabled)
        self.assertTrue(info[S_REQUEST_DOWNLOAD].enabled)

    def test_functional_off_disables_the_pre_programming_stages(self) -> None:
        info = describe_stages(FlashSettings(app=self.img, driver=self.drv, functional=False))
        for stage in PRE_STAGES:
            self.assertFalse(info[stage].enabled)
            self.assertIn("skipped", info[stage].detail)
        self.assertTrue(info[S_PRECONDITIONS].enabled)

    def test_settings_problems(self) -> None:
        self.assertTrue(FlashSettings().problems())
        self.assertEqual(FlashSettings(app=self.img).problems(), [])
        self.assertTrue(FlashSettings(app=self.img, fingerprint=b"").problems())
        self.assertTrue(FlashSettings(app=self.img, security_level=6).problems())


if __name__ == "__main__":
    unittest.main()
