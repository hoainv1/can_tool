"""
ConnectDialog — modal dialog for assigning CAN hardware to the tool's CAN channels.

The tool has four logical channels, CAN1 ... CAN4 (see core.channels).  The list on the left shows what
each one is assigned to; the form on the right edits the selected one: interface, hardware channel and
bitrate.  A channel that is not ticked "Use this channel" stays closed.

Supports all common python-can backends including ICS ValueCAN (neovi).  For Vector, neoVI, PCAN,
Kvaser, IXXAT and USB2CAN the channel is picked from a dropdown of the hardware that is attached;
for the others (SocketCAN, slcan, virtual) it is typed.
"""
from __future__ import annotations
import os
import sys
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from PyQt5.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QGroupBox,
    QLabel, QComboBox, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QHBoxLayout,
    QSpinBox, QPushButton, QWidget,
)
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QBrush

from ui import theme
from core.can_worker import (
    DETECTABLE_INTERFACES, find_vector_runtime_dirs, list_interface_channels,
)
from core.channels import (
    BUSES, DEFAULT_BUS, ChannelConfig, bus_label, describe_config, duplicate_pairs, normalize_configs,
    same_hardware,
)

try:
    import ics  # noqa: F401
    _ICS_AVAILABLE = True
except ImportError:
    _ICS_AVAILABLE = False


# ---------------------------------------------------------------------------
# Interface table  (display_name, python-can interface key)
# ---------------------------------------------------------------------------

INTERFACES = [
    ("ICS ValueCAN / neoVI",          "neovi"),
    ("Vector (CANalyzer / CANoe HW)", "vector"),
    ("PEAK PCAN",                     "pcan"),
    ("Kvaser",                        "kvaser"),
    ("IXXAT",                         "ixxat"),
    ("SocketCAN (Linux)",             "socketcan"),
    ("Serial-line CAN (slcan)",       "slcan"),
    ("USB2CAN",                       "usb2can"),
    ("Virtual (software test bus)",   "virtual"),
]

BITRATES = [
    "1000000", "800000", "500000", "250000", "125000",
    "100000",  "50000",  "20000",  "10000",
]

# Default channel hint per interface
_CHANNEL_HINTS: Dict[str, str] = {
    "neovi":     "1",
    "vector":    "0",
    "pcan":      "PCAN_USBBUS1",
    "kvaser":    "0",
    "ixxat":     "0",
    "socketcan": "vcan0",
    "slcan":     "COM3",
    "usb2can":   "0",
    "virtual":   "0",
}

# What to install when nothing is detected (the driver is not part of CAN_Tool.exe)
_DRIVER_ADVICE: Dict[str, str] = {
    "neovi":   "the Intrepid neoVI driver (icsneo40.dll; installed with Vehicle Spy / the Intrepid driver setup)",
    "vector":  "the Vector driver (installed with CANoe / CANalyzer, or with Vector Driver Setup)",
    "pcan":    "the PEAK PCAN driver (PCAN-Basic)",
    "kvaser":  "the Kvaser drivers (CANlib)",
    "ixxat":   "the IXXAT VCI driver",
    "usb2can": "the USB2CAN (8devices) driver",
}
_NAME: Dict[str, str] = {key: label for label, key in INTERFACES}

# Channel value + neoVI device serial of a dropdown entry
_Choice = Tuple[str, Optional[str]]


class ConnectDialog(QDialog):
    def __init__(
        self,
        parent=None,
        last_config: Any = None,
    ) -> None:
        """``last_config``: what was connected last — a list of channel configs (each with its ``bus``) or
        one config dict (no ``bus``: CAN1, the format of older versions)."""
        super().__init__(parent)
        self.setWindowTitle("Connect to CAN Interface")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setMinimumWidth(760)
        self._cfgs: Dict[int, Optional[ChannelConfig]] = {bus: None for bus in BUSES}   # None = not used
        self._cur: int = DEFAULT_BUS          # the channel the form on the right edits
        self._loading = False                 # True while the form is being filled from code
        self._build_ui()

        last = normalize_configs(last_config)
        for cfg in last:
            self._cfgs[cfg["bus"]] = dict(cfg)
        self._select_bus(last[0]["bus"] if last else DEFAULT_BUS)
        if not last:
            # Default to ICS ValueCAN / neoVI for this project: CAN1 is the channel in use
            self.use_cb.setChecked(True)
        self._refresh_list()
        self._update_ok()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        body = QHBoxLayout()
        body.setSpacing(10)
        root.addLayout(body)

        # ── The four CAN channels and what each one is assigned to ──────
        left = QVBoxLayout()
        left.addWidget(QLabel("CAN channels"))
        self.channel_list = QListWidget()
        self.channel_list.setFixedWidth(270)
        self.channel_list.setToolTip("Pick a CAN channel, then assign hardware to it on the right")
        for bus in BUSES:
            self.channel_list.addItem(QListWidgetItem(bus_label(bus)))
        left.addWidget(self.channel_list, 1)
        body.addLayout(left)

        grp = QGroupBox()
        self._grp = grp
        grp_lay = QVBoxLayout(grp)
        self.use_cb = QCheckBox("Use this channel")
        self.use_cb.setToolTip("Open this CAN channel when connecting; leave it unticked to keep it closed")
        grp_lay.addWidget(self.use_cb)
        self._editor = QWidget()                # everything that is edited per channel
        grp_lay.addWidget(self._editor)
        grp_lay.addStretch(1)
        form = QFormLayout(self._editor)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(Qt.AlignRight)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)

        # Interface type
        self.iface_combo = QComboBox()
        for label, _ in INTERFACES:
            self.iface_combo.addItem(label)
        form.addRow("Interface:", self.iface_combo)

        # Warning label (hidden by default)
        self._warn_lbl = QLabel()
        self._warn_lbl.setWordWrap(True)
        theme.styled(
            self._warn_lbl,
            "color:{warn}; background:{warn_bg};"
            "border:1px solid {warn_border}; border-radius:8px; padding:4px;",
        )
        self._warn_lbl.hide()
        form.addRow("", self._warn_lbl)

        # Channel: a dropdown of the attached hardware for Vector / neoVI / PCAN / Kvaser / IXXAT /
        # USB2CAN (a wrong Vector index fails with XL_ERR_INVALID_CHANNEL_MASK); typed for the rest.
        # Only Vector's dropdown is fixed: the others can also be typed into (e.g. neoVI "HSCAN3").
        self.channel_edit = QLineEdit()
        self.channel_combo = QComboBox()
        self.channel_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.channel_combo.setMinimumContentsLength(28)     # room for e.g. PCAN_USBBUS1 when nothing is listed
        self.channel_combo.setInsertPolicy(QComboBox.NoInsert)
        self._refresh_btn = QPushButton("Refresh")
        self._refresh_btn.setAutoDefault(False)
        self._refresh_btn.setToolTip("Search for the attached CAN hardware again")
        self._refresh_btn.clicked.connect(self._refresh_channels)
        chan_box = QWidget()
        chan_lay = QHBoxLayout(chan_box)
        chan_lay.setContentsMargins(0, 0, 0, 0)
        chan_lay.addWidget(self.channel_edit, 1)
        chan_lay.addWidget(self.channel_combo, 1)
        chan_lay.addWidget(self._refresh_btn)
        form.addRow("Channel:", chan_box)
        self.channel_combo.hide()
        self._refresh_btn.hide()

        # Bitrate
        self.bitrate_combo = QComboBox()
        self.bitrate_combo.addItems(BITRATES)
        self.bitrate_combo.setCurrentText("125000")
        self._bitrate_note = QLabel(
            "<small><i>Bitrate ignored for neovi and SocketCAN</i></small>"
        )
        form.addRow("Bitrate (bps):", self.bitrate_combo)
        form.addRow("", self._bitrate_note)

        body.addWidget(grp, 1)

        # Problems with the assignment as a whole (two channels on one hardware channel, nothing used)
        self._conflict_lbl = QLabel()
        self._conflict_lbl.setWordWrap(True)
        theme.styled(
            self._conflict_lbl,
            "color:{warn}; background:{warn_bg};"
            "border:1px solid {warn_border}; border-radius:8px; padding:4px;",
        )
        self._conflict_lbl.hide()
        root.addWidget(self._conflict_lbl)

        # OK / Cancel
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self._ok_btn = buttons.button(QDialogButtonBox.Ok)
        root.addWidget(buttons)

        # Connected last: the slots touch the widgets created above
        self.iface_combo.currentIndexChanged.connect(self._on_iface_changed)
        self.channel_combo.currentIndexChanged.connect(self._on_editor_changed)
        self.channel_combo.editTextChanged.connect(self._on_editor_changed)
        self.channel_edit.textChanged.connect(self._on_editor_changed)
        self.bitrate_combo.currentIndexChanged.connect(self._on_editor_changed)
        self.use_cb.toggled.connect(self._on_use_toggled)
        self.channel_list.currentRowChanged.connect(self._on_row_changed)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _iface(self) -> str:
        return INTERFACES[self.iface_combo.currentIndex()][1]

    def _uses_dropdown(self) -> bool:
        return self._iface() == "vector" or self._iface() in DETECTABLE_INTERFACES

    def _update_channel_hint(self) -> None:
        # Called when the interface changes.  A channel typed for the previous
        # interface is meaningless for the new one (e.g. neoVI's default "1"
        # would otherwise stay behind and be used as a Vector global channel
        # index), so always reset to the new interface's default.
        # _apply() sets the saved channel *after* switching the interface.
        hint = _CHANNEL_HINTS.get(self._iface(), "0")
        self.channel_edit.setPlaceholderText(hint)
        self.channel_edit.setText(hint)

    @contextmanager
    def _quiet(self) -> Iterator[None]:
        """Changes made to the form while this is active are not taken as the user's edits."""
        before = self._loading
        self._loading = True
        try:
            yield
        finally:
            self._loading = before

    def _on_iface_changed(self) -> None:
        if self._loading:
            return
        with self._quiet():
            self._update_channel_hint()
            self._update_channel_widgets(preferred=None)
        self._store_current()

    # -- the four CAN channels ----------------------------------------------------

    def _on_row_changed(self, row: int) -> None:
        if not self._loading and row >= 0:
            self._select_bus(BUSES[row])

    def _on_use_toggled(self, checked: bool) -> None:
        self._editor.setEnabled(checked)
        if not self._loading:
            self._store_current()

    def _on_editor_changed(self, *_args: Any) -> None:
        if not self._loading:
            self._store_current()

    def _select_bus(self, bus: int) -> None:
        """Make ``bus`` the channel the form edits, filling the form from its assignment."""
        self._cur = bus
        with self._quiet():
            self.channel_list.setCurrentRow(BUSES.index(bus))
            self._grp.setTitle(f"{bus_label(bus)}  -  hardware")
            cfg = self._cfgs[bus]
            self.use_cb.setChecked(cfg is not None)
            self._editor.setEnabled(cfg is not None)
            if cfg is not None:
                self._apply(cfg)
            else:
                self._suggest(bus)

    def _suggest(self, bus: int) -> None:
        """Fill the form for a channel that is not used yet: the interface and bitrate of a channel that
        is, on the first hardware channel none of the others uses (ICS neoVI at 125000 bps if none is)."""
        others = [cfg for b, cfg in self._cfgs.items() if cfg is not None and b != bus]
        model = others[0] if others else {"interface": "neovi", "bitrate": 125000}
        for i, (_, key) in enumerate(INTERFACES):
            if key == model["interface"]:
                self.iface_combo.setCurrentIndex(i)
                break
        self.bitrate_combo.setCurrentText(str(model.get("bitrate", "125000")))
        self._update_channel_hint()
        self._update_channel_widgets(preferred=None)
        if not self._uses_dropdown():
            return
        for i in range(self.channel_combo.count()):
            data = self.channel_combo.itemData(i)
            if data is None:
                continue
            candidate = {"interface": self._iface(), "channel": data[0], "serial": data[1]}
            if not any(same_hardware(candidate, other) for other in others):
                self.channel_combo.setCurrentIndex(i)
                return

    def _store_current(self) -> None:
        """Take the form as the assignment of the channel it edits."""
        if self.use_cb.isChecked():
            self._cfgs[self._cur] = {**self.get_config(), "bus": self._cur}
        else:
            self._cfgs[self._cur] = None
        self._refresh_list()
        self._update_ok()

    def _refresh_list(self) -> None:
        clashing = {bus for pair in duplicate_pairs(self.get_configs()) for bus in pair}
        dim = QBrush(theme.qcolor("text_dim"))
        for bus in BUSES:
            item = self.channel_list.item(BUSES.index(bus))
            cfg = self._cfgs[bus]
            head = bus_label(bus) + ("   ⚠ same hardware as another channel" if bus in clashing else "")
            item.setText(f"{head}\n{describe_config(cfg) if cfg else 'not used'}")
            item.setForeground(QBrush() if cfg else dim)

    def _update_ok(self) -> None:
        """OK is possible when at least one channel is in use and every one of them is complete and
        has hardware of its own; otherwise say what is wrong."""
        used = self.get_configs()
        problems: List[str] = []
        if not used:
            problems.append("⚠  Tick \"Use this channel\" for at least one CAN channel.")
        for a, b in duplicate_pairs(used):
            problems.append(f"⚠  {bus_label(a)} and {bus_label(b)} use the same hardware channel - "
                            "give each CAN channel its own.")
        unset = [bus_label(cfg["bus"]) for cfg in used if not str(cfg.get("channel", "")).strip()]
        if unset:
            problems.append(f"⚠  {', '.join(unset)}: no hardware channel selected.")
        self._conflict_lbl.setText("\n".join(problems))
        self._conflict_lbl.setVisible(bool(problems))
        self._ok_btn.setEnabled(not problems)

    # -- pick from the hardware that is attached ------------------------------

    def _current_choice(self) -> Optional[_Choice]:
        """(channel, serial) of what the dropdown shows: an entry, or the text typed into it."""
        combo = self.channel_combo
        data = combo.currentData()
        if data is not None and combo.currentText() == combo.itemText(combo.currentIndex()):
            return (data[0], data[1])
        text = combo.currentText().strip() if combo.isEditable() else ""
        return (text, None) if text else None

    def _refresh_channels(self) -> None:
        with self._quiet():
            self._update_channel_widgets(preferred=self._current_choice())
        self._store_current()

    def _update_channel_widgets(self, preferred: Optional[_Choice]) -> None:
        """Show the dropdown for Vector / neoVI / PCAN ..., the text box for everything else.

        Vector lists only the channels whose active bus type is CAN: any other global channel index
        fails in xlOpenPort with XL_ERR_INVALID_CHANNEL_MASK (204), so nothing else can be typed and OK
        stays disabled while there is none (the channel comes out empty, see _update_ok).  For the other
        interfaces nothing detected is no reason to block: the channel can be typed (a driver that
        python-can cannot list may still work).
        ``preferred`` (channel, serial) is re-selected if it is still present, otherwise the first entry.
        """
        use_dropdown = self._uses_dropdown()
        self.channel_edit.setVisible(not use_dropdown)
        self.channel_combo.setVisible(use_dropdown)
        self._refresh_btn.setVisible(use_dropdown)
        if not use_dropdown:
            self._update_warnings(found=None)
            return

        iface = self._iface()
        channels = list_interface_channels(iface)
        combo = self.channel_combo
        combo.clear()
        combo.setEditable(iface != "vector")
        for ch in channels:
            combo.addItem(ch["label"], (ch["channel"], ch["serial"]))

        if channels:
            pos = self._find_choice(preferred)
            if pos >= 0:
                combo.setCurrentIndex(pos)
            elif preferred is not None and combo.isEditable() and preferred[0]:
                combo.setEditText(preferred[0])             # a channel typed earlier
            else:
                combo.setCurrentIndex(0)
        elif iface == "vector":
            combo.addItem("(no CAN channel found - install the driver, connect the device, then Refresh)", None)
        else:
            hint = _CHANNEL_HINTS.get(iface, "0")
            combo.lineEdit().setPlaceholderText(hint)
            combo.setEditText(preferred[0] if preferred and preferred[0] else hint)

        combo.setEnabled(bool(channels) or iface != "vector")
        self._update_warnings(found=len(channels))

    def _find_choice(self, preferred: Optional[_Choice]) -> int:
        if preferred is None:
            return -1
        combo = self.channel_combo
        entries = [(None if (d := combo.itemData(i)) is None else (d[0], d[1])) for i in range(combo.count())]
        if preferred in entries:
            return entries.index(preferred)
        for i, data in enumerate(entries):                  # same channel, other (or unknown) device
            if data is not None and data[0] == preferred[0] and (preferred[1] is None or data[1] is None):
                return i
        return -1

    def _update_warnings(self, found: Optional[int]) -> None:
        """Warn about what is missing; ``found`` = number of channels detected (None: not a detectable interface)."""
        iface = self._iface()
        lines: List[str] = []
        if iface == "neovi" and not _ICS_AVAILABLE:
            lines.append("⚠  python-ics is not installed.  "
                         "The neovi backend requires it:\n  pip install python-ics")
        elif iface == "vector":
            has_runtime, searched = self._check_vector_runtime()
            if not has_runtime:
                joined = "\n".join(f"  - {p}" for p in searched) if searched else "  - (no Vector XL Driver Library bin folder found)"
                lines.append(
                    "⚠  Vector XL API runtime DLL was not detected.\n"
                    "Expected: vxlapi64.dll for 64-bit Python (or vxlapi.dll for 32-bit).\n"
                    "Searched folders:\n"
                    f"{joined}\n"
                    "Tip: set env VAR VECTOR_XL_DLL_DIR to your bin folder, e.g.\n"
                    "  C:\\Users\\Public\\Documents\\Vector\\XL Driver Library ...\\bin"
                )
        if found == 0 and iface in _DRIVER_ADVICE:
            lines.append(
                f"⚠  No {_NAME[iface]} hardware found.\n"
                f"Before using it, install {_DRIVER_ADVICE[iface]} on this PC "
                "(it is not part of CAN Tool), connect the device, then press Refresh."
            )
        if lines:
            self._warn_lbl.setText("\n\n".join(lines))
            self._warn_lbl.show()
        else:
            self._warn_lbl.hide()

    def _check_vector_runtime(self) -> tuple[bool, list[str]]:
        if os.name != "nt":
            return True, []

        valid_dirs = find_vector_runtime_dirs()
        dll_name = "vxlapi64.dll" if sys.maxsize > 2**32 else "vxlapi.dll"
        for d in valid_dirs:
            if os.path.isfile(os.path.join(d, dll_name)):
                return True, valid_dirs

        return False, valid_dirs

    def _apply(self, cfg: Dict[str, Any]) -> None:
        """Show ``cfg`` in the form (only called while the form is quiet, see _select_bus)."""
        iface = cfg.get("interface", "")
        for i, (_, key) in enumerate(INTERFACES):
            if key == iface:
                self.iface_combo.setCurrentIndex(i)
                break
        channel = str(cfg.get("channel", "")).strip()
        self.channel_edit.setPlaceholderText(_CHANNEL_HINTS.get(self._iface(), "0"))
        self.channel_edit.setText(channel)
        self.bitrate_combo.setCurrentText(str(cfg.get("bitrate", "125000")))
        self._update_channel_widgets(preferred=(channel, cfg.get("serial") or None))

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def get_configs(self) -> List[ChannelConfig]:
        """The channel configs of every CAN channel in use, each with its ``bus`` number, ascending."""
        return [dict(cfg) for bus in BUSES if (cfg := self._cfgs[bus]) is not None]

    def get_config(self) -> Dict[str, Any]:
        """What the form shows right now (no ``bus``): the channel that is selected in the list."""
        serial: Optional[str] = None
        if self._uses_dropdown():
            choice = self._current_choice()
            channel, serial = choice if choice else ("", None)
        else:
            channel = self.channel_edit.text().strip()
        cfg: Dict[str, Any] = {
            "interface": self._iface(),
            "channel":   channel,
            "bitrate":   int(self.bitrate_combo.currentText()),
        }
        if serial:
            cfg["serial"] = serial           # neoVI: which of several attached devices
        return cfg
