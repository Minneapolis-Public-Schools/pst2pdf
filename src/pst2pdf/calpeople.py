"""Stage 1b: put the organizer and attendees back into readpst's .ics files.

readpst writes no ORGANIZER or ATTENDEE for a calendar item, although the
archive holds both. ``add_people`` reads them from the .pst with libpff and
adds them to each extracted .ics file as ordinary iCalendar lines, so
``calendar.parse_ics`` needs to know nothing about it.

Names on the wrong meeting would be worse than no names, so items are matched
exactly. readpst's ``UID`` is the ID of a block of the .pst that belongs to
the item: its data block, or one from its subnodes (usually the recipient
table). Block IDs are unique within a file, and libpff does not expose them,
so ``_block_owners`` reads the two B-trees that say which item owns which
block ([MS-PST] 2.2.2.7 and 2.2.2.8.3.3). An item is skipped when no single
item owns the block, or when neither subject nor start time agrees.

libpff is C code reading an untrusted file, so it runs in a process of its
own with a time limit. If that crashes or hangs, the run goes on without the
names it had not added yet, and START HERE counts the items that lack them.
"""

from __future__ import annotations

import logging
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

TIMEOUT = 900  # seconds; an archive of a few hundred MB takes one or two

# MAPI properties
_SUBJECT, _START, _DISPLAY_CC, _DISPLAY_TO = 0x0037, 0x0060, 0x0E03, 0x0E04
_NAME, _EMAIL, _SMTP = 0x3001, 0x3003, 0x39FE
_RECIPIENT_TYPE, _RECIPIENT_FLAGS = 0x0C15, 0x5FFD
_ORGANIZER_FLAG = 0x2  # in _RECIPIENT_FLAGS
_OPTIONAL = 2  # _RECIPIENT_TYPE: 1 required, 2 optional, 3 a room or other resource
# (name, SMTP address, address of any type): who the item is from, then who
# created it on their behalf, which is the same person unless a delegate did.
_ORGANIZER_PROPS = ((0x0042, 0x5D02, 0x0065), (0x0C1A, 0x5D01, 0x0C1F))

_NORMAL_MESSAGE, _ATTACHMENT = 0x04, 0x05  # node types: the low five bits of a node ID

Person = tuple[str, str]  # (display name, address); either may be ""


# ---------------------------------------------------------------------------
# Which item owns a block
# ---------------------------------------------------------------------------


class _Unsupported(ValueError):
    pass


class _Index:
    """The two B-trees of the open .pst: its nodes and its blocks."""

    def __init__(self, fh):
        self._fh = fh
        header = fh.read(564)
        if header[:4] != b"!BDN" or len(header) < 564:
            raise _Unsupported("not a .pst file")
        version = struct.unpack_from("<H", header, 10)[0]
        if version == 23:  # Unicode, Outlook 2003 and later
            nodes_at, blocks_at = struct.unpack_from("<Q", header, 224)[0], struct.unpack_from("<Q", header, 240)[0]
            counts_at, branch, node, block = 488, "<QQQ", "<QQQI", "<QQH"
            entries_at, leaf, inner = 8, "<QQQ", "<QQ"
        elif version in (14, 15):  # ANSI
            nodes_at, blocks_at = struct.unpack_from("<I", header, 188)[0], struct.unpack_from("<I", header, 196)[0]
            counts_at, branch, node, block = 496, "<III", "<IIII", "<IIH"
            entries_at, leaf, inner = 4, "<III", "<II"
        else:
            raise _Unsupported(f".pst format version {version}")
        self._counts_at, self._branch = counts_at, branch
        self._nodes, self._blocks = (nodes_at, node), (blocks_at, block)
        self._entries_at, self._leaf, self._inner = entries_at, leaf, inner
        # The lowest bit of a block ID is reserved and not part of it.
        self._at = {bid & ~1: (offset, size) for bid, offset, size in self._tree(*self._blocks)}

    def _read(self, offset: int, size: int) -> bytes:
        self._fh.seek(offset)
        return self._fh.read(size)

    def _tree(self, offset: int, fmt: str, below: int = 256):
        page = self._read(offset, 512)
        count, _, size, level = page[self._counts_at : self._counts_at + 4]
        if level >= below:  # levels only go down; a crafted file could loop
            raise _Unsupported("damaged index")
        for i in range(count):
            if level:
                yield from self._tree(struct.unpack_from(self._branch, page, i * size)[2], fmt, level)
            else:
                yield struct.unpack_from(fmt, page, i * size)

    def nodes(self):
        """(node ID, data block ID, subnode block ID, parent node ID)."""
        for nid, data, sub, parent in self._tree(*self._nodes):
            yield nid & 0xFFFFFFFF, data, sub, parent

    def subnodes(self, bid: int, below: int = 2):
        """(node ID, data block ID, subnode block ID) of everything kept under one item."""
        if not bid & ~1 or bid & ~1 not in self._at:
            return
        data = self._read(*self._at[bid & ~1])
        kind, level, count = struct.unpack_from("<BBH", data)
        if kind != 2 or level >= below:
            raise _Unsupported("damaged subnode block")
        fmt = self._inner if level else self._leaf
        for i in range(count):
            entry = struct.unpack_from(fmt, data, self._entries_at + i * struct.calcsize(fmt))
            if level:
                yield from self.subnodes(entry[1], level)
            else:
                yield entry[0] & 0xFFFFFFFF, entry[1], entry[2]


def message_nodes(fh) -> dict[int, tuple[int, int]]:
    """{node ID: (its folder's node ID, how many attachments it has)} for every
    message, note, task or other item in a folder of the open .pst. Outlook's
    hidden settings items are of another node type and not among them."""
    index = _Index(fh)
    out = {}
    for nid, _, sub_bid, parent in index.nodes():
        if nid & 0x1F != _NORMAL_MESSAGE:
            continue
        try:
            attached = sum(1 for sub, _, _ in index.subnodes(sub_bid) if sub & 0x1F == _ATTACHMENT)
        except (_Unsupported, struct.error):
            attached = 0
        out[nid] = (parent, attached)
    return out


def _block_owners(fh) -> dict[int, set[int]]:
    """{block ID: node IDs of the messages it belongs to} for the open .pst."""
    index = _Index(fh)
    owners: dict[int, set[int]] = {}
    for nid, data_bid, sub_bid, _ in index.nodes():
        if nid & 0x1F != _NORMAL_MESSAGE:
            continue
        owned = [data_bid]
        try:
            owned.extend(bid for _, bid, _ in index.subnodes(sub_bid))
        except (_Unsupported, struct.error):
            log.debug("item %#x: subnodes could not be read", nid)
        for bid in owned:
            owners.setdefault(bid & ~1, set()).add(nid)
    return owners


# ---------------------------------------------------------------------------
# What libpff says about an item
# ---------------------------------------------------------------------------


def _props(record_set) -> dict:
    out: dict = {}
    for i in range(record_set.number_of_entries):
        try:
            entry = record_set.get_entry(i)
            out.setdefault(entry.entry_type, entry)
        except OSError:
            continue
    return out


def _string(props: dict, key: int) -> str:
    entry = props.get(key)
    if entry is None or entry.value_type not in (0x1E, 0x1F) or not entry.data:
        return ""
    try:
        text = entry.data_as_string or ""
    except (OSError, UnicodeError):
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())


def _int(props: dict, key: int) -> int:
    entry = props.get(key)
    return int.from_bytes(entry.data or b"", "little") if entry is not None else 0


def _start(props: dict) -> datetime | None:
    ticks = _int(props, _START)
    try:
        return datetime(1601, 1, 1) + timedelta(microseconds=ticks // 10) if ticks else None
    except OverflowError:
        return None


def _person(props: dict, name: int, smtp: int, email: int) -> Person:
    """An Exchange address ("/o=ExchangeLabs/…") means nothing on a page, so
    only something with an @ counts as an address."""
    address = next((a for a in (_string(props, smtp), _string(props, email)) if "@" in a and not a.startswith("/")), "")
    label = _string(props, name)
    if label.startswith("/") and "/cn=" in label.lower():
        label = ""
    return ("" if label.lower() == address.lower() else label), address


def _people(item) -> tuple[Person, list[tuple[Person, bool]]]:
    """(organizer, [(attendee, optional)]), required attendees first. The
    organizer is on the recipient list too and is left out of it here."""
    props = _props(item.get_record_set(0))
    organizer = next((p for p in (_person(props, *keys) for keys in _ORGANIZER_PROPS) if any(p)), ("", ""))

    attendees: list[tuple[Person, bool]] = []
    table = getattr(item, "recipients", None)  # a Teams snapshot has no table
    for i in range(table.number_of_record_sets if table else 0):
        row = _props(table.get_record_set(i))
        if _int(row, _RECIPIENT_FLAGS) & _ORGANIZER_FLAG:
            continue
        attendees.append((_person(row, _NAME, _SMTP, _EMAIL), _int(row, _RECIPIENT_TYPE) == _OPTIONAL))
    if not attendees:  # names only, but better than none
        for key, optional in ((_DISPLAY_TO, False), (_DISPLAY_CC, True)):
            attendees += [((name.strip(), ""), optional) for name in _string(props, key).split(";")]

    def is_organizer(person: Person) -> bool:
        if person[1] and organizer[1]:
            return person[1].lower() == organizer[1].lower()
        return bool(person[0]) and person[0].lower() == organizer[0].lower()

    kept = [(p, optional) for p, optional in attendees if any(p) and not is_organizer(p)]
    return organizer, sorted(kept, key=lambda a: a[1])


# ---------------------------------------------------------------------------
# The .ics files
# ---------------------------------------------------------------------------


def _ics_value(text: str, name: str) -> str:
    m = re.search(rf"^{name}(?:;[^:\r\n]*)?:(.*)$", re.sub(r"\r?\n[ \t]", "", text), re.MULTILINE)
    return m.group(1).strip() if m else ""


def _same_item(text: str, props: dict) -> bool:
    """A second opinion on the block ID match: subject or start time agrees."""

    def letters(value: str) -> str:
        return re.sub(r"[\W_]", "", value).lower()

    # A subject may open with \x01 and the length of its "RE: " prefix.
    entry = props.get(_SUBJECT)
    try:
        raw = (entry.data_as_string or "") if entry is not None and entry.data else ""
    except (OSError, UnicodeError):
        raw = ""
    subject = letters(re.sub(r"^\x01.", "", raw, flags=re.DOTALL))
    if subject and subject == letters(re.sub(r"\\[nN]", " ", _ics_value(text, "SUMMARY"))):
        return True
    start = _start(props)
    return start is not None and f"{start:%Y%m%dT%H%M%S}" == _ics_value(text, "DTSTART").rstrip("Z")


def _line(prop: str, person: Person, extra: str = "") -> str:
    name, address = person
    cn = name.replace('"', "'").replace("^", "^^").replace("\\", "\\\\")
    return f'{prop}{f";CN=\"{cn}\"" if cn else ""}{extra}:mailto:{re.sub(r"\s", "", address)}'


def _with_people(text: str, organizer: Person, attendees: list[tuple[Person, bool]]) -> str:
    lines = [_line("ORGANIZER", organizer)] if any(organizer) else []
    lines += [_line("ATTENDEE", p, f";ROLE={'OPT' if optional else 'REQ'}-PARTICIPANT") for p, optional in attendees]
    head, end, tail = text.rpartition("END:VEVENT")
    return head + "".join(f"{line}\n" for line in lines) + end + tail if end else text


def _items(folder, wanted: set[int]):
    for i in range(folder.number_of_sub_messages):
        try:
            item = folder.get_sub_message(i)
            if item.identifier in wanted:
                yield item
        except OSError:
            continue
    for i in range(folder.number_of_sub_folders):
        try:
            sub = folder.get_sub_folder(i)
        except OSError:
            continue
        yield from _items(sub, wanted)


def _add_people(pst_path: Path, tree: Path) -> tuple[int, int]:
    """(files given an organizer or attendees, calendar files) under *tree*."""
    import pypff

    files = sorted(tree.rglob("*.ics"))
    with open(pst_path, "rb") as fh:
        owners = _block_owners(fh)
    by_item: dict[int, list[Path]] = {}
    for path in files:
        try:
            uid = int(_ics_value(path.read_text("utf-8", "surrogateescape"), "UID"), 16)
        except ValueError:
            continue
        owner = owners.get(uid & ~1, set())
        if len(owner) == 1:
            by_item.setdefault(next(iter(owner)), []).append(path)

    archive = pypff.file()
    archive.open(str(pst_path))
    done = 0
    try:
        for item in _items(archive.get_root_folder(), set(by_item)):
            # pop: a file must never be given its lines twice
            for path in by_item.pop(item.identifier, []):
                try:
                    text = path.read_bytes().decode("utf-8", "surrogateescape")
                    if not _same_item(text, _props(item.get_record_set(0))):
                        log.warning("%s: does not match its item in the archive; people not added", path.name)
                        continue
                    new = _with_people(text, *_people(item))
                    if new != text:
                        # In one step, so a crash cannot leave half a file.
                        part = path.with_name(path.name + ".part")
                        part.write_bytes(new.encode("utf-8", "surrogateescape"))
                        os.replace(part, path)
                        done += 1
                except (OSError, ValueError, struct.error) as exc:
                    log.warning("%s: organizer and attendees could not be read (%s)", path.name, exc)
    finally:
        archive.close()
    return done, len(files)


def add_people(pst_path: Path, tree: Path) -> None:
    """Complete every .ics file under *tree*. Never raises: a calendar item
    without its people is still worth producing."""
    if next(tree.rglob("*.ics"), None) is None:
        return
    # -P: never import from the current directory.
    cmd = [sys.executable, "-P", "-m", "pst2pdf.calpeople", str(pst_path), str(tree)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("organizers and attendees of calendar items could not all be read: %s", type(exc).__name__)
    else:
        for line in result.stderr.strip().splitlines()[-20:]:
            log.warning("calendar people: %s", line)
        if result.returncode != 0:
            log.warning("organizers and attendees of calendar items could not all be read (exit %d)", result.returncode)
        elif result.stdout.strip():
            log.info("calendar items given an organizer or attendees: %s", result.stdout.strip())
    for part in tree.rglob("*.ics.part"):
        part.unlink()


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    try:
        done, total = _add_people(Path(argv[0]), Path(argv[1]))
    except (ImportError, OSError, ValueError, struct.error) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"{done} of {total}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
