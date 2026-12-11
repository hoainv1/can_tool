"""
Flash engine - UDS software download sequencer (H-OTA programming flow).

The sequence follows ``swdownload_flow.md`` (known-good vFlash trace) and
CS-11825: the "Pre-Programming Sequence" (Figure 3, four global messages, codes
P1..P4) followed by the "Major-Programming Sequence" (Figure 4, steps A..M without
H).  It is presented as the 16-stage H-OTA flow of ``sw_download_doc/H-OTA_Programming_Flow.md``:

    #   Stage                         Code  What goes on the wire
    --  ----------------------------  ----  -------------------------------------------------
    1   Extended Diagnostic Session   P1    10 83          global 0x441, no response  (Fig. 3)
    2   DTC Setting Off               P2    85 82          global 0x441, no response  (Fig. 3)
    3   Disable Fail Safe Reaction    P3    31 81 FF 05    global 0x441, no response  (Fig. 3)
    4   Disable Message Transmission  P4    28 81 01       global 0x441, no response  (Fig. 3)
    5   Preconditions                 A     31 01 FF 03
    6   Programming Session           B     10 02
    7   ECU Identification            C     22 F1 00                       (informative)
    8   Security Access               D     27 05 -> seed, 27 06 <key>
    9   Write Fingerprint             E     2E F1 5A <fingerprint>         (starts Tester Present)
    10  Pre-Download Validation       F     flash driver (the spec's SWIL, RAM): 34, 36.., 37 and
                                            the check routine 31 01 FF 01 00 04 <CRC32>
    11  Erase Memory                  G     31 01 FF 00
    12  Request Download              I     34 00 44 <addr> <size>         (application)
    13  Transfer Data                 J     36 <cnt> <data>  x N           (application)
    14  Transfer Exit                 K     37
    15  Verify Programming            L     31 01 FF 01 00 04 <CRC32>
    16  ECU Reset                     M     11 01, then the functional network restore

Step H of Figure 4 (Download Software Interlock 2, optional) is not part of this
flow: the FBL does not use it (the trace has none).

P1..P4 are only sent while the "functional network messages" option is on;
otherwise the four stages are shown as skipped.

The flash driver that the md calls a "software block" *is* the Software
Interlock of CS-11825 (3.4 / 4.1.6: code placed in RAM before erase/program), so
downloading it at position F keeps the stages strictly forward-moving.

Design notes
------------
* What runs is a *sequence* (``core.sequence``): stages of typed steps.  The table
  above is ``default_sequence()``; a tester can export it as JSON, edit it and
  import it again (Software Download page).  ``FlashEngine(..., sequence=...)``
  interprets any valid sequence, the default one produces byte-for-byte the traffic
  of the original hard-coded flow.
* The interpreter (``FlashEngine._flow``) is a generator that yields
  ``_Req`` / ``_Func`` / ``_Sleep`` actions; the engine performs each action and
  resumes the generator with the outcome.  Responses are always delivered via a
  0 ms single-shot so the engine never re-enters the UDS transport from inside
  its own signal emission (the transport clears its pending SID *after* emitting
  ``response_received``).
* Every positive response is validated (SID, echoed block counter, routine
  status byte).  CS-11825 reports erase / check failures inside a *positive*
  response (RQMT 4.1.4.G-3 / L-1), so status 0x00 is required.
* On failure or user stop the sequence's ``cleanup`` steps run (best effort).  The
  default ones restore the network that the functional preparation changed and
  reset the ECU if it is in the FBL, unless the check routine failed - never reset
  into an unverified application.
* The transport is duck-typed (``ui.uds_panel.UDSPanel`` in the tool).
"""
from __future__ import annotations

import math
import zlib
from dataclasses import dataclass
from typing import Callable, Dict, Generator, List, Optional, Sequence, Tuple

from PyQt5.QtCore import QObject, QTimer, pyqtSignal

from core.sequence import (  # noqa: F401  (several names are re-exported for the UI and the tests)
    CLEANUP_STEP_TYPES,
    IMAGE_LABELS,
    POST_PDUS,
    PRE_PDUS,
    PRE_PROGRAMMING_SEQUENCE,
    FlashSequence,
    MissingImageError,
    PreStep,
    SequenceError,
    Step,
    default_sequence,
    describe_stage,
    hexs,
    image_of,
    image_present,
    load_sequence,
    missing_images,
    parse_hex,
    render_detail,
    render_pdu,
    save_sequence,
    static_lookup,
    unmet_reason,
)

# --------------------------------------------------------------------------
# Protocol constants (swdownload_flow.md sections 2-5)
# --------------------------------------------------------------------------

PHYS_TX_ID = 0x7AC            # tester -> ECU (physical)
PHYS_RX_ID = 0x52C            # ECU -> tester
FUNC_TX_ID = 0x441            # functional (broadcast)

# There is deliberately NO "expected" address for the flash driver.  It is linked for the RAM
# address its FBL hands out and that changes with the driver version (the recorded trace used
# 0x08010A00 / 0xE00 B, DCSD_flashdrv_v2.6.hex uses 0x08010200 / 0x290 B), so the address, size and
# CRC of its 0x34 / 0x31 FF01 always come from the HEX file itself (FlashImage.start_address /
# size / crc32) and the ECU judges the range (NRC 0x31 / 0x70 on 0x34).
# The application is different: the FBL erases its region without parameters (md 4.3), so an
# application HEX that starts elsewhere deserves a warning.
EXPECTED_APP_ADDRESS = 0x10020000      # md 4.4: APPL region

ISOTP_MAX_PDU = 4095          # classic ISO-TP first frame carries a 12 bit length

TESTER_PRESENT_PDU = bytes([0x3E, 0x80])
DEFAULT_FINGERPRINT = bytes.fromhex("00008B1A0603FFFFFFFF")   # md 4.1 (trace)

# --------------------------------------------------------------------------
# The built-in sequence: 16 H-OTA stages, Pre-Programming P1..P4 (Fig. 3) + Major-Programming
# A..M minus H (Fig. 4).  A sequence imported from JSON can look completely different; these
# constants describe the DEFAULT one (the index of a stage is its position in the sequence).
# --------------------------------------------------------------------------

DEFAULT_SEQUENCE: FlashSequence = default_sequence()
STAGE_TITLES: Tuple[str, ...] = DEFAULT_SEQUENCE.titles
# P1..P4 = Figure 3 (Pre-Programming), A..M = Figure 4 (Major-Programming); step H (SWIL 2) is not used
STAGE_CODES: Tuple[str, ...] = DEFAULT_SEQUENCE.codes
(S_PRE_SESSION, S_PRE_DTC, S_PRE_FAILSAFE, S_PRE_COMMTX,
 S_PRECONDITIONS, S_SESSION, S_IDENTIFICATION, S_SECURITY, S_FINGERPRINT,
 S_PRE_DOWNLOAD, S_ERASE, S_REQUEST_DOWNLOAD, S_TRANSFER_DATA,
 S_TRANSFER_EXIT, S_VERIFY, S_RESET) = range(16)
PRE_STAGES: Tuple[int, ...] = (S_PRE_SESSION, S_PRE_DTC, S_PRE_FAILSAFE, S_PRE_COMMTX)
assert len(STAGE_TITLES) == len(STAGE_CODES) == S_RESET + 1 and len(PRE_STAGES) == len(PRE_PROGRAMMING_SEQUENCE)
assert STAGE_CODES[S_PRECONDITIONS] == "A" and STAGE_CODES[S_TRANSFER_DATA] == "J" and STAGE_CODES[S_RESET] == "M"

# Relative weight of each stage in "Overall Progress" (the sequence says so per stage): every
# stage counts 1 except Transfer Data, which dominates the run time, so the bar keeps moving
# while the image is being sent.
STAGE_WEIGHTS: Tuple[float, ...] = tuple(stage.weight for stage in DEFAULT_SEQUENCE.stages)

# --------------------------------------------------------------------------
# NRC texts
# --------------------------------------------------------------------------

NRC_NAMES: Dict[int, str] = {
    0x10: "generalReject",
    0x11: "serviceNotSupported",
    0x12: "subFunctionNotSupported",
    0x13: "incorrectMessageLengthOrInvalidFormat",
    0x14: "responseTooLong",
    0x21: "busyRepeatRequest",
    0x22: "conditionsNotCorrect",
    0x24: "requestSequenceError",
    0x25: "noResponseFromSubnetComponent",
    0x26: "failurePreventsExecutionOfRequestedAction",
    0x31: "requestOutOfRange",
    0x33: "securityAccessDenied",
    0x35: "invalidKey",
    0x36: "exceededNumberOfAttempts",
    0x37: "requiredTimeDelayNotExpired",
    0x70: "uploadDownloadNotAccepted",
    0x71: "transferDataSuspended",
    0x72: "generalProgrammingFailure",
    0x73: "wrongBlockSequenceCounter",
    0x78: "requestCorrectlyReceivedResponsePending",
    0x7E: "subFunctionNotSupportedInActiveSession",
    0x7F: "serviceNotSupportedInActiveSession",
}

# (request SID or None for "any", NRC) -> hint shown next to the failure
_NRC_HINTS: Dict[Tuple[Optional[int], int], str] = {
    (0x10, 0x22): "battery voltage outside 9.0-16.5 V or another programming precondition is not met",
    (0x27, 0x35): ("the key was rejected - load the seed-key DLL that matches the FBL "
                   "(the md trace was made with SeedKey_Chrysler_SLP1.dll; the repo's "
                   "SeedKeyDcsd.dll carries the application constants)"),
    (0x27, 0x36): "too many wrong keys - power-cycle the ECU before retrying",
    (0x27, 0x37): "security delay still running - wait or power-cycle the ECU",
    (0x2E, 0x22): "fingerprint rejected - reprogramming attempt counter exhausted?",
    (0x31, 0x22): "routine cannot run (erase: is the flash driver / SWIL downloaded?)",
    (0x34, 0x70): "address range rejected by the ECU - check HEX start address and size",
    (0x36, 0x72): "general programming failure while writing flash",
    (0x36, 0x73): "wrong block sequence counter",
    (None, 0x13): "incorrect message length",
    (None, 0x24): "request sequence error - a previous stage was not accepted or the order is wrong",
    (None, 0x33): "security access denied - the ECU is locked",
}


# --------------------------------------------------------------------------
# Images / settings
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ImageSegment:
    address: int
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class FlashImage:
    """One downloadable software block (flash driver or application)."""

    name: str
    segments: Tuple[ImageSegment, ...]
    path: str = ""

    @classmethod
    def from_bytes(cls, name: str, address: int, data: bytes, path: str = "") -> "FlashImage":
        return cls(name, (ImageSegment(int(address), bytes(data)),), path)

    @classmethod
    def from_hex(cls, name: str, image, path: str = "") -> "FlashImage":
        """Build from a ``core.intel_hex.HexImage``: ONE segment, gaps filled with 0xFF (md 5.2)."""
        segs = tuple(ImageSegment(s.address, bytes(s.data)) for s in image.segments(None))
        return cls(name, segs, path or getattr(image, "path", ""))

    @property
    def size(self) -> int:
        return sum(s.size for s in self.segments)

    @property
    def start_address(self) -> int:
        return self.segments[0].address if self.segments else 0

    @property
    def end_address(self) -> int:
        return (self.segments[-1].address + self.segments[-1].size) if self.segments else 0

    @property
    def crc32(self) -> int:
        """CRC-32 IEEE 802.3 over the whole block (md 5.6; gap fill included)."""
        crc = 0
        for seg in self.segments:
            crc = zlib.crc32(seg.data, crc)
        return crc & 0xFFFFFFFF

    def block_count(self, chunk: int) -> int:
        return int(math.ceil(self.size / float(chunk))) if chunk > 0 else 0


def driver_placement_warning(image: Optional[FlashImage]) -> Optional[str]:
    """Soft warning when the "flash driver" HEX sits where the application belongs (swapped files).

    The driver's own address is never judged (see the comment at ``EXPECTED_APP_ADDRESS``); the one
    thing it cannot be is the application, which starts at ``EXPECTED_APP_ADDRESS``.
    """
    if image is not None and image.start_address == EXPECTED_APP_ADDRESS:
        return (f"it starts at the application address 0x{EXPECTED_APP_ADDRESS:08X} - "
                "is this the application HEX instead of the flash driver?")
    return None


@dataclass
class FlashSettings:
    app: Optional[FlashImage] = None
    driver: Optional[FlashImage] = None
    fingerprint: bytes = DEFAULT_FINGERPRINT
    fingerprint_before_erase: bool = False   # Figure 4 loops E per block; the trace writes it once
    read_identification: bool = True         # stage 3 (22 F1 00, informative)
    functional: bool = True                  # functional prep / restore + Tester Present on 0x441
    reset_on_failure: bool = True            # md 6: after a failure send 11 01
    security_level: int = 0x05               # request-seed sub-function (key = +1)
    functional_id: int = FUNC_TX_ID
    p2_ms: int = 2000                        # wait for the first response (ECU P2 = 45 ms)
    p2star_ms: int = 12000                   # wait after NRC 0x78 (md: P2* = 12005 ms)
    tester_present_ms: int = 4000            # md: 3E 80 every ~4 s
    functional_gap_ms: int = 100             # gap between no-response functional frames

    def problems(self, sequence: Optional[FlashSequence] = None) -> List[str]:
        """Reasons the run cannot start: images the sequence needs, fingerprint, security level."""
        out: List[str] = []
        for name in missing_images(sequence or DEFAULT_SEQUENCE, self):
            out.append(f"{IMAGE_LABELS[name]} HEX is not selected (or empty).")
        if not self.fingerprint:
            out.append("Fingerprint is empty.")
        if not (0 < self.security_level < 0x7F) or self.security_level % 2 == 0:
            out.append("Security level must be an odd request-seed sub-function (e.g. 05).")
        return out


@dataclass(frozen=True)
class StageInfo:
    index: int
    code: str
    title: str
    detail: str
    enabled: bool = True


def describe_stages(s: FlashSettings, sequence: Optional[FlashSequence] = None) -> List[StageInfo]:
    """Static description of the stages for the settings (what the idle UI shows)."""
    seq = sequence or DEFAULT_SEQUENCE
    infos: List[StageInfo] = []
    for index, stage in enumerate(seq.stages):
        detail, enabled = describe_stage(stage, s)
        infos.append(StageInfo(index, stage.code, stage.title, detail, enabled))
    return infos


def settings_to_options(s: FlashSettings) -> Dict[str, object]:
    """The page options that travel with a saved sequence (same names as the JSON ``options``)."""
    return {
        "fingerprint": bytes(s.fingerprint),
        "security_level": s.security_level,
        "read_identification": s.read_identification,
        "functional": s.functional,
        "fingerprint_before_erase": s.fingerprint_before_erase,
        "reset_on_failure": s.reset_on_failure,
        "p2_ms": s.p2_ms,
        "p2star_ms": s.p2star_ms,
        "tester_present_ms": s.tester_present_ms,
        "functional_gap_ms": s.functional_gap_ms,
    }


# --------------------------------------------------------------------------
# Internal actions / results
# --------------------------------------------------------------------------

class FlashError(Exception):
    """A stage failed; ``message`` is shown to the user."""

    def __init__(self, message: str, stage: Optional[int] = None, check_failed: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.check_failed = check_failed


Validator = Callable[[bytes], Optional[str]]


@dataclass
class _Req:
    pdu: bytes
    label: str
    validate: Optional[Validator] = None


@dataclass
class _Func:
    pdus: Sequence[bytes]
    label: str
    tx_id: Optional[int]
    gap_ms: int


@dataclass
class _Sleep:
    ms: int


@dataclass
class _Reply:
    ok: bool
    pdu: bytes = b""
    nrc: Optional[int] = None
    error: str = ""
    timed_out: bool = False


_IDLE, _ADVANCING, _WAIT, _TIMER = range(4)     # engine states
_MAIN, _CLEANUP = range(2)                      # flow phases


def _expect_prefix(prefix: bytes) -> Validator:
    def check(pdu: bytes) -> Optional[str]:
        if bytes(pdu[:len(prefix)]) != prefix:
            return f"unexpected positive response {hexs(pdu)} (expected {hexs(prefix)} ...)"
        return None
    return check


def _expect_routine(rid: int, what: str, failure_hint: str, sub_function: int = 0x01) -> Validator:
    """71 <sub> <rid> <status>: CS-11825 reports routine failures in the positive response."""
    prefix = bytes([0x71, sub_function & 0x7F, (rid >> 8) & 0xFF, rid & 0xFF])

    def check(pdu: bytes) -> Optional[str]:
        if bytes(pdu[:4]) != prefix:
            return f"unexpected positive response {hexs(pdu)} (expected {hexs(prefix)} <status>)"
        if len(pdu) < 5:
            return f"{what}: response {hexs(pdu)} carries no status byte - result cannot be verified"
        if pdu[4] != 0x00:
            return f"{what} reported failure, status 0x{pdu[4]:02X} ({failure_hint})"
        return None
    return check


def _expect_routine_of(pdu: bytes, what: str, failure_hint: str) -> Validator:
    """Routine-status validator for the routine control request ``pdu`` (31 <sub> <rid hi> <rid lo> ...)."""
    return _expect_routine((pdu[2] << 8) | pdu[3], what, failure_hint, pdu[1])


def _all_of(validators: Sequence[Validator]) -> Optional[Validator]:
    if not validators:
        return None

    def check(pdu: bytes) -> Optional[str]:
        for validator in validators:
            problem = validator(pdu)
            if problem:
                return problem
        return None
    return check


def _expect_block_echo(counter: int) -> Validator:
    def check(pdu: bytes) -> Optional[str]:
        if len(pdu) < 2 or pdu[0] != 0x76:
            return f"unexpected positive response {hexs(pdu)} (expected 76 {counter:02X})"
        if pdu[1] != counter:
            return f"block counter mismatch: sent 0x{counter:02X}, ECU confirmed 0x{pdu[1]:02X}"
        return None
    return check


def _parse_max_block_len(pdu: bytes) -> Optional[int]:
    """74 <lengthFormatIdentifier> <maxNumberOfBlockLength>: high nibble = number of bytes."""
    if len(pdu) < 3 or pdu[0] != 0x74:
        return None
    nbytes = pdu[1] >> 4
    raw = bytes(pdu[2:2 + nbytes]) if nbytes else bytes(pdu[2:])
    if not raw:
        return None
    return int.from_bytes(raw, "big")


def _validate_request_download(pdu: bytes) -> Optional[str]:
    if len(pdu) < 3 or pdu[0] != 0x74:
        return f"unexpected positive response {hexs(pdu)} (expected 74 <format> <maxBlockLength>)"
    length = _parse_max_block_len(pdu)
    if length is None or length <= 2:
        return f"ECU announced an unusable max block length in {hexs(pdu)}"
    return None


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------

class FlashEngine(QObject):
    """Runs the programming flow against a UDS transport (``ui.uds_panel.UDSPanel``)."""

    stage_changed = pyqtSignal(int, str)       # stage index, 'running' | 'done' | 'failed' | 'skipped'
    stage_detail = pyqtSignal(int, str)        # short status text for a stage card
    stage_progress = pyqtSignal(int, float)    # 0..1 inside the stage
    overall_progress = pyqtSignal(float)       # 0..100
    transfer_progress = pyqtSignal(int, int)   # bytes confirmed, bytes total (all images)
    log_line = pyqtSignal(str)                 # PDU-level log line (no timestamp)
    finished = pyqtSignal(bool, str)           # ok, message

    def __init__(self, transport, settings: FlashSettings, parent: Optional[QObject] = None,
                 sequence: Optional[FlashSequence] = None) -> None:
        super().__init__(parent)
        self._t = transport
        self._s = settings
        self._seq: FlashSequence = sequence or DEFAULT_SEQUENCE
        self._stages = self._seq.stages
        self._weights: Tuple[float, ...] = tuple(stage.weight for stage in self._stages)
        self._total_weight = sum(self._weights) or 1.0

        self._state = _IDLE
        self._phase = _MAIN
        self._epoch = 0
        self._resume_epoch = 0
        self._pending_value: object = None
        self._gen: Optional[Generator] = None

        self._req: Optional[_Req] = None
        self._func: Optional[_Func] = None
        self._func_queue: List[bytes] = []

        self._stage_idx = -1
        self._done_weight = 0.0
        self._bytes_total = 0
        self._bytes_done = 0
        self._chunks: Dict[str, int] = {}          # image name -> data bytes per 0x36 (from its 0x34)
        self._in_programming = False
        self._check_failed = False
        self._reset_sent = False
        self._pre_sent = False
        self._abort_message = ""
        self._connected = False
        self.stage_states: List[str] = ["pending"] * len(self._stages)

        self._tp_timer = QTimer(self)
        self._tp_timer.timeout.connect(self._on_tp_tick)
        self._wd_timer = QTimer(self)
        self._wd_timer.setSingleShot(True)
        self._wd_timer.timeout.connect(self._on_watchdog)
        self._step_timer = QTimer(self)
        self._step_timer.setSingleShot(True)
        self._step_timer.timeout.connect(self._on_step_timer)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._state != _IDLE

    @property
    def settings(self) -> FlashSettings:
        return self._s

    @property
    def sequence(self) -> FlashSequence:
        return self._seq

    def start(self) -> None:
        if self._state != _IDLE:
            return
        s = self._s
        self._epoch += 1
        self._phase = _MAIN
        self._stage_idx = -1
        self.stage_states = ["pending"] * len(self._stages)
        self._done_weight = 0.0
        self._bytes_total = self._planned_bytes()
        self._bytes_done = 0
        self._chunks = {}
        self._in_programming = False
        self._check_failed = False
        self._reset_sent = False
        self._pre_sent = False
        self._abort_message = ""
        self._req = None
        self._func = None
        self._func_queue = []
        self._connect_transport()
        self._gen = self._flow()
        self.overall_progress.emit(0.0)
        self._resume_later(None)

    def stop(self) -> None:
        """User stop: abort the flow, then run the cleanup (network restore)."""
        if self._state == _IDLE:
            return
        if self._phase == _CLEANUP:
            self._epoch += 1
            self._stop_timers()
            self._t.cancel_request()
            self._finish(False, (self._abort_message or "Stopped by user") + " (cleanup interrupted)")
            return
        self._fail(FlashError("Stopped by user", self._stage_idx if self._stage_idx >= 0 else None))

    # ------------------------------------------------------------------
    # Transport wiring
    # ------------------------------------------------------------------

    def _connect_transport(self) -> None:
        if self._connected:
            return
        self._t.response_received.connect(self._on_response)
        self._t.request_timeout.connect(self._on_timeout)
        self._connected = True

    def _disconnect_transport(self) -> None:
        if not self._connected:
            return
        for sig, slot in ((self._t.response_received, self._on_response),
                          (self._t.request_timeout, self._on_timeout)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connected = False

    def _tx_id(self) -> int:
        return int(getattr(self._t, "tx_id", PHYS_TX_ID))

    def _rx_id(self) -> int:
        return int(getattr(self._t, "rx_id", PHYS_RX_ID))

    # ------------------------------------------------------------------
    # Logging / progress helpers
    # ------------------------------------------------------------------

    def _log(self, text: str) -> None:
        self.log_line.emit(text)

    def _tag(self) -> str:
        if self._phase == _CLEANUP:
            return "[cleanup]"
        if 0 <= self._stage_idx < len(self._stages):
            return f"[{self._stages[self._stage_idx].code}]"
        return "[-]"

    def _overall(self, stage: int, fraction: float) -> None:
        frac = max(0.0, min(1.0, fraction))
        self.overall_progress.emit(100.0 * (self._done_weight + self._weights[stage] * frac) / self._total_weight)

    def _planned_bytes(self) -> int:
        """Bytes the transfer_data steps that will run are going to send (for the transfer label)."""
        s = self._s
        lookup = static_lookup(s)
        total = 0
        for stage in self._stages:
            if unmet_reason(stage.requires, lookup):
                continue
            for step in stage.steps:
                if step.type != "transfer_data" or unmet_reason(step.requires, lookup):
                    continue
                img = s.driver if step.image == "driver" else s.app
                if image_present(img):
                    total += img.size
        return total

    def _begin(self, idx: int) -> None:
        self._stage_idx = idx
        self.stage_states[idx] = "running"
        self.stage_changed.emit(idx, "running")
        self.stage_progress.emit(idx, 0.0)
        self._overall(idx, 0.0)
        self._log(f"=== [{self._stages[idx].code}] {self._stages[idx].title} ===")

    def _end(self, idx: int, state: str = "done") -> None:
        self.stage_states[idx] = state
        self._done_weight += self._weights[idx]
        self.stage_changed.emit(idx, state)
        self.stage_progress.emit(idx, 1.0)
        self.overall_progress.emit(100.0 * self._done_weight / self._total_weight)

    def _skip(self, idx: int, reason: str) -> None:
        self._stage_idx = idx
        self.stage_detail.emit(idx, reason)
        self._log(f"=== [{self._stages[idx].code}] {self._stages[idx].title}: skipped ({reason}) ===")
        self._end(idx, "skipped")

    def _fraction(self, idx: int, fraction: float) -> None:
        self.stage_progress.emit(idx, fraction)
        self._overall(idx, fraction)

    # ------------------------------------------------------------------
    # Generator driver
    # ------------------------------------------------------------------

    def _resume_later(self, value: object) -> None:
        self._state = _ADVANCING
        self._pending_value = value
        self._resume_epoch = self._epoch
        QTimer.singleShot(0, self._on_resume)

    def _on_resume(self) -> None:
        if self._resume_epoch != self._epoch or self._state != _ADVANCING or self._gen is None:
            return
        value, self._pending_value = self._pending_value, None
        try:
            action = self._gen.send(value)
        except StopIteration:
            self._on_generator_done()
            return
        except FlashError as exc:
            self._on_flow_error(exc)
            return
        except Exception as exc:    # a bug in the flow - report, never hang
            self._on_flow_error(FlashError(f"Internal error: {exc!r}",
                                           self._stage_idx if self._stage_idx >= 0 else None))
            return
        self._dispatch(action)

    def _dispatch(self, action: object) -> None:
        if isinstance(action, _Req):
            self._send_request(action)
        elif isinstance(action, _Func):
            self._start_functional(action)
        elif isinstance(action, _Sleep):
            self._state = _TIMER
            self._func = None
            self._step_timer.start(max(0, action.ms))
        else:
            self._on_flow_error(FlashError(f"Internal error: unknown action {action!r}"))

    def _on_generator_done(self) -> None:
        if self._phase == _MAIN:
            self._finish(True, "Software download completed successfully")
        else:
            self._finish(False, self._abort_message or "Aborted")

    def _on_flow_error(self, exc: FlashError) -> None:
        if self._phase == _MAIN:
            self._fail(exc)
        else:       # an error while cleaning up: nothing more we can do
            self._finish(False, self._abort_message or exc.message)

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    def _send_request(self, req: _Req) -> None:
        s = self._s
        self._req = req
        self._state = _WAIT
        frames = 1 if len(req.pdu) <= 7 else 1 + int(math.ceil((len(req.pdu) - 6) / 7.0))
        self._arm_watchdog(s.p2_ms + 2000 + frames * 20)
        self._log(f"{self._tag()} TX 0x{self._tx_id():03X}  {hexs(req.pdu, 16)}   ({req.label})")
        ok = self._t.send_pdu(req.pdu, expected_sid=req.pdu[0],
                              timeout_ms=s.p2_ms, pending_timeout_ms=s.p2star_ms)
        if not ok and self._req is req and self._state == _WAIT:
            self._wd_timer.stop()
            self._request_failed(_Reply(False, error=f"{req.label}: request could not be sent "
                                                     f"(is CAN connected and started?)"))

    def _on_response(self, event: object) -> None:
        if self._state != _WAIT or self._req is None or not isinstance(event, dict):
            return
        req = self._req
        pdu = bytes(event.get("pdu", b"") or b"")
        if not pdu:
            return
        sid = req.pdu[0]

        if event.get("pending", False):
            if len(pdu) >= 3 and pdu[1] != sid:
                return
            self._arm_watchdog(self._s.p2star_ms + 2000)
            self._log(f"{self._tag()} RX 0x{self._rx_id():03X}  {hexs(pdu)}   NRC 0x78 "
                      f"{NRC_NAMES[0x78]} - waiting")
            return

        if pdu[0] == 0x7F:
            if len(pdu) >= 3 and pdu[1] != sid:
                self._log(f"{self._tag()} RX ignored: negative response for another service {hexs(pdu)}")
                return
            nrc = pdu[2] if len(pdu) >= 3 else 0
            self._log(f"{self._tag()} RX 0x{self._rx_id():03X}  {hexs(pdu)}   "
                      f"NRC 0x{nrc:02X} {NRC_NAMES.get(nrc, 'unknown')}")
            reply = _Reply(False, pdu, nrc=nrc)
        elif pdu[0] == (sid + 0x40) & 0xFF:
            err = req.validate(pdu) if req.validate is not None else None
            self._log(f"{self._tag()} RX 0x{self._rx_id():03X}  {hexs(pdu, 16)}   "
                      f"{'OK' if err is None else 'INVALID: ' + err}")
            reply = _Reply(err is None, pdu, error=err or "")
        else:
            self._log(f"{self._tag()} RX ignored: unexpected response {hexs(pdu)}")
            return

        self._wd_timer.stop()
        self._resume_later(reply)

    def _on_timeout(self, message: str = "") -> None:
        if self._state != _WAIT or self._req is None:
            return
        self._wd_timer.stop()
        self._request_failed(_Reply(False, timed_out=True,
                                    error=f"{self._req.label}: no response (timeout)"))

    def _on_watchdog(self) -> None:
        if self._state != _WAIT or self._req is None:
            return
        label = self._req.label
        self._request_failed(_Reply(False, timed_out=True,
                                    error=f"{label}: no response (watchdog - ISO-TP flow control or "
                                          f"CAN traffic lost?)"))

    def _request_failed(self, reply: _Reply) -> None:
        """Transport-level failure (send error / timeout)."""
        if self._phase == _MAIN:
            self._fail(FlashError(reply.error, self._stage_idx if self._stage_idx >= 0 else None))
        else:
            self._resume_later(reply)

    def _arm_watchdog(self, ms: int) -> None:
        self._wd_timer.start(max(1, int(ms)))

    # ------------------------------------------------------------------
    # Functional (no-response) messages and Tester Present
    # ------------------------------------------------------------------

    def _start_functional(self, action: _Func) -> None:
        self._func = action
        self._func_queue = list(action.pdus)
        self._state = _TIMER
        self._send_next_functional()

    def _send_next_functional(self) -> None:
        action = self._func
        if action is None:
            return
        if not self._func_queue:
            self._func = None
            self._resume_later(None)
            return
        pdu = self._func_queue.pop(0)
        self._log(f"{self._tag()} TX 0x{(action.tx_id or self._tx_id()):03X}  {hexs(pdu)}   "
                  f"({action.label}, no response)")
        if not self._t.send_functional_pdu(pdu, action.tx_id):
            err = FlashError(f"{action.label}: functional frame could not be sent "
                             f"(is CAN connected and started?)",
                             self._stage_idx if self._stage_idx >= 0 else None)
            self._func = None
            self._func_queue = []
            if self._phase == _MAIN:
                self._fail(err)
            else:
                self._resume_later(None)
            return
        self._step_timer.start(max(0, action.gap_ms))

    def _on_step_timer(self) -> None:
        if self._state != _TIMER:
            return
        if self._func is not None:
            self._send_next_functional()
        else:
            self._resume_later(None)

    def _start_tp(self) -> None:
        if not self._tp_timer.isActive():
            self._tp_timer.start(max(50, self._s.tester_present_ms))
            self._log(f"{self._tag()} Tester Present 3E 80 every {self._s.tester_present_ms} ms "
                      f"({'functional 0x%03X' % self._s.functional_id if self._s.functional else 'physical'})")

    def _stop_tp(self) -> None:
        self._tp_timer.stop()

    def _on_tp_tick(self) -> None:
        if self._state == _IDLE or self._phase != _MAIN:
            self._tp_timer.stop()
            return
        tx = self._s.functional_id if self._s.functional else None
        if not self._t.send_functional_pdu(TESTER_PRESENT_PDU, tx):
            self._fail(FlashError("Tester Present could not be sent (was CAN stopped?)",
                                  self._stage_idx if self._stage_idx >= 0 else None))

    # ------------------------------------------------------------------
    # Failure / cleanup / finish
    # ------------------------------------------------------------------

    def _stop_timers(self) -> None:
        self._tp_timer.stop()
        self._wd_timer.stop()
        self._step_timer.stop()

    def _fail(self, exc: FlashError) -> None:
        if self._state == _IDLE or self._phase != _MAIN:
            return
        self._epoch += 1                      # drop any scheduled resume
        self._stop_timers()
        self._t.cancel_request()
        self._req = None
        self._func = None
        self._func_queue = []
        if exc.check_failed:
            self._check_failed = True
        self._abort_message = exc.message
        idx = exc.stage if exc.stage is not None else (self._stage_idx if self._stage_idx >= 0 else None)
        if idx is not None and 0 <= idx < len(self._stages) and self.stage_states[idx] == "running":
            self.stage_states[idx] = "failed"
            self.stage_changed.emit(idx, "failed")
        if idx is not None and 0 <= idx < len(self._stages):
            self.stage_detail.emit(idx, exc.message)
        self._log(f"ERROR: {exc.message}")
        self._phase = _CLEANUP
        self._gen = self._cleanup()
        self._resume_later(None)

    def _finish(self, ok: bool, message: str) -> None:
        self._stop_timers()
        self._disconnect_transport()
        self._epoch += 1
        self._state = _IDLE
        self._gen = None
        self._req = None
        self._func = None
        if ok:
            self.overall_progress.emit(100.0)
        self._log(("DONE: " if ok else "FAILED: ") + message)
        self.finished.emit(ok, message)

    # ------------------------------------------------------------------
    # Flow helpers (generators)
    # ------------------------------------------------------------------

    def _failure_text(self, label: str, pdu: bytes, reply: _Reply) -> str:
        if reply.timed_out:
            return reply.error or f"{label}: no response (timeout)"
        if reply.nrc is not None:
            sid = pdu[0] if pdu else None
            hint = _NRC_HINTS.get((sid, reply.nrc)) or _NRC_HINTS.get((None, reply.nrc))
            text = (f"{label}: negative response {hexs(reply.pdu)} - NRC 0x{reply.nrc:02X} "
                    f"{NRC_NAMES.get(reply.nrc, 'unknown')}")
            return text + (f" ({hint})" if hint else "")
        return f"{label}: {reply.error}"

    def _call(self, stage: int, pdu: bytes, label: str, validate: Optional[Validator] = None,
              informative: bool = False, check: bool = False,
              expect_nrc: Optional[Sequence[int]] = None):
        """Send one request; raise FlashError unless it was accepted.

        ``informative``: a negative response is logged and ignored (e.g. ECU identification).
        ``check``: failures mean "image not verified" => never reset into the application.
        ``expect_nrc``: the request is *supposed* to be rejected with one of these NRCs.
        """
        reply = yield _Req(bytes(pdu), label, validate)
        if expect_nrc:
            wanted = "/".join(f"0x{n:02X}" for n in expect_nrc)
            if reply.nrc is not None and reply.nrc in expect_nrc:
                self._log(f"{self._tag()} NRC 0x{reply.nrc:02X} was expected - OK")
                return reply
            if reply.nrc is None and not reply.timed_out and reply.pdu:
                raise FlashError(f"{label}: the ECU answered {hexs(reply.pdu)} but a negative response "
                                 f"(NRC {wanted}) was expected", stage)
            raise FlashError(f"{self._failure_text(label, bytes(pdu), reply)} (expected NRC {wanted})", stage)
        if reply.ok:
            return reply
        text = self._failure_text(label, bytes(pdu), reply)
        if informative and reply.nrc is not None:
            self._log(f"{self._tag()} {text} - ignored (informative stage)")
            return reply
        raise FlashError(text, stage, check_failed=check)

    def _functional(self, pdus: Sequence[bytes], label: str):
        tx = self._s.functional_id
        yield _Func(tuple(pdus), label, tx, self._s.functional_gap_ms)

    def _request_download(self, stage: int, img: FlashImage, label: str,
                         address: Optional[int] = None, size: Optional[int] = None):
        if len(img.segments) != 1:
            raise FlashError(f"{img.name}: exactly one memory segment is supported "
                             f"(found {len(img.segments)})", stage)
        seg = img.segments[0]
        addr = seg.address if address is None else address       # a sequence may override both
        length = seg.size if size is None else size              # (to test the ECU's range checks)
        pdu = bytes([0x34, 0x00, 0x44]) + addr.to_bytes(4, "big") + length.to_bytes(4, "big")
        reply = yield from self._call(stage, pdu, label, _validate_request_download)
        max_len = _parse_max_block_len(reply.pdu) or 0
        chunk = min(max_len, ISOTP_MAX_PDU) - 2        # minus SID + block counter (md 5.3)
        if chunk <= 0:
            raise FlashError(f"{label}: unusable max block length {max_len}", stage)
        self._log(f"{self._tag()} {img.name}: addr 0x{addr:08X}, size 0x{length:X} "
                  f"({length} B), max block length {max_len} -> {chunk} data bytes per 0x36")
        return chunk

    def _transfer(self, stage: int, img: FlashImage, chunk: int, label: str, f_lo: float, f_hi: float):
        data = img.segments[0].data
        total_blocks = img.block_count(chunk)
        counter = 1
        sent = 0
        for n, off in enumerate(range(0, len(data), chunk), start=1):
            part = data[off:off + chunk]
            pdu = bytes([0x36, counter]) + part
            yield from self._call(stage, pdu, f"{label} block {n}/{total_blocks}",
                                  _expect_block_echo(counter))
            sent += len(part)
            self._bytes_done += len(part)
            frac = sent / float(len(data))
            self.stage_detail.emit(stage, f"{img.name}: block {n}/{total_blocks}  "
                                          f"({sent} / {len(data)} B)")
            self._fraction(stage, f_lo + (f_hi - f_lo) * frac)
            self.transfer_progress.emit(self._bytes_done, self._bytes_total)
            counter = (counter + 1) & 0xFF            # md 5.4: wraps FF -> 00

    def _security_access(self, stage: int, level: int, label: str = ""):
        seed_label = f"{label} - Request Seed" if label else "Request Seed"
        key_label = f"{label} - Send Key" if label else "Send Key"
        reply = yield from self._call(stage, bytes([0x27, level]), seed_label,
                                      _expect_prefix(bytes([0x67, level])))
        seed = bytes(reply.pdu[2:])
        if not seed:
            raise FlashError("Request Seed: the ECU returned an empty seed", stage)
        self._log(f"{self._tag()} seed {hexs(seed)}")
        if not any(seed):
            self._log(f"{self._tag()} all-zero seed: the ECU is already unlocked, no key is sent")
            return
        key = self._t.calculate_security_key(seed, level)
        if not key:
            raise FlashError("Security Access: the seed-key DLL could not compute a key "
                             "(load the FBL seed-key DLL in the UDS tab)", stage)
        self._log(f"{self._tag()} key {hexs(bytes(key))}")
        yield from self._call(stage, bytes([0x27, (level + 1) & 0xFF]) + bytes(key),
                              key_label, _expect_prefix(bytes([0x67, (level + 1) & 0xFF])))

    # ------------------------------------------------------------------
    # Sequence interpreter
    # ------------------------------------------------------------------

    def _unmet(self, requires: Sequence[str]) -> Optional[str]:
        """Reason text of the first ``requires`` condition that does not hold right now, or None."""
        runtime = {
            "in_programming": self._in_programming,
            "check_failed": self._check_failed,
            "reset_sent": self._reset_sent,
            "network_prepared": self._pre_sent,
        }
        static = static_lookup(self._s)
        return unmet_reason(requires, lambda name: runtime[name] if name in runtime else static(name))

    def _render(self, template: str, stage: int) -> bytes:
        try:
            return render_pdu(template, self._s)
        except MissingImageError as exc:
            raise FlashError(str(exc), stage) from None
        except ValueError as exc:
            raise FlashError(f"invalid request {template!r}: {exc}", stage) from None

    def _image(self, name: str, stage: int) -> FlashImage:
        try:
            return image_of(self._s, name)
        except MissingImageError as exc:
            raise FlashError(str(exc), stage) from None

    def _run_request(self, stage: int, step: Step):
        s = self._s
        pdu = self._render(step.pdu, stage)
        label = step.label or hexs(pdu, 8)
        sid = pdu[0]
        validators: List[Validator] = []
        prefix_len = 1                                   # where the data after the echoed id starts
        if step.expect:
            prefix = parse_hex(step.expect)
            validators.append(_expect_prefix(prefix))
            prefix_len = len(prefix)
        if step.routine_status:
            validators.append(_expect_routine_of(pdu, step.what or "routine", step.hint or "see the routine"))
        if step.expect_nrc:
            def only_negative(positive: bytes) -> Optional[str]:
                return f"positive response {hexs(positive)} received"
            validate: Optional[Validator] = only_negative
        else:
            validate = _all_of(validators)
        if sid == 0x11:
            self._reset_sent = True            # whatever happens now, cleanup must not reset again
        reply = yield from self._call(stage, pdu, label, validate, informative=step.informative,
                                      check=step.check, expect_nrc=step.expect_nrc or None)
        if not reply.ok:
            return                              # informative / expected negative response
        if sid == 0x10 and len(pdu) >= 2 and (pdu[1] & 0x7F) == 0x02:
            self._in_programming = True         # the ECU is now in the FBL
            if len(reply.pdu) >= 6:
                p2 = (reply.pdu[2] << 8) | reply.pdu[3]
                p2s = ((reply.pdu[4] << 8) | reply.pdu[5]) * 10
                self._log(f"{self._tag()} FBL timing: P2 {p2} ms, P2* {p2s} ms")
        elif sid == 0x11:
            self._in_programming = False
        if step.detail:
            self.stage_detail.emit(stage, render_detail(step.detail, s, bytes(reply.pdu[prefix_len:])))

    def _run_step(self, stage: int, step: Step, f_lo: float, f_hi: float):
        s = self._s
        kind = step.type
        if kind == "functional":
            pdu = self._render(step.pdu, stage)
            self._pre_sent = True               # the network has to be restored after a failure / stop
            yield from self._functional([pdu], step.label or hexs(pdu))
        elif kind == "request":
            yield from self._run_request(stage, step)
        elif kind == "security_access":
            level = step.level if step.level is not None else s.security_level
            yield from self._security_access(stage, level, step.label)
        elif kind == "request_download":
            img = self._image(step.image, stage)
            label = step.label or f"Request Download ({IMAGE_LABELS[step.image].lower()})"
            self._chunks[step.image] = yield from self._request_download(
                stage, img, label, step.address, step.size)
        elif kind == "transfer_data":
            img = self._image(step.image, stage)
            label = step.label or IMAGE_LABELS[step.image]
            chunk = self._chunks.get(step.image, 0)
            if chunk <= 0:
                raise FlashError(f"{label}: transfer_data needs a successful request_download of "
                                 f"'{step.image}' before it", stage)
            yield from self._transfer(stage, img, chunk, label, f_lo, f_hi)
        elif kind == "tester_present":
            if step.action == "start":
                self._start_tp()                # md 4.1: 3E 80 every ~4 s from here on
            else:
                self._stop_tp()
        elif kind == "delay":
            yield _Sleep(step.ms)
        else:
            raise FlashError(f"unknown step type {kind!r}", stage)

    # ------------------------------------------------------------------
    # The flow: the stages of the sequence, one after the other
    # ------------------------------------------------------------------

    def _flow(self):
        missing = missing_images(self._seq, self._s)
        if missing:
            raise FlashError(f"{IMAGE_LABELS[missing[0]]} HEX is not selected")
        for idx, stage in enumerate(self._stages):
            reason = self._unmet(stage.requires)
            if reason:
                self._skip(idx, reason)
                continue
            self._begin(idx)
            count = len(stage.steps)
            for k, step in enumerate(stage.steps):
                if not self._unmet(step.requires):          # a step whose condition fails is left out
                    yield from self._run_step(idx, step, k / count, (k + 1) / count)
                self._fraction(idx, (k + 1) / count)
            self._end(idx)

    def _cleanup(self):
        """After a failure / stop: run the sequence's cleanup steps (best effort, no validation)."""
        s = self._s
        self._log("Cleanup: restoring ECU / network state")
        if self._check_failed:
            self._log("Cleanup: the check routine failed - the ECU is NOT reset into the image")
        for step in self._seq.cleanup:
            if self._unmet(step.requires):
                continue
            if step.type == "delay":
                yield _Sleep(step.ms)
                continue
            try:
                pdu = render_pdu(step.pdu, s)
            except (MissingImageError, ValueError) as exc:
                self._log(f"Cleanup: step {step.label or step.pdu!r} skipped ({exc})")
                continue
            label = step.label or hexs(pdu, 8)
            if step.type == "request":
                if pdu[0] == 0x11:
                    self._reset_sent = True
                yield _Req(pdu, label, None)
            elif step.type == "functional":
                yield _Func((pdu,), label, s.functional_id, s.functional_gap_ms)
