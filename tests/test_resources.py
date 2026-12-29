"""Running out of memory or disk space is not the file's fault, and is said so."""

from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import sys
from concurrent.futures.process import BrokenProcessPool

import pytest
from test_convert_attachments import _fake_soffice, _png_bytes, _stub_pdf
from test_volumes import recorded_render  # noqa: F401 - a fixture

from pst2pdf import cli, convert, render, resources
from pst2pdf.convert import Converter
from pst2pdf.model import Attachment, Options

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="workers inherit the test's patches only when forked")


REAL_RENDER = render.render_pdf


def _deadly_render(html, out):
    if "body 2</p>" in html:
        os.kill(os.getpid(), signal.SIGKILL)
    return REAL_RENDER(html, out)


def test_what_counts_as_a_shortage():
    assert resources.kind(MemoryError()) == resources.kind(BrokenProcessPool()) == "memory"
    assert resources.kind(OSError(errno.ENOSPC, "x")) == "disk"
    wrapped = ValueError("x")
    wrapped.__cause__ = OSError(errno.ENOSPC, "x")
    assert resources.kind(wrapped) == "disk"
    assert resources.kind(ValueError("bad file")) == resources.kind(OSError(errno.ENOENT, "x")) == ""


def test_a_killed_worker_takes_nothing_else_with_it(tmp_path, monkeypatch):
    """One file kills its worker. The others are converted, and it is reported
    as a shortage after it failed on its own too."""
    files = [Attachment(f"{i}.txt", f"note {i}".encode(), "text/plain") for i in range(6)]
    with Converter(tmp_path / "w", Options(request_id="T", jobs=3), lambda m: None) as conv:
        real = conv._via_text

        def via_text(att, ext, tmp, method):
            if att.filename == "0.txt":
                conv._layout(os.kill, 0, 0)  # starts the pool
                conv._layout(_kill_self, 0)
            return real(att, ext, tmp, method)

        monkeypatch.setattr(conv, "_via_text", via_text)
        first = conv.convert_all(files)
        assert first[0].shortage == "memory"
        results = [conv.retry(r.attachment) if r.shortage else r for r in first]
    assert [r.status for r in results] == ["placeholder"] + ["converted"] * 5
    assert results[0].shortage == "memory" and "the file itself may be fine" in results[0].reason


def _kill_self(_):
    os.kill(os.getpid(), signal.SIGKILL)


def test_a_full_disk_is_retried_once_there_is_room(tmp_path, monkeypatch):
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        real, calls = conv._via_image, []

        def via_image(*args):
            calls.append(1)
            if len(calls) == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(*args)

        monkeypatch.setattr(conv, "_via_image", via_image)
        att = Attachment("p.png", _png_bytes(), "image/png")
        res = conv.convert(att)
        assert res.shortage == "disk" and res.status == "placeholder"
        assert conv.retry(att).status == "converted" and conv.convert(att).status == "converted"


@pytest.mark.skipif(os.name != "posix", reason="shell script stand-in")
@pytest.mark.parametrize(("body", "full", "shortage"), [("kill -9 $$", False, "memory"), ("exit 1", True, "disk"), ("exit 1", False, "")])
def test_libreoffice_does_not_say_why_it_failed(tmp_path, monkeypatch, body, full, shortage):
    monkeypatch.setattr(convert, "RENDER_IN_PROCESSES", False)
    monkeypatch.setattr(resources, "disk_is_full", lambda folder: full)
    _stub_pdf(tmp_path / "stub.pdf")
    with Converter(tmp_path / "w", Options(request_id="T", jobs=1), lambda m: None) as conv:
        conv._confine = False
        conv.soffice = str(_fake_soffice(tmp_path, body + "\n"))
        res = conv.convert(Attachment("memo.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64, ""))
    assert (res.status, res.shortage) == ("placeholder", shortage)


@pytest.fixture
def tree(tmp_path):
    folder = tmp_path / "x" / "Inbox"
    folder.mkdir(parents=True)
    for i in range(1, 5):
        (folder / f"{i}.eml").write_text(
            f"From: a@example.invalid\nTo: b@example.invalid\nSubject: topic {i}\nMessage-ID: <{i}@x>\n"
            f"Date: Mon, 0{i} Mar 2026 10:00:00 +0000\nContent-Type: text/html\n\n<p>body {i}</p>\n"
        )
    return tmp_path / "x"


def _pages(tree, tmp_path, jobs):
    stats = {"unread": [], "skipped_non_mail": 0, "shortages": [], "render_failures": [], "contacts": [], "errors": 0, "blocked_urls": 0,
             "render_fallbacks": 0, "offpage_fallbacks": 0, "calendar_items": 0}  # fmt: skip
    options = Options(request_id="T", jobs=jobs)
    entries = cli.organize.organize(cli.parse_tree(tree, stats), options)
    return cli._render_messages(entries, tmp_path / "work", jobs, options, stats), stats


@linux
@pytest.mark.skipif(shutil.which("soffice") is None, reason="needs the image: WeasyPrint")
def test_a_message_that_kills_its_worker_leaves_the_others_as_they_are(tree, tmp_path, monkeypatch):
    monkeypatch.setattr(render, "render_pdf", _deadly_render)
    done, stats = _pages(tree, tmp_path, 2)
    assert sorted(done) == [1, 2, 3, 4]
    assert len(stats["shortages"]) == 1 and "topic 2" in stats["shortages"][0] and "memory" in stats["shortages"][0]
    assert stats["errors"] == 1 and stats["render_fallbacks"] == 1  # only message 2 is plain text


def test_a_shortage_ends_the_run_with_an_error_and_says_so(tmp_path, monkeypatch, capsys, recorded_render):  # noqa: F811
    """The volumes are written, but the run is not a success, so the wrapper
    does not zip it."""
    def extract_pst(path, work):
        folder = work / "Inbox"
        folder.mkdir(parents=True)
        (folder / "1.eml").write_text(
            'Subject: s\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary="m"\n\n--m\nContent-Type: text/plain\n\nhi\n'
            '--m\nContent-Type: text/plain\nContent-Disposition: attachment; filename="big.txt"\n\nx\n--m--\n'
        )
        return work

    def short(self, *args):
        raise MemoryError

    monkeypatch.setattr(cli.extract, "extract_pst", extract_pst)
    monkeypatch.setattr(Converter, "_via_text", short)
    (tmp_path / "a.pst").write_bytes(b"!BDN")
    out = tmp_path / "out"
    assert cli.main([str(tmp_path / "a.pst"), str(out), "--jobs", "1", "--request-id", "R"]) == 1
    printed = capsys.readouterr().out
    assert "NOT COMPLETE" in printed and "“big.txt”, attached to message 1" in printed
    assert any("This run is not complete" in p and "big.txt" in p for p in recorded_render)
    assert json.loads((out / "manifest.json").read_text())["counts"]["shortages"]


def test_a_full_output_disk_ends_the_run_with_a_reason(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.extract, "extract_pst", lambda path, work: work)

    def build_volumes(*args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cli, "build_volumes", build_volumes)
    (tmp_path / "a.pst").write_bytes(b"!BDN")
    assert cli.main([str(tmp_path / "a.pst"), str(tmp_path / "out"), "--request-id", "R"]) == 2
    assert "the disk is full" in capsys.readouterr().err
