"""The message list (messagelist.py) and the record of the archive's hash."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from pst2pdf import build, cli, extract, parse, render, report
from pst2pdf.model import SourceFile

from conftest import make_message, write_eml
from test_volumes import _failing_render, _options, _tree, fake_render, recorded_render  # noqa: F401 - fixtures


def _rows(out: Path) -> list[dict]:
    with (out / report.MESSAGE_LIST_NAME).open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _run(tmp_path, **options):
    out = tmp_path / "out"
    return cli.build_volumes(tmp_path / "extract", out, _options(**options), tmp_path / "work"), out


def test_every_message_is_listed_with_the_pages_it_is_on(tmp_path, fake_render):  # noqa: F811
    _tree(tmp_path / "extract")
    stats, out = _run(tmp_path)
    *rows, contact = _rows(out)
    assert contact["type"] == "Contact" and contact["status"] == "NOT IN THE VOLUMES: contacts are not converted"
    assert [r["subject"] for r in rows] == ["Budget", "Re: Budget", "Lunch?"]
    assert {r["status"] for r in rows} == {"In the volumes"} and stats["messages_missing"] == 0
    first, second, undated = rows
    assert first["message_id"] == "a@example.com" and first["copies"] == "2"
    assert set(first["folders"].split("; ")) == {"Inbox", "Sent Items"}
    assert first["from"] == "Alice Example <alice@example.com>" and first["to"] == "Bob Example <bob@example.com>"
    assert undated["date"] == "" and undated["attachments"] == "0" and undated["attachment_details"] == ""
    assert second["attachment_details"].endswith("the same file as in message 1, shown there")

    # The page numbers are the ones printed on the pages.
    pages = PdfReader(str(out / "Volume 01 of 01.pdf"))
    for row in rows:
        at = int(row["volume_page"]) - 1
        assert row["volume"] == "Volume 01 of 01.pdf"
        assert row["first_page"] in pages.pages[at].extract_text()
        assert row["last_page"] in pages.pages[at + int(row["pages"]) - 1].extract_text()
    assert int(rows[-1]["volume_page"]) + int(rows[-1]["pages"]) - 1 == len(pages.pages)


def test_no_page_number_is_given_when_none_is_printed(tmp_path, fake_render):  # noqa: F811
    _tree(tmp_path / "extract")
    _, out = _run(tmp_path, stamp_bates=False)
    for row in _rows(out)[:-1]:  # the last is the contact
        assert row["first_page"] == row["last_page"] == "" and row["volume_page"]
        assert "T-0" not in row["attachment_details"]


def test_a_message_that_is_not_in_the_volumes_says_so(tmp_path, monkeypatch, recorded_render):  # noqa: F811
    _tree(tmp_path / "extract")
    (tmp_path / "extract" / "Inbox" / "9.eml").write_text("Subject: broken\n\nx")
    real = parse.parse_eml

    def parse_eml(path, folder=""):
        if path.name == "9.eml":
            raise ValueError("bad\nheader")
        return real(path, folder=folder)

    monkeypatch.setattr(parse, "parse_eml", parse_eml)
    shown = render.render_pdf

    def render_pdf(html, out_path):
        if "Lunch?" in html and 'class="body"' in html:
            raise RuntimeError("no page at all")
        return shown(html, out_path)

    monkeypatch.setattr(render, "render_pdf", render_pdf)
    monkeypatch.setattr(cli, "_render_fallback", lambda *a, **k: False)
    stats, out = _run(tmp_path)
    rows = _rows(out)[:-1]  # the last is the contact
    assert stats["messages_missing"] == 2 and stats["errors"] == 2
    lunch = next(r for r in rows if r["subject"] == "Lunch?")
    assert lunch["status"].startswith("NOT IN THE VOLUMES") and lunch["volume"] == ""
    assert rows[-1]["message"] == "" and rows[-1]["folders"] == "Inbox"
    assert rows[-1]["status"] == "NOT IN THE VOLUMES: it could not be read (9.eml: ValueError: bad header)"
    guide = " ".join(next(h for h in recorded_render if "What this run found" in h).split())
    assert "2 items are not in the volumes because they could not be read or shown." in guide


def test_a_message_shown_as_its_header_only_says_so(tmp_path, monkeypatch):
    _tree(tmp_path / "extract")
    _failing_render(monkeypatch, "Lunch?", times=2)
    _, out = _run(tmp_path)
    row = next(r for r in _rows(out) if r["subject"] == "Lunch?")
    assert row["status"] == "In the volumes, header only: the message body could not be rendered"


def test_attachments_say_what_became_of_them(tmp_path, fake_render):  # noqa: F811
    inbox = tmp_path / "extract" / "Inbox"
    inbox.mkdir(parents=True)
    files = [("memo.txt", b"privileged"), ("long.txt", b"line\n" * 500), ("x.bin", b"\x00\x01")]
    write_eml(make_message(subject="=SUM(1)", attachments=files), inbox / "1.eml")
    rules = tmp_path / "d.csv"
    rules.write_text("filename,sha256,decision,note\nmemo.txt,,omit,Privileged\n")
    _, out = _run(tmp_path, convert_attachments=True, appendix_over=2, decisions_file=rules)
    (row,) = _rows(out)
    memo, long, binary = row["attachment_details"].split(" | ")
    assert memo.startswith("1. memo.txt, T-") and memo.endswith(": Not included: Privileged.")
    assert "in Attachments 01 of 01.pdf, T-" in long
    assert "not converted: unsupported file type" in binary
    assert row["subject"] == "'=SUM(1)"  # Excel must not run it


@pytest.mark.parametrize("mode", [[], ["--triage"], ["--survey"]])
def test_the_archives_hash_is_recorded_but_not_in_a_volume(tmp_path, monkeypatch, recorded_render, capsys, mode):  # noqa: F811
    pst = tmp_path / "Jane Doe mailbox.pst"
    pst.write_bytes(b"!BDN" + b"x" * 5000)
    digest = hashlib.sha256(pst.read_bytes()).hexdigest()

    def extract_pst(path, work):
        _tree(work)
        return work

    monkeypatch.setattr(extract, "extract_pst", extract_pst)
    out = tmp_path / "out"
    assert cli.main([str(pst), str(out), "--jobs", "1", "--request-id", "R", *mode]) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["source"] == {"name": pst.name, "size": 5004, "sha256": digest}
    assert "source" not in manifest["options"]
    printed = capsys.readouterr().out
    assert f"Archive SHA-256: {digest}" in printed and f"Made with: {build.summary()}" in printed
    assert manifest["build"] == build.describe()
    # Like the archive's name, only on the page that is kept back.
    assert [build.code_sha256() in h for h in recorded_render] == ["Jane Doe mailbox" in h for h in recorded_render]
    naming = [h for h in recorded_render if "Jane Doe mailbox" in h]
    assert len(naming) == 1 and digest in naming[0]
    assert "Attachment survey" in naming[0] if mode == ["--survey"] else "What this run found" in naming[0]
    assert (out / report.MESSAGE_LIST_NAME).exists() == (not mode)


def test_an_archive_that_changes_during_the_run_stops_it(tmp_path, monkeypatch, capsys):
    pst = tmp_path / "a.pst"
    pst.write_bytes(b"!BDN")

    def extract_pst(path, work):
        path.write_bytes(b"!BDN more")
        return work

    monkeypatch.setattr(extract, "extract_pst", extract_pst)
    assert cli.main([str(pst), str(tmp_path / "out"), "--jobs", "1", "--request-id", "R"]) == 2
    assert "changed while it was being read" in capsys.readouterr().err


def test_source_file_name_is_escaped():
    options = _options(source=SourceFile("<b>x</b>.pst", 1, "0" * 64))
    html = report.build_start_here_html(options, {}, None)
    assert "&lt;b&gt;x&lt;/b&gt;.pst" in html
