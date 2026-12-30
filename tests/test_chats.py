"""Teams transcripts: one section for each chat and day, with every message in it exactly once."""

from __future__ import annotations

import base64
import csv
import io
import json
import re
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pypdf import PdfReader
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from pst2pdf import chats, cli, extract, recover, render, report
from pst2pdf.organize import Organized

from conftest import make_message, write_eml
from pstfile import TEXT, TIME, PstFile, filetime
from test_contenttypes import _model
from test_recover import has_libpff, has_readpst
from test_volumes import _options

try:
    import weasyprint  # noqa: F401

    HAS_WEASYPRINT = True
except (ImportError, OSError):
    HAS_WEASYPRINT = False
needs_weasyprint = pytest.mark.skipif(not HAS_WEASYPRINT, reason="needs WeasyPrint")

ONE, TWO = "19:alpha@thread.v2", "19:two_x@unq.gbl.spaces"
TEAMS = "IPM.SkypeTeams.Message"
NOON = datetime(2026, 3, 2, 18, 0, tzinfo=timezone.utc)
MARK = re.compile(r"mark\d{4}x")


@pytest.fixture(autouse=True)
def central(monkeypatch):
    import time

    monkeypatch.setenv("TZ", "America/Chicago")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _write(root: Path, number: int, chat: str, when: datetime | None, body: str | None = None, message_class=TEAMS, reply="",
           from_="Pat Doe <pat@example.com>", **kw) -> str:
    """A Teams message as recover.py writes it. Returns the mark in its text."""
    mark = f"mark{number:04d}x"
    msg = make_message(**{
        "subject": "", "plain": None,
        "html": f"<p>{mark} {body or ''}</p>", "date": when.strftime("%a, %d %b %Y %H:%M:%S +0000") if when else None, **kw,
    })
    item = {"type": "Teams message", "details": [], "class": message_class, "chat": chat}
    msg.replace_header("From", from_)
    header = f"{recover.ITEM_HEADER}: {base64.b64encode(json.dumps(item).encode()).decode()}\r\n"
    msg["Message-ID"] = f"<{number}@x>"
    if reply:
        msg["In-Reply-To"] = reply
    folder = root / "Chats"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"item-{number:x}.eml").write_bytes(header.encode() + msg.as_bytes())
    return mark


def _text(html: str) -> list[str]:
    return [w for w in re.sub(r"<[^>]*>", " ", html[html.index("<body>"):]).split()]


def _fake(html: str, out: Path) -> render.Rendered:
    """WeasyPrint's stand-in: the page's words, and every message on page one."""
    c = canvas.Canvas(str(out), pagesize=letter)
    c.setFont("Helvetica", 4)
    words = _text(html)
    for row, at in enumerate(range(0, len(words), 20)):
        c.drawString(10, 780 - 5 * row, " ".join(words[at : at + 20]).encode("latin-1", "replace").decode("latin-1"))
    c.showPage()
    c.save()
    parts = {int(p): (0, 0) for p in re.findall(r'<div class="msg" data-part="(\d+)"', html)}
    return render.Rendered(parts=parts or None)


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(render, "render_pdf", _fake)


def _volumes(out: Path) -> str:
    return "\n".join(p.extract_text() for v in sorted(out.glob("*olume*.pdf")) for p in PdfReader(v).pages)


def _rows(out: Path) -> list[dict]:
    return list(csv.DictReader(io.StringIO((out / report.MESSAGE_LIST_NAME).read_bytes().decode("utf-8-sig"))))


def _run(tmp_path, **kw):
    out = tmp_path / "out"
    return cli.build_volumes(tmp_path / "in", out, _options(**kw), tmp_path / "work"), out


def _mixed(root: Path) -> list[str]:
    """Two chats over two days, a message with no chat, one with no date, a Copilot chat and an email."""
    marks = [_write(root, i, [ONE, TWO][i % 2], NOON + timedelta(days=i // 6, minutes=i)) for i in range(12)]
    marks.append(_write(root, 20, "", NOON))
    marks.append(_write(root, 21, ONE, None))
    marks.append(_write(root, 22, "19:bot@thread.v2", NOON, message_class=TEAMS + ".Copilot.BizChat"))
    write_eml(make_message(subject="Mail", html="<p>mark9999x</p>"), root / "Chats" / "1.eml")
    return [*marks, "mark9999x"]


def _once(out: Path, marks: list[str]) -> None:
    assert Counter(MARK.findall(_volumes(out))) == Counter(marks)


# -- every message, exactly once ---------------------------------------------------


@pytest.mark.parametrize("order", ["thread", "chrono", "folder"])
def test_every_message_is_shown_once(tmp_path, fake, order):
    marks = _mixed(tmp_path / "in")
    stats, out = _run(tmp_path, order=order)
    _once(out, marks)
    assert (stats["errors"], stats["messages"], stats["messages_missing"], stats["duplicates_removed"]) == (0, 16, 0, 0)
    assert (stats["chat_sections"], stats["chat_messages"], stats["chat_unknown"]) == (5, 13, 2)
    rows = _rows(out)
    assert len(rows) == 16 and {r["status"] for r in rows} == {"In the volumes"}
    assert sorted(r["message_id"] for r in rows if r["type"] == "Teams message") == sorted(f"{i}@x" for i in [*range(12), 20, 21, 22])


@needs_weasyprint
def test_every_message_is_shown_once_for_real(tmp_path):
    marks = _mixed(tmp_path / "in")
    marks += [_write(tmp_path / "in", 100 + i, ONE, NOON + timedelta(days=9, minutes=i), "words " * (i * 7 % 400)) for i in range(230)]
    stats, out = _run(tmp_path, jobs=4)
    _once(out, marks)
    assert stats["errors"] == stats["render_fallbacks"] == stats["offpage_fallbacks"] == 0
    assert stats["chat_sections"] == 5 + 2  # 230 in a day are split at 200
    pages = [p.extract_text() for p in PdfReader(next(out.glob("Volume*.pdf"))).pages]
    for row in _rows(out):  # each row's pages are where its message is
        if row["message_id"].endswith("@x"):
            at = int(row["volume_page"]) - 1
            assert f"mark{int(row['message_id'][:-2]):04d}x" in pages[at]
            assert int(row["pages"]) >= 1


def test_with_the_transcripts_off_each_message_has_its_own_page(tmp_path, fake):
    marks = _mixed(tmp_path / "in")
    out = tmp_path / "out"
    stats = cli.build_volumes(tmp_path / "in", out, _options(teams_transcript=False), tmp_path / "work")
    _once(out, marks)
    assert stats["messages"] == 16 and stats["chat_sections"] == stats["chat_unknown"] == 0
    assert len({r["message"] for r in _rows(out)}) == 16


def test_transcripts_are_the_default():
    args = cli.build_parser().parse_args(["a.pst", "out"])
    assert cli.options_from_args(args).teams_transcript
    assert not cli.options_from_args(cli.build_parser().parse_args(["a.pst", "out", "--no-teams-transcript"])).teams_transcript


# -- sections ------------------------------------------------------------------------


def _entries(*fields) -> list[Organized]:
    return [Organized(_model(**{"message_class": TEAMS, "chat_id": ONE, "source": str(i), **f})) for i, f in enumerate(fields)]


def test_a_day_is_a_day_here_not_in_utc():
    evening = datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc)  # 21:00 on March 2 in Chicago
    out, rest = chats.sections(_entries({"date": NOON}, {"date": evening}, {"date": evening + timedelta(hours=4)}))
    assert not rest and [len(e.model.parts) for e in out] == [2, 1]
    context = chats.context(out[0].model, {})
    assert context["day"] == "Monday, March 2, 2026" and [r["time"] for r in context["rows"]] == ["12:00 CST", "21:00 CST"]


def test_chats_with_the_same_people_stay_apart_and_copilot_is_named():
    out, _ = chats.sections(_entries({"date": NOON}, {"date": NOON, "chat_id": TWO}, {"date": NOON, "message_class": TEAMS + ".Copilot.WebChat"}))
    assert [e.model.subject for e in out] == ["Teams chat", "Teams chat", "Copilot chat"]


def test_meetings_and_mail_are_never_put_in_a_chat():
    entries = _entries({"date": NOON, "message_class": "IPM.AppointmentSnapshot.SkypeTeams.Meeting"}, {"date": NOON, "message_class": "IPM.Note"})
    assert chats.sections(entries) == ([], entries)


def test_people_who_did_not_get_everything_are_said_not_to_have():
    base = {"date": NOON, "from_addr": '"Doe, Pat" <pat@x>'}
    out, _ = chats.sections(_entries({**base, "to_addrs": "Ann"}, {**base, "to_addrs": "Ann, Bob"}))
    context = chats.context(out[0].model, {})
    assert context["people"] == ["Doe, Pat <pat@x>", "Ann", "Bob"] and not context["same_people"]
    out, _ = chats.sections(_entries({**base, "to_addrs": "Ann"}, {"date": NOON, "from_addr": "Ann", "to_addrs": '"Doe, Pat" <pat@x>'}))
    assert chats.context(out[0].model, {})["same_people"]


def test_a_reply_names_the_message_it_answers(tmp_path, fake):
    _write(tmp_path / "in", 1, ONE, NOON)
    _write(tmp_path / "in", 2, ONE, NOON + timedelta(days=1), reply="<1@x>")
    _write(tmp_path / "in", 3, ONE, NOON + timedelta(days=1), reply="<gone@x>")
    _, out = _run(tmp_path)
    text = " ".join(_volumes(out).split())
    assert text.count("Reply to") == 1 and "Mon, 02 Mar 2026 12:00 CST" in text


@pytest.mark.parametrize(("body", "expected"), [
    ("<div><b>a", "<div><b>a</b></div>"),
    ("a</div></div>b", "ab"),
    ("<p>a<p>b", "<p>a<p>b"),
    ("<select><option>a &lt;b&gt; &amp;amp;", "a &lt;b&gt; &amp;amp;"),
    ('<div style="float: left; color: red">a</div>', '<div style="color: red">a</div>'),
    ("<table><tr><td>a", "<table><tr><td>a</table>"),
    ("a<br>b<img src=\"data:x\">", 'a<br>b<img src="data:x">'),
])
def test_a_body_cannot_reach_the_next_message(body, expected):
    assert chats.balanced(body) == expected


@needs_weasyprint
def test_broken_markup_stays_in_its_message(tmp_path):
    bodies = ["<div><div><b>", "</div></div></div></body></html>", "<table><tr><td>", "<!-- ", "<svg><math>", "<ul><li>", "</td></table>"]
    marks = [_write(tmp_path / "in", i, ONE, NOON + timedelta(minutes=i), b) for i, b in enumerate(bodies)]
    stats, out = _run(tmp_path)
    _once(out, marks)
    assert (stats["errors"], stats["chat_sections"]) == (0, 1)


# -- what fails stays contained ---------------------------------------------------------


@pytest.mark.parametrize(("times", "status"), [(1, "In the volumes"), (2, "In the volumes, header only: the message body could not be rendered")])
def test_one_bad_message_does_not_cost_the_others(tmp_path, monkeypatch, times, status):
    marks = [_write(tmp_path / "in", i, ONE, NOON + timedelta(minutes=i)) for i in range(4)]

    def render_pdf(html, out):
        if "mark0002x" in html and (times == 2 or render.TEXT_FALLBACK_NOTICE not in html):
            raise RuntimeError("choked")
        return _fake(html, out)

    monkeypatch.setattr(render, "render_pdf", render_pdf)
    stats, out = _run(tmp_path)
    _once(out, marks if times == 1 else [m for m in marks if m != "mark0002x"])
    assert (stats["errors"], stats["render_fallbacks"], stats["messages_missing"]) == (0, 1, 0)
    assert [r["status"] for r in _rows(out)] == ["In the volumes", "In the volumes", status, "In the volumes"]
    assert ("the message itself" in " ".join(_volumes(out).split())) == (times == 2)


def test_a_message_the_layout_lost_is_noticed(tmp_path, monkeypatch):
    marks = [_write(tmp_path / "in", i, ONE, NOON + timedelta(minutes=i)) for i in range(4)]

    def render_pdf(html, out):
        result = _fake(html, out)
        if result.parts and len(result.parts) > 1:
            result.parts.pop(3)
        return result

    monkeypatch.setattr(render, "render_pdf", render_pdf)
    stats, out = _run(tmp_path)
    _once(out, marks)  # put together from the four laid out alone
    assert stats["errors"] == 0 and [r["volume_page"] for r in _rows(out)] == ["2", "3", "4", "5"]


def test_a_message_that_cannot_be_shown_at_all_is_reported(tmp_path, monkeypatch):
    marks = [_write(tmp_path / "in", i, ONE, NOON + timedelta(minutes=i), from_="Bad One <bad@x>" if i == 2 else "Pat <pat@x>") for i in range(4)]

    def render_pdf(html, out):
        if '<span class="sender">Bad One' in html:
            raise RuntimeError("choked")
        return _fake(html, out)

    monkeypatch.setattr(render, "render_pdf", render_pdf)
    stats, out = _run(tmp_path)
    _once(out, [m for m in marks if m != "mark0002x"])
    assert (stats["errors"], stats["messages_missing"]) == (1, 1)
    assert [r["status"][:18] for r in _rows(out)] == ["In the volumes", "In the volumes", "NOT IN THE VOLUMES", "In the volumes"]


@needs_weasyprint
def test_layout_reports_the_pages_of_each_message(tmp_path):
    out, _ = chats.sections(_entries(*({"date": NOON + timedelta(minutes=i), "body_html": f"<p>{'word ' * n}</p>"} for i, n in enumerate([1, 3000, 1]))))
    html = render.chat_html(out[0].model, chats.context(out[0].model, {}))
    pages = render.render_pdf(html, tmp_path / "a.pdf").parts
    last = len(PdfReader(tmp_path / "a.pdf").pages) - 1
    assert last >= 2 and pages[1][1] == last and pages[0] == (0, 0) and pages[2] == (last, last)


# -- attachments ------------------------------------------------------------------------


def _zip(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, data)
    return buf.getvalue()


def test_attachments_name_the_message_they_came_with(tmp_path, fake):
    root = tmp_path / "in"
    _write(root, 0, ONE, NOON, attachments=[("a.txt", b"one")])
    _write(root, 1, ONE, NOON + timedelta(minutes=5), from_="Ann Lee <ann@x>", attachments=[("files.zip", _zip("in.txt", b"first"))])
    _write(root, 2, ONE, NOON + timedelta(minutes=9), from_="Bob Ray <bob@x>", attachments=[("files.zip", _zip("in.txt", b"second"))])
    _write(root, 3, ONE, NOON + timedelta(days=1), from_="Cy Fox <cy@x>", attachments=[("a.txt", b"one")])
    stats, out = _run(tmp_path)
    assert (stats["attachments"], stats["attachments_containers"], stats["attachments_crossref"], stats["errors"]) == (6, 2, 1, 0)
    details = [r["attachment_details"] for r in _rows(out)]
    assert details[0].startswith("1. a.txt") and details[3].startswith("1. a.txt") and "the same file as in message 1" in details[3]
    assert re.fullmatch(r"2\. files\.zip.* \| 3\. files\.zip/in\.txt.*", details[1])
    assert re.fullmatch(r"4\. files\.zip.* \| 5\. files\.zip/in\.txt.*", details[2])
    pages = [" ".join(p.extract_text().split()) for v in out.glob("Volume*.pdf") for p in PdfReader(v).pages]
    sheet = next(p for p in pages if "Attachment 5 of 5" in p and "Attached to the message" in p)
    assert "12:09 CST" in sheet and "Bob Ray" in sheet
    chat = next(p for p in pages if "mark0001x" in p)
    assert chat.index("mark0001x") < chat.index("Attachment 2 of 5: files.zip") < chat.index("mark0002x")


def test_decisions_and_triage_work_on_the_messages(tmp_path, fake):
    root = tmp_path / "in"
    for i in range(3):
        _write(root, i, ONE, NOON + timedelta(minutes=i), attachments=[("daily.txt", b"copy %d" % i)])
    decisions = tmp_path / "d.csv"
    decisions.write_text("filename,sha256,decision,note\ndaily.txt,,latest,\n")
    stats, out = _run(tmp_path, decisions_file=decisions)
    assert stats["attachments_withheld"] == 2
    details = [r["attachment_details"] for r in _rows(out)]
    assert ["ithheld" in d for d in details] == [True, True, False]
    stats = cli.build_volumes(root, tmp_path / "triage", _options(triage=True), tmp_path / "work2")
    index = next((tmp_path / "triage").glob("Attachment index*.csv")).read_bytes().decode("utf-8-sig")
    assert [r["first_message_date"][11:16] for r in csv.DictReader(io.StringIO(index))] == ["12:00", "12:01", "12:02"]


# -- what the pages say ---------------------------------------------------------------------


def test_a_volume_says_nothing_of_ids_or_folders(tmp_path, fake):
    _mixed(tmp_path / "in")
    _, out = _run(tmp_path)
    pages = [" ".join(p.extract_text().split()) for v in out.glob("Volume*.pdf") for p in PdfReader(v).pages]
    transcripts = [p for p in pages if "Teams chat" in p and "Index" not in p]
    assert len(transcripts) == 4
    for page in transcripts:
        assert "thread" not in page and "Chats" not in page and "19:" not in page and "messages" not in page.replace("any of these messages", "")
    guide = " ".join(PdfReader(out / report.START_HERE_NAME).pages[0].extract_text().split())
    assert "13 messages in 5 sections" in guide and "2 Teams messages do not say which chat" in guide


@pytest.mark.parametrize("extra", [{"survey": True}, {"triage": True}, {"appendix_over": 0}, {"stamp_bates": False}, {"only": ["teams"]}])
def test_it_combines_with_the_other_runs(tmp_path, fake, extra):
    _mixed(tmp_path / "in")
    stats, _ = _run(tmp_path, **extra)
    assert stats["errors"] == 0 and stats["chat_sections"] == 5


# -- from a .pst -----------------------------------------------------------------------------


@has_libpff
@has_readpst
def test_from_an_archive(tmp_path):
    pst = PstFile(encoded=True)
    folder = pst.folder("TeamsMessagesData")
    for i in range(6):
        pst.item(
            folder, TEAMS, "", to="Sam", body=f"mark{i:04d}x see 19:other@thread.v2", p0039=(TIME, filetime(NOON.replace(tzinfo=None) + timedelta(minutes=i))),
            p1035=(TEXT, f"<{i}@x>"), **({"p366B": (TEXT, [ONE, TWO][i % 2])} if i < 4 else {"p8002": (TEXT, f'{{"id":"{ONE}"}}')} if i == 4 else {}),
        )
    root = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "tree")
    models = {m.message_id: m.chat_id for m in cli.parse_tree(root, cli.defaultdict(int))}
    assert models == {"0@x": ONE, "1@x": TWO, "2@x": ONE, "3@x": TWO, "4@x": ONE, "5@x": ""}
