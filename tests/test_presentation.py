"""Slide decks: speaker notes, comments and hidden slides."""

from __future__ import annotations

import os
import shutil

import pytest
from deckfile import deck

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
