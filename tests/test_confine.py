"""LibreOffice can open its own files and no others (confine.py)."""

import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from pst2pdf import cli, confine
from pst2pdf.model import Attachment, Options

from conftest import make_message, write_eml

needs_landlock = pytest.mark.skipif(not confine.abi(), reason="Landlock (Linux) is needed")
needs_soffice = pytest.mark.skipif(shutil.which("soffice") is None, reason="LibreOffice is needed")


def _run(own: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(confine.command(own, list(argv)), capture_output=True, text=True, timeout=30)


@needs_landlock
def test_only_its_own_folder_can_be_read_or_written(tmp_path):
    own, other = tmp_path / "own", tmp_path / "other"
    own.mkdir()
    other.mkdir()
    (own / "in.txt").write_text("mine")
    (other / "secret.txt").write_text("CANARY")
    assert _run(own, "cat", str(own / "in.txt")).stdout == "mine"
    assert _run(own, "sh", "-c", f"echo x > {own}/out.txt && mv {own}/out.txt {own}/b.txt").returncode == 0
    for path in (other / "secret.txt", own / ".." / "other" / "secret.txt"):
        denied = _run(own, "cat", str(path))
        assert denied.returncode != 0 and "CANARY" not in denied.stdout
    (own / "link").symlink_to(other / "secret.txt")
    assert "CANARY" not in _run(own, "cat", str(own / "link")).stdout
    assert _run(own, "ls", str(other)).returncode != 0
    assert _run(own, "sh", "-c", f"echo x > {other}/new.txt").returncode != 0
    assert not (other / "new.txt").exists()


@needs_landlock
def test_another_process_cannot_be_used_to_get_around_it(tmp_path):
    own = tmp_path / "own"
    own.mkdir()
    (tmp_path / "secret.txt").write_text("CANARY")
    outside = subprocess.Popen(["sleep", "20"], cwd=tmp_path)
    try:
        assert "CANARY" not in _run(own, "cat", f"/proc/{outside.pid}/cwd/secret.txt").stdout
    finally:
        outside.kill()
        outside.wait()


def test_the_command_never_runs_unconfined(tmp_path):
    marker = tmp_path / "ran"
    proc = subprocess.run(
        confine.command(tmp_path / "missing" if confine.abi() else tmp_path, ["no-such-program-anywhere"]),
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 126 and not marker.exists()
    if not confine.abi():
        assert _run(tmp_path, "touch", str(marker)).returncode == 126 and not marker.exists()


def _rtf(*targets: str) -> bytes:
    fields = "".join(r'{\field{\*\fldinst INCLUDEPICTURE "%s"}{\fldrslt x}}' % t for t in targets)
    return (r"{\rtf1 See attached. " + fields + " after}").encode()


@needs_landlock
@needs_soffice
def test_a_document_cannot_pull_in_a_file_it_names(tmp_path):
    """The leak itself: the picture an RTF names is another message's page."""
    from PIL import Image
    from pypdf import PdfReader

    from pst2pdf.convert import Converter

    canary = tmp_path / "messages" / "00001.png"
    canary.parent.mkdir()
    Image.new("RGB", (40, 40), "red").save(canary)
    # The harness must be able to see the leak: without confinement it is there.
    for confined, pictures in ((False, 1), (True, 0)):
        with Converter(tmp_path / f"work-{confined}", Options(request_id="R", jobs=1)) as converter:
            converter._confine = confined
            res = converter.convert(Attachment("note.rtf", _rtf(str(canary)), "application/rtf"))
        assert res.status == "converted", res.reason
        page = PdfReader(str(res.pdf_path)).pages[0]
        assert "See attached" in page.extract_text()
        assert len(page.images) == pictures


@needs_landlock
@needs_soffice
def test_an_attachment_cannot_copy_another_message_into_the_volume(tmp_path):
    from pypdf import PdfReader

    inbox = tmp_path / "extract" / "Inbox"
    inbox.mkdir(parents=True)
    write_eml(make_message(subject="Privileged", html="<p>CANARYSECRET</p>", date="Mon, 01 Jan 2024 09:00:00 -0600"), inbox / "1.eml")
    note = _rtf("../../messages/00001.pdf")
    write_eml(make_message(subject="Hello", attachments=[("note.rtf", note)], date="Tue, 02 Jan 2024 09:00:00 -0600"), inbox / "2.eml")
    with tempfile.TemporaryDirectory() as work:
        stats = cli.build_volumes(tmp_path / "extract", tmp_path / "out", Options(request_id="R", jobs=1), Path(work))
    assert stats["attachments_converted"] == 1
    pages = PdfReader(str(tmp_path / "out" / "Volume 01 of 01.pdf")).pages
    assert sum("CANARYSECRET" in p.extract_text() for p in pages) == 1
