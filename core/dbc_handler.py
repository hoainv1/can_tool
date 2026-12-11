"""
DBC file handler using cantools.
Provides message name lookup and signal decoding.
"""
from __future__ import annotations
import struct
from typing import Any, Dict, List, Optional, Tuple

try:
    import cantools
    import cantools.database
    CANTOOLS_AVAILABLE = True
except ImportError:
    CANTOOLS_AVAILABLE = False


class DBCHandler:
    def __init__(self) -> None:
        self._db: Any = None
        self._messages: Dict[int, Any] = {}   # frame_id -> cantools Message
        self._filepath: str = ""
        self._last_encode_error: str = ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def load(self, filepath: str) -> Tuple[bool, str]:
        """Load a DBC file. Returns (success, message)."""
        if not CANTOOLS_AVAILABLE:
            return False, "cantools is not installed. Run: pip install cantools"
        try:
            db = cantools.database.load_file(filepath)
            self._db = db
            self._messages = {msg.frame_id: msg for msg in db.messages}
            self._filepath = filepath
            count = len(self._messages)
            return True, f"Loaded {count} message definition(s) from DBC."
        except Exception as exc:
            return False, str(exc)

    def is_loaded(self) -> bool:
        return self._db is not None

    @property
    def filepath(self) -> str:
        return self._filepath

    def get_message_name(self, msg_id: int) -> str:
        """Return message name for a given CAN ID, or empty string."""
        entry = self._messages.get(msg_id)
        return entry.name if entry else ""

    def decode(self, msg_id: int, data: bytes) -> Optional[Dict[str, Any]]:
        """
        Decode raw CAN data into a signal dict.
        Returns None if no definition exists or decoding fails.
        """
        entry = self._messages.get(msg_id)
        if entry is None:
            return None
        try:
            return entry.decode(bytes(data), decode_choices=False)
        except Exception:
            return None

    def decode_to_str(self, msg_id: int, data: bytes) -> str:
        """Return a human-readable string of decoded signals."""
        signals = self.decode(msg_id, data)
        if not signals:
            return ""
        parts = []
        for name, value in signals.items():
            if isinstance(value, float):
                parts.append(f"{name}={value:.4g}")
            else:
                parts.append(f"{name}={value}")
        return "  ".join(parts)

    def get_all_messages(self) -> list:
        """Return all cantools message objects."""
        return list(self._messages.values()) if self._db else []

    def get_message(self, msg_id: int) -> Optional[Any]:
        """Return the cantools message object for a given CAN ID, or None."""
        return self._messages.get(msg_id)

    def encode(self, msg_id: int, signal_values: Dict[str, Any]) -> Optional[bytes]:
        """Pack signal values into raw CAN data bytes. Returns None on failure."""
        entry = self._messages.get(msg_id)
        if entry is None:
            self._last_encode_error = f"No DBC message for 0x{msg_id:X}."
            return None
        try:
            # Keep unused bits clear instead of filling them with ones.
            encoded = entry.encode(signal_values, padding=False, strict=False)
            self._last_encode_error = ""
            return encoded
        except Exception as exc:
            self._last_encode_error = str(exc)
            return None

    def patch_signal(self, msg_id: int, data: bytes, signal_name: str, value: float) -> Optional[bytes]:
        """``data`` with ONLY the bits of ``signal_name`` set to ``value``; every other bit is kept as it is.

        Used by the signal editor.  Packing the whole message from signal values (``encode``) cannot keep
        what the DBC does not describe: for a multiplexed message whose selector holds a value the DBC has no
        multiplexed group for (NM_TGW with NM_Ud_Srv = 0xFF, "no user data") it has to invent a selector.
        Editing one signal must not change the others.  If the signal is multiplexed, the selector is set to
        that signal's own group so that the edit is meaningful.  Returns None (see ``last_encode_error``)
        for an unknown message / signal or a value that does not fit the signal.
        """
        entry = self._messages.get(msg_id)
        if entry is None:
            self._last_encode_error = f"No DBC message for 0x{msg_id:X}."
            return None
        signals = {s.name: s for s in entry.signals}
        sig = signals.get(signal_name)
        if sig is None:
            self._last_encode_error = f"Signal {signal_name!r} is not part of {entry.name}."
            return None
        raw = self._raw_value(sig, value)
        if raw is None:
            return None
        buf = bytearray(data)
        buf.extend(b"\x00" * max(0, entry.length - len(buf)))
        if not self._put_bits(buf, sig, raw):
            return None
        selector_name = getattr(sig, "multiplexer_signal", None)
        ids = list(getattr(sig, "multiplexer_ids", None) or [])
        if selector_name and ids and selector_name in signals:
            selector = signals[selector_name]
            current = self._get_bits(buf, selector)
            if current not in ids:
                self._put_bits(buf, selector, ids[0])           # the group this signal belongs to
        self._last_encode_error = ""
        return bytes(buf)

    # ---- bit helpers (DBC numbering) ---------------------------------------

    @staticmethod
    def _bit_positions(sig: Any) -> List[int]:
        """Bit indices (byte * 8 + bit) of a signal, least significant bit first."""
        if sig.byte_order == "little_endian":
            return list(range(sig.start, sig.start + sig.length))
        positions: List[int] = []                               # big endian: ``start`` is the MSB
        pos = sig.start
        for _ in range(sig.length):
            positions.append(pos)
            pos = pos + 15 if pos % 8 == 0 else pos - 1
        positions.reverse()
        return positions

    def _raw_value(self, sig: Any, value: float) -> Optional[int]:
        """The integer that goes into the signal's bits for the physical ``value``."""
        try:
            if getattr(sig, "is_float", False):
                if sig.length == 32:
                    return struct.unpack("<I", struct.pack("<f", float(value)))[0]
                return struct.unpack("<Q", struct.pack("<d", float(value)))[0]
            if isinstance(value, int) and sig.scale == 1 and sig.offset == 0:
                raw = value                                     # exact, whatever the width
            else:
                raw = int(round((float(value) - float(sig.offset)) / float(sig.scale)))
        except (TypeError, ValueError, OverflowError, struct.error, ZeroDivisionError) as exc:
            self._last_encode_error = f"Invalid value for {sig.name}: {exc}"
            return None
        low, high = (-(1 << (sig.length - 1)), (1 << (sig.length - 1)) - 1) if sig.is_signed else (0, (1 << sig.length) - 1)
        if not low <= raw <= high:
            self._last_encode_error = f"{sig.name}: {value:g} does not fit the signal (raw {low}...{high})"
            return None
        return raw & ((1 << sig.length) - 1)

    def _put_bits(self, buf: bytearray, sig: Any, raw: int) -> bool:
        positions = self._bit_positions(sig)
        if not positions or max(positions) >= len(buf) * 8:
            self._last_encode_error = f"{sig.name} does not fit into {len(buf)} data bytes."
            return False
        for index, pos in enumerate(positions):
            byte, bit = divmod(pos, 8)
            if (raw >> index) & 1:
                buf[byte] |= 1 << bit
            else:
                buf[byte] &= ~(1 << bit) & 0xFF
        return True

    def _get_bits(self, buf: bytearray, sig: Any) -> int:
        raw = 0
        for index, pos in enumerate(self._bit_positions(sig)):
            byte, bit = divmod(pos, 8)
            if byte < len(buf) and (buf[byte] >> bit) & 1:
                raw |= 1 << index
        return raw

    @property
    def last_encode_error(self) -> str:
        """Return the error from the latest unsuccessful encode attempt."""
        return self._last_encode_error

    def decode_with_str(
        self, msg_id: int, data: bytes
    ) -> tuple[Optional[Dict[str, Any]], str]:
        """
        Decode and return both the signal dict and a human-readable string
        in a single call (avoids decoding twice).
        Returns (None, "") when no DBC definition is available.
        """
        decoded = self.decode(msg_id, data)
        if not decoded:
            return None, ""
        parts = []
        for name, value in decoded.items():
            if isinstance(value, float):
                parts.append(f"{name}={value:.4g}")
            else:
                parts.append(f"{name}={value}")
        return decoded, "  ".join(parts)

    def clear(self) -> None:
        self._db = None
        self._messages = {}
        self._filepath = ""
        self._last_encode_error = ""
