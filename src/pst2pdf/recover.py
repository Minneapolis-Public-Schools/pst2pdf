"""Stage 1c: account for every item readpst did not write.

readpst writes mail, contacts, journal entries and appointments. It skips
every other item (tasks, sticky notes, posts, sharing messages, anything of a
class it does not know), an item it cannot parse, and every folder outside the
mailbox's own folder tree, and says so at most with a count. This stage finds
those items, writes the ones libpff can read as .eml files next to readpst's,
so that they get pages like any message, and reports the rest by name.

Nothing here guesses from an item's class what readpst did. readpst's debug
log names the node ID of each item and what became of it (``ReadpstLog``), and
the archive's own index lists the node ID of every item there is. What is in
the index and was not written is missing.

libpff is C code reading an untrusted file, so ``main`` runs in a process of
its own with a time limit, and reports each item as it goes: after a crash,
every item it had not reached is reported as unread.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import struct
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import compressed_rtf

from . import calpeople, pstfiles
from .calpeople import _int, _person, _props, _string

log = logging.getLogger(__name__)

TIMEOUT = 1800  # seconds

# The files this stage writes. readpst's are "<number>.eml", so the name alone
# says that the item header in one of these can be believed.
FILE_NAME_RE = re.compile(r"^item-[0-9a-f]+(?:-\d+)?\.eml$")
ITEM_HEADER = "X-Pst2pdf-Item"

_FOLDER = 0x02  # a node type: the low five bits of a node ID
_TOP_OF_FOLDERS = 0x35E0  # on the message store: the folder readpst starts from


# ---------------------------------------------------------------------------
# What readpst did
# ---------------------------------------------------------------------------


class ReadpstLog:
    """Reads readpst's debug log through a named pipe while readpst runs (the
    log is some 10 KB per item, too much to keep).

    ``args`` go on readpst's command line. Afterwards ``written`` holds the
    node ID of every item it wrote a file for, and ``attached`` those of
    messages with something attached that it could not write. ``files()`` says
    which file is which item, and of what Outlook class.

    readpst numbers the files of a folder in the order it writes them, and
    each folder inside it takes a number too. The log names every directory it
    makes and says when it is done with it.
    """

    _LINE_RE = re.compile(
        rb"readpst\.c\(\d+\) (?:Desc Email ID 0x[0-9a-f]+ \[d_ptr->d_id = 0x([0-9a-f]+)\]"
        rb"|(Processing (?:Contact|Email|Journal Entry|Appointment Entry)\s*$)"
        rb"|(skipping (?:contact|email|journal entry|appointment): )"
        rb"|(write_embedded_message: pst_parse_item |Couldn't find )"
        rb"|(Processing Folder )"
        rb"|about to try creating ([^\n]*)"
        rb"|(processed item count for folder ))"
    )
    # From the start of the line: a subject is logged too, and could hold this text.
    _CLASS_RE = re.compile(rb"^\d+ [\w ]+ libpst\.c\(\d+\) Message class (.*?) \[\d+\]\s*$")

    def __init__(self, path: Path):
        self.path = path
        self.args = ["-d", str(path), "-L", "2"]
        self.seen: set[int] = set()
        self.written: set[int] = set()
        self.attached: set[int] = set()
        self._current = 0
        self._class = ""
        self._open: list[list] = []  # [directory name, numbers used] from the top down
        self._just_made = False
        self._files: list[tuple[tuple[bytes, ...], int, int, str]] = []  # directory, number, node ID, class

    def _number(self) -> int:
        if not self._open:
            return 0
        self._open[-1][1] += 1
        return self._open[-1][1]

    def _read(self, line: bytes) -> None:
        if not self._class and (found := self._CLASS_RE.match(line)):  # the item's own: it comes before any attached to it
            self._class = found.group(1).decode("ascii", "replace")
        # A message without a line break is followed by the next one on the same line.
        for m in self._LINE_RE.finditer(line):
            if m.group(1):
                self._current = int(m.group(1), 16)
                self.seen.add(self._current)
                self._class, self._just_made = "", False
            elif m.group(2):
                self.written.add(self._current)
                self._files.append((tuple(name for name, _ in self._open), self._number(), self._current, self._class))
                self._class = self._class or "-"  # whatever class follows is an attached message's
            elif m.group(3):
                self.written.discard(self._current)
            elif m.group(4):
                self.attached.add(self._current)
            elif m.group(5):
                self._number()
            elif m.group(6) is not None:
                if self._just_made:  # that name was taken, so it tries another
                    self._open.pop()
                self._open.append([m.group(6), 0])
                self._just_made = True
            elif m.group(7) and self._open:
                self._open.pop()

    def files(self, tree: Path) -> dict[str, tuple[int, str]]:
        """{path under *tree*: (node ID, Outlook class)} for each file readpst
        wrote; empty unless the log and the files agree on every one of them,
        since one number off would give every later file its neighbor's class."""
        there = {p.relative_to(tree).with_suffix("").as_posix(): p for p in tree.rglob("*")
                 if p.suffix in (".eml", ".ics", ".vcf") and p.is_file() and not FILE_NAME_RE.match(p.name)}
        logged = {"/".join([*(os.fsdecode(n) for n in names), str(number)]): (nid, cls) for names, number, nid, cls in self._files}
        if len(logged) != len(self._files) or logged.keys() != there.keys():
            return {}
        return {there[key].relative_to(tree).as_posix(): found for key, found in logged.items()}

    def _drain(self, fd: int, end: bytes) -> None:
        with open(fd, "rb") as pipe:
            for line in pipe:
                if end in line:
                    return
                self._read(line)

    def __enter__(self) -> "ReadpstLog":
        os.mkfifo(self.path, 0o600)
        # Open for both, so that opening does not wait for readpst and its
        # exit is not taken for the end. The end is a line only we can write.
        self._fd = os.open(self.path, os.O_RDWR)
        self._end = secrets.token_hex(16).encode()
        self._thread = threading.Thread(target=self._drain, args=(os.dup(self._fd), self._end), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        os.write(self._fd, b"\n" + self._end + b"\n")
        self._thread.join()
        os.close(self._fd)
        self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# An item as an .eml file
# ---------------------------------------------------------------------------

_LABELS = (  # by the start of the message class
    ("ipm.taskrequest", "Task request"),
    ("ipm.task", "Task"),
    ("ipm.stickynote", "Note"),
    ("ipm.activity", "Journal entry"),
    ("ipm.post", "Post"),
    ("ipm.document", "Document"),
    ("ipm.appointment", "Calendar item"),
    ("ipm.schedule", "Meeting message"),
    ("ipm.sharing", "Sharing message"),
    ("ipm.skypeteams", "Teams message"),
    ("ipm.distlist", "Contact list"),
    ("ipm.contact", "Contact"),
    ("ipm.abchperson", "Contact"),
    ("ipm.note", "Message"),
)
CONTACT_LABELS = ("Contact", "Contact list")
OTHER_LABEL = "Outlook item"

_TASK, _APPOINTMENT, _JOURNAL = (
    b"\x03\x20\x06\x00", b"\x02\x20\x06\x00", b"\x0a\x20\x06\x00"  # the first bytes of {0006200x-…}
)
_TASK_STATUS = ("Not started", "In progress", "Completed", "Waiting on someone else", "Deferred")


def _label(message_class: str) -> str:
    name = message_class.lower()
    return next((label for start, label in _LABELS if name == start or name.startswith(start + ".")), OTHER_LABEL)


# A chat, a channel or a one-to-one chat, as Teams names them. It ends where
# anything else begins: a value can hold more than the ID.
_CHAT_ID_RE = re.compile(r"(?:19|48):[\w.+-]{4,200}@(?:thread\.\w+|unq\.gbl\.spaces)", re.ASCII)
_CHAT_ID = 0x366B  # where Purview's exports have it
_BODIES = (0x1000, 0x1009, 0x1013)  # people paste links to other chats


def _chat_id(props: dict) -> str:
    """The Teams chat a message belongs to, "" when it is not recorded. When a
    value names several, all of them together: it can only keep chats apart."""
    for key in (_CHAT_ID, *sorted(k for k in props if k != _CHAT_ID and k not in _BODIES)):
        found = set(_CHAT_ID_RE.findall(_string(props, key)))
        if found:
            return " ".join(sorted(found))
    return ""


def _time(props: dict, key: int | None) -> datetime | None:
    ticks = _int(props, key)
    try:
        when = datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
    except OverflowError:
        return None
    return when if 1900 < when.year < 4500 else None  # 4501 is Outlook's "none"


def _named_props(archive) -> dict[tuple[bytes, int], int]:
    """{(start of the property set, its number): the property ID this archive uses}."""
    entries = _props(archive.get_name_to_id_map().get_record_set(0))
    guids, table = entries[0x0002].data or b"", entries[0x0003].data or b""
    out = {}
    for at in range(0, len(table) - 7, 8):
        number, guid, index = struct.unpack_from("<IHH", table, at)
        if not guid & 1 and guid >> 1 >= 3:
            start = ((guid >> 1) - 3) * 16
            out[guids[start : start + 4], number] = 0x8000 + index
    return out


def _details(label: str, message_class: str, props: dict, named: dict) -> list[list[str]]:
    """What a page shows about the item besides the header every message has."""

    def text(group: bytes, number: int) -> str:
        return _string(props, named.get((group, number), -1))

    def when(group: bytes, number: int, form: str = "%a, %d %b %Y %H:%M %Z") -> str:
        value = _time(props, named.get((group, number), -1))
        # A task's dates are days, stored as midnight UTC.
        return "" if value is None else (value if "%H" not in form else value.astimezone()).strftime(form)

    rows: list[tuple[str, str]] = []
    if label in ("Task", "Task request"):
        status = named.get((_TASK, 0x8101), -1)
        if status in props:
            number = _int(props, status)
            rows.append(("Status", _TASK_STATUS[number] if number < len(_TASK_STATUS) else str(number)))
        raw = props.get(named.get((_TASK, 0x8102), -1))
        if raw is not None and len(raw.data or b"") == 8:
            share = struct.unpack("<d", raw.data)[0]
            if 0 < share <= 1:
                rows.append(("Complete", f"{share:.0%}"))
        rows += [(name, when(_TASK, number, "%a, %d %b %Y"))
                 for name, number in (("Start", 0x8104), ("Due", 0x8105), ("Completed", 0x810F))]
        rows += [("Owner", text(_TASK, 0x811F)), ("Assigned by", text(_TASK, 0x8121))]
    elif label == "Journal entry":
        rows += [("Entry type", text(_JOURNAL, 0x8700)), ("Start", when(_JOURNAL, 0x8706)), ("End", when(_JOURNAL, 0x8708))]
    elif label in ("Calendar item", "Meeting message"):
        rows += [("Start", when(_APPOINTMENT, 0x820D)), ("End", when(_APPOINTMENT, 0x820E)), ("Place", text(_APPOINTMENT, 0x8208))]
    elif label == OTHER_LABEL:
        rows.append(("Item type", message_class or "not recorded"))
    return [[name, value] for name, value in rows if value]


def _mailbox(person: calpeople.Person) -> str:
    """Always quoted, so nothing in a name is read as an address or a list."""
    name, address = (re.sub(r'["\\]', "'", part) for part in person)
    name = name.replace("<", "(").replace(">", ")")
    address = re.sub(r"[\s<>;,']", "", address)
    if not address:
        return f'"{name}"' if name else ""
    return f'"{name}" <{address}>' if name else address


def _people(item, props: dict) -> tuple[str, dict[str, str]]:
    sender = next((p for p in (_person(props, *keys) for keys in calpeople._ORGANIZER_PROPS) if any(p)), ("", ""))
    found: dict[int, list[str]] = {1: [], 2: [], 3: []}
    try:
        table = getattr(item, "recipients", None)
        for i in range(table.number_of_record_sets if table else 0):
            row = _props(table.get_record_set(i))
            person = _mailbox(_person(row, 0x3001, 0x39FE, 0x3003))
            if person:
                found.setdefault(_int(row, 0x0C15) & 0xF, found[1]).append(person)
    except OSError:
        pass  # the names Outlook displays stand in below
    for kind, key in ((1, 0x0E04), (2, 0x0E03), (3, 0x0E02)):
        if not found[kind]:
            names = (_mailbox((" ".join(n.split()), "")) for n in _string(props, key).split(";"))
            found[kind] = [n for n in names if n]
    return _mailbox(sender), {"To": "; ".join(found[1]), "Cc": "; ".join(found[2]), "Bcc": ", ".join(found[3])}


def _part(headers: list[str], content: bytes) -> bytes:
    lines = [*headers, "Content-Transfer-Encoding: base64", "", ""]
    return "\r\n".join(lines).encode("utf-8") + base64.encodebytes(content).replace(b"\n", b"\r\n")


def _multipart(kind: str, parts: list[bytes]) -> bytes:
    # From the content, so two runs write the same bytes, and in none of the parts.
    boundary = "=_" + hashlib.sha256(b"\0".join([kind.encode(), *parts])).hexdigest()[:40]
    out = [f'Content-Type: multipart/{kind}; boundary="{boundary}"\r\n\r\n'.encode()]
    out += [f"--{boundary}\r\n".encode() + part + b"\r\n" for part in parts]
    return b"".join(out) + f"--{boundary}--\r\n".encode()


def _file_part(name: str, content: bytes, content_type: str = "", content_id: str = "") -> bytes:
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", content_type, re.ASCII) or re.match(r"(?i)multipart/|message/", content_type):
        content_type = "application/octet-stream"
    quoted = name.replace("\\", "_").replace('"', "'")
    headers = [f"Content-Type: {content_type}", f'Content-Disposition: attachment; filename="{quoted}"']
    if content_id and re.fullmatch(r"[^\s<>]+", content_id):
        headers.append(f"Content-ID: <{content_id}>")
    return _part(headers, content)


def _body(item, props: dict) -> tuple[list[bytes], list[bytes]]:
    """(the text and HTML bodies, the body as a file when it has neither)."""

    def read(name: str, key: int) -> bytes:
        try:
            if hasattr(type(item), name):
                value = getattr(item, name) or b""
            else:  # of a class libpff does not know: only its properties can be read
                entry = props.get(key)
                value = (entry.data or b"") if entry is not None else b""
                if value and entry.value_type in (0x1E, 0x1F):
                    value = entry.data_as_string
                if value and key == 0x1009:
                    value = compressed_rtf.decompress(value)
        except (OSError, ValueError):
            return b""
        return value.encode("utf-8", "replace") if isinstance(value, str) else value

    bodies = []
    plain = read("plain_text_body", 0x1000).replace(b"\0", b"")
    if plain.strip():
        bodies.append(_part(['Content-Type: text/plain; charset="utf-8"'], plain))
    html = read("html_body", 0x1013)
    if html.strip(b"\0 \r\n\t"):
        for charset in ("utf-8", f"cp{_int(props, 0x3FDE)}", "cp1252", "latin-1"):
            try:
                html = html.decode(charset).replace("\0", "").encode("utf-8")
                break
            except (LookupError, UnicodeError):
                continue
        bodies.append(_part(['Content-Type: text/html; charset="utf-8"'], html))
    if bodies:
        return bodies, []
    rtf = read("rtf_body", 0x1009).rstrip(b"\0")
    return [], [_file_part("Message body.rtf", rtf, "application/rtf")] if rtf else []


_LINK = "the archive holds a link to it, not the file"


def _attachment_name(props: dict) -> str:
    return _string(props, 0x3707) or _string(props, 0x3704) or _string(props, 0x3001)


def _stored_attachments(files: pstfiles.Attachments, handles: list) -> tuple[list[bytes], list[str]]:
    """The attachments of an item of a class libpff does not know."""
    from .parse import extension_for

    parts: list[bytes] = []
    problems: list[str] = []
    for i, handle in enumerate(handles, start=1):
        name = f"attachment {i}"
        try:
            props = files.read(handle)
            name = _attachment_name(props) or name
            method = _int(props, 0x3705)
            if method in (2, 3, 4, 7):
                raise OSError(_LINK)
            if method != 1 or 0x3701 not in props:
                raise ValueError
            content = props[0x3701].data
            content_type = _string(props, 0x370E)
            if not Path(name).suffix:  # Teams names a picture by its ID alone
                name += extension_for(content_type, content)
            parts.append(_file_part(name, content, content_type, _string(props, 0x3712).strip("<>")))
        except pstfiles.ERRORS as exc:
            problems.append(f"attachment “{name}”: {_LINK if str(exc) == _LINK else 'it could not be read'}")
    return parts, problems


def _attachments(item, named: dict, depth: int) -> tuple[list[bytes], list[str]]:
    parts: list[bytes] = []
    problems: list[str] = []
    try:
        count = getattr(item, "number_of_attachments", 0)  # not on an item of a class libpff does not know
    except OSError:
        count = 0
    for i in range(count):
        name = f"attachment {i + 1}"
        try:
            attachment = item.get_attachment(i)
            props = _props(attachment.get_record_set(0))
            name = _attachment_name(props) or name
            method = _int(props, 0x3705)
            if method == 5:
                if depth >= 10 or not attachment.number_of_sub_items:
                    raise OSError("the attached item could not be opened")
                inner, _, more = build(attachment.get_sub_item(0), named, depth + 1)
                parts.append(b"Content-Type: message/rfc822\r\n\r\n" + inner)
                problems += more
            elif method in (2, 3, 4, 7):
                raise OSError(_LINK)
            else:
                size = attachment.size
                content = b""
                while len(content) < size:
                    chunk = attachment.read_buffer(min(size - len(content), 1 << 24))
                    if not chunk:
                        raise OSError("the file is cut short")
                    content += chunk
                parts.append(_file_part(name, content, _string(props, 0x370E), _string(props, 0x3712).strip("<>")))
        except (OSError, ValueError, struct.error) as exc:
            # libpff's own messages are long and say nothing to a reader.
            why = str(exc) if not str(exc).startswith("pypff") else "it could not be read"
            problems.append(f"attachment “{name}”: {why}")
    return parts, problems


def build(item, named: dict, depth: int = 0, stored: tuple[list[bytes], list[str]] | None = None) -> tuple[bytes, dict, list[str]]:
    """(the item as an .eml, what the message list says about it, what is
    missing from it). ``about["empty"]`` when there is nothing to show.
    *stored*: its attachments, when libpff gives no access to them."""
    props = _props(item.get_record_set(0))
    message_class = _string(props, 0x001A)
    label = _label(message_class)
    # A subject may open with \x01 and the length of its "RE: " prefix.
    raw = props.get(0x0037)
    try:
        subject = (raw.data_as_string or "") if raw is not None and raw.data else ""
    except (OSError, UnicodeError):
        subject = ""
    subject = re.sub(r"^\x01.", "", subject, flags=re.DOTALL)
    subject = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", subject).split())
    sender, recipients = _people(item, props)
    when = next((t for t in (_time(props, key) for key in (0x0039, 0x0E06, 0x3007)) if t), None)
    details = _details(label, message_class, props, named)
    bodies, extra = _body(item, props)
    files, problems = stored or _attachments(item, named, depth)

    header = {"type": label, "details": details, "class": message_class}
    if "skypeteams" in message_class.lower():
        header["chat"] = _chat_id(props)
    lines = [f"{ITEM_HEADER}: {base64.b64encode(json.dumps(header).encode()).decode()}"] if depth == 0 else []
    lines += [f"From: {sender}"] if sender else []
    lines += [f"{name}: {value}" for name, value in recipients.items() if value]
    lines += [f"Date: {format_datetime(when)}"] if when else []
    lines += [f"Subject: {subject}"]
    for name, key in (("Message-ID", 0x1035), ("In-Reply-To", 0x1042), ("References", 0x1039)):
        value = _string(props, key)
        if value:
            lines.append(f"{name}: {value}")
    lines.append("MIME-Version: 1.0")
    parts = ([_multipart("alternative", bodies)] if bodies else []) + extra + files
    data = "\r\n".join([*lines, ""]).encode("utf-8", "replace") + _multipart("mixed", parts)
    about = {
        "type": label if label != OTHER_LABEL else f"{OTHER_LABEL} ({message_class or 'no type'})",
        "contact": label in CONTACT_LABELS,
        "subject": subject,
        "from": sender,
        "date": when.astimezone().isoformat() if when else "",
        "empty": not (subject or parts or [d for d in details if d[0] != "Item type"]),
    }
    return data, about, problems


# ---------------------------------------------------------------------------
# Finding the items (in a process of its own)
# ---------------------------------------------------------------------------


def _folders(archive, wanted: set[int]):
    """(folder, its path as readpst names it) for each of the *wanted* node IDs."""
    try:
        top = int.from_bytes(_props(archive.message_store.get_record_set(0))[_TOP_OF_FOLDERS].data[-4:], "little")
    except (AttributeError, KeyError, OSError, TypeError):
        top = 0
    todo = [(archive.get_root_folder(), ())]
    done = set()
    while todo:
        folder, path = todo.pop()
        if folder.identifier in done:
            continue
        done.add(folder.identifier)
        if folder.identifier in wanted:
            yield folder, path
        # Not sub_folders: that reads a table a damaged archive can lack.
        for i in range(folder.number_of_sub_items):
            try:
                sub = folder.get_sub_item(i)
                if sub.identifier & 0x1F != _FOLDER:
                    continue
                name = re.sub(r'[/\\:*?"<>|\x00-\x1f\x7f]', "_", sub.name or "").strip()[:80]
            except OSError:
                continue
            name = "_" if name.strip(".") == "" and name else name
            todo.append((sub, () if sub.identifier == top else (*path, name) if name else path))


def _items(archive, parents: dict[int, int], wanted: set[int]):
    left = set(wanted)
    for folder, path in _folders(archive, {parents[nid] for nid in wanted}):
        for i in range(folder.number_of_sub_items):
            try:
                item = folder.get_sub_item(i)
                if item.identifier in left:
                    left.discard(item.identifier)
                    yield item, path
            except OSError:
                continue
    for i in range(archive.number_of_orphan_items if left else 0):
        try:
            item = archive.get_orphan_item(i)
            if item.identifier in left:
                left.discard(item.identifier)
                yield item, ("(no folder)",)
        except OSError:
            continue


def _recover(pst_path: Path, tree: Path, written: set[int], attached: set[int], say) -> None:
    import pypff

    with open(pst_path, "rb") as fh:
        nodes = calpeople.message_nodes(fh)
    missing = set(nodes) - written
    attached = attached & set(nodes)
    say({"missing": sorted(missing)})
    if not missing and not attached:
        return
    roots = [d for d in tree.iterdir() if d.is_dir()]
    root = roots[0] if len(roots) == 1 else tree
    archive = pypff.file()
    archive.open(str(pst_path))
    source = open(pst_path, "rb")
    try:
        try:
            named = _named_props(archive)
        except (AttributeError, KeyError, OSError, TypeError, struct.error):
            named = {}
        files = None
        for item, path in _items(archive, {n: parent for n, (parent, _) in nodes.items()}, missing | attached):
            nid = item.identifier
            row = {"id": nid, "folder": "/".join(path), "shown": False}
            if nid not in missing:  # readpst wrote it, so it has a page
                row |= {"shown": True, "problem": True}
            attachments = nodes[nid][1]
            try:
                stored = None
                if attachments and not hasattr(item, "number_of_attachments"):
                    try:
                        files = files or pstfiles.Attachments(source)
                        stored = _stored_attachments(files, files.of(nid))
                    except pstfiles.ERRORS:
                        pass  # counted below
                data, about, problems = build(item, named, stored=stored)
                read = attachments if stored else max(getattr(item, "number_of_attachments", 0), 0)
                lost = attachments - read
                if lost > 0:
                    problems.append(f"{lost} attachment{'' if lost == 1 else 's'} of this item could not be read")
            except Exception as exc:  # noqa: BLE001 - one odd item must not cost the others
                say({**row, "type": OTHER_LABEL, "reason": f"it could not be read from the archive ({type(exc).__name__})"})
                continue
            row |= {k: about[k] for k in ("type", "subject", "from", "date", "contact")}
            if nid not in missing:
                say({**row, "contact": False, "reason": "something attached to this message could not be extracted"})
                continue
            if about["contact"]:
                say({**row, "reason": "contacts are not converted"})
            elif about["empty"]:
                say({**row, "reason": "it holds no text or files"})
            else:
                out = root.joinpath(*path)
                out.mkdir(parents=True, exist_ok=True)
                part = out / f"item-{nid:x}.part"
                part.write_bytes(data)
                part.replace(part.with_suffix(".eml"))
                say({**row, "shown": True})
                for problem in problems:
                    say({**row, "shown": True, "problem": True, "reason": problem})
    finally:
        source.close()
        archive.close()


def main(argv: list[str]) -> int:
    def say(value: dict) -> None:
        print(json.dumps(value), flush=True)

    asked = json.load(sys.stdin)
    try:
        _recover(Path(argv[0]), Path(argv[1]), set(asked["written"]), set(asked["attached"]), say)
    except (ImportError, OSError, ValueError, struct.error) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------------------
# The report (in the run's own process)
# ---------------------------------------------------------------------------


def report_path(tree: Path) -> Path:
    """Beside the extracted tree, not in it."""
    return tree.with_name(tree.name + "-items.json")


def load_report(tree: Path) -> dict:
    """{"checked": bool, "not_shown": [row, …], "files": {path: [node ID,
    Outlook class]}}, the last only when readpst's files are known. A row with "problem" is about
    an item that has its page but lacks something. A tree nothing was reported
    about (a test's, not a run's) counts as checked."""
    try:
        return json.loads(report_path(tree).read_text("utf-8"))
    except FileNotFoundError:
        return {"checked": True, "not_shown": []}


def recover(pst_path: Path, tree: Path, seen: ReadpstLog) -> dict:
    """Write what readpst left out under *tree*, and the report beside it.
    Never raises: what could not be recovered or checked is in the report."""
    classes = seen.files(tree)
    if seen.written and not classes:
        log.warning("readpst's log does not match its files, so meeting invitations cannot be told from email")
    files = sum(1 for p in tree.rglob("*") if p.suffix in (".eml", ".ics", ".vcf") and p.is_file())
    lines: list[dict] = []
    # The log and the files must agree, or an item could be missed or shown twice.
    checked = bool(seen.seen) and len(seen.written) == files
    if not checked:
        log.warning("readpst's log accounts for %d items and it wrote %d files", len(seen.written), files)
    if seen.seen and (seen.written or not files):
        asked = json.dumps({"written": sorted(seen.written), "attached": sorted(seen.attached)})
        # -P: never import from the current directory.
        cmd = [sys.executable, "-P", "-m", "pst2pdf.recover", str(pst_path), str(tree)]
        try:
            result = subprocess.run(cmd, input=asked, capture_output=True, text=True, timeout=TIMEOUT)
            out, code = result.stdout, result.returncode
            for line in result.stderr.strip().splitlines()[-5:]:
                log.warning("skipped items: %s", line)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("skipped items could not all be read: %s", type(exc).__name__)
            out, code = getattr(exc, "stdout", None) or "", 1
            out = out.decode("utf-8", "replace") if isinstance(out, bytes) else out
        for line in out.splitlines():
            try:
                lines.append(json.loads(line))
            except ValueError:
                continue  # cut off by a crash
        if code != 0:
            log.warning("skipped items could not all be read (exit %s)", code)
    for part in tree.rglob("item-*.part"):
        part.unlink()

    listed = lines[0]["missing"] if lines and "missing" in lines[0] else None
    rows = [r for r in lines if "id" in r]
    reached = {r["id"] for r in rows if r["shown"] or r["id"] not in seen.written}
    not_shown = [r for r in rows if not r["shown"] or r.get("problem")]
    for nid in listed or ():
        if nid not in reached:
            not_shown.append({"id": nid, "folder": "", "shown": False, "type": OTHER_LABEL,
                              "reason": f"it could not be read from the archive (item {nid:#x})"})
    result = {"checked": checked and listed is not None, "not_shown": not_shown}
    if classes:
        result["files"] = classes
    report_path(tree).write_text(json.dumps(result), "utf-8")
    shown = sum(1 for r in rows if r["shown"] and not r.get("problem"))
    if shown or not_shown:
        log.info("items readpst skipped: %d recovered, %d to list", shown, len(not_shown))
    return result


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
