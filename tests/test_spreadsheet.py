"""Workbooks: hidden content, cut-off text and what the pages must say about it."""

from __future__ import annotations

import io
import os
import re
import shutil
import zipfile

import pytest

from pst2pdf import convert, spreadsheet
from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options

openpyxl = pytest.importorskip("openpyxl")
from openpyxl.comments import Comment  # noqa: E402
from openpyxl.styles import Alignment, Font, PatternFill  # noqa: E402

needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")


def _bytes(wb) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _part(content: bytes, name: str) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        return zf.read(name).decode("utf-8")


def _edit(content: bytes, edits: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as zf, zipfile.ZipFile(out, "w") as target:
        for name in zf.namelist():
            text = zf.read(name)
            for part, fn in edits.items():
                if re.fullmatch(part, name):
                    text = fn(text.decode("utf-8")).encode("utf-8")
            target.writestr(name, text)
    return out.getvalue()


LONG = "CUTTEXT start and a long sentence that ends in CUTEND"


def _book():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Main"
    for col, width in (("A", 14), ("B", 12), ("C", 4), ("E", 0.5)):
        ws.column_dimensions[col].width = width
    ws.append([LONG, "next cell"])
    ws.append(["number", None, 1234567.891])
    ws["A4"] = "WRAPPED " + "word " * 30 + "WRAPEND"
    ws["A4"].alignment = Alignment(wrap_text=True)
    ws.row_dimensions[4].height = 15
    ws["B4"] = "x"
    ws["A5"] = "HIDDENROW"
    ws.row_dimensions[5].hidden = True
    ws["D6"] = "HIDDENCOL"
    ws.column_dimensions["D"].hidden = True
    ws["E6"] = "TINYCOL"
    ws["A7"] = "MERGED " + "text " * 20 + "MERGEEND"
    ws.merge_cells("A7:B7")
    ws["C7"] = "z"
    ws["B9"] = "FMTHIDDEN"
    ws["B9"].number_format = ";;;"
    ws["A10"] = "note"
    ws["A10"].comment = Comment("CELLCOMMENT", "Ann")
    ws["A12"], ws["B12"] = "q", "GHOST"
    ws["B12"].font = Font(color="FFFFFFFF")
    ws["A40"] = "OUTSIDEAREA"
    ws.print_area = "A1:C12"
    for name, state in (("Secret", "hidden"), ("Deep", "veryHidden")):
        sheet = wb.create_sheet(name)
        sheet["A1"] = f"IN {name}"
        sheet.sheet_state = state
    ws = wb.create_sheet("Filter")
    for value in ("h", "FILTEREDROW", "keep"):
        ws.append([value])
    ws.auto_filter.ref = "A1:A3"
    ws.auto_filter.add_filter_column(0, ["keep"])
    ws.row_dimensions[2].hidden = True
    return wb


# --- the rewritten workbook -------------------------------------------------------------


def test_everything_hidden_is_shown_and_named():
    prepared = spreadsheet.prepare(_bytes(_book()), "Q3.xlsx")
    book = _part(prepared.content, "xl/workbook.xml")
    assert "hidden" not in book.lower() and "Print_Area" not in book and "FilterDatabase" not in book
    sheets = [_part(prepared.content, f"xl/worksheets/sheet{n}.xml") for n in (1, 2, 3, 4)]
    assert not any(' hidden="1"' in s or "<autoFilter" in s for s in sheets)
    assert "&amp;LHidden in the original file: row 5; column D<" in sheets[0]
    assert "&amp;LHidden in the original file: sheet “Secret”<" in sheets[1]
    assert "&amp;LHidden in the original file: sheet “Deep”<" in sheets[2]
    assert "&amp;LHidden in the original file: row 2<" in sheets[3]
    for sheet in sheets:
        assert 'fitToPage="1"' in sheet and 'fitToWidth="1"' in sheet and 'fitToHeight="0"' in sheet
    assert {c.text for c in prepared.cells} >= {LONG, "HIDDENROW", "HIDDENCOL", "IN Secret", "IN Deep", "FILTEREDROW", "FMTHIDDEN"}


def test_only_text_that_would_be_cut_off_is_wrapped():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([LONG, "next"])
    ws.append([LONG])  # runs on over the empty cells beside it
    ws.append(["short", "next"])
    prepared = spreadsheet.prepare(_bytes(wb))
    with zipfile.ZipFile(io.BytesIO(prepared.content)):
        out = openpyxl.load_workbook(io.BytesIO(prepared.content)).active
    assert [bool(out[c].alignment.wrap_text) for c in ("A1", "A2", "A3")] == [True, False, False]
    assert out.column_dimensions["A"].width > 40  # there is room on the page, so nothing really wraps


def test_empty_hidden_rows_and_columns_are_neither_named_nor_shown():
    """Hiding every unused column is a common way to tidy a sheet."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "a"
    ws.column_dimensions.group("F", "XFD", hidden=True)
    ws.row_dimensions[9].hidden = True
    sheet = _part(spreadsheet.prepare(_bytes(wb)).content, "xl/worksheets/sheet1.xml")
    assert "original file" not in sheet and re.search(r'<col [^>]*max="16384"', sheet)


def test_a_formula_gives_way_to_its_saved_result():
    """LibreOffice would work TODAY() out again, on the day of the conversion."""
    wb = openpyxl.Workbook()
    wb.active["A1"], wb.active["A2"], wb.active["A3"] = "=TODAY()", "=MYUDF(1)", "=1+1"
    sheet = "xl/worksheets/sheet1.xml"
    def save(text):
        for formula, result in (("TODAY()", "43527"), ("MYUDF(1)", "777")):
            text, n = re.subn(rf"<f>{re.escape(formula)}</f><v\s*(/>|></v>)", f"<f>{formula}</f><v>{result}</v>", text)
            assert n == 1
        return text

    content = _edit(_bytes(wb), {re.escape(sheet): save})
    out = _part(spreadsheet.prepare(content).content, sheet)
    assert "<v>43527</v>" in out and "<v>777</v>" in out and "TODAY" not in out and "MYUDF" not in out
    assert "<f>1+1</f>" in out  # no result was saved, so it has to be worked out


def test_the_sheets_own_header_stays_and_the_file_name_is_right():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"], ws["A2"] = "a", "b"
    ws.row_dimensions[2].hidden = True
    ws.oddHeader.center.text = "PRIVILEGED"
    ws.oddFooter.left.text = "&F"
    sheet = _part(spreadsheet.prepare(_bytes(wb), "R&D.xlsx").content, "xl/worksheets/sheet1.xml")
    header = re.search(r"<oddHeader>(.*?)</oddHeader>", sheet, re.DOTALL)[1]
    assert "PRIVILEGED" in header and "row 2" in header
    parts = re.split(r"&amp;[LCR]", header)[1:]
    assert len({p.count("\n") for p in parts}) == 1  # equally tall, so they do not overlap
    assert "R&amp;&amp;D.xlsx" in sheet


def test_a_long_list_of_hidden_rows_goes_to_the_added_page():
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in range(1, 61):
        ws.cell(r, 1, f"row {r}")
        ws.row_dimensions[r].hidden = r % 2 == 0
    prepared = spreadsheet.prepare(_bytes(wb))
    assert "Hidden in the original file: 30 rows<" in _part(prepared.content, "xl/worksheets/sheet1.xml")
    (note,) = prepared.notes
    assert note.startswith("Sheet “Sheet”: rows 2, 4, 6,") and note in spreadsheet.supplement([], prepared.notes)


def test_prefixed_xml_and_a_missing_styles_part_are_read():
    def prefix(text):
        text = re.sub(r"<(/?)([A-Za-z])", r"<\1x:\2", text)
        return text.replace('xmlns="http://schemas.openxmlformats.org/spreadsheetml', 'xmlns:x="http://schemas.openxmlformats.org/spreadsheetml')

    content = _edit(_bytes(_book()), {r"xl/(workbook|styles|worksheets/sheet\d)\.xml": prefix})
    prepared = spreadsheet.prepare(content)
    assert "row 5; column D" in _part(prepared.content, "xl/worksheets/sheet1.xml")
    from test_convert_attachments import minimal_xlsx

    bare = spreadsheet.prepare(minimal_xlsx())
    assert [c.text for c in bare.cells] == ["Hello from a sheet"]
    assert "pst2pdf-styles.xml" in _part(bare.content, "[Content_Types].xml")


def test_what_cannot_be_read_is_none():
    for content in (b"not a workbook", b"PK\x03\x04 truncated", _edit(_bytes(_book()), {"xl/worksheets/sheet1.xml": lambda t: t[:300]})):
        assert spreadsheet.prepare(content) is None


def test_white_text_counts_as_invisible_only_without_a_fill():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"], ws["A2"], ws["A3"] = "ghost", "heading", "plain"
    ws["A1"].font = ws["A2"].font = Font(color="FFFFFFFF")
    ws["A2"].fill = PatternFill("solid", fgColor="FF000080")
    cells = spreadsheet.prepare(_bytes(wb)).cells
    assert [c.text for c in cells if c.invisible] == ["ghost"]
    assert [c.text for c in spreadsheet.unseen("ghost heading plain", cells)] == ["ghost"]


# --- comparing the pages with the cells ---------------------------------------------------


def test_unseen_finds_a_missing_end_and_ignores_line_breaks():
    cell = lambda text: spreadsheet.Cell("S", "A1", text)  # noqa: E731
    page = "CUTTEXT start and a long\r\nsentence that ends in CUTEND\nshort"
    assert spreadsheet.unseen(page, [cell(LONG), cell("short"), cell("  ")]) == []
    assert spreadsheet.unseen(page.replace("CUTEND", ""), [cell(LONG)]) == [cell(LONG)]
    many = [cell(f"person {n} of many") for n in range(300)]
    assert [c.text for c in spreadsheet.unseen(" ".join(c.text for c in many if "17" not in c.text), many)] == [
        c.text for c in many if "17" in c.text
    ]


@pytest.mark.parametrize(("value", "code", "at_least"), [
    ("1234567.891", "#,##0.00", 12), ("0.5", "0.00%", 6), ("43527", "dddd, mmmm d, yyyy", 24), ("12", '0 "business days"', 16),
    ("12345678901234", "General", 12),
])  # fmt: skip
def test_number_widths_leave_room(value, code, at_least):
    assert spreadsheet.number_width(value, code) >= at_least


# --- through the converter ------------------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="shell script stand-in")
def test_a_workbook_that_cannot_be_checked_says_so_on_a_page(tmp_path, monkeypatch):
    from test_convert_attachments import _fake_soffice, _stub_pdf

    monkeypatch.setattr(convert, "RENDER_IN_PROCESSES", False)
    stub = _stub_pdf(tmp_path / "stub.pdf")
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        conv._confine = False  # the stand-in reads a file outside its folder
        conv.soffice = str(_fake_soffice(tmp_path, (
            'while [ $# -gt 1 ]; do case "$1" in --outdir) out="$2";; --convert-to) to="$2";; esac; shift; done\n'
            f'[ "$to" = pdf ] || exit 1\ncp \'{stub}\' "$out/input.pdf"\n'
        )))  # fmt: skip
        for name, content in (("old.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64), ("x.xlsx", b"PK\x03\x04 truncated")):
            res = conv.convert(Attachment(name, content, ""))
            assert res.status == "converted"
            assert "could not be checked for hidden sheets" in " ".join(spreadsheet.page_text(res.pdf_path).split())


@pytest.fixture(scope="module")
def converted(tmp_path_factory):
    """The same workbook in three formats, converted by the real LibreOffice."""
    tmp = tmp_path_factory.mktemp("sheets")
    source = tmp / "book.xlsx"
    source.write_bytes(_bytes(_book()))
    macro = _edit(source.read_bytes(), {r"\[Content_Types\]\.xml": lambda t: t.replace(
        "vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml", "vnd.ms-excel.sheet.macroEnabled.main+xml")})  # fmt: skip
    with Converter(tmp / "w", Options(request_id="T", jobs=2), lambda m: None) as conv:
        files = {"xlsx": source.read_bytes(), "xlsm": macro}
        for ext in ("xls", "ods"):
            work = tmp / ext
            work.mkdir()
            convert._write_profile(work / "profile")
            shutil.copy(source, work / "input.xlsx")
            files[ext] = conv._soffice(work / "input.xlsx", ext, work).read_bytes()
        yield {ext: conv.convert(Attachment(f"book.{ext}", content, "")) for ext, content in files.items()}


@needs_soffice
@pytest.mark.parametrize("ext", ["xlsx", "xlsm", "xls", "ods"])
def test_real_workbooks_show_everything(converted, ext):
    res = converted[ext]
    assert res.status == "converted", res.reason
    text = " ".join(spreadsheet.page_text(res.pdf_path).split())
    pages, _, added = text.partition("Added during conversion to PDF.")
    for shown in (LONG, "1234567.891", "WRAPEND", "HIDDENROW", "HIDDENCOL", "TINYCOL", "MERGEEND", "CELLCOMMENT", "OUTSIDEAREA",
                  "IN Secret", "IN Deep", "FILTEREDROW", "sheet “Secret”", "row 5; column D"):  # fmt: skip
        assert shown in pages, shown
    assert "###" not in pages
    # A cell its own format hides, and white text: only the added page can show them.
    # Newer LibreOffice versions turn white text black on the way through .ods,
    # and then it does show.
    listed = re.findall(r"Main, cell (\w+): (\w+)", added)
    assert listed == [("B9", "FMTHIDDEN"), ("B12", "GHOST")] or (ext == "ods" and listed == [("B9", "FMTHIDDEN")])


@needs_soffice
def test_every_row_of_a_long_sheet_fits_its_text(tmp_path):
    """LibreOffice refits only the first 200 rows of a file it opens."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in range(1, 401):
        ws.append([f"row {r} " + "words that have to wrap " * 8 + f"end{r}.", "n"])
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        res = conv.convert(Attachment("long.xlsx", _bytes(wb), ""))
    text = " ".join(spreadsheet.page_text(res.pdf_path).split())
    assert "end400." in text and "Added during conversion" not in text
