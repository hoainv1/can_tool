"""
DBCExplorer — left-panel widget that displays the loaded DBC database.

Layout
------
  ┌──────────────────────────────┐
  │  DBC Explorer  [no DBC]     │
  │  [Search ________________]  │
  │  ▼ 0x123  EngineStatus      │
  │      ☑ EngineSpeed  [rpm]   │
  │      ☐ EngineTemp   [°C]    │
  │  ▶ 0x456  BrakeCtrl         │
  │                              │
  │  [▶ Transmit Message]       │
  └──────────────────────────────┘

Signals emitted
---------------
  transmit_requested(msg_id: int, name: str, dlc: int)
      Double-click a message row  or click the Transmit button.

  signal_monitored(sig_name: str, msg_id: int)
      Signal checkbox is ticked  → add to Signal Monitor.

  signal_unmonitored(sig_name: str)
      Signal checkbox is cleared → remove from Signal Monitor.
"""
from __future__ import annotations

import weakref

from PyQt5.QtCore  import Qt, pyqtSignal
from PyQt5.QtGui   import QBrush, QFont
from PyQt5.QtWidgets import (
    QAction, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMenu, QPushButton, QSizePolicy, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from ui import theme

_MSG_FONT  = QFont("Courier New", 9, QFont.Bold)
_SIG_FONT  = QFont("Courier New", 9)
_HEAD_FONT = QFont("Segoe UI", 9, QFont.Bold)


class DBCExplorer(QWidget):

    transmit_requested  = pyqtSignal(int, str, int)   # msg_id, name, dlc
    signal_monitored    = pyqtSignal(str, int)         # sig_name, msg_id
    signal_unmonitored  = pyqtSignal(str)              # sig_name
    open_dbc_requested  = pyqtSignal()                 # user clicked Open DBC button

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._dbc     = None
        self._blocking = False          # suppress itemChanged during rebuild
        self._monitor_mode = False      # True on the Signal Monitor page (no transmit actions)
        self._build_ui()
        # message-row text colour is set per tree item, so it has to follow a theme change
        ref = weakref.ref(self)

        def _on_theme_change() -> None:
            panel = ref()
            if panel is not None:
                panel._restyle_items()
        theme.on_change(_on_theme_change)

    # ==================================================================
    # UI construction
    # ==================================================================

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        # Header row
        hdr_row = QHBoxLayout()
        title = QLabel("DBC Explorer")
        title.setFont(_HEAD_FONT)
        hdr_row.addWidget(title)
        hdr_row.addStretch()
        self._dbc_info = QLabel("No DBC")
        theme.styled(self._dbc_info, "color:{text_dim}; font-size:9px;")
        hdr_row.addWidget(self._dbc_info)
        layout.addLayout(hdr_row)

        # Search box
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search message or signal…")
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._apply_filter)
        layout.addWidget(self._search)

        # Tree widget
        self._tree = QTreeWidget()
        self._tree.setColumnCount(2)
        self._tree.setHeaderLabels(["Name", "Info"])
        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._tree.setColumnWidth(0, 155)
        self._tree.setAlternatingRowColors(True)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._on_ctx_menu)
        self._tree.itemDoubleClicked.connect(self._on_double_click)
        self._tree.itemChanged.connect(self._on_item_changed)
        self._tree.itemSelectionChanged.connect(self._update_btn)
        layout.addWidget(self._tree)

        # Transmit button
        self._tx_btn = QPushButton("▶  Transmit Message")
        self._tx_btn.setToolTip("Pre-fill the Send panel with the selected message")
        self._tx_btn.setEnabled(False)
        self._tx_btn.clicked.connect(self._on_tx_clicked)
        layout.addWidget(self._tx_btn)

        # Placeholder — shown when no DBC loaded
        self._placeholder = QLabel(
            "No DBC loaded."
        )
        self._placeholder.setAlignment(Qt.AlignCenter)
        theme.styled(self._placeholder, "color:{text_faint}; font-size:10px; padding:8px;")
        layout.addWidget(self._placeholder)

        self._open_dbc_btn = QPushButton("📂  Open DBC File…")
        self._open_dbc_btn.setToolTip("Browse for a .dbc file to load")
        self._open_dbc_btn.clicked.connect(self.open_dbc_requested)
        layout.addWidget(self._open_dbc_btn)

        self.setMinimumWidth(220)
        self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)

    # ==================================================================
    # Public API
    # ==================================================================

    def set_dbc(self, dbc_handler) -> None:
        self._dbc = dbc_handler
        self._rebuild_tree()

    def set_monitor_mode(self, on: bool) -> None:
        """On the Signal Monitor page only monitoring makes sense: hide everything that transmits."""
        self._monitor_mode = on
        self._tx_btn.setVisible(not on)

    def clear_dbc(self) -> None:
        self._dbc = None
        self._tree.clear()
        self._placeholder.setText("No DBC loaded.")
        self._placeholder.setVisible(True)
        self._dbc_info.setText("No DBC")

    # ==================================================================
    # Tree construction
    # ==================================================================

    def _rebuild_tree(self) -> None:
        if not self._dbc or not self._dbc.is_loaded():
            return

        self._blocking = True
        self._tree.clear()

        messages = self._dbc.get_all_messages()
        for msg in sorted(messages, key=lambda m: m.frame_id):
            n_sig = len(msg.signals)

            msg_item = QTreeWidgetItem(self._tree)
            msg_item.setText(0, msg.name)
            msg_item.setText(1, f"0x{msg.frame_id:03X}  DLC={msg.length}  [{n_sig}]")
            msg_item.setFont(0, _MSG_FONT)
            msg_item.setForeground(0, QBrush(theme.qcolor("info")))
            msg_item.setData(0, Qt.UserRole, ("msg", msg.frame_id, msg.name, msg.length))
            msg_item.setToolTip(
                0,
                f"ID: 0x{msg.frame_id:03X}  ({msg.frame_id})\n"
                f"DLC: {msg.length}\n"
                f"Signals: {n_sig}",
            )

            for sig in sorted(msg.signals, key=lambda s: s.name):
                sig_item = QTreeWidgetItem(msg_item)
                sig_item.setText(0, f"  {sig.name}")
                sig_item.setFont(0, _SIG_FONT)
                sig_item.setData(0, Qt.UserRole, ("sig", sig.name, msg.frame_id))
                sig_item.setCheckState(0, Qt.Unchecked)

                # Build info string
                parts: list[str] = []
                if sig.unit:
                    parts.append(f"[{sig.unit}]")
                if sig.minimum is not None and sig.maximum is not None:
                    parts.append(f"{sig.minimum:.4g}…{sig.maximum:.4g}")
                parts.append(f"×{sig.scale}")
                if sig.offset:
                    parts.append(f"+{sig.offset}")
                sig_item.setText(1, "  ".join(parts))

                sig_item.setToolTip(
                    0,
                    f"Signal : {sig.name}\n"
                    f"Length : {sig.length} bits\n"
                    f"Scale  : {sig.scale}  Offset: {sig.offset}\n"
                    + (f"Unit   : {sig.unit}\n" if sig.unit else "")
                    + (
                        f"Range  : [{sig.minimum}..{sig.maximum}]"
                        if sig.minimum is not None
                        else ""
                    ),
                )

            msg_item.setExpanded(False)

        self._blocking = False

        # Hide placeholder, update info label
        self._placeholder.setVisible(False)
        short = self._dbc.filepath.replace("\\", "/").split("/")[-1]
        self._dbc_info.setText(f"{len(messages)} msg")
        self._dbc_info.setToolTip(short)

    def _restyle_items(self) -> None:
        """Re-colour the message rows after a theme change."""
        try:
            brush = QBrush(theme.qcolor("info"))
            for i in range(self._tree.topLevelItemCount()):
                self._tree.topLevelItem(i).setForeground(0, brush)
        except RuntimeError:      # the widget's C++ object is already gone
            pass

    # ==================================================================
    # Search / filter
    # ==================================================================

    def _apply_filter(self, text: str) -> None:
        text = text.strip().lower()
        for i in range(self._tree.topLevelItemCount()):
            msg_item = self._tree.topLevelItem(i)
            msg_match = (
                not text
                or text in msg_item.text(0).lower()
                or text in msg_item.text(1).lower()
            )
            child_visible = False
            for j in range(msg_item.childCount()):
                sig_item = msg_item.child(j)
                sig_match = (
                    not text
                    or text in sig_item.text(0).lower()
                    or text in sig_item.text(1).lower()
                )
                sig_item.setHidden(not (sig_match or msg_match))
                if sig_match:
                    child_visible = True
            msg_item.setHidden(not msg_match and not child_visible)
            if child_visible and text:
                msg_item.setExpanded(True)

    # ==================================================================
    # Event handlers
    # ==================================================================

    def _on_double_click(self, item: QTreeWidgetItem, _col: int) -> None:
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        if data[0] == "msg":
            if self._monitor_mode:
                return                      # the tree's own double-click just expands / collapses
            _, msg_id, name, dlc = data
            self.transmit_requested.emit(msg_id, name, dlc)
        elif data[0] == "sig":
            # Toggle checkbox on double-click
            new_state = (
                Qt.Unchecked if item.checkState(0) == Qt.Checked else Qt.Checked
            )
            item.setCheckState(0, new_state)

    def _on_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._blocking or col != 0:
            return
        data = item.data(0, Qt.UserRole)
        if data and data[0] == "sig":
            _, sig_name, msg_id = data
            if item.checkState(0) == Qt.Checked:
                self.signal_monitored.emit(sig_name, msg_id)
            else:
                self.signal_unmonitored.emit(sig_name)

    def _on_ctx_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        if not item:
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            return

        menu = QMenu(self)
        if data[0] == "msg":
            _, msg_id, name, dlc = data
            if not self._monitor_mode:
                a = menu.addAction(f"Transmit '{name}'")
                a.triggered.connect(lambda: self.transmit_requested.emit(msg_id, name, dlc))
                menu.addSeparator()
            menu.addAction("Expand").triggered.connect(
                lambda: item.setExpanded(True)
            )
            menu.addAction("Collapse").triggered.connect(
                lambda: item.setExpanded(False)
            )
        elif data[0] == "sig":
            _, sig_name, msg_id = data
            checked = item.checkState(0) == Qt.Checked
            label = "Unmonitor" if checked else "Monitor"
            a = menu.addAction(f"{label} '{sig_name}'")
            new_state = Qt.Unchecked if checked else Qt.Checked
            a.triggered.connect(lambda: item.setCheckState(0, new_state))

        menu.exec_(self._tree.viewport().mapToGlobal(pos))

    def _on_tx_clicked(self) -> None:
        items = self._tree.selectedItems()
        if not items:
            return
        item  = items[0]
        data  = item.data(0, Qt.UserRole)
        if data and data[0] == "msg":
            _, msg_id, name, dlc = data
            self.transmit_requested.emit(msg_id, name, dlc)
        elif data and data[0] == "sig":
            parent = item.parent()
            if parent:
                pd = parent.data(0, Qt.UserRole)
                if pd and pd[0] == "msg":
                    _, msg_id, name, dlc = pd
                    self.transmit_requested.emit(msg_id, name, dlc)

    def _update_btn(self) -> None:
        self._tx_btn.setEnabled(bool(self._tree.selectedItems()))
