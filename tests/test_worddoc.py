"""Word documents: comments, hidden text, tracked changes and saved dates."""

from __future__ import annotations

import io
import os
import shutil
import zipfile

import pytest
import wordfile as wf

from pst2pdf import convert, worddoc
from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options
from pst2pdf.spreadsheet import page_text

needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")


def _body(document) -> str:
    with zipfile.ZipFile(io.BytesIO(document.content)) as zf:
        return zf.read("word/document.xml").decode()


def test_everything_a_page_leaves_out_is_collected():
    document = worddoc.prepare(wf.build())
    (comment,) = document.comments
    assert (comment.author, comment.text.strip(), comment.anchor) == ("Ann Lee", "COMMENTTEXT", "Commented sentence.")
    assert document.hidden == ["HIDDENTEXT", "HIDDENPARA"] and document.white == ["WHITETEXT"]
    assert [(c.kind, c.text) for c in document.changes] == [("del", "DELETEDSUM"), ("ins", "INSERTEDSUM"), ("moveTo", "MOVEDTEXT")]
    assert "Deleted by Ann Lee on March 1, 2019, 00:00:\nDELETEDSUM" in worddoc.supplement(document)


def test_saved_dates_and_file_names_replace_their_fields():
    simple = f'<w:fldSimple w:instr=" DATE ">{wf.r("April 4, 2018")}</w:fldSimple>'
    page = wf.fld("PAGE", "7")
    document = worddoc.prepare(wf.build([wf.para(wf.fld("DATE", "March 3, 2019") + simple + page)]))
    out = _body(document)
    assert "March 3, 2019" in out and "April 4, 2018" in out and "DATE" not in out and "fldSimple" not in out
    assert out.count("fldChar ") == 3 and " PAGE " in out  # page numbers still follow the pages
    assert document.dated and not document.recalculated


def test_a_date_with_no_saved_result_is_warned_about():
    document = worddoc.prepare(wf.build([wf.para(wf.fld("DATE", ""))]))
    assert document.recalculated and "automatic date" in worddoc.supplement(document)


def test_a_plain_document_is_left_alone():
    document = worddoc.prepare(wf.build([wf.para(wf.r("just text"))]))
    document.comments.clear()  # the fixture's comment part
    assert document.content == b"" and worddoc.supplement(document) == ""


def test_hidden_and_white_come_from_styles_and_shading_counts():
    styles = ('<w:style w:type="character" w:styleId="Base"><w:rPr><w:vanish/></w:rPr></w:style>'
              '<w:style w:type="character" w:styleId="Child"><w:basedOn w:val="Base"/></w:style>'
              '<w:style w:type="paragraph" w:styleId="Pale"><w:rPr><w:color w:val="FFFFFF"/></w:rPr></w:style>')  # fmt: skip
    cell = '<w:tbl><w:tr><w:tc><w:tcPr><w:shd w:val="clear" w:fill="000080"/></w:tcPr>{}</w:tc></w:tr></w:tbl>'
    document = worddoc.prepare(wf.build([
        wf.para(wf.r("by style", '<w:rStyle w:val="Child"/>') + wf.r("shown", '<w:rStyle w:val="Child"/><w:vanish w:val="0"/>')),
        wf.para(wf.r("pale"), '<w:pStyle w:val="Pale"/>'),
        cell.format(wf.para(wf.r("table heading", '<w:color w:val="FFFFFF"/>'))),
    ], styles=styles))  # fmt: skip
    assert document.hidden == ["by style"] and document.white == ["pale"]


def test_what_cannot_be_read_is_none():
    assert worddoc.prepare(b"not a document") is None
    assert worddoc.prepare(wf.build()[:900]) is None


@pytest.mark.skipif(os.name != "posix", reason="shell script stand-in")
def test_a_document_that_cannot_be_checked_says_so_on_a_page(tmp_path, monkeypatch):
    from test_convert_attachments import _fake_soffice, _stub_pdf

    monkeypatch.setattr(convert, "RENDER_IN_PROCESSES", False)
    stub = _stub_pdf(tmp_path / "stub.pdf")
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        conv._confine = False  # the stand-in reads a file outside its folder
        conv.soffice = str(_fake_soffice(tmp_path, (
            'while [ $# -gt 1 ]; do case "$1" in --outdir) out="$2";; --convert-to) to="$2";; esac; shift; done\n'
            f'[ "$to" = pdf ] || exit 1\ncp \'{stub}\' "$out/input.pdf"\n'
        )))  # fmt: skip
        res = conv.convert(Attachment("old.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, ""))
    assert res.status == "converted"
    assert "could not be checked for comments" in " ".join(page_text(res.pdf_path).split())


@needs_soffice
@pytest.mark.parametrize("ext", ["docx", "doc", "odt", "rtf"])
def test_real_documents_show_everything(tmp_path, ext):
    # The document asks for its tracked changes not to be shown.
    content = wf.build(settings='<w:revisionView w:markup="0" w:insDel="0"/>')
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        if ext != "docx":
            convert._write_profile(tmp_path / "profile")
            (tmp_path / "input.docx").write_bytes(content)
            content = conv._soffice(tmp_path / "input.docx", ext, tmp_path).read_bytes()
        res = conv.convert(Attachment(f"letter.{ext}", content, ""))
    assert res.status == "converted", res.reason
    pages, _, added = " ".join(page_text(res.pdf_path).split()).partition("Added during conversion to PDF.")
    for text in ("COMMENTTEXT", "about “Commented sentence.”", "HIDDENTEXT", "HIDDENPARA", "Deleted by Ann Lee on March 1, 2019", "DELETEDSUM"):
        assert text in added, text
    if ext == "docx":
        assert "DELETEDSUM" in pages and "Dated March 3, 2019" in pages and "Settlement draft.docx" in pages
        assert "automatic date" not in added
    else:
        assert "automatic date" in added
