"""Editing the values of a programming-sequence stage (double-click a box on the Software Download page).

The sequence model (:mod:`core.sequence`) is immutable and is validated once, when it is built from
JSON.  An edit therefore never patches a :class:`~core.sequence.Step` in place: the edited steps are
written in their JSON form and the WHOLE stage goes through the very same validator as "Import
Sequence" (:func:`parse_steps`), so an edited sequence is exactly as valid as an imported one, and
"Save Current Sequence" followed by "Import Sequence" gives it back unchanged.

What an edit may change is what a tester types into a box: the request bytes, the response the
request must get, the security level, the address / size overrides, the delay ...  A tester may also
add, remove, duplicate and re-order the steps of a stage; a delay between two steps is a ``delay``
step.  Whole boxes of the flow can be added (right-click in the flow), duplicated and removed too; the
boxes that were there keep their code, title, order and conditions.

No Qt dependency.
"""
from __future__ import annotations

import dataclasses
import difflib
import re
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from core.sequence import (
    MAX_STAGES,
    MAX_STEPS,
    FlashSequence,
    SequenceError,
    Stage,
    Step,
    hexs,
    parse_hex,
    sequence_from_dict,
)

EDITED_SUFFIX = " (edited)"
MAX_NAME_CHARS = 100                 # what sequence_from_dict accepts for a name
FUNCTIONAL_MAX_BYTES = 7             # a global message is one classic CAN frame (UDSPanel.send_functional_pdu)


class StepIssue(NamedTuple):
    """One problem found in an edited step."""

    step: int        # index of the step inside the stage; -1 = the stage as a whole
    field: str       # JSON key of the offending field ("pdu", "expect", "level" ...); "" = the whole step
    message: str


# ==========================================================================
# The positive response a request is expected to get
# ==========================================================================

# request SID -> (number of bytes after the SID that the positive response echoes, mask applied to
# the first of them).  ISO 14229-1: a sub-function is echoed without its suppress-positive-response
# bit (0x80); a DID / routine id is echoed as it is.  Every other service echoes nothing that a
# request prefix could rely on (34 -> 74 <format> <length>, 37 -> 77, ...).
_ECHO: Dict[int, Tuple[int, int]] = {
    0x10: (1, 0x7F),    # DiagnosticSessionControl   50 <sub>
    0x11: (1, 0x7F),    # ECUReset                   51 <sub>
    0x19: (1, 0x7F),    # ReadDTCInformation         59 <sub>
    0x27: (1, 0x7F),    # SecurityAccess             67 <sub>
    0x28: (1, 0x7F),    # CommunicationControl       68 <sub>
    0x3E: (1, 0x7F),    # TesterPresent              7E <sub>
    0x85: (1, 0x7F),    # ControlDTCSetting          C5 <sub>
    0x31: (3, 0x7F),    # RoutineControl             71 <sub> <rid hi> <rid lo>
    0x22: (2, 0xFF),    # ReadDataByIdentifier       62 <did hi> <did lo>
    0x2E: (2, 0xFF),    # WriteDataByIdentifier      6E <did hi> <did lo>
    0x2F: (2, 0xFF),    # InputOutputControl         6F <did hi> <did lo>
    0x36: (1, 0xFF),    # TransferData               76 <block counter>
}


def _literal_bytes(pdu: str) -> bytes:
    """The bytes written out in front of the first ``{placeholder}`` of a request template."""
    head = str(pdu).split("{", 1)[0]
    try:
        return parse_hex(head)
    except ValueError:
        return b""


def derive_expect(pdu: str) -> str:
    """Hex prefix a positive response to ``pdu`` starts with ('50 03' for '10 03'), '' if unknown.

    Placeholders are fine: only the literal bytes in front of the first one are used, so
    '2E F1 5A {fingerprint}' gives '6E F1 5A'.
    """
    data = _literal_bytes(pdu)
    if not data:
        return ""
    sid = data[0]
    echo, mask = _ECHO.get(sid, (0, 0xFF))
    out = bytearray([(sid + 0x40) & 0xFF])
    for k, byte in enumerate(data[1:1 + echo]):
        out.append(byte & mask if k == 0 else byte)
    return hexs(bytes(out))


def has_auto_expect(step: Step) -> bool:
    """True if the step's ``expect`` is just what :func:`derive_expect` gives for its request.

    Such an ``expect`` is meant to follow the request: when the request is edited it is edited with
    it (otherwise 10 02 -> 10 03 would fail with "unexpected positive response 50 03 (expected 50 02)").
    """
    if step.type != "request" or not step.expect:
        return False
    try:
        return parse_hex(step.expect) == parse_hex(derive_expect(step.pdu))
    except ValueError:
        return False


def normalize_pdu(text: str) -> str:
    """'1003' / '0x10 0x03' -> '10 03'.  Text that holds {placeholders} (or is not hex) is only trimmed."""
    text = str(text).strip()
    if "{" in text:
        return text
    try:
        return hexs(parse_hex(text))
    except ValueError:
        return text


# ==========================================================================
# New steps (Add step / Add delay in the Edit dialog)
# ==========================================================================

DEFAULT_DELAY_MS = 100

# What a freshly added step of each type holds: something valid and harmless that the tester then edits
# (a request is a TesterPresent, a global message a TesterPresent without response).
_NEW_STEP: Dict[str, Dict[str, Any]] = {
    "request": {"type": "request", "pdu": "3E 00", "expect": "7E 00"},
    "functional": {"type": "functional", "pdu": "3E 80"},
    "security_access": {"type": "security_access"},
    "request_download": {"type": "request_download", "image": "app"},
    "transfer_data": {"type": "transfer_data", "image": "app"},
    "tester_present": {"type": "tester_present", "action": "start"},
    "delay": {"type": "delay", "ms": DEFAULT_DELAY_MS},
}


def new_step(kind: str) -> Step:
    """A valid new step of type ``kind`` (one of :data:`core.sequence.STEP_TYPES`) with default values."""
    if kind not in _NEW_STEP:
        raise ValueError(f"unknown step type {kind!r}")
    steps, issues = parse_steps([dict(_NEW_STEP[kind])])
    if steps is None:                                          # cannot happen: the defaults are valid
        raise ValueError(f"default {kind} step is invalid: {issues[0].message}")
    return steps[0]


# ==========================================================================
# Validation (the import validator, applied to one stage)
# ==========================================================================

_ISSUE = re.compile(r"^stages\[0\](?:\.steps\[(\d+)\](?:\.([A-Za-z_]+))?)?(?:\.([A-Za-z_]+))?:\s*(.*)$", re.S)


def _issue(message: str) -> StepIssue:
    m = _ISSUE.match(message)
    if m is None:
        return StepIssue(-1, "", message)
    step, step_field, stage_field, text = m.groups()
    if step is None:
        return StepIssue(-1, stage_field or "", text)
    return StepIssue(int(step), step_field or "", text)


def _extra_issues(steps: Sequence[Step]) -> List[StepIssue]:
    """Rules of the engine / transport that the JSON validator does not know."""
    out: List[StepIssue] = []
    for k, step in enumerate(steps):
        if step.type == "functional":
            n = len(_literal_bytes(step.pdu))
            if n > FUNCTIONAL_MAX_BYTES:
                out.append(StepIssue(k, "pdu", f"a global (functional) message must fit one CAN frame: "
                                               f"at most {FUNCTIONAL_MAX_BYTES} bytes (got {n})"))
    return out


def parse_steps(raw_steps: Sequence[Dict[str, Any]]) -> Tuple[Optional[Tuple[Step, ...]], List[StepIssue]]:
    """Validate the JSON form of the steps of ONE stage; ``(steps, [])`` or ``(None, issues)``.

    ``raw_steps`` are dicts as written by :meth:`Step.to_dict`.  The messages are those of "Import
    Sequence", with the ``stages[0].steps[k].`` prefix split off into :class:`StepIssue` fields.
    """
    data = {"stages": [{"code": "X", "title": "x", "steps": [dict(raw) for raw in raw_steps]}]}
    try:
        sequence = sequence_from_dict(data)
    except SequenceError as exc:
        return None, [_issue(message) for message in exc.messages]
    steps = sequence.stages[0].steps
    extra = _extra_issues(steps)
    return (None, extra) if extra else (steps, [])


# ==========================================================================
# Applying an edit
# ==========================================================================

def retarget_detail(stage: Stage, steps: Sequence[Step]) -> str:
    """The stage's idle text, following the edited requests.

    The Pre-Programming stages carry a ready-made text ('Diagnostic Session Control: 10 83 (global
    {fid}, no response)'); it would go on showing the old bytes after the request was edited.
    """
    detail = stage.detail
    if not detail:
        return detail
    if len(stage.steps) != len(steps) or any(a.type != b.type for a, b in zip(stage.steps, steps)):
        return detail           # steps were added / removed / re-ordered: no step-to-step correspondence
    for old, new in zip(stage.steps, steps):
        if old.pdu and new.pdu and old.pdu != new.pdu:
            detail = detail.replace(normalize_pdu(old.pdu), normalize_pdu(new.pdu))
    return detail


def _named(name: str) -> str:
    if name.endswith(EDITED_SUFFIX):
        return name
    return name[:MAX_NAME_CHARS - len(EDITED_SUFFIX)] + EDITED_SUFFIX


def _finish(sequence: FlashSequence, stages: Sequence[Stage], base: Optional[FlashSequence]) -> FlashSequence:
    """``sequence`` with ``stages``, named '<name> (edited)'; ``sequence`` / ``base`` itself when nothing differs.

    If ``base`` (the sequence as it was imported / built in) is given and the edit brings the stages back to
    it, ``base`` itself is returned, so reverting every edit gives back the original object (and with it the
    built-in flow's special treatment).
    """
    stages = tuple(stages)
    if stages == sequence.stages:
        return sequence                                   # nothing changed: the name must not turn into "(edited)"
    result = dataclasses.replace(sequence, stages=stages, name=_named(sequence.name))
    if base is not None and result.stages == base.stages and result.cleanup == base.cleanup:
        return base
    return result


def _check_index(sequence: FlashSequence, index: int, upper: int) -> None:
    if not 0 <= index <= upper:
        raise IndexError(f"stage index {index} out of range (0..{upper})")


def replace_stage_steps(sequence: FlashSequence, index: int, steps: Sequence[Step],
                        base: Optional[FlashSequence] = None, *, title: Optional[str] = None,
                        detail: Optional[str] = None) -> FlashSequence:
    """``sequence`` with the steps of stage ``index`` replaced (the other stages are untouched).

    ``title`` / ``detail`` replace the box's title / description too (only a box the tester added has them
    edited); without ``detail`` a ready-made text follows the edited requests (:func:`retarget_detail`).
    """
    _check_index(sequence, index, len(sequence.stages) - 1)
    stage = sequence.stages[index]
    steps = tuple(steps)
    changes: Dict[str, Any] = {"steps": steps,
                               "detail": retarget_detail(stage, steps) if detail is None else detail}
    if title is not None:
        changes["title"] = title
    issues = check_identity(stage.code, stage.title if title is None else title, changes["detail"])
    if issues:
        raise ValueError(f"{issues[0].field}: {issues[0].message}")
    return _finish(sequence, sequence.stages[:index] + (dataclasses.replace(stage, **changes),)
                   + sequence.stages[index + 1:], base)


# ==========================================================================
# Adding, duplicating and removing whole boxes of the flow (right-click in the flow)
# ==========================================================================

MAX_CODE_CHARS = 8                   # what sequence_from_dict accepts for a stage code / title / description
MAX_TITLE_CHARS = 60
MAX_DETAIL_CHARS = 300
NEW_CODE_STEM = "S"


class IdentityIssue(NamedTuple):
    """One problem with the code / title / description of a box."""

    field: str       # "code", "title" or "detail"
    message: str


def check_identity(code: str, title: str, detail: str = "", taken: Sequence[str] = ()) -> List[IdentityIssue]:
    """The rules ``sequence_from_dict`` applies to the code, title and description of a stage.

    ``taken`` are the codes of the other boxes: a code must be unique in a sequence.
    """
    out: List[IdentityIssue] = []
    if not 1 <= len(code) <= MAX_CODE_CHARS:
        out.append(IdentityIssue("code", f"must be 1 to {MAX_CODE_CHARS} characters"))
    elif code in taken:
        out.append(IdentityIssue("code", f"{code!r} is already used by another box of the flow"))
    if not 1 <= len(title) <= MAX_TITLE_CHARS:
        out.append(IdentityIssue("title", f"must be 1 to {MAX_TITLE_CHARS} characters"))
    if len(detail) > MAX_DETAIL_CHARS:
        out.append(IdentityIssue("detail", f"at most {MAX_DETAIL_CHARS} characters"))
    return out


def suggest_stage_code(sequence: FlashSequence, stem: str = NEW_CODE_STEM) -> str:
    """The first of S1, S2, ... that no box of ``sequence`` uses (the badge of a box that was added)."""
    taken = set(sequence.codes)
    n = 1
    while f"{stem}{n}" in taken:
        n += 1
    return f"{stem}{n}"


DELAY_TITLE = "Delay"
MAX_DELAY_MS = 600000                # what a delay step accepts (ten minutes)


def new_delay_stage(sequence: FlashSequence, ms: int) -> Stage:
    """A box that only waits ``ms`` milliseconds before the next box (code S1, S2 ..., title 'Delay').

    Raises ``ValueError`` for a wait the import validator refuses (negative, above ten minutes ...).
    """
    steps, issues = parse_steps([{"type": "delay", "ms": ms}])
    if steps is None:
        raise ValueError(issues[0].message)
    return Stage(suggest_stage_code(sequence), DELAY_TITLE, steps)


def _copy_code(sequence: FlashSequence, code: str) -> str:
    taken = set(sequence.codes)
    n = 2
    while True:
        suffix = f".{n}"
        candidate = code[:MAX_CODE_CHARS - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        n += 1


def insert_stage(sequence: FlashSequence, index: int, stage: Stage,
                 base: Optional[FlashSequence] = None) -> FlashSequence:
    """``sequence`` with ``stage`` inserted as box number ``index`` (0 = first, ``len(stages)`` = last).

    Raises ``ValueError`` (the message names the problem) for a code / title the import validator would
    refuse, a code another box has, or a sequence that would grow beyond what Import Sequence accepts.
    """
    _check_index(sequence, index, len(sequence.stages))
    issues = check_identity(stage.code, stage.title, stage.detail, sequence.codes)
    if issues:
        raise ValueError(f"{issues[0].field}: {issues[0].message}")
    if len(sequence.stages) >= MAX_STAGES:
        raise ValueError(f"at most {MAX_STAGES} boxes are supported")
    if len(sequence.all_steps()) + len(stage.steps) > MAX_STEPS:
        raise ValueError(f"at most {MAX_STEPS} steps are supported")
    return _finish(sequence, sequence.stages[:index] + (stage,) + sequence.stages[index:], base)


def duplicate_stage(sequence: FlashSequence, index: int,
                    base: Optional[FlashSequence] = None) -> FlashSequence:
    """``sequence`` with a copy of box ``index`` right after it (code 'P1.2', title '... (copy)')."""
    _check_index(sequence, index, len(sequence.stages) - 1)
    stage = sequence.stages[index]
    suffix = " (copy)"
    copy = dataclasses.replace(stage, code=_copy_code(sequence, stage.code),
                               title=stage.title[:MAX_TITLE_CHARS - len(suffix)] + suffix)
    return insert_stage(sequence, index + 1, copy, base)


def remove_stage(sequence: FlashSequence, index: int, base: Optional[FlashSequence] = None) -> FlashSequence:
    """``sequence`` without box ``index``.  The last box cannot go: a flow needs at least one."""
    _check_index(sequence, index, len(sequence.stages) - 1)
    if len(sequence.stages) == 1:
        raise ValueError("the flow needs at least one box")
    return _finish(sequence, sequence.stages[:index] + sequence.stages[index + 1:], base)


def edited_stage_codes(base: FlashSequence, current: FlashSequence) -> List[str]:
    """Codes of the boxes of ``current`` that are not in ``base`` as they are: changed ones and added ones."""
    original = {stage.code: stage for stage in base.stages}
    return [cur.code for cur in current.stages if original.get(cur.code) != cur]


def added_stage_codes(base: FlashSequence, current: FlashSequence) -> List[str]:
    """Codes of the boxes of ``current`` that ``base`` does not have (the tester added them)."""
    known = set(base.codes)
    return [code for code in current.codes if code not in known]


def removed_stage_codes(base: FlashSequence, current: FlashSequence) -> List[str]:
    """Codes of the boxes of ``base`` that ``current`` no longer has."""
    left = set(current.codes)
    return [code for code in base.codes if code not in left]


def _brief(step: Step) -> str:
    """'request 10 03', 'delay 500 ms' ... : enough to recognise a step in the log."""
    if step.type == "delay":
        return f"delay {step.ms} ms"
    key = step.pdu or step.image or step.action
    return f"{step.type} {key}".strip()


def _value_changes(number: int, a: Step, b: Step) -> List[str]:
    if a.type != b.type:
        return [f"step {number}: {_brief(a)} -> {_brief(b)}"]
    diffs = [f"{f.name} {getattr(a, f.name)!r} -> {getattr(b, f.name)!r}"
             for f in dataclasses.fields(Step) if getattr(a, f.name) != getattr(b, f.name)]
    return [f"step {number} ({a.type}): " + "; ".join(diffs)] if diffs else []


def describe_stage_edit(old: Stage, new: Stage) -> List[str]:
    """One line per change: a changed value or an added / removed step, e.g.
    "step 1 (request): pdu '10 02' -> '10 03'; expect '50 02' -> '50 03'"  /  "step 2 added: delay 500 ms"."""
    out: List[str] = []
    if len(old.steps) == len(new.steps):
        for k, (a, b) in enumerate(zip(old.steps, new.steps), start=1):
            out.extend(_value_changes(k, a, b))
        return out
    matcher = difflib.SequenceMatcher(None, old.steps, new.steps, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        for k in range(i1, i2):
            out.append(f"step {k + 1} removed: {_brief(old.steps[k])}")
        for k in range(j1, j2):
            out.append(f"step {k + 1} added: {_brief(new.steps[k])}")
    return out
