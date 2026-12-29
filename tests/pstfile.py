"""Writes small .pst files (Unicode format) that both readpst and
libpff read, so tests can use the real tools on made-up mail."""

from __future__ import annotations

import binascii
import struct
from datetime import datetime
from pathlib import Path

from pst2pdf.pstfiles import _DECODE

INT, DOUBLE, BOOL, TEXT, TIME, BINARY = 0x03, 0x05, 0x0B, 0x1F, 0x40, 0x102
STORE, ROOT, NAMES, TOP = 0x21, 0x122, 0x61, 0x8022
WHEN = datetime(2026, 3, 2, 15, 0)
_ENCODE = bytes(_DECODE.index(i) for i in range(256))
TASK_SET = bytes.fromhex("0320060000000000c000000000000046")


def filetime(when: datetime) -> bytes:
    return struct.pack("<Q", int((when - datetime(1601, 1, 1)).total_seconds()) * 10**7)


def _crc(data: bytes) -> int:
    # CRC-32 without the usual inversions before and after.
    return binascii.crc32(data, 0xFFFFFFFF) ^ 0xFFFFFFFF


def _signature(offset: int, bid: int) -> int:
    value = (offset ^ bid) & 0xFFFFFFFF
    return (value >> 16) ^ (value & 0xFFFF)


def _heap(kind: int, items: list[bytes]) -> bytes:
    data, offsets = bytearray(12), []
    for item in items:
        offsets.append(len(data))
        data += item
    offsets.append(len(data))
    data += bytes(len(data) % 2)
    struct.pack_into("<HBBI", data, 0, len(data), 0xEC, kind, 0x20)
    data += struct.pack("<HH", len(items), 0) + b"".join(struct.pack("<H", o) for o in offsets)
    assert len(data) < 8100, "one block per item is all this writer does"
    return bytes(data)


def _properties(props: dict) -> bytes:
    """{property ID: (type, value)}, as a property context."""
    items, records = [b"", b""], b""
    for key, (kind, value) in sorted(props.items()):
        if not isinstance(value, int):
            value = value.encode("utf-16-le") if isinstance(value, str) else value
            items.append(value)
            value = len(items) << 5 if value else 0
        records += struct.pack("<HHI", key, kind, value)
    items[:2] = struct.pack("<BBBBI", 0xB5, 2, 6, 0, 0x40), records
    return _heap(0xBC, items)


def _attachment_table(nids: list[int]) -> bytes:
    columns = [(0x67F20003, 0, 4, 0), (0x67F30003, 4, 4, 1), (0x0E200003, 8, 4, 2), (0x37050003, 12, 4, 3)]
    info = struct.pack("<BBHHHHIII", 0x7C, len(columns), 16, 16, 16, 17, 0x40, 0x80, 0)
    return _heap(0x7C, [
        info + b"".join(struct.pack("<IHBB", *c) for c in columns),
        struct.pack("<BBBBI", 0xB5, 4, 4, 0, 0x60),
        b"".join(struct.pack("<II", nid, i) for i, nid in enumerate(nids)),
        b"".join(struct.pack("<IIII", nid, i, 100, 1) + b"\xf0" for i, nid in enumerate(nids)),
    ])


class PstFile:
    def __init__(self, encoded: bool = False) -> None:
        """*encoded*: with every data block's bytes swapped, as Outlook and Purview write them."""
        self._encoded = encoded
        self._blocks: list[tuple[int, bytes]] = []
        self._nodes: list[tuple[int, int, int, int]] = []
        self._next = 0x200004
        self._folders = 0x8062
        entry = bytes(20) + struct.pack("<I", TOP)
        self._node(STORE, 0, {0x3001: (TEXT, "Personal"), 0x35E0: (BINARY, entry), 0x35E3: (BINARY, entry[:20] + b"\x42\x80\0\0")})
        self._node(ROOT, ROOT, {0x3001: (TEXT, ""), 0x3602: (INT, 0)})
        self._node(TOP, ROOT, {0x3001: (TEXT, "Top of Personal Folders"), 0x3602: (INT, 0)})
        # Named properties 0x8000 to 0x8003: a task's status, due date, owner and share done.
        names = b"".join(struct.pack("<IHH", n, 3 << 1, i) for i, n in enumerate((0x8101, 0x8105, 0x811F, 0x8102)))
        self._node(NAMES, 0, {1: (INT, 251), 2: (BINARY, TASK_SET), 3: (BINARY, names), 4: (BINARY, b"")})

    def _block(self, data: bytes, internal: bool = False) -> int:
        bid = 4 * (len(self._blocks) + 1) | (2 if internal else 0)
        if self._encoded and not internal:
            data = data.translate(_ENCODE)
        self._blocks.append((bid, data))
        return bid

    def _long(self, content: bytes) -> int:
        """Content too large for one block: a block that lists the others."""
        bids = [self._block(content[i : i + 8176]) for i in range(0, len(content), 8176)]
        return self._block(struct.pack("<BBHI", 1, 1, len(bids), len(content)) + struct.pack(f"<{len(bids)}Q", *bids), internal=True)

    def _attachment(self, name: str | None, content: bytes | None) -> tuple[int, int]:
        """(its data block, its subnode block)."""
        props = {0x3707: (TEXT, name)} if name else {}
        if content is None:  # a link to a file kept elsewhere
            return self._block(_properties({**props, 0x3705: (INT, 7)})), 0
        props |= {0x3705: (INT, 1), 0x0E20: (INT, len(content)), 0x3701: (BINARY, content)}
        if len(content) <= 3000:
            return self._block(_properties(props)), 0
        props[0x3701] = (BINARY, 0x801F)
        below = struct.pack("<BBHI", 2, 0, 1, 0) + struct.pack("<QQQ", 0x801F, self._long(content), 0)
        return self._block(_properties(props)), self._block(below, internal=True)

    def _node(self, nid: int, parent: int, props: dict, subnodes=()) -> None:
        sub = 0
        if subnodes:
            entries = b"".join(struct.pack("<QQQ", *s) for s in sorted(subnodes))
            sub = self._block(struct.pack("<BBHI", 2, 0, len(subnodes), 0) + entries, internal=True)
        self._nodes.append((nid, self._block(_properties(props)), sub, parent))

    def folder(self, name: str, parent: int = TOP) -> int:
        nid, self._folders = self._folders, self._folders + 0x20
        self._node(nid, parent, {0x3001: (TEXT, name), 0x3602: (INT, 1), 0x3603: (INT, 0), 0x360A: (BOOL, 0)})
        return nid

    def item(self, folder: int, message_class: str | None, subject: str = "", files=(), to="Sam Roe", body="Body text", **extra) -> int:
        """*files*: (name or None, content, or None for a link). *extra*: p1000=(type, value) sets property 0x1000."""
        props = {0x0039: (TIME, filetime(WHEN)), 0x3007: (TIME, filetime(WHEN)), 0x0C1A: (TEXT, "Pat Doe"),
                 0x0042: (TEXT, "Pat Doe"), 0x0E07: (INT, 1), 0x0E04: (TEXT, to), 0x0037: (TEXT, subject), 0x1000: (TEXT, body)}
        if message_class is not None:
            props[0x001A] = (TEXT, message_class)
        props |= {int(k[1:], 16): v for k, v in extra.items()}
        nids = [0x8025 + 0x20 * i for i in range(len(files))]
        subnodes = [(0x671, self._block(_attachment_table(nids)), 0)] if files else []
        for nid, (name, content) in zip(nids, files):
            subnodes.append((nid, *self._attachment(name, content)))
        nid, self._next = self._next, self._next + 0x20
        self._node(nid, folder, {k: v for k, v in props.items() if v is not None}, subnodes)
        return nid

    def write(self, path: Path) -> Path:
        out = bytearray(0x4600)
        placed = []
        for bid, data in self._blocks:
            at = len(out)
            out += data + bytes(-(len(data) + 16) % 64)
            out += struct.pack("<HHIQ", len(data), _signature(at, bid), _crc(data), bid)
            placed.append((bid, struct.pack("<QQHHI", bid, at, len(data), 2, 0)))
        out += bytes(-len(out) % 512)
        pages = iter(range(0x10000, 0x7FFFFFFF, 4))

        def page(entries: list[bytes], kind: int, level: int) -> tuple[int, int]:
            at, bid, size = len(out), next(pages), len(entries[0])
            body = b"".join(entries).ljust(488, b"\0") + struct.pack("<BBBBI", len(entries), 488 // size, size, level, 0)
            out.extend(body + struct.pack("<BBHIQ", kind, kind, _signature(at, bid), _crc(body), bid))
            return bid, at

        def tree(entries: list[tuple[int, bytes]], kind: int) -> tuple[int, int]:
            level = 0
            while True:
                per = 488 // len(entries[0][1])
                groups = [entries[i : i + per] for i in range(0, len(entries), per)]
                made = [(g[0][0], *page([e for _, e in g], kind, level)) for g in groups]
                if len(made) == 1:
                    return made[0][1:]
                entries, level = [(key, struct.pack("<QQQ", key, bid, at)) for key, bid, at in made], level + 1

        blocks = tree(sorted(placed), 0x80)
        nodes = tree(sorted((n[0], struct.pack("<QQQII", *n, 0)) for n in self._nodes), 0x81)
        header = bytearray(564)
        header[:4], header[8:10], header[14:16], header[512] = b"!BDN", b"SM", b"\1\1", 0x80
        header[513] = self._encoded
        struct.pack_into("<HH", header, 10, 23, 19)
        struct.pack_into("<Q", header, 184, len(out))
        struct.pack_into("<QQQQ", header, 216, *nodes, *blocks)
        struct.pack_into("<I", header, 4, _crc(bytes(header[8:479])))
        struct.pack_into("<I", header, 524, _crc(bytes(header[8:524])))
        out[:564] = header
        path.write_bytes(out)
        return path
