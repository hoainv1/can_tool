"""
MainWindow — top-level application window for the CAN Tool.

Layout
------
  ┌──────────────────────┬──────────────────────────────────────────┐
  │  Toolbar             │                                          │
  ├──────────────────────┤                                          │
  │  DBC Explorer        │  Tab: Trace | Tab: Signal Monitor        │
  │  (left panel)        │  (right main area)                       │
  │                      │                                          │
  │  ▼ 0x123 EngStatus   ├──────────────────────────────────────────┤
  │    ☑ EngineSpeed     │  Decoded signals strip (on row select)   │
  │    ☐ EngineTemp      ├──────────────────────────────────────────┤
  │                      │  Send Panel                              │
  │  [▶ Transmit]        │                                          │
  ├──────────────────────┴──────────────────────────────────────────┤
  │  Status bar: state · DBC · Rx count · Tx count                  │
  └─────────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

import time
from collections import deque
from typing import Any, Deque, Optional

try:
    import can
    PYTHON_CAN_AVAILABLE = True
except ImportError:
    PYTHON_CAN_AVAILABLE = False

from PyQt5.QtCore import Qt, QTimer, QModelIndex, QSettings, QVariantAnimation, QEasingCurve, pyqtSlot
import os
from PyQt5.QtGui import QFont, QCloseEvent, QIcon
from PyQt5.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QSplitter,
    QTreeView, QStackedWidget, QAbstractItemView, QActionGroup, QApplication,
    QHeaderView, QLabel, QAction, QFrame,
    QFileDialog, QMessageBox, QToolBar, QToolButton,
)

from core.can_worker      import CANWorker
from core.channels        import bus_label, describe_config, message_bus
from core.dbc_handler     import DBCHandler
from ui.trace_model       import TraceEntry
from ui.trace_tree_model  import TraceTreeModel, MessageItem, SignalItem, COLUMN_WIDTHS as TREE_WIDTHS
from ui.send_panel        import SendPanel
from ui.connect_dialog    import ConnectDialog
from ui.dbc_explorer      import DBCExplorer
from ui.signal_monitor    import SignalMonitor
from ui.uds_panel         import UDSPanel
from ui.software_download_page import SoftwareDownloadPage
from ui import theme
from ui.shell import NavSidebar, SIDEBAR_WIDTH

_SETTINGS_ORG = "CAN_Tool"
_SETTINGS_APP = "CAN_Tool"
_ICON_PATH = os.path.join(os.path.dirname(__file__), "..", "icon", "canoe_icon.png")


# ============================================================================
# Styles (colours come from ui.theme; the global stylesheet styles everything else)
# ============================================================================

_TREE_STYLE = "QTreeView::item { padding: 1px 0; }"
_DECODE_STYLE = "background:{surface}; color:{text}; border:1px solid {border}; border-radius:8px; padding:4px 8px;"
_HEADER_TITLE_STYLE = "color:{text}; font-size:17pt; font-weight:700;"
_HEADER_SUB_STYLE = "color:{text_dim}; font-size:9pt;"
_HANDLE_STYLE = """
QToolButton#sidebarHandle { background: {sidebar}; color: {sidebar_dim}; border: none; border-radius: 8px;
                            padding: 0; font-size: 20pt; font-weight: 700; }
QToolButton#sidebarHandle:hover { background: {accent}; color: {accent_text}; }
"""
_DBC_HANDLE_STYLE = """
QToolButton#dbcHandle { background: {sidebar}; color: {sidebar_dim}; border: none; border-radius: 8px;
                        padding: 0; font-size: 20pt; font-weight: 700; }
QToolButton#dbcHandle:hover { background: {accent}; color: {accent_text}; }
"""
_SIDEBAR_KEY = "ui/sidebar_collapsed"
_SIDEBAR_ANIM_MS = 180

# (navigation label, glyph) of the pages, in the order they are added
_PAGES = (("Trace", "▤"), ("Signal Monitor", "📈"), ("UDS", "⚙"), ("Software Download", "⬇"))
_PAGE_SUBTITLES = (
    "Live frames, transmit list and signal editor",
    "Plot decoded DBC signals over time",
    "Diagnostic requests, seed-key and tester present",
    "Flash a software image with the ECU programming flow",
)

# ============================================================================
# MainWindow
# ============================================================================

class MainWindow(QMainWindow):

    # How often to flush pending messages to the UI (ms)
    _FLUSH_INTERVAL_MS: int = 50

    def __init__(self, progress=None) -> None:
        """``progress(text)`` is called while the window is built (the splash screen shows it)."""
        super().__init__()
        self._progress = progress or (lambda _text: None)

        # ---- State -------------------------------------------------------
        self._worker: Optional[CANWorker] = None
        self._dbc = DBCHandler()
        self._last_cfgs: list = []          # the CAN channels assigned in the Connect dialog (CAN1 ... CAN4)

        self._connected: bool = False
        self._running:   bool = False
        self._start_time: float = 0.0
        self._auto_scroll: bool = True

        self._rx_count: int = 0
        self._tx_count: int = 0

        # Persistent settings (DBC path, DLL path, etc.)
        self._settings = QSettings(_SETTINGS_ORG, _SETTINGS_APP)

        # Ring buffer — raw can.Message objects added by the worker signal,
        # flushed to the model by a timer so the GUI never blocks on bursts.
        self._pending: Deque = deque(maxlen=5_000)

        # ---- Build UI ----------------------------------------------------
        self.setWindowTitle("CAN Tool")
        self.setMinimumSize(1280, 760)
        self.setWindowIcon(QIcon(_ICON_PATH))

        self._trace_model = TraceTreeModel()

        self._build_central_widget()
        self._progress("Setting up menus and toolbar…")
        self._build_menu()
        self._build_toolbar()
        self._build_statusbar()
        theme.changed_signal().connect(self._on_theme_changed)

        # Flush timer — drains _pending into the models
        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(self._FLUSH_INTERVAL_MS)
        self._flush_timer.timeout.connect(self._flush_pending)
        self._flush_timer.start()

        self._refresh_ui_state()

        if str(self._settings.value(_SIDEBAR_KEY, "false")).lower() == "true":
            self._set_sidebar_visible(False, animate=False, persist=False)

        # Restore last DBC and DLL from previous session
        self._progress("Restoring the last DBC and seed-key DLL…")
        self._restore_last_dbc()
        self._restore_last_dll()

    # ======================================================================
    # UI construction
    # ======================================================================

    def _build_central_widget(self) -> None:
        shell = QWidget()
        shell.setObjectName("shell")
        self.setCentralWidget(shell)
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(12, 4, 12, 8)
        outer.setSpacing(0)

        # ── Create all child widgets ──────────────────────────────────
        # Trace tree view
        self._trace_view = QTreeView()
        self._trace_view.setModel(self._trace_model)
        theme.styled(self._trace_view, _TREE_STYLE)
        self._trace_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._trace_view.setSelectionMode(QAbstractItemView.SingleSelection)
        self._trace_view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._trace_view.setAlternatingRowColors(False)   # handled by model
        self._trace_view.setRootIsDecorated(True)
        self._trace_view.setUniformRowHeights(True)
        self._trace_view.setIndentation(14)
        self._trace_view.setFont(QFont("Courier New", 9))
        hdr = self._trace_view.header()
        hdr.setSectionResizeMode(QHeaderView.Interactive)
        hdr.setStretchLastSection(True)
        for i, w in enumerate(TREE_WIDTHS):
            self._trace_view.setColumnWidth(i, w)
        self._trace_view.selectionModel().currentChanged.connect(
            self._on_trace_row_changed
        )
        self._trace_view.verticalScrollBar().valueChanged.connect(
            self._on_trace_scrolled
        )

        # Signal Monitor (pyqtgraph)
        self._progress("Creating the trace and signal monitor…")
        self._signal_monitor = SignalMonitor()

        # DBC Explorer (inside the Trace page)
        self._dbc_explorer = DBCExplorer()
        self._dbc_explorer.transmit_requested.connect(self._on_dbc_transmit)
        self._dbc_explorer.signal_monitored.connect(self._on_signal_monitored)
        self._dbc_explorer.signal_unmonitored.connect(
            self._signal_monitor.remove_signal
        )
        self._dbc_explorer.open_dbc_requested.connect(self._on_import_dbc)

        # Decoded signal info strip
        self._decode_label = QLabel()
        self._decode_label.setFont(QFont("Courier New", 9))
        self._decode_label.setWordWrap(True)
        self._decode_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        theme.styled(self._decode_label, _DECODE_STYLE)
        self._decode_label.setFixedHeight(44)
        self._decode_label.setText(
            "<i>Select a trace row to see decoded signal values...</i>"
        )

        # Send panel
        self._progress("Creating the send panel…")
        self._send_panel = SendPanel()
        self._send_panel.send_requested.connect(self._on_send_requested)

        # UDS panel
        self._progress("Creating the UDS panel…")
        self._uds_panel = UDSPanel()
        self._uds_panel.send_frame_requested.connect(self._on_send_requested)

        # Software download page
        self._progress("Creating the Software Download page…")
        self._software_download_page = SoftwareDownloadPage()
        self._software_download_page.bind_uds_panel(self._uds_panel)

        # ── Trace page: DBC Explorer | (trace table over decode strip + send panel) ──
        self._trace_page = QWidget()
        trace_layout = QVBoxLayout(self._trace_page)
        trace_layout.setContentsMargins(0, 0, 0, 0)
        trace_layout.setSpacing(4)
        bottom = QWidget()
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(4)
        bottom_layout.addWidget(self._decode_label)
        bottom_layout.addWidget(self._send_panel, 1)

        trace_split = QSplitter(Qt.Vertical)
        trace_split.setChildrenCollapsible(False)
        trace_split.addWidget(self._trace_view)
        trace_split.addWidget(bottom)
        trace_split.setStretchFactor(0, 1)
        trace_split.setStretchFactor(1, 0)
        trace_split.setSizes([300, 450])

        # The DBC Explorer is shared by the Trace and the Signal Monitor pages: it is one widget that is
        # moved into the splitter of whichever of the two is shown (see _select_page), so the ticked
        # signals stay in step.  A slim edge handle (same look as the navigation panel's) hides / shows it.
        self._dbc_handles = []
        trace_area = self._with_dbc_handle(trace_split)
        self._dbc_handle = self._dbc_handles[0]

        h_split = QSplitter(Qt.Horizontal)
        self._h_split = h_split
        h_split.setChildrenCollapsible(False)
        h_split.addWidget(self._dbc_explorer)
        h_split.addWidget(trace_area)
        h_split.setSizes([250, 900])
        h_split.setStretchFactor(0, 0)
        h_split.setStretchFactor(1, 1)
        trace_layout.addWidget(h_split, 1)

        # ── Signal Monitor page: (DBC Explorer, moved in on demand) | plots ──
        self._monitor_page = QWidget()
        monitor_layout = QVBoxLayout(self._monitor_page)
        monitor_layout.setContentsMargins(0, 0, 0, 0)
        self._monitor_split = QSplitter(Qt.Horizontal)
        self._monitor_split.setChildrenCollapsible(False)
        self._monitor_split.addWidget(self._with_dbc_handle(self._signal_monitor))
        self._monitor_split.setStretchFactor(0, 1)
        monitor_layout.addWidget(self._monitor_split, 1)

        # ── Navigation panel (left) + content card (right) ───────────
        self._progress("Laying out the window…")
        self._sidebar = NavSidebar(_ICON_PATH)
        self._pages = QStackedWidget()
        for (label, glyph), page in zip(
            _PAGES, (self._trace_page, self._monitor_page, self._uds_panel, self._software_download_page)
        ):
            self._sidebar.add_page(label, glyph)
            self._pages.addWidget(page)
        self._sidebar.page_selected.connect(self._select_page)
        self._sidebar.connect_clicked.connect(self._on_connect_button)
        self._sidebar.start_clicked.connect(self._on_start)
        self._sidebar.stop_clicked.connect(self._on_stop)
        self._sidebar.theme_toggled.connect(self._on_theme_toggled)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 14, 18, 14)
        card_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(0)
        self._header_title = QLabel()
        theme.styled(self._header_title, _HEADER_TITLE_STYLE)
        self._header_sub = QLabel()
        theme.styled(self._header_sub, _HEADER_SUB_STYLE)
        titles.addWidget(self._header_title)
        titles.addWidget(self._header_sub)
        header.addLayout(titles)
        header.addStretch(1)
        self._toolbar = QToolBar("Main")
        self._toolbar.setMovable(False)
        header.addWidget(self._toolbar)
        card_layout.addLayout(header)
        card_layout.addWidget(self._pages, 1)

        # A slim handle between the two: hides / shows the navigation panel so the page gets the full width
        self._sidebar_shown = True
        self._sidebar_handle = QToolButton()
        self._sidebar_handle.setObjectName("sidebarHandle")
        self._sidebar_handle.setCursor(Qt.PointingHandCursor)
        self._sidebar_handle.setFixedSize(16, 64)
        self._sidebar_handle.clicked.connect(self._toggle_sidebar)
        theme.styled(self._sidebar_handle, _HANDLE_STYLE)
        handle_column = QVBoxLayout()
        handle_column.setContentsMargins(0, 0, 0, 0)
        handle_column.addStretch(1)
        handle_column.addWidget(self._sidebar_handle)
        handle_column.addStretch(1)

        outer.addWidget(self._sidebar)
        outer.addLayout(handle_column)
        outer.addWidget(card, 1)
        self._select_page(0)
        self._update_sidebar_handle()

    # ---- navigation panel: hide / show -------------------------------------

    def _update_sidebar_handle(self) -> None:
        shown = self._sidebar_shown
        self._sidebar_handle.setText("‹" if shown else "›")
        self._sidebar_handle.setToolTip(
            "Hide the navigation panel  [Ctrl+B]" if shown else "Show the navigation panel  [Ctrl+B]")
        action = getattr(self, "_sidebar_action", None)
        if action is not None:
            action.setChecked(shown)

    def _toggle_sidebar(self) -> None:
        self._set_sidebar_visible(not self._sidebar_shown)

    def _apply_sidebar_width(self, width) -> None:
        width = max(0, int(width))
        self._sidebar.setFixedWidth(width)
        self._sidebar.setVisible(width > 0)

    def _set_sidebar_visible(self, visible: bool, animate: bool = True, persist: bool = True) -> None:
        """Show or hide the navigation panel (the page next to it grows or shrinks)."""
        self._sidebar_shown = bool(visible)
        self._update_sidebar_handle()
        if persist:
            self._settings.setValue(_SIDEBAR_KEY, not self._sidebar_shown)
        target = SIDEBAR_WIDTH if self._sidebar_shown else 0
        running = getattr(self, "_sidebar_anim", None)
        if running is not None:
            running.stop()
        if not animate or not self.isVisible():
            self._apply_sidebar_width(target)
            return
        self._sidebar.setVisible(True)
        anim = QVariantAnimation(self)
        anim.setDuration(_SIDEBAR_ANIM_MS)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.setStartValue(self._sidebar.width())
        anim.setEndValue(target)
        anim.valueChanged.connect(self._apply_sidebar_width)
        anim.finished.connect(lambda: self._apply_sidebar_width(target))
        self._sidebar_anim = anim
        anim.start()

    def _select_page(self, index: int) -> None:
        """Show page ``index`` (navigation panel, header and stack stay in step)."""
        if not 0 <= index < self._pages.count():
            return
        self._pages.setCurrentIndex(index)
        self._sidebar.select(index)
        self._header_title.setText(_PAGES[index][0])
        self._header_sub.setText(_PAGE_SUBTITLES[index])
        self._update_toolbar_for_page(index)
        self._place_dbc_explorer(index)

    def _update_toolbar_for_page(self, index: int) -> None:
        for action in getattr(self, "_trace_only_actions", ()):
            action.setVisible(index == 0)

    def _with_dbc_handle(self, content: QWidget) -> QWidget:
        """``content`` with the DBC Explorer's show / hide handle at its left edge."""
        handle = QToolButton()
        handle.setObjectName("dbcHandle")
        handle.setCursor(Qt.PointingHandCursor)
        handle.setFixedSize(16, 64)
        handle.clicked.connect(lambda: self._set_dbc_panel_visible(not self._dbc_panel_shown))
        theme.styled(handle, _DBC_HANDLE_STYLE)
        self._dbc_handles.append(handle)
        self._style_dbc_handle(handle)
        column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.addStretch(1)
        column.addWidget(handle)
        column.addStretch(1)
        area = QWidget()
        layout = QHBoxLayout(area)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addLayout(column)
        layout.addWidget(content, 1)
        return area

    _dbc_panel_shown = True

    def _style_dbc_handle(self, handle: QToolButton) -> None:
        shown = self._dbc_panel_shown
        handle.setText("‹" if shown else "›")
        handle.setToolTip("Hide the DBC Explorer  [Ctrl+E]" if shown else "Show the DBC Explorer  [Ctrl+E]")

    def _current_dbc_split(self) -> QSplitter:
        return self._monitor_split if self._pages.currentWidget() is self._monitor_page else self._h_split

    def _place_dbc_explorer(self, index: int) -> None:
        """Move the shared DBC Explorer into the Trace or Signal Monitor page (the other pages don't use it)."""
        page = self._pages.widget(index)
        if page is self._monitor_page:
            target, monitor_mode = self._monitor_split, True
        elif page is self._trace_page:
            target, monitor_mode = self._h_split, False
        else:
            return
        self._dbc_explorer.set_monitor_mode(monitor_mode)
        if target.indexOf(self._dbc_explorer) < 0:
            target.insertWidget(0, self._dbc_explorer)
            target.setStretchFactor(0, 0)
            target.setStretchFactor(1, 1)
            width = getattr(self, "_dbc_panel_width", 250)
            total = sum(target.sizes()) or 1150
            target.setSizes([width, max(total - width, 100)])
        self._dbc_explorer.setVisible(self._dbc_panel_shown)

    def _set_dbc_panel_visible(self, visible: bool) -> None:
        """Show or hide the DBC Explorer, giving its width back to the page."""
        split = self._current_dbc_split()
        if not visible:
            sizes = split.sizes()
            if sizes and sizes[0] > 0 and split.indexOf(self._dbc_explorer) == 0:
                self._dbc_panel_width = sizes[0]
            self._dbc_explorer.setVisible(False)
        else:
            self._dbc_explorer.setVisible(True)
            width = getattr(self, "_dbc_panel_width", 250)
            total = sum(split.sizes()) or 1150
            split.setSizes([width, max(total - width, 100)])
        self._dbc_panel_shown = visible
        for handle in self._dbc_handles:
            self._style_dbc_handle(handle)
        if self._dbc_panel_action.isChecked() != visible:
            self._dbc_panel_action.setChecked(visible)

    # ---- Menu ------------------------------------------------------------

    def _build_menu(self) -> None:
        mb = self.menuBar()

        # File
        fm = mb.addMenu("&File")
        self._add_action(fm, "Import DBC…",  "Ctrl+D", self._on_import_dbc)
        fm.addSeparator()
        self._add_action(fm, "Exit",          "Alt+F4", self.close)

        # View
        vm = mb.addMenu("&View")
        self._add_action(vm, "Clear Trace",  "Ctrl+L", self._on_clear)
        vm.addSeparator()
        self._auto_scroll_action = QAction("Auto-scroll", self, checkable=True)
        self._auto_scroll_action.setChecked(True)
        self._auto_scroll_action.triggered.connect(self._on_toggle_autoscroll)
        vm.addAction(self._auto_scroll_action)
        vm.addSeparator()
        theme_menu = vm.addMenu("Theme")
        self._theme_actions = {}
        group = QActionGroup(self)
        group.setExclusive(True)
        for key, label in (("light", "Light"), ("dark", "Dark")):
            act = QAction(label, self, checkable=True)
            act.setChecked(theme.name() == key)
            act.triggered.connect(lambda _checked=False, k=key: self._set_theme(k))
            group.addAction(act)
            theme_menu.addAction(act)
            self._theme_actions[key] = act
        self._add_action(vm, "Toggle light / dark theme", "Ctrl+Shift+T", self._toggle_theme)
        self._sidebar_action = QAction("Navigation panel", self, checkable=True)
        self._sidebar_action.setShortcut("Ctrl+B")
        self._sidebar_action.setChecked(self._sidebar_shown)
        self._sidebar_action.triggered.connect(lambda checked: self._set_sidebar_visible(checked))
        vm.addAction(self._sidebar_action)

        # DBC Explorer show / hide (shared with the Trace toolbar)
        self._dbc_panel_action = QAction("🗂 DBC Explorer", self, checkable=True)
        self._dbc_panel_action.setShortcut("Ctrl+E")
        self._dbc_panel_action.setChecked(True)
        self._dbc_panel_action.setToolTip("Show / hide the DBC Explorer panel  [Ctrl+E]")
        self._dbc_panel_action.toggled.connect(self._set_dbc_panel_visible)
        vm.addAction(self._dbc_panel_action)

        # CAN
        cm = mb.addMenu("&CAN")
        self._add_action(cm, "Connect…",    "", self._on_connect)
        self._add_action(cm, "Disconnect",  "", self._on_disconnect)
        cm.addSeparator()
        self._add_action(cm, "Start",       "F5", self._on_start)
        self._add_action(cm, "Stop",        "F6", self._on_stop)

    def _add_action(self, menu, label: str, shortcut: str, slot) -> QAction:
        """Create a QAction parented to self to prevent Python GC from collecting it."""
        a = QAction(label, self)
        if shortcut:
            a.setShortcut(shortcut)
        a.triggered.connect(slot)
        menu.addAction(a)
        return a

    # ---- Toolbar ---------------------------------------------------------

    def _build_toolbar(self) -> None:
        tb: QToolBar = self._toolbar          # lives in the header of the content card

        # Connect / Disconnect are in the navigation panel (always visible) and in the CAN menu
        self._tb_connect    = QAction("⚡ Connect", self)
        self._tb_disconnect = QAction("✖ Disconnect", self)
        # Start / Stop live in the navigation panel's connection card (and the CAN menu, F5 / F6)
        self._tb_clear     = tb.addAction("⊘ Clear")
        self._tb_save_log   = tb.addAction("💾 Save Log")
        sep_b = tb.addSeparator()
        self._tb_import_dbc = tb.addAction("📂 Import DBC")

        self._tb_connect.triggered.connect(self._on_connect)
        self._tb_disconnect.triggered.connect(self._on_disconnect)
        self._tb_clear.triggered.connect(self._on_clear)
        self._tb_save_log.triggered.connect(self._on_save_log)
        self._tb_import_dbc.triggered.connect(self._on_import_dbc)

        self._tb_connect.setToolTip("Connect to CAN interface")
        self._tb_disconnect.setToolTip("Disconnect from CAN interface")
        self._tb_clear.setToolTip("Clear trace  [Ctrl+L]")
        self._tb_save_log.setToolTip("Save all trace rows to a CSV file  [Ctrl+S]")
        self._tb_save_log.setShortcut("Ctrl+S")
        self._tb_import_dbc.setToolTip("Import DBC file  [Ctrl+D]")

        sep_c = tb.addSeparator()

        # ΔT toggle — real timestamp (ON) vs cycle time in ms (OFF)
        self._tb_delta_t = QAction("ΔT  Real Time", self)
        self._tb_delta_t.setCheckable(True)
        self._tb_delta_t.setChecked(True)
        self._tb_delta_t.setToolTip(
            "ΔT ON  — Time column shows real timestamp (s)\n"
            "ΔT OFF — Time column shows cycle time (ms) since last same-ID frame"
        )
        self._tb_delta_t.triggered.connect(self._on_delta_t_toggled)
        tb.addAction(self._tb_delta_t)

        # Combine/Unique toggle — latest value per ID
        self._tb_combine = QAction("⊞ Combine", self)
        self._tb_combine.setCheckable(True)
        self._tb_combine.setChecked(False)
        self._tb_combine.setToolTip(
            "Combine OFF — all frames in chronological order\n"
            "Combine ON  — one row per CAN ID, updated in-place (latest value)"
        )
        self._tb_combine.triggered.connect(self._on_combine_toggled)
        tb.addAction(self._tb_combine)

        # These tools belong to the Trace page only
        self._trace_only_actions = [self._tb_clear, self._tb_save_log, sep_b, self._tb_import_dbc,
                                    sep_c, self._tb_delta_t, self._tb_combine]
        self._update_toolbar_for_page(self._pages.currentIndex())

    # ---- Status bar ------------------------------------------------------

    def _build_statusbar(self) -> None:
        sb = self.statusBar()

        self._sb_state   = QLabel("  Disconnected  ")
        self._sb_dbc     = QLabel("  DBC: None  ")
        self._sb_iface   = QLabel()
        self._sb_rx      = QLabel("  Rx: 0  ")
        self._sb_tx      = QLabel("  Tx: 0  ")

        for lbl in (self._sb_state, self._sb_dbc, self._sb_iface,
                    self._sb_rx, self._sb_tx):
            sb.addWidget(lbl)
            sb.addWidget(self._sep())

    @staticmethod
    def _sep() -> QLabel:
        return QLabel("|")

    # ======================================================================
    # UI state management
    # ======================================================================

    def _refresh_ui_state(self) -> None:
        c = self._connected
        r = self._running

        self._tb_connect.setEnabled(not c)
        self._tb_disconnect.setEnabled(c)
        self._sidebar.set_run_enabled(c and not r, c and r)
        self._send_panel.set_enabled(c and r)
        self._uds_panel.set_enabled(c and r)

        if c and r:
            brief, detail = self._connection_text()
            self._sb_state.setText(f"  ● Running — {brief}  ")
            self._sidebar.set_connection("running", "● Running", detail, True)
        elif c:
            self._sb_state.setText("  ● Connected (paused)  ")
            self._sidebar.set_connection("paused", "● Connected (paused)", "Press Start to begin measuring", True)
        else:
            self._sb_state.setText("  ○ Disconnected  ")
            self._sidebar.set_connection("disconnected", "○ Disconnected", "No interface connected", False)

        self._sb_rx.setText(f"  Rx: {self._rx_count}  ")
        self._sb_tx.setText(f"  Tx: {self._tx_count}  ")
        self._sidebar.set_counters(self._rx_count, self._tx_count)

    def _connection_text(self) -> tuple:
        """(one line for the status bar, text for the connection card) naming the assigned CAN channels.

        One channel is described by its hardware alone; with several every line starts with CANn.
        """
        cfgs = self._last_cfgs
        if len(cfgs) == 1:
            cfg = cfgs[0]
            brief = f"{cfg.get('interface', '')}  ch:{cfg.get('channel', '')}  {cfg.get('bitrate', '')} bps"
            return brief, describe_config(cfg)
        brief = ",  ".join(f"{bus_label(c['bus'])} {c.get('interface', '')}:{c.get('channel', '')}" for c in cfgs)
        detail = "\n".join(f"{bus_label(c['bus'])}  {describe_config(c)}" for c in cfgs)
        return brief, detail

    # ======================================================================
    # Toolbar / menu slots
    # ======================================================================

    @pyqtSlot()
    def _on_connect_button(self) -> None:
        """The navigation panel's Connect / Disconnect button."""
        if self._connected:
            self._on_disconnect()
        else:
            self._on_connect()

    def _set_theme(self, name: str) -> None:
        if name != theme.name():
            theme.set_theme(name, QApplication.instance())

    def _toggle_theme(self) -> None:
        theme.toggle(QApplication.instance())

    def _on_theme_toggled(self, dark: bool) -> None:
        self._set_theme("dark" if dark else "light")

    def _on_theme_changed(self, _name: str = "") -> None:
        """Keep the menu / navigation switch in step and repaint what the stylesheet cannot reach."""
        self._theme_actions[theme.name()].setChecked(True)
        self._sidebar.set_dark(theme.is_dark())
        self._trace_view.viewport().update()

    @pyqtSlot()
    def _on_connect(self) -> None:
        dlg = ConnectDialog(self, self._last_cfgs)
        if dlg.exec_():
            cfgs = dlg.get_configs()
            self._last_cfgs = cfgs
            self._set_channels(cfgs)
            self._do_connect(cfgs)

    def _set_channels(self, cfgs: list) -> None:
        """Offer the assigned CAN channels wherever a frame can be sent."""
        buses = [cfg["bus"] for cfg in cfgs]
        self._send_panel.set_channels(buses)
        self._uds_panel.set_channels(buses)

    def _do_connect(self, cfgs: list) -> None:
        # Tear down any existing connection
        self._do_disconnect_worker()

        self._worker = CANWorker(configs=cfgs)
        self._worker.connected.connect(self._on_worker_connected)
        self._worker.disconnected.connect(self._on_worker_disconnected)
        self._worker.error_occurred.connect(self._on_worker_error)
        self._worker.message_received.connect(self._on_message_received)
        self._worker.start()

    @pyqtSlot()
    def _on_disconnect(self) -> None:
        self._send_panel.stop_periodic()
        self._running   = False
        self._connected = False
        self._do_disconnect_worker()
        self._refresh_ui_state()

    def _do_disconnect_worker(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker = None

    @pyqtSlot()
    def _on_start(self) -> None:
        if not self._connected:
            return
        self._running    = True
        self._start_time = time.monotonic()
        self._pending.clear()
        self._signal_monitor.clear_data()   # reset plot time-base
        self._refresh_ui_state()

    @pyqtSlot()
    def _on_stop(self) -> None:
        self._running = False
        self._send_panel.stop_periodic()
        self._refresh_ui_state()

    @pyqtSlot()
    def _on_clear(self) -> None:
        self._trace_model.clear()
        self._pending.clear()
        self._rx_count = 0
        self._tx_count = 0
        self._signal_monitor.clear_data()
        self._decode_label.setText(
            "<i>Select a trace row to see decoded signal values...</i>"
        )
        self._refresh_ui_state()

    @pyqtSlot()
    def _on_save_log(self) -> None:
        last_dir = self._settings.value("last_log_dir", "")
        default = os.path.join(
            last_dir, time.strftime("trace_%Y%m%d_%H%M%S.csv")
        )
        path, _ = QFileDialog.getSaveFileName(
            self, "Save Trace Log", default, "CSV files (*.csv);;All files (*)"
        )
        if not path:
            return
        try:
            count = self._trace_model.save_csv(path)
        except OSError as exc:
            QMessageBox.critical(self, "Save Log", f"Could not save log:\n{exc}")
            return
        self._settings.setValue("last_log_dir", os.path.dirname(path))
        self.statusBar().showMessage(f"Saved {count} rows to {path}", 5000)

    @pyqtSlot()
    def _on_import_dbc(self) -> None:
        last_dir = self._settings.value("last_dbc_dir", "")
        path, _ = QFileDialog.getOpenFileName(
            self, "Import DBC File", last_dir,
            "DBC Files (*.dbc);;All Files (*.*)"
        )
        if not path:
            return
        ok, msg = self._dbc.load(path)
        if ok:
            self._settings.setValue("last_dbc_path", path)
            self._settings.setValue("last_dbc_dir", os.path.dirname(path))
            short = path.replace("\\", "/").split("/")[-1]
            self._sb_dbc.setText(f"  DBC: {short}  ")
            # Sync DBC Explorer and reset Signal Monitor
            self._signal_monitor.clear_all_signals()
            self._dbc_explorer.set_dbc(self._dbc)
            self._send_panel.set_dbc(self._dbc)
            QMessageBox.information(self, "DBC Loaded", msg)
        else:
            QMessageBox.critical(self, "DBC Load Error", msg)

    @pyqtSlot(bool)
    def _on_toggle_autoscroll(self, checked: bool) -> None:
        self._auto_scroll = checked

    # ======================================================================
    # CAN worker signals
    # ======================================================================

    @pyqtSlot()
    def _on_worker_connected(self) -> None:
        self._connected = True
        self._refresh_ui_state()

    @pyqtSlot()
    def _on_worker_disconnected(self) -> None:
        if self._connected:
            self._connected = False
            self._running   = False
            self._refresh_ui_state()

    @pyqtSlot(str)
    def _on_worker_error(self, err: str) -> None:
        self._connected = False
        self._running   = False
        self._refresh_ui_state()
        QMessageBox.critical(self, "CAN Interface Error", err)

    @pyqtSlot(object)
    def _on_message_received(self, msg: Any) -> None:
        """Called from the Qt event loop (queued connection from worker thread)."""
        if self._running:
            self._pending.append(msg)
            self._uds_panel.on_frame_received(msg)   # bypass buffer for ISO-TP timing

    # ======================================================================
    # Send
    # ======================================================================

    @pyqtSlot(object)
    def _on_send_requested(self, msg: Any) -> None:
        if self._worker is None or not self._running:
            return
        bus = message_bus(msg)
        if bus not in self._worker.buses:
            self.statusBar().showMessage(
                f"{bus_label(bus)} is not connected - assign hardware to it in CAN > Connect…", 6000)
            return
        if self._worker.send(msg):
            self._tx_count += 1
            ts       = time.monotonic() - self._start_time
            name     = self._dbc.get_message_name(msg.arbitration_id)
            data_str = " ".join(f"{b:02X}" for b in msg.data)
            decoded_dict, decoded_str = self._dbc.decode_with_str(
                msg.arbitration_id, bytes(msg.data)
            )
            entry = TraceEntry(
                idx=self._trace_model.next_index(),
                timestamp=ts,
                channel=bus_label(bus),
                msg_id=msg.arbitration_id,
                name=name,
                direction="Tx",
                dlc=msg.dlc,
                length=len(msg.data),
                data_str=data_str,
                decoded=decoded_str,
            )
            self._trace_model.add_entry(entry, decoded_dict)
            if decoded_dict:
                self._signal_monitor.push_decoded(ts, decoded_dict)
            if self._auto_scroll and not self._tb_combine.isChecked():
                self._trace_view.scrollToBottom()
            self._refresh_ui_state()

    # ======================================================================
    # Flush timer — process pending messages in the GUI thread
    # ======================================================================

    @pyqtSlot()
    def _flush_pending(self) -> None:
        if not self._pending:
            return

        # Drain up to 500 messages per tick to keep the UI responsive
        budget = 500
        scroll_needed = False

        while self._pending and budget > 0:
            msg = self._pending.popleft()
            budget -= 1

            self._rx_count += 1
            ts       = time.monotonic() - self._start_time
            ch       = bus_label(message_bus(msg))
            name     = self._dbc.get_message_name(msg.arbitration_id)
            data_str = " ".join(f"{b:02X}" for b in msg.data)
            decoded_dict, decoded_str = self._dbc.decode_with_str(
                msg.arbitration_id, bytes(msg.data)
            )

            entry = TraceEntry(
                idx=self._trace_model.next_index(),
                timestamp=ts,
                channel=ch,
                msg_id=msg.arbitration_id,
                name=name,
                direction="Rx",
                dlc=msg.dlc,
                length=len(msg.data),
                data_str=data_str,
                decoded=decoded_str,
            )
            self._trace_model.add_entry(entry, decoded_dict)
            if decoded_dict:
                self._signal_monitor.push_decoded(ts, decoded_dict)
            scroll_needed = True

        if scroll_needed and self._auto_scroll and not self._tb_combine.isChecked():
            self._trace_view.scrollToBottom()

        self._refresh_ui_state()

    # ======================================================================
    # Trace row selection — show decoded signals
    # ======================================================================

    @pyqtSlot(QModelIndex, QModelIndex)
    def _on_trace_row_changed(
        self, current: QModelIndex, _prev: QModelIndex
    ) -> None:
        if not current.isValid():
            return
        item = current.internalPointer()

        # Resolve the TraceEntry — works for both message and signal rows
        if isinstance(item, MessageItem):
            entry = item.entry
        elif isinstance(item, SignalItem):
            parent = item.parent_item()
            if parent is None:
                return
            entry = parent.entry
        else:
            return

        parts = [
            f"<b>{entry.name or f'{entry.msg_id:03X}h'}</b>",
            f"&nbsp;&nbsp;ID: {entry.msg_id:03X}h",
            f"&nbsp;&nbsp;Time: {entry.timestamp:.4f} s",
            f"&nbsp;&nbsp;ΔT: {entry.delta_t * 1000:.2f} ms",
            f"&nbsp;&nbsp;Data: {entry.data_str}",
        ]
        if entry.decoded:
            parts.append(f"&nbsp;&nbsp;│&nbsp;&nbsp;<b>Signals:</b> {entry.decoded}")
        self._decode_label.setText("".join(parts))

    # ======================================================================
    # Scroll tracking
    # ======================================================================

    @pyqtSlot(int)
    def _on_trace_scrolled(self, value: int) -> None:
        sb = self._trace_view.verticalScrollBar()
        at_bottom = (value >= sb.maximum() - 4)
        if at_bottom != self._auto_scroll:
            self._auto_scroll = at_bottom
            self._auto_scroll_action.setChecked(at_bottom)

    # ======================================================================
    # DBC Explorer slots
    # ======================================================================

    @pyqtSlot(int, str, int)
    def _on_dbc_transmit(self, msg_id: int, name: str, dlc: int) -> None:
        """Pre-fill the Send panel from a DBC message selection."""
        self._send_panel.load_dbc_message(msg_id, dlc)

    @pyqtSlot(str, int)
    def _on_signal_monitored(self, sig_name: str, _msg_id: int) -> None:
        """Add signal to monitor and switch to the Signal Monitor tab."""
        self._signal_monitor.add_signal(sig_name)
        self._select_page(self._pages.indexOf(self._monitor_page))

    # ======================================================================
    # Trace toolbar toggle slots
    # ======================================================================

    @pyqtSlot(bool)
    def _on_delta_t_toggled(self, checked: bool) -> None:
        """Checked = real timestamps (s); unchecked = cycle time (ms)."""
        self._tb_delta_t.setText("ΔT  Real Time" if checked else "ΔT  Cycle Time")
        self._trace_model.set_delta_t(checked)

    @pyqtSlot(bool)
    def _on_combine_toggled(self, checked: bool) -> None:
        """Checked = unique mode (latest value per CAN ID)."""
        self._trace_model.set_unique_mode(checked)
        if not checked and self._auto_scroll:
            self._trace_view.scrollToBottom()

    # ======================================================================
    # Session restore
    # ======================================================================

    def _restore_last_dbc(self) -> None:
        path = self._settings.value("last_dbc_path", "")
        if path and os.path.isfile(path):
            ok, _ = self._dbc.load(path)
            if ok:
                short = path.replace("\\", "/").split("/")[-1]
                self._sb_dbc.setText(f"  DBC: {short}  ")
                self._dbc_explorer.set_dbc(self._dbc)
                self._send_panel.set_dbc(self._dbc)

    def _restore_last_dll(self) -> None:
        path = self._settings.value("last_dll_path", "")
        if not path:
            return
        if not os.path.isfile(path):
            self._settings.remove("last_dll_path")
            return
        self._uds_panel._load_dll(path, persist=False)

    # ======================================================================
    # Close
    # ======================================================================

    def closeEvent(self, event: QCloseEvent) -> None:
        self._send_panel.stop_periodic()
        self._do_disconnect_worker()
        event.accept()
