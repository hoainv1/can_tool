"""
Logical CAN channels CAN1 ... CAN4 and how their hardware configurations relate to each other.

A *bus number* (1 ... MAX_BUSES) names one of the tool's logical CAN channels, shown as ``CAN1`` ...
``CAN4`` everywhere in the UI.  Each one is mapped to a hardware channel by a *channel config*: the dict
the Connect dialog has always produced, plus the bus number::

    {"bus": 2, "interface": "neovi", "channel": "HSCAN2", "bitrate": 500000, "serial": "VC1234"}

(``serial`` is there only when a neoVI device was picked).  ``channel`` stays the python-can channel of the
hardware (Vector global channel index, neoVI network, PCAN handle ...).

Inside the application ``can.Message.channel`` holds the *bus number*: the CAN worker stamps it on every
received frame, and the panels set it on the frames they transmit (``None`` means CAN1).  The worker swaps it
for the hardware channel before a frame reaches python-can, because some backends route on it (neoVI takes
it as the NetworkID, SocketCAN as the interface name).
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

MAX_BUSES = 4
BUSES: Tuple[int, ...] = tuple(range(1, MAX_BUSES + 1))
DEFAULT_BUS = 1

# Interfaces on which two logical channels may use the same hardware channel on purpose: python-can's
# virtual bus hands every frame one endpoint sends to all other endpoints of that channel (a loopback).
_SHAREABLE_INTERFACES = frozenset({"virtual"})

# Interfaces whose channels must share ONE python-can Bus per device: a neoVI device is opened by the Bus,
# and a NeoViBus reads every frame of the device and drops the ones that are not on its own networks, so
# two buses on one device would steal each other's frames.  python-can opens several networks in one Bus.
_ONE_BUS_PER_DEVICE = frozenset({"neovi"})

ChannelConfig = Dict[str, Any]


def bus_label(bus: Any) -> str:
    """``CAN1`` ... ``CAN4`` for a bus number; anything else is shown as it is (``None`` -> CAN1)."""
    if bus is None:
        bus = DEFAULT_BUS
    try:
        number = int(bus)
    except (TypeError, ValueError):
        return str(bus)
    return f"CAN{number}" if str(number) == str(bus).strip() else str(bus)


def is_bus(value: Any) -> bool:
    """True if ``value`` is one of the bus numbers 1 ... MAX_BUSES (an int, not a bool)."""
    return isinstance(value, int) and not isinstance(value, bool) and value in BUSES


def message_bus(msg: Any) -> int:
    """The bus number a frame is for / came from: its ``channel`` when that is a bus number, else CAN1."""
    channel = getattr(msg, "channel", None)
    return channel if is_bus(channel) else DEFAULT_BUS


def normalize_configs(value: Any) -> List[ChannelConfig]:
    """A connection as a list of channel configs, each carrying its bus number, sorted by bus.

    Accepts ``None`` (nothing), one config dict (a dict without ``bus`` is CAN1: the single-channel format
    the Connect dialog produced before there were four channels) or a list / tuple of them.  Entries that are
    not dicts, whose bus is not 1 ... MAX_BUSES, or that repeat a bus already seen are dropped.
    """
    if not value:
        return []
    items = [value] if isinstance(value, dict) else list(value)
    by_bus: Dict[int, ChannelConfig] = {}
    for cfg in items:
        if not isinstance(cfg, dict):
            continue
        bus = cfg.get("bus", DEFAULT_BUS)
        if is_bus(bus) and bus not in by_bus:
            by_bus[bus] = {**cfg, "bus": bus}
    return [by_bus[bus] for bus in sorted(by_bus)]


def describe_config(cfg: ChannelConfig) -> str:
    """One line for status displays, e.g. ``pcan  ch PCAN_USBBUS1  ·  500000 bps``."""
    text = f"{cfg.get('interface', '')}  ch {cfg.get('channel', '')}  ·  {cfg.get('bitrate', '')} bps"
    if cfg.get("serial"):
        text += f"  ·  SN {cfg['serial']}"
    return text


def _norm_channel(cfg: ChannelConfig) -> str:
    return str(cfg.get("channel", "")).strip().casefold()


def _norm_serial(cfg: ChannelConfig) -> str:
    return str(cfg.get("serial") or "").strip().casefold()


def same_hardware(a: ChannelConfig, b: ChannelConfig) -> bool:
    """True if two channel configs would open the same hardware channel (never for the virtual bus).

    A neoVI config without a serial means "the first device found", so it may be any device: it clashes
    with a config of the same network on any device.
    """
    iface = a.get("interface")
    if iface != b.get("interface") or iface in _SHAREABLE_INTERFACES:
        return False
    if _norm_channel(a) != _norm_channel(b):
        return False
    sa, sb = _norm_serial(a), _norm_serial(b)
    return not sa or not sb or sa == sb


def duplicate_pairs(configs: Iterable[ChannelConfig]) -> List[Tuple[int, int]]:
    """``(bus_a, bus_b)`` pairs (bus_a < bus_b) of channel configs that point at the same hardware channel."""
    items = sorted(configs, key=lambda c: c.get("bus", DEFAULT_BUS))
    pairs: List[Tuple[int, int]] = []
    for i, a in enumerate(items):
        for b in items[i + 1:]:
            if same_hardware(a, b):
                pairs.append((a.get("bus", DEFAULT_BUS), b.get("bus", DEFAULT_BUS)))
    return pairs


def group_configs(configs: Iterable[ChannelConfig]) -> List[List[ChannelConfig]]:
    """Split channel configs into the python-can Buses that have to be opened.

    Every config is a Bus of its own, except neoVI: the channels of one device share one Bus.  Devices are
    told apart by serial; a neoVI channel without a serial (typed rather than picked from the list) belongs
    to the only device that is named, if exactly one is, and otherwise to "the first device found" together
    with the other channels without a serial.  Each group is sorted by bus number and the groups are in the
    order of their first bus number.
    """
    items = sorted(configs, key=lambda c: c.get("bus", DEFAULT_BUS))
    named = {str(c["serial"]) for c in items if c.get("interface") in _ONE_BUS_PER_DEVICE and c.get("serial")}
    only_named: Optional[str] = next(iter(named)) if len(named) == 1 else None

    groups: List[List[ChannelConfig]] = []
    shared: Dict[Tuple[str, Optional[str]], List[ChannelConfig]] = {}
    for cfg in items:
        iface = cfg.get("interface", "")
        if iface not in _ONE_BUS_PER_DEVICE:
            groups.append([cfg])
            continue
        key = (iface, str(cfg["serial"]) if cfg.get("serial") else only_named)
        group = shared.get(key)
        if group is None:
            group = shared[key] = []
            groups.append(group)
        group.append(cfg)
    return groups


def group_serial(group: Iterable[ChannelConfig]) -> Optional[str]:
    """The device serial a group of channel configs (see group_configs) is opened with, or None."""
    for cfg in group:
        if cfg.get("serial"):
            return str(cfg["serial"])
    return None
