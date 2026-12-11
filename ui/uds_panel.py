"""
UDSPanel — ISO 14229 (UDS) over ISO-TP (ISO 15765-2) diagnostic panel.

Supports
--------
* Single-Frame TX  (PDU ≤ 7 bytes, classic CAN)
* First-Frame + Consecutive-Frame TX  (PDU > 7 bytes)
* Full ISO-TP RX reassembly  (SF / FF+CF with Flow-Control generation)
* Service picker with per-service parameter hints
* Negative Response Code (NRC) decoding
* Tester-Present keep-alive timer  (3E 80, suppressPositiveResponse)
* Configurable response timeout
* The CAN channel (CAN1 ... CAN4) the diagnostic dialogue runs on
"""
from __future__ import annotations

import ctypes
import os
import struct
import time
import threading
from typing import Iterable, List, Optional, Tuple

from PyQt5.QtWidgets import (
    QWidget, QGroupBox, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QTextEdit,
    QCheckBox, QSpinBox, QFrame, QSizePolicy, QFileDialog,
)
from PyQt5.QtCore import Qt, QTimer, QSettings, pyqtSignal
from PyQt5.QtGui import QFont, QTextCursor

from core.channels import DEFAULT_BUS, bus_label, message_bus
from ui import theme

_SETTINGS_ORG = "CAN_Tool"
_SETTINGS_APP = "CAN_Tool"
_LOAD_WITH_ALTERED_SEARCH_PATH = 0x00000008
_PE_MACHINE_I386 = 0x014C
_PE_MACHINE_AMD64 = 0x8664

try:
    import can
    _CAN_OK = True
except ImportError:
    _CAN_OK = False


# ---------------------------------------------------------------------------
# Catalogs
# ---------------------------------------------------------------------------

_SERVICES: List[tuple] = [
    (0x10, "10h – DiagnosticSessionControl"),
    (0x11, "11h – ECUReset"),
    (0x14, "14h – ClearDiagnosticInformation"),
    (0x19, "19h – ReadDTCInformation"),
    (0x22, "22h – ReadDataByIdentifier"),
    (0x27, "27h – SecurityAccess"),
    (0x28, "28h – CommunicationControl"),
    (0x2E, "2Eh – WriteDataByIdentifier"),
    (0x2F, "2Fh – InputOutputControlByIdentifier"),
    (0x31, "31h – RoutineControl"),
    (0x3D, "3Dh – WriteMemoryByAddress"),
    (0x3E, "3Eh – TesterPresent"),
    (0x85, "85h – ControlDTCSetting"),
    (None, "── Custom (full PDU in parameters) ──"),
]

_HINTS = {
    0x10: "Sub-fn:  01 = defaultSession  |  02 = programmingSession  |  03 = extendedDiagnosticSession",
    0x11: "Sub-fn:  01 = hardReset  |  02 = keyOffOnReset  |  03 = softReset",
    0x14: "DTCGroup (3 bytes):  FF FF FF = allDTCs  (ISO 14229-1 §11.2.3)",
    0x19: "Sub-fn + DTCStatusMask  e.g.:  02 FF = readDTCByStatusMask (all)  |  0A = supportedDTC",
    0x22: "DID (2 bytes hex),  e.g.:  F1 90 = VIN  |  F1 86 = activeSession",
    0x27: "Sub-fn:  01 = requestSeed  |  02 = sendKey  (odd=seed request, even=key send)",
    0x28: "Sub-fn (00=enableRxTx / 01=enableRxDisTx / 02=disRxEnTx / 03=disRxTx) + communicationType",
    0x2E: "DID (2 bytes) + data bytes,  e.g.:  F1 90 31 32 33 34 35 36 37 38 39 30 31 32 33 34 35 36 37",
    0x2F: "DID (2 bytes) + controlOptionRecord",
    0x31: "Sub-fn (01=start / 02=stop / 03=result) + RoutineID (2 bytes) + optionRecord",
    0x3E: "Sub-fn:  00 = responseRequired  |  80 = suppressPositiveResponse",
    0x85: "Sub-fn:  01 = on  |  02 = off",
}

# ISO 14229-1 Table A.1 — NRC codes
_NRC = {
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

_POS_OFFSET = 0x40   # positive response SID = request SID + 0x40
_PENDING_MIN_TIMEOUT_MS = 5_000


# ---------------------------------------------------------------------------
# Widget
# ---------------------------------------------------------------------------

class UDSPanel(QWidget):
    """UDS / ISO-TP diagnostic panel."""

    # Ask the main window to transmit a raw CAN frame
    send_frame_requested = pyqtSignal(object)   # can.Message
    response_received = pyqtSignal(object)      # dict with decoded response metadata
    request_timeout = pyqtSignal(str)
    raw_frame_received = pyqtSignal(object)     # can.Message

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        # ISO-TP RX state machine (written only from the Qt main thread)
        self._rx_state: str = "idle"    # "idle" | "collecting"
        self._rx_total: int = 0
        self._rx_buf: bytearray = bytearray()
        self._rx_seq: int = 0           # expected CF sequence number (1–F)

        # ISO-TP TX state machine for multi-frame requests (wait for FC)
        self._tx_active: bool = False
        self._tx_wait_fc: bool = False
        self._tx_cf_frames: List[bytes] = []
        self._tx_cf_index: int = 0
        self._tx_fc_block_size: int = 0
        self._tx_cf_sent_in_block: int = 0
        self._tx_stmin_ms: int = 0

        # CAN channels the dialogue can run on (set_channels); the one in use is the combo's selection
        self._buses: Tuple[int, ...] = (DEFAULT_BUS,)

        # Current addressing
        self._tx_id: int = 0x7AC
        self._rx_id: int = 0x52C
        self._ext_id: bool = False
        self._pad: int = 0xCC

        # Pending request SID (for positive response matching)
        self._pending_sid: Optional[int] = None
        # Last security-access sub-function sent (odd = seed request)
        self._last_sa_subfn: int = 0

        # Seed-Key DLL
        self._sk_dll: Optional[ctypes.CDLL] = None
        self._sk_dll_path: str = ""
        self._last_dll_error: str = ""

        # Response timeout
        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.timeout.connect(self._on_response_timeout)
        self._active_timeout_ms: int = 2_000
        # Minimum wait after an NRC 0x78 (response pending); callers such as the
        # Software Download page may raise it per request (P2* handling).
        self._pending_timeout_ms: int = _PENDING_MIN_TIMEOUT_MS

        # Tester Present keep-alive
        self._tp_timer = QTimer(self)
        self._tp_timer.timeout.connect(self._send_tester_present)

        self._tx_cf_timer = QTimer(self)
        self._tx_cf_timer.setSingleShot(True)
        self._tx_cf_timer.timeout.connect(self._send_next_cf)

        self._build_ui()
        self.set_enabled(False)
        self._restore_settings()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(4)

        grp = QGroupBox("UDS Diagnostics  (ISO 14229 / ISO-TP)")
        vbox = QVBoxLayout()
        vbox.setSpacing(6)
        vbox.setContentsMargins(8, 8, 8, 8)

        mono = QFont("Courier New", 9)

        # ── Row 0: IDs / options ─────────────────────────────────────
        id_row = QHBoxLayout()
        id_row.setSpacing(8)

        id_row.addWidget(QLabel("CAN:"))
        self._bus_combo = QComboBox()
        self._bus_combo.setToolTip("CAN channel the requests are sent on and the responses are read from.\n"
                                   "Channels are assigned to hardware in CAN > Connect…")
        self._fill_bus_combo(DEFAULT_BUS)
        id_row.addWidget(self._bus_combo)

        id_row.addWidget(QLabel("TX ID:"))
        self._tx_edit = QLineEdit("7AC")
        self._tx_edit.setFixedWidth(56)
        self._tx_edit.setFont(mono)
        self._tx_edit.setToolTip("Request CAN ID (hex)  e.g. 7E0 = physical, 7DF = functional")
        id_row.addWidget(self._tx_edit)

        id_row.addWidget(QLabel("RX ID:"))
        self._rx_edit = QLineEdit("52C")
        self._rx_edit.setFixedWidth(56)
        self._rx_edit.setFont(mono)
        self._rx_edit.setToolTip("Response CAN ID (hex)  e.g. 7E8")
        id_row.addWidget(self._rx_edit)

        self._ext_cb = QCheckBox("Ext. ID")
        self._ext_cb.setToolTip("Use 29-bit extended CAN IDs")
        id_row.addWidget(self._ext_cb)

        id_row.addWidget(QLabel("Pad byte:"))
        self._pad_edit = QLineEdit("CC")
        self._pad_edit.setFixedWidth(30)
        self._pad_edit.setFont(mono)
        self._pad_edit.setToolTip("Padding byte for unused bytes in CAN frame (hex)")
        id_row.addWidget(self._pad_edit)

        id_row.addWidget(QLabel("Timeout:"))
        self._timeout_spin = QSpinBox()
        self._timeout_spin.setRange(100, 10_000)
        self._timeout_spin.setValue(2_000)
        self._timeout_spin.setSuffix(" ms")
        self._timeout_spin.setFixedWidth(90)
        self._timeout_spin.setToolTip("Max wait for ECU response before giving up")
        id_row.addWidget(self._timeout_spin)

        id_row.addStretch()
        vbox.addLayout(id_row)

        # ── Row 1: Service selector ───────────────────────────────────
        svc_row = QHBoxLayout()
        svc_row.setSpacing(8)
        svc_row.addWidget(QLabel("Service:"))
        self._svc_combo = QComboBox()
        self._svc_combo.setMinimumWidth(290)
        for sid, label in _SERVICES:
            self._svc_combo.addItem(label, userData=sid)
        self._svc_combo.currentIndexChanged.connect(self._on_service_changed)
        svc_row.addWidget(self._svc_combo)
        svc_row.addStretch()
        vbox.addLayout(svc_row)

        self._hint_lbl = QLabel()
        theme.styled(self._hint_lbl, "color:{text_dim}; font-size:8pt; padding-left:4px;")
        self._hint_lbl.setWordWrap(True)
        vbox.addWidget(self._hint_lbl)

        # ── Row 2: Parameters ─────────────────────────────────────────
        param_row = QHBoxLayout()
        param_row.setSpacing(8)
        param_row.addWidget(QLabel("Parameters (hex):"))
        self._param_edit = QLineEdit()
        self._param_edit.setFont(mono)
        self._param_edit.setPlaceholderText(
            "Bytes after SID, space-separated or continuous  "
            "e.g.  01  or  F190  or  F1 90"
        )
        self._param_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._param_edit.returnPressed.connect(self._on_param_enter)
        param_row.addWidget(self._param_edit)
        vbox.addLayout(param_row)

        # ── Row 3: Action buttons ─────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._send_btn = QPushButton("▶  Send Request")
        self._send_btn.setMinimumWidth(130)
        self._send_btn.setToolTip("Compose and send a single UDS request, then await response")
        self._send_btn.clicked.connect(self._on_send)
        btn_row.addWidget(self._send_btn)

        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        theme.styled(sep, "color:{border_strong};")
        btn_row.addWidget(sep)

        self._tp_btn = QPushButton("⟳  Tester Present")
        self._tp_btn.setMinimumWidth(145)
        self._tp_btn.setCheckable(True)
        self._tp_btn.setToolTip(
            "Periodically send 3E 80 (TesterPresent / suppressPositiveResponse)\n"
            "to keep the ECU in the active diagnostic session."
        )
        self._tp_btn.toggled.connect(self._on_tp_toggled)
        btn_row.addWidget(self._tp_btn)

        btn_row.addWidget(QLabel("every"))
        self._tp_spin = QSpinBox()
        self._tp_spin.setRange(100, 10_000)
        self._tp_spin.setValue(2_000)
        self._tp_spin.setSuffix(" ms")
        self._tp_spin.setFixedWidth(88)
        btn_row.addWidget(self._tp_spin)

        btn_row.addStretch()

        self._clear_btn = QPushButton("Clear Log")
        self._clear_btn.setMinimumWidth(80)
        self._clear_btn.clicked.connect(self._log.clear if False else lambda: self._log.clear())
        btn_row.addWidget(self._clear_btn)

        vbox.addLayout(btn_row)

        # ── Log area ──────────────────────────────────────────────────
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setFont(mono)
        self._log.setMinimumHeight(140)
        vbox.addWidget(self._log)

        # Re-wire clear button now that _log exists
        self._clear_btn.clicked.disconnect()
        self._clear_btn.clicked.connect(self._log.clear)

        grp.setLayout(vbox)
        root.addWidget(grp)

        # ── Seed-Key DLL group ────────────────────────────────────────
        sk_grp = QGroupBox("Seed-Key Algorithm  (SecurityAccess 0x27)")
        sk_vbox = QVBoxLayout()
        sk_vbox.setSpacing(6)
        sk_vbox.setContentsMargins(8, 8, 8, 8)

        # Row: DLL path + browse
        dll_row = QHBoxLayout()
        dll_row.setSpacing(6)
        dll_row.addWidget(QLabel("DLL:"))
        self._dll_edit = QLineEdit()
        self._dll_edit.setPlaceholderText("Path to seed-key algorithm .dll")
        self._dll_edit.setReadOnly(True)
        self._dll_edit.setFont(mono)
        self._dll_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        dll_row.addWidget(self._dll_edit)
        self._dll_browse_btn = QPushButton("Browse…")
        self._dll_browse_btn.setMinimumWidth(70)
        self._dll_browse_btn.clicked.connect(self._on_browse_dll)
        dll_row.addWidget(self._dll_browse_btn)
        self._dll_unload_btn = QPushButton("Unload")
        self._dll_unload_btn.setMinimumWidth(60)
        self._dll_unload_btn.setEnabled(False)
        self._dll_unload_btn.clicked.connect(self._on_unload_dll)
        dll_row.addWidget(self._dll_unload_btn)
        sk_vbox.addLayout(dll_row)

        # Row: DLL status label
        self._dll_status_lbl = QLabel("No DLL loaded")
        theme.styled(self._dll_status_lbl, "color:{text_dim}; font-size:8pt;")
        sk_vbox.addWidget(self._dll_status_lbl)

        # Row: Seed / Key / buttons
        sk_row = QHBoxLayout()
        sk_row.setSpacing(8)
        sk_row.addWidget(QLabel("Seed (from ECU):"))
        self._seed_edit = QLineEdit()
        self._seed_edit.setFont(mono)
        self._seed_edit.setFixedWidth(140)
        self._seed_edit.setPlaceholderText("auto-filled")
        sk_row.addWidget(self._seed_edit)

        sk_row.addWidget(QLabel("→  Key:"))
        self._key_edit = QLineEdit()
        self._key_edit.setFont(mono)
        self._key_edit.setFixedWidth(140)
        self._key_edit.setPlaceholderText("calculated")
        sk_row.addWidget(self._key_edit)

        self._calc_btn = QPushButton("Calc Key")
        self._calc_btn.setMinimumWidth(75)
        self._calc_btn.setToolTip("Calculate key from seed using the loaded DLL")
        self._calc_btn.clicked.connect(self._on_calc_key)
        sk_row.addWidget(self._calc_btn)

        self._send_key_btn = QPushButton("▶  Send Key")
        self._send_key_btn.setMinimumWidth(80)
        self._send_key_btn.setToolTip(
            "Send SecurityAccess key request (0x27 + even sub-fn + key bytes)"
        )
        self._send_key_btn.clicked.connect(self._on_send_key)
        sk_row.addWidget(self._send_key_btn)

        self._auto_send_key_cb = QCheckBox("Auto-send key")
        self._auto_send_key_cb.setToolTip(
            "Automatically calculate and send the key immediately\n"
            "when a seed response is received from the ECU"
        )
        sk_row.addWidget(self._auto_send_key_cb)

        sk_row.addStretch()
        sk_vbox.addLayout(sk_row)

        sk_grp.setLayout(sk_vbox)
        root.addWidget(sk_grp)

        # Trigger hint for first item
        self._on_service_changed(0)

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _compute_response_timeout_ms(self, pdu: bytes, sid: Optional[int]) -> int:
        """Choose a practical response timeout per request characteristics/service."""
        timeout_ms = self._timeout_spin.value()

        # Large ISO-TP requests often map to longer ECU processing times.
        if len(pdu) > 256:
            timeout_ms = max(timeout_ms, 10_000)
        elif len(pdu) > 64:
            timeout_ms = max(timeout_ms, 5_000)

        # ECU reset commonly answers with NRC 78 first and can take longer.
        if sid == 0x11:
            timeout_ms = max(timeout_ms, 8_000)

        return timeout_ms

    def _on_service_changed(self, _idx: int) -> None:
        sid = self._svc_combo.currentData()
        self._hint_lbl.setText(_HINTS.get(sid, ""))

    def _on_param_enter(self) -> None:
        # Enter in the parameters box behaves like clicking Send Request
        if self._send_btn.isEnabled():
            self._on_send()

    def _on_send(self) -> None:
        if not _CAN_OK:
            return

        sid = self._svc_combo.currentData()
        params = self._parse_hex(self._param_edit.text())
        if params is None:
            self._log_line("⚠  Invalid hex in parameters field", "warn")
            return

        if sid is None:
            # Custom mode: parameters field IS the complete PDU
            pdu = bytes(params)
        else:
            pdu = bytes([sid]) + bytes(params)

        if not pdu:
            self._log_line("⚠  Empty PDU — nothing to send", "warn")
            return

        self._tx_id  = self._parse_id(self._tx_edit.text(), 0x7E0)
        self._rx_id  = self._parse_id(self._rx_edit.text(), 0x7E8)
        self._ext_id = self._ext_cb.isChecked()
        self._pad    = self._parse_id(self._pad_edit.text(), 0xCC) & 0xFF

        _s = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
        _s.setValue("uds_tx_id", self._tx_edit.text().strip())
        _s.setValue("uds_rx_id", self._rx_edit.text().strip())

        # Track SecurityAccess sub-function so we know the key sub-fn later
        if pdu[0] == 0x27 and len(pdu) >= 2:
            self._last_sa_subfn = pdu[1]
        expected_sid = sid if sid is not None else pdu[0]
        if not self.send_pdu(pdu, expected_sid=expected_sid):
            self._log_line("⚠  Failed to send request", "warn")

    def _on_tp_toggled(self, checked: bool) -> None:
        if checked:
            self._tp_btn.setText("■  Stop TP")
            self._tp_spin.setEnabled(False)
            self._tp_timer.start(self._tp_spin.value())
            self._send_tester_present()   # send immediately
        else:
            self._tp_btn.setText("⟳  Tester Present")
            self._tp_spin.setEnabled(True)
            self._tp_timer.stop()

    def _on_response_timeout(self) -> None:
        if self._tx_active:
            # Still transmitting ISO-TP CFs; keep waiting for completion.
            self._timeout_timer.start(self._active_timeout_ms)
            return
        self._rx_state = "idle"
        self._rx_buf.clear()
        self._log_line("✖  No response (timeout)", "error")
        self._pending_sid = None
        self.request_timeout.emit("No response (timeout)")

    # ------------------------------------------------------------------
    # Public API — called by MainWindow
    # ------------------------------------------------------------------

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable the panel (call on connect/disconnect)."""
        self._send_btn.setEnabled(enabled)
        self._tp_btn.setEnabled(enabled)
        if not enabled:
            self._tp_timer.stop()
            self._timeout_timer.stop()
            self._tx_cf_timer.stop()
            self._clear_tx_state()
            if self._tp_btn.isChecked():
                self._tp_btn.setChecked(False)
            self._rx_state = "idle"
            self._rx_buf.clear()

    @property
    def bus(self) -> int:
        """The CAN channel (bus number) the diagnostic dialogue runs on, as selected in the CAN box."""
        bus = self._bus_combo.currentData()
        return bus if bus is not None else DEFAULT_BUS

    def set_channels(self, buses: Iterable[int]) -> None:
        """Offer these CAN channels (bus numbers); the selection is kept if it is still offered."""
        self._buses = tuple(sorted(set(buses))) or (DEFAULT_BUS,)
        self._fill_bus_combo(self.bus)

    def _fill_bus_combo(self, wanted: int) -> None:
        combo = self._bus_combo
        combo.blockSignals(True)
        combo.clear()
        for bus in self._buses:
            combo.addItem(bus_label(bus), bus)
        combo.setCurrentIndex(max(combo.findData(wanted), 0))
        combo.blockSignals(False)

    @property
    def tx_id(self) -> int:
        """Physical request CAN ID as currently entered in the TX ID field."""
        return self._parse_id(self._tx_edit.text(), 0x7E0)

    @property
    def rx_id(self) -> int:
        """Response CAN ID as currently entered in the RX ID field."""
        return self._parse_id(self._rx_edit.text(), 0x7E8)

    def is_ready(self) -> bool:
        """True when CAN is connected/started so requests can actually be sent."""
        return self._send_btn.isEnabled()

    def has_seed_key_dll(self) -> bool:
        """True when a seed-key DLL is loaded (needed by SecurityAccess flows)."""
        return self._sk_dll is not None

    def cancel_request(self) -> None:
        """Abandon the request in flight (timers, ISO-TP TX/RX state, pending SID).

        Used by the Software Download page when the user stops a download or a
        step fails while a multi-frame request is still being transmitted.
        """
        self._timeout_timer.stop()
        self._tx_cf_timer.stop()
        self._clear_tx_state()
        self._rx_state = "idle"
        self._rx_buf.clear()
        self._pending_sid = None

    def send_pdu(
        self,
        pdu: bytes,
        expected_sid: Optional[int] = None,
        timeout_ms: Optional[int] = None,
        pending_timeout_ms: Optional[int] = None,
    ) -> bool:
        """Public API to send a UDS PDU through this panel transport.

        ``timeout_ms`` overrides the wait for the first response (default: the
        Timeout field, widened for big requests / ECU reset) and
        ``pending_timeout_ms`` the wait after each NRC 0x78 (default 5 s).
        """
        if not _CAN_OK:
            return False
        if not pdu:
            return False
        if not self._send_btn.isEnabled():
            return False

        self._tx_id  = self._parse_id(self._tx_edit.text(), 0x7E0)
        self._rx_id  = self._parse_id(self._rx_edit.text(), 0x7E8)
        self._ext_id = self._ext_cb.isChecked()
        self._pad    = self._parse_id(self._pad_edit.text(), 0xCC) & 0xFF

        sid = expected_sid if expected_sid is not None else pdu[0]
        self._pending_sid = sid
        if timeout_ms is not None:
            self._active_timeout_ms = max(1, int(timeout_ms))
        else:
            self._active_timeout_ms = self._compute_response_timeout_ms(pdu, sid)
        if pending_timeout_ms is not None:
            self._pending_timeout_ms = max(1, int(pending_timeout_ms))
        else:
            self._pending_timeout_ms = _PENDING_MIN_TIMEOUT_MS
        self._rx_state = "idle"
        self._rx_buf.clear()

        if not self._send_isotp_pdu(pdu):
            return False

        hex_str = self._format_pdu_for_log(pdu)
        self._log_line(f"→ Req  [{sid:02X}h]  {hex_str}", "info")
        self._timeout_timer.start(self._active_timeout_ms)
        return True

    def send_functional_pdu(self, pdu: bytes, tx_id: Optional[int] = None) -> bool:
        """Send a fire-and-forget functional UDS single-frame PDU (no response expected)."""
        if not _CAN_OK:
            return False
        if not pdu or len(pdu) > 7:
            return False
        if not self._send_btn.isEnabled():
            return False

        tx_id_use = tx_id if tx_id is not None else self._parse_id(self._tx_edit.text(), 0x7E0)
        ext_id = self._ext_cb.isChecked()
        pad = self._parse_id(self._pad_edit.text(), 0xCC) & 0xFF

        raw = bytearray([len(pdu)]) + bytearray(pdu)
        raw += bytearray([pad] * (8 - len(raw)))
        self.send_frame_requested.emit(can.Message(
            arbitration_id=tx_id_use,
            data=bytes(raw[:8]),
            is_extended_id=ext_id,
            channel=self.bus,
        ))
        return True

    def calculate_security_key(self, seed: bytes, seed_subfn: int) -> Optional[bytes]:
        """Return SecurityAccess key bytes computed by loaded DLL for a seed response."""
        if self._sk_dll is None:
            self._log_line("⚠  No DLL loaded for SecurityAccess key calculation", "warn")
            return None
        key_bytes = self._call_dll(self._sk_dll, seed, seed_subfn)
        if key_bytes is None:
            detail = f": {self._last_dll_error}" if self._last_dll_error else ""
            self._log_line(f"⚠  DLL failed to compute key{detail}", "error")
            return None
        key_hex = " ".join(f"{b:02X}" for b in key_bytes)
        self._key_edit.setText(key_hex)
        return key_bytes

    def on_frame_received(self, msg) -> None:
        """
        Called from the Qt main thread for every received CAN frame.
        Filters on _rx_id and drives the ISO-TP state machine.
        """
        if message_bus(msg) != self.bus:
            return                      # another CAN channel: not part of this dialogue

        self.raw_frame_received.emit(msg)

        data = bytes(msg.data)
        if not data:
            return

        pci        = data[0]
        frame_type = (pci >> 4) & 0xF

        # Some ECUs/networks emit FlowControl on an ID different from the final
        # UDS response ID. While TX is active, accept FC frames regardless of ID.
        if frame_type == 0x3 and self._tx_active:
            self._handle_flow_control(data)
            return

        if msg.arbitration_id != self._rx_id:
            return

        if frame_type == 0x0:       # ── Single Frame ─────────────────
            length = pci & 0x0F
            if length == 0 or length > 7:
                return
            pdu = data[1:1 + length]
            self._timeout_timer.stop()
            self._rx_state = "idle"
            self._handle_response(bytes(pdu))

        elif frame_type == 0x1:     # ── First Frame ──────────────────
            if len(data) < 2:
                return
            total = ((pci & 0x0F) << 8) | data[1]
            self._rx_state = "collecting"
            self._rx_total = total
            self._rx_buf   = bytearray(data[2:])   # first 6 payload bytes
            self._rx_seq   = 1
            self._send_fc()   # Flow Control: ClearToSend

        elif frame_type == 0x2:     # ── Consecutive Frame ────────────
            if self._rx_state != "collecting":
                return
            sn = pci & 0x0F
            if sn != self._rx_seq:
                self._rx_state = "idle"
                self._log_line(
                    f"✖  CF sequence error (got {sn}, expected {self._rx_seq})",
                    "error",
                )
                return
            self._rx_buf.extend(data[1:])
            # ISO-TP SN wraps 1..F,0,1..F,0...
            self._rx_seq = (self._rx_seq + 1) & 0x0F

            if len(self._rx_buf) >= self._rx_total:
                complete = bytes(self._rx_buf[:self._rx_total])
                self._rx_state = "idle"
                self._timeout_timer.stop()
                self._handle_response(complete)

    # ------------------------------------------------------------------
    # Response decoder
    # ------------------------------------------------------------------

    def _handle_response(self, pdu: bytes) -> None:
        if not pdu:
            return

        hex_str  = " ".join(f"{b:02X}" for b in pdu)
        resp_sid = pdu[0]
        req_sid = self._pending_sid

        if resp_sid == 0x7F:
            # Negative Response  7F <reqSID> <NRC>
            req_sid  = pdu[1] if len(pdu) > 1 else 0x00
            nrc_val  = pdu[2] if len(pdu) > 2 else 0x00
            nrc_name = _NRC.get(nrc_val, f"unknown ({nrc_val:02X}h)")

            if nrc_val == 0x78:
                # Response Pending — reset timeout and keep waiting
                # Give pending responses a wider safety window to avoid false timeouts
                # on slow operations (e.g., ECU reset/programming transitions).
                self._active_timeout_ms = max(self._active_timeout_ms, self._pending_timeout_ms)
                self._log_line(
                    f"← Rsp  [{req_sid:02X}h]  {hex_str}"
                    f"  ⏳ NRC 78h: {nrc_name} — waiting…",
                    "warn",
                )
                self._timeout_timer.start(self._active_timeout_ms)
                self.response_received.emit({
                    "pdu": pdu,
                    "positive": False,
                    "pending": True,
                    "request_sid": req_sid,
                    "response_sid": resp_sid,
                    "nrc": nrc_val,
                })
                return

            self._log_line(
                f"← Rsp  [{req_sid:02X}h]  {hex_str}"
                f"  ✖ NRC {nrc_val:02X}h: {nrc_name}",
                "error",
            )
            self.response_received.emit({
                "pdu": pdu,
                "positive": False,
                "pending": False,
                "request_sid": req_sid,
                "response_sid": resp_sid,
                "nrc": nrc_val,
            })
            self._pending_sid = None

        elif self._pending_sid is not None and resp_sid == self._pending_sid + _POS_OFFSET:
            # Positive response
            self._log_line(
                f"← Rsp  [{resp_sid:02X}h]  {hex_str}  ✔ OK",
                "ok",
            )
            # SecurityAccess positive seed response: 0x67 + odd sub-fn + seed bytes
            if resp_sid == 0x67 and len(pdu) >= 2:
                sub_fn = pdu[1]
                if sub_fn % 2 == 1:          # odd = seed response
                    seed_bytes = pdu[2:]
                    seed_hex = " ".join(f"{b:02X}" for b in seed_bytes)
                    self._seed_edit.setText(seed_hex)
                    self._log_line(
                        f"   Seed received: {seed_hex}  (level {sub_fn:02X}h)",
                        "warn",
                    )
                    self._last_sa_subfn = sub_fn
                    if self._auto_send_key_cb.isChecked() and self._sk_dll:
                        self._calc_and_send_key(seed_bytes, sub_fn)
            self.response_received.emit({
                "pdu": pdu,
                "positive": True,
                "pending": False,
                "request_sid": req_sid,
                "response_sid": resp_sid,
                "nrc": None,
            })
            self._pending_sid = None

        else:
            # Unexpected / unsolicited frame
            self._log_line(f"← Rsp  [{resp_sid:02X}h]  {hex_str}", "text")
            self.response_received.emit({
                "pdu": pdu,
                "positive": False,
                "pending": False,
                "request_sid": req_sid,
                "response_sid": resp_sid,
                "nrc": None,
            })

    # ------------------------------------------------------------------
    # Seed-Key DLL
    # ------------------------------------------------------------------

    def _on_browse_dll(self) -> None:
        settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
        last_dir = settings.value("last_dll_dir", "")
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Seed-Key Algorithm DLL", last_dir,
            "DLL files (*.dll);;All files (*.*)"
        )
        if not path:
            return
        self._load_dll(path)

    def _load_dll(self, path: str, persist: bool = True) -> None:
        dll_dir = os.path.dirname(os.path.abspath(path))
        settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
        self._dll_edit.setText(path)
        self._dll_status_lbl.setText("Loading DLL...")
        theme.styled(self._dll_status_lbl, "color:{warn}; font-size:8pt;")
        self._last_dll_error = ""

        dll: Optional[ctypes.CDLL] = None
        try:
            if os.name == "nt":
                arch_error = self._get_windows_dll_compatibility_error(path)
                if arch_error:
                    raise OSError(arch_error)
                add_dir = getattr(os, "add_dll_directory", None)
                if add_dir is not None and dll_dir:
                    with add_dir(dll_dir):
                        dll = self._load_windows_dll(path)
                else:
                    dll = self._load_windows_dll(path)
            else:
                dll = ctypes.CDLL(path)
        except OSError as exc:
            if settings.value("last_dll_path", "") == path:
                settings.remove("last_dll_path")
            self._dll_status_lbl.setText(f"⚠  Load failed: {exc}")
            theme.styled(self._dll_status_lbl, "color:{error}; font-size:8pt;")
            self._dll_unload_btn.setEnabled(False)
            self._log_line(f"⚠  DLL load failed: {exc}", "error")
            return
        except Exception as exc:
            if settings.value("last_dll_path", "") == path:
                settings.remove("last_dll_path")
            self._dll_status_lbl.setText(f"⚠  Load failed: {type(exc).__name__}: {exc}")
            theme.styled(self._dll_status_lbl, "color:{error}; font-size:8pt;")
            self._dll_unload_btn.setEnabled(False)
            self._log_line(f"⚠  DLL load failed: {type(exc).__name__}: {exc}", "error")
            return

        if dll is None:
            self._dll_status_lbl.setText("⚠  Load failed: DLL handle was not created")
            theme.styled(self._dll_status_lbl, "color:{error}; font-size:8pt;")
            self._dll_unload_btn.setEnabled(False)
            self._log_line("⚠  DLL load failed: DLL handle was not created", "error")
            return

        # Detect available function
        fn_name = self._detect_sk_function(dll)
        if fn_name is None:
            self._dll_status_lbl.setText(
                "⚠  No recognised seed-key function found.\n"
                "   Expected: GenerateKeyFromSeed  or  CalculateKey"
            )
            theme.styled(self._dll_status_lbl, "color:{error}; font-size:8pt;")
            return

        self._sk_dll      = dll
        self._sk_dll_path = path
        short = path.replace("\\", "/").split("/")[-1]
        self._dll_edit.setText(path)
        # Persist path so next session auto-restores it
        if persist:
            settings.setValue("last_dll_path", path)
        settings.setValue("last_dll_dir",  os.path.dirname(path))
        self._dll_status_lbl.setText(f"✔  Loaded: {short}  (fn: {fn_name})")
        theme.styled(self._dll_status_lbl, "color:{ok}; font-size:8pt;")
        self._dll_unload_btn.setEnabled(True)
        self._log_line(f"🔗 Seed-key DLL loaded: {short}  [{fn_name}]", "ok")

    @staticmethod
    def _load_windows_dll(path: str) -> ctypes.CDLL:
        win_dll_cls = UDSPanel._native_ctypes_loader("WinDLL")
        cdll_cls = UDSPanel._native_ctypes_loader("CDLL")
        # Preferred path: matches known-working usage for this seed-key DLL.
        try:
            return win_dll_cls(path)
        except Exception as direct_error:
            pass

        kernel32 = win_dll_cls("kernel32", use_last_error=True)
        kernel32.LoadLibraryExW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
        kernel32.LoadLibraryExW.restype = ctypes.c_void_p
        handle = kernel32.LoadLibraryExW(path, None, _LOAD_WITH_ALTERED_SEARCH_PATH)
        if not handle:
            last_error = ctypes.get_last_error()
            if last_error:
                raise ctypes.WinError(last_error)
            raise OSError(f"LoadLibraryExW failed for: {path}")

        try:
            return cdll_cls(None, handle=handle)
        except Exception:
            # Some environments reject attaching by handle; retry by full path.
            return cdll_cls(path)

    @staticmethod
    def _native_ctypes_loader(name: str):
        """Return original ctypes loader class when PyInstaller monkey-patches ctypes."""
        cls = getattr(ctypes, name)
        module_name = str(getattr(cls, "__module__", "") or "")
        if module_name.endswith("pyimod03_ctypes") and len(getattr(cls, "__mro__", ())) > 1:
            return cls.__mro__[1]
        return cls

    @staticmethod
    def _get_windows_dll_compatibility_error(path: str) -> Optional[str]:
        machine = UDSPanel._read_pe_machine(path)
        if machine is None:
            return None

        process_bits = struct.calcsize("P") * 8
        if machine == _PE_MACHINE_I386 and process_bits == 64:
            return (
                "Selected DLL is 32-bit, but this CAN_Tool build is 64-bit. "
                "Use a 64-bit DLL or rebuild CAN_Tool with 32-bit Python."
            )
        if machine == _PE_MACHINE_AMD64 and process_bits == 32:
            return (
                "Selected DLL is 64-bit, but this CAN_Tool build is 32-bit. "
                "Use a 32-bit DLL or rebuild CAN_Tool with 64-bit Python."
            )
        return None

    @staticmethod
    def _read_pe_machine(path: str) -> Optional[int]:
        try:
            with open(path, "rb") as stream:
                dos_header = stream.read(64)
                if len(dos_header) < 64 or dos_header[:2] != b"MZ":
                    return None
                pe_offset = int.from_bytes(dos_header[60:64], "little")
                stream.seek(pe_offset)
                pe_header = stream.read(6)
                if len(pe_header) < 6 or pe_header[:4] != b"PE\x00\x00":
                    return None
                return int.from_bytes(pe_header[4:6], "little")
        except OSError:
            return None

    def _on_unload_dll(self) -> None:
        self._sk_dll      = None
        self._sk_dll_path = ""
        self._last_dll_error = ""
        self._dll_edit.clear()
        settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
        settings.remove("last_dll_path")
        self._dll_status_lbl.setText("No DLL loaded")
        theme.styled(self._dll_status_lbl, "color:{text_dim}; font-size:8pt;")
        self._dll_unload_btn.setEnabled(False)
        self._log_line("Seed-key DLL unloaded", "text_dim")

    @staticmethod
    def _detect_sk_function(dll: ctypes.CDLL) -> Optional[str]:
        """Return the name of the seed-key function found in the DLL, or None."""
        for name in ("GenerateKeyEx",      "generateKeyEx",
                     "GenerateKeyFromSeed", "generateKeyFromSeed",
                     "CalculateKey",        "calculateKey",
                     "CalcKey",             "calcKey"):
            try:
                getattr(dll, name)
                return name
            except AttributeError:
                pass
        return None

    def _on_calc_key(self) -> None:
        """Calculate key from the seed in the seed field using the loaded DLL."""
        seed_bytes = self._parse_hex(self._seed_edit.text())
        if seed_bytes is None or not seed_bytes:
            self._log_line("⚠  Enter seed bytes first", "warn")
            return
        if self._sk_dll is None:
            self._log_line("⚠  No DLL loaded", "warn")
            return
        sub_fn = self._last_sa_subfn if self._last_sa_subfn else 0x01
        self._calc_and_send_key(bytes(seed_bytes), sub_fn, send=False)

    def _on_send_key(self) -> None:
        """Send the key that is currently shown in the key field."""
        key_bytes = self._parse_hex(self._key_edit.text())
        if key_bytes is None or not key_bytes:
            self._log_line("⚠  No key to send — calculate first", "warn")
            return
        sub_fn = self._last_sa_subfn if self._last_sa_subfn else 0x01
        key_subfn = sub_fn + 1          # even sub-function = send key
        pdu = bytes([0x27, key_subfn]) + bytes(key_bytes)
        self._pending_sid = 0x27
        self._rx_state = "idle"
        self._rx_buf.clear()
        if not self._send_isotp_pdu(pdu):
            self._log_line("⚠  Failed to send key (ISO-TP encode error)", "warn")
            return
        hex_str = " ".join(f"{b:02X}" for b in pdu)
        self._log_line(f"→ Key   [27h]  {hex_str}", "info")
        self._timeout_timer.start(self._timeout_spin.value())

    def _calc_and_send_key(
        self, seed_bytes: bytes, seed_subfn: int, send: bool = True
    ) -> None:
        """Call the DLL to compute the key, update the key field, optionally send."""
        if self._sk_dll is None:
            return
        key_bytes = self._call_dll(self._sk_dll, seed_bytes, seed_subfn)
        if key_bytes is None:
            detail = f": {self._last_dll_error}" if self._last_dll_error else ""
            self._log_line(f"⚠  DLL returned an error computing key{detail}", "error")
            return
        key_hex = " ".join(f"{b:02X}" for b in key_bytes)
        self._key_edit.setText(key_hex)
        self._log_line(f"   Key calculated:  {key_hex}", "warn")
        if send:
            self._on_send_key()

    def _call_dll(
        self, dll: ctypes.CDLL, seed: bytes, security_level: int
    ) -> Optional[bytes]:
        """
        Try calling the DLL with the AUTOSAR GenerateKeyFromSeed interface,
        falling back to simpler variants.  Returns key bytes or None on error.
        """
        self._last_dll_error = ""
        key_buf  = (ctypes.c_ubyte * 64)()
        key_len  = ctypes.c_uint(0)
        seed_arr = (ctypes.c_ubyte * len(seed))(*seed)

        # --- Preferred for SeedKey_Chrysler_SLP1.dll: GenerateKeyEx ---
        for fn_name in ("GenerateKeyEx", "generateKeyEx"):
            try:
                fn = getattr(dll, fn_name)
                fn.restype = ctypes.c_int
                fn.argtypes = [
                    ctypes.POINTER(ctypes.c_ubyte),
                    ctypes.c_uint,
                    ctypes.c_uint,
                    ctypes.c_char_p,
                    ctypes.POINTER(ctypes.c_ubyte),
                    ctypes.c_uint,
                    ctypes.POINTER(ctypes.c_uint),
                ]

                seed_buf = (ctypes.c_ubyte * len(seed)).from_buffer_copy(seed)
                seed_ptr = ctypes.cast(seed_buf, ctypes.POINTER(ctypes.c_ubyte))
                key_ptr = ctypes.cast(key_buf, ctypes.POINTER(ctypes.c_ubyte))

                ret = fn(
                    seed_ptr,
                    ctypes.c_uint(len(seed)),
                    ctypes.c_uint(security_level),
                    ctypes.c_char_p(b""),
                    key_ptr,
                    ctypes.c_uint(ctypes.sizeof(key_buf)),
                    ctypes.byref(key_len),
                )
                if key_len.value > 0:
                    return bytes(key_buf[:key_len.value])
                self._last_dll_error = (
                    f"{fn_name} returned ret={ret}, key_len={key_len.value}, "
                    f"seed_len={len(seed)}, level=0x{security_level:02X}"
                )
            except AttributeError:
                pass
            except OSError as exc:
                self._last_dll_error = f"{fn_name} OSError: {exc}"
            except Exception as exc:
                self._last_dll_error = f"{fn_name} {type(exc).__name__}: {exc}"

        # --- AUTOSAR standard: GenerateKeyFromSeed ---
        for fn_name in ("GenerateKeyFromSeed", "generateKeyFromSeed"):
            try:
                fn = getattr(dll, fn_name)
                fn.restype  = ctypes.c_int
                fn.argtypes = [
                    ctypes.POINTER(ctypes.c_ubyte),  # seed
                    ctypes.c_uint,                   # seed length
                    ctypes.c_uint,                   # security level
                    ctypes.c_char_p,                 # variant (NULL)
                    ctypes.POINTER(ctypes.c_ubyte),  # key out
                    ctypes.c_uint,                   # max key length
                    ctypes.POINTER(ctypes.c_uint),   # actual key length out
                ]
                ret = fn(
                    seed_arr, len(seed),
                    security_level,
                    b"",
                    key_buf, ctypes.sizeof(key_buf),
                    ctypes.byref(key_len),
                )
                if key_len.value > 0:
                    return bytes(key_buf[:key_len.value])
                self._last_dll_error = (
                    f"{fn_name} returned ret={ret}, key_len={key_len.value}, "
                    f"seed_len={len(seed)}, level=0x{security_level:02X}"
                )
                return None
            except AttributeError:
                pass
            except OSError as exc:
                self._last_dll_error = f"{fn_name} OSError: {exc}"
            except Exception as exc:
                self._last_dll_error = f"{fn_name} {type(exc).__name__}: {exc}"

        # --- Simple variant: CalculateKey / CalcKey (DWORD seed -> DWORD key) ---
        for fn_name in ("CalculateKey", "calculateKey", "CalcKey", "calcKey"):
            try:
                fn = getattr(dll, fn_name)
                fn.restype  = ctypes.c_ulong
                fn.argtypes = [ctypes.c_ulong]
                seed_val = int.from_bytes(seed[:4], "big")
                key_val  = fn(seed_val)
                key_size = max(len(seed), 4)
                return key_val.to_bytes(key_size, "big")
            except AttributeError:
                pass
            except OSError as exc:
                self._last_dll_error = f"{fn_name} OSError: {exc}"
            except Exception as exc:
                self._last_dll_error = f"{fn_name} {type(exc).__name__}: {exc}"

        return None

    # ------------------------------------------------------------------
    # ISO-TP helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _format_pdu_for_log(pdu: bytes, max_bytes: int = 64) -> str:
        if len(pdu) <= max_bytes:
            return " ".join(f"{b:02X}" for b in pdu)
        prefix = " ".join(f"{b:02X}" for b in pdu[:max_bytes])
        return f"{prefix} ...({len(pdu)} bytes)"

    def _clear_tx_state(self) -> None:
        self._tx_active = False
        self._tx_wait_fc = False
        self._tx_cf_frames = []
        self._tx_cf_index = 0
        self._tx_fc_block_size = 0
        self._tx_cf_sent_in_block = 0
        self._tx_stmin_ms = 0

    @staticmethod
    def _stmin_to_ms(stmin_raw: int) -> int:
        if 0x00 <= stmin_raw <= 0x7F:
            return int(stmin_raw)
        if 0xF1 <= stmin_raw <= 0xF9:
            # 100..900 us -> schedule as 1 ms in Qt timer granularity
            return 1
        return 0

    def _send_can_raw(self, raw: bytes) -> None:
        self.send_frame_requested.emit(can.Message(
            arbitration_id=self._tx_id,
            data=bytes(raw[:8]),
            is_extended_id=self._ext_id,
            channel=self.bus,
        ))
        # Keep request timeout alive while a long multi-frame TX is ongoing.
        if self._pending_sid is not None:
            self._timeout_timer.start(self._active_timeout_ms)

    def _send_isotp_pdu(self, pdu: bytes) -> bool:
        if not _CAN_OK:
            return False
        if not pdu:
            return False

        self._tx_cf_timer.stop()
        self._clear_tx_state()

        length = len(pdu)
        if length <= 7:
            raw = bytearray([length]) + bytearray(pdu)
            raw += bytearray([self._pad] * (8 - len(raw)))
            self._send_can_raw(bytes(raw))
            return True

        cf_frames: List[bytes] = []
        sn = 1
        offset = 6
        while offset < length:
            chunk = pdu[offset:offset + 7]
            raw_cf = bytearray([0x20 | (sn & 0x0F)]) + bytearray(chunk)
            raw_cf += bytearray([self._pad] * (8 - len(raw_cf)))
            cf_frames.append(bytes(raw_cf[:8]))
            offset += 7
            # ISO-TP SN wraps 1..F,0,1..F,0...
            sn = (sn + 1) & 0x0F

        # Arm TX state before sending FF to avoid missing very-early FC from ECU.
        self._tx_active = True
        self._tx_wait_fc = True
        self._tx_cf_frames = cf_frames
        self._tx_cf_index = 0
        self._tx_fc_block_size = 0
        self._tx_cf_sent_in_block = 0
        self._tx_stmin_ms = 0

        ff_header = bytearray([(0x10 | ((length >> 8) & 0x0F)), length & 0xFF])
        raw_ff = bytes(ff_header) + bytes(pdu[:6])
        self._send_can_raw(raw_ff)
        return True

    def _handle_flow_control(self, data: bytes) -> None:
        if not self._tx_active:
            return
        if len(data) < 3:
            return

        # FC from ECU means link is active; refresh timeout guard.
        if self._pending_sid is not None:
            self._timeout_timer.start(self._active_timeout_ms)

        fs = data[0] & 0x0F
        if fs == 0x00:
            self._tx_wait_fc = False
            self._tx_fc_block_size = data[1]
            self._tx_cf_sent_in_block = 0
            self._tx_stmin_ms = self._stmin_to_ms(data[2])
            self._send_next_cf()
            return

        if fs == 0x01:
            # Wait frame: keep waiting for a new FC(CTS)
            if self._pending_sid is not None:
                self._timeout_timer.start(self._active_timeout_ms)
            return

        # Overflow/abort or unknown flow status
        self._log_line("✖  ECU FlowControl overflow/abort during TX", "error")
        self._tx_cf_timer.stop()
        self._clear_tx_state()

    def _send_next_cf(self) -> None:
        if not self._tx_active or self._tx_wait_fc:
            return

        if self._tx_cf_index >= len(self._tx_cf_frames):
            self._tx_cf_timer.stop()
            self._clear_tx_state()
            return

        if self._tx_fc_block_size > 0 and self._tx_cf_sent_in_block >= self._tx_fc_block_size:
            self._tx_wait_fc = True
            self._tx_cf_sent_in_block = 0
            return

        self._send_can_raw(self._tx_cf_frames[self._tx_cf_index])
        self._tx_cf_index += 1
        self._tx_cf_sent_in_block += 1

        if self._tx_cf_index >= len(self._tx_cf_frames):
            self._tx_cf_timer.stop()
            self._clear_tx_state()
            return

        if self._tx_fc_block_size > 0 and self._tx_cf_sent_in_block >= self._tx_fc_block_size:
            self._tx_wait_fc = True
            self._tx_cf_sent_in_block = 0
            return

        self._tx_cf_timer.start(max(0, self._tx_stmin_ms))

    def _isotp_encode(self, pdu: bytes) -> list:
        """Return a list of can.Message frames for the given UDS PDU."""
        if not _CAN_OK:
            return []

        length = len(pdu)
        pad    = self._pad
        frames = []

        if length <= 7:
            # Single Frame: [0x0N | b0 b1 … bN | pad…]
            raw = bytearray([length]) + bytearray(pdu)
            raw += bytearray([pad] * (8 - len(raw)))
            frames.append(can.Message(
                arbitration_id=self._tx_id,
                data=bytes(raw),
                is_extended_id=self._ext_id,
                channel=self.bus,
            ))
        else:
            # First Frame: [0x1X 0xNN b0..b5]
            ff_header = bytearray([(0x10 | ((length >> 8) & 0x0F)), length & 0xFF])
            raw_ff = bytes(ff_header) + bytes(pdu[:6])
            frames.append(can.Message(
                arbitration_id=self._tx_id,
                data=raw_ff,
                is_extended_id=self._ext_id,
                channel=self.bus,
            ))
            # Consecutive Frames: [0x2N | b0..b6 | pad…]
            sn = 1
            offset = 6
            while offset < length:
                chunk  = pdu[offset:offset + 7]
                raw_cf = bytearray([0x20 | (sn & 0x0F)]) + bytearray(chunk)
                raw_cf += bytearray([pad] * (8 - len(raw_cf)))
                frames.append(can.Message(
                    arbitration_id=self._tx_id,
                    data=bytes(raw_cf[:8]),
                    is_extended_id=self._ext_id,
                    channel=self.bus,
                ))
                offset += 7
                sn = (sn % 0xF) + 1

        return frames

    def _send_fc(self) -> None:
        """Transmit an ISO-TP Flow Control frame (ClearToSend, blockSize=0, STmin=0)."""
        if not _CAN_OK:
            return
        pad = self._pad
        raw = bytearray([0x30, 0x00, 0x00]) + bytearray([pad] * 5)
        self.send_frame_requested.emit(can.Message(
            arbitration_id=self._tx_id,
            data=bytes(raw),
            is_extended_id=self._ext_id,
            channel=self.bus,
        ))

    def _send_tester_present(self) -> None:
        """Send TesterPresent (3E 80 — suppressPositiveResponse)."""
        if not _CAN_OK:
            return
        pad = self._pad
        self._tx_id  = self._parse_id(self._tx_edit.text(), 0x7E0)
        self._ext_id = self._ext_cb.isChecked()
        self._pad    = self._parse_id(self._pad_edit.text(), 0xCC) & 0xFF
        raw = bytearray([0x02, 0x3E, 0x80]) + bytearray([self._pad] * 5)
        self.send_frame_requested.emit(can.Message(
            arbitration_id=self._tx_id,
            data=bytes(raw),
            is_extended_id=self._ext_id,
            channel=self.bus,
        ))

    # ------------------------------------------------------------------
    # Settings persistence
    # ------------------------------------------------------------------

    def _restore_settings(self) -> None:
        """Restore TX/RX IDs from QSettings."""
        settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)
        tx = settings.value("uds_tx_id", "")
        rx = settings.value("uds_rx_id", "")
        if tx:
            self._tx_edit.setText(str(tx))
        if rx:
            self._rx_edit.setText(str(rx))

    # ------------------------------------------------------------------
    # Log
    # ------------------------------------------------------------------

    def _log_line(self, text: str, color: str = "text") -> None:
        """Append a timestamped line; ``color`` is a theme token name (resolved now) or a literal colour."""
        ts   = time.strftime("%H:%M:%S")
        try:
            color = theme.c(color)
        except KeyError:
            pass
        html = (
            f'<span style="color:{theme.c("text_faint")};">[{ts}]</span>&nbsp;'
            f'<span style="color:{color};">{text}</span>'
        )
        self._log.append(html)
        self._log.moveCursor(QTextCursor.End)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_hex(text: str) -> Optional[List[int]]:
        """
        Parse a space-separated or continuous hex string into a list of ints.
        Returns None on parse error.
        """
        text = text.strip().replace(" ", "")
        if not text:
            return []
        if len(text) % 2 != 0:
            text = "0" + text
        try:
            return [int(text[i:i + 2], 16) for i in range(0, len(text), 2)]
        except ValueError:
            return None

    @staticmethod
    def _parse_id(text: str, default: int) -> int:
        try:
            return int(text.strip(), 16)
        except ValueError:
            return default
