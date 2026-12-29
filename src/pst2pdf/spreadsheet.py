"""Workbooks: make the printed pages show everything the cells hold.

LibreOffice prints a workbook as its author last left it. Hidden sheets, rows
and columns, and anything outside the print area, are left out. Text longer
than its cell is cut off at the next one, and a number wider than its column
prints as ###. None of it leaves a trace on the page, so a reviewer cannot
know that there was more.

:func:`prepare` edits the workbook before LibreOffice prints it. It works on
the XML inside the ``.xlsx`` as a stream and changes only what it must, so
text boxes, charts and pictures stay. A formula gives way to the result saved
with it, which is what the sender saw: LibreOffice would work TODAY() out again
and turn a function it does not know into #NAME?.

Hidden content is marked in the header of its pages. :func:`unseen` then
compares the finished pages with the text of every cell, and whatever still
does not show is listed on a page added at the end (:func:`supplement`).
"""

from __future__ import annotations

import io
import posixpath
import re
import unicodedata
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax import ContentHandler, make_parser
from xml.sax.handler import feature_external_ges, feature_external_pes, feature_namespaces
from xml.sax.saxutils import XMLGenerator

#: Formats prepared here. LibreOffice first rewrites the others as .xlsx.
NATIVE_EXTS = frozenset({"xlsx", "xlsm", "xltx"})
EXTS = NATIVE_EXTS | {"xls", "xlt", "xlsb", "ods"}

#: A sheet wider than this many used columns is printed landscape.
LANDSCAPE_COLUMNS = 8
#: A part that unpacks to more than this is not read.
MAX_PART_BYTES = 400 * 1024 * 1024
#: Widths are in Excel's unit, the width of a digit.
MAX_TEXT_WIDTH = 50.0
MAX_NUMBER_WIDTH = 45.0
#: A column with text to wrap is widened to its longest word, to a third of
#: the text and to an eighth of it, each up to the width given.
WRAP_WORD_WIDTH = 30.0
WRAP_THIRD_WIDTH = 25.0
#: A sheet wider than this is landscape too.
PORTRAIT_WIDTH = 100.0
#: Columns are widened to spare their text the wrapping while the sheet stays
#: within this, which a landscape page holds at a readable size.
SPARE_WIDTH = 140.0
#: Row heights in points. Excel's own limit is 409.
MAX_ROW_HEIGHT = 409.0
#: Characters that fit on one line across a portrait page.
HEADER_NOTE_MAX = 80

_LETTER = "1"  # ECMA-376 paperSize code


@dataclass
class Cell:
    sheet: str
    ref: str
    text: str
    invisible: bool = False  # white on white: on the page, and nobody can see it


@dataclass
class Prepared:
    content: bytes  # the rewritten .xlsx
    cells: list[Cell] = field(default_factory=list)  # every text a page must show
    recalculated: bool = False  # a date or the like is on the page as LibreOffice worked it out
    notes: list[str] = field(default_factory=list)  # hidden rows and columns too many to name in a header


# --------------------------------------------------------------------------
# XML as a stream. Namespaces are left unresolved, so every prefix is written
# back as it was: other attributes and elements refer to them by name.
# --------------------------------------------------------------------------


def _local(name: str) -> str:
    return name.rsplit(":", 1)[-1]


def _attr(attrs, name: str, default: str = "") -> str:
    return attrs[name] if name in attrs else default


def _on(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "on")


def _parse(data: bytes, handler: ContentHandler) -> ContentHandler:
    parser = make_parser()
    parser.setFeature(feature_namespaces, False)
    parser.setFeature(feature_external_ges, False)
    parser.setFeature(feature_external_pes, False)
    parser.setContentHandler(handler)
    parser.parse(io.BytesIO(data))
    return handler


class _Rewriter(XMLGenerator):
    """Copies the document. ``skip`` drops the element being started."""

    def __init__(self) -> None:
        self.out = io.BytesIO()
        super().__init__(self.out, "utf-8", short_empty_elements=True)
        self.depth = 0
        self._skipping = 0
        self.prefix = ""

    def element(self, name: str, attrs: dict[str, str] | None = None, text: str = "") -> None:
        super().startElement(self.prefix + name, attrs or {})
        if text:
            super().characters(text)
        super().endElement(self.prefix + name)

    def begin(self, local: str, attrs: dict[str, str]) -> dict[str, str] | None:
        """The attributes to write, or None to drop the element."""
        return attrs

    def finish(self, local: str) -> None:
        """Called before the end tag is written."""

    def startElement(self, name, attrs):  # noqa: N802 - SAX
        self.depth += 1
        if self._skipping:
            return
        if self.depth == 1 and ":" in name:
            self.prefix = name.split(":", 1)[0] + ":"
        new = self.begin(_local(name), dict(attrs.items()))
        if new is None:
            self._skipping = self.depth
            return
        super().startElement(name, new)

    def endElement(self, name):  # noqa: N802
        if self._skipping:
            if self._skipping == self.depth:
                self._skipping = 0
            self.depth -= 1
            return
        self.finish(_local(name))
        super().endElement(name)
        self.depth -= 1

    def characters(self, content):
        if not self._skipping:
            super().characters(content)

    def run(self, data: bytes) -> bytes:
        _parse(data, self)
        return self.out.getvalue()


# --------------------------------------------------------------------------
# References
# --------------------------------------------------------------------------

_REF_RE = re.compile(r"\$?([A-Za-z]{1,3})\$?([0-9]+)")


def column_name(col: int) -> str:
    name = ""
    while col:
        col, rest = divmod(col - 1, 26)
        name = chr(65 + rest) + name
    return name


def _cell_ref(ref: str) -> tuple[int, int] | None:
    match = _REF_RE.fullmatch(ref)
    if not match:
        return None
    col = 0
    for ch in match[1].upper():
        col = col * 26 + ord(ch) - 64
    return int(match[2]), col


def _ranges(numbers: list[int], name=str) -> str:
    """1, 2, 3, 7 as "1–3, 7"."""
    runs: list[list[int]] = []
    for n in sorted(numbers):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(name(lo) if lo == hi else f"{name(lo)}–{name(hi)}" for lo, hi in runs)


# --------------------------------------------------------------------------
# Styles
# --------------------------------------------------------------------------


@dataclass
class _Style:
    scale: float = 1.0  # font size over the 11 points widths are measured in
    code: str = "General"
    wrap: bool = False
    align: str = "general"
    rotated: bool = False
    invisible: bool = False  # white, on a cell with no fill


_BUILTIN_FORMATS = {
    1: "0", 2: "0.00", 3: "#,##0", 4: "#,##0.00", 5: '"$"#,##0', 6: '"$"#,##0', 7: '"$"#,##0.00', 8: '"$"#,##0.00',
    9: "0%", 10: "0.00%", 11: "0.00E+00", 12: "# ?/?", 13: "# ??/??", 14: "mm/dd/yyyy", 15: "d-mmm-yy", 16: "d-mmm",
    17: "mmm-yy", 18: "h:mm AM/PM", 19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "m/d/yyyy h:mm",
    37: "#,##0 ", 38: "#,##0 ", 39: "#,##0.00 ", 40: "#,##0.00 ", 41: "#,##0 ", 42: '"$"#,##0 ', 43: "#,##0.00 ",
    44: '"$"#,##0.00 ', 45: "mm:ss", 46: "[h]:mm:ss", 47: "mm:ss.0", 48: "##0.0E+0", 49: "@",
}  # fmt: skip


def _is_white(attrs) -> bool:
    if "rgb" in attrs:
        return attrs["rgb"].upper()[-6:] == "FFFFFF"
    return _attr(attrs, "theme") == "0" and not _float(_attr(attrs, "tint")) or _attr(attrs, "indexed") in ("1", "9")


class _Styles(ContentHandler):
    """The part of styles.xml that decides how wide a cell's text is."""

    def __init__(self) -> None:
        super().__init__()
        self.formats = dict(_BUILTIN_FORMATS)
        self.fonts: list[float] = []
        self._white: list[bool] = []
        self._filled: list[bool] = []
        self.styles: list[_Style] = []
        self._path: list[str] = []

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        parent = self._path[-1] if self._path else ""
        self._path.append(local)
        if local == "numFmt" and parent == "numFmts":
            self.formats[_int(_attr(attrs, "numFmtId"))] = _attr(attrs, "formatCode", "General")
        elif local == "font" and parent == "fonts":
            self.fonts.append(1.0)
            self._white.append(False)
        elif local == "fill" and parent == "fills":
            self._filled.append(False)
        elif local == "gradientFill" and parent == "fill" and self._filled:
            self._filled[-1] = True
        elif local == "patternFill" and parent == "fill" and "fills" in self._path and self._filled:
            self._filled[-1] = _attr(attrs, "patternType", "none") != "none"
        elif local == "fgColor" and "fills" in self._path and self._filled and _is_white(attrs):
            self._filled[-1] = False
        elif parent == "font" and "fonts" in self._path and self.fonts:
            if local == "sz":
                self.fonts[-1] *= max(_float(_attr(attrs, "val"), 11.0), 1.0) / 11
            elif local == "b" and _attr(attrs, "val", "1") not in ("0", "false"):
                self.fonts[-1] *= 1.08
            elif local == "color":
                self._white[-1] = _is_white(attrs)
        elif local == "xf" and parent == "cellXfs":
            font = _int(_attr(attrs, "fontId"))
            scale = self.fonts[font] if 0 <= font < len(self.fonts) else 1.0
            fill = _int(_attr(attrs, "fillId"))
            white = 0 <= font < len(self._white) and self._white[font]
            self.styles.append(_Style(
                scale, self.formats.get(_int(_attr(attrs, "numFmtId")), "General"),
                invisible=white and not (0 <= fill < len(self._filled) and self._filled[fill]),
            ))  # fmt: skip
        elif local == "alignment" and parent == "xf" and "cellXfs" in self._path:
            style = self.styles[-1]
            style.wrap = _on(_attr(attrs, "wrapText"))
            style.align = _attr(attrs, "horizontal", "general")
            style.rotated = _int(_attr(attrs, "textRotation")) != 0

    def endElement(self, name):  # noqa: N802
        self._path.pop()


class _StyleRewriter(_Rewriter):
    """Adds two copies of every cell style: number + n wraps its text, and
    number + 2n shrinks a number until it fits instead of printing ###."""

    def __init__(self) -> None:
        super().__init__()
        self._xfs: list[tuple[str, dict[str, str], dict[str, str], list]] = []
        self._in_xfs = False
        self._xf_depth = 0

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if self._in_xfs:
            self.depth += 1
            if local == "xf" and not self._xf_depth:
                self._xf_depth = self.depth
                self._xfs.append((name, dict(attrs.items()), {}, []))
            elif local == "alignment" and self.depth == self._xf_depth + 1:
                self._xfs[-1][2].update(attrs.items())
            elif local == "protection" and self.depth == self._xf_depth + 1:
                self._xfs[-1][3].append((name, dict(attrs.items())))
            return
        super().startElement(name, attrs)

    def begin(self, local, attrs):
        if local == "cellXfs":
            self._in_xfs = True
            attrs.pop("count", None)
        return attrs

    def endElement(self, name):  # noqa: N802
        if self._in_xfs and _local(name) != "cellXfs":
            if self.depth == self._xf_depth:
                self._xf_depth = 0
            self.depth -= 1
            return
        if self._in_xfs:
            self._in_xfs = False
            for change in ({}, {"wrapText": "1"}, {"shrinkToFit": "1"}):
                for tag, attrs, alignment, rest in self._xfs:
                    self._write_xf(tag, attrs, alignment, rest, change)
        super().endElement(name)

    def _write_xf(self, tag, attrs, alignment, rest, change) -> None:
        alignment = dict(alignment)
        attrs = dict(attrs)
        if change and not ("shrinkToFit" in change and _on(alignment.get("wrapText", ""))):
            alignment.pop("shrinkToFit", None)
            alignment.update(change)
            attrs["applyAlignment"] = "1"
            if "wrapText" in change and alignment.get("horizontal") == "fill":
                alignment.pop("horizontal")
        XMLGenerator.startElement(self, tag, attrs)
        if alignment:
            self.element("alignment", alignment)
        for name, values in rest:
            XMLGenerator.startElement(self, name, values)
            XMLGenerator.endElement(self, name)
        XMLGenerator.endElement(self, tag)


def _int(value: str, default: int = 0) -> int:
    try:
        return int(value)
    except ValueError:
        return default


def _float(value: str, default: float = 0.0) -> float:
    try:
        number = float(value)
    except ValueError:
        return default
    return number if abs(number) < 1e300 else default


# --------------------------------------------------------------------------
# How wide is it? Rather too wide than too narrow: wrapping text that would
# have fitted changes nothing on the page.
# --------------------------------------------------------------------------

_NARROW = frozenset("iljtfrI.,:;'|!()[] ")
_WIDE = frozenset("mwMW@%")


def text_width(text: str) -> float:
    """The longest line of *text*, in digits."""
    if len(text) > 4000:
        return max(len(line) for line in text.split("\n")) * 1.1
    widest = 0.0
    for line in text.split("\n"):
        width = 0.0
        for ch in line:
            if ch in _NARROW:
                width += 0.6
            elif ch in _WIDE:
                width += 1.6
            elif ch > "\u2e7f":
                width += 2.0
            elif ch.isupper():
                width += 1.3
            else:
                width += 1.05
        widest = max(widest, width)
    return widest


_CODE_NOISE_RE = re.compile(r"\[[^\]]*\]|_.|\*.")


def number_width(value: str, code: str) -> float:
    """About how wide *value* prints in the number format *code*."""
    section = _CODE_NOISE_RE.sub("", code.split(";")[0])
    literal = "".join(re.findall(r'"([^"]*)"', section)) + "".join(re.findall(r"\\(.)", section))
    bare = re.sub(r'"[^"]*"|\\.', "", section)
    if not bare.strip() or bare.strip().lower() in ("general", "@"):
        return min(len(value), 12) + len(literal) + 0.5
    if re.search(r"[dmyhs]", bare, re.IGNORECASE) and not re.search(r"[0#?]", bare.replace(".0", "")):
        spelled = re.sub(r"(?i)m{3,}|d{4,}", "MMMMMMMMM"[:9], bare)
        return len(spelled) + len(literal) + 1.0
    number = abs(_float(value))
    if "e" in bare.lower():
        return len(bare) + len(literal) + 3.0
    decimals = len(re.sub(r"[^0#?]", "", bare.split(".", 1)[1])) if "." in bare else 0
    if "%" in bare:
        number *= 100
    whole = len(f"{number:,.0f}" if "," in bare else f"{number:.0f}")
    zeros = len(re.sub(r"[^0]", "", bare.split(".", 1)[0]))
    other = len(re.sub(r"[0#?,.]", "", bare))
    return max(whole, zeros) + (decimals + 1 if decimals else 0) + other + len(literal) + 1.0


def _shows_nothing(code: str) -> bool:
    """A number format such as ;;; that hides the value."""
    sections = [re.sub(r"\s", "", _CODE_NOISE_RE.sub("", s)) for s in code.split(";")]
    return len(sections) > 1 and not any(sections)


# --------------------------------------------------------------------------
# A sheet, first pass
# --------------------------------------------------------------------------


class _Strings(ContentHandler):
    """sharedStrings.xml, without the pronunciation guides."""

    def __init__(self) -> None:
        super().__init__()
        self.strings: list[str] = []
        self._parts: list[str] | None = None
        self._text = False
        self._phonetic = 0

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        if local == "si":
            self._parts = []
        elif local == "rPh":
            self._phonetic += 1
        elif local == "t":
            self._text = self._parts is not None and not self._phonetic

    def characters(self, content):
        if self._text:
            self._parts.append(content)

    def endElement(self, name):  # noqa: N802
        local = _local(name)
        if local == "si":
            self.strings.append(unescape("".join(self._parts or [])))
            self._parts = None
        elif local == "rPh":
            self._phonetic -= 1
        elif local == "t":
            self._text = False


def unescape(text: str) -> str:
    """Excel writes control characters as _x000D_."""
    if "_x" not in text:
        return text
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), text)


class _Scan(ContentHandler):
    """What a sheet holds, and what has to change for all of it to show."""

    def __init__(self, strings: list[str], styles: list[_Style]) -> None:
        super().__init__()
        self.shared = strings
        self.styles = styles
        self.cells: list[tuple[str, str, bool]] = []  # reference, text, invisible
        self.hidden_rows: list[int] = []
        self.filled_rows: set[int] = set()
        self.used: set[int] = set()  # columns
        self.columns: list[tuple[int, int, dict[str, str]]] = []
        self.default_width = 9.14
        self.default_height = 15.0
        self.rows_hidden = False  # sheetFormatPr zeroHeight
        self.uncached: set[tuple[int, int]] = set()  # formulas with no saved result
        self.wrap: set[tuple[int, int]] = set()
        self.need: dict[int, float] = defaultdict(float)  # column -> width it should have
        self.lines: dict[int, list[tuple[int, float, float]]] = {}  # row -> (column, width of its text, font scale)
        self.long: dict[tuple[int, int], tuple[float, float]] = {}
        self.merges: list[tuple[int, int, int, int]] = []
        self.header: dict[str, str] = {}
        self.header_attrs: dict[str, str] = {}
        self._widths: dict[int, float] = {}
        self._row = 0
        self._col = 0
        self._row_hidden = False
        self._row_cells: list[tuple[int, float, _Style, str]] = []
        self.wrap_need: dict[tuple[int, int], float] = {}
        self.full: dict[int, float] = {}  # column -> width at which none of its text wraps
        self._type = ""
        self._style = _Style()
        self._formula = False
        self._value: list[str] | None = None
        self._has_value = False
        self._sink = False
        self._phonetic = 0
        self._path: list[str] = []

    def _width(self, col: int) -> float:
        width = self._widths.get(col)
        if width is None:
            width = next((_float(_attr(a, "width"), self.default_width) for lo, hi, a in self.columns if lo <= col <= hi), 0.0)
            self._widths[col] = width = width or self.default_width
        return width

    def startElement(self, name, attrs):  # noqa: N802
        local = _local(name)
        self._path.append(local)
        depth = len(self._path)
        if local == "c" and depth == 4:
            at = _cell_ref(_attr(attrs, "r"))
            self._col = at[1] if at else self._col + 1
            self._type = _attr(attrs, "t", "n")
            style = _int(_attr(attrs, "s"))
            self._style = self.styles[style] if 0 <= style < len(self.styles) else _Style()
            self._formula = self._has_value = False
            self._value = []
        elif local == "row" and depth == 3:
            self._row = _int(_attr(attrs, "r"), self._row + 1)
            self._col = 0
            self._row_hidden = _on(_attr(attrs, "hidden"))
            self._row_cells = []
        elif self._value is not None:
            if local == "f":
                self._formula = True
            elif local == "v":
                self._has_value = self._sink = True
            elif local == "rPh":
                self._phonetic += 1
            elif local == "t":
                self._has_value = True
                self._sink = not self._phonetic
        elif local == "sheetFormatPr" and depth == 2:
            base = _float(_attr(attrs, "baseColWidth"), 8.0) + 0.71
            self.default_width = _float(_attr(attrs, "defaultColWidth"), base) or base
            self.default_height = _float(_attr(attrs, "defaultRowHeight"), 15.0) or 15.0
            self.rows_hidden = _on(_attr(attrs, "zeroHeight"))
        elif local == "col" and depth == 3:
            lo, hi = _int(_attr(attrs, "min"), 1), _int(_attr(attrs, "max"), 1)
            self.columns.append((lo, min(hi, 16384), dict(attrs.items())))
        elif local == "mergeCell" and depth == 3:
            ends = [_cell_ref(r) for r in _attr(attrs, "ref").split(":")]
            if len(ends) == 2 and all(ends):
                self.merges.append((*ends[0], *ends[1]))
        elif local == "headerFooter" and depth == 2:
            self.header_attrs = dict(attrs.items())
        elif depth == 3 and self._path[1] == "headerFooter":
            self.header[local] = ""

    def characters(self, content):
        if self._sink:
            self._value.append(content)
        elif len(self._path) == 3 and self._path[1] == "headerFooter":
            self.header[self._path[2]] += content

    def endElement(self, name):  # noqa: N802
        local = _local(name)
        depth = len(self._path)
        self._path.pop()
        if local == "c" and depth == 4:
            self._end_cell("".join(self._value or []))
            self._value = None
        elif local == "row" and depth == 3:
            self._end_row()
        elif local in ("v", "t"):
            self._sink = False
        elif local == "rPh" and self._phonetic:
            self._phonetic -= 1

    def _end_cell(self, raw: str) -> None:
        here = (self._row, self._col)
        # An empty result is a result only for a formula that gives text.
        if self._formula and not (raw or (self._has_value and self._type == "str")):
            self.uncached.add(here)
        style, text = self._style, ""
        if self._type == "s":
            index = _int(raw, -1)
            text = self.shared[index] if 0 <= index < len(self.shared) else ""
        elif self._type in ("str", "inlineStr", "d"):
            text = unescape(raw)
        elif self._type in ("b", "e"):
            self.need[self._col] = max(self.need[self._col], (len(raw) if self._type == "e" else 5) * style.scale + 1)
        elif raw:
            if _shows_nothing(style.code) or style.invisible:
                text = raw
            else:
                width = min(number_width(raw, style.code) * style.scale * 1.05 + 0.7, MAX_NUMBER_WIDTH)
                self.need[self._col] = max(self.need[self._col], width)
        if not raw and not text and here not in self.uncached:
            return
        self.used.add(self._col)
        self.filled_rows.add(self._row)
        if text.strip():
            self.cells.append((column_name(self._col) + str(self._row), text, style.invisible))
            self._row_cells.append((self._col, text_width(text) * style.scale, style, text))
        else:
            self._row_cells.append((self._col, 0.0, style, ""))

    def _end_row(self) -> None:
        if self._row_hidden and self._row in self.filled_rows:
            self.hidden_rows.append(self._row)
        cells = self._row_cells
        for i, (col, width, style, text) in enumerate(cells):
            if not width:
                continue
            broken = "\n" in text
            own = self._width(col)
            if width > own:
                self.long[(self._row, col)] = (width, style.scale)
            if style.rotated:
                continue
            room = own
            if not (style.wrap or broken) and width > own:
                # Text runs on over empty cells until one that is not.
                after = cells[i + 1][0] if i + 1 < len(cells) else 0
                before = cells[i - 1][0] if i else 0
                right = sum(self._width(c) for c in range(col + 1, after)) if after else float("inf")
                left = sum(self._width(c) for c in range(before + 1, col))
                if style.align in ("general", "left"):
                    room += right
                elif style.align == "right":
                    room += left
                elif style.align == "center":
                    room += 2 * min(left, right)
                elif style.align == "centerContinuous":
                    room = float("inf")
            if style.wrap or broken or width > room:
                self.wrap.add((self._row, col))
                self.lines.setdefault(self._row, []).append((col, width, style.scale))
                word = text_width(re.sub(r"\s", "\n", text[:4000])) * style.scale if style.wrap or width > own else 0.0
                need = max(min(word, WRAP_WORD_WIDTH), min(width / 3, WRAP_THIRD_WIDTH), min(width / 8, MAX_TEXT_WIDTH))
                if width > own:
                    self.wrap_need[(self._row, col)] = min(width, need) + 0.7

    # -- results ---------------------------------------------------------------

    def settle(self) -> None:
        """Column widths and row heights, once the whole sheet is known."""
        merged = {(r1, c1): (r2, c2) for r1, c1, r2, c2 in self.merges}
        for (row, col), width in self.wrap_need.items():
            if (row, col) not in merged:
                self.need[col] = max(self.need[col], width)
                self.full[col] = max(self.full.get(col, 0.0), min(self.long[(row, col)][0] + 0.7, MAX_TEXT_WIDTH))
        for (row, col), (width, _) in self.long.items():
            if (row, col) not in self.wrap:
                self.need[col] = max(self.need[col], min(width, 4.0))
        spare = SPARE_WIDTH - sum(map(self.final_width, self.used))
        for col, full in sorted(self.full.items(), key=lambda item: item[1] - self.final_width(item[0])):
            more = min(full - self.final_width(col), spare)
            if more > 0:
                self.need[col] = self.final_width(col) + more
                spare -= more
        self.merged_rows: dict[int, float] = {}
        for (r1, c1), (r2, c2) in merged.items():
            text = self.long.get((r1, c1))
            if text is None:
                continue
            room = sum(self.final_width(c) for c in range(c1, min(c2, c1 + 400) + 1))
            if text[0] <= room and (r1, c1) not in self.wrap:
                continue
            self.wrap.add((r1, c1))
            lines = text[0] * 1.2 / room + 1
            height = lines * self.default_height * max(text[1], 1.0)
            spare = sum(self.default_height for _ in range(r1, min(r2, r1 + 400)))
            self.merged_rows[r2] = max(self.merged_rows.get(r2, self.default_height), height - spare)
        # That height is fixed, so it has to do for the row's other cells too.
        for row in self.merged_rows:
            for col, width, scale in self.lines.get(row, []):
                if (row, col) not in merged:
                    lines = width * 1.2 / self.final_width(col) + 1
                    self.merged_rows[row] = max(self.merged_rows[row], lines * self.default_height * max(scale, 1.0))

    def hidden_columns(self) -> list[int]:
        return sorted(c for c in self.used if any(lo <= c <= hi and _on(_attr(a, "hidden")) for lo, hi, a in self.columns))

    def final_width(self, col: int) -> float:
        width = self._width(col)
        if width < 1:
            width = max(width, min(self.default_width, self.need.get(col, 0.0) or self.default_width))
        return max(width, self.need.get(col, 0.0))

    def height(self, row: int) -> float | None:
        """A height only where LibreOffice cannot find it: it ignores merged
        cells when it fits a row to its text."""
        return min(self.merged_rows[row], MAX_ROW_HEIGHT) if row in self.merged_rows else None

    def column_elements(self) -> list[dict[str, str]]:
        """The sheet's <col> elements with every used column shown, wide enough."""
        out: list[dict[str, str]] = []
        used = sorted(self.used)
        plain = [c for c in used if not any(lo <= c <= hi for lo, hi, _ in self.columns)]
        for lo, hi, attrs in self.columns:
            at = lo
            for col in [c for c in used if lo <= c <= hi]:
                if at < col:
                    out.append(attrs | {"min": str(at), "max": str(col - 1)})
                out.append(self._column(col, attrs))
                at = col + 1
            if at <= hi:
                out.append(attrs | {"min": str(at), "max": str(hi)})
        out += [self._column(c, {}) for c in plain if self.need.get(c, 0.0) > self.default_width]
        return sorted(out, key=lambda a: int(a["min"]))

    def _column(self, col: int, attrs: dict[str, str]) -> dict[str, str]:
        attrs = {k: v for k, v in attrs.items() if k not in ("hidden", "collapsed", "outlineLevel", "bestFit")}
        return attrs | {"min": str(col), "max": str(col), "width": f"{self.final_width(col):.2f}", "customWidth": "1"}


# --------------------------------------------------------------------------
# A sheet, second pass
# --------------------------------------------------------------------------

#: Children of <worksheet> that come after the page setup.
_AFTER_SETUP = frozenset({
    "rowBreaks", "customProperties", "cellWatches", "ignoredErrors", "smartTags", "drawing", "legacyDrawing",
    "legacyDrawingHF", "drawingHF", "picture", "oleObjects", "controls", "webPublishItems", "tableParts", "extLst",
    "AlternateContent",
})  # fmt: skip
#: Dropped: a filter hides rows again when the file is opened, and the page
#: setup is written anew.
_DROPPED = frozenset({"cols", "autoFilter", "customSheetViews", "pageSetup", "headerFooter", "colBreaks"})


class _SheetRewriter(_Rewriter):
    def __init__(self, scan: _Scan, styles: int, header: dict[str, str]) -> None:
        super().__init__()
        self.scan = scan
        self.styles = styles
        self.header = header
        self._first = self._setup = False
        self._row = self._col = 0
        self._formulas_needed = bool(scan.uncached)

    def begin(self, local, attrs):
        if self.depth == 2:
            if not self._first:
                self._first = True
                if local != "sheetPr":
                    self._sheet_properties()
            if local in _DROPPED:
                return None
            if local in _AFTER_SETUP:
                self._page_setup()
            elif local == "sheetFormatPr":
                attrs.pop("zeroHeight", None)
                attrs.pop("customHeight", None)
            elif local == "sheetData":
                columns = self.scan.column_elements()
                if columns:
                    XMLGenerator.startElement(self, self.prefix + "cols", {})
                    for column in columns:
                        self.element("col", column)
                    XMLGenerator.endElement(self, self.prefix + "cols")
        elif self.depth == 3 and local == "pageSetUpPr":
            return None
        elif self.depth == 3 and local == "row":
            return self._row_attrs(attrs)
        elif self.depth == 4 and local == "c":
            return self._cell_attrs(attrs)
        elif self.depth == 5 and local == "f":
            keep = (self._row, self._col) in self.scan.uncached or (self._formulas_needed and attrs.get("t") == "shared")
            return attrs if keep else None
        return attrs

    def finish(self, local):
        if self.depth == 2 and local == "sheetPr":
            self.element("pageSetUpPr", {"fitToPage": "1"})
        elif self.depth == 1:
            if not self._first:
                self._sheet_properties()
            self._page_setup()

    def _sheet_properties(self) -> None:
        XMLGenerator.startElement(self, self.prefix + "sheetPr", {})
        self.element("pageSetUpPr", {"fitToPage": "1"})
        XMLGenerator.endElement(self, self.prefix + "sheetPr")

    def _page_setup(self) -> None:
        if self._setup:
            return
        self._setup = True
        used = self.scan.used
        wide = max(used, default=0) > LANDSCAPE_COLUMNS or sum(map(self.scan.final_width, used)) > PORTRAIT_WIDTH
        self.element("pageSetup", {
            "paperSize": _LETTER, "orientation": "landscape" if wide else "portrait",
            "fitToWidth": "1", "fitToHeight": "0", "cellComments": "asDisplayed",
        })  # fmt: skip
        if self.header:
            flags = {k: v for k, v in self.scan.header_attrs.items() if k in ("differentOddEven", "differentFirst")}
            XMLGenerator.startElement(self, self.prefix + "headerFooter", flags)
            for part in ("oddHeader", "oddFooter", "evenHeader", "evenFooter", "firstHeader", "firstFooter"):
                if self.header.get(part):
                    self.element(part, {}, self.header[part])
            XMLGenerator.endElement(self, self.prefix + "headerFooter")

    def _row_attrs(self, attrs):
        self._row = _int(attrs.get("r", ""), self._row + 1)
        self._col = 0
        if self._row in self.scan.filled_rows:
            # LibreOffice fits a row to its text only when the row says it has
            # no height of its own. Saying nothing is not enough.
            for key in ("hidden", "collapsed", "outlineLevel", "ht", "customHeight"):
                attrs.pop(key, None)
            height = self.scan.height(self._row)
            attrs |= {"ht": f"{height:.2f}", "customHeight": "1"} if height else {"customHeight": "0"}
        return attrs

    def _cell_attrs(self, attrs):
        at = _cell_ref(attrs.get("r", ""))
        self._col = at[1] if at else self._col + 1
        style = _int(attrs.get("s", ""))
        if style < self.styles:
            if (self._row, self._col) in self.scan.wrap:
                attrs["s"] = str(style + self.styles)
            elif attrs.get("t", "n") == "n":
                attrs["s"] = str(style + 2 * self.styles)
        return attrs


# --------------------------------------------------------------------------
# The workbook
# --------------------------------------------------------------------------


class _Relations(ContentHandler):
    def __init__(self) -> None:
        super().__init__()
        self.targets: dict[str, tuple[str, str]] = {}  # id -> (kind, target)

    def startElement(self, name, attrs):  # noqa: N802
        if _local(name) == "Relationship" and _attr(attrs, "TargetMode") != "External":
            self.targets[_attr(attrs, "Id")] = (_attr(attrs, "Type").rsplit("/", 1)[-1], _attr(attrs, "Target"))


class _Workbook(_Rewriter):
    """Shows every sheet and drops the print areas and filters."""

    def __init__(self) -> None:
        super().__init__()
        self.sheets: list[tuple[str, str, bool]] = []  # name, relationship id, hidden

    def begin(self, local, attrs):
        if local == "sheet" and self.depth == 3:
            rid = next((v for k, v in attrs.items() if ":" in k and _local(k) == "id"), "")
            hidden = attrs.pop("state", "visible") in ("hidden", "veryHidden")
            self.sheets.append((attrs.get("name", ""), rid, hidden))
        elif local == "definedName" and _local(attrs.get("name", "")).lower() in ("_xlnm.print_area", "_xlnm._filterdatabase"):
            return None
        elif local == "calcPr":
            for key in ("fullCalcOnLoad", "forceFullCalc"):
                attrs.pop(key, None)
        elif local == "customWorkbookViews":
            return None
        return attrs


class _Table(_Rewriter):
    def begin(self, local, attrs):
        return None if local in ("filterColumn", "sortState") else attrs


class _Append(_Rewriter):
    """Adds one element at the end of the root."""

    def __init__(self, name: str, attrs: dict[str, str]) -> None:
        super().__init__()
        self._added = (name, attrs)

    def finish(self, local):
        if self.depth == 1:
            self.element(*self._added)


_MINIMAL_STYLES = (
    b'<?xml version="1.0" encoding="UTF-8"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    b'<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts><fills count="1"><fill><patternFill patternType="none"/>'
    b'</fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="1"><xf/></cellXfs></styleSheet>'
)
_STYLES_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"
_STYLES_RELATION = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"


def _rels_path(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", name + ".rels")


def _escape_header(text: str) -> str:
    return text.replace("&", "&&")


_SECTION_RE = re.compile(r"((?:&&|&[^LCR]|[^&])*)(?:&([LCR])|$)")
_HEADER_CODE_RE = re.compile(r"&&|&[FDT]", re.IGNORECASE)
_BLANK = "\u00a0"  # LibreOffice drops a line with nothing on it


def _add_note(header: str, note: str) -> str:
    """*header* with *note* on a line of its own above it.

    A header has a left, a center and a right part, each centered in the
    header's height. They stay clear of the note only when all are equally
    tall, so each gets the same number of lines, the last as high as the
    largest type in any of them."""
    if not header:
        return f"&L{note}"
    parts = {"L": "", "C": "", "R": ""}
    part = "C"
    for match in _SECTION_RE.finditer(header):
        parts[part] += match[1]
        part = match[2] or part
    lines = max(text.count("\n") for text in parts.values())
    size = max([10, *(int(n) for n in re.findall(r"(?<!&)(?:&&)*&(\d{1,2})", header))])
    out = ""
    for part, text in parts.items():
        padding = f"\n{_BLANK}" * (lines - text.count("\n"))
        out += f"&{part}{note if part == 'L' else _BLANK}\n{text}{padding}&{size}{_BLANK}"
    return out


def _headers(scan: _Scan, note: str, name: str) -> dict[str, str]:
    """The sheet's own headers and footers with *note* added. LibreOffice opens
    a copy named input.xlsx, so the file name is written out. The date and time
    codes give the moment of printing and nothing is saved with them, so the
    page says what stood there and not the day of the conversion."""
    codes = {"&F": _escape_header(name), "&D": "[print date]", "&T": "[print time]"}
    own = {k: _HEADER_CODE_RE.sub(lambda m: codes.get(m[0].upper(), m[0]), v) for k, v in scan.header.items()}
    if note:
        wanted = ["oddHeader"]
        if _on(scan.header_attrs.get("differentOddEven", "")):
            wanted.append("evenHeader")
        if _on(scan.header_attrs.get("differentFirst", "")):
            wanted.append("firstHeader")
        for part in wanted:
            own[part] = _add_note(own.get(part, ""), _escape_header(note))
    return own


def _hidden_note(sheet: str, hidden: bool, rows: list[int], columns: list[int]) -> tuple[str, str]:
    """What the header says, on one line, and the full list for the added page
    when the header has no room for it."""

    def count(numbers: list[int], what: str, listed: str) -> list[str]:
        return [f"{listed} {what}{'s' if len(numbers) > 1 else ''}"] if numbers else []

    def name_them(numbers: list[int], what: str, name=str) -> list[str]:
        return [f"{what}{'s' if len(numbers) > 1 else ''} {_ranges(numbers, name)}"] if numbers else []

    if not (hidden or rows or columns):
        return "", ""
    this = [f"sheet “{sheet}”"] if hidden else []
    listed = name_them(rows, "row") + name_them(columns, "column", column_name)
    full = f"Hidden in the original file: {'; '.join(this + listed)}"
    if len(full) <= HEADER_NOTE_MAX or not listed:
        return full, ""
    counts = count(rows, "row", f"{len(rows):,}") + count(columns, "column", f"{len(columns):,}")
    return f"Hidden in the original file: {'; '.join(this + counts)}", f"Sheet “{sheet}”: {'; '.join(listed)}"


_ROW_STYLE_RE = re.compile(rb"<style:table-row-properties\b[^>]*>")


def fit_rows(ods: bytes) -> bytes:
    """An .ods LibreOffice just wrote, without the heights of the rows that
    should fit their text. It saves the heights it opened the .xlsx with, and
    corrects only the first 200 rows of a sheet when it opens the file again."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(ods)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "content.xml":
                data = _ROW_STYLE_RE.sub(
                    lambda m: re.sub(rb'\sstyle:row-height="[^"]*"', b"", m[0]) if b'optimal-row-height="true"' in m[0] else m[0], data
                )
            target.writestr(info, data)
    return out.getvalue()


#: Functions with another result every day, or in another file.
_VOLATILE_RE = re.compile(rb"\b(?:TODAY|NOW|RAND|RANDBETWEEN|CELL|INFO)\(")
_FORMULA_RE = re.compile(rb"<(?:\w+:)?(?:f|definedName)\b[^>]*>([^<]*)<")


def _volatile(xml: bytes) -> bool:
    return any(_VOLATILE_RE.search(formula) for formula in _FORMULA_RE.findall(xml))


def prepare(content: bytes, name: str = "", rewritten: bool = False) -> Prepared | None:
    """Rewrite an .xlsx so that everything in it prints. *rewritten*: the file
    is LibreOffice's copy of an older format, so the result saved with a
    volatile formula is LibreOffice's own. None when the file is
    not one this can read, and the caller must say so on the page."""
    try:
        return _prepare(content, name, rewritten)
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed in any of a hundred ways
        return None


def _prepare(content: bytes, name: str, rewritten: bool) -> Prepared | None:
    with zipfile.ZipFile(io.BytesIO(content)) as source:
        infos = source.infolist()
        names = {i.filename for i in infos}
        if any(i.file_size > MAX_PART_BYTES for i in infos):
            return None

        def read(part: str) -> bytes:
            return source.read(part)

        def relations(part: str) -> dict[str, tuple[str, str]]:
            path = _rels_path(part)
            if path not in names:
                return {}
            found = _parse(read(path), _Relations()).targets
            base = posixpath.dirname(part)
            return {k: (kind, posixpath.normpath(posixpath.join("/" + base, target)).lstrip("/")) for k, (kind, target) in found.items()}

        book = next(target for kind, target in relations("").values() if kind == "officeDocument")
        workbook = _Workbook()
        changed = {book: workbook.run(read(book))}
        links = relations(book)
        if not workbook.sheets:
            return None

        def linked(kind: str) -> str | None:
            return next((t for k, t in links.values() if k == kind and t in names), None)

        strings_part, styles_part = linked("sharedStrings"), linked("styles")
        strings = _parse(read(strings_part), _Strings()).strings if strings_part else []
        styles_xml = read(styles_part) if styles_part else _MINIMAL_STYLES
        if styles_part is None:
            styles_part = posixpath.join(posixpath.dirname(book), "pst2pdf-styles.xml")
            types = "[Content_Types].xml"
            changed[types] = _Append("Override", {"PartName": "/" + styles_part, "ContentType": _STYLES_TYPE}).run(read(types))
            rels = _rels_path(book)
            changed[rels] = _Append(
                "Relationship", {"Id": "pst2pdfStyles", "Type": _STYLES_RELATION, "Target": "/" + styles_part}
            ).run(read(rels))
        styles = _parse(styles_xml, _Styles()).styles
        changed[styles_part] = _StyleRewriter().run(styles_xml)

        prepared = Prepared(b"")
        for sheet, rid, hidden in workbook.sheets:
            kind, part = links.get(rid, ("", ""))
            if kind != "worksheet" or part not in names:
                continue
            xml = read(part)
            scan = _parse(xml, _Scan(strings, styles))
            scan.settle()
            note, more = _hidden_note(sheet, hidden, scan.hidden_rows, scan.hidden_columns())
            if more:
                prepared.notes.append(more)
            changed[part] = _SheetRewriter(scan, len(styles), _headers(scan, note, name)).run(xml)
            # What is left after the rewriting are formulas with no saved result.
            prepared.recalculated |= _volatile(xml if rewritten else changed[part])
            prepared.cells += [Cell(sheet, *cell) for cell in scan.cells]
            for kind, table in relations(part).values():
                if kind == "table" and table in names:
                    changed[table] = _Table().run(read(table))

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
            for info in infos:
                data = changed.pop(info.filename, None)
                target.writestr(info.filename, read(info.filename) if data is None else data)
            for part, data in changed.items():
                target.writestr(part, data)
        prepared.content = out.getvalue()
        return prepared


# --------------------------------------------------------------------------
# Is it all on the page?
# --------------------------------------------------------------------------

_WINDOW = 12


def _squeeze(text: str) -> str:
    """*text* as a page gives it back, whatever the line breaks."""
    text = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in text if not ch.isspace() and unicodedata.category(ch)[0] != "C")


def unseen(page_text: str, cells: list[Cell]) -> list[Cell]:
    """The cells whose text is not all in *page_text*.

    Looking for every cell in all the text would take hours on a large
    workbook. Each cell is cut into pieces of 12 characters, and one walk
    through the text ticks off the pieces it meets.
    """
    haystack = _squeeze(page_text)
    pieces: dict[str, list[str]] = {}
    for cell in cells:
        if cell.text not in pieces:
            text = _squeeze(cell.text)
            cuts = [text[i : i + _WINDOW] for i in range(0, max(len(text) - _WINDOW, 0), _WINDOW)]
            pieces[cell.text] = [*cuts, text[-_WINDOW:]] if text else []
    wanted: dict[int, set[str]] = defaultdict(set)
    for cuts in pieces.values():
        for cut in cuts:
            wanted[len(cut)].add(cut)
    seen: set[str] = set()
    for size, cuts in wanted.items():
        if len(cuts) < 50:
            seen.update(cut for cut in cuts if cut in haystack)
        else:
            seen.update(cuts.intersection(haystack[i : i + size] for i in range(len(haystack) - size + 1)))
    return [cell for cell in cells if cell.invisible or not seen.issuperset(pieces[cell.text])]


def supplement(missing: list[Cell], notes: list[str], hashes: bool = False, recalculated: bool = False) -> str:
    """The text of the page added behind the workbook, or "" for none."""
    parts = []
    if recalculated:
        parts.append(
            "This spreadsheet has formulas for the current date or time, or for random numbers, and no result of theirs could be "
            "read from the file. What the pages before this one show for them, and for cells that depend on them, comes from the conversion. "
            "Open the original file to see what it held."
        )
    if notes:
        parts.append("Hidden rows and columns, shown on the pages before this one:\n\n" + "\n\n".join(notes))
    if missing:
        lines = [f"{c.sheet}, cell {c.ref}: {' '.join(c.text.split())}" for c in missing]
        parts.append("Text that does not show, or not in full, on the pages before this one:\n\n" + "\n\n".join(lines))
    if hashes:
        parts.append("Some numbers print as ### because they do not fit their column.")
    if not parts:
        return ""
    return "Added during conversion to PDF. This page is not part of the spreadsheet.\n\n" + "\n\n\n".join(parts) + "\n"


UNCHECKED = (
    "Added during conversion to PDF. This page is not part of the spreadsheet.\n\n"
    "This spreadsheet could not be checked for hidden sheets, rows and columns, or for text cut off at the edge of "
    "a cell, and a date on its pages may be from the conversion. If it matters, open the original file.\n"
)


def page_text(pdf: Path) -> str:
    """All the text on the pages. Not thread-safe (pdfium)."""
    import pypdfium2

    document = pypdfium2.PdfDocument(str(pdf))
    try:
        parts = []
        for page in document:
            text = page.get_textpage()
            parts.append(text.get_text_range())
            text.close()
            page.close()
        return "\n".join(parts)
    finally:
        document.close()


def review(pdf: Path, cells: list[Cell], notes: list[str], recalculated: bool = False) -> str:
    """The supplement the converted workbook needs, "" for none."""
    text = page_text(pdf)
    hashes = "###" in text and not any("###" in c.text for c in cells)
    return supplement(unseen(text, cells), notes, hashes, recalculated)
