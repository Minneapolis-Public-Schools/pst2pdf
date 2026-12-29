"""Word documents: what LibreOffice leaves out of the pages, or changes.

Comments and hidden text leave no trace on the page. A date field prints the
day of the conversion, so a letter seems to be written that day, and a file
name field prints the name of the working copy. Tracked changes do print, but
not who made them.

:func:`prepare` reads a .docx. It puts the saved result in the place of such a
field, which is what the document last showed, and collects the rest for a page
added at the end (:func:`supplement`). LibreOffice first rewrites the older
formats as .docx, for reading only: their pages are made from the original,
where a date is still worked out again, and the added page warns of it.
"""

from __future__ import annotations

import io
import posixpath
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from xml.sax import ContentHandler

from .spreadsheet import MAX_PART_BYTES, _local, _parse, _Relations, _rels_path, _Rewriter

NATIVE_EXTS = frozenset({"docx", "docm", "dotx", "dotm"})
EXTS = NATIVE_EXTS | {"doc", "dot", "odt", "rtf", "wpd"}

#: Fields LibreOffice works out again from the clock, the file or the user.
#: Not PAGE and NUMPAGES, which have to follow the pages as they are made.
FROZEN = frozenset({
    "DATE", "TIME", "FILENAME", "SAVEDATE", "PRINTDATE", "CREATEDATE", "EDITTIME", "AUTHOR", "LASTSAVEDBY",
    "USERNAME", "USERINITIALS", "USERADDRESS", "DOCPROPERTY", "TITLE", "SUBJECT", "KEYWORDS", "COMMENTS", "INFO", "FILESIZE",
    "REVNUM", "TEMPLATE",
})  # fmt: skip
#: Those whose new result would mislead a reader.
_MISLEADING = frozenset({"DATE", "TIME", "FILENAME", "SAVEDATE", "PRINTDATE"})
#: The parts that hold text, by relationship.
_TEXT_PARTS = frozenset({"header", "footer", "footnotes", "endnotes"})
_ANCHOR_MAX = 200


@dataclass
class Change:
    kind: str  # "ins" | "del" | "moveTo"
    author: str
    date: str
    text: str = ""


@dataclass
class Comment:
    author: str
    date: str
    text: str
    anchor: str = ""


@dataclass
class Document:
    content: bytes = b""  # the .docx with its saved dates, b"" when nothing had to change
    comments: list[Comment] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)
    white: list[str] = field(default_factory=list)
    changes: list[Change] = field(default_factory=list)
    dated: bool = False  # it has a date or file name whose saved result is in ``content``
    recalculated: bool = False  # a date or file name is on the page as LibreOffice worked it out


def _on(attrs) -> bool:
    return _value(attrs, "val", "1").lower() not in ("0", "false", "off", "none")


def _value(attrs, name: str, default: str = "") -> str:
    """An attribute by its local name: every one of Word's has a prefix."""
    return next((v for k, v in attrs.items() if _local(k) == name), default)


def _shaded(attrs) -> bool:
    fill = _value(attrs, "fill", "auto").lower()
    return fill not in ("auto", "ffffff", "") or _value(attrs, "val", "clear").lower() not in ("clear", "nil")


@dataclass
class _Look:
    vanish: bool | None = None
    white: bool | None = None
    shaded: bool | None = None
    style: str = ""

    def read(self, local: str, attrs) -> None:
        if local == "vanish":
            self.vanish = _on(attrs)
        elif local == "color":
            self.white = _value(attrs, "val").lower() == "ffffff"
        elif local == "shd":
            self.shaded = _shaded(attrs)
        elif local == "highlight":
            self.shaded = _value(attrs, "val").lower() not in ("none", "white")


class _Styles(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.styles: dict[str, _Look] = {}
        self._look: _Look | None = None

    def startElement(self, name, attrs):  # noqa: N802 - SAX
        local = _local(name)
        if local == "style":
            self._look = self.styles.setdefault(_value(attrs, "styleId"), _Look())
        elif local == "docDefaults":
            self._look = self.styles.setdefault("", _Look())
        elif self._look is not None:
            if local == "basedOn":
                self._look.style = _value(attrs, "val")
            else:
                self._look.read(local, attrs)

    def endElement(self, name):  # noqa: N802
        if _local(name) in ("style", "docDefaults"):
            self._look = None

    def find(self, style: str, what: str) -> bool | None:
        for _ in range(20):
            look = self.styles.get(style)
            if look is None:
                break
            if getattr(look, what) is not None:
                return getattr(look, what)
            if not style:
                return None
            style = look.style
        return getattr(self.styles.get("", _Look()), what)


class _Scan(ContentHandler):
    def __init__(self, styles: _Styles, document: Document, anchors: dict[str, str]) -> None:
        super().__init__()
        self.styles = styles
        self.document = document
        self.anchors = anchors  # comment id -> the words it is about
        self.freeze: set[int] = set()  # fields, numbered as they begin
        self._path: list[str] = []
        self._runs: list[_Look] = []
        self._paragraphs: list[_Look] = []
        self._cells: list[bool] = []
        self._fallback = 0
        self._text: list[str] | None = None
        self._changes: list[Change] = []
        self._ranges: set[str] = set()
        self._fields: list[dict] = []
        self._count = 0
        self._last: str | None = None  # the list the text before this went to

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        parent = self._path[-1] if self._path else ""
        above = self._path[-2] if len(self._path) > 1 else ""
        self._path.append(local)
        if local == "Fallback":
            self._fallback += 1
        elif local == "p":
            self._paragraphs.append(_Look())
            self._last = None
        elif local == "tc":
            self._cells.append(False)
        elif local == "r":
            self._runs.append(_Look())
        elif parent == "tcPr" and local == "shd" and self._cells:
            self._cells[-1] = _shaded(attrs)
        elif parent == "pPr" and self._paragraphs:
            if local == "pStyle":
                self._paragraphs[-1].style = _value(attrs, "val")
            elif local == "shd":
                self._paragraphs[-1].shaded = _shaded(attrs)
        elif parent == "rPr" and above == "r" and self._runs:
            if local == "rStyle":
                self._runs[-1].style = _value(attrs, "val")
            else:
                self._runs[-1].read(local, attrs)
        elif local in ("t", "delText", "instrText", "delInstrText"):
            self._text = []
        elif local in ("tab", "br", "cr", "noBreakHyphen") and parent == "r":
            self._add("-" if local == "noBreakHyphen" else " ")
        elif local in ("ins", "del", "moveTo", "moveFrom") and parent != "rPr" and parent != "trPr":
            self._changes.append(Change(local, _value(attrs, "author"), _value(attrs, "date")))
        elif local == "commentRangeStart":
            self._ranges.add(_value(attrs, "id"))
        elif local == "commentRangeEnd":
            self._ranges.discard(_value(attrs, "id"))
        elif local == "fldChar":
            self._field(_value(attrs, "fldCharType"))
        elif local == "fldSimple":
            self._field("begin")
            self._fields[-1]["code"] = _value(attrs, "instr")
            self._field("separate")

    def _field(self, kind: str) -> None:
        if kind == "begin":
            self._fields.append({"at": self._count, "code": "", "result": None})
            self._count += 1
        elif kind == "separate" and self._fields:
            self._fields[-1]["result"] = ""
        elif kind == "end" and self._fields:
            done = self._fields.pop()
            word = (done["code"].split() or [""])[0].upper()
            if word in FROZEN and (done["result"] or "").strip():
                self.freeze.add(done["at"])
                self.document.dated |= word in _MISLEADING
            elif word in _MISLEADING:
                self.document.recalculated = True
            if self._fields and self._fields[-1]["result"] is not None:
                self._fields[-1]["result"] += done["result"] or ""

    def characters(self, content):
        if self._text is not None:
            self._text.append(content)

    def endElement(self, name):  # noqa: N802
        local = self._path.pop()
        if local == "Fallback":
            self._fallback -= 1
        elif local == "p" and self._paragraphs:
            self._paragraphs.pop()
            self._last = None
        elif local == "tc" and self._cells:
            self._cells.pop()
        elif local == "r" and self._runs:
            self._runs.pop()
        elif local in ("t", "delText") and self._text is not None:
            text, self._text = "".join(self._text), None
            if self._fields and self._fields[-1]["result"] is not None:
                self._fields[-1]["result"] += text
            self._add(text)
        elif local in ("instrText", "delInstrText") and self._text is not None:
            if self._fields and self._fields[-1]["result"] is None:
                self._fields[-1]["code"] += "".join(self._text)
            self._text = None
        elif local == "fldSimple":
            self._field("end")
        elif local in ("ins", "del", "moveTo", "moveFrom") and self._path[-1:] not in (["rPr"], ["trPr"]) and self._changes:
            self._end_change(self._changes.pop())

    def _end_change(self, change: Change) -> None:
        if not change.text.strip() or change.kind == "moveFrom":  # the text it moved from is listed where it went
            return
        found = self.document.changes
        if found and (found[-1].kind, found[-1].author, found[-1].date[:16]) == (change.kind, change.author, change.date[:16]) and self._last == "change":
            found[-1].text += change.text
        else:
            found.append(change)
        self._last = "change"

    def _add(self, text: str) -> None:
        if self._fallback or not text or not self._runs:
            return
        if self._changes:
            self._changes[-1].text += text
        for key in self._ranges:
            if len(self.anchors.get(key, "")) < _ANCHOR_MAX:
                self.anchors[key] = self.anchors.get(key, "") + text
        kind = "hidden" if self._look("vanish") else "white" if self._look("white") and not self._backed() else ""
        if kind and (text.strip() or self._last == kind):
            found = getattr(self.document, kind)
            if self._last == kind:
                found[-1] += text
            else:
                found.append(text)
            self._last = kind
        elif not self._changes or self._last != "change":
            self._last = None

    def _look(self, what: str) -> bool:
        run = self._runs[-1]
        paragraph = self._paragraphs[-1].style if self._paragraphs else ""
        for value in (getattr(run, what), self.styles.find(run.style, what) if run.style else None, self.styles.find(paragraph, what)):
            if value is not None:
                return value
        return False

    def _backed(self) -> bool:
        return self._look("shaded") or bool(self._paragraphs and self._paragraphs[-1].shaded) or bool(self._cells and self._cells[-1])


class _CommentText(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, Comment]] = []
        self._text = False

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if local == "comment":
            self.found.append((_value(attrs, "id"), Comment(_value(attrs, "author"), _value(attrs, "date"), "")))
        elif local in ("t", "delText"):
            self._text = bool(self.found)
        elif local in ("tab", "br") and self.found:
            self.found[-1][1].text += " "

    def characters(self, content):
        if self._text:
            self.found[-1][1].text += content

    def endElement(self, name):  # noqa: N802
        if _local(name) in ("t", "delText"):
            self._text = False
        elif _local(name) == "p" and self.found:
            self.found[-1][1].text += "\n"


class _Freezer(_Rewriter):
    """Takes the frozen fields' own marks out and leaves their results."""

    def __init__(self, freeze: set[int]) -> None:
        super().__init__()
        self._freeze = freeze
        self._count = 0
        self._open: list[bool] = []
        self._unwrapped: list[int] = []

    def begin(self, local, attrs):
        if local == "fldChar":
            kind = _value(attrs, "fldCharType")
            if kind == "begin":
                self._open.append(self._count in self._freeze)
                self._count += 1
                return None if self._open[-1] else attrs
            frozen = bool(self._open) and self._open[-1]
            if kind == "end" and self._open:
                self._open.pop()
            return None if frozen else attrs
        if local in ("instrText", "delInstrText") and self._open and self._open[-1]:
            return None
        return attrs

    def startElement(self, name, attrs):  # noqa: N802
        if _local(name) == "fldSimple" and not self._skipping:
            frozen = self._count in self._freeze
            self._count += 1
            if frozen:
                self.depth += 1
                self._unwrapped.append(self.depth)
                return
        super().startElement(name, attrs)

    def endElement(self, name):  # noqa: N802
        if self._unwrapped and self._unwrapped[-1] == self.depth and not self._skipping:
            self._unwrapped.pop()
            self.depth -= 1
            return
        super().endElement(name)


class _Settings(_Rewriter):
    """A document can ask for its tracked changes not to be shown."""

    def begin(self, local, attrs):
        return None if local == "revisionView" else attrs


def prepare(content: bytes) -> Document | None:
    """None when the file is not one this can read, and the caller must say so
    on the page."""
    try:
        return _prepare(content)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed in any of a hundred ways
        return None


def _prepare(content: bytes) -> Document:
    with zipfile.ZipFile(io.BytesIO(content)) as source:
        infos = source.infolist()
        names = {i.filename for i in infos}

        def read(part: str) -> bytes:
            if source.getinfo(part).file_size > MAX_PART_BYTES:
                raise ValueError("part too large")
            return source.read(part)

        def relations(part: str) -> list[tuple[str, str]]:
            path = _rels_path(part)
            if path not in names:
                return []
            base = "/" + posixpath.dirname(part)
            found = _parse(read(path), _Relations()).targets.values()
            return [(kind, posixpath.normpath(posixpath.join(base, target)).lstrip("/")) for kind, target in found]

        main = next(target for kind, target in relations("") if kind == "officeDocument")
        links = [(kind, part) for kind, part in relations(main) if part in names]
        styles = _Styles()
        for kind, part in links:
            if kind == "styles":
                _parse(read(part), styles)

        document, anchors, changed = Document(), {}, {}
        for part in dict.fromkeys([main, *(p for k, p in links if k in _TEXT_PARTS)]):
            xml = read(part)
            scan = _parse(xml, _Scan(styles, document, anchors))
            if scan.freeze:
                changed[part] = _Freezer(scan.freeze).run(xml)
        for kind, part in links:
            if kind == "comments":
                for key, comment in _parse(read(part), _CommentText()).found:
                    comment.anchor = anchors.get(key, "")
                    document.comments.append(comment)
            elif kind == "settings":
                xml = read(part)
                if b"revisionView" in xml:
                    changed[part] = _Settings().run(xml)
        if changed:
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
                for info in infos:
                    target.writestr(info.filename, changed.get(info.filename) or source.read(info.filename))
            document.content = out.getvalue()
        return document


_ADDED = "Added during conversion to PDF. This page is not part of the document.\n\n"

UNCHECKED = (
    _ADDED + "This document could not be checked for comments, hidden text and tracked changes, and a date or file name on its "
    "pages may be from the conversion. If it matters, open the original file.\n"
)
_RECALCULATED = (
    "This document has an automatic date, time or file name. What the pages before this one show may come from the "
    "conversion. Open the original file to see what it held."
)
_CHANGED = {"ins": "Added", "del": "Deleted", "moveTo": "Moved"}


def _who(author: str, date: str) -> str:
    """Word saves the local time of whoever made the change."""
    try:
        when = datetime.fromisoformat(date.rstrip("Z"))
    except ValueError:
        when = None
    parts = [f"by {author}"] if author else []
    if when:
        parts.append(f"on {when:%B} {when.day}, {when.year}, {when:%H:%M}")
    return " " + " ".join(parts) if parts else ""


def _line(text: str) -> str:
    return " ".join(text.split())


def supplement(document: Document) -> str:
    """The text of the page added behind the document, or "" for none."""
    parts = [_RECALCULATED] if document.recalculated else []
    for comment in document.comments:
        anchor = _line(comment.anchor)
        about = f", about “{anchor[:_ANCHOR_MAX]}{'…' if len(anchor) >= _ANCHOR_MAX else ''}”" if anchor else ""
        parts.append(f"Comment{_who(comment.author, comment.date)}{about}:\n{comment.text.strip() or '(no text)'}")
    parts += [f"Hidden in the original file, and not on the pages before this one:\n{_line(t)}" for t in document.hidden if t.strip()]
    parts += [f"White text, which may not show on the pages before this one:\n{_line(t)}" for t in document.white if t.strip()]
    parts += [f"{_CHANGED[c.kind]}{_who(c.author, c.date)}:\n{_line(c.text)}" for c in document.changes]
    return _ADDED + "\n\n".join(parts) + "\n" if parts else ""
