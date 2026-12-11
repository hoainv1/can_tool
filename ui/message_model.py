"""
MessageModel — QAbstractTableModel that backs the "Messages" tab.

Shows the *latest* value received for each unique CAN ID —
analogous to CANoe's "Receive" or CANalyzer's "Message" window.

Columns
-------
  ID          CAN identifier in hex
  Name        DBC message name
  Channel     Source channel
  DLC         DLC field
  Data        Latest payload in hex
  Count       How many times this ID was received
  Cycle (ms)  Estimated cycle time
  Last Time   Timestamp of last reception (relative seconds)
"""
from __future__ import annotations
import weakref
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt5.QtGui import QFont

from ui import theme


# ---------------------------------------------------------------------------
# Column definitions
# ---------------------------------------------------------------------------

COLUMNS: List[str] = [
    "ID", "Name", "Channel", "DLC", "Data", "Count", "Cycle (ms)", "Last Time"
]

COL_ID       = 0
COL_NAME     = 1
COL_CHANNEL  = 2
COL_DLC      = 3
COL_DATA     = 4
COL_COUNT    = 5
COL_CYCLE    = 6
COL_LASTTIME = 7

COLUMN_WIDTHS: List[int] = [75, 170, 65, 45, 260, 60, 90, 90]

# Row colours come from the theme at call time: just-updated rows info_bg, others alternate row_alt / input.

_MONO_FONT = QFont("Courier New", 9)


# ---------------------------------------------------------------------------
# Data record
# ---------------------------------------------------------------------------

@dataclass
class MessageEntry:
    msg_id:    int
    name:      str
    channel:   str
    dlc:       int
    data_str:  str
    last_time: float
    count:     int = 1
    cycle_ms:  float = 0.0
    _prev_time: float = 0.0
    updated:   bool = True     # highlight flag — cleared by a timer


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

class MessageModel(QAbstractTableModel):

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._entries: Dict[int, MessageEntry] = {}  # msg_id → entry
        self._order:   List[int] = []                # insertion order

        # repaint every row when the theme changes (weak reference: the model may be deleted first)
        ref = weakref.ref(self)

        def _on_theme_change() -> None:
            model = ref()
            if model is not None:
                model._on_theme_changed()
        theme.on_change(_on_theme_change)

    # ------------------------------------------------------------------
    # QAbstractTableModel interface
    # ------------------------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(self._order)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid() or index.row() >= len(self._order):
            return None
        msg_id = self._order[index.row()]
        entry  = self._entries[msg_id]
        col    = index.column()

        if role == Qt.DisplayRole:
            return self._display(entry, col)

        if role == Qt.BackgroundRole:
            if entry.updated:
                return theme.qcolor("info_bg")
            return theme.qcolor("row_alt" if index.row() % 2 == 0 else "input")

        if role == Qt.FontRole:
            return _MONO_FONT

        if role == Qt.TextAlignmentRole:
            if col in (COL_ID, COL_DLC, COL_COUNT, COL_CYCLE, COL_LASTTIME):
                return Qt.AlignCenter | Qt.AlignVCenter
            return Qt.AlignLeft | Qt.AlignVCenter

        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole,
    ) -> Any:
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return COLUMNS[section]
        return None

    # ------------------------------------------------------------------
    # Public mutation API
    # ------------------------------------------------------------------

    def update_message(
        self,
        msg_id:    int,
        name:      str,
        channel:   str,
        dlc:       int,
        data_str:  str,
        timestamp: float,
    ) -> None:
        if msg_id not in self._entries:
            entry = MessageEntry(
                msg_id=msg_id,
                name=name,
                channel=channel,
                dlc=dlc,
                data_str=data_str,
                last_time=timestamp,
            )
            self._entries[msg_id] = entry
            self._order.append(msg_id)
            row = len(self._order) - 1
            self.beginInsertRows(QModelIndex(), row, row)
            self.endInsertRows()
        else:
            entry = self._entries[msg_id]
            # Update cycle time estimate
            if entry.last_time > 0 and timestamp > entry.last_time:
                entry.cycle_ms = (timestamp - entry.last_time) * 1000.0
            entry.last_time = timestamp
            entry.name     = name or entry.name
            entry.channel  = channel
            entry.dlc      = dlc
            entry.data_str = data_str
            entry.count   += 1
            entry.updated  = True

            row = self._order.index(msg_id)
            self.dataChanged.emit(
                self.index(row, 0),
                self.index(row, len(COLUMNS) - 1),
                [Qt.DisplayRole, Qt.BackgroundRole],
            )

    def clear_updated_flags(self) -> None:
        """Called by a timer to remove the highlight of updated rows."""
        changed = False
        for entry in self._entries.values():
            if entry.updated:
                entry.updated = False
                changed = True
        if changed:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(len(self._order) - 1, len(COLUMNS) - 1),
                [Qt.BackgroundRole],
            )

    def clear(self) -> None:
        self.beginResetModel()
        self._entries.clear()
        self._order.clear()
        self.endResetModel()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _on_theme_changed(self) -> None:
        """Make the views re-read the colours of every row."""
        try:
            n = len(self._order)
            if n:
                self.dataChanged.emit(
                    self.index(0, 0), self.index(n - 1, len(COLUMNS) - 1),
                    [Qt.BackgroundRole],
                )
        except RuntimeError:      # the model's C++ object is already gone
            pass

    @staticmethod
    def _display(entry: MessageEntry, col: int) -> str:
        if col == COL_ID:       return f"{entry.msg_id:03X}h"
        if col == COL_NAME:     return entry.name
        if col == COL_CHANNEL:  return str(entry.channel)
        if col == COL_DLC:      return str(entry.dlc)
        if col == COL_DATA:     return entry.data_str
        if col == COL_COUNT:    return str(entry.count)
        if col == COL_CYCLE:
            return f"{entry.cycle_ms:.1f}" if entry.cycle_ms > 0 else "—"
        if col == COL_LASTTIME: return f"{entry.last_time:.4f}"
        return ""
