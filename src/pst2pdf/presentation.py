"""Slide decks: what LibreOffice leaves out of the pages without a word.

A deck prints as its visible slides. Speaker notes, comments and hidden slides
leave no trace. The converter has LibreOffice print the hidden slides too, and
the text this module reads from the .pptx goes on a page added at the end.
LibreOffice first rewrites .ppt and .odp files as .pptx, for reading only.
"""

from __future__ import annotations

import io
import json
import posixpath
import zipfile
from dataclasses import dataclass, field
from xml.sax import ContentHandler

from .spreadsheet import MAX_PART_BYTES, _attr, _local, _parse, _ranges, _Relations, _rels_path

NATIVE_EXTS = frozenset({"pptx", "pptm", "ppsx"})
EXTS = NATIVE_EXTS | {"ppt", "pps", "odp"}

#: LibreOffice's PDF export, hidden slides included.
PDF_FILTER = "pdf:impress_pdf_Export:" + json.dumps({"ExportHiddenSlides": {"type": "boolean", "value": "true"}})


@dataclass
class Slide:
    number: int
    hidden: bool = False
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

        slides = []
        for number, rid in enumerate(parse(deck, _Slides()).ids, start=1):
            part = links[rid][1]
            slide = Slide(number, parse(part, _Shown()).hidden)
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
    _ADDED + "This presentation could not be checked for speaker notes, comments and hidden slides. If it matters, open the "
    "original file.\n"
)


def supplement(slides: list[Slide], pages: int) -> str:
    """The text of the page added behind the slides, or "" for none."""
    if pages != len(slides):
        note = f"The file has {len(slides):,} slides, but {pages:,} pages were made from it. Open the original file to compare."
    else:
        note = ""
    parts = [note] if note else []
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
