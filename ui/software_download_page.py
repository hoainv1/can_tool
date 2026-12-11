"""Software download page - "Automotive H-OTA ECU Programming Flow".

The page follows the UI of ``sw_download_doc/H-OTA_Programming_Flow.md``: an *Overall Progress*
bar on top of a vertical flow of 16 stage boxes joined by arrows

    Extended Diagnostic Session -> DTC Setting Off -> Disable Fail Safe Reaction
    -> Disable Message Transmission                     (Pre-Programming, CS-11825 Fig. 3)
    -> Preconditions -> Programming Session -> ECU Identification -> Security Access
    -> Write Fingerprint -> Pre-Download Validation -> Erase Memory
    -> Request Download -> Transfer Data -> Transfer Exit
    -> Verify Programming -> ECU Reset                  (Major-Programming, Fig. 4 A..M, no H)

and the protocol behind every stage is the known-good flow of
``swdownload_flow.md`` (CS-11825 Figures 3 and 4; see ``core.flash_engine``).
Each box lights up while its stage runs (blue), turns green when it passed, red
when it failed and shows a dashed outline when it is skipped.

Layout::

    +- Programming Flow ------------+  +- Software Images ----------------------+
    | Automotive H-OTA ...          |  | Flash driver  [path] [Browse] [Clear]  |
    | [Execute] [Stop]   status     |  | Application   [path] [Browse] [Clear]  |
    | Overall Progress  ###---- 68% |  +- Options -------------------------------+
    | [ Extended Diag. Sess. P1 ]   |  | fingerprint, checkboxes, timing         |
    |           v                   |  +- Download Log --------------------------+
    | [ DTC Setting Off      P2 ]   |  | raw CAN frames only (trace format)      |
    | ...                           |  | [Clear Log] [Save Log]                  |
    +-------------------------------+  +----------------------------------------+

The flow is a *sequence* (``core.sequence``): the built-in H-OTA flow by default.
"Save Current Sequence..." writes it - with the page options and timing - as JSON,
and "Import Sequence..." loads a predefined JSON sequence (a tester's own stages and
steps) which then replaces the flow diagram and is what Execute runs.  Double-click a box to edit its
values; right-click the flow to add, duplicate or remove a step (box) of it.

The page drives :class:`core.flash_engine.FlashEngine` through the UDS panel
transport (``bind_uds_panel``), so CAN has to be connected and started first.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from functools import partial
from typing import Any, Dict, List, Optional, Sequence

from PyQt5.QtCore import QEvent, QPoint, QSettings, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from core.channels import message_bus
from core.flash_engine import (
    DEFAULT_FINGERPRINT,
    EXPECTED_APP_ADDRESS,
    FUNC_TX_ID,
    PHYS_RX_ID,
    PHYS_TX_ID,
    STAGE_CODES,
    DEFAULT_SEQUENCE,
    FlashEngine,
    FlashImage,
    FlashSequence,
    FlashSettings,
    SequenceError,
    Step,
    describe_stages,
    driver_placement_warning,
    hexs,
    load_sequence,
    save_sequence,
    settings_to_options,
)
from core.intel_hex import HexFormatError, load_intel_hex
from core.sequence import Stage
from core import sequence_edit as seq_edit
from core.sequence_edit import (
    added_stage_codes,
    describe_stage_edit,
    edited_stage_codes,
    removed_stage_codes,
    replace_stage_steps,
    suggest_stage_code,
)
from ui import theme
from ui.step_editor import StageEditDialog

_SETTINGS_ORG = "CAN_Tool"
_SETTINGS_APP = "CAN_Tool"
_HEX_FILTER = "Intel HEX (*.hex *.HEX *.ihex);;All files (*.*)"
_SEQ_FILTER = "Sequence JSON (*.json);;All files (*.*)"
# page options that have no widget: they travel with an imported sequence (core.sequence.OPTION_SPECS)
_HIDDEN_OPTIONS = ("security_level", "p2_ms", "functional_gap_ms")
_LOG = logging.getLogger("swdl")     # decoded / annotated events (NRC text, stages, ...) - NOT the Download Log
_LOG_MAX_BLOCKS = 20000          # lines kept in the on-screen log (Save Log keeps everything)
_LOG_FLUSH_MS = 120

_STATE_TEXT = {
    "pending": "Pending",
    "running": "Running...",
    "done": "Done",
    "failed": "Failed",
    "skipped": "Skipped",
}
_STATE_ICON = {"pending": "○", "running": "▶", "done": "✔", "failed": "✖",
               "skipped": "↷"}
# colour tokens of ui.theme (never hex): the state text, the left accent strip of a box, the connector arrow
_STATE_COLOR = {"pending": "text_faint", "running": "info", "done": "ok",
                "failed": "error", "skipped": "text_faint"}
_STRIP_COLOR = {"pending": "border_strong", "running": "accent", "done": "ok",
                "failed": "error", "skipped": "text_faint"}
_CARD_QSS = {
    "pending": "QFrame#stageCard { background:{surface}; border:1px solid {border}; border-radius:14px; }",
    "running": "QFrame#stageCard { background:{accent_soft}; border:2px solid {accent}; border-radius:14px; }",
    "done": "QFrame#stageCard { background:{surface}; border:1px solid {ok_border}; border-radius:14px; }",
    "failed": "QFrame#stageCard { background:{error_bg}; border:2px solid {error}; border-radius:14px; }",
    "skipped": "QFrame#stageCard { background:{card}; border:1px dashed {border_strong}; border-radius:14px; }",
}
_STRIP_QSS = "background:{%s}; border:none; border-radius:2px;"
_STATUS_QSS = "color:{%s}; font-weight:bold; background:transparent;"
_DETAIL_QSS = "color:{text_dim}; font-size:8pt; background:transparent;"
_DETAIL_ERROR_QSS = "color:{error}; font-size:8pt; background:transparent;"
_CARD_BAR_QSS = (
    "QProgressBar { border:none; background:{border_strong}; border-radius:2px; min-height:5px; max-height:5px; }"
    "QProgressBar::chunk { background:{accent}; border-radius:2px; }"
)
# the badge is a rounded-square tile; its colour cycles by the index of the box.  The text is the dark frame
# colour ('outer'): readable on the light AND the darker tiles, in both themes.
_TILE_TOKENS = ("tile_blue", "tile_orange", "tile_yellow", "tile_purple")
_BADGE_QSS = ("background:{%s}; color:{outer}; border:none; border-radius:9px; font-weight:bold;"
              " padding:0 6px;")
# a box that differs from the sequence it came from (edited or added): amber ("warn") badge
_BADGE_EDITED_QSS = ("background:{warn_bg}; color:{warn}; border:2px solid {warn}; border-radius:9px;"
                     " font-weight:bold; padding:0 4px;")
_ARROW_QSS = "color:{%s}; font-size:10pt; background:transparent;"
_NOTE_QSS = "color:{text_dim}; font-size:8pt;"
_INFO_QSS = "color:{%s}; font-size:8pt;"
_BAD_FIELD_QSS = "QLineEdit { background:{error_bg}; border:1px solid {error}; }"
_EDIT_HINT = ("Double-click to edit this stage: change values, add / remove / duplicate steps, add a delay.\n"
              "Right-click: add a step or a delay to the flow, duplicate or remove this step.")
_BAR_QSS = ("QProgressBar { text-align:center; font-weight:bold; min-height:20px; max-height:20px; }"
            "QProgressBar::chunk { background:{%s}; border-radius:8px; }")
_BAR_COLOR = {"idle": "accent", "running": "accent", "ok": "ok", "failed": "error"}


# ============================================================================
# Flow diagram widgets
# ============================================================================

class _StageCard(QFrame):
    """One box of the flow diagram.  Double-click it to edit its values, right-click it for the flow menu."""

    edit_requested = pyqtSignal()
    context_requested = pyqtSignal(QPoint)       # right click: screen position of the click

    def __init__(self, code: str, title: str, parent: Optional[QWidget] = None, *, index: int = 0) -> None:
        super().__init__(parent)
        self.setObjectName("stageCard")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._state = "pending"
        self._has_fraction = False
        self._tile = _TILE_TOKENS[index % len(_TILE_TOKENS)]     # colour of the badge tile
        self._edited = False
        self._editable = True

        outer = QHBoxLayout(self)
        outer.setContentsMargins(12, 10, 14, 10)
        outer.setSpacing(10)

        self._strip = QFrame()                   # coloured left accent: the state of the box at a glance
        self._strip.setObjectName("stageStrip")
        self._strip.setFixedWidth(4)
        outer.addWidget(self._strip)

        self._badge = QLabel(code)
        self._badge.setMinimumSize(36, 30)       # wide enough for 'P1'..'P4'; grows for longer codes
        self._badge.setMaximumHeight(30)
        self._badge.setAlignment(Qt.AlignCenter)
        if code not in STAGE_CODES:              # a stage of an imported sequence
            self._badge.setToolTip(f"Sequence stage {code}")
        elif code.startswith("P"):
            self._badge.setToolTip(f"CS-11825 Figure 3 (Pre-Programming Sequence), step {code[1:]} of 4")
        else:
            self._badge.setToolTip(f"CS-11825 Figure 4 (Major-Programming Sequence), step {code}")
        theme.styled(self._badge, _BADGE_QSS % self._tile)
        self._badge_tip = self._badge.toolTip()
        outer.addWidget(self._badge, 0, Qt.AlignTop)

        middle = QVBoxLayout()
        middle.setSpacing(2)
        self._title = QLabel(title)
        self._title.setAlignment(Qt.AlignCenter)
        tf = QFont()
        tf.setBold(True)
        tf.setPointSize(10)
        self._title.setFont(tf)
        middle.addWidget(self._title)

        self._detail = QLabel("")
        self._detail.setAlignment(Qt.AlignCenter)
        self._detail.setWordWrap(True)
        self._detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        theme.styled(self._detail, _DETAIL_QSS)
        middle.addWidget(self._detail)

        self._bar = QProgressBar()
        self._bar.setRange(0, 1000)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(5)
        theme.styled(self._bar, _CARD_BAR_QSS)
        self._bar.hide()
        middle.addWidget(self._bar)
        outer.addLayout(middle, 1)

        self._status = QLabel("")
        self._status.setMinimumWidth(78)
        self._status.setAlignment(Qt.AlignRight | Qt.AlignTop)
        side = QVBoxLayout()
        side.setSpacing(3)
        side.addWidget(self._status, 0, Qt.AlignTop)
        side.addStretch(1)
        outer.addLayout(side)

        self.setToolTip(_EDIT_HINT)
        for child in (self._badge, self._title, self._detail, self._status):
            child.installEventFilter(self)       # the selectable detail label would swallow a double click

        self.set_state("pending")

    @property
    def state(self) -> str:
        return self._state

    def title(self) -> str:
        return self._title.text()

    def detail(self) -> str:
        return self._detail.text()

    def set_state(self, state: str) -> None:
        self._state = state
        theme.styled(self, _CARD_QSS[state])
        theme.styled(self._strip, _STRIP_QSS % _STRIP_COLOR[state])
        self._status.setText(f"{_STATE_ICON[state]} {_STATE_TEXT[state]}")
        theme.styled(self._status, _STATUS_QSS % _STATE_COLOR[state])
        if state != "running":
            self._bar.setVisible(False)
        else:
            self._bar.setVisible(self._has_fraction)
        if state == "pending":
            self._has_fraction = False
            self._bar.setValue(0)

    def set_title(self, text: str) -> None:
        self._title.setText(text)

    def set_detail(self, text: str, error: bool = False) -> None:
        self._detail.setText(text)
        theme.styled(self._detail, _DETAIL_ERROR_QSS if error else _DETAIL_QSS)

    def set_fraction(self, fraction: float) -> None:
        self._has_fraction = True
        self._bar.setValue(int(max(0.0, min(1.0, fraction)) * 1000))
        if self._state == "running":
            self._bar.setVisible(True)

    # ---- editing -----------------------------------------------------------------------
    @property
    def edited(self) -> bool:
        return self._edited

    @property
    def editable(self) -> bool:
        return self._editable

    def set_editable(self, editable: bool) -> None:
        """Editing is switched off while a download runs."""
        self._editable = editable
        self.setToolTip(_EDIT_HINT if editable else "")

    def set_edited(self, edited: bool, added: bool = False) -> None:
        """Mark the box (amber badge) when it differs from the sequence it came from (``added``: it is new)."""
        self._edited = edited
        theme.styled(self._badge, _BADGE_EDITED_QSS if edited else _BADGE_QSS % self._tile)
        note = ("\nAdded: this step is not part of the original sequence." if added else
                "\nEdited: its values are not the original ones.")
        self._badge.setToolTip(self._badge_tip + note if edited else self._badge_tip)

    def eventFilter(self, obj, event) -> bool:                       # noqa: N802 (Qt API)
        if event.type() == QEvent.MouseButtonDblClick and self._editable and event.button() == Qt.LeftButton:
            self.edit_requested.emit()
            return True
        if event.type() == QEvent.ContextMenu:                       # the selectable text has its own menu
            self.context_requested.emit(event.globalPos())
            return True
        return super().eventFilter(obj, event)

    def contextMenuEvent(self, event) -> None:                       # noqa: N802 (Qt API)
        self.context_requested.emit(event.globalPos())
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:                  # noqa: N802 (Qt API)
        if self._editable and event.button() == Qt.LeftButton:
            self.edit_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _ArrowLabel(QLabel):
    """The connector between two boxes."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__("▼", parent)
        self.setAlignment(Qt.AlignCenter)
        self.setFixedHeight(18)
        self.set_active(False)

    def set_active(self, active: bool) -> None:
        theme.styled(self, _ARROW_QSS % ("ok" if active else "text_faint"))


class _FlowView(QScrollArea):
    """Vertical flow of stage boxes with arrows in between (scrolls to the active stage)."""

    stage_edit_requested = pyqtSignal(int)      # index of the box that was double-clicked
    # right click: (index of the box under the pointer or -1, position a new box would get, screen position)
    context_requested = pyqtSignal(int, int, QPoint)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._editable = True
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        self._lay = QVBoxLayout(body)
        self._lay.setContentsMargins(6, 4, 6, 4)
        self._lay.setSpacing(0)
        self.cards: List[_StageCard] = []
        self.arrows: List[_ArrowLabel] = []
        self.set_stages(DEFAULT_SEQUENCE.stages)
        self.setWidget(body)

    def set_stages(self, stages) -> None:
        """(Re)build the boxes for the stages of a sequence (objects with ``code`` and ``title``)."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.cards = []
        self.arrows = []
        self._codes = [stage.code for stage in stages]
        count = len(stages)
        for i, stage in enumerate(stages):
            card = _StageCard(stage.code, stage.title, index=i)
            card.edit_requested.connect(partial(self.stage_edit_requested.emit, i))
            card.context_requested.connect(partial(self._on_card_menu, i))
            card.set_editable(self._editable)
            self._lay.addWidget(card)
            self.cards.append(card)
            if i < count - 1:
                arrow = _ArrowLabel()
                self._lay.addWidget(arrow)
                self.arrows.append(arrow)
        self._lay.addStretch(1)

    def set_card_state(self, index: int, state: str) -> None:
        self.cards[index].set_state(state)
        if index < len(self.arrows):
            self.arrows[index].set_active(state in ("done", "skipped"))
        if state == "running":
            self.ensureWidgetVisible(self.cards[index], 0, 48)

    def reset_arrows(self) -> None:
        for arrow in self.arrows:
            arrow.set_active(False)

    def set_editable(self, editable: bool) -> None:
        """Allow / forbid editing the boxes (forbidden while a download runs)."""
        self._editable = editable
        for card in self.cards:
            card.set_editable(editable)

    def mark_edited(self, codes, added=()) -> None:
        """Amber badge for the boxes whose stage code is in ``codes`` (``added`` ones are new boxes)."""
        edited, new = set(codes), set(added)
        for card, stage_code in zip(self.cards, self._codes):
            card.set_edited(stage_code in edited, stage_code in new)

    def rebuild(self, stages, focus: Optional[int] = None) -> None:
        """Show ``stages`` after boxes were added / removed: the scroll position stays, ``focus`` is brought into view."""
        bar = self.verticalScrollBar()
        value = bar.value()
        self.set_stages(stages)

        def settle() -> None:
            bar.setValue(value)
            if focus is not None and 0 <= focus < len(self.cards):
                self.ensureWidgetVisible(self.cards[focus], 0, 48)

        QTimer.singleShot(0, settle)

    # ---- right click -------------------------------------------------------------------------
    def _on_card_menu(self, index: int, pos: QPoint) -> None:
        self.context_requested.emit(index, index, pos)

    def contextMenuEvent(self, event) -> None:                       # noqa: N802 (Qt API)
        """A right click between / below the boxes: a new box would go where the pointer is."""
        y = self.widget().mapFrom(self.viewport(), event.pos()).y()
        gap = sum(1 for card in self.cards if card.geometry().center().y() < y)
        self.context_requested.emit(-1, gap, event.globalPos())
        event.accept()


class _ImageRow:
    """Widgets of one HEX slot (flash driver / application)."""

    def __init__(self, key: str, label: str, tooltip: str) -> None:
        self.key = key
        self.label = QLabel(label)
        self.label.setToolTip(tooltip)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setPlaceholderText("not selected")
        self.path.setFont(QFont("Courier New", 9))
        self.browse = QPushButton("Browse...")
        self.clear = QPushButton("Clear")
        self.info = QLabel("")
        self.info.setWordWrap(True)
        theme.styled(self.info, _INFO_QSS % "text_dim")


# ============================================================================
# Page
# ============================================================================

class SoftwareDownloadPage(QWidget):
    """ECU software download page (H-OTA programming flow)."""

    # ok, message - emitted when a download run has finished (success, failure or stop)
    download_finished = pyqtSignal(bool, str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._panel = None
        self._engine: Optional[FlashEngine] = None
        self._sequence: FlashSequence = DEFAULT_SEQUENCE
        self._sequence_path = ""                        # file the current sequence was imported from
        self._base_sequence: FlashSequence = DEFAULT_SEQUENCE   # as built in / imported, before any edit
        self._extra_options: Dict[str, Any] = {}        # imported options that have no widget
        self._images: Dict[str, Optional[FlashImage]] = {"driver": None, "app": None}
        self._image_notes: Dict[str, List[str]] = {"driver": [], "app": []}   # real HEX warnings only
        self._image_fill: Dict[str, int] = {"driver": 0, "app": 0}   # 0xFF gap fill (md 5.2) - not a warning
        self._rows: Dict[str, _ImageRow] = {}
        self._log_lines: List[str] = []
        self._log_buf: List[str] = []
        self._exec_start: Optional[float] = None
        self._xfer_t0: Optional[float] = None
        self._xfer_done0 = 0
        self._frames_connected = False
        self._restoring = True
        # Tests / automation can switch the final message box off.
        self.show_result_dialog = True

        self._log_timer = QTimer(self)
        self._log_timer.setSingleShot(True)
        self._log_timer.timeout.connect(self._flush_log)

        self._build_ui()
        self._seq_lbl.setText(f"Sequence: {DEFAULT_SEQUENCE.name} (built-in)")
        self._seq_lbl.setToolTip(DEFAULT_SEQUENCE.description)
        self._restore_settings()
        self._restoring = False
        self._update_bus_label()
        self._refresh_cards()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def bind_uds_panel(self, panel) -> None:
        """Bind the UDS transport (ui.uds_panel.UDSPanel) used to talk to the ECU."""
        self._panel = panel
        self._update_bus_label()

    def start_download(self, confirm: bool = True) -> bool:
        """Validate the setup and start the programming flow (same as pressing Execute)."""
        if self._engine is not None and self._engine.running:
            return False
        panel = self._panel
        if panel is None:
            self._warn("UDS Not Available", "The UDS panel is not bound to this page.")
            return False
        if not panel.is_ready():
            self._warn("CAN Not Ready",
                       "Connect and start the CAN interface first (toolbar: Connect, then Start).")
            return False
        fp_error = self._fingerprint_error()
        if fp_error:
            self._warn("Fingerprint", fp_error)
            return False
        settings = self._collect_settings()
        problems = settings.problems(self._sequence)
        if problems:
            self._warn("Cannot Start", "\n".join(problems))
            return False
        if self._sequence_has_step("security_access") and not panel.has_seed_key_dll():
            self._warn(
                "Seed-Key DLL Missing",
                "Security Access needs a seed-key DLL.\n\nLoad the DLL that matches the FBL in the "
                "UDS tab (Seed-Key Algorithm group) and try again.\n\n"
                "Note: the md trace was made with SeedKey_Chrysler_SLP1.dll; the repo's "
                "SeedKeyDcsd.dll uses the application constants.")
            return False
        warnings = self._soft_warnings(settings)
        if confirm and not self._confirm_start(settings, warnings):
            return False
        self._begin_run(settings)
        return True

    def stop_download(self) -> None:
        if self._engine is not None and self._engine.running:
            self._engine.stop()

    def is_running(self) -> bool:
        return self._engine is not None and self._engine.running

    def load_image(self, key: str, path: str) -> bool:
        """Load a HEX file into the 'driver' or 'app' slot. Returns False (and warns) on error."""
        if key not in self._rows:
            raise KeyError(key)
        row = self._rows[key]
        name = "Flash driver" if key == "driver" else "Application"
        try:
            hex_image = load_intel_hex(path)
        except (HexFormatError, OSError) as exc:
            self._warn("HEX Import Failed", f"{path}\n\n{exc}")
            return False
        if hex_image.is_empty:
            self._warn("HEX Import Failed", f"{path}\n\nThe file contains no data records.")
            return False
        try:
            image = FlashImage.from_hex(name, hex_image, path)
        except HexFormatError as exc:
            self._warn("HEX Import Failed", f"{path}\n\n{exc}")
            return False
        self._images[key] = image
        self._image_notes[key] = list(getattr(hex_image, "warnings", ()) or ())
        self._image_fill[key] = self._gap_fill(hex_image)
        row.path.setText(path)
        self._update_image_info(key)
        self._save_setting(f"swdl/{key}_hex", path)
        self._refresh_cards()
        return True

    def clear_image(self, key: str) -> None:
        self._images[key] = None
        self._image_notes[key] = []
        self._image_fill[key] = 0
        row = self._rows[key]
        row.path.clear()
        self._update_image_info(key)
        self._save_setting(f"swdl/{key}_hex", "")
        self._refresh_cards()

    def image(self, key: str) -> Optional[FlashImage]:
        return self._images.get(key)

    def stage_state(self, index: int) -> str:
        return self._flow.cards[index].state

    @property
    def sequence(self) -> FlashSequence:
        """The sequence Execute runs (the built-in flow unless one was imported)."""
        return self._sequence

    def import_sequence(self, path: str) -> bool:
        """Load a sequence JSON (stages, steps and - if present - options); False and a message on error."""
        if self.is_running():
            self._warn("Import Sequence", "Stop the running download first.")
            return False
        try:
            sequence = load_sequence(path)
        except SequenceError as exc:
            shown = exc.messages[:15]
            more = len(exc.messages) - len(shown)
            text = "\n".join(f"  - {m}" for m in shown) + (f"\n  ... and {more} more" if more > 0 else "")
            self._warn("Import Sequence Failed", f"{path}\n\nThe sequence was not loaded:\n{text}")
            return False
        self._apply_sequence(sequence, path)
        return True

    def save_sequence(self, path: str) -> bool:
        """Write the current sequence plus the current page options as JSON; False and a message on error."""
        try:
            save_sequence(path, self._sequence, settings_to_options(self._collect_settings()))
        except OSError as exc:
            QMessageBox.critical(self, "Save Sequence Failed", f"Cannot save the sequence: {exc}")
            return False
        self._log(f"SEQUENCE SAVED: '{self._sequence.name}' ({len(self._sequence.stages)} stages) -> {path}")
        return True

    def use_default_sequence(self) -> None:
        """Go back to the built-in H-OTA flow (the imported options stay, hidden ones are reset)."""
        if self.is_running():
            return
        self._extra_options = {}
        self._set_sequence(DEFAULT_SEQUENCE, "")
        self._log("SEQUENCE: built-in default flow")

    def overall_percent(self) -> float:
        return self._overall.value() / 10.0

    def log_text(self) -> str:
        return "\n".join(self._log_lines)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        root.addWidget(splitter)
        splitter.addWidget(self._build_flow_panel())
        splitter.addWidget(self._build_right_panel())
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([470, 760])

    def _build_flow_panel(self) -> QWidget:
        box = QGroupBox("Programming Flow")
        box.setMinimumWidth(430)
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 10, 8, 8)
        lay.setSpacing(6)

        title = QLabel("ECU Programming Flow")
        tf = QFont()
        tf.setBold(True)
        tf.setPointSize(11)
        title.setFont(tf)
        title.setAlignment(Qt.AlignCenter)
        lay.addWidget(title)

        self._bus_label = QLabel("")
        self._bus_label.setAlignment(Qt.AlignCenter)
        self._bus_label.setWordWrap(True)
        theme.styled(self._bus_label, _NOTE_QSS)
        lay.addWidget(self._bus_label)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._exec_btn = QPushButton("▶  Execute")
        self._exec_btn.setToolTip("Run the programming flow (CAN must be connected and started)")
        self._exec_btn.clicked.connect(self._on_execute)
        row.addWidget(self._exec_btn)
        self._stop_btn = QPushButton("■  Stop")
        self._stop_btn.setToolTip(
            "Abort the flow. The network is restored (functional messages) and the ECU is reset "
            "when it is in the FBL. Press again to interrupt the cleanup.")
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        row.addWidget(self._stop_btn)
        row.addStretch(1)
        lay.addLayout(row)

        seq_row = QHBoxLayout()
        seq_row.setSpacing(8)
        self._seq_import_btn = QPushButton("Import Sequence...")
        self._seq_import_btn.setToolTip(
            "Load a predefined sequence from a JSON file. It replaces the flow below and is what "
            "Execute runs; the options and timing stored in the file are applied too.")
        self._seq_import_btn.clicked.connect(self._on_import_sequence)
        seq_row.addWidget(self._seq_import_btn)
        self._seq_save_btn = QPushButton("Save Current Sequence...")
        self._seq_save_btn.setToolTip(
            "Save the flow shown below - with the current options and timing - as a JSON file that can "
            "be edited and imported again.")
        self._seq_save_btn.clicked.connect(self._on_save_sequence)
        seq_row.addWidget(self._seq_save_btn)
        self._seq_default_btn = QPushButton("Default")
        self._seq_default_btn.setToolTip("Go back to the built-in H-OTA programming flow.")
        self._seq_default_btn.clicked.connect(self.use_default_sequence)
        seq_row.addWidget(self._seq_default_btn)
        seq_row.addStretch(1)
        lay.addLayout(seq_row)

        self._seq_lbl = QLabel("")
        self._seq_lbl.setWordWrap(True)
        theme.styled(self._seq_lbl, _NOTE_QSS)
        lay.addWidget(self._seq_lbl)

        self._status_lbl = QLabel("")
        self._status_lbl.setWordWrap(True)
        lay.addWidget(self._status_lbl)
        self._set_status("Idle", "text_dim")

        head = QLabel("Overall Progress")
        hf = QFont()
        hf.setBold(True)
        head.setFont(hf)
        lay.addWidget(head)

        self._overall = QProgressBar()
        self._overall.setRange(0, 1000)
        self._overall.setValue(0)
        self._overall.setFormat("%p%")
        self._set_bar_color("idle")
        lay.addWidget(self._overall)

        self._xfer_lbl = QLabel("")
        self._xfer_lbl.setAlignment(Qt.AlignCenter)
        theme.styled(self._xfer_lbl, _NOTE_QSS)
        lay.addWidget(self._xfer_lbl)

        self._flow = _FlowView()
        self._flow.stage_edit_requested.connect(self._on_edit_stage)
        self._flow.context_requested.connect(self._on_flow_menu)
        lay.addWidget(self._flow, 1)
        return box

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(self._build_images_group())
        lay.addWidget(self._build_options_group())
        lay.addWidget(self._build_log_group(), 1)
        return panel

    def _build_images_group(self) -> QWidget:
        box = QGroupBox("Software Images (Intel HEX)")
        grid = QGridLayout(box)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(2)
        specs = (
            ("driver", "Flash driver",
             "Flash driver downloaded to RAM before the erase (md 4.2). In CS-11825 terms this is the "
             "Software Interlock (SWIL): stage 'Pre-Download Validation'.\n"
             "Address, size and CRC are read from the HEX file itself."),
            ("app", "Application",
             "DCSD_Appl.hex - the image that is erased/programmed (md 4.4): stages 'Request Download' "
             f"to 'Verify Programming'.\nExpected start address 0x{EXPECTED_APP_ADDRESS:08X}."),
        )
        self._image_widgets: List[QWidget] = []
        for r, (key, label, tip) in enumerate(specs):
            row = _ImageRow(key, label + ":", tip)
            self._rows[key] = row
            grid.addWidget(row.label, r * 2, 0)
            grid.addWidget(row.path, r * 2, 1)
            grid.addWidget(row.browse, r * 2, 2)
            grid.addWidget(row.clear, r * 2, 3)
            grid.addWidget(row.info, r * 2 + 1, 1, 1, 3)
            row.browse.clicked.connect(partial(self._on_browse, key))
            row.clear.clicked.connect(partial(self.clear_image, key))
            self._image_widgets.extend([row.browse, row.clear])
        grid.setColumnStretch(1, 1)
        return box

    def _build_options_group(self) -> QWidget:
        box = QGroupBox("Options")
        grid = QGridLayout(box)
        grid.setContentsMargins(8, 8, 8, 8)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(4)
        mono = QFont("Courier New", 9)

        grid.addWidget(QLabel("Fingerprint (hex):"), 0, 0)
        self._fp_edit = QLineEdit(hexs(DEFAULT_FINGERPRINT))
        self._fp_edit.setFont(mono)
        self._fp_edit.setToolTip(
            "Data of 2E F1 5A (stage 'Write Fingerprint'). The md trace used "
            "00 00 8B 1A 06 03 FF FF FF FF; the first byte selects the logical block (CS-11825 E-1).")
        self._fp_edit.textChanged.connect(self._on_fingerprint_edited)
        grid.addWidget(self._fp_edit, 0, 1, 1, 3)

        self._ident_cb = QCheckBox("ECU identification (22 F1 00)")
        self._ident_cb.setChecked(True)
        self._ident_cb.setToolTip("Stage 'ECU Identification' - informative; a negative response does not stop the flow.")
        self._func_cb = QCheckBox("Functional network messages (0x441)")
        self._func_cb.setChecked(True)
        self._func_cb.setToolTip(
            "Prepare the other ECUs (10 83, 85 82, 31 81 FF 05, 28 81 01) and restore them afterwards "
            "(10 83, 28 80 01, 31 82 FF 05, 85 81, 10 81). Tester Present 3E 80 is sent on 0x441 "
            "(or physically when this is off).")
        self._fp_again_cb = QCheckBox("Write fingerprint again before erase")
        self._fp_again_cb.setToolTip(
            "Figure 4 repeats Write Fingerprint per block; the recorded trace writes it once. "
            "Enable this if the FBL rejects the erase.")
        self._reset_cb = QCheckBox("Reset ECU after a failure (11 01)")
        self._reset_cb.setChecked(True)
        self._reset_cb.setToolTip(
            "md 6: after a failure send 11 01. Never done after a failed check routine.")
        grid.addWidget(self._ident_cb, 1, 0, 1, 2)
        grid.addWidget(self._func_cb, 1, 2, 1, 2)
        grid.addWidget(self._fp_again_cb, 2, 0, 1, 2)
        grid.addWidget(self._reset_cb, 2, 2, 1, 2)

        grid.addWidget(QLabel("P2* wait:"), 3, 0)
        self._p2s_spin = QSpinBox()
        self._p2s_spin.setRange(1000, 60000)
        self._p2s_spin.setSingleStep(500)
        self._p2s_spin.setValue(12000)
        self._p2s_spin.setSuffix(" ms")
        self._p2s_spin.setToolTip("Wait after NRC 0x78 (response pending). md: P2* = 12005 ms.")
        grid.addWidget(self._p2s_spin, 3, 1)
        grid.addWidget(QLabel("Tester Present every:"), 3, 2)
        self._tp_spin = QSpinBox()
        self._tp_spin.setRange(500, 10000)
        self._tp_spin.setSingleStep(500)
        self._tp_spin.setValue(4000)
        self._tp_spin.setSuffix(" ms")
        self._tp_spin.setToolTip("md: 3E 80 every ~4 s once the fingerprint is written.")
        grid.addWidget(self._tp_spin, 3, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        self._option_widgets: List[QWidget] = [
            self._fp_edit, self._ident_cb, self._func_cb, self._fp_again_cb, self._reset_cb,
            self._p2s_spin, self._tp_spin,
        ]
        for cb in (self._ident_cb, self._func_cb, self._fp_again_cb, self._reset_cb):
            cb.toggled.connect(self._on_option_changed)
        self._p2s_spin.valueChanged.connect(self._on_option_changed)
        self._tp_spin.valueChanged.connect(self._on_option_changed)
        return box

    def _build_log_group(self) -> QWidget:
        box = QGroupBox("Download Log")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 8, 8, 8)
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._log_view.setMaximumBlockCount(_LOG_MAX_BLOCKS)
        self._log_view.setFont(QFont("Courier New", 9))
        self._log_view.setPlaceholderText("Raw CAN frames of the programming flow appear here (trace format)")
        lay.addWidget(self._log_view, 1)
        row = QHBoxLayout()
        self._clear_log_btn = QPushButton("Clear Log")
        self._clear_log_btn.clicked.connect(self._on_clear_log)
        row.addWidget(self._clear_log_btn)
        self._save_log_btn = QPushButton("Save Log...")
        self._save_log_btn.clicked.connect(self._on_save_log)
        row.addWidget(self._save_log_btn)
        self._frames_cb = QCheckBox("Log CAN frames")
        self._frames_cb.setChecked(True)
        self._frames_cb.setToolTip(
            "Log every transmitted / received CAN frame of the UDS channel (raw trace format). "
            "The Download Log shows raw frames only - no decoded or annotated messages. "
            "The on-screen log keeps the last %d lines, Save Log writes everything." % _LOG_MAX_BLOCKS)
        row.addWidget(self._frames_cb)
        row.addStretch(1)
        lay.addLayout(row)
        return box

    # ------------------------------------------------------------------
    # Settings persistence
    # ------------------------------------------------------------------

    def _qs(self) -> QSettings:
        return QSettings(_SETTINGS_ORG, _SETTINGS_APP)

    def _save_setting(self, key: str, value) -> None:
        if self._restoring:
            return
        self._qs().setValue(key, value)

    def _restore_settings(self) -> None:
        qs = self._qs()
        fp = str(qs.value("swdl/fingerprint", "") or "")
        if fp and self._parse_hex(fp) is not None:
            self._fp_edit.setText(fp)
        for cb, key, default in ((self._ident_cb, "swdl/opt_ident", True),
                                 (self._func_cb, "swdl/opt_functional", True),
                                 (self._fp_again_cb, "swdl/opt_fp_again", False),
                                 (self._reset_cb, "swdl/opt_reset_on_failure", True)):
            cb.setChecked(bool(qs.value(key, default, type=bool)))
        self._p2s_spin.setValue(int(qs.value("swdl/p2star_ms", 12000, type=int)))
        self._tp_spin.setValue(int(qs.value("swdl/tp_ms", 4000, type=int)))
        self._frames_cb.setChecked(bool(qs.value("swdl/log_frames", True, type=bool)))
        self._frames_cb.toggled.connect(lambda v: self._save_setting("swdl/log_frames", v))
        for key in ("driver", "app"):
            path = str(qs.value(f"swdl/{key}_hex", "") or "")
            if path and os.path.isfile(path):
                self._silent_load(key, path)

    @staticmethod
    def _gap_fill(hex_image) -> int:
        """Bytes of 0xFF the tool inserts between the HEX blocks to make ONE segment (md 5.2)."""
        try:
            return int(hex_image.fill_bytes(None))
        except Exception:
            return 0

    def _silent_load(self, key: str, path: str) -> None:
        """Restore a remembered HEX at start-up without any dialog (errors are just ignored)."""
        try:
            hex_image = load_intel_hex(path)
            if hex_image.is_empty:
                return
            name = "Flash driver" if key == "driver" else "Application"
            image = FlashImage.from_hex(name, hex_image, path)
        except (HexFormatError, OSError):
            return
        self._images[key] = image
        self._image_notes[key] = list(getattr(hex_image, "warnings", ()) or ())
        self._image_fill[key] = self._gap_fill(hex_image)
        self._rows[key].path.setText(path)
        self._update_image_info(key)

    # ------------------------------------------------------------------
    # Images / options
    # ------------------------------------------------------------------

    def _on_browse(self, key: str) -> None:
        start_dir = str(self._qs().value("swdl/last_dir", "") or "")
        name = "flash driver" if key == "driver" else "application"
        path, _ = QFileDialog.getOpenFileName(self, f"Select {name} HEX file", start_dir, _HEX_FILTER)
        if not path:
            return
        if self.load_image(key, path):
            self._qs().setValue("swdl/last_dir", os.path.dirname(path))

    def _update_image_info(self, key: str) -> None:
        row = self._rows[key]
        image = self._images.get(key)
        if image is None:
            theme.styled(row.info, _INFO_QSS % "text_dim")
            row.info.setText("")
            return
        blocks = image.block_count(1016)
        text = (f"0x{image.start_address:08X} - 0x{image.end_address - 1:08X}   "
                f"{image.size} B ({image.size / 1024.0:.1f} KiB)   CRC32 {image.crc32:08X}   "
                f"~{blocks} block{'' if blocks == 1 else 's'} of 1016 B")
        fill = self._image_fill.get(key, 0)
        if fill:    # expected: the HEX has holes and the tool pads them with 0xFF (md 5.2); just say so
            text += f"   (incl. {fill} B of 0xFF gap fill)"
        warn = list(self._image_notes.get(key, []))
        if key == "app":
            if image.start_address != EXPECTED_APP_ADDRESS:
                warn.append(f"start address differs from the expected 0x{EXPECTED_APP_ADDRESS:08X}")
        else:       # the flash driver sits wherever its HEX says (see EXPECTED_APP_ADDRESS)
            swapped = driver_placement_warning(image)
            if swapped:
                warn.append(swapped)
        if warn:
            text += "\n⚠ " + "; ".join(warn)
            theme.styled(row.info, _INFO_QSS % "warn")
        else:
            theme.styled(row.info, _INFO_QSS % "ok")
        row.info.setText(text)

    @staticmethod
    def _parse_hex(text: str) -> Optional[bytes]:
        cleaned = "".join(text.replace("0x", " ").replace("0X", " ").split())
        if not cleaned or len(cleaned) % 2 == 1:
            return None
        try:
            return bytes.fromhex(cleaned)
        except ValueError:
            return None

    def _fingerprint_error(self) -> str:
        data = self._parse_hex(self._fp_edit.text())
        if data is None:
            return "The fingerprint must be whole hex bytes, e.g. 00 00 8B 1A 06 03 FF FF FF FF."
        if len(data) > 64:
            return "The fingerprint is unreasonably long (more than 64 bytes)."
        return ""

    def _on_fingerprint_edited(self, _text: str) -> None:
        if self._restoring:
            return
        bad = bool(self._fingerprint_error())
        theme.styled(self._fp_edit, _BAD_FIELD_QSS if bad else "")
        if not bad:
            self._save_setting("swdl/fingerprint", self._fp_edit.text())
        self._refresh_cards()

    def _on_option_changed(self, *_args) -> None:
        if self._restoring:
            return
        # Save only the option the user just changed: the others may hold values that came from an imported
        # sequence, and an import must leave nothing behind (not even through a later, unrelated change).
        sender = self.sender()
        for widget, key, value in ((self._ident_cb, "swdl/opt_ident", lambda: self._ident_cb.isChecked()),
                                   (self._func_cb, "swdl/opt_functional", lambda: self._func_cb.isChecked()),
                                   (self._fp_again_cb, "swdl/opt_fp_again", lambda: self._fp_again_cb.isChecked()),
                                   (self._reset_cb, "swdl/opt_reset_on_failure", lambda: self._reset_cb.isChecked()),
                                   (self._p2s_spin, "swdl/p2star_ms", lambda: self._p2s_spin.value()),
                                   (self._tp_spin, "swdl/tp_ms", lambda: self._tp_spin.value())):
            if widget is sender:
                self._save_setting(key, value())
        self._refresh_cards()

    def _collect_settings(self) -> FlashSettings:
        fp = self._parse_hex(self._fp_edit.text())
        return FlashSettings(
            app=self._images["app"],
            driver=self._images["driver"],
            fingerprint=fp if fp is not None else DEFAULT_FINGERPRINT,
            fingerprint_before_erase=self._fp_again_cb.isChecked(),
            read_identification=self._ident_cb.isChecked(),
            functional=self._func_cb.isChecked(),
            reset_on_failure=self._reset_cb.isChecked(),
            functional_id=FUNC_TX_ID,
            p2star_ms=self._p2s_spin.value(),
            tester_present_ms=self._tp_spin.value(),
            **self._extra_options,
        )

    def _update_bus_label(self) -> None:
        tx, rx = PHYS_TX_ID, PHYS_RX_ID
        if self._panel is not None:
            try:
                tx, rx = int(self._panel.tx_id), int(self._panel.rx_id)
            except Exception:
                pass
        self._bus_label.setText(
            f"physical 0x{tx:03X} → 0x{rx:03X}  ·  functional 0x{FUNC_TX_ID:03X}  ·  "
            f"classic CAN 125 kbit/s  ·  flow per swdownload_flow.md / CS-11825 Fig. 3 + 4")

    # ------------------------------------------------------------------
    # Stage cards
    # ------------------------------------------------------------------

    def _refresh_cards(self) -> None:
        """Show the planned stages for the current images / options (not while running)."""
        if self._engine is not None and self._engine.running:
            return
        for info in describe_stages(self._collect_settings(), self._sequence):
            card = self._flow.cards[info.index]
            card.set_title(info.title)                  # a box the tester added can be renamed
            card.set_detail(info.detail)
            card.set_state("pending" if info.enabled else "skipped")
        self._flow.reset_arrows()
        self._set_bar_color("idle")

    # ------------------------------------------------------------------
    # Sequences (import / save / default)
    # ------------------------------------------------------------------

    def _sequence_has_step(self, step_type: str) -> bool:
        return any(step.type == step_type for step in self._sequence.all_steps())

    def _on_import_sequence(self) -> None:
        start_dir = str(self._qs().value("swdl/seq_dir", "") or "")
        path, _ = QFileDialog.getOpenFileName(self, "Import programming sequence (JSON)", start_dir, _SEQ_FILTER)
        if not path:
            return
        self.import_sequence(path)              # reads the file only: nothing about it is stored

    def _on_save_sequence(self) -> None:
        start_dir = str(self._qs().value("swdl/seq_dir", "") or "")
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in self._sequence.name).strip("_") or "sequence"
        path, _ = QFileDialog.getSaveFileName(self, "Save current sequence (JSON)",
                                              os.path.join(start_dir, safe + ".json"), _SEQ_FILTER)
        if not path:
            return
        if self.save_sequence(path):
            self._qs().setValue("swdl/seq_dir", os.path.dirname(path))
            QMessageBox.information(self, "Sequence Saved", f"Sequence saved to:\n{path}")

    def _apply_sequence(self, sequence: FlashSequence, path: str) -> None:
        """Make an imported sequence current: its options first, then the flow diagram."""
        if sequence.options:
            self._apply_options(sequence.options)
        else:
            self._extra_options = {}
        self._set_sequence(sequence, path)
        self._log(f"SEQUENCE IMPORTED: '{sequence.name}' ({len(sequence.stages)} stages, "
                  f"{len(sequence.all_steps())} steps) from {path}"
                  + (" - options applied" if sequence.options else ""))

    def _set_sequence(self, sequence: FlashSequence, path: str) -> None:
        self._sequence = sequence
        self._base_sequence = sequence              # edits are measured against what was built in / imported
        self._sequence_path = path
        self._flow.set_stages(sequence.stages)
        self._sequence_changed()

    def _sequence_changed(self) -> None:
        """Refresh what shows the sequence (label, boxes, progress) after it was replaced or edited."""
        self._update_sequence_label()
        self._overall.setValue(0)
        self._xfer_lbl.setText("")
        self._set_status("Idle", "text_dim")
        self._refresh_cards()

    def _edited_codes(self) -> List[str]:
        return edited_stage_codes(self._base_sequence, self._sequence)

    def _update_sequence_label(self) -> None:
        seq, base = self._sequence, self._base_sequence
        edited = self._edited_codes()
        removed = removed_stage_codes(base, seq)
        tail = (f", edited: {', '.join(edited)}" if edited else "") + \
               (f", removed: {', '.join(removed)}" if removed else "")
        if base is DEFAULT_SEQUENCE:
            text = f"Sequence: {seq.name} (built-in)" if not edited else f"Sequence: {seq.name} - built-in flow{tail}"
        else:
            text = f"Sequence: {seq.name} - imported from {os.path.basename(self._sequence_path)}{tail}"
        self._seq_lbl.setText(text)
        self._seq_lbl.setToolTip(base.description if base is DEFAULT_SEQUENCE else
                                 (base.description + "\n\n" if base.description else "") + self._sequence_path)
        self._flow.mark_edited(edited, added_stage_codes(base, seq))

    # ------------------------------------------------------------------
    # Editing the values of a stage (double-click a box / "Edit" in its right-click menu)
    # ------------------------------------------------------------------

    def edit_stage(self, index: int, steps: Sequence[Step], *, title: Optional[str] = None,
                   detail: Optional[str] = None) -> bool:
        """Replace the steps of stage ``index`` with edited ones (the result of the Edit dialog).

        The values were checked by the import validator (``core.sequence_edit.parse_steps``), so the
        edited sequence runs, saves and imports like any other.  False and a message while a download is
        running.  Editing every value back gives the original sequence (and its built-in status) again.
        ``title`` / ``detail`` rename a box the tester added (the boxes of the original flow keep theirs).
        """
        if self.is_running():
            self._warn("Edit Step", "Stop the running download first.")
            return False
        old = self._sequence.stages[index]
        try:
            edited = replace_stage_steps(self._sequence, index, steps, base=self._base_sequence,
                                         title=title, detail=detail)
        except ValueError as exc:
            self._warn("Edit Step", str(exc))
            return False
        if edited is self._sequence:
            return True                              # the values are the ones it already had
        self._sequence = edited
        new = edited.stages[index]
        changes = describe_stage_edit(old, new)
        if new.title != old.title:
            changes.insert(0, f"name {old.title!r} -> {new.title!r}")
        self._sequence_changed()
        self._log(f"STEP EDITED [{old.code}] {old.title}: " + (" | ".join(changes) if changes else "restored"))
        return True

    def _on_edit_stage(self, index: int) -> None:
        if self.is_running():
            self._warn("Edit Step", "Stop the running download first.")
            return
        if not 0 <= index < len(self._sequence.stages):
            return
        stage = self._sequence.stages[index]            # may have no steps: the dialog can add some
        original = next((s for s in self._base_sequence.stages if s.code == stage.code), None)
        own = original is None                          # a box the tester added: its name can change too
        dialog = StageEditDialog(stage, original, level_default=self._collect_settings().security_level,
                                 images=self._image_info(), edit_title=own, parent=self)
        if dialog.exec_() == QDialog.Accepted:
            result = dialog.result_stage()
            self.edit_stage(index, result.steps, title=result.title if own else None,
                            detail=result.detail if own else None)

    def _image_info(self) -> Dict[str, tuple]:
        """Address / size of the loaded HEX files: what the edit dialog shows as the default of an override."""
        settings = self._collect_settings()
        return {name: (f"0x{img.start_address:08X}", f"{img.size}")
                for name, img in (("driver", settings.driver), ("app", settings.app)) if img is not None}

    # ------------------------------------------------------------------
    # Adding / duplicating / removing a step of the flow (right-click in the flow)
    # ------------------------------------------------------------------

    def add_stage(self, index: int, stage: Stage) -> bool:
        """Insert ``stage`` as box number ``index`` of the flow (0 = first, ``len(stages)`` = last).

        It is validated like an imported stage, shown in the flow, run in that order, saved with the
        sequence.  False and a message while a download is running or when it is not acceptable.
        """
        return self._change_flow("Add Step", lambda seq, base: seq_edit.insert_stage(seq, index, stage, base), index,
                                 lambda new: f"STEP ADDED [{stage.code}] {stage.title} "
                                             f"({len(stage.steps)} message(s)) at position {index + 1}")

    def add_delay(self, index: int, ms: int) -> bool:
        """Insert a box that only waits ``ms`` milliseconds as box number ``index`` of the flow."""
        try:
            stage = seq_edit.new_delay_stage(self._sequence, ms)
        except ValueError as exc:
            self._warn("Add Delay", str(exc))
            return False
        return self._change_flow("Add Delay", lambda seq, base: seq_edit.insert_stage(seq, index, stage, base),
                                 index, lambda new: f"STEP ADDED [{stage.code}] {stage.title} "
                                                    f"({ms} ms) at position {index + 1}")

    def duplicate_stage(self, index: int) -> bool:
        """Insert a copy of box ``index`` right after it."""
        old = self._sequence.stages[index]
        return self._change_flow("Duplicate Step", lambda seq, base: seq_edit.duplicate_stage(seq, index, base), index + 1,
                                 lambda new: f"STEP DUPLICATED [{old.code}] {old.title} -> "
                                             f"[{new.stages[index + 1].code}]")

    def remove_stage(self, index: int) -> bool:
        """Take box ``index`` out of the flow (the last box cannot be removed)."""
        old = self._sequence.stages[index]
        return self._change_flow("Remove Step", lambda seq, base: seq_edit.remove_stage(seq, index, base), None,
                                 lambda new: f"STEP REMOVED [{old.code}] {old.title}")

    def _change_flow(self, title: str, change, focus: Optional[int], message) -> bool:
        """Apply ``change(sequence, base)`` and show the result: the boxes are rebuilt, the sequence is current."""
        if self.is_running():
            self._warn(title, "Stop the running download first.")
            return False
        try:
            changed = change(self._sequence, self._base_sequence)
        except (ValueError, IndexError) as exc:
            self._warn(title, str(exc))
            return False
        self._sequence = changed
        self._flow.rebuild(changed.stages, focus)
        self._sequence_changed()
        self._log(message(changed))
        return True

    def _where(self, gap: int) -> str:
        stages = self._sequence.stages
        if gap <= 0:
            return f"at the start of the flow, before [{stages[0].code}]"
        if gap >= len(stages):
            return f"at the end of the flow, after [{stages[-1].code}]"
        return f"between [{stages[gap - 1].code}] and [{stages[gap].code}]"

    def _on_add_stage(self, gap: int) -> None:
        """Ask for the new box and insert it as box number ``gap``."""
        if self.is_running():
            self._warn("Add Step", "Stop the running download first.")
            return
        gap = max(0, min(gap, len(self._sequence.stages)))
        blank = Stage(suggest_stage_code(self._sequence), "", ())
        dialog = StageEditDialog(blank, None, level_default=self._collect_settings().security_level,
                                 images=self._image_info(), taken_codes=self._sequence.codes,
                                 where=self._where(gap), parent=self)
        if dialog.exec_() == QDialog.Accepted:
            self.add_stage(gap, dialog.result_stage())

    def _on_add_delay(self, gap: int) -> None:
        """Ask how long to wait and insert a box that only waits, as box number ``gap``."""
        if self.is_running():
            self._warn("Add Delay", "Stop the running download first.")
            return
        gap = max(0, min(gap, len(self._sequence.stages)))
        ms, ok = QInputDialog.getInt(self, "Add Delay", f"Wait (ms) {self._where(gap)}:",
                                     seq_edit.DEFAULT_DELAY_MS, 0, seq_edit.MAX_DELAY_MS, 100)
        if ok:
            self.add_delay(gap, ms)

    def _on_remove_stage(self, index: int) -> None:
        stage = self._sequence.stages[index]
        if len(self._sequence.stages) == 1:
            self._warn("Remove Step", "The flow needs at least one step.")
            return
        answer = QMessageBox.question(self, "Remove Step", f"Remove step [{stage.code}] {stage.title} "
                                      "from the flow?\n\n'Default' brings the built-in flow back.",
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self.remove_stage(index)

    def _flow_menu(self, index: int, gap: int) -> QMenu:
        """The right-click menu: ``index`` = box under the pointer (-1: none), ``gap`` = where a new box would go."""
        menu = QMenu(self)
        idle = not self.is_running()
        stages = self._sequence.stages

        def add(text: str, slot, enabled: bool = True) -> None:
            action = menu.addAction(text)
            action.setEnabled(enabled and idle)
            action.triggered.connect(lambda _checked=False: slot())

        if 0 <= index < len(stages):
            name = f"[{stages[index].code}]"
            add(f"Add step before {name}...", lambda: self._on_add_stage(index))
            add(f"Add step after {name}...", lambda: self._on_add_stage(index + 1))
            add(f"Add delay before {name}...", lambda: self._on_add_delay(index))
            add(f"Add delay after {name}...", lambda: self._on_add_delay(index + 1))
            menu.addSeparator()
            add(f"Edit {name}...", lambda: self._on_edit_stage(index))
            add(f"Duplicate {name}", lambda: self.duplicate_stage(index))
            add(f"Remove {name}", lambda: self._on_remove_stage(index), len(stages) > 1)
        else:
            where = "at the end" if gap >= len(stages) else "here"
            add(f"Add step {where}...", lambda: self._on_add_stage(gap))
            add(f"Add delay {where}...", lambda: self._on_add_delay(gap))
        if not idle:
            menu.addSeparator()
            menu.addAction("Stop the running download to change the flow").setEnabled(False)
        return menu

    def _on_flow_menu(self, index: int, gap: int, pos: QPoint) -> None:
        self._flow_menu(index, gap).exec_(pos)

    def _apply_options(self, opts: Dict[str, Any]) -> None:
        """Put imported options into the option widgets (not persisted) and keep the hidden ones aside."""
        was_restoring = self._restoring
        self._restoring = True                      # applying must not overwrite the saved page settings
        try:
            if "fingerprint" in opts:
                self._fp_edit.setText(hexs(opts["fingerprint"]))
                theme.styled(self._fp_edit, "")
            for key, cb in (("read_identification", self._ident_cb), ("functional", self._func_cb),
                            ("fingerprint_before_erase", self._fp_again_cb),
                            ("reset_on_failure", self._reset_cb)):
                if key in opts:
                    cb.setChecked(bool(opts[key]))
            if "p2star_ms" in opts:
                self._p2s_spin.setValue(int(opts["p2star_ms"]))
            if "tester_present_ms" in opts:
                self._tp_spin.setValue(int(opts["tester_present_ms"]))
        finally:
            self._restoring = was_restoring
        self._extra_options = {k: opts[k] for k in _HIDDEN_OPTIONS if k in opts}

    # ------------------------------------------------------------------
    # Execute / Stop
    # ------------------------------------------------------------------

    def _on_execute(self) -> None:
        self.start_download(confirm=True)

    def _on_stop(self) -> None:
        self.stop_download()

    def _soft_warnings(self, settings: FlashSettings) -> List[str]:
        out: List[str] = []
        panel = self._panel
        try:
            tx, rx = int(panel.tx_id), int(panel.rx_id)
            if (tx, rx) != (PHYS_TX_ID, PHYS_RX_ID):
                out.append(f"UDS IDs are 0x{tx:03X} / 0x{rx:03X}; the DCSD flow uses "
                           f"0x{PHYS_TX_ID:03X} / 0x{PHYS_RX_ID:03X}.")
        except Exception:
            pass
        uses_driver = any("driver" in step.images() for step in self._sequence.all_steps())
        if settings.driver is None:
            if self._base_sequence is DEFAULT_SEQUENCE:       # the built-in flow, edited or not
                out.append("No flash driver selected: the DCSD FBL needs it for the erase "
                           "(the erase will most likely be rejected with NRC 0x22).")
        elif uses_driver:       # its address is whatever its HEX says; only a swapped file is suspicious
            swapped = driver_placement_warning(settings.driver)
            if swapped:
                out.append(f"Flash driver: {swapped}")
        if settings.app is not None and settings.app.start_address != EXPECTED_APP_ADDRESS:
            out.append(f"Application starts at 0x{settings.app.start_address:08X} "
                       f"(expected 0x{EXPECTED_APP_ADDRESS:08X}).")
        if len(settings.fingerprint) != 10:
            out.append(f"Fingerprint has {len(settings.fingerprint)} bytes (the trace used 10).")
        for key in ("driver", "app"):
            for note in self._image_notes.get(key, []):
                if "overwritten" in note or "overlap" in note.lower():
                    out.append(f"{key}: {note}")
        return out

    def _confirm_start(self, settings: FlashSettings, warnings: List[str]) -> bool:
        lines = ["Start programming the ECU?", ""]
        custom = self._sequence is not DEFAULT_SEQUENCE
        edited = self._edited_codes()
        origin = ("edited built-in flow" if self._base_sequence is DEFAULT_SEQUENCE else
                  "imported, edited" if edited else "imported")
        if custom:
            lines.append(f"Sequence     : {self._sequence.name} ({len(self._sequence.stages)} stages, {origin})")
            if edited:
                lines.append(f"Edited stages: {', '.join(edited)}")
            removed = removed_stage_codes(self._base_sequence, self._sequence)
            if removed:
                lines.append(f"Removed stages: {', '.join(removed)}")
        if settings.driver is not None:
            d = settings.driver
            lines.append(f"Flash driver : 0x{d.start_address:08X}, {d.size} B, CRC32 {d.crc32:08X}")
        a = settings.app
        if a is not None:
            lines.append(f"Application  : 0x{a.start_address:08X}, {a.size} B, CRC32 {a.crc32:08X}")
        if custom:
            lines += ["", "The " + ("edited" if edited else "imported") + " sequence is sent to the ECU exactly as written."]
        else:
            lines += ["", "The application area of the ECU will be ERASED and reprogrammed."]
        if warnings:
            lines += ["", "Warnings:"] + [f"  - {w}" for w in warnings]
        answer = QMessageBox.question(self, "Execute Software Download", "\n".join(lines),
                                      QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return answer == QMessageBox.Yes

    def _begin_run(self, settings: FlashSettings) -> None:
        if self._engine is not None:
            self._engine.deleteLater()
        self._reset_run_ui()
        engine = FlashEngine(self._panel, settings, self, sequence=self._sequence)
        engine.stage_changed.connect(self._on_stage_changed)
        engine.stage_detail.connect(self._on_stage_detail)
        engine.stage_progress.connect(self._on_stage_progress)
        engine.overall_progress.connect(self._on_overall_progress)
        engine.transfer_progress.connect(self._on_transfer_progress)
        engine.log_line.connect(self._log)
        engine.finished.connect(self._on_finished)
        self._engine = engine

        self._set_running(True)
        self._exec_start = time.monotonic()
        self._xfer_t0 = None
        self._xfer_done0 = 0
        self._update_bus_label()
        self._log(f"EXEC START  (sequence '{self._sequence.name}', "
                  + (f"application {settings.app.size} B" if settings.app else "no application")
                  + (f", flash driver {settings.driver.size} B" if settings.driver else ", no flash driver")
                  + f", fingerprint {hexs(settings.fingerprint)})")
        if self._frames_cb.isChecked():
            self._connect_frame_logging()
        self._set_status("Running...", "info")
        engine.start()

    def _reset_run_ui(self) -> None:
        for info in describe_stages(self._collect_settings(), self._sequence):
            card = self._flow.cards[info.index]
            card.set_state("pending" if info.enabled else "skipped")
            card.set_detail(info.detail)
        self._flow.reset_arrows()
        self._overall.setValue(0)
        self._set_bar_color("running")
        self._xfer_lbl.setText("")

    def _set_running(self, running: bool) -> None:
        self._exec_btn.setEnabled(not running)
        self._stop_btn.setEnabled(running)
        for btn in (self._seq_import_btn, self._seq_save_btn, self._seq_default_btn):
            btn.setEnabled(not running)
        self._flow.set_editable(not running)            # the boxes cannot be edited while a download runs
        for w in self._image_widgets + self._option_widgets:
            w.setEnabled(not running)

    # ------------------------------------------------------------------
    # Engine events
    # ------------------------------------------------------------------

    def _on_stage_changed(self, index: int, state: str) -> None:
        self._flow.set_card_state(index, state)

    def _on_stage_detail(self, index: int, text: str) -> None:
        state = self._flow.cards[index].state
        self._flow.cards[index].set_detail(text, error=(state == "failed"))

    def _on_stage_progress(self, index: int, fraction: float) -> None:
        self._flow.cards[index].set_fraction(fraction)

    def _on_overall_progress(self, percent: float) -> None:
        self._overall.setValue(int(round(max(0.0, min(100.0, percent)) * 10)))

    def _on_transfer_progress(self, done: int, total: int) -> None:
        now = time.monotonic()
        if self._xfer_t0 is None:
            self._xfer_t0 = now
            self._xfer_done0 = done
        elapsed = now - self._xfer_t0
        text = f"{done / 1024.0:.1f} / {total / 1024.0:.1f} KiB"
        if elapsed >= 1.0 and done > self._xfer_done0:
            rate = (done - self._xfer_done0) / elapsed
            eta = int((total - done) / rate) if rate > 0 else 0
            text += f"   ·   {rate / 1024.0:.1f} KiB/s   ·   ETA {eta // 60:02d}:{eta % 60:02d}"
        self._xfer_lbl.setText(text)

    def _on_finished(self, ok: bool, message: str) -> None:
        elapsed = time.monotonic() - self._exec_start if self._exec_start is not None else 0.0
        self._disconnect_frame_logging()
        self._set_running(False)
        self._exec_start = None
        self._flush_log()
        if ok:
            self._set_bar_color("ok")
            self._overall.setValue(1000)
            self._set_status(f"SUCCESS - completed in {int(elapsed) // 60:02d}:{int(elapsed) % 60:02d}",
                             "ok")
        else:
            self._set_bar_color("failed")
            self._set_status(f"FAILED - {message}", "error")
        self._log(f"EXEC END ({'success' if ok else 'failed'}) after {elapsed:.1f} s")
        self._flush_log()
        self.download_finished.emit(ok, message)
        if self.show_result_dialog:
            if ok:
                QMessageBox.information(self, "Software Download",
                                        "The software download completed successfully.")
            else:
                QMessageBox.critical(self, "Software Download Failed", message)

    # ------------------------------------------------------------------
    # Status / progress bar helpers
    # ------------------------------------------------------------------

    def _set_status(self, text: str, token: str) -> None:
        """Show ``text`` in the status line, coloured with the theme token ``token`` (follows theme changes)."""
        self._status_lbl.setText(text)
        theme.styled(self._status_lbl, "color:{%s}; font-weight:bold;" % token)

    def _set_bar_color(self, kind: str) -> None:
        theme.styled(self._overall, _BAR_QSS % _BAR_COLOR.get(kind, "accent"))

    # ------------------------------------------------------------------
    # CAN frame logging (optional)
    # ------------------------------------------------------------------

    def _connect_frame_logging(self) -> None:
        if self._frames_connected or self._panel is None:
            return
        self._panel.send_frame_requested.connect(self._on_frame_tx)
        self._panel.raw_frame_received.connect(self._on_frame_rx)
        self._frames_connected = True

    def _disconnect_frame_logging(self) -> None:
        if not self._frames_connected or self._panel is None:
            return
        for sig, slot in ((self._panel.send_frame_requested, self._on_frame_tx),
                          (self._panel.raw_frame_received, self._on_frame_rx)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._frames_connected = False

    def _on_frame_tx(self, msg: object) -> None:
        self._log_frame(msg, "Tx")

    def _on_frame_rx(self, msg: object) -> None:
        try:
            rx_id = int(self._panel.rx_id)
        except Exception:
            rx_id = PHYS_RX_ID
        if getattr(msg, "arbitration_id", None) != rx_id:
            return
        self._log_frame(msg, "Rx")

    def _log_frame(self, msg: object, direction: str) -> None:
        if not hasattr(msg, "arbitration_id") or not hasattr(msg, "data"):
            return
        elapsed = time.monotonic() - self._exec_start if self._exec_start is not None else 0.0
        data = bytes(getattr(msg, "data", b""))
        channel_s = str(message_bus(msg))          # CAN1 ... CAN4 -> 1 ... 4
        dlc = getattr(msg, "dlc", len(data))
        data_hex = " ".join(f"{b:02X}" for b in data)
        self._append_log(f"{elapsed:9.6f} {channel_s:>2} {msg.arbitration_id:03X} {direction:>2} d {dlc} {data_hex}")

    # ------------------------------------------------------------------
    # Log
    # ------------------------------------------------------------------

    def _log(self, text: str) -> None:
        """Decoded / annotated events (stage headers, NRC names, block counters, EXEC START/END ...).

        The Download Log shows RAW CAN frames only, so these go to the ``swdl`` Python logger
        (console / log file) instead.  The outcome stays visible on the page: stage boxes,
        the status line and the result dialog.
        """
        _LOG.info(text)

    def _append_log(self, line: str) -> None:
        self._log_lines.append(line)
        self._log_buf.append(line)
        if not self._log_timer.isActive():
            self._log_timer.start(_LOG_FLUSH_MS)

    def _flush_log(self) -> None:
        self._log_timer.stop()
        if not self._log_buf:
            return
        chunk, self._log_buf = self._log_buf, []
        self._log_view.appendPlainText("\n".join(chunk))

    def _on_clear_log(self) -> None:
        self._log_lines = []
        self._log_buf = []
        self._log_view.clear()

    def _on_save_log(self) -> None:
        self._flush_log()
        if not self._log_lines:
            QMessageBox.information(self, "Save Log", "No log entries to save.")
            return
        default = f"software_download_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path, _ = QFileDialog.getSaveFileName(self, "Save Software Download Log", default,
                                              "Text Files (*.txt);;All Files (*.*)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("\n".join(self._log_lines) + "\n")
        except OSError as exc:
            QMessageBox.critical(self, "Save Failed", f"Cannot save log: {exc}")
            return
        QMessageBox.information(self, "Log Saved", f"Log saved to:\n{path}")

    # ------------------------------------------------------------------
    # Dialog helpers (kept in one place so tests can silence them)
    # ------------------------------------------------------------------

    def _warn(self, title: str, text: str) -> None:
        QMessageBox.warning(self, title, text)
