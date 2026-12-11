"""Intel HEX reader for the software download (flash) feature.

Turns the text of an Intel HEX file into a :class:`HexImage` (sorted, merged address blocks)
and builds the byte arrays that ``swdownload_flow.md`` section 5 sends with ``$34`` / ``$36`` /
``$37``::

    image = load_intel_hex(path)
    for seg in image.segments():        # md 5.2: ONE segment, gaps filled with 0xFF
        ...                             # $34 <seg.address> <seg.size>, $36 chunks of seg.data
        crc = crc32_ieee(seg.data)      # $31 01 FF 01 00 04 <crc>

Parsing rules (``swdownload_flow.md`` 5.1 plus the Intel HEX standard):

* every non-blank line must be ``:LLAAAATT[DD...]CC`` (hex digits only, any case); the record
  length must match ``LL`` and the byte sum of the whole record must be 0 modulo 256;
* ``00`` data, ``01`` end of file, ``02`` extended segment address (base = value << 4),
  ``04`` extended linear address (base = value << 16); ``02`` and ``04`` replace each other;
  ``03`` and ``05`` (start addresses) are accepted and ignored; any other type is an error;
* absolute address = base + 16 bit record offset (+ byte index).  A record that runs over a
  64 KiB boundary simply continues linearly; a record that would leave the 32 bit address
  space is an error;
* a file without an EOF record is rejected (a truncated flash image is dangerous); non-blank
  lines after the EOF record are ignored with a warning;
* overlapping data is resolved "later record wins" and reported in ``HexImage.warnings``.

Everything here is plain Python (no Qt); a 4 MiB image parses in well under a second because
runs of contiguous records are accumulated with C level operations instead of per byte loops.
"""
from __future__ import annotations

import os
import zlib
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

__all__ = [
    "DEFAULT_FILL",
    "DEFAULT_MAX_SEGMENT_BYTES",
    "MAX_FILE_BYTES",
    "HexFormatError",
    "HexImage",
    "Segment",
    "crc32_ieee",
    "load_intel_hex",
    "parse_intel_hex",
]

#: Gap filler used when blocks are merged into one download segment (md 5.2).
DEFAULT_FILL = 0xFF
#: Default upper bound for one download segment built by :meth:`HexImage.segments`.
DEFAULT_MAX_SEGMENT_BYTES = 64 * 1024 * 1024
#: :func:`load_intel_hex` refuses files bigger than this (a wrong file was probably selected).
MAX_FILE_BYTES = 128 * 1024 * 1024

_ADDRESS_LIMIT = 1 << 32  # first address that no longer fits 32 bits
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

_TYPE_NAMES = {
    0x01: "end of file record (type 01)",
    0x02: "extended segment address record (type 02)",
    0x03: "start segment address record (type 03)",
    0x04: "extended linear address record (type 04)",
    0x05: "start linear address record (type 05)",
}
#: Required data length of the non-data record types.
_TYPE_LENGTHS = {0x01: 0, 0x02: 2, 0x03: 4, 0x04: 2, 0x05: 4}


class HexFormatError(ValueError):
    """The text is not a valid, complete Intel HEX image.

    ``str(exc)`` starts with ``"line N: "`` (N is 1-based) when the problem belongs to a line
    of the file.  ``exc.line`` holds N (``None`` otherwise) and ``exc.reason`` the message
    without the prefix.
    """

    def __init__(self, reason: str, line: Optional[int] = None) -> None:
        text = reason if line is None else "line %d: %s" % (line, reason)
        super().__init__(text)
        self.reason = reason
        self.line = line


@dataclass(frozen=True, repr=False)
class Segment:
    """A contiguous run of bytes that starts at ``address``."""

    address: int
    data: bytes

    def __post_init__(self) -> None:
        if isinstance(self.data, (bytearray, memoryview)):
            object.__setattr__(self, "data", bytes(self.data))
        elif not isinstance(self.data, bytes):
            raise TypeError("Segment.data must be bytes, not %s" % type(self.data).__name__)
        if self.address < 0:
            raise ValueError("Segment.address must not be negative (got %d)" % self.address)

    @property
    def size(self) -> int:
        """Number of bytes."""
        return len(self.data)

    @property
    def end(self) -> int:
        """Exclusive end address (``address + size``)."""
        return self.address + len(self.data)

    def __repr__(self) -> str:
        # The default dataclass repr would dump megabytes of data into logs and test output.
        head = self.data[:8].hex()
        more = "..." if len(self.data) > 8 else ""
        return "Segment(address=0x%08X, size=%d, data=%s%s)" % (
            self.address, len(self.data), head, more)


def _normalize_blocks(blocks: Sequence[Segment]) -> Tuple[Segment, ...]:
    """Drop empty blocks, sort by address, merge touching blocks, reject overlaps."""
    items = [blk for blk in blocks if blk.data]
    items.sort(key=lambda blk: blk.address)
    out: List[Segment] = []
    group: List[Segment] = []  # touching blocks that become one block

    def flush() -> None:
        if len(group) == 1:
            out.append(group[0])
        elif group:
            out.append(Segment(group[0].address, b"".join(blk.data for blk in group)))
        del group[:]

    for blk in items:
        if group:
            prev = group[-1]
            if blk.address < prev.end:
                raise ValueError(
                    "overlapping blocks 0x%08X..0x%08X and 0x%08X..0x%08X"
                    % (prev.address, prev.end - 1, blk.address, blk.end - 1))
            if blk.address > prev.end:
                flush()
        group.append(blk)
    flush()
    return tuple(out)


class HexImage:
    """The contents of an Intel HEX file as sorted, non-overlapping blocks.

    ``blocks`` are sorted by address and runs of touching blocks are already merged, so two
    neighbouring blocks always have a real gap between them.  The constructor accepts any
    sequence of :class:`Segment` and normalises it (empty blocks are dropped, touching blocks
    merged, overlapping blocks raise ``ValueError``).

    ``path`` is informational (where the image was loaded from); ``warnings`` lists
    non-fatal findings of the parser (overlapping records, data after EOF, ...).
    """

    def __init__(self, blocks: Sequence[Segment], *, path: str = "",
                 warnings: Sequence[str] = ()) -> None:
        self.blocks: Tuple[Segment, ...] = _normalize_blocks(blocks)
        self.path: str = path
        self.warnings: Tuple[str, ...] = tuple(warnings)
        self._total_bytes: int = sum(len(blk.data) for blk in self.blocks)

    # ---- simple properties -------------------------------------------------------------
    @property
    def total_bytes(self) -> int:
        """Number of data bytes in the file (gaps are not counted)."""
        return self._total_bytes

    @property
    def start_address(self) -> Optional[int]:
        """Lowest address, or ``None`` for an empty image."""
        return self.blocks[0].address if self.blocks else None

    @property
    def end_address(self) -> Optional[int]:
        """Exclusive end (highest address + 1), or ``None`` for an empty image."""
        return self.blocks[-1].end if self.blocks else None

    @property
    def is_empty(self) -> bool:
        return not self.blocks

    def __repr__(self) -> str:
        if self.blocks:
            span = "0x%08X..0x%08X" % (self.blocks[0].address, self.blocks[-1].end)
        else:
            span = "empty"
        return "HexImage(path=%r, blocks=%d, total_bytes=%d, %s, warnings=%d)" % (
            self.path, len(self.blocks), self._total_bytes, span, len(self.warnings))

    # ---- download segments -------------------------------------------------------------
    def _gaps(self) -> List[int]:
        """Gap (in bytes) in front of every block except the first one."""
        blocks = self.blocks
        return [blocks[i].address - blocks[i - 1].end for i in range(1, len(blocks))]

    @staticmethod
    def _check_max_gap(max_gap: Optional[int]) -> None:
        if max_gap is not None and max_gap < 0:
            raise ValueError("max_gap must be None or >= 0 (got %d)" % max_gap)

    def _groups(self, max_gap: Optional[int]) -> List[Tuple[int, int]]:
        """``(first, stop)`` index ranges into ``blocks``; each range is one segment."""
        self._check_max_gap(max_gap)
        count = len(self.blocks)
        if count == 0:
            return []
        groups: List[Tuple[int, int]] = []
        first = 0
        for index, gap in enumerate(self._gaps(), start=1):
            if max_gap is not None and gap > max_gap:
                groups.append((first, index))
                first = index
        groups.append((first, count))
        return groups

    def segments(self, max_gap: Optional[int] = None, fill: int = DEFAULT_FILL,
                 max_bytes: int = DEFAULT_MAX_SEGMENT_BYTES) -> List[Segment]:
        """Build the segments to download.

        ``max_gap=None`` (md section 5.2) returns ONE segment from :attr:`start_address` to
        :attr:`end_address` (size = highest address + 1 - lowest address) with every gap
        filled with ``fill`` (0xFF).  With ``max_gap=N`` neighbouring blocks whose gap is at
        most N bytes are merged (gap filled) and a bigger gap starts a new segment, so
        ``max_gap=0`` returns the blocks unchanged.

        Raises :class:`HexFormatError` (before anything big is allocated) if a resulting
        segment would be larger than ``max_bytes``; this catches a wrong file whose regions
        lie hundreds of MiB apart.  An empty image returns ``[]``.
        """
        if not 0 <= fill <= 0xFF:
            raise ValueError("fill must be a byte value 0..255 (got %d)" % fill)
        blocks = self.blocks
        groups = self._groups(max_gap)
        for first, stop in groups:
            size = blocks[stop - 1].end - blocks[first].address
            if size > max_bytes:
                raise HexFormatError(self._too_big_message(first, stop, size, max_bytes))

        fill_byte = bytes((fill,))
        result: List[Segment] = []
        for first, stop in groups:
            if stop - first == 1:
                result.append(blocks[first])
                continue
            parts: List[bytes] = []
            cursor = blocks[first].address
            for blk in blocks[first:stop]:
                if blk.address > cursor:
                    parts.append(fill_byte * (blk.address - cursor))
                parts.append(blk.data)
                cursor = blk.end
            result.append(Segment(blocks[first].address, b"".join(parts)))
        return result

    def fill_bytes(self, max_gap: Optional[int] = None) -> int:
        """Number of fill bytes ``segments(max_gap)`` inserts (nothing is allocated)."""
        self._check_max_gap(max_gap)
        return sum(gap for gap in self._gaps() if max_gap is None or gap <= max_gap)

    def _too_big_message(self, first: int, stop: int, size: int, max_bytes: int) -> str:
        blocks = self.blocks
        start = blocks[first].address
        last = blocks[stop - 1].end - 1
        text = ("download segment 0x%08X..0x%08X would be %s bytes (%.1f MiB), more than the "
                "limit of %s bytes (%.1f MiB)"
                % (start, last, format(size, ","), size / 1048576.0,
                   format(max_bytes, ","), max_bytes / 1048576.0))
        widest = None
        for index in range(first + 1, stop):
            gap = blocks[index].address - blocks[index - 1].end
            if widest is None or gap > widest[0]:
                widest = (gap, blocks[index - 1].end, blocks[index].address)
        if widest is not None:
            text += ("; largest gap is %s bytes between 0x%08X and 0x%08X - is this the "
                     "right HEX file?" % (format(widest[0], ","), widest[1], widest[2]))
        return text


# ---------------------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------------------
def _not_a_record(line: str, line_no: int) -> HexFormatError:
    message = "record does not start with ':' (found %r)" % line[:1]
    if len(line) > 1 and line[0] in "sS" and line[1].isdigit():
        message += " - this looks like a Motorola S-record file, which is not supported"
    elif "�" in line[:64] or "\x00" in line[:64]:
        message += " - the file looks binary, not like Intel HEX text"
    return HexFormatError(message, line_no)


def _bad_digits(line: str, line_no: int) -> HexFormatError:
    """Explain why the text after the ':' of ``line`` is not a string of hex digit pairs."""
    body = line[1:]
    for column, char in enumerate(body, start=2):
        if char not in _HEX_DIGITS:
            return HexFormatError(
                "invalid character %r at column %d (only hexadecimal digits may follow ':')"
                % (char, column), line_no)
    if len(body) % 2:
        return HexFormatError("odd number of hex digits (%d) after ':'" % len(body), line_no)
    return HexFormatError("malformed record", line_no)  # not reachable, kept as a safety net


def _merge_runs(runs: Sequence[Tuple[int, bytes]]) -> Tuple[List[Segment], int, Optional[int]]:
    """Turn contiguous ``runs`` (in file order) into sorted, non-overlapping, non-touching blocks.

    Where runs overlap the run that comes later in the file wins.  Returns
    ``(blocks, overwritten_bytes, lowest_overwritten_address)``.  Only whole runs are moved
    around (slice operations), never single bytes.
    """
    count = len(runs)
    if count == 0:
        return [], 0, None
    if count == 1:
        return [Segment(runs[0][0], runs[0][1])], 0, None

    starts = [addr for addr, _ in runs]
    order = sorted(range(count), key=starts.__getitem__)  # stable: equal starts keep file order
    blocks: List[Segment] = []
    overwritten = 0
    lowest: Optional[int] = None
    pos = 0
    while pos < count:
        # A cluster is a chain of runs that overlap or touch, so its union is contiguous.
        start, data = runs[order[pos]]
        end = start + len(data)
        overlapping = False
        stop = pos + 1
        while stop < count:
            addr, data = runs[order[stop]]
            if addr > end:
                break
            if addr < end:
                overlapping = True
            end = max(end, addr + len(data))
            stop += 1

        members = order[pos:stop]
        if len(members) == 1:
            blocks.append(Segment(start, runs[members[0]][1]))
        elif not overlapping:  # only touching: concatenate in address order
            blocks.append(Segment(start, b"".join(runs[i][1] for i in members)))
        else:  # paint the runs in file order, so that later records win
            canvas = bytearray(end - start)
            written = bytearray(end - start)  # 1 = byte already written by an earlier run
            for i in sorted(members):
                addr, data = runs[i]
                low = addr - start
                high = low + len(data)
                again = written.count(1, low, high)
                if again:
                    overwritten += again
                    first = start + written.find(1, low, high)
                    if lowest is None or first < lowest:
                        lowest = first
                canvas[low:high] = data
                written[low:high] = b"\x01" * (high - low)
            blocks.append(Segment(start, bytes(canvas)))
        pos = stop
    return blocks, overwritten, lowest


def parse_intel_hex(text: str, *, path: str = "") -> HexImage:
    """Parse Intel HEX ``text`` (see the module docstring for the rules).

    ``path`` is only stored in :attr:`HexImage.path`.  Raises :class:`HexFormatError` for any
    format violation; the message names the 1-based line number.
    """
    if not isinstance(text, str):
        raise TypeError("parse_intel_hex() needs str, not %s (decode the bytes first, or use "
                        "load_intel_hex)" % type(text).__name__)
    if text[:1] == "﻿":
        text = text[1:]
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    fromhex = bytes.fromhex
    runs: List[Tuple[int, bytes]] = []  # contiguous runs of data records, in file order
    warnings: List[str] = []
    run_addr = 0
    run_end = -1  # exclusive end of the open run; -1 = no open run
    buf = bytearray()  # bytes of the open run
    base = 0  # current extended address (already shifted)
    segment_mode = False
    crossings = 0  # segment-mode records that run over the 64 KiB boundary
    first_crossing = 0
    eof_index = -1

    for index, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        if line[0] != ":":
            raise _not_a_record(line, index + 1)
        try:
            raw = fromhex(line[1:])
        except ValueError:
            raise _bad_digits(line, index + 1) from None
        size = len(raw)
        if size + size + 1 != len(line):  # fromhex() silently skips embedded whitespace
            raise _bad_digits(line, index + 1)
        if size < 5:
            raise HexFormatError(
                "record too short: %d byte(s), at least 5 are needed (count, 2 address, "
                "type, checksum)" % size, index + 1)
        count = raw[0]
        if size != count + 5:
            raise HexFormatError(
                "length mismatch: the record declares %d data byte(s) but holds %d"
                % (count, size - 5), index + 1)
        if sum(raw) & 0xFF:
            raise HexFormatError(
                "checksum error: record has 0x%02X, expected 0x%02X"
                % (raw[-1], (-sum(raw[:-1])) & 0xFF), index + 1)

        rtype = raw[3]
        if rtype == 0x00:
            if not count:
                continue  # zero length data record: nothing to store
            offset = (raw[1] << 8) | raw[2]
            addr = base + offset
            end = addr + count
            if end > _ADDRESS_LIMIT:
                raise HexFormatError(
                    "data record at 0x%08X (%d bytes) runs past the 32 bit address space"
                    % (addr, count), index + 1)
            if segment_mode and offset + count > 0x10000:
                crossings += 1
                if crossings == 1:
                    first_crossing = index + 1
            if addr == run_end:
                buf += raw[4:-1]
            else:
                if run_end >= 0:
                    runs.append((run_addr, bytes(buf)))
                buf = bytearray(raw[4:-1])
                run_addr = addr
            run_end = end
            continue

        required = _TYPE_LENGTHS.get(rtype)
        if required is None:
            raise HexFormatError("unsupported record type 0x%02X" % rtype, index + 1)
        if count != required:
            raise HexFormatError(
                "%s must carry %d data byte(s) but carries %d"
                % (_TYPE_NAMES[rtype], required, count), index + 1)
        if rtype == 0x01:
            eof_index = index
            break
        if rtype == 0x04:
            base = ((raw[4] << 8) | raw[5]) << 16
            segment_mode = False
        elif rtype == 0x02:
            base = ((raw[4] << 8) | raw[5]) << 4
            segment_mode = True
        # types 03 and 05 only name an entry point: ignored (md 5.1)

    if eof_index < 0:
        last = len(lines)
        while last > 0 and not lines[last - 1].strip():
            last -= 1
        raise HexFormatError(
            "end of file reached without an EOF record (':00000001FF'): the file is "
            "probably truncated", last if last else None)

    trailing = [i + 1 for i in range(eof_index + 1, len(lines)) if lines[i].strip()]
    if trailing:
        warnings.append(
            "%d non-blank line(s) after the EOF record (first at line %d) were ignored"
            % (len(trailing), trailing[0]))
    if crossings:
        warnings.append(
            "%d data record(s) in segment address mode cross the 64 KiB segment boundary "
            "(first at line %d); their bytes were placed linearly without wrap-around"
            % (crossings, first_crossing))

    if run_end >= 0:
        runs.append((run_addr, bytes(buf)))
    blocks, overwritten, lowest = _merge_runs(runs)
    if overwritten:
        warnings.append(
            "overlapping data records: %d byte(s) were overwritten by later records "
            "(lowest address 0x%08X); later records win" % (overwritten, lowest))
    return HexImage(blocks, path=path, warnings=warnings)


def load_intel_hex(path: str) -> HexImage:
    """Read and parse the Intel HEX file at ``path``.

    A UTF-8 BOM is accepted; undecodable bytes become U+FFFD and therefore show up as an
    ordinary format error with a line number.  May raise ``OSError`` (file cannot be read)
    or :class:`HexFormatError`.
    """
    path = os.fspath(path)
    with open(path, "rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise HexFormatError(
            "file is larger than %d MiB, which is far more than any Intel HEX image: wrong "
            "file selected?" % (MAX_FILE_BYTES // (1024 * 1024)))
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise HexFormatError(
            "the file is UTF-16 text (byte order mark found); save it as plain ASCII/UTF-8",
            1)
    text = raw.decode("utf-8-sig", errors="replace")
    del raw
    return parse_intel_hex(text, path=path)


def crc32_ieee(data: bytes, crc: int = 0) -> int:
    """CRC-32 IEEE 802.3 (poly 0x04C11DB7 reflected, init/xorout 0xFFFFFFFF), as in ``$31 01 FF 01``.

    ``crc`` is the value returned for the preceding part of the data, so a segment can be
    processed in pieces: ``crc32_ieee(b, crc32_ieee(a)) == crc32_ieee(a + b)``.
    Identical to ``zlib.crc32`` masked to 32 bits.
    """
    return zlib.crc32(data, crc) & 0xFFFFFFFF
