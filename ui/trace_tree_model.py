"""
TraceTreeModel — QAbstractItemModel backing the Trace QTreeView.

Each top-level row is a CAN frame (MessageItem).
When a DBC is loaded, each frame can be expanded to show its decoded
signals as child rows (SignalItem).

Modes
-----
  delta_t = True  (default)
      Time column shows real timestamp in seconds (e.g. 1.1111)

  delta_t = False
      Time column shows the cycle time in ms since the previous frame
      with the same CAN ID (e.g. 12.50 ms).  Header changes to "ΔT (ms)".

  unique_mode = False  (default)
      All received frames appear in chronological order.

  unique_mode = True
      Only the latest frame per CAN ID and direction is shown; updated in-place
      (like a "latest value" / "combine duplicates" view).
"""
from __future__ import annotations

import weakref
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import QAbstractItemModel, QModelIndex, Qt
from PyQt5.QtGui  import QFont

from ui import theme
from ui.trace_model import TraceEntry   # reuse the dataclass


# ============================================================================
# Column metadata
# ============================================================================

COLUMNS: List[str] = [
    "#", "Time", "Channel", "ID", "Name", "Dir", "DLC", "Length", "Data"
]

COL_IDX, COL_TIME, COL_CH, COL_ID, COL_NAME, COL_DIR, COL_DLC, COL_LEN, COL_DATA = range(9)

# Default column pixel widths (user can resize)
COLUMN_WIDTHS: List[int] = [55, 95, 65, 75, 185, 45, 45, 55, 260]

# Row colours come from the theme at call time (see TraceTreeModel.data):
#   Rx frame rows   neutral, alternating  row_alt / input
#   Tx frame rows   info_bg background,   info text
#   error rows      error_bg background,  error text   (direction "Err"/"Error"; the app emits only Rx/Tx today)
#   signal children surface background,   text_dim text

_MSG_FONT = QFont("Courier New", 9)
_SIG_FONT = QFont("Courier New", 9)


# ============================================================================
# Tree item classes
# ============================================================================

class _TreeItem:
    """Abstract base — avoids Python __slots__ on mutable child lists."""

    def __init__(self, parent: Optional["_TreeItem"] = None) -> None:
        self._parent   = parent
        self._children: List["_TreeItem"] = []

    # --- child access -------------------------------------------------------

    def child(self, row: int) -> Optional["_TreeItem"]:
        return self._children[row] if 0 <= row < len(self._children) else None

    def child_count(self) -> int:
        return len(self._children)

    def add_child(self, item: "_TreeItem") -> None:
        item._parent = self
        self._children.append(item)

    def clear_children(self) -> None:
        self._children.clear()

    def parent_item(self) -> Optional["_TreeItem"]:
        return self._parent


class MessageItem(_TreeItem):
    """Top-level item representing one CAN frame."""

    def __init__(self, entry: TraceEntry) -> None:
        super().__init__(parent=None)
        self.entry = entry


class SignalItem(_TreeItem):
    """Child item showing one decoded signal and its value."""

    def __init__(self, name: str, value: str, parent: MessageItem) -> None:
        super().__init__(parent=parent)
        self.sig_name  = name
        self.sig_value = value


# ============================================================================
# Model
# ============================================================================

class TraceTreeModel(QAbstractItemModel):
    """
    QAbstractItemModel that backs the Trace QTreeView.

    Public API used by MainWindow
    -----------------------------
      next_index()                          → int   (sequential row counter)
      add_entry(entry, decoded_signals)     → None
      clear()                               → None
      set_delta_t(real_time: bool)          → None
      set_unique_mode(enabled: bool)        → None
    """

    MAX_ROWS: int = 100_000

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        # Normal mode — all frames in chronological order
        self._all: List[MessageItem]       = []

        # Unique mode — one entry per CAN ID and direction, updated in-place
        self._umap:  Dict[tuple[int, str], MessageItem] = {}
        self._uord:  List[tuple[int, str]]              = []

        self._unique_mode: bool = False
        self._delta_t:     bool = True    # True = real time, False = cycle time

        self._counter:  int              = 0
        self._last_ts:  Dict[tuple[int, str], float] = {}

        # repaint every row when the theme changes (weak reference: the model may be deleted first)
        ref = weakref.ref(self)

        def _on_theme_change() -> None:
            model = ref()
            if model is not None:
                model._on_theme_changed()
        theme.on_change(_on_theme_change)

    # ------------------------------------------------------------------
    # Mode control
    # ------------------------------------------------------------------

    def set_unique_mode(self, enabled: bool) -> None:
        self.beginResetModel()
        self._unique_mode = enabled
        self.endResetModel()

    def set_delta_t(self, real_time: bool) -> None:
        """True → show real timestamps; False → show cycle time (ms)."""
        self._delta_t = real_time
        self.headerDataChanged.emit(Qt.Horizontal, COL_TIME, COL_TIME)
        n = len(self._active()) - 1
        if n >= 0:
            self.dataChanged.emit(
                self.index(0, COL_TIME, QModelIndex()),
                self.index(n, COL_TIME, QModelIndex()),
                [Qt.DisplayRole],
            )

    def next_index(self) -> int:
        self._counter += 1
        return self._counter

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------

    def add_entry(
        self,
        entry: TraceEntry,
        decoded_signals: Optional[Dict[str, Any]] = None,
    ) -> None:
        # Track cycle time independently for Rx and Tx frames of the same ID.
        key = (entry.msg_id, entry.direction)
        prev = self._last_ts.get(key)
        entry.delta_t = (entry.timestamp - prev) if prev is not None else 0.0
        self._last_ts[key] = entry.timestamp

        # Build tree item
        msg_item = MessageItem(entry)
        if decoded_signals:
            prefix = f"{entry.name}." if entry.name else ""
            for sig_name, value in decoded_signals.items():
                val_str = (
                    f"{value:.4g}" if isinstance(value, float) else str(value)
                )
                msg_item.add_child(
                    SignalItem(f"{prefix}{sig_name}", val_str, msg_item)
                )

        if self._unique_mode:
            self._upsert(key, msg_item)
        else:
            self._append(msg_item)

    def clear(self) -> None:
        self.beginResetModel()
        self._all.clear()
        self._umap.clear()
        self._uord.clear()
        self._counter = 0
        self._last_ts.clear()
        self.endResetModel()

    def save_csv(self, path: str) -> int:
        """Write every row currently in the trace to a CSV file. Returns row count."""
        import csv
        rows = self._active()
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["#", "Time (s)", "Channel", "ID", "Name", "Dir",
                        "DLC", "Length", "Data", "Signals"])
            for item in rows:
                e = item.entry
                sigs = "; ".join(
                    f"{c.sig_name}={c.sig_value}" for c in item._children
                )
                w.writerow([e.idx, f"{e.timestamp:.4f}", e.channel,
                            f"{e.msg_id:03X}h", e.name, e.direction,
                            e.dlc, e.length, e.data_str, sigs])
        return len(rows)

    # ------------------------------------------------------------------
    # QAbstractItemModel — required overrides
    # ------------------------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if not parent.isValid():
            return len(self._active())
        item = parent.internalPointer()
        return item.child_count() if isinstance(item, MessageItem) else 0

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return len(COLUMNS)

    def index(
        self, row: int, col: int, parent: QModelIndex = QModelIndex()
    ) -> QModelIndex:
        if not self.hasIndex(row, col, parent):
            return QModelIndex()
        if not parent.isValid():
            items = self._active()
            if row < len(items):
                return self.createIndex(row, col, items[row])
        else:
            p = parent.internalPointer()
            if isinstance(p, MessageItem):
                child = p.child(row)
                if child:
                    return self.createIndex(row, col, child)
        return QModelIndex()

    def parent(self, index: QModelIndex) -> QModelIndex:
        if not index.isValid():
            return QModelIndex()
        item   = index.internalPointer()
        parent = item.parent_item()
        if parent is None:
            return QModelIndex()
        # parent is a MessageItem — find its row (O(n), only called when
        # the user interacts with an expanded item so performance is fine)
        try:
            row = self._active().index(parent)
        except ValueError:
            return QModelIndex()
        return self.createIndex(row, 0, parent)

    def hasChildren(self, parent: QModelIndex = QModelIndex()) -> bool:
        if not parent.isValid():
            return bool(self._active())
        item = parent.internalPointer()
        return isinstance(item, MessageItem) and item.child_count() > 0

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole) -> Any:
        if not index.isValid():
            return None
        item = index.internalPointer()
        col  = index.column()
        row  = index.row()

        # ── MessageItem ──────────────────────────────────────────────
        if isinstance(item, MessageItem):
            e = item.entry
            if role == Qt.DisplayRole:
                # In combine mode the # column shows the row position (1-based)
                if col == COL_IDX and self._unique_mode:
                    return str(row + 1)
                return self._msg_text(e, col)
            if role == Qt.ForegroundRole:
                if e.direction in ("Err", "Error"):
                    return theme.qcolor("error")
                return theme.qcolor("info") if e.direction == "Tx" else None
            if role == Qt.BackgroundRole:
                if e.direction in ("Err", "Error"):
                    return theme.qcolor("error_bg")
                if e.direction == "Tx":
                    return theme.qcolor("info_bg")
                return theme.qcolor("row_alt" if row % 2 == 0 else "input")
            if role == Qt.FontRole:
                return _MSG_FONT
            if role == Qt.TextAlignmentRole:
                if col in (COL_IDX, COL_DIR, COL_DLC, COL_LEN):
                    return Qt.AlignCenter | Qt.AlignVCenter
                return Qt.AlignLeft | Qt.AlignVCenter
            if role == Qt.ToolTipRole and col == COL_DATA and e.decoded:
                return e.decoded

        # ── SignalItem ────────────────────────────────────────────────
        elif isinstance(item, SignalItem):
            if role == Qt.DisplayRole:
                if col == COL_NAME: return item.sig_name
                if col == COL_DATA: return item.sig_value
                return None
            if role == Qt.ForegroundRole:
                return theme.qcolor("text_dim")
            if role == Qt.BackgroundRole:
                return theme.qcolor("surface")
            if role == Qt.FontRole:
                return _SIG_FONT

        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.DisplayRole,
    ) -> Any:
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            if section == COL_TIME:
                return "Time (s)" if self._delta_t else "ΔT (ms)"
            return COLUMNS[section]
        return None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _on_theme_changed(self) -> None:
        """Make the views re-read the colours of every row (frames and signal children).

        The structure is unchanged, so a layoutAboutToBeChanged / layoutChanged pair is enough: it
        repaints everything and keeps selection and expanded state (dataChanged would need one
        emit per parent to reach the signal children).
        """
        try:
            self.layoutAboutToBeChanged.emit()
            self.layoutChanged.emit()
        except RuntimeError:      # the model's C++ object is already gone
            pass

    def _active(self) -> List[MessageItem]:
        if self._unique_mode:
            return [self._umap[mid] for mid in self._uord]
        return self._all

    def _append(self, msg_item: MessageItem) -> None:
        if len(self._all) >= self.MAX_ROWS:
            self.beginRemoveRows(QModelIndex(), 0, 0)
            self._all.pop(0)
            self.endRemoveRows()
        row = len(self._all)
        self.beginInsertRows(QModelIndex(), row, row)
        self._all.append(msg_item)
        self.endInsertRows()

    def _upsert(self, key: tuple[int, str], msg_item: MessageItem) -> None:
        if key in self._umap:
            old = self._umap[key]
            row = self._uord.index(key)

            old_n = old.child_count()
            new_n = msg_item.child_count()

            # Use proper begin/end so the view never holds stale child indices
            if old_n > 0:
                parent_idx = self.createIndex(row, 0, old)
                self.beginRemoveRows(parent_idx, 0, old_n - 1)
                old.clear_children()
                self.endRemoveRows()

            old.entry = msg_item.entry

            if new_n > 0:
                parent_idx = self.createIndex(row, 0, old)
                self.beginInsertRows(parent_idx, 0, new_n - 1)
                for child in msg_item._children:
                    child._parent = old
                    old._children.append(child)
                self.endInsertRows()

            tl = self.createIndex(row, 0, old)
            br = self.createIndex(row, len(COLUMNS) - 1, old)
            self.dataChanged.emit(tl, br, [Qt.DisplayRole, Qt.BackgroundRole])
        else:
            self._umap[key] = msg_item
            self._uord.append(key)
            row = len(self._uord) - 1
            self.beginInsertRows(QModelIndex(), row, row)
            self.endInsertRows()

    def _msg_text(self, e: TraceEntry, col: int) -> str:
        if col == COL_IDX:  return str(e.idx)
        if col == COL_TIME:
            if self._delta_t:
                return f"{e.timestamp:.4f}"
            return f"{e.delta_t * 1000:.2f}" if e.delta_t > 0 else "—"
        if col == COL_CH:   return str(e.channel)
        if col == COL_ID:   return f"{e.msg_id:03X}h"
        if col == COL_NAME: return e.name
        if col == COL_DIR:  return e.direction
        if col == COL_DLC:  return str(e.dlc)
        if col == COL_LEN:  return str(e.length)
        if col == COL_DATA: return e.data_str
        return ""
