"""Dialog that edits the values of one stage of the programming flow.

Opened by double-clicking a box of the flow on the Software Download page (or "Edit" in its right-click menu).  It
shows every step of the stage with the values a tester may change - the request bytes, the response the
request must get, the security level, the address / size overrides of a download request, a delay ...
- and checks them with the same validator as "Import Sequence" (``core.sequence_edit.parse_steps``)
while typing, so OK is only possible for a stage the engine can run.

The steps themselves can be changed too: every step has Move up / Move down, Duplicate, Remove and
"Add after" (any step type, e.g. a **Delay** to wait between two steps); "Add step" appends one at the
end (and is the way to fill a stage that has no steps).  Nothing is applied before OK.

The same dialog also creates a whole new box of the flow (right-click in the flow -> "Add step ...": it then
asks for a code, a name and a text as well) and renames a box the tester added.

The response a request must get follows the request ("follow the request" is ticked) as long as it is
what the request implies: 10 02 -> 50 02 becomes 10 03 -> 50 03 by itself.
"""
from __future__ import annotations

import dataclasses
import re
from functools import partial
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ui import theme
from core.sequence import CONDITION_TEXT, IMAGE_LABELS, IMAGE_NAMES, Stage, Step, parse_hex
from core.sequence_edit import (
    FUNCTIONAL_MAX_BYTES,
    MAX_CODE_CHARS,
    MAX_DETAIL_CHARS,
    MAX_TITLE_CHARS,
    StepIssue,
    check_identity,
    derive_expect,
    has_auto_expect,
    new_step,
    normalize_pdu,
    parse_steps,
)

_TYPE_TEXT = {
    "functional": "Global message (functional address, no response)",
    "request": "Request",
    "security_access": "Security access (seed / key)",
    "request_download": "Request download (0x34)",
    "transfer_data": "Transfer data (0x36)",
    "tester_present": "Tester present",
    "delay": "Delay",
}
# "Add step" menu: a delay first (the usual reason to add a step between two others)
_ADD_ORDER = ("delay", "request", "functional", "security_access", "request_download", "transfer_data",
              "tester_present")
_ADD_TEXT = dict(_TYPE_TEXT, delay="Delay  (wait before the next step)")
_PLACEHOLDER_HELP = "Placeholders: {fingerprint}  {crc32:app}  {size:driver}  {addr:app} ..."
_HINT_QSS = "color:{text_dim}; font-size:8pt;"
_ERROR_QSS = "color:{error}; font-size:8pt;"
_BAD_FIELD_QSS = "QLineEdit { background:{error_bg}; border:1px solid {error}; }"
_HEADING_QSS = "font-weight:600;"
_TODO_QSS = "color:{warn}; font-size:8pt;"
_PANEL_QSS = "QFrame#stepEditor { background:{surface}; border:1px solid {border}; border-radius:12px; }"
_REMOVE_QSS = "QToolButton { color:{error}; }"


def _add_menu(owner: QWidget, on_pick) -> QMenu:
    """The list of step types an "Add" button offers; ``on_pick(kind)`` is called with the chosen type."""
    menu = QMenu(owner)
    for kind in _ADD_ORDER:
        menu.addAction(_ADD_TEXT[kind]).triggered.connect(partial(lambda k, _checked=False: on_pick(k), kind))
    return menu


def _mono() -> QFont:
    return QFont("Courier New", 9)


def _same_hex(a: str, b: str) -> bool:
    try:
        return parse_hex(a) == parse_hex(b)
    except ValueError:
        return False


def _parse_level(text: str) -> Any:
    """'05' / '0x05' / '5' -> 5 (a sub-function is written in hex); anything else stays text for the validator."""
    try:
        return int(text, 16)
    except ValueError:
        return text


class _StepEditor(QFrame):
    """The editable values of ONE step.  ``fields`` maps the JSON key of a value to its widget.

    The heading is a word-wrapped label, not a ``QGroupBox`` title: a group box never gets narrower than its
    title, and the title of a step is its whole (long) label - that pushed the buttons out of the dialog."""

    changed = pyqtSignal()
    remove_requested = pyqtSignal()
    duplicate_requested = pyqtSignal()
    move_requested = pyqtSignal(int)            # -1 = up, +1 = down
    add_requested = pyqtSignal(str)             # type of a new step to insert right after this one

    def __init__(self, index: int, step: Step, *, level_default: int, images: Dict[str, str],
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("stepEditor")
        self.setFrameShape(QFrame.StyledPanel)
        theme.styled(self, _PANEL_QSS)
        self._heading = QLabel()
        self._heading.setWordWrap(True)
        self._heading.setStyleSheet(_HEADING_QSS)
        self.setTitle(self._title_for(index, step))
        self.index = index
        self.step = step                              # the step the editor was opened for
        self.fields: Dict[str, QWidget] = {}
        self._messages: Dict[str, QLabel] = {}
        self._level_default = level_default
        self._images = images
        self._loading = True
        self._form = QFormLayout()
        self._form.setLabelAlignment(Qt.AlignLeft)
        self._build()
        self._loading = False
        self.load(step)

    @staticmethod
    def _title_for(index: int, step: Step) -> str:
        title = f"{index + 1}.  {_TYPE_TEXT.get(step.type, step.type)}"
        if step.label:
            title += f"  -  {step.label}"
        return title

    def title(self) -> str:
        return self._heading.text()

    def setTitle(self, text: str) -> None:
        self._heading.setText(text)
        self._heading.setToolTip(text)

    def set_index(self, index: int) -> None:
        """The step moved: renumber its title."""
        self.index = index
        self.setTitle(self._title_for(index, self.step))

    def set_position(self, first: bool, last: bool) -> None:
        self.up_btn.setEnabled(not first)
        self.down_btn.setEnabled(not last)

    # ---- construction ---------------------------------------------------------------------
    def _tool(self, text: str, tip: str, slot) -> QToolButton:
        button = QToolButton()
        button.setText(text)
        button.setToolTip(tip)
        button.setAutoRaise(True)
        button.setCursor(Qt.PointingHandCursor)
        button.clicked.connect(lambda *_: slot())
        return button

    def _build_toolbar(self) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setSpacing(2)
        self.up_btn = self._tool("▲", "Move this step up", lambda: self.move_requested.emit(-1))
        self.down_btn = self._tool("▼", "Move this step down", lambda: self.move_requested.emit(1))
        self.add_btn = QToolButton()
        self.add_btn.setText("+ Add after")
        self.add_btn.setToolTip("Insert a new step right after this one - e.g. a Delay to wait between two steps")
        self.add_btn.setAutoRaise(True)
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.setPopupMode(QToolButton.InstantPopup)
        self.add_btn.setMenu(_add_menu(self.add_btn, self.add_requested.emit))
        self.dup_btn = self._tool("Duplicate", "Insert a copy of this step right after it",
                                  self.duplicate_requested.emit)
        self.remove_btn = self._tool("✕ Remove", "Delete this step", self.remove_requested.emit)
        theme.styled(self.remove_btn, _REMOVE_QSS)
        for button in (self.up_btn, self.down_btn):
            bar.addWidget(button)
        bar.addStretch(1)
        for button in (self.add_btn, self.dup_btn, self.remove_btn):
            bar.addWidget(button)
        return bar

    def _caption(self, text: str, style: str = _HINT_QSS) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        theme.styled(label, style)
        return label

    def _row(self, key: str, caption: str, widget: QWidget, hint: str = "") -> None:
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(1)
        lay.addWidget(widget)
        if hint:
            lay.addWidget(self._caption(hint))
        msg = self._caption("", _ERROR_QSS)
        msg.hide()
        lay.addWidget(msg)
        self._form.addRow(caption, box)
        self.fields[key] = widget
        self._messages[key] = msg

    def _line(self, key: str, caption: str, hint: str = "", placeholder: str = "", mono: bool = True) -> QLineEdit:
        edit = QLineEdit()
        if mono:
            edit.setFont(_mono())
        edit.setPlaceholderText(placeholder)
        edit.textChanged.connect(self._on_edited)
        self._row(key, caption, edit, hint)
        return edit

    def _build(self) -> None:
        step = self.step
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 6, 8, 6)
        outer.setSpacing(3)
        outer.addWidget(self._heading)
        outer.addLayout(self._build_toolbar())
        notes: List[str] = []
        if step.requires:
            notes.append("Runs only when: " + "; ".join(
                (CONDITION_TEXT[c[1:]][1] if c.startswith("!") else CONDITION_TEXT[c][0]) for c in step.requires))
        if step.informative:
            notes.append("A negative response is only logged (informative).")
        if step.check:
            notes.append("A failure here means the image is not verified: the cleanup will not reset the ECU into it.")
        for note in notes:
            outer.addWidget(self._caption(note))
        outer.addLayout(self._form)
        self._general = self._caption("", _ERROR_QSS)
        self._general.hide()
        outer.addWidget(self._general)

        kind = step.type
        if kind == "functional":
            self._line("pdu", "Message (hex):",
                       f"Sent on the functional id, no answer is awaited. At most {FUNCTIONAL_MAX_BYTES} bytes "
                       "(one CAN frame).")
        elif kind == "request":
            self._line("pdu", "Request (hex):", "Hex bytes, e.g. 31 01 FF 03.  " + _PLACEHOLDER_HELP)
            if step.expect_nrc:
                self._line("expect_nrc", "Expected NRC(s):",
                           "Negative test: the ECU must refuse with one of these codes (hex, comma separated).",
                           "24, 33")
            else:
                row = QWidget()
                h = QHBoxLayout(row)
                h.setContentsMargins(0, 0, 0, 0)
                expect = QLineEdit()
                expect.setFont(_mono())
                expect.setPlaceholderText("not checked")
                expect.textChanged.connect(self._on_edited)
                auto = QCheckBox("follow the request")
                auto.setToolTip("Derive the response from the request (10 03 -> 50 03, 22 F1 90 -> 62 F1 90 ...)")
                auto.toggled.connect(self._on_edited)
                h.addWidget(expect, 1)
                h.addWidget(auto)
                self._row("expect", "Positive response starts with:", row,
                          "Hex bytes the answer must begin with.  Empty = the content is not checked.")
                self.fields["expect"] = expect
                self.fields["expect_auto"] = auto
            routine = QCheckBox("Routine status byte of the answer must be 00")
            routine.setToolTip("The answer of a routine request reads 71, sub-function, routine id, status byte: "
                               "the last one must be 00.")
            routine.toggled.connect(self._on_edited)
            self._row("routine_status", "", routine)
            self._messages["routine_status"].setWordWrap(True)
        elif kind == "security_access":
            self._line("level", "Request-seed level (hex):",
                       f"Odd sub-function; the key is sent with level + 1. Empty = the page option ({self._level_default:02X}).",
                       f"{self._level_default:02X}")
        elif kind == "request_download":
            combo = self._image_combo("image", "Image:")
            combo.currentIndexChanged.connect(self._on_edited)
            self._line("address", "Address override:",
                       "Empty = the start address of the HEX file. Fill it only to test the ECU's range check.")
            self._line("size", "Size override:", "Empty = the size of the HEX file (decimal or 0x...).")
        elif kind == "transfer_data":
            combo = self._image_combo("image", "Image:")
            combo.currentIndexChanged.connect(self._on_edited)
        elif kind == "tester_present":
            combo = QComboBox()
            combo.addItem("start - send 3E 80 periodically", "start")
            combo.addItem("stop", "stop")
            combo.currentIndexChanged.connect(self._on_edited)
            self._row("action", "Action:", combo)
        elif kind == "delay":
            spin = QSpinBox()
            spin.setRange(0, 600000)
            spin.setSuffix(" ms")
            spin.valueChanged.connect(self._on_edited)
            self._row("ms", "Wait:", spin)

    def _image_combo(self, key: str, caption: str) -> QComboBox:
        combo = QComboBox()
        for name in IMAGE_NAMES:
            combo.addItem(IMAGE_LABELS[name], name)
        self._row(key, caption, combo)
        return combo

    def _placeholder(self, key: str) -> str:
        """Greyed text of an empty address / size field: what the HEX file of the chosen image gives."""
        info = self._images.get(self.fields["image"].currentData())
        return f"from the HEX file: {info[0 if key == 'address' else 1]}" if info else "from the HEX file"

    # ---- values -----------------------------------------------------------------------------
    def load(self, step: Step) -> None:
        """Fill the widgets from ``step`` (also used by "Restore original")."""
        self._loading = True
        try:
            f = self.fields
            if "pdu" in f:
                f["pdu"].setText(step.pdu)
            if step.type == "request":
                if "expect_nrc" in f:
                    f["expect_nrc"].setText(", ".join(f"{n:02X}" for n in step.expect_nrc))
                else:
                    f["expect"].setText(step.expect)
                    f["expect_auto"].setChecked(has_auto_expect(step))
                f["routine_status"].setChecked(step.routine_status)
            elif step.type == "security_access":
                f["level"].setText("" if step.level is None else f"{step.level:02X}")
            elif step.type == "request_download":
                f["image"].setCurrentIndex(max(0, f["image"].findData(step.image)))
                f["address"].setText("" if step.address is None else f"0x{step.address:08X}")
                f["size"].setText("" if step.size is None else str(step.size))
            elif step.type == "transfer_data":
                f["image"].setCurrentIndex(max(0, f["image"].findData(step.image)))
            elif step.type == "tester_present":
                f["action"].setCurrentIndex(max(0, f["action"].findData(step.action)))
            elif step.type == "delay":
                f["ms"].setValue(step.ms)
        finally:
            self._loading = False
        self._sync()
        self.changed.emit()

    def raw(self) -> Dict[str, Any]:
        """The step in its JSON form (what ``Step.to_dict`` writes) with the widgets' values applied."""
        d = self.step.to_dict()
        f = self.fields
        kind = self.step.type

        def put(key: str, value: Any) -> None:
            if value in (None, "", []):
                d.pop(key, None)
            else:
                d[key] = value

        if "pdu" in f:
            text = f["pdu"].text()
            d["pdu"] = self.step.pdu if text == self.step.pdu else normalize_pdu(text)   # untouched = unchanged
        if kind == "request":
            if "expect_nrc" in f:
                put("expect_nrc", [t for t in re.split(r"[,\s]+", f["expect_nrc"].text().strip()) if t])
            elif f["expect_auto"].isChecked():
                derived = derive_expect(d["pdu"])
                put("expect", self.step.expect if _same_hex(self.step.expect, derived) else derived)
            else:
                put("expect", f["expect"].text().strip())
            put("routine_status", True if f["routine_status"].isChecked() else None)
        elif kind == "security_access":
            text = f["level"].text().strip()
            level = _parse_level(text) if text else None
            if level == self._level_default and self.step.level is None:
                level = None                          # keep following the page option
            put("level", level)
        elif kind == "request_download":
            d["image"] = f["image"].currentData()
            put("address", f["address"].text().strip())
            put("size", f["size"].text().strip())
        elif kind == "transfer_data":
            d["image"] = f["image"].currentData()
        elif kind == "tester_present":
            d["action"] = f["action"].currentData()
        elif kind == "delay":
            d["ms"] = f["ms"].value()
        return d

    # ---- feedback ---------------------------------------------------------------------------
    def _on_edited(self, *_args) -> None:
        if self._loading:
            return
        self._sync()
        self.changed.emit()

    def _sync(self) -> None:
        """Keep the dependent widgets consistent: derived response, routine checkbox, greyed override texts."""
        f = self.fields
        if self.step.type == "request_download":
            for key in ("address", "size"):
                f[key].setPlaceholderText(self._placeholder(key))
            return
        if self.step.type != "request":
            return
        pdu = normalize_pdu(f["pdu"].text())
        if "expect_auto" in f:
            auto = f["expect_auto"].isChecked()
            f["expect"].setReadOnly(auto)
            if auto:
                f["expect"].setText(derive_expect(pdu))
        routine = f["routine_status"]
        routine.parentWidget().setVisible(routine.isChecked() or pdu.upper().startswith("31"))

    def show_issues(self, issues: List[StepIssue]) -> None:
        for label in self._messages.values():
            label.hide()
            label.setText("")
        for widget in self.fields.values():
            if isinstance(widget, QLineEdit):
                theme.styled(widget, "")
        general: List[str] = []
        for issue in issues:
            label = self._messages.get(issue.field)
            if label is None:
                general.append(f"{issue.field}: {issue.message}" if issue.field else issue.message)
                continue
            label.setText(issue.message)
            label.show()
            widget = self.fields.get(issue.field)
            if isinstance(widget, QLineEdit):
                theme.styled(widget, _BAD_FIELD_QSS)
        self._general.setText("\n".join(general))
        self._general.setVisible(bool(general))


class StageEditDialog(QDialog):
    """Edit the steps of one stage.  ``result_steps()`` is valid after ``exec_()`` accepted.

    Besides the values of every step the tester can add, remove, duplicate and move steps; a delay
    between two steps is a ``delay`` step.  The fields are validated as one stage after every change.

    Two more modes work on the box itself (the "step" of the flow diagram):

    * ``taken_codes`` given: **a new box is being added** to the flow.  The dialog also asks for its code
      (badge), its name and an optional text, starts without messages and only accepts a box that has a
      name, a code no other box uses and at least one message.  ``where`` tells where it will appear.
      ``result_stage()`` is the new :class:`Stage`.
    * ``edit_title``: a box the tester added earlier - its name and text can be changed, its code is shown.
    """

    def __init__(self, stage: Stage, original: Optional[Stage] = None, *, level_default: int = 5,
                 images: Optional[Dict[str, Tuple[str, str]]] = None,
                 taken_codes: Optional[Sequence[str]] = None, edit_title: bool = False, where: str = "",
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._adding = taken_codes is not None
        self._identity = self._adding or edit_title      # the code / name / text fields are shown
        self._taken: Tuple[str, ...] = tuple(taken_codes or ())
        self.setWindowTitle("Add step to the flow" if self._adding else f"Edit steps - [{stage.code}] {stage.title}")
        self.setMinimumWidth(580)
        self.stage = stage
        self._original = original                      # what "Restore original" brings back
        self._level_default = level_default
        self._images: Dict[str, Tuple[str, str]] = images or {}
        self._steps: Optional[Tuple[Step, ...]] = stage.steps
        self._issues: List[StepIssue] = []
        self._blocked = False                          # OK is not possible (a field or the box is not complete)

        root = QVBoxLayout(self)
        if self._adding:
            head = QLabel(f"<b>Add a step to the flow</b>  ({where})")
            sub = QLabel("Name it, then add what it sends with <i>+ Add step</i> "
                         "(a request, a global message, a <i>Delay</i> ...).  It is shown in the flow, "
                         "saved with the sequence and run in this order.")
        else:
            head = QLabel(f"<b>[{stage.code}]  {stage.title}</b>")
            sub = QLabel("Change the values this stage sends, or add, remove, "
                         "duplicate and move its steps (add a <i>Delay</i> to wait between two steps).  "
                         "The order of the stages and their conditions stay as they are.")
        head.setWordWrap(True)
        sub.setWordWrap(True)
        theme.styled(sub, "color:{text_dim};")
        root.addWidget(head)
        root.addWidget(sub)

        if self._identity:
            form = QFormLayout()
            self.code_edit = QLineEdit(stage.code)
            self.code_edit.setMaxLength(MAX_CODE_CHARS)
            self.code_edit.setReadOnly(not self._adding)
            self.code_edit.setToolTip("The badge of the box in the flow (at most 8 characters, one per box)")
            self.code_edit.setFixedWidth(110)
            self.title_edit = QLineEdit(stage.title)
            self.title_edit.setMaxLength(MAX_TITLE_CHARS)
            self.title_edit.setPlaceholderText("e.g. Read software version")
            self.detail_edit = QLineEdit(stage.detail)
            self.detail_edit.setMaxLength(MAX_DETAIL_CHARS)
            self.detail_edit.setPlaceholderText("optional - empty: the box shows what it sends")
            form.addRow("Code:", self.code_edit)
            form.addRow("Name:", self.title_edit)
            form.addRow("Text under the name:", self.detail_edit)
            root.addLayout(form)
            self._identity_msg = QLabel("")
            self._identity_msg.setWordWrap(True)
            theme.styled(self._identity_msg, _TODO_QSS)
            root.addWidget(self._identity_msg)
            for edit in (self.code_edit, self.title_edit, self.detail_edit):
                edit.textChanged.connect(self._revalidate)

        self.editors: List[_StepEditor] = []
        body = QWidget()
        self._lay = QVBoxLayout(body)
        self._lay.setContentsMargins(0, 0, 4, 0)
        self._empty = QLabel('This step sends nothing yet.  Use "+ Add step" below to add a request, a delay ...'
                             if self._adding else 'This stage has no steps.  Use "Add step" to create one.')
        theme.styled(self._empty, _HINT_QSS)
        self._lay.addWidget(self._empty)               # the editors are inserted in front of it
        self._lay.addStretch(1)
        for step in stage.steps:
            self._insert_editor(len(self.editors), step)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setWidget(body)
        root.addWidget(self._scroll, 1)

        footer = QHBoxLayout()
        self.add_button = QPushButton("+ Add step")
        self.add_button.setToolTip("Add a step at the end of this stage (use a step's own \"+ Add after\" "
                                   "to insert one in the middle)")
        self.add_button.setAutoDefault(False)
        self.add_button.setMenu(_add_menu(self.add_button, self._append))
        footer.addWidget(self.add_button)
        footer.addStretch(1)
        root.addLayout(footer)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.restore_button = QPushButton("Restore original")
        self.restore_button.setToolTip("Put the steps this stage had before it was edited back, "
                                       "with their original values.")
        self.restore_button.clicked.connect(self._restore)
        self.buttons.addButton(self.restore_button, QDialogButtonBox.ResetRole)
        self.restore_button.setVisible(self._original is not None)      # nothing to restore for a box that was added
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)

        self.resize(620, min(680, 200 + (90 if self._identity else 0) + 150 * max(1, len(stage.steps))))
        self._structure_changed()
        if self._adding:
            self.title_edit.setFocus()

    @property
    def ok_button(self) -> QPushButton:
        return self.buttons.button(QDialogButtonBox.Ok)

    def issues(self) -> List[StepIssue]:
        return list(self._issues)

    def result_steps(self) -> Tuple[Step, ...]:
        """The validated steps (the stage's own steps while the fields hold something invalid)."""
        return self._steps if self._steps is not None else self.stage.steps

    def result_stage(self) -> Stage:
        """The stage with the edited steps - and, for an added / own box, the code, name and text typed."""
        changes: Dict[str, Any] = {"steps": self.result_steps()}
        if self._identity:
            changes.update(code=self.code_edit.text().strip(), title=self.title_edit.text().strip(),
                           detail=self.detail_edit.text().strip())
        return dataclasses.replace(self.stage, **changes)

    def _identity_messages(self) -> List[str]:
        """What is still missing in the code / name / text (and the box having no message at all)."""
        if not self._identity:
            return []
        code, title, detail = (edit.text().strip() for edit in (self.code_edit, self.title_edit, self.detail_edit))
        names = {"code": "Code", "title": "Name", "detail": "Text"}
        out = [("Give the step a name." if issue.field == "title" and not title
                else f"{names[issue.field]}: {issue.message}.")
               for issue in check_identity(code, title, detail, self._taken)]
        if self._adding and not self.editors:
            out.append("Add at least one thing to send (+ Add step).")
        return out

    # ---- changing the list of steps ------------------------------------------------------------
    def _insert_editor(self, pos: int, step: Step) -> _StepEditor:
        editor = _StepEditor(pos, step, level_default=self._level_default, images=self._images)
        editor.changed.connect(self._revalidate)
        editor.remove_requested.connect(partial(self._on_remove, editor))
        editor.duplicate_requested.connect(partial(self._on_duplicate, editor))
        editor.move_requested.connect(partial(self._on_move, editor))
        editor.add_requested.connect(partial(self._on_add_after, editor))
        self.editors.insert(pos, editor)
        self._lay.insertWidget(pos, editor)
        return editor

    def _drop_editor(self, editor: _StepEditor) -> None:
        self.editors.remove(editor)
        self._lay.removeWidget(editor)
        editor.hide()
        editor.setParent(None)
        editor.deleteLater()

    def _structure_changed(self) -> None:
        """Renumber the boxes, enable the move buttons that make sense and validate the new list."""
        last = len(self.editors) - 1
        for k, editor in enumerate(self.editors):
            editor.set_index(k)
            editor.set_position(k == 0, k == last)
        self._empty.setVisible(not self.editors)
        self._revalidate()

    def _show(self, editor: _StepEditor) -> None:
        QTimer.singleShot(0, lambda: self._scroll.ensureWidgetVisible(editor))

    def _append(self, kind: str) -> None:
        editor = self._insert_editor(len(self.editors), new_step(kind))
        self._structure_changed()
        self._show(editor)

    def _on_add_after(self, editor: _StepEditor, kind: str) -> None:
        added = self._insert_editor(self.editors.index(editor) + 1, new_step(kind))
        self._structure_changed()
        self._show(added)

    def _on_duplicate(self, editor: _StepEditor) -> None:
        steps, _issues = parse_steps([editor.raw()])             # the values as they are typed right now ...
        step = steps[0] if steps else editor.step                # ... or the step itself while they are invalid
        copy = self._insert_editor(self.editors.index(editor) + 1, step)
        self._structure_changed()
        self._show(copy)

    def _on_remove(self, editor: _StepEditor) -> None:
        self._drop_editor(editor)
        self._structure_changed()

    def _on_move(self, editor: _StepEditor, delta: int) -> None:
        old = self.editors.index(editor)
        new = old + delta
        if not 0 <= new < len(self.editors):
            return
        self.editors.insert(new, self.editors.pop(old))
        self._lay.removeWidget(editor)
        self._lay.insertWidget(new, editor)
        self._structure_changed()
        self._show(editor)

    def _restore(self) -> None:
        if self._original is None:
            return
        for editor in list(self.editors):
            self._drop_editor(editor)
        for step in self._original.steps:
            self._insert_editor(len(self.editors), step)
        self._structure_changed()

    def _revalidate(self) -> None:
        steps, issues = parse_steps([editor.raw() for editor in self.editors])
        self._steps, self._issues = steps, issues
        for editor in self.editors:
            editor.show_issues([i for i in issues if i.step == editor.index])
        stage_level = [i for i in issues if i.step < 0 or i.step >= len(self.editors)]
        if stage_level and self.editors:
            self.editors[0].show_issues([i._replace(step=0) for i in stage_level] +
                                        [i for i in issues if i.step == 0])
        missing = self._identity_messages()
        if self._identity:
            self._identity_msg.setText("\n".join(missing))
            self._identity_msg.setVisible(bool(missing))
        self._blocked = bool(issues) or bool(missing)
        self.ok_button.setEnabled(not self._blocked)

    def accept(self) -> None:
        self._revalidate()
        if self._blocked:
            return
        super().accept()
