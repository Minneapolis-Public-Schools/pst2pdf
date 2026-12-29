"""Slide decks: speaker notes, comments and hidden slides."""

from __future__ import annotations

import io
import os
import shutil
import struct
import zipfile
from datetime import date

import olefile
import pytest
from deckfile import deck, shape

from pst2pdf import convert, presentation
from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options
from pst2pdf.spreadsheet import _parse, page_text

needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice not installed")

DECK = [("SLIDEONE", "NOTEONE say this quietly", 0, "COMMENTONE"), ("SLIDEHIDDEN", "NOTEHIDDEN", 1, ""), ("SLIDETHREE", "", 0, "")]


def test_notes_comments_and_hidden_slides_are_read():
    slides = presentation.read(deck(DECK))
    assert [(s.number, s.hidden, s.notes, s.comments) for s in slides] == [
        (1, False, "NOTEONE say this quietly", [("Ann Lee", "COMMENTONE")]), (2, True, "NOTEHIDDEN", []), (3, False, "", [])]  # fmt: skip
    text = presentation.supplement(slides, 3)
    assert "before this one: slide 2\n" in text and "Slide 1, comment by Ann Lee:\nCOMMENTONE" in text and "Slide 3" not in text


def test_a_plain_deck_gets_no_page_unless_a_slide_is_missing():
    slides = presentation.read(deck([("a", "", 0, ""), ("b", "", 0, "")]))
    assert presentation.supplement(slides, 2) == ""
    assert "2 slides, but 1 pages" in presentation.supplement(slides, 1)


def test_newer_comments_keep_replies_and_their_authors():
    xml = (b'<x:cmLst xmlns:x="u" xmlns:a="v"><x:cm authorId="{1}"><x:replyLst><x:reply authorId="{2}"><x:txBody><a:p><a:r><a:t>answer</a:t>'
           b"</a:r></a:p></x:txBody></x:reply></x:replyLst><x:txBody><a:p><a:r><a:t>question</a:t></a:r></a:p></x:txBody></x:cm></x:cmLst>")  # fmt: skip
    found = _parse(xml, presentation._Comments()).comments
    assert [(a, "".join(t).strip()) for a, t in found] == [("{1}", "question"), ("{2}", "answer")]


def test_the_slide_number_on_a_notes_page_is_not_a_note():
    xml = (b'<p:notes xmlns:p="u" xmlns:a="v"><p:sp><p:ph type="sldNum"/><a:p><a:fld><a:t>7</a:t></a:fld></a:p></p:sp>'
           b'<p:sp><p:ph type="body"/><a:p><a:t>one</a:t></a:p><a:p><a:t>two</a:t></a:p></p:sp><p:sp><a:p><a:t>box</a:t></a:p></p:sp></p:notes>')  # fmt: skip
    assert _parse(xml, presentation._Text()).parts == ["one\ntwo", "box"]


def test_what_cannot_be_read_is_none():
    assert presentation.read(b"not a deck") is None
    assert presentation.read(deck(DECK)[:900]) is None


@pytest.mark.skipif(os.name != "posix", reason="shell script stand-in")
def test_a_deck_that_cannot_be_checked_says_so_on_a_page(tmp_path, monkeypatch):
    from test_convert_attachments import _fake_soffice, _stub_pdf

    monkeypatch.setattr(convert, "RENDER_IN_PROCESSES", False)
    stub = _stub_pdf(tmp_path / "stub.pdf")
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        conv._confine = False  # the stand-in reads a file outside its folder
        conv.soffice = str(_fake_soffice(tmp_path, (
            'while [ $# -gt 1 ]; do case "$1" in --outdir) out="$2";; --convert-to) to="$2";; esac; shift; done\n'
            f'case "$to" in pdf*) cp \'{stub}\' "$out/input.pdf";; *) exit 1;; esac\n'
        )))  # fmt: skip
        res = conv.convert(Attachment("old.ppt", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, ""))
    assert res.status == "converted"
    assert "could not be checked for speaker notes" in " ".join(page_text(res.pdf_path).split())


@needs_soffice
@pytest.mark.parametrize("ext", ["pptx", "ppt", "odp"])
def test_real_decks_show_everything(tmp_path, ext):
    content = deck(DECK)
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        if ext != "pptx":
            convert._write_profile(tmp_path / "profile")
            (tmp_path / "input.pptx").write_bytes(content)
            content = conv._soffice(tmp_path / "input.pptx", ext, tmp_path).read_bytes()
        res = conv.convert(Attachment(f"deck.{ext}", content, ""))
    assert res.status == "converted", res.reason
    pages, _, added = page_text(res.pdf_path).partition("Added during conversion to PDF.")
    assert res.page_count == 4 and all(s in pages for s in ("SLIDEONE", "SLIDEHIDDEN", "SLIDETHREE"))
    assert "NOTE" not in pages and "slides, but" not in added
    assert all(s in added for s in ("one: slide 2", "NOTEONE say this quietly", "NOTEHIDDEN", "Ann Lee", "COMMENTONE"))


def _dated(where: str, saved: str = "3/3/2019") -> bytes:
    """Three slides. The second has an automatic date in a text box or its
    footer, or the master shows one on all of them."""
    field = f'<a:fld id="{{B5D1C2A0-0000-4000-8000-000000000001}}" type="datetime1"><a:rPr lang="en-US"/><a:pPr/><a:t>{saved}</a:t></a:fld>'
    ph = '<p:ph type="dt" sz="half" idx="10"/>' if where == "footer" else ""
    box = shape("DATE", ph, 9, 5000000).replace('<a:r><a:rPr lang="en-US"/><a:t>DATE</a:t></a:r>', field)
    part = "ppt/slideMasters/slideMaster1.xml" if where == "master" else "ppt/slides/slide2.xml"
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(deck([(t, "", 0, "") for t in ("ONE", "TWO", "THREE")]))) as old, zipfile.ZipFile(out, "w") as new:
        for info in old.infolist():
            data = old.read(info).decode()
            new.writestr(info, data.replace("</p:spTree>", box + "</p:spTree>") if info.filename == part else data)
    return out.getvalue()


WHERE = pytest.mark.parametrize("where", ["box", "footer", "master"])


@WHERE
def test_an_automatic_date_becomes_its_saved_text(where):
    content = _dated(where)
    on = [1, 2, 3] if where == "master" else [2]
    assert [s.number for s in presentation.read(content) if s.dated] == on
    frozen = presentation.freeze(content)
    assert not any(s.dated for s in presentation.read(frozen))
    with zipfile.ZipFile(io.BytesIO(frozen)) as z:
        part = z.read("ppt/slideMasters/slideMaster1.xml" if where == "master" else "ppt/slides/slide2.xml").decode()
    assert '<a:r><a:rPr lang="en-US"/><a:t>3/3/2019</a:t></a:r>' in part and "fld" not in part
    assert presentation.freeze(frozen) is frozen


def test_a_date_with_no_saved_text_stays_and_is_warned_about():
    content = _dated("box", " ")
    assert presentation.freeze(content) is content
    assert "Slide 2 has an automatic date" in presentation.supplement(presentation.read(content), 3)
    assert presentation.freeze(b"not a deck") == b"not a deck"


def _as_powerpoint(ppt: bytes, how: str) -> bytes:
    """LibreOffice writes an automatic date into a .ppt as plain text. This
    puts what PowerPoint writes in its place, in the same number of bytes."""
    typed = date.today().strftime("%m/%d/%Y").encode("utf-16-le")
    typed = struct.pack("<HHI", 0, 0x0FA0, len(typed)) + typed
    with olefile.OleFileIO(io.BytesIO(ppt)) as ole:
        data = ole.openstream("PowerPoint Document").read()
        assert data.count(typed) == 1
        if how == "field":
            mark = struct.pack("<HHI", 0, 0x0FA0, 4) + "* ".encode("utf-16-le") + struct.pack("<HHIIBBBB", 0, 0x0FF7, 8, 0, 0, 0, 0, 0)
            data = data.replace(typed, mark)
        else:  # the slide's footer is set to today's date
            at = data.index(struct.pack("<HHI", 0, 0x0FDA, 4), data.index(typed) - 2000)
            data = data[: at + 10] + b"\x03" + data[at + 11 :]
        ole.write_stream("PowerPoint Document", data)
        return ole.fp.getvalue()


@needs_soffice
@pytest.mark.parametrize("ext, where", [("pptx", "box"), ("pptx", "footer"), ("pptx", "master"), ("odp", "box"), ("odp", "master"),
                                        ("ppt", "field"), ("ppt", "setting"), ("ppt", "typed")])  # fmt: skip
def test_real_decks_keep_the_date_or_warn(tmp_path, ext, where):
    content = _dated(where)
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        if ext != "pptx":
            convert._write_profile(tmp_path / "profile")
            (tmp_path / "input.pptx").write_bytes(content)
            content = conv._soffice(tmp_path / "input.pptx", ext, tmp_path).read_bytes()
        if where in ("field", "setting"):
            content = _as_powerpoint(content, where)
        res = conv.convert(Attachment(f"deck.{ext}", content, ""))
    pages, _, added = page_text(res.pdf_path).partition("Added during conversion to PDF.")
    print(ext, where, repr(pages), repr(added))
    if ext == "pptx":
        assert pages.count("3/3/2019") == (3 if where == "master" else 1) and not added
        assert str(date.today().year) not in pages
    elif where == "typed":  # nothing automatic about it
        assert not added
    else:
        wanted = {"box": "Slide 2 has an automatic date", "master": "Slides 1–3 have an automatic date"}
        assert wanted.get(where, "This presentation has automatic dates") in " ".join(added.split())


def test_a_ppt_that_cannot_be_read_is_warned_about():
    assert presentation.ppt_has_dates(b"nonsense")
    assert "has automatic dates" in presentation.supplement(presentation.read(deck(DECK)), 3, True)
