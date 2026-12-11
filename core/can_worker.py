"""
CANWorker — QThread that manages python-can Bus lifecycle.

Responsibilities
----------------
* Open the CAN bus(es) (hardware or virtual) in a background thread: one logical channel CAN1 ... CAN4
  per channel config (see core.channels).
* Continuously receive messages and emit them via signal, each stamped with the bus number it came from.
* Allow thread-safe message transmission from the main thread, routed by the bus number in the message.
* Gracefully shut down on stop().
"""
from __future__ import annotations

import copy
import glob
import os
import sys
import threading
from typing import Any, Optional

try:
    import can
    PYTHON_CAN_AVAILABLE = True
except ImportError:
    PYTHON_CAN_AVAILABLE = False

from PyQt5.QtCore import QThread, pyqtSignal

from core.channels import (
    DEFAULT_BUS, bus_label, describe_config, group_configs, group_serial, message_bus, normalize_configs,
)


# ---------------------------------------------------------------------------
# Vector XL helpers (module level so the Connect dialog can reuse them)
# ---------------------------------------------------------------------------

# os.add_dll_directory() handles must stay alive for the process lifetime;
# dropping them removes the directory from the DLL search path again.
_vector_dll_dir_handles: list[Any] = []


def find_vector_runtime_dirs() -> list[str]:
    """Return existing folders that may contain the Vector XL runtime DLL."""
    if os.name != "nt":
        return []

    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

    candidates: list[str] = []
    for key in ("VECTOR_XL_DLL_DIR", "VECTOR_XL_API_DIR", "VECTOR_XL_DRIVER_BIN"):
        val = os.environ.get(key, "").strip()
        if val:
            candidates.append(val)

    # Typical default install locations (including user-provided path pattern)
    candidates.extend(glob.glob(r"C:\\Users\\Public\\Documents\\Vector\\XL Driver Library*\\bin"))
    candidates.extend(glob.glob(r"C:\\Program Files\\Vector\\XL Driver Library*\\bin"))
    candidates.extend(glob.glob(r"C:\\Program Files (x86)\\Vector\\XL Driver Library*\\bin"))
    # Project-local fallback, e.g. can_tool/XL Driver Library 25.xx.xx.x/
    candidates.extend(glob.glob(os.path.join(project_root, "XL Driver Library*")))
    candidates.extend(glob.glob(os.path.join(project_root, "XL Driver Library*", "bin")))
    # Shipped with the exe (build_exe.bat -> installer/package_dist.py): drivers\vector\ next to
    # CAN_Tool.exe.  Last on purpose: a Vector driver installed on the PC is found first.
    # A frozen exe unpacks itself into a temp folder, so project_root is useless there.
    app_dir = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else project_root
    candidates.append(os.path.join(app_dir, "drivers", "vector"))
    candidates.extend(glob.glob(os.path.join(app_dir, "drivers", "XL Driver Library*")))

    seen: set[str] = set()
    valid_dirs: list[str] = []
    for path in candidates:
        for candidate in (path, os.path.join(path, "bin")):
            norm = os.path.normpath(candidate)
            key = os.path.normcase(norm)
            if key in seen:
                continue
            seen.add(key)
            if os.path.isdir(norm):
                valid_dirs.append(norm)
    return valid_dirs


def prepare_vector_runtime() -> list[str]:
    """Best-effort setup of the Vector XL DLL search path (Windows only).

    Must run before python-can imports ``can.interfaces.vector``: that module
    loads the DLL once at import time and never retries.
    """
    valid_dirs = find_vector_runtime_dirs()
    if not valid_dirs:
        return []

    # Ensure DLL discovery for both ctypes and regular dynamic loading
    path_parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    path_keys = {os.path.normcase(os.path.normpath(p)) for p in path_parts}
    for d in reversed(valid_dirs):
        d_key = os.path.normcase(os.path.normpath(d))
        if d_key not in path_keys:
            path_parts.insert(0, d)
            path_keys.add(d_key)
    os.environ["PATH"] = os.pathsep.join(path_parts)

    if hasattr(os, "add_dll_directory") and sys.version_info >= (3, 8):
        _vector_dll_dir_handles.clear()
        for d in valid_dirs:
            try:
                _vector_dll_dir_handles.append(os.add_dll_directory(d))
            except OSError:
                # Keep going; PATH update above may still be enough.
                pass

    return valid_dirs


def list_vector_can_channels() -> list[dict[str, Any]]:
    """Return the Vector channels that currently have CAN as active bus type.

    These are the only channels ``xlOpenPort`` accepts for a CAN port; any other
    global channel index fails with XL_ERR_INVALID_CHANNEL_MASK (204).
    Each entry has: index (global channel index), name, serial, hw_channel
    (0-based), supports_fd.  Returns [] if the driver is missing or no CAN
    channel is present.
    """
    if not PYTHON_CAN_AVAILABLE:
        return []
    prepare_vector_runtime()
    try:
        configs = can.detect_available_configs(interfaces=["vector"])
    except Exception:
        return []

    channels: list[dict[str, Any]] = []
    for cfg in configs:
        vcc = cfg.get("vector_channel_config")
        channels.append({
            "index":       cfg.get("channel_index"),
            "name":        getattr(vcc, "name", "") or "Vector channel",
            "serial":      cfg.get("serial"),
            "hw_channel":  cfg.get("hw_channel"),
            "supports_fd": bool(cfg.get("supports_fd")),
        })
    channels.sort(key=lambda c: (c["index"] is None, c["index"]))
    return channels


def format_vector_channel(ch: dict[str, Any]) -> str:
    """One-line human readable description of an entry from list_vector_can_channels()."""
    hw_ch = ch.get("hw_channel")
    parts = [f"{ch['index']}: {ch['name']}"]
    details = []
    if ch.get("serial"):
        details.append(f"SN {ch['serial']}")
    if hw_ch is not None:
        details.append(f"HW ch {hw_ch + 1}")
    if ch.get("supports_fd"):
        details.append("CAN FD")
    if details:
        parts.append("(" + ", ".join(details) + ")")
    return " ".join(parts)


# Interfaces whose hardware python-can can list (can.detect_available_configs); for every other
# interface (SocketCAN, slcan, virtual) the channel is typed.  Vector has its own, richer list above.
DETECTABLE_INTERFACES = ("neovi", "pcan", "kvaser", "ixxat", "usb2can")

# neoVI: python-can cannot tell which CAN networks a device has, so the first two are offered
# (any other ICS network name, e.g. HSCAN3, can be typed into the editable box).
_NEOVI_NETWORKS = (("1", "HS CAN 1"), ("HSCAN2", "HS CAN 2"))


def format_detected_channel(interface: str, cfg: dict[str, Any]) -> str:
    """One-line description of an entry of ``can.detect_available_configs`` (not used for Vector)."""
    name = cfg.get("device_name") or cfg.get("name") or ""
    serial = cfg.get("serial") or cfg.get("serial_number") or cfg.get("unique_hardware_id")
    parts = [f"{cfg.get('channel')}"]
    if name:
        parts.append(f"- {name}")
    details = []
    if serial:
        details.append(f"SN {serial}")
    if cfg.get("supports_fd"):
        details.append("CAN FD")
    if details:
        parts.append("(" + ", ".join(details) + ")")
    return " ".join(parts)


def list_interface_channels(interface: str) -> list[dict[str, Any]]:
    """Channels of the hardware that is attached right now, for the Connect dialog's dropdown.

    Each entry: ``label`` (text shown), ``channel`` (the value python-can's ``channel`` takes) and
    ``serial`` (neoVI only: which device; None otherwise).  Returns [] if the driver is missing,
    no device is attached or the interface cannot be listed.
    """
    if interface == "vector":
        return [{"label": format_vector_channel(ch), "channel": str(ch["index"]), "serial": None}
                for ch in list_vector_can_channels()]
    if interface not in DETECTABLE_INTERFACES or not PYTHON_CAN_AVAILABLE:
        return []
    try:
        configs = list(can.detect_available_configs(interfaces=[interface]))
    except Exception:                       # a missing / broken vendor driver must not break the dialog
        return []

    out: list[dict[str, Any]] = []
    for cfg in configs:
        if interface == "neovi":
            serial = str(cfg.get("serial") or "")
            if not serial:
                continue
            for channel, network in _NEOVI_NETWORKS:
                out.append({"label": f"ICS neoVI SN {serial} - {network}", "channel": channel, "serial": serial})
        elif cfg.get("channel") is not None:
            out.append({"label": format_detected_channel(interface, cfg),
                        "channel": str(cfg["channel"]), "serial": None})
    return out


# Backends whose python-can ``channel`` is a number (a text that is one is converted before the Bus is opened).
_INT_INTERFACES = frozenset({"vector", "kvaser", "pcan", "neovi", "ixxat", "usb2can", "nican"})

# Backends whose Bus takes no ``bitrate`` argument.
_NO_BITRATE = frozenset({"neovi", "socketcan", "socketcand"})


class _OpenBus:
    """A python-can Bus the worker has opened, and the logical channels (bus numbers) that live on it.

    ``tx_channels``: bus number -> the value ``Message.channel`` takes when a frame of that channel is sent
    (the hardware channel the Bus was opened with; for neoVI the network id python-can resolved).
    ``rx_buses``: ``Message.channel`` of a received frame -> bus number, only for a Bus that carries several
    channels (neoVI); a Bus with one channel needs no lookup.
    """

    def __init__(self, bus: Any, group: list, tx_channels: dict, rx_buses: dict) -> None:
        self.bus = bus
        self.group = group
        self.tx_channels = tx_channels
        self.rx_buses = rx_buses
        self.first_bus: int = group[0]["bus"]

    @property
    def buses(self) -> list:
        return [cfg["bus"] for cfg in self.group]

    def rx_bus(self, msg: Any) -> int:
        if not self.rx_buses:
            return self.first_bus
        return self.rx_buses.get(getattr(msg, "channel", None), self.first_bus)


class CANWorker(QThread):
    """Background thread that drives the python-can Buses of up to four logical CAN channels (CAN1 ... CAN4).

    ``configs`` is a list of channel configs (see core.channels); the older ``interface_type`` / ``channel`` /
    ``bitrate`` / ``serial`` arguments describe a single channel, CAN1.  Every received frame is emitted with
    ``channel`` set to its bus number; :meth:`send` takes the Bus from the bus number in ``msg.channel``.
    Each Bus is read by a thread of its own, so a busy channel never delays another one.
    """

    # Emitted from worker thread — PyQt5 queues these automatically
    message_received = pyqtSignal(object)   # can.Message, channel = bus number (1 ... 4)
    error_occurred   = pyqtSignal(str)
    connected        = pyqtSignal()
    disconnected     = pyqtSignal()

    _READ_TIMEOUT = 0.05                    # seconds a reader blocks in recv(); also how fast stop() is noticed

    def __init__(
        self,
        interface_type: Optional[str] = None,
        channel: str | int | None = None,
        bitrate: Optional[int] = None,
        parent=None,
        serial: Optional[str] = None,
        *,
        configs: Optional[list] = None,
    ) -> None:
        super().__init__(parent)
        if configs is None:
            single: dict = {"bus": DEFAULT_BUS, "interface": interface_type, "channel": channel, "bitrate": bitrate}
            if serial:
                single["serial"] = serial        # neoVI: which device, when several are attached
            configs = [single]
        self.configs: list = normalize_configs(configs)
        if not self.configs:
            raise ValueError("CANWorker needs at least one channel config")

        self._running = False
        self._stop_requested = False
        self._wake = threading.Event()           # stop() / a failed reader wakes run()
        self._failure: Optional[tuple] = None    # (group, exception) of the first reader that failed
        self._open: list = []                    # every _OpenBus opened so far (also a partly opened set)
        self._by_bus: dict = {}                  # bus number -> _OpenBus, once all are open
        self._send_lock = threading.Lock()       # Protect concurrent send / shutdown

    @property
    def buses(self) -> list:
        """The bus numbers (1 ... 4) that are open right now, ascending."""
        return sorted(self._by_bus)

    # ------------------------------------------------------------------
    # QThread entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        if not PYTHON_CAN_AVAILABLE:
            self.error_occurred.emit(
                "python-can is not installed.\n"
                "Run:  pip install python-can"
            )
            return

        self._failure = None
        self._wake.clear()
        group: list = self.configs[:1]           # what is being opened / read, named in an error message
        vector_dll_dirs: list[str] = []
        opened: list[_OpenBus] = []
        readers: list[threading.Thread] = []
        try:
            for group in group_configs(self.configs):
                ob, dirs = self._open_group(group)
                opened.append(ob)
                vector_dll_dirs = dirs or vector_dll_dirs
            if self._stop_requested:             # stop() came while the hardware was being opened
                return
            with self._send_lock:
                self._by_bus = {bus: ob for ob in opened for bus in ob.buses}
            self._running = True
            self.connected.emit()

            readers = [threading.Thread(target=self._read_loop, args=(ob,), daemon=True,
                                        name="can-read-" + "-".join(map(str, ob.buses))) for ob in opened]
            for reader in readers:
                reader.start()
            while self._running:
                self._wake.wait(self._READ_TIMEOUT)
            if self._failure is not None:
                group, exc = self._failure
                raise exc

        except Exception as exc:
            self.error_occurred.emit(self._error_message(exc, group, vector_dll_dirs))
        finally:
            self._running = False
            for reader in readers:
                reader.join(timeout=2.0)
            self._shutdown()
            self.disconnected.emit()

    def _read_loop(self, ob: _OpenBus) -> None:
        """Reader thread of one Bus: stamp each frame with its bus number and hand it to the GUI."""
        try:
            while self._running:
                msg = ob.bus.recv(timeout=self._READ_TIMEOUT)   # blocks for at most the timeout
                if msg is not None and self._running:
                    msg.channel = ob.rx_bus(msg)
                    self.message_received.emit(msg)
        except Exception as exc:
            if self._failure is None:
                self._failure = (ob.group, exc)
            self._running = False
            self._wake.set()

    # ------------------------------------------------------------------
    # Public API — called from the main (GUI) thread
    # ------------------------------------------------------------------

    def send(self, msg) -> bool:
        """Send a CAN message on the channel in ``msg.channel`` (None = CAN1). Thread-safe.

        Returns True on success, False if the worker is not running or that channel is not connected.
        The caller's message is not touched: a copy carries the hardware channel to python-can.
        """
        if not self._running:
            return False
        bus = message_bus(msg)
        ob = self._by_bus.get(bus)
        if ob is None:
            return False
        out = copy.copy(msg)
        out.channel = ob.tx_channels[bus]
        try:
            with self._send_lock:
                if ob.bus is None:               # shut down meanwhile
                    return False
                ob.bus.send(out)
            return True
        except Exception as exc:
            where = f" on {bus_label(bus)}" if len(self.configs) > 1 else ""
            self.error_occurred.emit(f"Send error{where}: {exc}")
            return False

    def stop(self) -> None:
        """Request the worker to stop and wait for the thread to finish."""
        self._stop_requested = True
        self._running = False
        self._wake.set()
        self.wait(3000)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_channel(interface: str, channel: Any) -> Any:
        """The channel as python-can wants it: a number for the backends that take one, else unchanged."""
        if interface in _INT_INTERFACES:
            try:
                return int(channel)
            except (ValueError, TypeError):
                pass                             # keep as string — let python-can report the error
        return channel

    def _open_group(self, group: list) -> tuple:
        """Open the one python-can Bus that carries the channel configs of ``group`` -> (_OpenBus, vector dll dirs)."""
        iface = group[0].get("interface", "")
        channels = [self._convert_channel(iface, cfg.get("channel")) for cfg in group]
        kwargs: dict = {
            "interface": iface,
            "channel":   channels[0] if len(channels) == 1 else channels,
        }
        vector_dll_dirs: list[str] = []
        if iface == "vector":
            # Bypass Vector Hardware Configuration app mapping (default app_name="CANalyzer").
            # We use global channel indexing from the user-entered channel instead.
            kwargs["app_name"] = None
            vector_dll_dirs = prepare_vector_runtime()
        serial = group_serial(group)
        if iface == "neovi" and serial:
            kwargs["serial"] = serial
        bitrate = group[0].get("bitrate")
        if iface not in _NO_BITRATE and bitrate is not None:
            kwargs["bitrate"] = bitrate

        with self._send_lock:
            bus = can.interface.Bus(**kwargs)
            hardware = channels
            if iface == "neovi":                 # python-can resolved the names to network ids, same order
                resolved = list(getattr(bus, "channels", None) or [])
                if len(resolved) == len(group):
                    hardware = resolved
            tx_channels = {cfg["bus"]: hw for cfg, hw in zip(group, hardware)}
            rx_buses = {hw: cfg["bus"] for cfg, hw in zip(group, hardware)} if len(group) > 1 else {}
            ob = _OpenBus(bus, group, tx_channels, rx_buses)
            self._open.append(ob)
        return ob, vector_dll_dirs

    def _error_message(self, exc: Exception, group: list, vector_dll_dirs: list) -> str:
        """The text for the user: what went wrong, and (with several channels) on which of them."""
        iface = group[0].get("interface", "")
        channel = self._convert_channel(iface, group[0].get("channel"))
        if isinstance(exc, can.CanError):
            err = str(exc)
            if iface == "vector" and "Vector API has not been loaded" in err:
                searched = "\n".join(f"  - {p}" for p in vector_dll_dirs) or "  - (no valid Vector XL bin folder found)"
                text = (
                    "CAN error: Vector API has not been loaded\n\n"
                    "Vector XL runtime DLL was not found by this process.\n"
                    "Expected folder should contain vxlapi64.dll (for 64-bit Python).\n"
                    "Detected/added search folders:\n"
                    f"{searched}\n\n"
                    "Fix:\n"
                    "  1) Install/repair Vector XL Driver Library.\n"
                    "  2) Ensure vxlapi64.dll exists in: \n"
                    "     C:\\Users\\Public\\Documents\\Vector\\XL Driver Library ...\\bin\n"
                    "  3) Restart this app after installation."
                )
            elif iface == "vector" and "xlGetApplConfig failed" in err:
                text = (
                    "CAN error: xlGetApplConfig failed (Vector Hardware Configuration mapping).\n\n"
                    "This project now opens Vector with app_name=None (global channel mode),\n"
                    "which avoids CANalyzer/CANoe application mapping.\n"
                    "Please reconnect and use channel 0 first; then try 1, 2... if needed.\n"
                    "If this still appears, restart app to ensure latest code is running."
                )
            elif iface == "vector" and "XL_ERR_INVALID_CHANNEL_MASK" in err:
                text = self._invalid_channel_mask_message(channel, err)
            else:
                text = f"CAN error: {exc}"
        elif isinstance(exc, OSError):
            text = f"OS error: {exc}"
        else:
            text = f"Unexpected error: {exc}"
        if len(self.configs) > 1:
            names = ", ".join(bus_label(cfg["bus"]) for cfg in group)
            text = f"{names}  ({describe_config(group[0])}):\n{text}"
        return text

    def _shutdown(self) -> None:
        with self._send_lock:
            self._by_bus = {}
            for ob in self._open:
                if ob.bus is not None:
                    try:
                        ob.bus.shutdown()
                    except Exception:
                        pass
                    finally:
                        ob.bus = None
            self._open = []

    @staticmethod
    def _invalid_channel_mask_message(channel: Any, err: str) -> str:
        """Explain XL_ERR_INVALID_CHANNEL_MASK using the channels the driver reports."""
        available = list_vector_can_channels()
        lines = [
            f"CAN error: {err}",
            "",
            f"Vector channel {channel} cannot be opened as a CAN channel.",
            "'Channel' is the GLOBAL channel index of the Vector driver (0 = first",
            "channel of the first device), not the CANoe/CANalyzer application",
            "channel number, and CAN must be the active bus type of that channel.",
            "",
        ]
        if available:
            lines.append("CAN channels detected right now:")
            lines.extend(f"  {format_vector_channel(ch)}" for ch in available)
            if any(str(ch["index"]) == str(channel) for ch in available):
                lines += [
                    "",
                    f"Channel {channel} is in that list, so the driver state is the likely",
                    "cause: close CANoe/CANalyzer/Vector Hardware Config, re-plug the",
                    "interface and try again.",
                ]
            else:
                lines += ["", "Reconnect and enter one of the indices above."]
        else:
            lines += [
                "No channel with CAN as active bus type was detected.",
                "Check that the interface is plugged in and that the channel is set",
                "to CAN (not LIN/other) in Vector Hardware Config.",
            ]
        return "\n".join(lines)
