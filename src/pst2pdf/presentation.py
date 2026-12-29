"""Slide decks: what LibreOffice leaves out of the pages without a word.

A deck prints as its visible slides. Speaker notes, comments and hidden slides
leave no trace. The converter has LibreOffice print the hidden slides too, and
the text this module reads from the .pptx goes on a page added at the end.
LibreOffice first rewrites .ppt and .odp files as .pptx, for reading only.

LibreOffice also works automatic dates out again, so a slide seems to be from
the day of the conversion. ``freeze`` puts the text saved in a .pptx in their
place first. The dates of the other formats stay, and the added page says so.
"""

from __future__ import annotations

import io
import json
import posixpath
import re
import struct
import zipfile
from dataclasses import dataclass, field
from xml.sax import ContentHandler

from .spreadsheet import MAX_PART_BYTES, _attr, _local, _parse, _ranges, _Relations, _rels_path, _Rewriter

NATIVE_EXTS = frozenset({"pptx", "pptm", "ppsx"})
EXTS = NATIVE_EXTS | {"ppt", "pps", "odp"}

#: LibreOffice's PDF export, hidden slides included.
PDF_FILTER = "pdf:impress_pdf_Export:" + json.dumps({"ExportHiddenSlides": {"type": "boolean", "value": "true"}})


@dataclass
class Slide:
    number: int
    hidden: bool = False
    dated: bool = False  # shows a date LibreOffice works out itself
    notes: str = ""
    notes_pictures: bool = False
    comments: list[tuple[str, str]] = field(default_factory=list)  # author, text


class _Slides(ContentHandler):
    """The slides' relationship ids, in order, from presentation.xml."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def startElement(self, name, attrs):  # noqa: N802 - SAX
        if _local(name) == "sldId":
            self.ids.append(next((v for k, v in attrs.items() if ":" in k and _local(k) == "id"), ""))


class _Shown(ContentHandler):
    hidden = False
    _root = True

    def startElement(self, name, attrs):  # noqa: N802
        if self._root:
            self._root = False
            self.hidden = _attr(attrs, "show", "1").lower() in ("0", "false")


def _is_date(local: str, attrs) -> bool:
    return local == "fld" and _attr(attrs, "type").lower().startswith("datetime")


class _Dates(ContentHandler):
    """The automatic dates of a slide, layout or master, in order: whether
    each has saved text, and whether it is in a date placeholder. A layout's
    or master's placeholder does not print, only the slide's own."""

    def __init__(self) -> None:
        super().__init__()
        self.saved: list[bool] = []
        self.placeholder: list[bool] = []
        self._in_placeholder = self._date = self._text = False

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if local == "sp":
            self._in_placeholder = False
        elif local == "ph":
            self._in_placeholder = _attr(attrs, "type") == "dt"
        elif _is_date(local, attrs):
            self._date = True
            self.saved.append(False)
            self.placeholder.append(self._in_placeholder)
        elif local == "t":
            self._text = self._date

    def characters(self, content):
        if self._text and content.strip():
            self.saved[-1] = True

    def endElement(self, name):  # noqa: N802
        local = _local(name)
        if local == "fld":
            self._date = False
        elif local == "t":
            self._text = False


class _Freezer(_Rewriter):
    """Makes an ordinary run of every automatic date that has saved text."""

    def __init__(self, saved: list[bool]) -> None:
        super().__init__()
        self._saved = iter(saved)
        self._run = ""  # the name of the run being written in a date's place

    def begin(self, local, attrs):
        return None if self._run and local == "pPr" else attrs  # a run has none

    def startElement(self, name, attrs):  # noqa: N802
        if _is_date(_local(name), attrs) and next(self._saved):
            self._run = name[: -len("fld")] + "r"
            name, attrs = self._run, {}
        super().startElement(name, attrs)

    def endElement(self, name):  # noqa: N802
        if self._run and _local(name) == "fld":
            name, self._run = self._run, ""
        super().endElement(name)


_DATED_PARTS_RE = re.compile(r"ppt/(?:slides|slideLayouts|slideMasters|diagrams)/[^/]+\.xml")


def freeze(content: bytes) -> bytes:
    """A .pptx with the automatic dates of its slides replaced by the text
    saved for them. One that has none, or cannot be read, comes back as it was:
    :func:`read` then finds the dates that are left."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as source:
            changed = {}
            for info in source.infolist():
                if _DATED_PARTS_RE.fullmatch(info.filename) and info.file_size <= MAX_PART_BYTES:
                    xml = source.read(info)
                    saved = _parse(xml, _Dates()).saved
                    if any(saved):
                        changed[info.filename] = _Freezer(saved).run(xml)
            if not changed:
                return content
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
                for info in source.infolist():
                    data = changed.get(info.filename)
                    target.writestr(info.filename, source.read(info) if data is None else data, compress_type=info.compress_type)
            return out.getvalue()
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed in any of a hundred ways
        return content


_PPT_NOTES, _PPT_HANDOUT, _PPT_HF, _PPT_HF_ATOM, _PPT_DATE = 0x03F0, 0x0FC9, 0x0FD9, 0x0FDA, 0x0FF7


def ppt_has_dates(content: bytes) -> bool:
    """Whether a .ppt may show automatic dates: one in a text, or a footer set
    to today's date. LibreOffice's copy of the file need not say so, so the
    file's own records are read. True when they cannot be."""
    import olefile

    try:
        with olefile.OleFileIO(io.BytesIO(content)) as ole:
            data = ole.openstream("PowerPoint Document").read()
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed, or a format older than this
        return True
    at = 0
    while at + 8 <= len(data):
        version, kind, size = struct.unpack_from("<HHI", data, at)
        if at + 8 + size > len(data):
            return True
        if kind == _PPT_DATE:
            return True
        if kind == _PPT_HF_ATOM and size >= 4 and data[at + 10] & 3 == 3:  # a date, and today's
            return True
        # Notes and handouts have settings of their own and do not print.
        skip = kind in (_PPT_NOTES, _PPT_HANDOUT) or (kind == _PPT_HF and version >> 4 == 4)
        at += 8 if version & 15 == 15 and not skip else 8 + size
    return False


class _Authors(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.names: dict[str, str] = {}

    def startElement(self, name, attrs):  # noqa: N802
        if _local(name) in ("cmAuthor", "author"):
            self.names[_attr(attrs, "id")] = _attr(attrs, "name")


class _Text(ContentHandler):
    """The paragraphs of a notes page, without its slide number, date, header
    and footer."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._shape: list[str] = []
        self._keep = True
        self._text = False
        self._fallback = 0  # a second copy of a shape, for older programs

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if local == "Fallback":
            self._fallback += 1
        elif local == "sp":
            self._flush()
        elif local == "ph":
            self._keep = _attr(attrs, "type") not in ("sldNum", "dt", "hdr", "ftr", "sldImg")
        elif local == "t":
            self._text = not self._fallback
        elif local == "br":
            self._shape.append("\n")
        elif local == "tab":
            self._shape.append(" ")

    def characters(self, content):
        if self._text:
            self._shape.append(content)

    def endElement(self, name):  # noqa: N802
        local = _local(name)
        if local == "Fallback":
            self._fallback -= 1
        elif local == "t":
            self._text = False
        elif local == "p":
            self._shape.append("\n")
        elif local == "sp":
            self._flush()

    def endDocument(self):  # noqa: N802
        self._flush()

    def _flush(self) -> None:
        text = "".join(self._shape).strip()
        if text and self._keep:
            self.parts.append(text)
        self._shape, self._keep = [], True


class _Comments(ContentHandler):
    """Both kinds of comment part. In the newer one replies sit inside the
    comment, before its own text."""

    def __init__(self) -> None:
        super().__init__()
        self.comments: list[tuple[str, list[str]]] = []
        self._open: list[list[str]] = []
        self._text = False

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if local in ("cm", "reply"):
            text: list[str] = []
            self.comments.append((_attr(attrs, "authorId"), text))
            self._open.append(text)
        elif local in ("text", "t") and self._open:
            self._text = True

    def characters(self, content):
        if self._text:
            self._open[-1].append(content)

    def endElement(self, name):  # noqa: N802
        local = _local(name)
        if local in ("cm", "reply") and self._open:
            self._open.pop()
        elif local in ("text", "t"):
            self._text = False
        elif local in ("p", "br") and self._open:
            self._open[-1].append("\n")


def read(content: bytes) -> list[Slide] | None:
    """Every slide of a .pptx, or None when the file cannot be read, and the
    caller must say so on the page."""
    try:
        return _read(content)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed in any of a hundred ways
        return None


def _read(content: bytes) -> list[Slide] | None:
    with zipfile.ZipFile(io.BytesIO(content)) as source:
        names = set(source.namelist())

        def parse(part: str, handler):
            if source.getinfo(part).file_size > MAX_PART_BYTES:
                raise ValueError("part too large")
            return _parse(source.read(part), handler)

        def relations(part: str) -> dict[str, tuple[str, str]]:
            path = _rels_path(part)
            if path not in names:
                return {}
            base = "/" + posixpath.dirname(part)
            return {
                key: (kind, posixpath.normpath(posixpath.join(base, target)).lstrip("/"))
                for key, (kind, target) in parse(path, _Relations()).targets.items()
            }

        deck = next(target for kind, target in relations("").values() if kind == "officeDocument")
        links = relations(deck)
        authors: dict[str, str] = {}
        for kind, part in links.values():
            if kind in ("commentAuthors", "authors") and part in names:
                authors |= parse(part, _Authors()).names

        def linked(part: str, wanted: str) -> str:
            return next((target for kind, target in relations(part).values() if kind == wanted and target in names), "")

        behind: dict[str, bool] = {}  # layout -> whether it or its master shows a date

        def dated_behind(layout: str) -> bool:
            if layout not in behind:
                parts = [p for p in (layout, linked(layout, "slideMaster")) if p]
                behind[layout] = any(not all(parse(p, _Dates()).placeholder) for p in parts)
            return behind[layout]

        slides = []
        for number, rid in enumerate(parse(deck, _Slides()).ids, start=1):
            part = links[rid][1]
            slide = Slide(number, parse(part, _Shown()).hidden)
            layout = linked(part, "slideLayout")
            slide.dated = bool(parse(part, _Dates()).saved) or bool(layout and dated_behind(layout))
            for kind, target in relations(part).values():
                if kind == "notesSlide":
                    slide.notes = "\n".join(parse(target, _Text()).parts)
                    slide.notes_pictures = any(k == "image" for k, _ in relations(target).values())
                elif kind == "comments":
                    for author, text in parse(target, _Comments()).comments:
                        if "".join(text).strip():
                            slide.comments.append((authors.get(author, ""), "".join(text).strip()))
            slides.append(slide)
        return slides or None


_ADDED = "Added during conversion to PDF. This page is not part of the presentation.\n\n"

UNCHECKED = (
    _ADDED + "This presentation could not be checked for speaker notes, comments and hidden slides, and a date on its "
    "pages may be from the conversion. If it matters, open the original file.\n"
)


def supplement(slides: list[Slide], pages: int, dates: bool = False) -> str:
    """The text of the page added behind the slides, or "" for none. *dates*:
    the deck may show automatic dates, and which slides do is not known."""
    if pages != len(slides):
        note = f"The file has {len(slides):,} slides, but {pages:,} pages were made from it. Open the original file to compare."
    else:
        note = ""
    parts = [note] if note else []
    dated = [s.number for s in slides if s.dated]
    if dates:
        parts.append(
            "This presentation has automatic dates or times, or its footers are set to show them. A date on the pages before this one may "
            "come from the conversion, not from the file. Open the original file to see what it held."
        )
    elif dated:
        many = len(dated) > 1
        parts.append(
            f"Slide{'s' if many else ''} {_ranges(dated)} {'have' if many else 'has'} an automatic date or time. What the page shows for it "
            "comes from the conversion, not from the file. Open the original file to see what it held."
        )
    hidden = [s.number for s in slides if s.hidden]
    if hidden:
        many = len(hidden) > 1
        parts.append(f"Hidden in the original file, and shown on the pages before this one: slide{'s' if many else ''} {_ranges(hidden)}")
    for slide in slides:
        if slide.notes:
            parts.append(f"Slide {slide.number}, speaker notes:\n{slide.notes}")
        if slide.notes_pictures:
            parts.append(f"Slide {slide.number}: the speaker notes also hold a picture, which is not shown here.")
        parts += [f"Slide {slide.number}, comment{' by ' + author if author else ''}:\n{text}" for author, text in slide.comments]
    return _ADDED + "\n\n".join(parts) + "\n" if parts else ""
