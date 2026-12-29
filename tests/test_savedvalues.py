"""Older spreadsheets keep the results saved in them."""

from __future__ import annotations

import io
import re
import shutil
import struct
import zipfile
from datetime import date

import openpyxl
import pytest

from pst2pdf import convert, savedvalues, spreadsheet
from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options

needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")
SAVED = 43527  # 2019-03-03


def _rec(kind: int, body: bytes) -> bytes:
    return struct.pack("<HH", kind, len(body)) + body


def _formula(col: int, result: bytes) -> bytes:
    return _rec(0x0006, struct.pack("<HHH", 0, col, 15) + result + bytes(6) + b"\x07\x00\x19\x01\x00\x00\x41\xdd\x00")


BOF = _rec(0x0809, struct.pack("<HH", 0x0600, 0x10) + bytes(12))
ZERO = struct.pack("<d", 0)


def _kinds(data: bytes) -> list[int]:
    return [k for k, _, _ in savedvalues._records(data) if k != savedvalues._UNUSED]


def test_every_kind_of_result_replaces_its_formula_in_place():
    text = _rec(0x0207, b"\x02\x00\x00ok")
    stream = BOF + b"".join([
        _formula(0, struct.pack("<d", SAVED)), _formula(1, ZERO), _formula(2, b"\x00" * 6 + b"\xff\xff") + text,
        _formula(3, b"\x01\x00\x01\x00\x00\x00\xff\xff"), _formula(4, b"\x02\x00\x2a\x00\x00\x00\xff\xff"),
        _formula(5, b"\x03" + b"\x00" * 5 + b"\xff\xff"),
        _formula(6, b"\x00" * 6 + b"\xff\xff") + _rec(0x04BC, bytes(20)) + text, _rec(0x000A, b""),
    ])  # fmt: skip
    after = savedvalues._biff(stream)
    assert len(after) == len(stream)
    assert _kinds(after) == [0x0809, 0x0203, 0x0203, 0x0204, 0x0205, 0x0205, 0x0201, 0x0204, 0x000A]
    assert struct.pack("<HHHd", 0, 0, 15, SAVED) in after and struct.pack("<HHH", 0, 2, 15) + b"\x02\x00\x00ok" in after
    assert struct.pack("<HHH", 0, 3, 15) + b"\x01\x00" in after and struct.pack("<HHH", 0, 4, 15) + b"\x2a\x01" in after


def test_results_nobody_worked_out_are_not_taken_for_saved_ones():
    """Some programs write 0 as the result of every formula."""
    stream = BOF + _formula(0, ZERO) + _formula(1, ZERO)
    assert savedvalues._biff(stream) == stream
    assert savedvalues._biff(BOF + _rec(0x002F, bytes(6)) + _formula(0, struct.pack("<d", 5))).count(b"\x41\xdd\x00") == 1  # encrypted


def test_a_file_that_cannot_be_read_comes_back_as_it_was():
    for ext in ("xls", "xlsb", "ods"):
        assert savedvalues.freeze(b"nonsense", ext) == b"nonsense"


def _xlsb(cells: bytes) -> bytes:
    def rec(kind: int, body: bytes = b"") -> bytes:
        head = bytes([kind]) if kind < 0x80 else bytes([kind & 0x7F | 0x80, kind >> 7])
        return head + bytes([len(body)]) + body

    def text(s: str) -> bytes:
        return struct.pack("<I", len(s)) + s.encode("utf-16-le")

    rels = '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'
    kind = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Override PartName="/xl/workbook.bin" ContentType="application/vnd.ms-excel.sheet.binary.macroEnabled.main"/>'
                   '<Override PartName="/xl/worksheets/sheet1.bin" ContentType="application/vnd.ms-excel.worksheet"/></Types>')  # fmt: skip
        z.writestr("_rels/.rels", rels.format(f'<Relationship Id="r1" Type="{kind}officeDocument" Target="xl/workbook.bin"/>'))
        z.writestr("xl/_rels/workbook.bin.rels", rels.format(f'<Relationship Id="r1" Type="{kind}worksheet" Target="worksheets/sheet1.bin"/>'))
        z.writestr("xl/workbook.bin", rec(131) + rec(143) + rec(156, struct.pack("<II", 0, 1) + text("r1") + text("Data")) + rec(144) + rec(132))
        row = rec(0, struct.pack("<IIH", 0, 0, 300) + bytes(3) + struct.pack("<I", 0))
        z.writestr("xl/worksheets/sheet1.bin", rec(129) + rec(145) + row + cells + rec(146) + rec(130))
    return out.getvalue()


TODAY = struct.pack("<HI", 0, 3) + b"\x41\xdd\x00" + bytes(4)


def _xlsb_cells() -> bytes:
    def cell(kind: int, col: int, body: bytes) -> bytes:
        body = struct.pack("<II", col, 0) + body
        return bytes([kind, len(body)]) + body

    word = struct.pack("<I", 5) + "SAVED".encode("utf-16-le")
    return cell(9, 0, struct.pack("<d", SAVED) + TODAY) + cell(8, 1, word + TODAY) + cell(10, 2, b"\x01" + TODAY)


@needs_soffice
@pytest.mark.parametrize("ext", ["xls", "ods", "xlsb"])
def test_a_saved_date_prints_as_it_was_saved(tmp_path, ext):
    """LibreOffice writes today's date into the file; an older one is put in
    its place, as a file saved then would have it."""
    today = (date.today() - date(1899, 12, 30)).days
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        if ext == "xlsb":
            content = _xlsb(_xlsb_cells())
        else:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.append(["Dated", "=TODAY()", "=B1+30"])
            ws["B1"].number_format = ws["C1"].number_format = "yyyy-mm-dd"
            ws.oddHeader.center.text = "Printed &D at &T"
            convert._write_profile(tmp_path / "profile")
            wb.save(tmp_path / "input.xlsx")
            content = conv._soffice(tmp_path / "input.xlsx", ext, tmp_path).read_bytes()
            if ext == "xls":
                for days in (0, 30):
                    now = struct.pack("<d", today + days)
                    assert content.count(now) == 1
                    content = content.replace(now, struct.pack("<d", SAVED + days))
            else:
                out = io.BytesIO()
                with zipfile.ZipFile(io.BytesIO(content)) as old, zipfile.ZipFile(out, "w") as new:
                    for info in old.infolist():
                        data = old.read(info)
                        if info.filename == "content.xml":
                            for days in (0, 30):
                                day = date.fromordinal(date.today().toordinal() + days).isoformat().encode()
                                data = data.replace(day, date.fromordinal(date(2019, 3, 3).toordinal() + days).isoformat().encode())
                        new.writestr(info, data)
                content = out.getvalue()
        res = conv.convert(Attachment(f"book.{ext}", content, ""))
    assert res.status == "converted", res.reason
    text = spreadsheet.page_text(res.pdf_path)
    if ext == "xlsb":
        assert str(SAVED) in text and "SAVED" in text and "TRUE" in text
    else:
        assert "2019-03-03" in text and "2019-04-02" in text and "Printed [print date] at [print time]" in text
    assert str(date.today().year) not in text and "Added during conversion" not in text


@needs_soffice
def test_a_date_that_was_never_saved_is_warned_about(tmp_path):
    wb = openpyxl.Workbook()  # openpyxl saves formulas without results
    wb.active.append(["Dated", "=TODAY()"])
    out = io.BytesIO()
    wb.save(out)
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        res = conv.convert(Attachment("book.xlsx", out.getvalue(), ""))
    text = " ".join(spreadsheet.page_text(res.pdf_path).split())
    assert re.search("Added during conversion.*formulas for the current date", text)
