"""Notes, stamps, markup and attached files on a PDF someone sent."""

from __future__ import annotations

import io

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject, NumberObject, TextStringObject
from reportlab.pdfgen import canvas

from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options
from pst2pdf.spreadsheet import page_text

N, T = NameObject, TextStringObject


def _pdf(*annots, files=()) -> bytes:
    """One page reading "Pay the invoice", with *annots*: (subtype, text drawn
    on the page or None, other keys)."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792))
    c.drawString(72, 700, "Pay the invoice")
    c.save()
    writer = PdfWriter(clone_from=io.BytesIO(buf.getvalue()))
    page = writer.pages[0]
    font = DictionaryObject({N("/Type"): N("/Font"), N("/Subtype"): N("/Type1"), N("/BaseFont"): N("/Helvetica")})
    refs = ArrayObject()
    for i, (kind, look, extra) in enumerate(annots):
        annot = DictionaryObject({N("/Type"): N("/Annot"), N("/Subtype"): N(kind)})
        y = 690 if kind == "/Highlight" else 600 - 40 * i
        annot[N("/Rect")] = ArrayObject(map(FloatObject, (70, y, 270, y + 25)))
        if look is not None:
            form = DecodedStreamObject()
            form.set_data(look if isinstance(look, bytes) else f"BT /F1 12 Tf 2 5 Td ({look}) Tj ET".encode())
            form.update({
                N("/Type"): N("/XObject"), N("/Subtype"): N("/Form"), N("/BBox"): ArrayObject(map(NumberObject, (0, 0, 200, 25))),
                N("/Resources"): DictionaryObject({N("/Font"): DictionaryObject({N("/F1"): font})}),
            })  # fmt: skip
            annot[N("/AP")] = DictionaryObject({N("/N"): writer._add_object(form)})
        annot.update({N(k): v for k, v in extra.items()})
        refs.append(writer._add_object(annot))
    if refs:
        page[N("/Annots")] = refs
    for name in files:
        writer.add_attachment(name, b"inner secret bytes")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _convert(tmp_path, content: bytes):
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        res = conv.convert(Attachment("sent.pdf", content, "application/pdf"))
    assert res.status == "passthrough", res.reason
    pages, _, added = page_text(res.pdf_path).partition("Added during conversion.")
    assert all("/Annots" not in p for p in PdfReader(str(res.pdf_path)).pages)
    return res, " ".join(pages.split()), " ".join(added.split())


def test_what_a_pdf_shows_is_on_the_page_and_the_rest_is_listed(tmp_path):
    ann = {"/T": T("Ann Lee"), "/CreationDate": T("D:20250301091500-06'00'")}
    res, pages, added = _convert(tmp_path, _pdf(
        ("/Stamp", "APPROVED", {}),
        ("/FreeText", "TYPEDNOTE", {"/Contents": T("TYPEDNOTE")}),
        ("/Text", None, {"/Contents": T("Do not pay this yet"), **ann}),
        ("/Stamp", None, {"/Name": N("/NotApproved")}),
        ("/Text", "x", {"/Contents": T("HIDDENNOTE"), "/F": NumberObject(2)}),
        ("/Redact", b"1 0 0 RG 0 0 200 25 re S", {}),
        ("/Widget", None, {"/FT": N("/Tx"), "/T": T("Total"), "/V": T("$5,000")}),
        ("/Link", None, {"/Contents": T("LINKTEXT")}),
        ("/Popup", None, {"/Contents": T("POPUPTEXT")}),
        files=["budget.xlsx"],
    ))  # fmt: skip
    assert res.page_count == 2
    assert "APPROVED" in pages and "TYPEDNOTE" in pages and "TYPEDNOTE" not in added
    assert "HIDDENNOTE" not in pages and "note, hidden: HIDDENNOTE" in added
    assert "Page 1, note by Ann Lee on 2025-03-01 09:15, not shown on the page: Do not pay this yet" in added
    assert "stamp, not shown on the page: Not Approved" in added and "marked for redaction, which was never applied" in added
    assert "form field “Total”: $5,000" in added and "budget.xlsx" in added
    assert "LINKTEXT" not in added and "POPUPTEXT" not in added
    assert b"inner secret bytes" not in res.pdf_path.read_bytes()


def test_a_highlight_never_covers_the_words(tmp_path):
    import pypdfium2

    # An opaque box, as some programs write it.
    look = b"1 1 0 rg 0 0 200 25 re f"
    res, pages, added = _convert(tmp_path, _pdf(("/Highlight", look, {"/Contents": T("why this?")})))
    assert "highlight: why this?" in added
    image = pypdfium2.PdfDocument(str(res.pdf_path))[0].render(scale=2).to_pil().convert("RGB")
    colors = [image.getpixel((x, y)) for x in range(142, 330) for y in range(160, 200)]
    assert (255, 255, 0) in colors and any(sum(c) < 120 for c in colors)  # yellow, with dark letters on it


@pytest.mark.parametrize("annots", [(), (("/Link", None, {}),), (("/Stamp", "PAID", {}),)])
def test_no_page_is_added_when_nothing_is_missing(tmp_path, annots):
    res, _, added = _convert(tmp_path, _pdf(*annots))
    assert res.page_count == 1 and added == ""


def test_an_annotation_that_cannot_be_read_is_mentioned(tmp_path):
    _, _, added = _convert(tmp_path, _pdf(("/Text", None, {"/Contents": T("a"), "/F": T("nonsense")}),))
    assert "an annotation that could not be read" in added
