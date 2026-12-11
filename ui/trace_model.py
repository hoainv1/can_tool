"""
TraceModel — QAbstractTableModel that backs the Trace window.

Columns
-------
  #        Sequential row counter
  Time     Relative timestamp in seconds (since Start was clicked)
  Channel  CAN channel identifier
  ID       Message ID in hex   (e.g. 18Fh)
  Name     DBC message name, if available
  Dir      Rx / Tx
  DLC      DLC field value
  Length   Actual payload byte count
  Data     Payload in space-separated uppercase hex (e.g. "01 A2 FF")
"""
from __future__ import annotations
import weakref
from dataclasses import dataclass, field
from typing import Any, List, Optional

from PyQt5.QtCore import QAbstractTableModel, QModelIndex, Qt
from PyQt5.QtGui import QFont

from ui import theme


# ---------------------------------------------------------------------------
# Column definitions
# ---------------------------------------------------------------------------

COLUMNS: List[str] = [
    "#", "Time", "Channel", "ID", "Name", "Dir", "DLC", "Length", "Data"
]

COL_IDX     = 0
COL_TIME    = 1
COL_CHANNEL = 2
COL_ID      = 3
COL_NAME    = 4
COL_DIR     = 5
COL_DLC     = 6
COL_LEN     = 7
COL_DATA    = 8

# Default pixel widths per column (user can resize)
COLUMN_WIDTHS: List[int] = [55, 90, 65, 75, 170, 45, 45, 55, 260]

# Row colours come from the theme at call time (see TraceModel._row_colours):
#   Rx rows    neutral, alternating  row_alt / input
#   Tx rows    info_bg background,   info text
#   error rows error_bg background,  error text   (direction "Err"/"Error"; the app emits only Rx/Tx today)

_MONO_FONT = QFont("Courier New", 9)


# ---------------------------------------------------------------------------
# Data record
# ---------------------------------------------------------------------------

@dataclass
class TraceEntry:
    idx:       int
    timestamp: float          # seconds since start
    channel:   str
    msg_id:    int
    name:      str
    direction: str            # "Rx" | "Tx"
    dlc:       int
    length:    int            # actual byte count
    data_str:  str            # pre-formatted hex string
    decoded:   str   = field(default="")    # optional decoded signal string
    delta_t:   float = field(default=0.0)   # cycle time from previous same-ID frame (s)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

class TraceModel(QAbstractTableModel):
    """
    Holds up to MAX_ROWS entries; oldest entries are dropped when the
    buffer is full, so the view never accumulates unbounded memory.
    """

    MAX_ROWS: int = 100_000

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._entries: List[TraceEntry] = []
        self._counter: int = 0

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
        return len(self._entries)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(COLUMNS)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row, col = index.row(), index.column()
        if row >= len(self._entries):
            return None
        entry = self._entries[row]

        if role == Qt.DisplayRole:
            return self._display(entry, col)

        if role == Qt.ForegroundRole:
            return self._row_colours(entry, row)[0]

        if role == Qt.BackgroundRole:
            return self._row_colours(entry, row)[1]

        if role == Qt.FontRole:
            return _MONO_FONT

        if role == Qt.TextAlignmentRole:
            if col in (COL_IDX, COL_DIR, COL_DLC, COL_LEN):
                return Qt.AlignCenter | Qt.AlignVCenter
            return Qt.AlignLeft | Qt.AlignVCenter

        if role == Qt.ToolTipRole and col == COL_DATA and entry.decoded:
            return entry.decoded

        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole,
    ) -> Any:
        if orientation == Qt.Horizontal:
            if role == Qt.DisplayRole:
                return COLUMNS[section]
            if role == Qt.TextAlignmentRole:
                return Qt.AlignCenter
        return None

    # ------------------------------------------------------------------
    # Public mutation API
    # ------------------------------------------------------------------

    def add_entry(self, entry: TraceEntry) -> None:
        """Append a new row, evicting the oldest if at capacity."""
        if len(self._entries) >= self.MAX_ROWS:
            self.beginRemoveRows(QModelIndex(), 0, 0)
            self._entries.pop(0)
            self.endRemoveRows()

        insert_pos = len(self._entries)
        self.beginInsertRows(QModelIndex(), insert_pos, insert_pos)
        self._entries.append(entry)
        self.endInsertRows()

    def clear(self) -> None:
        self.beginResetModel()
        self._entries.clear()
        self._counter = 0
        self.endResetModel()

    def next_index(self) -> int:
        self._counter += 1
        return self._counter

    def get_entry(self, row: int) -> Optional[TraceEntry]:
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_colours(entry: TraceEntry, row: int):
        """(foreground or None, background) of a row in the current theme."""
        direction = entry.direction
        if direction in ("Err", "Error"):
            return theme.qcolor("error"), theme.qcolor("error_bg")
        if direction == "Tx":
            return theme.qcolor("info"), theme.qcolor("info_bg")
        return None, theme.qcolor("row_alt" if row % 2 == 0 else "input")

    def _on_theme_changed(self) -> None:
        """Make the views re-read the colours of every row."""
        try:
            n = len(self._entries)
            if n:
                self.dataChanged.emit(
                    self.index(0, 0), self.index(n - 1, len(COLUMNS) - 1),
                    [Qt.ForegroundRole, Qt.BackgroundRole],
                )
        except RuntimeError:      # the model's C++ object is already gone
            pass

    @staticmethod
    def _display(entry: TraceEntry, col: int) -> str:
        if col == COL_IDX:     return str(entry.idx)
        if col == COL_TIME:    return f"{entry.timestamp:.4f}"
        if col == COL_CHANNEL: return str(entry.channel)
        if col == COL_ID:      return f"{entry.msg_id:03X}h"
        if col == COL_NAME:    return entry.name
        if col == COL_DIR:     return entry.direction
        if col == COL_DLC:     return str(entry.dlc)
        if col == COL_LEN:     return str(entry.length)
        if col == COL_DATA:    return entry.data_str
        return ""
