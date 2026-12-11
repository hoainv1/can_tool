"""
SendPanel — widget for composing and transmitting CAN frames.

Features
--------
* Multiple configurable transmit rows (add / remove)
* Each row: ID (hex), Extended (29-bit), DLC, Data (hex string), Period (ms), CAN channel (CAN1 ... CAN4)
* Per-row Send Once and Start/Stop periodic buttons
* Master Stop All
* DBC signal editor: select a row whose ID matches a DBC message to edit
  individual signal values; data bytes are repacked automatically
"""
from __future__ import annotations
import weakref
from typing import Any, Dict, Iterable, List, Optional, Tuple

from PyQt5.QtWidgets import (
    QWidget, QGroupBox, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QCheckBox, QComboBox, QAbstractItemView,
    QTableWidget, QTableWidgetItem, QHeaderView, QSplitter,
)
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QFont

from core.channels import DEFAULT_BUS, bus_label
from ui import theme

try:
    import can
    PYTHON_CAN_AVAILABLE = True
except ImportError:
    PYTHON_CAN_AVAILABLE = False

# Transmit table columns
_COL_NAME   = 0
_COL_ID     = 1
_COL_EXT    = 2
_COL_DLC    = 3
_COL_DATA   = 4
_COL_PERIOD = 5
_COL_CH     = 6
_COL_ONCE   = 7
_COL_TOGGLE = 8
_NUM_COLS   = 9

_HEADERS    = ["Message Name", "ID (hex)", "Ext", "DLC", "Data (hex)", "Period (ms)",
               "CAN", "Send Once", "Periodic"]
_COL_WIDTHS = [110, 72, 38, 38, 210, 82, 92, 80, 72]

# Rows pre-loaded into the transmit table: (name, id, dlc, data bytes; None = all zero)
_DEFAULT_MESSAGES = [
    ("NM_TGW",  0x43F, 8, "FF FF 3F FF 00 00 00 FF"),
    ("TGW_A1",  0x302, 8, "00 02 00 00 00 00 00 00"),
    ("TGW_3I",  0x32F, 3, None),
    ("CBC_I2",  0x2FA, 8, None),
]

# Signal editor columns
_SCOL_NAME  = 0
_SCOL_VALUE = 1
_SCOL_DESC  = 2
_SCOL_UNIT  = 3
_SCOL_RANGE = 4
_SNUM_COLS  = 5

# Stylesheet templates (see ui.theme): a periodic-send button that is running, and the
# "not a number" background of a signal value cell (a QBrush, built by _err_brush()).
_STYLE_RUNNING = (
    "background-color:{error_bg}; color:{error}; border:1px solid {error_border}; font-weight:bold;"
)


def _err_brush() -> QBrush:
    return QBrush(theme.qcolor("error_bg"))


class SendPanel(QWidget):
    """Emits `send_requested` with a `can.Message` for each frame to transmit."""

    send_requested = pyqtSignal(object)   # can.Message

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._timers: Dict[QPushButton, QTimer] = {}
        self._panel_enabled: bool = False
        self._buses: Tuple[int, ...] = (DEFAULT_BUS,)   # the CAN channels a row can be sent on
        self._dbc = None          # DBCHandler, set via set_dbc()
        self._updating: bool = False   # re-entrancy guard for itemChanged loops
        self._build_ui()
        self.set_enabled(False)
        # cell backgrounds are set at run time, so they must follow a theme change
        ref = weakref.ref(self)

        def _on_theme_change() -> None:
            panel = ref()
            if panel is not None:
                panel._restyle_cells()
        theme.on_change(_on_theme_change)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(4, 2, 4, 2)
        root.setSpacing(4)

        # ── Transmit table ────────────────────────────────────────────
        tx_grp = QGroupBox("Transmit CAN Messages")
        tx_vbox = QVBoxLayout(tx_grp)
        tx_vbox.setSpacing(4)
        tx_vbox.setContentsMargins(6, 6, 6, 6)

        self._table = QTableWidget(0, _NUM_COLS)
        self._table.setHorizontalHeaderLabels(_HEADERS)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SingleSelection)
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._table.horizontalHeader().setStretchLastSection(False)
        self._table.verticalHeader().setDefaultSectionSize(30)
        self._table.setFont(QFont("Courier New", 9))
        self._table.setMinimumHeight(80)
        for col, w in enumerate(_COL_WIDTHS):
            self._table.setColumnWidth(col, w)
        self._fit_button_columns()
        self._table.currentCellChanged.connect(self._on_tx_row_changed)
        self._table.itemChanged.connect(self._on_tx_item_changed)
        tx_vbox.addWidget(self._table)

        btn_row = QHBoxLayout()
        self._add_btn = QPushButton("+ Add Row")
        self._add_btn.setMinimumWidth(88)
        self._add_btn.clicked.connect(self._on_add_row)
        btn_row.addWidget(self._add_btn)

        self._remove_btn = QPushButton("− Remove")
        self._remove_btn.setMinimumWidth(80)
        self._remove_btn.clicked.connect(self._on_remove_row)
        btn_row.addWidget(self._remove_btn)

        btn_row.addStretch()

        self._stop_all_btn = QPushButton("Stop All")
        self._stop_all_btn.setMinimumWidth(72)
        self._stop_all_btn.clicked.connect(self.stop_periodic)
        btn_row.addWidget(self._stop_all_btn)

        tx_vbox.addLayout(btn_row)
        # Draggable splitter between Transmit and Signal Editor
        self._split = QSplitter(Qt.Vertical)
        self._split.setChildrenCollapsible(False)
        self._split.addWidget(tx_grp)
        root.addWidget(self._split)

        # ── Signal editor ─────────────────────────────────────────────
        self._sig_grp = QGroupBox("Signal Editor")
        sig_vbox = QVBoxLayout(self._sig_grp)
        sig_vbox.setSpacing(4)
        sig_vbox.setContentsMargins(6, 6, 6, 6)

        self._sig_label = QLabel("Select a transmit row whose ID matches a DBC message.")
        theme.styled(self._sig_label, "color:{text_dim}; font-size:9px;")
        sig_vbox.addWidget(self._sig_label)

        self._sig_table = QTableWidget(0, _SNUM_COLS)
        self._sig_table.setHorizontalHeaderLabels(["Signal", "Value", "Value Name", "Unit", "Range"])
        self._sig_table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._sig_table.horizontalHeader().setStretchLastSection(True)
        self._sig_table.verticalHeader().setDefaultSectionSize(24)
        self._sig_table.setFont(QFont("Courier New", 9))
        self._sig_table.setColumnWidth(_SCOL_NAME,  160)
        self._sig_table.setColumnWidth(_SCOL_VALUE,  80)
        self._sig_table.setColumnWidth(_SCOL_DESC,  150)
        self._sig_table.setColumnWidth(_SCOL_UNIT,   50)
        self._sig_table.setMinimumHeight(80)
        self._sig_table.itemChanged.connect(self._on_sig_value_changed)
        sig_vbox.addWidget(self._sig_table)

        self._split.addWidget(self._sig_grp)
        self._split.setSizes([200, 180])

        for name, msg_id, dlc, data in _DEFAULT_MESSAGES:
            self._add_row_data(msg_id=msg_id, dlc=dlc,
                               data=data or " ".join(["00"] * dlc), name=name)

    # ------------------------------------------------------------------
    # Row management
    # ------------------------------------------------------------------

    def _fit_button_columns(self) -> None:
        """Width of the Send Once / Start columns: the label of the button (it changes to Stop) plus its
        padding and margin, so the text fits whatever the font size / DPI is."""
        metrics = self._table.fontMetrics()
        for col, label in ((_COL_ONCE, "Send Once"), (_COL_TOGGLE, "Start")):
            wanted = metrics.horizontalAdvance(label) + 2 * 6 + 2 * 6 + 14      # padding + margin + slack
            self._table.setColumnWidth(col, max(self._table.columnWidth(col), wanted))

    def _make_channel_combo(self, bus: Optional[int]) -> QComboBox:
        combo = QComboBox()
        combo.setProperty("compact", True)
        combo.setToolTip("CAN channel this message is sent on.\n"
                         "Channels are assigned to hardware in CAN > Connect…")
        self._fill_channel_combo(combo, bus)
        return combo

    def _fill_channel_combo(self, combo: QComboBox, wanted: Optional[int]) -> None:
        """List the channels in ``self._buses`` and select ``wanted`` (the first one if it is not there)."""
        combo.blockSignals(True)
        combo.clear()
        for bus in self._buses:
            combo.addItem(bus_label(bus), bus)
        combo.setCurrentIndex(max(combo.findData(wanted), 0))
        combo.blockSignals(False)

    def _add_row_data(self, msg_id: int = 0x123, dlc: int = 8,
                      data: str = "00 00 00 00 00 00 00 00",
                      period: int = 100, ext: bool = False, name: str = "",
                      bus: Optional[int] = None) -> None:
        self._updating = True
        row = self._table.rowCount()
        self._table.insertRow(row)

        def _cell(text: str, align=Qt.AlignCenter) -> QTableWidgetItem:
            item = QTableWidgetItem(text)
            item.setTextAlignment(align)
            return item

        self._table.setItem(row, _COL_NAME,   _cell(name, Qt.AlignLeft | Qt.AlignVCenter))
        self._table.setItem(row, _COL_ID,     _cell(f"{msg_id:03X}"))
        self._table.setItem(row, _COL_DLC,    _cell(str(dlc)))
        self._table.setItem(row, _COL_DATA,   _cell(data, Qt.AlignLeft | Qt.AlignVCenter))
        self._table.setItem(row, _COL_PERIOD, _cell(str(period)))

        ext_cb = QCheckBox()
        ext_cb.setChecked(ext)
        ext_wrap = QWidget()
        lay = QHBoxLayout(ext_wrap)
        lay.addWidget(ext_cb)
        lay.setAlignment(Qt.AlignCenter)
        lay.setContentsMargins(0, 0, 0, 0)
        self._table.setCellWidget(row, _COL_EXT, ext_wrap)
        self._table.setCellWidget(row, _COL_CH, self._make_channel_combo(bus))

        once_btn = QPushButton("Send Once")
        once_btn.setProperty("compact", True)
        once_btn.setEnabled(self._panel_enabled)
        once_btn.clicked.connect(self._on_send_once_clicked)
        self._table.setCellWidget(row, _COL_ONCE, once_btn)

        toggle_btn = QPushButton("Start")
        toggle_btn.setProperty("compact", True)
        toggle_btn.setEnabled(self._panel_enabled)
        toggle_btn.clicked.connect(self._on_toggle_clicked)
        self._table.setCellWidget(row, _COL_TOGGLE, toggle_btn)
        self._updating = False

    def _on_add_row(self) -> None:
        self._add_row_data()

    def _on_remove_row(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            row = self._table.rowCount() - 1
        if row < 0:
            return
        toggle_btn = self._table.cellWidget(row, _COL_TOGGLE)
        if toggle_btn in self._timers:
            self._stop_timer_for(toggle_btn)
        self._table.removeRow(row)
        self._clear_sig_editor()

    def _row_of(self, btn: QWidget, col: int) -> int:
        for r in range(self._table.rowCount()):
            if self._table.cellWidget(r, col) is btn:
                return r
        return -1

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _on_send_once_clicked(self) -> None:
        row = self._row_of(self.sender(), _COL_ONCE)
        if row >= 0:
            self._emit_row(row)

    def _on_toggle_clicked(self) -> None:
        btn: QPushButton = self.sender()
        if btn in self._timers:
            self._stop_timer_for(btn)
        else:
            row = self._row_of(btn, _COL_TOGGLE)
            if row < 0:
                return
            period_ms = self._get_period(row)
            timer = QTimer(self)
            timer.setInterval(period_ms)
            timer.timeout.connect(lambda: self._emit_row(self._row_of(btn, _COL_TOGGLE)))
            timer.start()
            self._timers[btn] = timer
            btn.setText("Stop")
            theme.styled(btn, _STYLE_RUNNING)

    def _stop_timer_for(self, btn: QPushButton) -> None:
        timer = self._timers.pop(btn, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        btn.setText("Start")
        theme.styled(btn, "")

    def _emit_row(self, row: int) -> None:
        msg = self._build_message(row)
        if msg is not None:
            self.send_requested.emit(msg)

    def _on_tx_row_changed(self, cur_row: int, _cur_col: int,
                            _prev_row: int, _prev_col: int) -> None:
        self._refresh_sig_editor(cur_row)

    def _on_tx_item_changed(self, item: QTableWidgetItem) -> None:
        """When Data (hex) is edited manually, decode and refresh signal values."""
        if self._updating or item.column() != _COL_DATA:
            return
        row = item.row()
        if row == self._table.currentRow():
            self._refresh_sig_editor(row)

    # ------------------------------------------------------------------
    # Signal editor
    # ------------------------------------------------------------------

    def _refresh_sig_editor(self, tx_row: int) -> None:
        """Populate signal editor for the given transmit row if DBC matches."""
        if self._updating:
            return
        if self._dbc is None or not self._dbc.is_loaded() or tx_row < 0:
            self._clear_sig_editor()
            return

        msg_id = self._get_row_id(tx_row)
        if msg_id is None:
            self._clear_sig_editor()
            return

        dbc_msg = self._dbc.get_message(msg_id)
        if dbc_msg is None:
            self._clear_sig_editor()
            return

        data_bytes = self._get_row_data_bytes(tx_row)
        decoded: Dict[str, Any] = {}
        if data_bytes:
            decoded = self._dbc.decode(msg_id, data_bytes) or {}

        self._updating = True
        try:
            self._sig_table.setRowCount(0)
            self._sig_label.setText(
                f"{dbc_msg.name}  (0x{msg_id:03X}) \u2014 edit values to repack data"
            )

            for sig in sorted(dbc_msg.signals, key=lambda s: s.name):
                r = self._sig_table.rowCount()
                self._sig_table.insertRow(r)

                name_item = QTableWidgetItem(sig.name)
                name_item.setFlags(name_item.flags() & ~Qt.ItemIsEditable)
                name_item.setData(Qt.UserRole, sig.name)
                self._sig_table.setItem(r, _SCOL_NAME, name_item)

                raw_val = decoded.get(sig.name)
                if raw_val is None:
                    init = sig.initial
                    raw_val = init if isinstance(init, (int, float)) else 0
                if not isinstance(raw_val, (int, float)):
                    raw_val = 0
                val_str = f"{raw_val:.6g}" if isinstance(raw_val, float) else str(raw_val)
                val_item = QTableWidgetItem(val_str)
                val_item.setTextAlignment(Qt.AlignCenter)
                self._sig_table.setItem(r, _SCOL_VALUE, val_item)

                desc_item = QTableWidgetItem(self._value_name(sig, raw_val))
                desc_item.setFlags(desc_item.flags() & ~Qt.ItemIsEditable)
                self._sig_table.setItem(r, _SCOL_DESC, desc_item)

                unit_item = QTableWidgetItem(sig.unit or "")
                unit_item.setFlags(unit_item.flags() & ~Qt.ItemIsEditable)
                unit_item.setTextAlignment(Qt.AlignCenter)
                self._sig_table.setItem(r, _SCOL_UNIT, unit_item)

                rng_str = self._signal_range_text(sig)
                rng_item = QTableWidgetItem(rng_str)
                rng_item.setFlags(rng_item.flags() & ~Qt.ItemIsEditable)
                rng_item.setTextAlignment(Qt.AlignCenter)
                self._sig_table.setItem(r, _SCOL_RANGE, rng_item)
        finally:
            self._updating = False

    def _restyle_cells(self) -> None:
        """Re-colour the signal value cells that currently hold invalid text (theme changed)."""
        try:
            for r in range(self._sig_table.rowCount()):
                item = self._sig_table.item(r, _SCOL_VALUE)
                if item is None:
                    continue
                try:
                    float(item.text().strip())
                except ValueError:
                    item.setBackground(_err_brush())
        except RuntimeError:      # the widget's C++ object is already gone
            pass

    def _clear_sig_editor(self) -> None:
        self._updating = True
        self._sig_table.setRowCount(0)
        self._sig_label.setText("Select a transmit row whose ID matches a DBC message.")
        self._updating = False

    def _on_sig_value_changed(self, item: QTableWidgetItem) -> None:
        """Repack CAN data bytes when a signal value is edited."""
        if self._updating or item.column() != _SCOL_VALUE:
            return

        # Identify the changed signal and validate the new value first.
        name_it = self._sig_table.item(item.row(), _SCOL_NAME)
        if name_it is None:
            return
        changed_sig_name = name_it.data(Qt.UserRole)
        try:
            new_val = float(item.text().strip())
            item.setBackground(QBrush())
        except ValueError:
            item.setBackground(_err_brush())
            return

        tx_row = self._table.currentRow()
        if tx_row < 0 or self._dbc is None:
            return
        msg_id = self._get_row_id(tx_row)
        if msg_id is None:
            return
        dbc_msg = self._dbc.get_message(msg_id)
        if dbc_msg is None:
            return

        changed_sig = next((x for x in dbc_msg.signals if x.name == changed_sig_name), None)
        desc_it = self._sig_table.item(item.row(), _SCOL_DESC)
        if changed_sig is not None and desc_it is not None:
            self._updating = True
            try:
                desc_it.setText(self._value_name(changed_sig, new_val))
            finally:
                self._updating = False

        # Change only the bits of the edited signal in the bytes that are in the row now: every other bit
        # (including a multiplexer selector the DBC has no group for, e.g. NM_TGW's NM_Ud_Srv = FF) stays.
        data_bytes = self._get_row_data_bytes(tx_row) or b""
        text = item.text().strip()
        exact = int(text) if text.lstrip("-").isdigit() else new_val        # integers stay exact for wide signals
        packed = self._dbc.patch_signal(msg_id, data_bytes, changed_sig_name, exact)
        if packed is None:
            error = getattr(self._dbc, "last_encode_error", "Invalid signal value.")
            self._sig_label.setText(f"Cannot encode: {error}")
            return

        hex_str = " ".join(f"{b:02X}" for b in packed)
        self._updating = True
        try:
            self._sig_label.setText(
                f"{dbc_msg.name}  (0x{msg_id:03X}) \u2014 edit values to repack data"
            )
            data_item = self._table.item(tx_row, _COL_DATA)
            if data_item:
                data_item.setText(hex_str)
            dlc_item = self._table.item(tx_row, _COL_DLC)
            if dlc_item:
                dlc_item.setText(str(dbc_msg.length))
        finally:
            self._updating = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_dbc(self, dbc) -> None:
        """Provide the DBCHandler so the signal editor can look up messages."""
        self._dbc = dbc
        self._refresh_sig_editor(self._table.currentRow())

    def set_channels(self, buses: Iterable[int]) -> None:
        """Offer these CAN channels (bus numbers) in every row.  A row keeps its channel if it is still
        offered, otherwise it falls back to the first one."""
        self._buses = tuple(sorted(set(buses))) or (DEFAULT_BUS,)
        for row in range(self._table.rowCount()):
            combo = self._table.cellWidget(row, _COL_CH)
            if combo is not None:
                self._fill_channel_combo(combo, combo.currentData())

    def stop_periodic(self) -> None:
        """Stop all running periodic timers."""
        for btn in list(self._timers.keys()):
            self._stop_timer_for(btn)

    def set_enabled(self, enabled: bool) -> None:
        """Enable/disable send controls (e.g. when disconnected)."""
        self._panel_enabled = enabled
        if not enabled:
            self.stop_periodic()
        for row in range(self._table.rowCount()):
            for col in (_COL_ONCE, _COL_TOGGLE):
                w = self._table.cellWidget(row, col)
                if w:
                    w.setEnabled(enabled)
        self._stop_all_btn.setEnabled(enabled)

    def load_dbc_message(self, msg_id: int, dlc: int) -> None:
        """Append a transmit row for the DBC message and select it."""
        dbc_msg = (self._dbc.get_message(msg_id)
                   if self._dbc is not None and self._dbc.is_loaded() else None)
        self._add_row_data(
            msg_id=msg_id,
            dlc=dlc,
            data=" ".join(["00"] * dlc),
            name=dbc_msg.name if dbc_msg is not None else "",
        )
        row = self._table.rowCount() - 1
        self._table.setCurrentCell(row, _COL_ID)
        self._refresh_sig_editor(row)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _value_name(signal: Any, value: Any) -> str:
        """DBC value-table description (VAL_) for `value`, or '' if none."""
        choices = getattr(signal, "choices", None)
        if not choices:
            return ""
        try:
            key = int(value)
        except (TypeError, ValueError):
            return ""
        if key != value:
            return ""
        name = choices.get(key)
        return str(name) if name is not None else ""

    @staticmethod
    def _signal_range_text(signal: Any) -> str:
        if signal.minimum is not None and signal.maximum is not None:
            return f"{signal.minimum:.4g}\u2026{signal.maximum:.4g}"
        if signal.is_signed:
            raw_min = -(1 << (signal.length - 1))
            raw_max = (1 << (signal.length - 1)) - 1
        else:
            raw_min = 0
            raw_max = (1 << signal.length) - 1
        minimum = raw_min * signal.scale + signal.offset
        maximum = raw_max * signal.scale + signal.offset
        return f"{min(minimum, maximum):.4g}\u2026{max(minimum, maximum):.4g}"

    def _get_row_id(self, row: int) -> Optional[int]:
        item = self._table.item(row, _COL_ID)
        if item is None:
            return None
        try:
            return int(item.text().strip(), 16)
        except ValueError:
            return None

    def _get_row_data_bytes(self, row: int) -> Optional[bytes]:
        dlc_item  = self._table.item(row, _COL_DLC)
        data_item = self._table.item(row, _COL_DATA)
        if dlc_item is None or data_item is None:
            return None
        try:
            dlc    = max(0, min(8, int(dlc_item.text().strip())))
            tokens = data_item.text().strip().split()
            data   = [int(t, 16) & 0xFF for t in tokens[:dlc]]
            while len(data) < dlc:
                data.append(0)
            return bytes(data)
        except (ValueError, OverflowError):
            return None

    def _get_ext(self, row: int) -> bool:
        wrap = self._table.cellWidget(row, _COL_EXT)
        if wrap is None:
            return False
        cb = wrap.findChild(QCheckBox)
        return cb.isChecked() if cb else False

    def _get_bus(self, row: int) -> int:
        combo = self._table.cellWidget(row, _COL_CH)
        bus = combo.currentData() if combo is not None else None
        return bus if bus is not None else DEFAULT_BUS

    def _get_period(self, row: int) -> int:
        item = self._table.item(row, _COL_PERIOD)
        if item:
            try:
                return max(1, int(item.text().strip()))
            except ValueError:
                pass
        return 100

    def _build_message(self, row: int) -> Optional["can.Message"]:
        if not PYTHON_CAN_AVAILABLE:
            return None
        try:
            data_bytes = self._get_row_data_bytes(row)
            msg_id     = self._get_row_id(row)
            if data_bytes is None or msg_id is None:
                return None
            return can.Message(
                arbitration_id=msg_id,
                data=data_bytes,
                is_extended_id=self._get_ext(row),
                channel=self._get_bus(row),
            )
        except (ValueError, OverflowError, AttributeError):
            return None
