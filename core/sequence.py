"""
Programming sequence model: what the flash engine runs, and its JSON form.

A *sequence* is an ordered list of **stages** (the boxes of the flow diagram), each
holding an ordered list of **steps** (the UDS actions behind the box).  The
built-in H-OTA flow (CS-11825 Figures 3 + 4, see ``sw_download_doc/H-OTA_Programming_Flow.md``) is
just :func:`default_sequence`; a tester can export it with "Save Current Sequence",
edit the JSON (reorder / skip / add steps, change request bytes ...) and bring it
back with "Import Sequence".  This module has no Qt dependency.

JSON layout (``"format"``/``"version"``/``"name"``/``"description"``/``"options"``
are optional on import)::

    {
      "format": "stla-dcsd-sequence", "version": 1,
      "name": "my test",
      "options": { "fingerprint": "00 00 8B 1A 06 03 FF FF FF FF", "functional": true, ... },
      "stages": [
        { "code": "A", "title": "Preconditions",
          "steps": [ { "type": "request", "pdu": "31 01 FF 03", "routine_status": true } ] }
      ],
      "cleanup": [ { "type": "request", "pdu": "11 01", "requires": ["in_programming"] } ]
    }

Step types (all steps also accept ``requires``)::

    functional        pdu                      global (no response) message on the functional id
    request           pdu                      physical request, waits for the response
                      expect                   hex prefix the positive response must start with
                      expect_nrc               ["24"]  the ECU must answer with one of these NRCs
                      routine_status           71 01 <rid> <status>: status byte must be 00
                      what / hint              text of the routine failure message
                      informative              a negative response is logged and ignored
                      check                    a failure means "image not verified": cleanup does
                                               not reset the ECU into it
                      detail                   text for the stage card after success
    security_access   [level]                  27 <level> -> seed, 27 <level+1> <key from the DLL>
    request_download  image [address] [size]   34 00 44 <addr> <size>; remembers the block length
    transfer_data     image                    36 <counter> <data> ... until the image is sent
    tester_present    action: start | stop     3E 80 every ``tester_present_ms``
    delay             ms

``pdu`` is hex and may contain ``{fingerprint}``, ``{crc32:app}``, ``{size:driver}``,
``{addr:app}`` (images are ``driver`` or ``app``).  A request whose SID is 10 with
sub-function 02 marks the ECU as being in the programming session; SID 11 marks the
reset as sent (both decide what the cleanup does after a failure).

``requires`` is a condition or a list of conditions (``"!name"`` negates).  A stage
whose condition is not met is shown as *skipped*, a step is silently left out:

    functional, identification, driver, fingerprint_before_erase, reset_on_failure
        - the options of the page
    in_programming, check_failed, reset_sent, network_prepared
        - run-time state (meaningful in ``cleanup``)
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

FORMAT_NAME = "stla-dcsd-sequence"
FORMAT_VERSION = 1
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_STAGES = 200
MAX_STEPS = 5000
MAX_PDU_BYTES = 4095

IMAGE_NAMES: Tuple[str, ...] = ("driver", "app")
IMAGE_LABELS: Dict[str, str] = {"driver": "Flash driver", "app": "Application"}


def hexs(data: bytes, limit: Optional[int] = None) -> str:
    """'31 01 FF 03' style text; optionally shortened with a byte count."""
    data = bytes(data)
    if limit is not None and len(data) > limit:
        return " ".join(f"{b:02X}" for b in data[:limit]) + f" ...({len(data)} bytes)"
    return " ".join(f"{b:02X}" for b in data)


def parse_hex(text: str) -> bytes:
    """Whole hex bytes, separators (space, comma) and 0x prefixes allowed.  Raises ValueError."""
    cleaned = re.sub(r"0[xX]", " ", str(text))
    cleaned = "".join(cleaned.replace(",", " ").split())
    if not cleaned:
        raise ValueError("empty hex string")
    if len(cleaned) % 2:
        raise ValueError(f"odd number of hex digits in {text!r}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError:
        raise ValueError(f"not a hex string: {text!r}") from None


# ==========================================================================
# The Pre-Programming Sequence (CS-11825 Figure 3) and the network restore
# ==========================================================================

class PreStep(NamedTuple):
    """One service of the Pre-Programming Sequence (a stage of its own)."""

    title: str      # stage / card title (the subtitle of the Figure 3 box)
    service: str    # the diagnostic service named in the Figure 3 box
    pdu: bytes


# CS-11825 4.1.1 / Figure 3 "Pre-Programming Sequence" (4.1.2 A..D).  All four are global
# (functional) messages with the suppress-positive-response bit set, and the spec requires
# them "in the order defined in Figure 3" - do not reorder.
PRE_PROGRAMMING_SEQUENCE: Tuple[PreStep, ...] = (
    PreStep("Extended Diagnostic Session", "Diagnostic Session Control", bytes([0x10, 0x83])),
    PreStep("DTC Setting Off", "Control DTC Setting", bytes([0x85, 0x82])),
    PreStep("Disable Fail Safe Reaction", "Routine Control", bytes([0x31, 0x81, 0xFF, 0x05])),
    PreStep("Disable Message Transmission", "Communication Control", bytes([0x28, 0x81, 0x01])),
)
PRE_PDUS: Tuple[bytes, ...] = tuple(step.pdu for step in PRE_PROGRAMMING_SEQUENCE)
# CS-11825 Figure 6 "Post-Programming Sequence" (network restore)
POST_PDUS: Tuple[bytes, ...] = (
    bytes([0x10, 0x83]),
    bytes([0x28, 0x80, 0x01]),              # enable normal-message Tx again
    bytes([0x31, 0x82, 0xFF, 0x05]),        # stop fail-safe-off routine
    bytes([0x85, 0x81]),                    # DTC setting on
    bytes([0x10, 0x81]),                    # default session
)

# ==========================================================================
# Conditions
# ==========================================================================

STATIC_CONDITIONS: Tuple[str, ...] = (
    "functional", "identification", "driver", "fingerprint_before_erase", "reset_on_failure")
RUNTIME_CONDITIONS: Tuple[str, ...] = (
    "in_programming", "check_failed", "reset_sent", "network_prepared")
ALL_CONDITIONS: Tuple[str, ...] = STATIC_CONDITIONS + RUNTIME_CONDITIONS

# name -> (text when the condition holds, text when it does not)
CONDITION_TEXT: Dict[str, Tuple[str, str]] = {
    "functional": ("functional network messages are on", "functional network messages are off"),
    "identification": ("ECU identification is enabled", "ECU identification is disabled"),
    "driver": ("a flash driver is selected", "no flash driver selected"),
    "fingerprint_before_erase": ("'fingerprint again before erase' is on",
                                 "'fingerprint again before erase' is off"),
    "reset_on_failure": ("'reset ECU after a failure' is on", "'reset ECU after a failure' is off"),
    "in_programming": ("the ECU is in the programming session", "the ECU is not in the programming session"),
    "check_failed": ("the check routine failed", "the check routine did not fail"),
    "reset_sent": ("an ECU reset was already sent", "no ECU reset was sent yet"),
    "network_prepared": ("functional messages were sent", "no functional message was sent yet"),
}

Lookup = Callable[[str], Optional[bool]]


def image_present(image: Any) -> bool:
    return image is not None and bool(getattr(image, "segments", True))


def static_lookup(settings: Any) -> Lookup:
    """Condition lookup that knows only the page options (run-time conditions give None)."""
    def lookup(name: str) -> Optional[bool]:
        if name == "functional":
            return bool(settings.functional)
        if name == "identification":
            return bool(settings.read_identification)
        if name == "driver":
            return image_present(settings.driver)
        if name == "fingerprint_before_erase":
            return bool(settings.fingerprint_before_erase)
        if name == "reset_on_failure":
            return bool(settings.reset_on_failure)
        return None
    return lookup


def unmet_reason(requires: Sequence[str], lookup: Lookup) -> Optional[str]:
    """Text of the first condition that is not met, or None.  Unknown (None) values count as met."""
    for cond in requires:
        negated = cond.startswith("!")
        name = cond[1:] if negated else cond
        value = lookup(name)
        if value is None:
            continue
        if bool(value) == negated:
            when_true, when_false = CONDITION_TEXT[name]
            return when_true if negated else when_false
    return None


# ==========================================================================
# Placeholders in pdu / detail texts
# ==========================================================================

_PLACEHOLDER = re.compile(r"\{([a-z0-9_]+)(?::([a-z0-9_]+))?\}")
_PDU_PLACEHOLDERS = ("fingerprint", "crc32", "size", "addr")
_DETAIL_PLACEHOLDERS = _PDU_PLACEHOLDERS + ("data", "fid")


class MissingImageError(Exception):
    """A step needs an image that is not selected."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{IMAGE_LABELS.get(name, name)} HEX is not selected")
        self.name = name


def image_of(settings: Any, name: str) -> Any:
    img = settings.driver if name == "driver" else settings.app if name == "app" else None
    if not image_present(img):
        raise MissingImageError(name)
    return img


def _image_value(kind: str, settings: Any, name: str) -> bytes:
    img = image_of(settings, name)
    if kind == "crc32":
        return int(img.crc32).to_bytes(4, "big")
    if kind == "size":
        return int(img.size).to_bytes(4, "big")
    return int(img.start_address).to_bytes(4, "big")                     # addr


def referenced_images(template: str) -> List[str]:
    """Image names used by ``{crc32:app}`` style placeholders of ``template``."""
    out: List[str] = []
    for m in _PLACEHOLDER.finditer(template or ""):
        if m.group(1) in ("crc32", "size", "addr") and m.group(2) in IMAGE_NAMES and m.group(2) not in out:
            out.append(m.group(2))
    return out


def render_pdu(template: str, settings: Any) -> bytes:
    """Resolve the placeholders of a request template into bytes (MissingImageError if needed)."""
    def sub(m: "re.Match[str]") -> str:
        kind, arg = m.group(1), m.group(2)
        if kind == "fingerprint" and arg is None:
            return hexs(bytes(settings.fingerprint))
        if kind in ("crc32", "size", "addr") and arg in IMAGE_NAMES:
            return hexs(_image_value(kind, settings, arg))
        raise ValueError(f"unknown placeholder {m.group(0)}")
    return parse_hex(_PLACEHOLDER.sub(sub, template))


def render_detail(template: str, settings: Any, data: bytes = b"") -> str:
    """Resolve the placeholders of a stage-card text (unknown / unavailable ones stay as written)."""
    def sub(m: "re.Match[str]") -> str:
        kind, arg = m.group(1), m.group(2)
        try:
            if kind == "fid" and arg is None:
                return f"0x{int(settings.functional_id):03X}"
            if kind == "data" and arg is None:
                return hexs(data)
            if kind == "fingerprint" and arg is None:
                return hexs(bytes(settings.fingerprint))
            if kind in ("crc32", "size", "addr") and arg in IMAGE_NAMES:
                img = image_of(settings, arg)
                if kind == "crc32":
                    return f"{int(img.crc32):08X}"
                if kind == "size":
                    return str(int(img.size))
                return f"0x{int(img.start_address):08X}"
        except MissingImageError:
            pass
        return m.group(0)
    return _PLACEHOLDER.sub(sub, template)


class _DummySettings:
    """Stand-in used to syntax-check templates at import time."""

    fingerprint = b"\x00"
    functional_id = 0x441

    class _Img:
        crc32 = 0
        size = 1
        start_address = 0
        segments = (object(),)

    driver = _Img()
    app = _Img()


def check_pdu_template(template: str) -> Optional[str]:
    """None if ``template`` renders to a plausible PDU, else a message."""
    for m in _PLACEHOLDER.finditer(template):
        kind, arg = m.group(1), m.group(2)
        if kind not in _PDU_PLACEHOLDERS:
            return f"unknown placeholder {m.group(0)} (allowed: {{fingerprint}}, {{crc32:IMG}}, {{size:IMG}}, {{addr:IMG}})"
        if kind == "fingerprint" and arg is not None:
            return f"{m.group(0)}: the fingerprint takes no image"
        if kind != "fingerprint" and arg not in IMAGE_NAMES:
            return f"{m.group(0)}: the image must be one of {', '.join(IMAGE_NAMES)}"
    try:
        pdu = render_pdu(template, _DummySettings)
    except ValueError as exc:
        return str(exc)
    if len(pdu) > MAX_PDU_BYTES:
        return f"PDU is longer than {MAX_PDU_BYTES} bytes"
    return None


# ==========================================================================
# Model
# ==========================================================================

STEP_TYPES: Tuple[str, ...] = (
    "functional", "request", "security_access", "request_download", "transfer_data",
    "tester_present", "delay")
CLEANUP_STEP_TYPES: Tuple[str, ...] = ("functional", "request", "delay")

# type -> (required keys, optional keys); "type" and "requires" are always allowed
_STEP_KEYS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "functional": (("pdu",), ("label",)),
    "request": (("pdu",), ("label", "expect", "expect_nrc", "informative", "check",
                           "routine_status", "what", "hint", "detail")),
    "security_access": ((), ("label", "level")),
    "request_download": (("image",), ("label", "address", "size")),
    "transfer_data": (("image",), ("label",)),
    "tester_present": (("action",), ()),
    "delay": (("ms",), ()),
}


@dataclass(frozen=True)
class Step:
    type: str
    label: str = ""
    requires: Tuple[str, ...] = ()
    pdu: str = ""
    expect: str = ""
    expect_nrc: Tuple[int, ...] = ()
    informative: bool = False
    check: bool = False
    routine_status: bool = False
    what: str = ""
    hint: str = ""
    detail: str = ""
    image: str = ""
    level: Optional[int] = None
    address: Optional[int] = None
    size: Optional[int] = None
    action: str = ""
    ms: int = 0

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"type": self.type}
        if self.label:
            out["label"] = self.label
        for key in ("pdu", "expect"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.expect_nrc:
            out["expect_nrc"] = [f"{n:02X}" for n in self.expect_nrc]
        for key in ("informative", "check", "routine_status"):
            if getattr(self, key):
                out[key] = True
        for key in ("what", "hint", "detail", "image", "action"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.level is not None:
            out["level"] = self.level
        if self.address is not None:
            out["address"] = f"0x{self.address:08X}"
        if self.size is not None:
            out["size"] = self.size
        if self.type == "delay":
            out["ms"] = self.ms
        if self.requires:
            out["requires"] = list(self.requires)
        return out

    def images(self) -> List[str]:
        """Images this step needs (``image`` parameter and placeholders of ``pdu``)."""
        out = referenced_images(self.pdu)
        if self.image in IMAGE_NAMES and self.image not in out:
            out.append(self.image)
        return out


@dataclass(frozen=True)
class Stage:
    code: str
    title: str
    steps: Tuple[Step, ...] = ()
    requires: Tuple[str, ...] = ()
    weight: float = 1.0
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"code": self.code, "title": self.title}
        if self.requires:
            out["requires"] = list(self.requires)
        if self.weight != 1.0:
            out["weight"] = self.weight
        if self.detail:
            out["detail"] = self.detail
        out["steps"] = [s.to_dict() for s in self.steps]
        return out


@dataclass(frozen=True)
class FlashSequence:
    name: str
    stages: Tuple[Stage, ...]
    cleanup: Tuple[Step, ...] = ()
    description: str = ""
    options: Optional[Dict[str, Any]] = field(default=None, compare=False)

    def to_dict(self, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {"format": FORMAT_NAME, "version": FORMAT_VERSION, "name": self.name}
        if self.description:
            out["description"] = self.description
        opts = options if options is not None else self.options
        if opts:
            out["options"] = options_to_json(opts)
        out["stages"] = [s.to_dict() for s in self.stages]
        out["cleanup"] = [s.to_dict() for s in self.cleanup]
        return out

    @property
    def codes(self) -> Tuple[str, ...]:
        return tuple(s.code for s in self.stages)

    @property
    def titles(self) -> Tuple[str, ...]:
        return tuple(s.title for s in self.stages)

    def all_steps(self) -> List[Step]:
        return [step for st in self.stages for step in st.steps]


class SequenceError(Exception):
    """A sequence could not be loaded; ``messages`` explain every problem found."""

    def __init__(self, messages: Sequence[str]) -> None:
        self.messages: List[str] = list(messages)
        super().__init__("; ".join(self.messages))


# ==========================================================================
# Options (the page settings that travel with a sequence)
# ==========================================================================

# name -> ("bool",) | ("int", lo, hi) | ("hex", min_len, max_len) ; same names as FlashSettings
OPTION_SPECS: Dict[str, Tuple[Any, ...]] = {
    "fingerprint": ("hex", 1, 64),
    "security_level": ("int", 1, 0x7E),
    "read_identification": ("bool",),
    "functional": ("bool",),
    "fingerprint_before_erase": ("bool",),
    "reset_on_failure": ("bool",),
    "p2_ms": ("int", 50, 60000),
    "p2star_ms": ("int", 1000, 60000),
    "tester_present_ms": ("int", 500, 10000),
    "functional_gap_ms": ("int", 0, 5000),
}


def options_to_json(options: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in OPTION_SPECS:
        if key in options:
            value = options[key]
            out[key] = hexs(value) if key == "fingerprint" else value
    return out


def parse_options(raw: Any, errors: List[str], path: str = "options") -> Optional[Dict[str, Any]]:
    """Validate the ``options`` object; returns typed values (fingerprint as bytes)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errors.append(f"{path}: must be an object")
        return None
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        spec = OPTION_SPECS.get(key)
        if spec is None:
            errors.append(f"{path}.{key}: unknown option (known: {', '.join(OPTION_SPECS)})")
            continue
        kind = spec[0]
        if kind == "bool":
            if not isinstance(value, bool):
                errors.append(f"{path}.{key}: must be true or false")
                continue
            out[key] = value
        elif kind == "int":
            if isinstance(value, bool) or not isinstance(value, int) or not spec[1] <= value <= spec[2]:
                errors.append(f"{path}.{key}: must be an integer from {spec[1]} to {spec[2]}")
                continue
            out[key] = value
        else:   # hex
            try:
                data = parse_hex(value) if isinstance(value, str) else None
            except ValueError as exc:
                errors.append(f"{path}.{key}: {exc}")
                continue
            if data is None or not spec[1] <= len(data) <= spec[2]:
                errors.append(f"{path}.{key}: must be a hex string of {spec[1]} to {spec[2]} bytes")
                continue
            out[key] = data
    return out


# ==========================================================================
# JSON -> model
# ==========================================================================

def _strict_int(value: Any, lo: int, hi: int) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if lo <= value <= hi else None
    if isinstance(value, str):
        try:
            number = int(value.strip(), 0)
        except ValueError:
            return None
        return number if lo <= number <= hi else None
    return None


def _parse_requires(raw: Any, path: str, errors: List[str]) -> Tuple[str, ...]:
    if raw is None:
        return ()
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        errors.append(f"{path}.requires: must be a condition name or a list of names")
        return ()
    out: List[str] = []
    for item in items:
        name = item[1:] if item.startswith("!") else item
        if name not in ALL_CONDITIONS:
            errors.append(f"{path}.requires: unknown condition {item!r} (known: {', '.join(ALL_CONDITIONS)})")
        else:
            out.append(item)
    return tuple(out)


def _parse_step(raw: Any, path: str, errors: List[str], allowed_types: Sequence[str]) -> Optional[Step]:
    if not isinstance(raw, dict):
        errors.append(f"{path}: must be an object")
        return None
    n_before = len(errors)
    stype = raw.get("type")
    if stype not in allowed_types:
        errors.append(f"{path}.type: {stype!r} is not valid here (allowed: {', '.join(allowed_types)})")
        return None
    required, optional = _STEP_KEYS[stype]
    for key in raw:
        if key not in ("type", "requires") + required + optional:
            errors.append(f"{path}: unknown key {key!r} for a {stype!r} step "
                          f"(allowed: {', '.join(('type', 'requires') + required + optional)})")
    for key in required:
        if key not in raw:
            errors.append(f"{path}: a {stype!r} step needs {key!r}")
    kw: Dict[str, Any] = {"type": stype, "requires": _parse_requires(raw.get("requires"), path, errors)}

    def text(key: str, max_len: int = 200) -> str:
        value = raw.get(key, "")
        if not isinstance(value, str) or len(value) > max_len:
            errors.append(f"{path}.{key}: must be text of at most {max_len} characters")
            return ""
        return value

    def flag(key: str) -> bool:
        value = raw.get(key, False)
        if not isinstance(value, bool):
            errors.append(f"{path}.{key}: must be true or false")
            return False
        return value

    for key in ("label", "what", "hint", "detail"):
        if key in raw:
            kw[key] = text(key)
    for key in ("informative", "check", "routine_status"):
        if key in raw:
            kw[key] = flag(key)

    if "pdu" in raw:
        pdu = raw["pdu"]
        if not isinstance(pdu, str):
            errors.append(f"{path}.pdu: must be a hex string")
        else:
            problem = check_pdu_template(pdu)
            if problem:
                errors.append(f"{path}.pdu: {problem}")
            kw["pdu"] = pdu
    if "expect" in raw:
        try:
            if not isinstance(raw["expect"], str):
                raise ValueError("must be a hex string")
            parse_hex(raw["expect"])
            kw["expect"] = raw["expect"]
        except ValueError as exc:
            errors.append(f"{path}.expect: {exc}")
    if "expect_nrc" in raw:
        items = raw["expect_nrc"] if isinstance(raw["expect_nrc"], list) else [raw["expect_nrc"]]
        nrcs: List[int] = []
        for item in items:
            try:
                if not isinstance(item, str):
                    raise ValueError
                data = parse_hex(item)
                if len(data) != 1 or data[0] == 0:
                    raise ValueError
                nrcs.append(data[0])
            except ValueError:
                errors.append(f"{path}.expect_nrc: use hex strings of one byte, e.g. [\"24\", \"78\"] (got {item!r})")
        if not nrcs and not any(e.startswith(f"{path}.expect_nrc") for e in errors):
            errors.append(f"{path}.expect_nrc: must not be empty")
        kw["expect_nrc"] = tuple(nrcs)
    if "image" in raw:
        if raw["image"] not in IMAGE_NAMES:
            errors.append(f"{path}.image: must be one of {', '.join(IMAGE_NAMES)} (got {raw['image']!r})")
        else:
            kw["image"] = raw["image"]
    if "level" in raw:
        level = _strict_int(raw["level"], 1, 0x7E)
        if level is None or level % 2 == 0:
            errors.append(f"{path}.level: must be an odd request-seed sub-function from 1 to 125 (e.g. 5)")
        else:
            kw["level"] = level
    if "address" in raw:
        address = _strict_int(raw["address"], 0, 0xFFFFFFFF)
        if address is None:
            errors.append(f"{path}.address: must be a 32 bit number, e.g. \"0x10020000\"")
        else:
            kw["address"] = address
    if "size" in raw:
        size = _strict_int(raw["size"], 1, 0xFFFFFFFF)
        if size is None:
            errors.append(f"{path}.size: must be a number from 1 to 4294967295")
        else:
            kw["size"] = size
    if "action" in raw:
        if raw["action"] not in ("start", "stop"):
            errors.append(f"{path}.action: must be \"start\" or \"stop\"")
        else:
            kw["action"] = raw["action"]
    if "ms" in raw:
        ms = _strict_int(raw["ms"], 0, 600000)
        if ms is None or isinstance(raw["ms"], str):
            errors.append(f"{path}.ms: must be an integer from 0 to 600000")
        else:
            kw["ms"] = ms

    if stype == "request":
        if raw.get("expect") and raw.get("expect_nrc") is not None:
            errors.append(f"{path}: 'expect' and 'expect_nrc' exclude each other")
        if raw.get("informative") is True and raw.get("expect_nrc") is not None:
            errors.append(f"{path}: 'informative' and 'expect_nrc' exclude each other")
        if raw.get("routine_status") is True and isinstance(kw.get("pdu"), str):
            try:
                pdu = render_pdu(kw["pdu"], _DummySettings)
            except ValueError:
                pdu = b""
            if len(pdu) < 4 or pdu[0] != 0x31:
                errors.append(f"{path}.routine_status: needs a routine control request (31 .. .. ..)")
    return Step(**kw) if len(errors) == n_before else None


def _parse_stage(raw: Any, path: str, errors: List[str]) -> Optional[Stage]:
    if not isinstance(raw, dict):
        errors.append(f"{path}: must be an object")
        return None
    n_before = len(errors)
    for key in raw:
        if key not in ("code", "title", "steps", "requires", "weight", "detail"):
            errors.append(f"{path}: unknown key {key!r} (allowed: code, title, steps, requires, weight, detail)")
    code, title = raw.get("code"), raw.get("title")
    if not isinstance(code, str) or not 1 <= len(code) <= 8:
        errors.append(f"{path}.code: must be text of 1 to 8 characters")
    if not isinstance(title, str) or not 1 <= len(title) <= 60:
        errors.append(f"{path}.title: must be text of 1 to 60 characters")
    detail = raw.get("detail", "")
    if not isinstance(detail, str) or len(detail) > 300:
        errors.append(f"{path}.detail: must be text of at most 300 characters")
    weight = raw.get("weight", 1.0)
    if isinstance(weight, bool) or not isinstance(weight, (int, float)) or not 0 < weight <= 100:
        errors.append(f"{path}.weight: must be a number above 0 and up to 100")
        weight = 1.0
    requires = _parse_requires(raw.get("requires"), path, errors)
    raw_steps = raw.get("steps", [])
    steps: List[Step] = []
    if not isinstance(raw_steps, list):
        errors.append(f"{path}.steps: must be a list")
    else:
        for k, raw_step in enumerate(raw_steps):
            step = _parse_step(raw_step, f"{path}.steps[{k}]", errors, STEP_TYPES)
            if step is not None:
                steps.append(step)
    if len(errors) != n_before:
        return None
    return Stage(code, title, tuple(steps), requires, float(weight), detail)


def sequence_from_dict(data: Any) -> FlashSequence:
    """Validate and build a sequence; raises :class:`SequenceError` listing every problem."""
    errors: List[str] = []
    if not isinstance(data, dict):
        raise SequenceError(["the file must contain a JSON object"])
    fmt = data.get("format")
    if fmt is not None and fmt != FORMAT_NAME:
        errors.append(f"format: {fmt!r} is not a sequence file (expected {FORMAT_NAME!r})")
    version = data.get("version", FORMAT_VERSION)
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= FORMAT_VERSION:
        errors.append(f"version: {version!r} is not supported (this tool reads version {FORMAT_VERSION})")
    for key in data:
        if key not in ("format", "version", "name", "description", "options", "stages", "cleanup"):
            errors.append(f"unknown top-level key {key!r}")
    name = data.get("name", "")
    if not isinstance(name, str) or len(name) > 100:
        errors.append("name: must be text of at most 100 characters")
        name = ""
    description = data.get("description", "")
    if not isinstance(description, str) or len(description) > 2000:
        errors.append("description: must be text of at most 2000 characters")
        description = ""
    options = parse_options(data.get("options"), errors)

    stages: List[Stage] = []
    raw_stages = data.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        errors.append("stages: must be a non-empty list")
    elif len(raw_stages) > MAX_STAGES:
        errors.append(f"stages: at most {MAX_STAGES} stages are supported")
    else:
        for i, raw in enumerate(raw_stages):
            stage = _parse_stage(raw, f"stages[{i}]", errors)
            if stage is not None:
                stages.append(stage)
        seen: Dict[str, int] = {}
        for i, st in enumerate(stages):
            if st.code in seen:
                errors.append(f"stages[{i}].code: {st.code!r} is already used by an earlier stage")
            seen.setdefault(st.code, i)
        if sum(len(st.steps) for st in stages) > MAX_STEPS:
            errors.append(f"at most {MAX_STEPS} steps are supported")

    cleanup: List[Step] = []
    raw_cleanup = data.get("cleanup", [])
    if not isinstance(raw_cleanup, list):
        errors.append("cleanup: must be a list")
    else:
        for k, raw in enumerate(raw_cleanup):
            step = _parse_step(raw, f"cleanup[{k}]", errors, CLEANUP_STEP_TYPES)
            if step is not None:
                cleanup.append(step)
    if errors:
        raise SequenceError(errors)
    return FlashSequence(name or "Imported sequence", tuple(stages), tuple(cleanup), description, options)


def load_sequence(path: str) -> FlashSequence:
    """Read a sequence JSON file (raises SequenceError with a readable message)."""
    try:
        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            raise SequenceError([f"the file is {size} bytes; at most {MAX_FILE_BYTES} are accepted"])
        with open(path, "r", encoding="utf-8-sig") as stream:
            data = json.load(stream)
    except SequenceError:
        raise
    except OSError as exc:
        raise SequenceError([f"cannot read the file: {exc}"]) from None
    except UnicodeDecodeError:
        raise SequenceError(["the file is not UTF-8 text"]) from None
    except json.JSONDecodeError as exc:
        raise SequenceError([f"not valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"]) from None
    return sequence_from_dict(data)


def _is_flat(obj: Any) -> bool:
    scalar = (str, int, float, bool, type(None))
    if isinstance(obj, list):
        return all(isinstance(v, scalar) for v in obj)
    if isinstance(obj, dict):
        return all(isinstance(v, scalar) or (isinstance(v, list) and _is_flat(v)) for v in obj.values())
    return False


def _pretty(obj: Any, level: int = 0, width: int = 110) -> str:
    """Indented JSON that keeps short flat objects (one step, a list of names) on a single line."""
    pad = "  " * level
    one = json.dumps(obj, ensure_ascii=False)
    if _is_flat(obj) and len(pad) + len(one) <= width:
        return one
    inner = "  " * (level + 1)
    if isinstance(obj, dict) and obj:
        items = [f"{inner}{json.dumps(k, ensure_ascii=False)}: {_pretty(v, level + 1, width)}"
                 for k, v in obj.items()]
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(obj, list) and obj:
        items = [inner + _pretty(v, level + 1, width) for v in obj]
        return "[\n" + ",\n".join(items) + "\n" + pad + "]"
    return one


def save_sequence(path: str, sequence: FlashSequence, options: Optional[Dict[str, Any]] = None) -> None:
    """Write ``sequence`` (and the page ``options``) as readable JSON; raises OSError."""
    text = _pretty(sequence.to_dict(options))
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text + "\n")


# ==========================================================================
# Questions about a sequence for a given set of settings
# ==========================================================================

def missing_images(sequence: FlashSequence, settings: Any) -> List[str]:
    """Names of the images the sequence needs (in steps that will run) but that are not selected."""
    lookup = static_lookup(settings)
    out: List[str] = []
    for stage in sequence.stages:
        if unmet_reason(stage.requires, lookup):
            continue
        for step in stage.steps:
            if unmet_reason(step.requires, lookup):
                continue
            for name in step.images():
                if not image_present(settings.driver if name == "driver" else settings.app) and name not in out:
                    out.append(name)
    return out


_CHUNK_ESTIMATE = 1016   # md 5.3 (maxBlockLen 0x3FA - 2); the real value comes from the 0x34 response


def _missing_text(name: str) -> str:
    return f"no {IMAGE_LABELS[name].lower()} HEX"


def _step_summary(step: Step, settings: Any) -> str:
    try:
        if step.type == "request":
            return hexs(render_pdu(step.pdu, settings))
        if step.type == "security_access":
            level = step.level if step.level is not None else int(settings.security_level)
            return f"27 {level:02X} -> seed, 27 {(level + 1) & 0xFF:02X} -> key"
        if step.type == "request_download":
            img = image_of(settings, step.image)
            seg = img.segments[0]
            address = step.address if step.address is not None else seg.address
            size = step.size if step.size is not None else seg.size
            return "34 00 44 " + hexs(address.to_bytes(4, "big") + size.to_bytes(4, "big"))
        if step.type == "transfer_data":
            img = image_of(settings, step.image)
            return f"36 x{img.block_count(_CHUNK_ESTIMATE)} ({img.size} B)"
        if step.type == "delay":
            return f"wait {step.ms} ms"
    except MissingImageError as exc:
        return _missing_text(exc.name)
    except ValueError:
        return step.pdu
    return ""


def describe_stage(stage: Stage, settings: Any) -> Tuple[str, bool]:
    """(card text, enabled) of a stage for the given settings (what the idle UI shows)."""
    lookup = static_lookup(settings)
    reason = unmet_reason(stage.requires, lookup)
    if reason:
        return f"{reason} - skipped", False
    if stage.detail:
        return render_detail(stage.detail, settings), True
    parts: List[str] = []
    run: List[str] = []

    def flush() -> None:
        if run:
            parts.append(f"global 0x{int(settings.functional_id):03X}: " + ", ".join(run))
            run.clear()

    for step in stage.steps:
        if unmet_reason(step.requires, lookup):
            continue
        if step.type == "functional":
            try:
                run.append(hexs(render_pdu(step.pdu, settings)))
            except (MissingImageError, ValueError):
                run.append(step.pdu)
            continue
        flush()
        text = _step_summary(step, settings)
        if text:
            parts.append(text)
    flush()
    return " -> ".join(parts), True


# ==========================================================================
# The built-in H-OTA flow
# ==========================================================================

_FBL_CHECK_HINT = "CRC/signature mismatch - the ECU will NOT be reset into this image"


def _check_routine(image: str, label: str, detail: str) -> Step:
    return Step("request", label=label, pdu="31 01 FF 01 00 04 {crc32:%s}" % image,
                routine_status=True, what="check routine", hint=_FBL_CHECK_HINT, check=True, detail=detail)


def default_sequence() -> FlashSequence:
    """The 16-stage H-OTA flow: Pre-Programming P1..P4 (Fig. 3) + Major-Programming A..M minus H (Fig. 4)."""
    stages: List[Stage] = []
    total = len(PRE_PROGRAMMING_SEQUENCE)
    for n, pre in enumerate(PRE_PROGRAMMING_SEQUENCE, start=1):
        stages.append(Stage(
            f"P{n}", pre.title, requires=("functional",),
            detail=f"{pre.service}: {hexs(pre.pdu)}  (global {{fid}}, no response)",
            steps=(Step("functional", pdu=hexs(pre.pdu),
                        label=f"Pre-Programming {n}/{total} - {pre.service} - {pre.title}"),)))
    stages += [
        Stage("A", "Check Prog Preconditions", steps=(
            Step("request", label="Check Programming Preconditions", pdu="31 01 FF 03", routine_status=True,
                 what="programming preconditions", hint="a condition failed, e.g. low/high battery voltage"),)),
        Stage("B", "Programming Session", steps=(
            Step("request", label="Programming Session", pdu="10 02", expect="50 02"),)),
        Stage("C", "ECU Identification", requires=("identification",), steps=(
            Step("request", label="Read Diagnostic Version/Variant", pdu="22 F1 00", expect="62 F1 00",
                 informative=True, detail="version/variant {data}"),)),
        Stage("D", "Security Access", steps=(Step("security_access"),)),
        Stage("E", "Write Fingerprint", steps=(
            Step("request", label="Write Fingerprint", pdu="2E F1 5A {fingerprint}", expect="6E F1 5A"),
            Step("tester_present", action="start"))),
        Stage("F", "Pre-Download Validation", requires=("driver",), steps=(
            Step("request_download", image="driver", label="Request Download (flash driver)"),
            Step("transfer_data", image="driver", label="Flash driver"),
            Step("request", label="Transfer Exit (flash driver)", pdu="37", expect="77"),
            _check_routine("driver", "Check Routine (flash driver)",
                           "flash driver verified, CRC {crc32:driver}"))),
        Stage("G", "Erase Memory", steps=(
            Step("request", label="Write Fingerprint (before erase)", pdu="2E F1 5A {fingerprint}",
                 expect="6E F1 5A", requires=("fingerprint_before_erase",)),
            Step("request", label="Erase Memory", pdu="31 01 FF 00", routine_status=True,
                 what="erase routine", hint="the flash could not be erased"))),
        Stage("I", "Request Download", steps=(
            Step("request_download", image="app", label="Request Download (application)"),)),
        Stage("J", "Transfer Data", weight=6.0, steps=(
            Step("transfer_data", image="app", label="Application"),)),
        Stage("K", "Transfer Exit", steps=(
            Step("request", label="Transfer Exit (application)", pdu="37", expect="77"),)),
        Stage("L", "Verify Programming", steps=(
            _check_routine("app", "Check Routine (application)", "application verified, CRC {crc32:app}"),)),
        Stage("M", "ECU Reset", steps=(
            Step("tester_present", action="stop"),
            Step("request", label="ECU Reset", pdu="11 01", expect="51 01")) + tuple(
            Step("functional", pdu=hexs(pdu), label="network restore", requires=("functional",))
            for pdu in POST_PDUS)),
    ]
    cleanup = (
        Step("request", label="ECU Reset (cleanup)", pdu="11 01",
             requires=("reset_on_failure", "in_programming", "!check_failed", "!reset_sent")),
    ) + tuple(
        Step("functional", pdu=hexs(pdu), label="network restore", requires=("functional", "network_prepared"))
        for pdu in POST_PDUS)
    return FlashSequence(
        "Default ECU programming flow", tuple(stages), cleanup,
        "CS-11825 Pre-Programming Sequence (Figure 3, P1-P4) and Major-Programming Sequence "
        "(Figure 4, steps A-M without H), as recorded in swdownload_flow.md.")
