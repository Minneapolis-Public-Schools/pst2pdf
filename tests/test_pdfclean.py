"""What a PDF's pages carry but do not show is taken out (pdfclean.py)."""

from __future__ import annotations

import io
import random
import shutil
import time
import zipfile

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject as N, NumberObject, TextStringObject,
)

from pst2pdf import pdfclean
from pst2pdf.convert import sanitize_pdf


def _stream(data: bytes, **keys):
    s = DecodedStreamObject()
    s.set_data(data)
    for k, v in keys.items():
        s[N("/" + k)] = v
    return s


def _d(**items):
    return DictionaryObject({N("/" + k): v for k, v in items.items()})


def _nums(*values):
    return ArrayObject(FloatObject(v) for v in values)


class Doc:
    def __init__(self) -> None:
        self.w = PdfWriter()
        self.font = self.w._add_object(_d(Type=N("/Font"), Subtype=N("/Type1"), BaseFont=N("/Helvetica")))

    def image(self, data: bytes, size, flt: str | None = None, space="/DeviceRGB", **keys):
        img = _stream(data, Type=N("/XObject"), Subtype=N("/Image"), Width=NumberObject(size[0]), Height=NumberObject(size[1]),
                      ColorSpace=N(space), BitsPerComponent=NumberObject(8), **keys)
        if flt:
            img[N("/Filter")] = N(flt)
        return self.w._add_object(img)

    def form(self, data: bytes, resources=None, **keys):
        form = _stream(data, Type=N("/XObject"), Subtype=N("/Form"), BBox=_nums(0, 0, 612, 792), **keys)
        if resources is not None:
            form[N("/Resources")] = resources
        return self.w._add_object(form)

    def page(self, content: bytes, **resources):
        page = self.w.add_blank_page(612, 792)
        page[N("/Resources")] = _d(Font=_d(F1=self.font), **resources)
        page[N("/Contents")] = self.w._add_object(_stream(content))
        return page

    def bytes(self) -> bytes:
        buf = io.BytesIO()
        self.w.write(buf)
        return buf.getvalue()


def _clean(doc: Doc, tmp_path, **kw):
    out = tmp_path / "clean.pdf"
    stats = sanitize_pdf(doc.bytes(), out, **kw)
    return PdfReader(str(out)), stats


def _everything(reader: PdfReader) -> str:
    """Every object of the file, decoded, reachable from a page or not."""
    text = []
    for number in range(1, int(reader.trailer["/Size"])):
        obj = reader.get_object(number)
        text.append(repr(dict(obj)) if isinstance(obj, dict) else repr(obj))
        if hasattr(obj, "get_data"):
            text.append(obj.get_data().decode("latin-1"))
    return "\n".join(text)


def _text(name: bytes) -> bytes:
    return b"BT /F1 12 Tf 72 600 Td (" + name + b") Tj ET"


def test_nothing_hidden_survives_and_everything_shown_does(tmp_path):
    d = Doc()
    other = d.image(b"\0" * 3 + b" LEAK-ALTERNATE", (1, 1))
    img = d.image(b"\xff\0\0", (1, 1), Alternates=ArrayObject([_d(Image=other)]))
    fonts = _d(Font=_d(F1=d.font))
    drawn = d.form(_text(b"SHOWN-FORM"), fonts, **{"PTEX.FileName": TextStringObject("/home/LEAK-PATH/a.pdf"),
                                                 "PTEX.InfoDict": _d(Author=TextStringObject("LEAK-AUTHOR"))})
    layer = d.w._add_object(_d(Type=N("/OCG"), Name=TextStringObject("LEAK-LAYER")))
    d.page(
        b"/Span <</ActualText (LEAK-ACTUAL \\) (nested) >>)>> BDC " + _text(b"SHOWN-SPAN") + b" EMC\n"
        b"/Figure <</Alt (LEAK-ALT) /MCID 3>> BDC q 50 0 0 50 72 500 cm /Im Do Q EMC\n"
        b"/F#6d Do /OC /MC0 BDC " + _text(b"SHOWN-LAYER 100% (sure)") + b" EMC % LEAK-COMMENT (\n"
        b"/Note <</E (LEAK-E)>> DP " + _text(b"SHOWN-LAST"),
        XObject=_d(Im=img, Fm=drawn, Un=d.form(_text(b"LEAK-UNDRAWN"), fonts)),
        Properties=_d(MC0=layer, MC1=_d(ActualText=TextStringObject("LEAK-PROPERTY"))),
        Vendor=_d(Note=TextStringObject("LEAK-VENDOR")),
    )
    reader, stats = _clean(d, tmp_path)
    assert "LEAK" not in _everything(reader)
    assert stats["unchecked"] == 0
    shown = reader.pages[0].extract_text()
    for text in ("SHOWN-SPAN", "SHOWN-FORM", "SHOWN-LAYER 100% (sure)", "SHOWN-LAST"):
        assert text in shown
    assert len(reader.pages[0].images) == 1


def test_a_form_without_resources_keeps_what_it_draws(tmp_path):
    d = Doc()
    inner = d.form(_text(b"INNER"), _d(Font=_d(F1=d.font)))
    d.page(b"/Outer Do", XObject=_d(Inner=inner, Outer=d.form(b"/Inner Do"), Unused=d.form(b"% LEAK")))
    reader, _ = _clean(d, tmp_path)
    assert b"INNER" in reader.pages[0]["/Resources"]["/XObject"]["/Inner"].get_object().get_data()
    assert set(reader.pages[0]["/Resources"]["/XObject"]) == {"/Inner", "/Outer"}


def test_pages_sharing_one_list_each_keep_only_their_own(tmp_path):
    d = Doc()
    pages = [d.page(b"/A Do"), d.page(b"/B Do")]
    shared = d.w._add_object(_d(XObject=_d(A=d.image(b"abc", (1, 1)), B=d.image(b"def", (1, 1)), C=d.image(b"LEAK-C", (1, 1)))))
    for page in pages:
        page[N("/Resources")] = shared
    reader, _ = _clean(d, tmp_path)
    assert [set(p["/Resources"]["/XObject"]) for p in reader.pages] == [{"/A"}, {"/B"}]
    assert "LEAK" not in _everything(reader)


def test_a_picture_called_b_is_not_lost(tmp_path):
    """/B is a page's article beads, and a name any file may give a picture."""
    d = Doc()
    page = d.page(b"/B Do", XObject=_d(B=d.image(b"abc", (1, 1))))
    page[N("/B")] = ArrayObject([_d(T=TextStringObject("LEAK-BEAD"))])
    reader, _ = _clean(d, tmp_path)
    assert "/B" in reader.pages[0]["/Resources"]["/XObject"] and "/B" not in reader.pages[0]
    assert "LEAK" not in _everything(reader)


def test_a_form_that_draws_itself_does_not_hang(tmp_path):
    d = Doc()
    form = d.form(b"/Me Do")
    form.get_object()[N("/Resources")] = _d(XObject=_d(Me=form))
    d.page(b"/Me Do", XObject=_d(Me=form))
    _, stats = _clean(d, tmp_path, crop_images=True)
    assert stats["pages"] == 1


def test_instructions_that_do_not_parse_are_kept(tmp_path):
    d = Doc()
    d.page(_text(b"KEPT") + b" (never closed", XObject=_d(A=d.image(b"abc", (1, 1))))
    reader, stats = _clean(d, tmp_path)
    assert stats["unchecked"] == 1
    assert b"KEPT" in reader.pages[0]["/Contents"].get_object().get_data()
    assert "/A" in reader.pages[0]["/Resources"]["/XObject"]


def test_inline_images_are_not_read_as_instructions():
    data = b"q BI /W 4 /H 2 /BPC 8 /CS /G ID \x01(% \x00EI\xffx EI Q /Span <</Alt (x)>> BDC EMC"
    clean, names = pdfclean.strip_hidden(data)
    assert clean == data.replace(b"/Span <</Alt (x)>> BDC", b"/Span BMC")
    assert "/G" in names


@pytest.mark.parametrize("bad", [b"(" + b"a" * 200_000, b"(" + b"\\(" * 100_000, b"<" * 200_000, b"/" * 200_000, b"(" * 200_000,
                                 b"BI ID " + b" EI\xff" * 50_000])
def test_hostile_instructions_do_not_stall(bad):
    start = time.monotonic()
    try:
        pdfclean.strip_hidden(bad)
    except pdfclean.Unreadable:
        pass
    assert time.monotonic() - start < 5


# --- pictures --------------------------------------------------------------------------


def _photo(size=(320, 240), **save) -> bytes:
    rnd = random.Random(1)
    im = Image.effect_noise(size, 40).convert("RGB")
    im.paste((200, 30, 30), (rnd.randrange(50), 20, 100, 100))
    buf = io.BytesIO()
    im.save(buf, "JPEG", **save)
    return buf.getvalue()


@pytest.mark.parametrize("progressive", [False, True])
def test_jpeg_metadata_goes_and_the_picture_does_not_change(progressive):
    exif = Image.Exif()
    exif[0x013B] = "LEAK-ARTIST"
    data = _photo(exif=exif, comment=b"LEAK-COMMENT", progressive=progressive)
    second = _photo((64, 64), comment=b"LEAK-SECOND")
    clean = pdfclean.strip_jpeg(data + second)
    assert b"LEAK" in data and b"LEAK" not in clean
    assert clean.endswith(b"\xff\xd9") and pdfclean.strip_jpeg(clean) == clean
    assert Image.open(io.BytesIO(clean)).tobytes() == Image.open(io.BytesIO(data)).tobytes()


def test_a_jpeg_that_does_not_parse_or_is_cut_short_is_kept():
    data = _photo()
    assert pdfclean.strip_jpeg(b"not a jpeg") == b"not a jpeg"
    assert pdfclean.strip_jpeg(data[:4] + b"\xff\xff") == data[:4] + b"\xff\xff"
    cut = pdfclean.strip_jpeg(data[: len(data) // 2])
    assert cut.endswith(data[len(data) // 2 - 50 : len(data) // 2])


def test_photo_metadata_in_an_attached_pdf_is_removed(tmp_path):
    d = Doc()
    d.page(b"q 100 0 0 100 0 0 cm /Im Do Q", XObject=_d(Im=d.image(_photo(comment=b"LEAK-GPS"), (320, 240), "/DCTDecode")))
    reader, _ = _clean(d, tmp_path)
    assert b"LEAK" not in reader.pages[0]["/Resources"]["/XObject"]["/Im"].get_object()._data


def _picture(reader, name="/Im") -> Image.Image:
    obj = reader.pages[0]["/Resources"]["/XObject"][name].get_object()
    size = int(obj["/Width"]), int(obj["/Height"])
    if obj.get("/Filter") == "/DCTDecode":
        return Image.open(io.BytesIO(obj._data)).convert("RGB")
    return Image.frombytes("RGB", size, obj.get_data())


def _two_halves(size=(160, 160)) -> Image.Image:
    im = Image.new("RGB", size, (0, 0, 255))  # the top half shows
    im.paste((255, 0, 0), (0, size[1] // 2, size[0], size[1]))  # the bottom half was cropped off
    return im


def _pixels(im: Image.Image):
    data = im.convert("RGB").tobytes()
    return zip(data[::3], data[1::3], data[2::3])


def _red(im: Image.Image) -> int:
    return sum(1 for r, g, b in _pixels(im) if r > 150 and g < 100 and b < 100)


CROPPED = b"q 100 180 80 40 re W* n q 80 0 0 80 100 140 cm /Im Do Q Q"  # shows y 180 to 220 of 140 to 220


@pytest.mark.parametrize("jpeg", [True, False])
def test_the_cropped_off_part_of_a_picture_is_painted_over(tmp_path, jpeg):
    im = _two_halves()
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95)
    d = Doc()
    d.page(CROPPED, XObject=_d(Im=d.image(buf.getvalue(), im.size, "/DCTDecode") if jpeg else d.image(im.tobytes(), im.size)))
    reader, stats = _clean(d, tmp_path, crop_images=True)
    got = _picture(reader)
    assert stats["uncropped"] == 0
    assert _red(im) == 12_800 and _red(got) <= 160 * 3  # at most the spare row at the crop line
    before = Image.open(io.BytesIO(buf.getvalue())) if jpeg else im
    top = (0, 0, 160, 64)
    assert max(abs(a - b) for a, b in zip(got.crop(top).tobytes(), before.crop(top).tobytes())) <= 2


def test_a_picture_that_shows_in_full_elsewhere_is_kept_whole(tmp_path):
    im = _two_halves()
    d = Doc()
    d.page(CROPPED + b" q 80 0 0 80 300 300 cm /Im Do Q", XObject=_d(Im=d.image(im.tobytes(), im.size)))
    reader, _ = _clean(d, tmp_path, crop_images=True)
    assert _picture(reader).tobytes() == im.tobytes()


def test_an_attached_pdf_keeps_its_pictures_whole(tmp_path):
    im = _two_halves()
    d = Doc()
    d.page(CROPPED, XObject=_d(Im=d.image(im.tobytes(), im.size)))
    reader, _ = _clean(d, tmp_path)
    assert _picture(reader).tobytes() == im.tobytes()


def test_a_turned_picture_loses_only_what_is_out_of_view(tmp_path):
    """Turned a quarter: the picture's bottom half is to the right."""
    im = _two_halves()
    d = Doc()
    d.page(b"q 100 100 40 80 re W n q 0 80 -80 0 180 100 cm /Im Do Q Q", XObject=_d(Im=d.image(im.tobytes(), im.size)))
    reader, _ = _clean(d, tmp_path, crop_images=True)
    got = _picture(reader)
    top, bottom = got.crop((0, 0, 160, 78)), got.crop((0, 82, 160, 160))
    kept, gone = (top, bottom) if _red(bottom) == 0 else (bottom, top)
    assert set(_pixels(gone)) == {(255, 255, 255)}
    assert kept.tobytes() == im.crop((0, 0, 160, 78) if kept is top else (0, 82, 160, 160)).tobytes()


def test_the_outline_in_a_pictures_mask_goes_too(tmp_path):
    im = _two_halves()
    d = Doc()
    mask = d.image(b"\x80" * (160 * 160), im.size, space="/DeviceGray")
    d.page(CROPPED, XObject=_d(Im=d.image(im.tobytes(), im.size, SMask=mask)))
    reader, _ = _clean(d, tmp_path, crop_images=True)
    data = reader.pages[0]["/Resources"]["/XObject"]["/Im"]["/SMask"].get_object().get_data()
    assert data[: 160 * 80] == b"\x80" * (160 * 80) and not any(data[160 * 82 :])


def test_an_oval_clip_counts_as_the_box_around_it(tmp_path):
    im = _two_halves()
    d = Doc()
    d.page(b"q 100 140 m 100 230 180 230 180 140 c h W n q 80 0 0 80 100 140 cm /Im Do Q Q", XObject=_d(Im=d.image(im.tobytes(), im.size)))
    reader, _ = _clean(d, tmp_path, crop_images=True)
    assert _picture(reader).tobytes() == im.tobytes()


def _docx_with_a_cropped_picture(png: bytes) -> bytes:
    """A Word file showing the top half of *png*."""
    ns = "http://schemas.openxmlformats.org"
    rels, main = f"{ns}/officeDocument/2006/relationships", f"{ns}/drawingml/2006/main"
    head = '<?xml version="1.0"?>'
    size = 'cx="3600000" cy="1800000"'
    parts = {
        "[Content_Types].xml": f'{head}<Types xmlns="{ns}/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": f'{head}<Relationships xmlns="{ns}/package/2006/relationships">'
        f'<Relationship Id="r1" Type="{rels}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/_rels/document.xml.rels": f'{head}<Relationships xmlns="{ns}/package/2006/relationships">'
        f'<Relationship Id="r2" Type="{rels}/image" Target="media/i.png"/></Relationships>',
        "word/document.xml": f'{head}<w:document xmlns:w="{ns}/wordprocessingml/2006/main" xmlns:r="{rels}" xmlns:a="{main}" '
        f'xmlns:pic="{ns}/drawingml/2006/picture" xmlns:wp="{ns}/drawingml/2006/wordprocessingDrawing"><w:body><w:p><w:r><w:drawing>'
        f'<wp:inline><wp:extent {size}/><wp:docPr id="1" name="p"/><a:graphic><a:graphicData uri="{ns}/drawingml/2006/picture">'
        '<pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="r2"/><a:srcRect b="50000"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext {size}/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p></w:body></w:document>",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in parts.items():
            zf.writestr(name, text)
        zf.writestr("word/media/i.png", png)
    return buf.getvalue()


@pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice is needed")
def test_a_picture_cropped_in_a_document_loses_the_rest(tmp_path):
    """The leak itself: LibreOffice writes the whole picture, clipped."""
    from pst2pdf.convert import Converter
    from pst2pdf.model import Attachment, Options

    buf = io.BytesIO()
    _two_halves((400, 400)).save(buf, "PNG")
    with Converter(tmp_path / "work", Options(request_id="R", jobs=1)) as converter:
        res = converter.convert(Attachment("memo.docx", _docx_with_a_cropped_picture(buf.getvalue()), ""))
    assert res.status == "converted", res.reason
    (picture,) = PdfReader(str(res.pdf_path)).pages[0].images
    assert picture.image.width == picture.image.height  # still the whole picture, so there was something to paint over
    assert _red(picture.image) <= picture.image.width * 3
