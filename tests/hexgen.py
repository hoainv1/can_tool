"""Intel HEX generator and deterministic test data for the unit tests.

Deliberately independent of ``core.intel_hex`` so that it can serve as an oracle for it:

    from tests.hexgen import build_intel_hex, pattern_bytes, write_intel_hex

    text = build_intel_hex({0x08010A00: pattern_bytes(3584)})
    write_intel_hex(path, [(0x10020000, image_bytes)], record_len=32)
"""
from __future__ import annotations

import hashlib
from typing import Iterable, Mapping, Optional, Tuple, Union

__all__ = ["build_intel_hex", "hex_record", "pattern_bytes", "write_intel_hex", "EOF_RECORD"]

#: The end of file record every generated file finishes with.
EOF_RECORD = ":00000001FF"

BlockSpec = Union[Mapping[int, bytes], Iterable[Tuple[int, bytes]]]


def hex_record(rtype: int, offset: int, data: bytes = b"") -> str:
    """One Intel HEX record ``:LLAAAATT<data>CC`` (upper case, correct checksum, no EOL)."""
    data = bytes(data)
    if not 0 <= len(data) <= 255:
        raise ValueError("a record carries 0..255 data bytes, got %d" % len(data))
    if not 0 <= rtype <= 0xFF:
        raise ValueError("record type must be 0..255, got %d" % rtype)
    if not 0 <= offset <= 0xFFFF:
        raise ValueError("record offset must be 0..0xFFFF, got 0x%X" % offset)
    body = bytes((len(data), offset >> 8, offset & 0xFF, rtype)) + data
    return ":" + (body + bytes(((-sum(body)) & 0xFF,))).hex().upper()


def build_intel_hex(blocks: BlockSpec, *, record_len: int = 16, segment_mode: bool = False,
                    start_linear: Optional[int] = None, eol: str = "\r\n") -> str:
    """Return the text of an Intel HEX file holding ``blocks``.

    ``blocks`` is a ``{address: data}`` mapping or an iterable of ``(address, data)`` pairs.
    The blocks are emitted in the order given (not sorted, not merged and overlaps are not
    detected), so a test can deliberately build overlapping or out-of-order files.

    * A type 04 record (type 02 when ``segment_mode``) is written in front of the first data
      record and whenever the upper address bits (bits 16..31) change.
    * Data records carry at most ``record_len`` bytes and never cross a 64 KiB boundary.
    * ``start_linear`` adds a type 05 start address record in front of the EOF record.
    * Every line, the last one included, ends with ``eol``.

    Segment mode can only reach the first MiB (a type 02 record holds a 16 bit segment).
    """
    if not 1 <= record_len <= 255:
        raise ValueError("record_len must be 1..255, got %d" % record_len)
    items = blocks.items() if isinstance(blocks, Mapping) else blocks

    lines = []
    page = None  # upper address bits announced by the last extended address record
    for address, data in items:
        data = bytes(data)
        if address < 0 or address + len(data) > 1 << 32:
            raise ValueError("block 0x%X + %d bytes does not fit 32 bits" % (address, len(data)))
        if segment_mode and address + len(data) > 0x100000:
            raise ValueError("segment mode only reaches 1 MiB, block ends at 0x%X"
                             % (address + len(data)))
        pos = 0
        while pos < len(data):
            addr = address + pos
            if addr >> 16 != page:
                page = addr >> 16
                if segment_mode:
                    lines.append(hex_record(2, 0, ((page << 12) & 0xFFFF).to_bytes(2, "big")))
                else:
                    lines.append(hex_record(4, 0, page.to_bytes(2, "big")))
            offset = addr & 0xFFFF
            chunk = min(record_len, len(data) - pos, 0x10000 - offset)
            lines.append(hex_record(0, offset, data[pos:pos + chunk]))
            pos += chunk
    if start_linear is not None:
        lines.append(hex_record(5, 0, start_linear.to_bytes(4, "big")))
    lines.append(EOF_RECORD)
    return eol.join(lines) + eol


def write_intel_hex(path: str, blocks: BlockSpec, **kw) -> None:
    """Write ``build_intel_hex(blocks, **kw)`` to ``path`` byte for byte (no EOL translation)."""
    text = build_intel_hex(blocks, **kw)
    with open(path, "w", encoding="ascii", newline="") as handle:
        handle.write(text)


def pattern_bytes(n: int, seed: int = 1) -> bytes:
    """``n`` deterministic pseudo-random bytes; the same ``(n, seed)`` always gives the same data.

    Uses SHA-256 in counter mode, so it never touches the ``random`` module's global state and
    gives identical results on every platform and Python version.  Prefix-stable:
    ``pattern_bytes(10, s) == pattern_bytes(20, s)[:10]``.
    """
    if n < 0:
        raise ValueError("n must not be negative, got %d" % n)
    prefix = b"hexgen:%d:" % seed
    parts = [hashlib.sha256(prefix + counter.to_bytes(8, "little")).digest()
             for counter in range((n + 31) // 32)]
    return b"".join(parts)[:n]
