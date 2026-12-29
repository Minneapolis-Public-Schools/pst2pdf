"""The files attached to an item libpff does not know, read from the .pst itself.

libpff gives access to attachments only for the message classes it knows, and
"IPM.SkypeTeams.Message" is not one of them, so a picture pasted into a Teams
chat, or a document Copilot quoted, could be counted but not read. This reads
them from the structures of the file ([MS-PST] 2.3.1 to 2.3.3 and 2.4.6),
starting from the index calpeople.py already reads: an attachment is a node
below the item's own, and its properties, the file's bytes among them, are a
"property context" in that node's data.

The archive is untrusted, so every offset is checked by the slice or unpack
that uses it, depth is limited, and nothing can grow past the archive's size.
Whatever does not add up raises ValueError, struct.error or IndexError, and
costs that one attachment.
"""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass

from .calpeople import _ATTACHMENT, _Index, _Unsupported

ERRORS = (ValueError, struct.error, IndexError, KeyError, OSError)

# Every byte of a data block is swapped for another in almost every .pst
# ("compressible encryption", [MS-PST] 5.1). This turns them back.
_DECODE = bytes.fromhex(
    "47f1b4e60b6a7248854e9eebe2f89453e0bba002e85a09abdbe3bac67cc310dd39059630f53760828cc9134a6b1df3fb"
    "8f2697ca911701c4322d6e3195ffd923d1005e79dc443b1a28c5615720903d83b943be67d2464276c06d5b7eb20f1629"
    "3ca903540dda5ddff6b7c762cd8d06d3695c86d614f7a56675acb1e94521700c879f74a4224c6fbf1f56aa2eb3783350"
    "b0a392bccf191ca763cb1e4d3e4b1b9b4fe7f0eead3ab55904ea40552551e57a893868527bfc27aed7bdfa07f4cc8e5f"
    "ef359c842b15d5773449b6120a7f7188fd9d18417d93d8582ccefe24afdeb836c8a180a69998a82f0e816573e4c2a28a"
    "d4e111d0088b2af2ed9a643fc16cf9ec"
)
_PLAIN, _COMPRESSIBLE = 0, 1
_INLINE = {0x02, 0x03, 0x04, 0x0A, 0x0B}  # property types of four bytes or fewer
_FILE_DATA = 0x3701


@dataclass(frozen=True)
class Property:
    """What calpeople._string and _int read of a libpff entry."""

    value_type: int
    data: bytes

    @property
    def data_as_string(self) -> str:
        return self.data.decode("utf-16-le" if self.value_type == 0x1F else "cp1252", "replace")


class Attachments:
    """The attachments of any item of the open .pst, by the item's node ID."""

    def __init__(self, fh) -> None:
        self._index = _Index(fh)
        self._limit = os.fstat(fh.fileno()).st_size
        fh.seek(10)
        unicode_format = struct.unpack("<H", fh.read(2))[0] >= 23
        fh.seek(513 if unicode_format else 461)
        self._coding = fh.read(1)[0]
        if self._coding not in (_PLAIN, _COMPRESSIBLE):
            raise _Unsupported(f"encoding {self._coding}")
        self._id = "<Q" if unicode_format else "<I"
        self._items = {nid: sub for nid, _, sub, _ in self._index.nodes()}

    def of(self, nid: int) -> list[tuple[int, int]]:
        """A handle for :meth:`read` for each attachment of the item."""
        return [(data, sub) for n, data, sub in self._index.subnodes(self._items[nid]) if n & 0x1F == _ATTACHMENT]

    def read(self, handle: tuple[int, int]) -> dict[int, Property]:
        """The attachment's properties. The file itself is property 0x3701,
        which is left out when it cannot be read."""
        data, sub = handle
        below = {n: bid for n, bid, _ in self._index.subnodes(sub)}
        blocks = list(self._blocks(data))

        def heap(hid: int) -> bytes:
            block, at = blocks[hid >> 16], (hid & 0xFFFF) >> 5
            (table,) = struct.unpack_from("<H", block)
            (count,) = struct.unpack_from("<H", block, table)
            if not 1 <= at <= count:
                raise ValueError("no such heap item")
            start, end = struct.unpack_from("<HH", block, table + 4 + (at - 1) * 2)
            return block[start:end]

        def records(hid: int, levels: int):
            part = heap(hid) if hid else b""
            if levels == 0:
                yield from struct.iter_unpack("<HHI", part)
                return
            for _, lower in struct.iter_unpack("<HI", part):
                yield from records(lower, levels - 1)

        (root,) = struct.unpack_from("<I", blocks[0], 4)
        kind, key_size, value_size, levels, top = struct.unpack("<BBBBI", heap(root))
        if (kind, key_size, value_size) != (0xB5, 2, 6) or levels > 4:
            raise ValueError("not a list of properties")
        out = {}
        for key, value_type, value in records(top, levels):
            if value_type in _INLINE:
                content = struct.pack("<I", value)
            elif not value:
                content = b""
            elif value & 0x1F:  # too large for the heap: in a node of its own
                try:
                    content = b"".join(self._blocks(below[value]))
                except ERRORS:
                    if key != _FILE_DATA:
                        raise
                    continue  # its name can still be reported
            else:
                content = heap(value)
            out[key] = Property(value_type, content)
        return out

    def _blocks(self, bid: int):
        """The decoded data blocks of a node, in order."""
        left = self._limit
        for block in self._leaves(bid, 2):
            left -= len(block)
            if left < 0:  # one block listed over and over
                raise ValueError("larger than the archive")
            yield block.translate(_DECODE) if self._coding == _COMPRESSIBLE else block

    def _leaves(self, bid: int, below: int):
        offset, size = self._index._at[bid & ~1]
        data = self._index._read(offset, size)
        if len(data) != size:
            raise ValueError("cut short")
        if not bid & 2:
            yield data
            return
        kind, level, count, total = struct.unpack_from("<BBHI", data)
        if kind != 1 or not 1 <= level <= below:
            raise ValueError("damaged list of blocks")
        found = 0
        for i in range(count):
            (lower,) = struct.unpack_from(self._id, data, 8 + i * struct.calcsize(self._id))
            for block in self._leaves(lower, level - 1):
                found += len(block)
                yield block
        if found != total:
            raise ValueError("cut short")
