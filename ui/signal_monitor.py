"""
SignalMonitor — real-time signal plotting widget.

Each monitored signal gets its own subplot stacked vertically.
All subplots share the same X-axis (time in seconds) so pan/zoom
is synchronised across all signals — similar to an oscilloscope view.

Requirements
------------
    pip install pyqtgraph numpy

If pyqtgraph is not installed a placeholder message is shown instead.
"""
from __future__ import annotations

import collections
import weakref
from typing import Dict

try:
    import pyqtgraph as pg
    import numpy as np
    pg.setConfigOptions(antialias=True)
    PG_AVAILABLE = True
except ImportError:
    PG_AVAILABLE = False

from PyQt5.QtCore    import Qt, QTimer
from PyQt5.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from ui import theme

# Colour palette for individual signal curves.  These are data-series colours, not UI chrome, so
# they are deliberately the same in both themes: mid-tone hues that read on a white card and on a
# dark one (no near-black / near-white / pale pastel entries).  Plot background, axes, text and grid
# come from the theme (see _style_plot).
_COLOURS = [
    "#EF4444",  # red
    "#3B82F6",  # blue
    "#22C55E",  # green
    "#F97316",  # orange
    "#A855F7",  # purple
    "#06B6D4",  # cyan
    "#EC4899",  # pink
    "#84CC16",  # lime
    "#EAB308",  # yellow
    "#78909C",  # blue-grey
]


class SignalMonitor(QWidget):
    """
    Plots decoded CAN signal values over time.

    Usage (called by MainWindow)
    ----------------------------
      monitor.add_signal(name)               # when DBC signal is checked
      monitor.remove_signal(name)            # when signal is unchecked
      monitor.push_decoded(ts, decoded_dict) # for every Rx message
      monitor.clear_data()                   # on Clear or Start
      monitor.clear_all_signals()            # on DBC reload
    """

    MAX_POINTS: int = 5_000   # ring-buffer depth per signal

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        # sig_name → {times, values, color, pw, curve}
        self._signals: Dict[str, dict] = {}
        self._color_idx = 0
        self._time_window = 30.0
        self._dirty = False

        self._build_ui()

        # plot colours are set on the pyqtgraph widgets themselves, so they follow a theme change here
        ref = weakref.ref(self)

        def _on_theme_change() -> None:
            monitor = ref()
            if monitor is not None:
                monitor._restyle_plots()
        theme.on_change(_on_theme_change)

        self._timer = QTimer(self)
        self._timer.setInterval(100)      # 10 Hz refresh
        self._timer.timeout.connect(self._refresh)
        self._timer.start()

    # ==================================================================
    # UI construction
    # ==================================================================

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(4)

        if not PG_AVAILABLE:
            lbl = QLabel(
                "pyqtgraph is not installed.\n\n"
                "Run:  pip install pyqtgraph numpy"
            )
            lbl.setAlignment(Qt.AlignCenter)
            theme.styled(lbl, "color:{text_dim}; font-size:12px;")
            layout.addWidget(lbl)
            return

        # ── toolbar ──────────────────────────────────────────────────
        tb = QHBoxLayout()
        tb.addWidget(QLabel("Time window:"))

        self._win_combo = QComboBox()
        for w in ("10 s", "30 s", "60 s", "120 s", "300 s"):
            self._win_combo.addItem(w)
        self._win_combo.setCurrentText("30 s")
        self._win_combo.currentTextChanged.connect(self._on_window_changed)
        tb.addWidget(self._win_combo)
        tb.addStretch()

        self._legend_lbl = QLabel()
        self._legend_lbl.setWordWrap(True)
        tb.addWidget(self._legend_lbl)

        clr_btn = QPushButton("Clear data")
        clr_btn.setMinimumWidth(80)
        clr_btn.clicked.connect(self.clear_data)
        tb.addWidget(clr_btn)

        layout.addLayout(tb)

        # ── scroll area that holds the stacked PlotWidgets ────────────
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

        self._inner = QWidget()
        self._vbox  = QVBoxLayout(self._inner)
        self._vbox.setContentsMargins(0, 0, 0, 0)
        self._vbox.setSpacing(2)
        self._vbox.addStretch()           # plots inserted above this

        self._scroll.setWidget(self._inner)
        layout.addWidget(self._scroll)

        # ── placeholder (no signals selected) ─────────────────────────
        self._placeholder = QLabel(
            "No signals selected.\n\n"
            "In the DBC Explorer, tick the ☑ checkbox\n"
            "next to any signal to plot it here."
        )
        self._placeholder.setAlignment(Qt.AlignCenter)
        theme.styled(self._placeholder, "color:{text_faint}; font-size:11px; padding:40px;")
        layout.addWidget(self._placeholder)

        self._scroll.setVisible(False)

    # ==================================================================
    # Public API
    # ==================================================================

    def add_signal(self, sig_name: str) -> None:
        if sig_name in self._signals or not PG_AVAILABLE:
            return

        color = _COLOURS[self._color_idx % len(_COLOURS)]
        self._color_idx += 1

        pw = pg.PlotWidget()
        pw.setFixedHeight(165)
        self._style_plot(pw, sig_name)
        pw.showGrid(x=True, y=True, alpha=0.35)
        pw.setDownsampling(auto=True, mode="peak")
        pw.setClipToView(True)
        pw.getAxis("bottom").enableAutoSIPrefix(False)

        # Link X-axis to the first plot so all plots pan/zoom together
        if self._signals:
            first_pw = next(iter(self._signals.values()))["pw"]
            pw.getPlotItem().setXLink(first_pw.getPlotItem())

        curve = pw.plot(pen=pg.mkPen(color=color, width=2))

        # Insert before the trailing stretch item
        self._vbox.insertWidget(self._vbox.count() - 1, pw)

        self._signals[sig_name] = {
            "times":  collections.deque(maxlen=self.MAX_POINTS),
            "values": collections.deque(maxlen=self.MAX_POINTS),
            "color":  color,
            "pw":     pw,
            "curve":  curve,
        }

        self._placeholder.setVisible(False)
        self._scroll.setVisible(True)
        self._update_legend()

    def remove_signal(self, sig_name: str) -> None:
        if sig_name not in self._signals or not PG_AVAILABLE:
            return

        sig = self._signals.pop(sig_name)
        pw  = sig["pw"]
        self._vbox.removeWidget(pw)
        pw.close()
        pw.deleteLater()

        # Re-establish X-link chain
        pws = [s["pw"] for s in self._signals.values()]
        if pws:
            for p in pws[1:]:
                p.getPlotItem().setXLink(pws[0].getPlotItem())

        if not self._signals:
            self._placeholder.setVisible(True)
            self._scroll.setVisible(False)

        self._update_legend()

    def clear_all_signals(self) -> None:
        """Remove every signal plot (called when DBC is reloaded)."""
        for name in list(self._signals.keys()):
            self.remove_signal(name)
        self._color_idx = 0

    def push_decoded(self, timestamp: float, decoded: dict) -> None:
        """Append decoded signal values. Called from the flush timer."""
        for sig_name, value in decoded.items():
            if sig_name in self._signals:
                try:
                    self._signals[sig_name]["times"].append(timestamp)
                    self._signals[sig_name]["values"].append(float(value))
                    self._dirty = True
                except (TypeError, ValueError):
                    pass

    def clear_data(self) -> None:
        """Clear all collected data points but keep the selected signals."""
        for sig in self._signals.values():
            sig["times"].clear()
            sig["values"].clear()
            if sig["curve"] is not None:
                sig["curve"].setData([], [])
        self._dirty = False

    # ==================================================================
    # Internal helpers
    # ==================================================================

    @staticmethod
    def _style_plot(pw, sig_name: str) -> None:
        """Background, axes, tick/label text and grid of one plot, from the current theme.

        The grid is drawn by pyqtgraph in the axis pen colour (with the alpha given to showGrid),
        so the axis pen is ``text_dim``: grid lines come out as a soft tint of it on any card.
        """
        dim = theme.c("text_dim")
        pw.setBackground(theme.c("card"))
        for side in ("left", "bottom"):
            axis = pw.getAxis(side)
            axis.setPen(dim)
            axis.setTextPen(dim)
        pw.setLabel("left",   sig_name,  color=dim, size="8pt")
        pw.setLabel("bottom", "Time (s)", color=dim, size="7pt")

    def _restyle_plots(self) -> None:
        """Re-apply the theme colours to every plot (theme changed)."""
        if not PG_AVAILABLE:
            return
        for name, sig in self._signals.items():
            try:
                self._style_plot(sig["pw"], name)
            except RuntimeError:      # the plot's C++ object is already gone
                pass

    def _on_window_changed(self, text: str) -> None:
        try:
            self._time_window = float(text.split()[0])
            self._dirty = True
        except (ValueError, IndexError):
            pass

    def _update_legend(self) -> None:
        parts = []
        for name, sig in self._signals.items():
            c = sig["color"]
            parts.append(
                f'<span style="color:{c}; font-weight:bold;">■</span> {name}'
            )
        self._legend_lbl.setText("  ".join(parts))

    def _refresh(self) -> None:
        if not self._dirty or not PG_AVAILABLE or not self._signals:
            return
        self._dirty = False

        # Find the most recent timestamp across all signals
        t_now: float | None = None
        for sig in self._signals.values():
            if sig["times"]:
                last = sig["times"][-1]
                t_now = last if t_now is None else max(t_now, last)

        if t_now is None:
            return

        t_min = t_now - self._time_window

        for sig in self._signals.values():
            if not sig["times"]:
                continue
            t_arr = np.asarray(sig["times"],  dtype=np.float64)
            v_arr = np.asarray(sig["values"], dtype=np.float64)
            mask  = t_arr >= t_min
            sig["curve"].setData(t_arr[mask], v_arr[mask])
            sig["pw"].setXRange(t_min, t_now, padding=0.02)
