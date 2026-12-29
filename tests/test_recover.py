"""Items readpst skips: recovered, or listed, but never lost (recover.py)."""

from __future__ import annotations

import base64
import csv
import importlib.util
import json
import shutil
import struct
import subprocess
import sys
from datetime import datetime

import pytest

from pst2pdf import calpeople, cli, extract, organize, parse, recover, render, report

from conftest import PNG_BYTES, make_message, write_eml
from pstfile import BINARY, DOUBLE, INT, ROOT, TEXT, TIME, PstFile, filetime
from test_volumes import _options, fake_render, recorded_render  # noqa: F401 - fixtures

has_libpff = pytest.mark.skipif(importlib.util.find_spec("pypff") is None, reason="libpff is needed")
has_readpst = pytest.mark.skipif(shutil.which("readpst") is None, reason="readpst is needed")


def _task(**more):
    return dict(p8000=(INT, 1), p8001=(TIME, filetime(datetime(2026, 4, 1))), p8002=(TEXT, "Roe, Sam"),
                p8003=(DOUBLE, struct.pack("<d", 0.5)), **more)


def _log(tmp_path, lines=()) -> recover.ReadpstLog:
    seen = recover.ReadpstLog(tmp_path / "log")
    with seen:
        with open(tmp_path / "log", "wb") as fh:
            fh.write(b"".join(lines))
    return seen


def _seen(nid, what="Unknown item type 13 (IPM.Post) name ((null))"):
    return (f"000008 No Function readpst.c(252) Desc Email ID 0xaa [d_ptr->d_id = {nid:#x}]\n"
            f"000008 No Function readpst.c(401) {what}\n").encode()


# -- readpst's log -----------------------------------------------------------


def test_the_log_says_what_became_of_each_item(tmp_path):
    seen = _log(tmp_path, [
        _seen(0x24, "Processing Email"), _seen(0x44, "Processing Contact"), _seen(0x64, "Unknown item type 9 (IPM.Task) name (x)"),
        _seen(0x84, "Processing Journal Entry"), b"0 x readpst.c(368) skipping journal entry: not in output type list\n",
        _seen(0xA4, "Processing Email"),
        # This message of readpst's has no line break, so the next one shares its line.
        b"0 x readpst.c(1144) write_embedded_message: pst_parse_item returned type 9, not an email message", _seen(0xC4, "Processing Email"),
    ])
    assert seen.seen == {0x24, 0x44, 0x64, 0x84, 0xA4, 0xC4}
    assert seen.written == {0x24, 0x44, 0xA4, 0xC4}
    assert seen.attached == {0xA4}
    assert not (tmp_path / "log").exists()


def test_the_log_ends_when_readpst_never_opened_it(tmp_path):
    assert _log(tmp_path).seen == set()


# -- the archive's own index ----------------------------------------------------


def test_every_item_and_its_attachments_are_counted_from_the_index(tmp_path):
    pst = PstFile()
    inbox = pst.folder("Inbox")
    plain = pst.item(inbox, "IPM.Note", "a")
    two = pst.item(inbox, "IPM.Task", "b", files=[("x", b"1"), ("y", b"2")])
    with open(pst.write(tmp_path / "a.pst"), "rb") as fh:
        assert calpeople.message_nodes(fh) == {plain: (inbox, 0), two: (inbox, 2)}


# -- reading the items (libpff) ----------------------------------------------


def _recovered(tmp_path, pst: PstFile, written=(), attached=()):
    tree = tmp_path / "tree"
    (tree / "Personal").mkdir(parents=True)
    seen = recover.ReadpstLog(tmp_path / "log")
    seen.seen, seen.written, seen.attached = {1}, set(written), set(attached)
    for i in range(len(seen.written)):
        write_eml(make_message(), tree / "Personal" / f"{i}.eml")
    result = recover.recover(pst.write(tmp_path / "a.pst"), tree, seen)
    models = {m.subject: m for m in (
        parse.parse_eml(p, p.parent.relative_to(tree / "Personal").as_posix()) for p in sorted(tree.rglob("item-*.eml")))}
    return result, models


@has_libpff
def test_a_task_keeps_its_details_its_files_and_its_people(tmp_path):
    pst = PstFile()
    pst.item(pst.folder("Tasks"), "IPM.Task", "Call Jane", files=[("plan.txt", b"the plan")], **_task())
    result, models = _recovered(tmp_path, pst)
    assert result == {"checked": True, "not_shown": []}
    task = models["Call Jane"]
    assert (task.item_type, task.folder) == ("Task", "Tasks")
    assert task.details == [("Status", "In progress"), ("Complete", "50%"), ("Due", "Wed, 01 Apr 2026"), ("Owner", "Roe, Sam")]
    assert [(a.filename, a.content) for a in task.attachments] == [("plan.txt", b"the plan")]
    assert "Body text" in task.body_html and task.date.isoformat() == "2026-03-02T15:00:00+00:00"
    assert "Roe, Sam" in [p.name for p in task.participants]
    page = render.build_html(task)
    assert '<span class="kind">Task</span>' in page and "<th>Owner</th><td>Roe, Sam</td>" in page


@has_libpff
@pytest.mark.parametrize(("message_class", "label"), [
    ("IPM.StickyNote", "Note"), ("ipm.activity", "Journal entry"), ("IPM.Post", "Post"), ("IPM.TaskRequest", "Task request"),
    ("IPM.SkypeTeams.Message", "Teams message"), ("IPM.Tasks", "Outlook item"), ("IPM.Custom", "Outlook item"),
    (None, "Outlook item"), ("IPM.Note", ""),
])
def test_every_kind_of_item_gets_a_page(tmp_path, message_class, label):
    pst = PstFile()
    pst.item(pst.folder("Inbox"), message_class, "Subject", to="Doe, Jane; Ann Lee")
    result, models = _recovered(tmp_path, pst)
    assert result["not_shown"] == []
    model = models["Subject"]
    assert model.item_type == label and "Body text" in model.body_html
    assert render.split_addresses(model.to_addrs) == ["Doe, Jane", "Ann Lee"]
    assert (("Item type", message_class or "not recorded") in model.details) == (label == "Outlook item")


@has_libpff
def test_what_cannot_be_shown_is_listed(tmp_path):
    pst = PstFile()
    inbox = pst.folder("Inbox")
    pst.item(inbox, "IPM.DistList", "Team")
    pst.item(inbox, "IPM.Task", "", body="", to="")
    pst.item(inbox, "IPM.Custom", "Odd", files=[("x.txt", None)])  # only a link to the file
    mail = pst.item(inbox, "IPM.Note", "Has a task attached")
    result, models = _recovered(tmp_path, pst, written=[mail], attached=[mail])
    assert set(models) == {"Odd"} and result["checked"]
    assert [(r["type"], r["subject"], r["folder"], r["reason"]) for r in result["not_shown"]] == [
        ("Contact list", "Team", "Inbox", "contacts are not converted"),
        ("Task", "", "Inbox", "it holds no text or files"),
        ("Outlook item (IPM.Custom)", "Odd", "Inbox", "attachment “x.txt”: the archive holds a link to it, not the file"),
        ("Message", "Has a task attached", "Inbox", "something attached to this message could not be extracted"),
    ]


    # The last two have their page. Only something that belongs to them is missing.
    assert [bool(r.get("problem")) for r in result["not_shown"]] == [False, False, True, True]


@has_libpff
@pytest.mark.parametrize("encoded", [False, True])
def test_files_in_a_teams_message_are_recovered(tmp_path, encoded):
    """libpff does not know the class and gives no access to its attachments,
    so pictures pasted into a chat were only counted. That libpff reads the
    encoded archive's text also proves the table pstfiles.py decodes with."""
    pst = PstFile(encoded)
    long = b"%PDF-1.4 " + bytes(range(256)) * 100  # several blocks
    files = [("0-cus-d1-ab", PNG_BYTES), ("0-cus-d2-cd", long), ("rooms.csv", b"a,b"), ("0-cus-d3-ef", b"ID,Name"),
             ("Plan.docx", None), (None, b"hi")]
    pst.item(pst.folder("Inbox"), "IPM.SkypeTeams.Message", "Chat", files=files)
    result, models = _recovered(tmp_path, pst)
    assert "Body text" in models["Chat"].body_html
    assert [(a.filename, a.content) for a in models["Chat"].attachments] == [
        ("0-cus-d1-ab.png", PNG_BYTES), ("0-cus-d2-cd.pdf", long), ("rooms.csv", b"a,b"), ("0-cus-d3-ef.txt", b"ID,Name"),
        ("attachment 6.txt", b"hi")]
    (row,) = result["not_shown"]
    assert row["shown"] and row["problem"] and row["reason"] == "attachment “Plan.docx”: the archive holds a link to it, not the file"


@has_libpff
def test_a_damaged_file_costs_only_itself(tmp_path, monkeypatch):
    pst = PstFile()
    pst.item(pst.folder("Inbox"), "IPM.Custom", "Odd", files=[("long.bin", b"x" * 20000), ("ok.txt", b"fine")])
    path = pst.write(tmp_path / "a.pst")
    data = path.read_bytes()
    listing = struct.pack("<BBHI", 1, 1, 3, 20000)
    assert data.count(listing) == 1
    path.write_bytes(data.replace(listing, struct.pack("<BBHI", 1, 1, 3, 20001)))
    monkeypatch.setattr(pst, "write", lambda _: path)
    result, models = _recovered(tmp_path, pst)
    assert [a.filename for a in models["Odd"].attachments] == ["ok.txt"]
    assert [r["reason"] for r in result["not_shown"]] == ["attachment “long.bin”: it could not be read"]


@has_libpff
def test_folder_names_cannot_leave_the_tree(tmp_path):
    pst = PstFile()
    pst.item(pst.folder("..", pst.folder("a/../../b")), "IPM.Task", "One")
    _, models = _recovered(tmp_path, pst)
    assert models["One"].folder == "a_.._.._b/_"


@has_libpff
def test_a_name_cannot_add_people_or_headers(tmp_path):
    pst = PstFile()
    pst.item(pst.folder("Inbox"), "IPM.Post", "S\r\nBcc: evil@x.test", to="x",
             p0042=(TEXT, 'A" <a@x.test>, "B\r\nCc: c@x.test'), p0C1A=(TEXT, "A"))
    _, models = _recovered(tmp_path, pst)
    (model,) = models.values()
    assert model.subject == "S Bcc: evil@x.test" and model.bcc_addrs == model.cc_addrs == ""
    assert len(render.split_addresses(model.from_addr)) == 1


@pytest.mark.parametrize("failure", ["crash", "hang", "garbage"])
def test_after_a_crash_the_items_not_reached_are_listed(tmp_path, monkeypatch, failure):
    out = '{"missing": [36, 68]}\n{"id": 36, "folder": "Inbox", "shown": true, "type": "Task", "subject": "a"}\n{"id": 6'

    def run(cmd, **kwargs):
        if failure == "hang":
            raise subprocess.TimeoutExpired(cmd, 1, output=out.encode())
        return subprocess.CompletedProcess(cmd, -11 if failure == "crash" else 0, out if failure == "crash" else "", "")

    monkeypatch.setattr(recover.subprocess, "run", run)
    seen = recover.ReadpstLog(tmp_path / "log")
    seen.seen = {36, 68}
    (tmp_path / "tree").mkdir()
    result = recover.recover(tmp_path / "a.pst", tmp_path / "tree", seen)
    if failure == "garbage":
        assert result == {"checked": False, "not_shown": []}
    else:
        assert result["checked"] and [r["id"] for r in result["not_shown"]] == [68]
    assert recover.load_report(tmp_path / "tree") == result


def test_a_log_that_does_not_match_the_files_is_not_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(recover.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, '{"missing": []}\n', ""))
    seen = recover.ReadpstLog(tmp_path / "log")
    seen.seen, seen.written = {36, 68}, {36, 68}
    (tmp_path / "tree").mkdir()
    write_eml(make_message(), tmp_path / "tree" / "1.eml")
    assert not recover.recover(tmp_path / "a.pst", tmp_path / "tree", seen)["checked"]


def test_the_process_reports_a_file_it_cannot_read(tmp_path):
    (tmp_path / "a.pst").write_bytes(b"nonsense")
    result = subprocess.run([sys.executable, "-P", "-m", "pst2pdf.recover", str(tmp_path / "a.pst"), str(tmp_path)],
                            input='{"written": [], "attached": []}', capture_output=True, text=True)
    assert result.returncode == 1 and "missing" not in result.stdout


# -- in a run -----------------------------------------------------------------


def test_a_message_from_outside_cannot_pose_as_a_recovered_item(tmp_path):
    header = {"type": "Task", "details": [["Owner", "x"]]}
    raw = f"{recover.ITEM_HEADER}: {base64.b64encode(json.dumps(header).encode()).decode()}\r\nSubject: s\r\n\r\nhi".encode()
    for name, kind in (("1.eml", ""), ("item-24.eml", "Task")):
        (tmp_path / name).write_bytes(raw)
        assert parse.parse_eml(tmp_path / name).item_type == kind


def test_tasks_that_differ_only_in_their_details_are_both_kept(tmp_path):
    (tmp_path / "1.eml").write_bytes(b"Subject: s\r\n\r\nhi")
    one, two, three = (parse.parse_eml(tmp_path / "1.eml") for _ in range(3))
    one.item_type = two.item_type = three.item_type = "Task"
    one.details, two.details, three.details = [("Due", "1 May")], [("Due", "2 May")], [("Due", "1 May")]
    assert organize.dedup_key(one) == organize.dedup_key(three) != organize.dedup_key(two)


@pytest.mark.parametrize("checked", [True, False])
def test_the_list_and_start_here_tell_the_whole_story(tmp_path, recorded_render, checked):  # noqa: F811
    tree = tmp_path / "extract"
    inbox = tree / "Personal" / "Inbox"  # readpst's folder for the archive, then the mailbox's
    inbox.mkdir(parents=True)
    write_eml(make_message(subject="Mail"), inbox / "1.eml")
    (inbox / "2.vcf").write_text("BEGIN:VCARD\nFN:Bloggs\\, Jo\nEND:VCARD\n")
    recover.report_path(tree).write_text(json.dumps({"checked": checked, "not_shown": [
        {"id": 1, "folder": "Tasks", "type": "Task", "subject": "=X()", "reason": "it holds no text or files"},
        {"id": 2, "folder": "People", "type": "Contact list", "subject": "Team", "contact": True, "reason": "contacts are not converted"},
        *({"id": 3, "folder": "Chat", "type": "Teams message", "subject": "Hi", "shown": True, "problem": True,
           "reason": f"attachment “{name}”: it could not be read"} for name in ("a", "b")),
    ]}))
    stats = cli.build_volumes(tree, tmp_path / "out", _options(), tmp_path / "work")
    assert (stats["messages_missing"], stats["skipped_non_mail"], stats["errors"]) == (1, 2, 0)
    assert stats["messages_incomplete"] == 1  # one message, two files
    with (tmp_path / "out" / report.MESSAGE_LIST_NAME).open(encoding="utf-8-sig", newline="") as fh:
        rows = [(r["type"], r["subject"], r["folders"], r["status"]) for r in csv.DictReader(fh)]
    assert rows == [
        ("Message", "Mail", "Inbox", "In the volumes"),
        ("Teams message", "Hi", "Chat", "In the volumes, but incomplete: attachment “a”: it could not be read"),
        ("Teams message", "Hi", "Chat", "In the volumes, but incomplete: attachment “b”: it could not be read"),
        ("Task", "'=X()", "Tasks", "NOT IN THE VOLUMES: it holds no text or files"),
        ("Contact list", "Team", "People", "NOT IN THE VOLUMES: contacts are not converted"),
        ("Contact", "Bloggs, Jo", "Inbox", "NOT IN THE VOLUMES: contacts are not converted"),
    ]
    guide = " ".join(next(h for h in recorded_render if "What this run found" in h).split())
    assert "1 item is not in the volumes because it could not be read or shown." in guide
    assert "1 item is in the volumes without something that was attached to it." in guide
    assert "2 contacts are not in the volumes." in guide
    assert ("could not check the archive for items it left out" in guide) == (not checked)


@has_libpff
@has_readpst
def test_nothing_in_an_archive_goes_unaccounted_for(tmp_path, fake_render):  # noqa: F811
    """The real readpst and libpff on an archive with one of everything."""
    pst = PstFile()
    inbox, deleted, outside = pst.folder("Inbox"), pst.folder("Deleted Items"), pst.folder("Outside", ROOT)
    for i, kind in enumerate(("IPM.Note", "IPM.Post", "IPM.Task", "IPM.StickyNote", "IPM.Activity", "IPM.Custom", "",
                              None, "IPM.Sharing", "REPORT.IPM.Note.NDR", "IPM.Appointment", "IPM.Recall.Report")):
        pst.item(inbox, kind, f"item {i}")
    pst.item(pst.folder("Old", deleted), "IPM.Task", "item 12")
    pst.item(outside, "IPM.Note", "item 13")
    pst.item(inbox, "IPM.DistList", "item 14")
    tree = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "extract")
    stats = cli.build_volumes(tree, tmp_path / "out", _options(), tmp_path / "work")
    assert stats["archive_checked"] and stats["messages_missing"] == 0 and stats["errors"] == 0
    with (tmp_path / "out" / report.MESSAGE_LIST_NAME).open(encoding="utf-8-sig", newline="") as fh:
        rows = {r["subject"]: r for r in csv.DictReader(fh)}
    assert set(rows) == {f"item {i}" for i in range(15)}
    assert {s for s, r in rows.items() if r["status"] != "In the volumes"} == {"item 14"}
    assert rows["item 12"]["folders"] == "Deleted Items/Old" and rows["item 13"]["folders"] == "Outside"


NAMES = ["report (1).docx", "Roe, Sam.docx", "Jane's plan.txt", "Memo [final].txt", "a@b=c.txt", "a;b:c?.txt", "100% (x%20y).txt",
         'say "hi".txt', "Zo\u00eb \u4e2d (2).txt", "long " + "word " * 40 + "(1).txt", "plain.txt"]


@has_readpst
def test_the_whole_name_of_an_attachment_survives_readpst(tmp_path):
    """"report (1).docx" became "report", which nothing could convert."""
    pst = PstFile()
    inbox = pst.folder("Inbox")
    for name in NAMES:
        pst.item(inbox, "IPM.Note", "s", files=[(name, b"x")])
    tree = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "extract")
    found = [a.filename for p in sorted(tree.rglob("*.eml"), key=lambda p: int(p.stem)) for a in parse.parse_eml(p).attachments]
    assert found == NAMES


@has_libpff
def test_the_whole_name_of_an_attachment_survives_recovery(tmp_path):
    pst = PstFile()
    pst.item(pst.folder("Tasks"), "IPM.Task", "t", files=[(name, b"x") for name in NAMES])
    _, models = _recovered(tmp_path, pst)
    assert [a.filename for a in models["t"].attachments] == [n.replace('"', "'") for n in NAMES]


@has_readpst
def test_an_attachment_without_a_name_is_kept(tmp_path):
    """readpst marks it "inline", and it was taken for part of the body."""
    pst = PstFile()
    pst.item(pst.folder("Inbox"), "IPM.Note", "s", files=[(None, b"%PDF-1.4 one"), ("ok.txt", b"hi"), (None, b"plain words")])
    tree = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "extract")
    (path,) = tree.rglob("*.eml")
    model = parse.parse_eml(path)
    # readpst writes them last to first.
    assert [(a.filename, a.content) for a in model.attachments] == [
        ("Unnamed attachment.txt", b"plain words"), ("ok.txt", b"hi"), ("Unnamed attachment 2.pdf", b"%PDF-1.4 one")]  # fmt: skip
