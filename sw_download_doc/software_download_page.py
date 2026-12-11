"""Software download flow editor page.

This page is a UI scaffold for building and editing a UDS software download
sequence. It supports:
  - Importing one or more HEX files
  - Displaying the sequence as an ordered top-to-bottom flow
  - Drag/drop reordering of steps
  - Duplicating and editing steps
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import os
import time
import zlib
from typing import Dict, List, Optional, Tuple

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtGui import QColor
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ui.uds_panel import UDSPanel


_DEFAULT_STEPS: List[Dict[str, str]] = [
    {"code": "A", "title": "Routine control: check prog precondition", "value": "31 01 FF 03"},
    {"code": "B", "title": "Programming session", "value": "10 02"},
    {"code": "C", "title": "Read data by identifier", "value": "22 F1 00"},
    {"code": "D", "title": "Security access", "value": "27 05, 27 06"},
    {"code": "E", "title": "Write data by identifier", "value": "2E F1 5A 00 00 8B 1A 07 01 FF FF FF FF"},
    {"code": "F", "title": "Download software interlock1", "value": "Optional"},
    {"code": "G", "title": "Routine control: erase routine", "value": "31 01 FF 00"},
    {"code": "H", "title": "Download app", "value": "Auto per HEX block: 0x34 -> 0x36 -> 0x37"},
    {"code": "I", "title": "Routine control: check routine", "value": "31 01 FF 01"},
    {"code": "J", "title": "ECU reset (hard reset)", "value": "11 01"},
]

_FUNCTIONAL_TX_ID = 0x441
_FUNCTIONAL_PRE_PDUS: List[bytes] = [
    bytes([0x10, 0x83]),
    bytes([0x85, 0x82]),
    bytes([0x31, 0x81, 0xFF, 0x05]),
    bytes([0x28, 0x81, 0x01]),
    bytes([0x3E, 0x80]),
]
_FUNCTIONAL_POST_PDUS: List[bytes] = [
    bytes([0x10, 0x83]),
    bytes([0x28, 0x80, 0x01]),
    bytes([0x31, 0x82, 0xFF, 0x05]),
    bytes([0x85, 0x81]),
    bytes([0x10, 0x81]),
]
_NO_RESPONSE_GAP_MS = 100


class _StepEditDialog(QDialog):
    """Simple editor for one software download step."""

    def __init__(self, step: Dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit Download Step")
        self.setMinimumWidth(520)

        root = QVBoxLayout(self)
        form = QFormLayout()

        self._code_edit = QLineEdit(step.get("code", ""))
        self._title_edit = QLineEdit(step.get("title", ""))
        self._value_edit = QLineEdit(step.get("value", ""))
        self._note_edit = QTextEdit(step.get("note", ""))
        self._note_edit.setPlaceholderText("Optional note")
        self._note_edit.setFixedHeight(70)

        form.addRow("Step code", self._code_edit)
        form.addRow("Step title", self._title_edit)
        form.addRow("Request value", self._value_edit)
        form.addRow("Note", self._note_edit)
        root.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def step_data(self) -> Dict[str, str]:
        return {
            "code": self._code_edit.text().strip(),
            "title": self._title_edit.text().strip(),
            "value": self._value_edit.text().strip(),
            "note": self._note_edit.toPlainText().strip(),
        }


class SoftwareDownloadPage(QWidget):
    """Software download page with editable sequence flow."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._steps: List[Dict[str, str]] = deepcopy(_DEFAULT_STEPS)
        self._app_hex_path: str = ""
        self._swil_hex_path: str = ""
        self._uds_panel: Optional[UDSPanel] = None

        self._is_executing: bool = False
        self._waiting_response: bool = False
        self._active_item: Optional[Dict[str, object]] = None
        self._queue: List[Dict[str, object]] = []
        self._runtime_log_lines: List[str] = []
        self._exec_start_monotonic: Optional[float] = None
        self._step_status: Dict[int, str] = {}
        self._step_pending_counts: Dict[int, int] = {}
        self._step_failed: Dict[int, bool] = {}
        self._security_seed_by_subfn: Dict[int, bytes] = {}
        self._download_max_block_by_step: Dict[int, int] = {}
        self._last_download_max_block: Optional[int] = None

        self._build_ui()
        self._reload_step_list()

    def bind_uds_panel(self, panel: UDSPanel) -> None:
        """Bind to UDS panel transport so this page can execute requests."""
        self._uds_panel = panel
        panel.response_received.connect(self._on_uds_response)
        panel.request_timeout.connect(self._on_uds_timeout)
        panel.send_frame_requested.connect(self._on_uds_tx_frame)
        panel.raw_frame_received.connect(self._on_uds_rx_frame)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(6)

        import_group = QGroupBox("HEX Files")
        import_layout = QVBoxLayout(import_group)
        row = QHBoxLayout()

        self._import_app_btn = QPushButton("Import App HEX...")
        self._import_app_btn.clicked.connect(self._on_import_app_hex)
        row.addWidget(self._import_app_btn)

        self._import_swil_btn = QPushButton("Import SWIL HEX...")
        self._import_swil_btn.clicked.connect(self._on_import_swil_hex)
        row.addWidget(self._import_swil_btn)

        self._clear_hex_btn = QPushButton("Clear HEX")
        self._clear_hex_btn.clicked.connect(self._on_clear_hex)
        row.addWidget(self._clear_hex_btn)
        row.addStretch()
        import_layout.addLayout(row)

        self._app_hex_label = QLabel("App HEX: not selected")
        self._app_hex_label.setWordWrap(True)
        self._app_hex_label.setStyleSheet("color:#555;")
        import_layout.addWidget(self._app_hex_label)

        self._swil_hex_label = QLabel("SWIL HEX: not selected")
        self._swil_hex_label.setWordWrap(True)
        self._swil_hex_label.setStyleSheet("color:#555;")
        import_layout.addWidget(self._swil_hex_label)
        root.addWidget(import_group)

        content_splitter = QSplitter(Qt.Horizontal)
        content_splitter.setChildrenCollapsible(False)

        flow_group = QGroupBox("Software Download Flow")
        flow_layout = QVBoxLayout(flow_group)

        info = QLabel(
            "Sequence is executed from top to bottom. "
            "Drag steps to reorder, then use Edit or Duplicate for changes."
        )
        info.setWordWrap(True)
        info.setStyleSheet("color:#555;")
        flow_layout.addWidget(info)

        self._step_list = QListWidget()
        self._step_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self._step_list.setDragDropMode(QAbstractItemView.InternalMove)
        self._step_list.setDefaultDropAction(Qt.MoveAction)
        self._step_list.setDragEnabled(True)
        self._step_list.setAcceptDrops(True)
        self._step_list.setDropIndicatorShown(True)
        self._step_list.setAlternatingRowColors(True)
        self._step_list.model().rowsMoved.connect(self._sync_steps_from_widget)
        self._step_list.itemDoubleClicked.connect(self._on_edit_step)
        flow_layout.addWidget(self._step_list)

        btn_row = QHBoxLayout()
        self._edit_btn = QPushButton("Edit Step")
        self._edit_btn.clicked.connect(self._on_edit_step)
        btn_row.addWidget(self._edit_btn)

        self._dup_btn = QPushButton("Duplicate Step")
        self._dup_btn.clicked.connect(self._on_duplicate_step)
        btn_row.addWidget(self._dup_btn)

        self._remove_btn = QPushButton("Remove Step")
        self._remove_btn.clicked.connect(self._on_remove_step)
        btn_row.addWidget(self._remove_btn)

        self._reset_btn = QPushButton("Reset Default Sequence")
        self._reset_btn.clicked.connect(self._on_reset_steps)
        btn_row.addWidget(self._reset_btn)

        self._exec_btn = QPushButton("Execute")
        self._exec_btn.clicked.connect(self._on_execute)
        btn_row.addWidget(self._exec_btn)

        self._stop_btn = QPushButton("Stop")
        self._stop_btn.clicked.connect(self._on_stop)
        self._stop_btn.setEnabled(False)
        btn_row.addWidget(self._stop_btn)

        btn_row.addStretch()
        flow_layout.addLayout(btn_row)

        content_splitter.addWidget(flow_group)

        log_group = QGroupBox("Real Download Log (TX/RX)")
        log_layout = QVBoxLayout(log_group)

        self._exec_log = QTextEdit()
        self._exec_log.setReadOnly(True)
        self._exec_log.setPlaceholderText("Real runtime TX/RX log during execute")
        log_layout.addWidget(self._exec_log)

        log_btn_row = QHBoxLayout()
        self._clear_log_btn = QPushButton("Clear Log")
        self._clear_log_btn.clicked.connect(self._on_clear_log)
        log_btn_row.addWidget(self._clear_log_btn)

        self._save_log_btn = QPushButton("Save Log")
        self._save_log_btn.clicked.connect(self._on_save_log)
        log_btn_row.addWidget(self._save_log_btn)
        log_btn_row.addStretch()
        log_layout.addLayout(log_btn_row)

        content_splitter.addWidget(log_group)
        content_splitter.setSizes([700, 500])

        root.addWidget(content_splitter, 1)

    def _render_step(self, step: Dict[str, str], is_last: bool) -> str:
        text = [
            f"[{step.get('code', '?')}] {step.get('title', '')}",
            f"  Request: {step.get('value', '')}",
        ]
        note = step.get("note", "").strip()
        if note:
            text.append(f"  Note: {note}")
        if not is_last:
            text.append("  |")
            text.append("  v")
        return "\n".join(text)

    def _reload_step_list(self) -> None:
        self._step_list.clear()
        for idx, step in enumerate(self._steps):
            item = QListWidgetItem(self._render_step(step, idx == len(self._steps) - 1))
            item.setData(Qt.UserRole, deepcopy(step))
            self._step_list.addItem(item)
        self._apply_step_status_colors()

    def _apply_step_status_colors(self) -> None:
        for idx in range(self._step_list.count()):
            item = self._step_list.item(idx)
            status = self._step_status.get(idx)
            if status == "pass":
                item.setForeground(QColor("#1E7E34"))
            elif status == "fail":
                item.setForeground(QColor("#C62828"))
            else:
                item.setForeground(QColor("#202020"))

    def _set_step_status(self, step_idx: int, status: str) -> None:
        if step_idx < 0 or step_idx >= len(self._steps):
            return
        self._step_status[step_idx] = status
        self._apply_step_status_colors()

    def _clear_step_status(self) -> None:
        self._step_status = {}
        self._step_pending_counts = {}
        self._step_failed = {}
        self._apply_step_status_colors()

    def _sync_steps_from_widget(self) -> None:
        new_steps: List[Dict[str, str]] = []
        for i in range(self._step_list.count()):
            item = self._step_list.item(i)
            step = item.data(Qt.UserRole)
            if isinstance(step, dict):
                new_steps.append(deepcopy(step))
        self._steps = new_steps
        self._reload_step_list()

    def _selected_step_index(self) -> int:
        row = self._step_list.currentRow()
        if row < 0:
            QMessageBox.information(self, "Select Step", "Please select a step first.")
            return -1
        return row

    def _pick_hex_file(self) -> str:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Import HEX File",
            "",
            "HEX Files (*.hex *.srec *.mot);;All Files (*.*)",
        )
        return path

    def _on_import_app_hex(self) -> None:
        path = self._pick_hex_file()
        if not path:
            return
        self._app_hex_path = path
        self._app_hex_label.setText(f"App HEX: {path}")

    def _on_import_swil_hex(self) -> None:
        path = self._pick_hex_file()
        if not path:
            return
        self._swil_hex_path = path
        self._swil_hex_label.setText(f"SWIL HEX: {path}")

    def _on_clear_hex(self) -> None:
        self._app_hex_path = ""
        self._swil_hex_path = ""
        self._app_hex_label.setText("App HEX: not selected")
        self._swil_hex_label.setText("SWIL HEX: not selected")

    def _on_edit_step(self, _item=None) -> None:
        idx = self._selected_step_index()
        if idx < 0:
            return
        step = deepcopy(self._steps[idx])
        dlg = _StepEditDialog(step, self)
        if dlg.exec_() != QDialog.Accepted:
            return
        edited = dlg.step_data()
        if not edited["code"] or not edited["title"]:
            QMessageBox.warning(
                self,
                "Invalid Step",
                "Step code and title cannot be empty.",
            )
            return
        self._steps[idx] = edited
        self._reload_step_list()
        self._step_list.setCurrentRow(idx)

    def _on_duplicate_step(self) -> None:
        idx = self._selected_step_index()
        if idx < 0:
            return
        copied = deepcopy(self._steps[idx])
        copied["code"] = f"{copied.get('code', '')}'"
        self._steps.insert(idx + 1, copied)
        self._reload_step_list()
        self._step_list.setCurrentRow(idx + 1)

    def _on_remove_step(self) -> None:
        idx = self._selected_step_index()
        if idx < 0:
            return
        if len(self._steps) <= 1:
            QMessageBox.warning(self, "Cannot Remove", "At least one step is required.")
            return
        del self._steps[idx]
        self._reload_step_list()
        self._step_list.setCurrentRow(min(idx, len(self._steps) - 1))

    def _on_reset_steps(self) -> None:
        self._steps = deepcopy(_DEFAULT_STEPS)
        self._reload_step_list()
        self._clear_step_status()

    def _on_execute(self) -> None:
        if self._is_executing:
            return
        if self._uds_panel is None:
            QMessageBox.warning(self, "UDS Not Available", "UDS panel is not bound.")
            return

        queue = self._build_execution_queue()
        if not queue:
            QMessageBox.warning(self, "No Steps", "No executable steps were found.")
            return

        self._queue = queue
        self._is_executing = True
        self._waiting_response = False
        self._active_item = None
        self._exec_start_monotonic = time.monotonic()
        self._security_seed_by_subfn = {}
        self._download_max_block_by_step = {}
        self._last_download_max_block = None
        self._clear_step_status()
        for item in queue:
            step_idx = item.get("step_idx")
            if isinstance(step_idx, int):
                self._step_pending_counts[step_idx] = self._step_pending_counts.get(step_idx, 0) + 1
                self._step_failed[step_idx] = False
        self._exec_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._log_exec(f"EXEC START ({len(queue)} requests)")
        self._dispatch_next()

    def _on_stop(self) -> None:
        self._finish_execution("Execution stopped by user")

    def _dispatch_next(self) -> None:
        if not self._is_executing:
            return
        if not self._queue:
            self._finish_execution("Execution finished successfully")
            return
        if self._uds_panel is None:
            self._finish_execution("Execution aborted: UDS panel unavailable")
            return

        item = self._queue.pop(0)
        if bool(item.get("no_response", False)):
            pdu = item.get("pdu", b"")
            tx_id = item.get("tx_id")
            tx_id_val = tx_id if isinstance(tx_id, int) else None
            sent = self._uds_panel.send_functional_pdu(pdu, tx_id_val)
            label = item.get("label", "functional")
            if not sent:
                self._finish_execution(f"Execution aborted: failed to send {label}")
                return
            QTimer.singleShot(_NO_RESPONSE_GAP_MS, self._dispatch_next)
            return

        if bool(item.get("defer_transfer", False)):
            max_block_len: Optional[int] = None
            step_idx = item.get("step_idx")
            if isinstance(step_idx, int):
                max_block_len = self._download_max_block_by_step.get(step_idx)
            if max_block_len is None:
                max_block_len = self._last_download_max_block
            if max_block_len is None:
                self._finish_execution("Execution aborted: missing RequestDownload max block length")
                return

            # Per UDS RequestDownload response, maxBlockLength applies to the whole
            # TransferData message. Reserve 2 bytes for SID (0x36) + block counter.
            payload_chunk = max_block_len - 2
            if payload_chunk <= 0:
                self._finish_execution(
                    f"Execution aborted: invalid max block length from ECU ({max_block_len})"
                )
                return

            step_name = str(item.get("step_name", item.get("label", "transfer")))
            hex_path = str(item.get("hex_path", ""))
            block_payload = item.get("block_payload")
            payload_bytes = block_payload if isinstance(block_payload, (bytes, bytearray)) else None
            transfer_items = self._build_transfer_items(
                step_name=step_name,
                hex_path=hex_path,
                step_idx=step_idx if isinstance(step_idx, int) else None,
                chunk_size=payload_chunk,
                payload=bytes(payload_bytes) if payload_bytes is not None else None,
            )
            if not transfer_items:
                self._finish_execution(f"Execution aborted: no transfer data generated for {step_name}")
                return

            self._queue = transfer_items + self._queue
            self._dispatch_next()
            return

        pdu = item["pdu"]
        if bool(item.get("security_send_key", False)):
            sub_fn = item.get("security_subfn")
            if not isinstance(sub_fn, int):
                self._finish_execution("Execution aborted: invalid security access configuration")
                return
            seed_sub_fn = (sub_fn - 1) & 0xFF
            seed = self._security_seed_by_subfn.get(seed_sub_fn)
            if not seed:
                self._finish_execution(
                    f"Execution aborted: missing seed for SecurityAccess level {seed_sub_fn:02X}"
                )
                return
            key = self._uds_panel.calculate_security_key(seed, seed_sub_fn)
            if not key:
                self._finish_execution(
                    f"Execution aborted: cannot calculate key for SecurityAccess level {seed_sub_fn:02X}"
                )
                return
            pdu = bytes([0x27, sub_fn]) + bytes(key)
            item["pdu"] = pdu

        label = item["label"]
        sent = self._uds_panel.send_pdu(pdu)
        if not sent:
            step_idx = item.get("step_idx")
            if isinstance(step_idx, int):
                self._step_failed[step_idx] = True
                self._set_step_status(step_idx, "fail")
            self._finish_execution(f"Execution aborted: failed to send {label}")
            return

        self._active_item = item
        self._waiting_response = True

    def _on_uds_response(self, event: object) -> None:
        if not self._is_executing or not self._waiting_response:
            return
        if not isinstance(event, dict):
            return
        if event.get("pending", False):
            return

        pdu = event.get("pdu", b"")
        resp_sid = pdu[0] if isinstance(pdu, (bytes, bytearray)) and pdu else None

        expected_pos_sid = None
        if isinstance(self._active_item, dict):
            req_pdu = self._active_item.get("pdu")
            if isinstance(req_pdu, (bytes, bytearray)) and req_pdu:
                expected_pos_sid = (req_pdu[0] + 0x40) & 0xFF

        # Trust panel metadata first, then fall back to SID match of active request.
        positive = bool(event.get("positive", False))
        if not positive and expected_pos_sid is not None and resp_sid == expected_pos_sid:
            positive = True

        # A true negative UDS response always has response SID 0x7F.
        negative = (resp_sid == 0x7F)

        if negative and not positive:
            if isinstance(self._active_item, dict):
                step_idx = self._active_item.get("step_idx")
                if isinstance(step_idx, int):
                    self._step_failed[step_idx] = True
                    self._set_step_status(step_idx, "fail")
            self._finish_execution(f"Execution aborted on negative response")
            return

        if not positive:
            return

        if isinstance(pdu, (bytes, bytearray)) and len(pdu) >= 3 and pdu[0] == 0x67:
            sub_fn = pdu[1]
            if sub_fn % 2 == 1:
                seed = bytes(pdu[2:])
                self._security_seed_by_subfn[sub_fn] = seed

        if isinstance(pdu, (bytes, bytearray)) and len(pdu) >= 3 and pdu[0] == 0x74:
            # 74 <lengthFormatIdentifier> <maxNumberOfBlockLength...>
            max_block_len = int.from_bytes(bytes(pdu[2:]), byteorder="big", signed=False)
            if max_block_len > 0:
                self._last_download_max_block = max_block_len
                if isinstance(self._active_item, dict):
                    step_idx = self._active_item.get("step_idx")
                    if isinstance(step_idx, int):
                        self._download_max_block_by_step[step_idx] = max_block_len

        self._waiting_response = False
        if isinstance(self._active_item, dict):
            step_idx = self._active_item.get("step_idx")
            if isinstance(step_idx, int):
                remaining = max(0, self._step_pending_counts.get(step_idx, 0) - 1)
                self._step_pending_counts[step_idx] = remaining
                if remaining == 0 and not self._step_failed.get(step_idx, False):
                    self._set_step_status(step_idx, "pass")
        self._dispatch_next()

    def _on_uds_timeout(self, message: str) -> None:
        if not self._is_executing or not self._waiting_response:
            return
        if isinstance(self._active_item, dict):
            step_idx = self._active_item.get("step_idx")
            if isinstance(step_idx, int):
                self._step_failed[step_idx] = True
                self._set_step_status(step_idx, "fail")
        self._finish_execution(message)

    def _finish_execution(self, message: str) -> None:
        was_running = self._is_executing
        self._is_executing = False
        self._waiting_response = False
        self._active_item = None
        self._exec_start_monotonic = None
        self._queue = []
        self._exec_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        if was_running:
            self._log_exec(f"EXEC END: {message}")

    def _on_uds_tx_frame(self, msg: object) -> None:
        if not self._is_executing:
            return
        self._log_exec(self._format_can_frame_log(msg, "Tx"))

    def _on_uds_rx_frame(self, msg: object) -> None:
        if not self._is_executing:
            return
        if not hasattr(msg, "arbitration_id"):
            return
        if self._uds_panel is None:
            return
        rx_id = getattr(self._uds_panel, "_rx_id", None)
        if msg.arbitration_id != rx_id:
            return
        self._log_exec(self._format_can_frame_log(msg, "Rx"))

    def _log_exec(self, text: str) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        line = f"[{ts}] {text}"
        self._runtime_log_lines.append(line)
        self._exec_log.append(line)

    def _on_clear_log(self) -> None:
        self._runtime_log_lines = []
        self._exec_log.clear()

    @staticmethod
    def _format_pdu_for_log(pdu: object, max_bytes: int = 64) -> str:
        if not isinstance(pdu, (bytes, bytearray)):
            return ""
        data = bytes(pdu)
        if len(data) <= max_bytes:
            return " ".join(f"{b:02X}" for b in data)
        prefix = " ".join(f"{b:02X}" for b in data[:max_bytes])
        return f"{prefix} ...({len(data)} bytes)"

    def _format_can_frame_log(self, msg: object, direction: str) -> str:
        if not hasattr(msg, "arbitration_id") or not hasattr(msg, "data"):
            return ""
        elapsed = 0.0
        if self._exec_start_monotonic is not None:
            elapsed = time.monotonic() - self._exec_start_monotonic
        channel = getattr(msg, "channel", "1")
        channel_str = "1" if channel is None else str(channel)
        arb_id = getattr(msg, "arbitration_id", 0)
        data = bytes(getattr(msg, "data", b""))
        dlc = getattr(msg, "dlc", len(data))
        data_hex = " ".join(f"{b:02X}" for b in data)
        return f"{elapsed:9.6f} {channel_str:>2} {arb_id:03X} {direction:>2} d {dlc} {data_hex}"

    def _on_save_log(self) -> None:
        if not self._runtime_log_lines:
            QMessageBox.information(self, "Save Log", "No log entries to save.")
            return

        default_name = f"software_download_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Software Download Log",
            default_name,
            "Text Files (*.txt);;All Files (*.*)",
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(self._runtime_log_lines))
        except OSError as exc:
            QMessageBox.critical(self, "Save Failed", f"Cannot save log: {exc}")
            return

        QMessageBox.information(self, "Log Saved", f"Log saved to:\n{path}")

    def _build_execution_queue(self) -> List[Dict[str, object]]:
        queue: List[Dict[str, object]] = []
        for idx, pdu in enumerate(_FUNCTIONAL_PRE_PDUS, start=1):
            queue.append({
                "label": f"FG PRE {idx:02d}",
                "pdu": pdu,
                "no_response": True,
                "tx_id": _FUNCTIONAL_TX_ID,
            })

        for step_idx, step in enumerate(self._steps):
            title = step.get("title", "").lower()
            code = step.get("code", "?")

            if "interlock" in title:
                interlock_items = self._build_file_download_sequence(
                    step_name=f"{code} interlock",
                    hex_path=self._swil_hex_path,
                )
                queue.extend(interlock_items)
                continue

            if "download app" in title:
                app_items = self._build_block_download_sequence(
                    step_name=f"{code} app",
                    hex_path=self._app_hex_path,
                    step_idx=step_idx,
                )
                queue.extend(app_items)
                continue

            values = self._split_value_groups(step.get("value", ""))
            for value in values:
                parsed = self._parse_hex_bytes(value)
                if parsed is None or not parsed:
                    continue

                sid = parsed[0]
                if sid == 0x27 and len(parsed) == 2 and (parsed[1] % 2 == 0):
                    queue.append({
                        "label": f"{code} security access: {parsed[0]:02X} {parsed[1]:02X}",
                        "pdu": bytes(parsed),
                        "step_idx": step_idx,
                        "security_send_key": True,
                        "security_subfn": parsed[1],
                    })
                    continue

                if sid == 0x31 and len(parsed) == 4 and parsed[:4] == [0x31, 0x01, 0xFF, 0x01]:
                    check_pdu = self._build_check_routine_pdu(self._app_hex_path)
                    if check_pdu is None:
                        check_pdu = bytes(parsed)
                    queue.append({
                        "label": f"{code} {step.get('title', '').strip()}",
                        "pdu": check_pdu,
                        "step_idx": step_idx,
                    })
                    continue

                queue.append({
                    "label": f"{code} {step.get('title', '').strip()}",
                    "pdu": bytes(parsed),
                    "step_idx": step_idx,
                })

        for idx, pdu in enumerate(_FUNCTIONAL_POST_PDUS, start=1):
            queue.append({
                "label": f"FG POST {idx:02d}",
                "pdu": pdu,
                "no_response": True,
                "tx_id": _FUNCTIONAL_TX_ID,
            })
        return queue

    def _build_block_download_sequence(
        self,
        step_name: str,
        hex_path: str,
        step_idx: Optional[int] = None,
    ) -> List[Dict[str, object]]:
        queue: List[Dict[str, object]] = []
        blocks = self._load_intel_hex_blocks(hex_path)
        if blocks is None:
            self._log_exec(f"Skip {step_name}: failed to parse HEX")
            return queue
        if not blocks:
            self._log_exec(f"Skip {step_name}: empty HEX image")
            return queue

        for block_no, (base_addr, payload) in enumerate(blocks, start=1):
            self._log_exec(
                f"{step_name} block {block_no}: addr=0x{base_addr:08X}, size=0x{len(payload):X} ({len(payload)} bytes)"
            )
            req = self._build_request_download_pdu_for_block(base_addr, len(payload))
            queue.append({
                "label": f"{step_name} block {block_no} request download",
                "pdu": req,
                "step_idx": step_idx,
                "request_download": True,
            })
            queue.append({
                "label": f"{step_name} block {block_no} transfer data",
                "pdu": bytes([0x36]),
                "step_idx": step_idx,
                "defer_transfer": True,
                "block_payload": payload,
                "step_name": f"{step_name} block {block_no}",
            })
            queue.append({
                "label": f"{step_name} block {block_no} transfer exit",
                "pdu": bytes([0x37]),
                "step_idx": step_idx,
            })

        self._log_exec(f"{step_name}: parsed {len(blocks)} HEX block(s)")
        return queue

    def _build_file_download_sequence(self, step_name: str, hex_path: str) -> List[Dict[str, object]]:
        queue: List[Dict[str, object]] = []
        if not hex_path:
            self._log_exec(f"Skip {step_name}: SWIL HEX not selected")
            return queue

        step_idx = self._step_index_for_step_name(step_name)
        queue.extend(self._build_block_download_sequence(step_name, hex_path, step_idx))
        if not queue:
            return queue

        check_pdu = self._build_check_routine_pdu(hex_path)
        if check_pdu is None:
            check_pdu = bytes([0x31, 0x01, 0xFF, 0x01])
        queue.append({"label": f"{step_name} check routine", "pdu": check_pdu, "step_idx": step_idx})
        return queue

    def _build_transfer_items(
        self,
        step_name: str,
        hex_path: str,
        step_idx: Optional[int] = None,
        chunk_size: int = 1016,
        payload: Optional[bytes] = None,
    ) -> List[Dict[str, object]]:
        payload_bytes = payload
        if payload_bytes is None:
            payload_bytes, _base_addr = self._load_intel_hex_image(hex_path)
            if payload_bytes is None:
                self._log_exec(f"Skip {step_name} transfer: failed to parse HEX image")
                return []
        if not payload_bytes:
            self._log_exec(f"Skip {step_name} transfer: empty HEX image")
            return []

        items: List[Dict[str, object]] = []
        seq = 1
        offset = 0
        while offset < len(payload_bytes):
            chunk = payload_bytes[offset:offset + chunk_size]
            pdu = bytes([0x36, seq & 0xFF]) + chunk
            items.append({"label": f"{step_name} transfer block {seq:02X}", "pdu": pdu, "step_idx": step_idx})
            seq = (seq % 0xFF) + 1
            offset += chunk_size
        return items

    def _step_index_for_step_name(self, step_name: str) -> int:
        code = step_name.strip().split(" ", 1)[0].upper()
        for idx, step in enumerate(self._steps):
            if str(step.get("code", "")).upper() == code:
                return idx
        return -1

    def _build_request_download_pdu(self, hex_path: str) -> Optional[bytes]:
        payload, base_addr = self._load_intel_hex_image(hex_path)
        if payload is None or base_addr is None:
            return None

        return self._build_request_download_pdu_for_block(base_addr, len(payload))

    @staticmethod
    def _build_request_download_pdu_for_block(base_addr: int, length: int) -> bytes:
        return bytes([
            0x34,
            0x00,
            0x44,
            (base_addr >> 24) & 0xFF,
            (base_addr >> 16) & 0xFF,
            (base_addr >> 8) & 0xFF,
            base_addr & 0xFF,
            (length >> 24) & 0xFF,
            (length >> 16) & 0xFF,
            (length >> 8) & 0xFF,
            length & 0xFF,
        ])

    def _build_check_routine_pdu(self, hex_path: str) -> Optional[bytes]:
        payload, _base_addr = self._load_intel_hex_image(hex_path)
        if payload is None:
            return None
        crc = zlib.crc32(payload) & 0xFFFFFFFF
        return bytes([
            0x31,
            0x01,
            0xFF,
            0x01,
            0x00,
            0x04,
            (crc >> 24) & 0xFF,
            (crc >> 16) & 0xFF,
            (crc >> 8) & 0xFF,
            crc & 0xFF,
        ])

    @staticmethod
    def _split_value_groups(text: str) -> List[str]:
        return [part.strip() for part in text.split(",") if part.strip()]

    @staticmethod
    def _parse_hex_bytes(text: str) -> Optional[List[int]]:
        cleaned = text.strip().lower().replace("0x", "").replace(" ", "")
        if not cleaned:
            return []
        if len(cleaned) % 2 == 1:
            cleaned = "0" + cleaned
        try:
            return [int(cleaned[i:i + 2], 16) for i in range(0, len(cleaned), 2)]
        except ValueError:
            return None

    def _load_intel_hex_image(self, path: str) -> Tuple[Optional[bytes], Optional[int]]:
        blocks = self._load_intel_hex_blocks(path)
        if blocks is None:
            return None, None
        if not blocks:
            return b"", 0

        min_addr = blocks[0][0]
        max_addr = max(start + len(data) - 1 for start, data in blocks)
        image = bytearray([0xFF] * (max_addr - min_addr + 1))
        for start, data in blocks:
            offset = start - min_addr
            image[offset:offset + len(data)] = data
        return bytes(image), min_addr

    def _load_intel_hex_blocks(self, path: str) -> Optional[List[Tuple[int, bytes]]]:
        if not path:
            return None
        if not os.path.exists(path):
            self._log_exec(f"HEX file not found: {path}")
            return None

        memory: Dict[int, int] = {}
        upper_linear = 0
        upper_segment = 0

        try:
            with open(path, "r", encoding="ascii", errors="strict") as f:
                for line_no, raw_line in enumerate(f, start=1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    if not line.startswith(":"):
                        self._log_exec(f"Invalid HEX record at line {line_no}")
                        return None

                    rec = line[1:]
                    if len(rec) < 10 or len(rec) % 2 != 0:
                        self._log_exec(f"Malformed HEX record at line {line_no}")
                        return None

                    try:
                        raw = bytes(int(rec[i:i + 2], 16) for i in range(0, len(rec), 2))
                    except ValueError:
                        self._log_exec(f"Non-hex data at line {line_no}")
                        return None

                    count = raw[0]
                    addr = (raw[1] << 8) | raw[2]
                    rec_type = raw[3]
                    data = raw[4:4 + count]

                    if rec_type == 0x00:
                        base = (upper_linear << 16) + (upper_segment << 4) + addr
                        for i, val in enumerate(data):
                            memory[base + i] = val
                    elif rec_type == 0x01:
                        break
                    elif rec_type == 0x02 and len(data) == 2:
                        upper_segment = (data[0] << 8) | data[1]
                        upper_linear = 0
                    elif rec_type == 0x04 and len(data) == 2:
                        upper_linear = (data[0] << 8) | data[1]
                        upper_segment = 0
                    else:
                        continue
        except OSError as exc:
            self._log_exec(f"Failed to read HEX file: {exc}")
            return None

        if not memory:
            return []

        addresses = sorted(memory)
        blocks: List[Tuple[int, bytes]] = []
        block_start = addresses[0]
        block_data = bytearray([memory[block_start]])
        prev_addr = block_start

        for addr in addresses[1:]:
            if addr == prev_addr + 1:
                block_data.append(memory[addr])
            else:
                blocks.append((block_start, bytes(block_data)))
                block_start = addr
                block_data = bytearray([memory[addr]])
            prev_addr = addr

        blocks.append((block_start, bytes(block_data)))
        return blocks
