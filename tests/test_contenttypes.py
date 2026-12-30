"""--only: a run limited to some kinds of content, which says what it left out."""

from __future__ import annotations

import argparse
import csv
import json

import pytest

from pst2pdf import cli, contenttypes, extract, natives, recover, report
from pst2pdf.model import MessageModel

from conftest import make_message, write_eml
from pstfile import TEXT, TIME, PstFile, filetime, WHEN
from test_recover import _log, _seen, has_libpff, has_readpst
from test_volumes import _options, fake_render, recorded_render  # noqa: F401 - fixtures


def _model(**kw) -> MessageModel:
    return MessageModel(**{**dict(source=None, folder="", subject="", from_addr="", to_addrs="", cc_addrs="", date=None, body_html=""), **kw})


# -- the option ----------------------------------------------------------------


def test_types_are_named_in_any_case_and_order():
    assert contenttypes.parse_list(" Teams,email,teams ") == ["email", "teams"]
    assert contenttypes.parse_list("other,calendar,teams,email") == []  # everything, as without the option


@pytest.mark.parametrize("text", ["", ",", "chat", "email,chat"])
def test_an_unknown_type_is_refused(text):
    with pytest.raises(argparse.ArgumentTypeError, match="choose from email, teams, calendar, other"):
        contenttypes.parse_list(text)


# -- what an item is -------------------------------------------------------------


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, "email"),
    ({"message_class": "IPM.Note.SMIME"}, "email"),
    ({"message_class": "REPORT.IPM.Note.NDR"}, "email"),
    ({"message_class": "IPM.Schedule.Meeting.Request"}, "calendar"),
    ({"message_class": "ipm.schedule.meeting.resp.pos"}, "calendar"),
    ({"kind": "calendar"}, "calendar"),
    ({"message_class": "IPM.Appointment", "item_type": "Calendar item"}, "calendar"),
    ({"message_class": "IPM.SkypeTeams.Message", "item_type": "Teams message"}, "teams"),
    ({"message_class": "IPM.AppointmentSnapshot.SkypeTeams.Meeting", "item_type": "Outlook item"}, "teams"),
    ({"message_class": "IPM.Task", "item_type": "Task"}, "other"),
    ({"message_class": "", "item_type": "Outlook item"}, "other"),
])
def test_the_type_of_an_item(fields, expected):
    assert contenttypes.type_of(_model(**fields)) == expected


@pytest.mark.parametrize(("fields", "expected"), [
    ({}, "Email"),
    ({"message_class": "IPM.Schedule.Meeting.Canceled"}, "Invite"),
    ({"message_class": "IPM.Schedule.Meeting.Request", "item_type": "Meeting message"}, "Invite"),
    ({"kind": "calendar"}, "Calendar"),
    ({"message_class": "IPM.AppointmentSnapshot.SkypeTeams.Meeting", "item_type": "Outlook item"}, "Teams"),
    ({"message_class": "IPM.Task", "item_type": "Task"}, "Task"),
    ({"message_class": "IPM.Activity", "item_type": "Journal entry"}, "Journal"),
    ({"message_class": "IPM.Jane.Doe", "item_type": "Outlook item"}, "Other"),  # never the class itself
])
def test_the_word_for_an_item(fields, expected):
    assert contenttypes.label(_model(**fields)) == expected


def test_only_mail_never_matched_may_be_an_invitation():
    assert contenttypes.may_hide_invitations([_model()])
    assert not contenttypes.may_hide_invitations([_model(node_id=5), _model(kind="calendar")])


# -- which file is which item ------------------------------------------------------


def _line(text: str) -> bytes:
    return f"000008 No Function {text}\n".encode()


def _item(nid: int, message_class: str) -> list[bytes]:
    return [_seen(nid, "x"), _line(f"libpst.c(2295) Message class {message_class} [1] "), _line("readpst.c(324) Processing Email")]


FOLDERS = [
    _line("readpst.c(897) about to try creating Personal"),
    _seen(0x8062, 'Processing Folder "Inbox"'), _line("readpst.c(897) about to try creating Inbox"),
    _seen(0x8082, 'Processing Folder "Sub"'), _line("readpst.c(897) about to try creating Sub"),
    _line("readpst.c(897) about to try creating Sub1"),  # "Sub" was taken
    *_item(0x24, "IPM.Schedule.Meeting.Request"),
    _line("libpst.c(2295) Message class IPM.Note [1] "),  # attached to that one
    _line("readpst.c(2396) processed item count for folder Sub is 1, skipped 0, total 1 "),
    _seen(0x80A2, 'Processing Folder "Empty"'),  # makes no directory, but takes a number
    _seen(0x44, "x"), _line("libpst.c(2340) Raw Subject - 1 - libpst.c(1) Message class IPM.Schedule.Fake [1]"),
    _line("libpst.c(2295) Message class IPM.Note [1] "), _line("readpst.c(324) Processing Email"),
]


def _files(tmp_path, *names):
    for name in names:
        write_eml(make_message(), tmp_path / "tree" / name)
    return tmp_path / "tree"


def test_the_log_says_which_file_is_which_item(tmp_path):
    (tmp_path / "tree/Personal/Inbox/Sub1").mkdir(parents=True)
    tree = _files(tmp_path, "Personal/Inbox/Sub1/1.eml", "Personal/Inbox/3.eml", "Personal/Inbox/item-64.eml")
    assert _log(tmp_path, FOLDERS).files(tree) == {
        "Personal/Inbox/Sub1/1.eml": (0x24, "IPM.Schedule.Meeting.Request"), "Personal/Inbox/3.eml": (0x44, "IPM.Note"),
    }


def test_a_log_that_is_one_number_off_says_nothing(tmp_path):
    (tmp_path / "tree/Personal/Inbox/Sub1").mkdir(parents=True)
    assert _log(tmp_path, FOLDERS).files(_files(tmp_path, "Personal/Inbox/Sub1/1.eml", "Personal/Inbox/2.eml")) == {}


@has_libpff
@has_readpst
def test_the_real_log_matches_every_file(tmp_path):
    """Folders that share a name, hold nothing, or have names no file may have."""
    pst = PstFile()
    inbox = pst.folder("Inbox")
    folders = [inbox, pst.folder("Inbox"), pst.folder("A/B: c?"), pst.folder("Zoë 中"), pst.folder("x ", inbox), pst.folder("x", inbox),
               pst.folder("..", inbox), pst.folder("", inbox)]
    pst.folder("Empty", inbox)
    kinds = ["IPM.Note", "IPM.Schedule.Meeting.Request", "IPM.Task", "IPM.Activity", "IPM.Contact"]
    expected = {}
    for i in range(40):
        kind = kinds[i % 5]
        extra = {"IPM.Contact": {"p3A06": (TEXT, "Jo")}, "IPM.Activity": {"p8700": (TEXT, "x")}}.get(kind, {})
        nid = pst.item(folders[i % 8], kind, f"item {i}", **extra)
        expected[nid] = (kind, f"item {i}")
    tree = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "extract")
    files = recover.load_report(tree)["files"]
    assert {c for _, c in files.values()} == {"IPM.Note", "IPM.Schedule.Meeting.Request", "IPM.Activity", "IPM.Contact"}
    for name, (nid, message_class) in files.items():
        kind, subject = expected[nid]
        assert message_class == kind
        if not name.endswith(".vcf"):
            assert f"{subject}\n" in (tree / name).read_text().replace("\r", "")


# -- a run -------------------------------------------------------------------------


def _tree(tmp_path, known=True):
    """An email, an invitation (twice), and two items recover.py wrote."""
    tree = tmp_path / "extract"
    inbox = tree / "Inbox"
    inbox.mkdir(parents=True)
    write_eml(make_message(subject="Mail"), inbox / "1.eml")
    for i in (2, 3):
        write_eml(make_message(subject="Join us", attachments=[("plan.txt", b"x")]), inbox / f"{i}.eml")
    for nid, kind, subject in ((0x64, "IPM.SkypeTeams.Message", "Chat"), (0x84, "IPM.Task", "Chore")):
        header = recover.base64.b64encode(json.dumps({"type": recover._label(kind), "details": [], "class": kind}).encode()).decode()
        (inbox / f"item-{nid:x}.eml").write_bytes(f"{recover.ITEM_HEADER}: {header}\r\nSubject: {subject}\r\n\r\nx".encode())
    rows = [{"id": nid, "folder": "Inbox", "type": "Teams message", "subject": s, "shown": True, "problem": True, "reason": "lost a file"}
            for nid, s in ((0x24, "Mail"), (0x64, "Chat"))]
    found = {"checked": True, "not_shown": rows}
    if known:
        found["files"] = {"Inbox/1.eml": [0x24, "IPM.Note"], "Inbox/2.eml": [0x44, "IPM.Schedule.Meeting.Request"],
                          "Inbox/3.eml": [0xA4, "IPM.Schedule.Meeting.Request"]}
    recover.report_path(tree).write_text(json.dumps(found))
    return tree


def _rows(out):
    with (out / report.MESSAGE_LIST_NAME).open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def _guide(rendered):
    return " ".join(next(h for h in rendered if "What this run found" in h).split())


def test_only_the_chosen_types_reach_the_volumes(tmp_path, recorded_render):  # noqa: F811
    out = tmp_path / "out"
    stats = cli.build_volumes(_tree(tmp_path), out, _options(only=["teams"]), tmp_path / "work")
    assert (stats["messages_found"], stats["messages"], stats["attachments"], stats["errors"]) == (1, 1, 0, 0)
    assert stats["left_out"] == {"email": 1, "calendar": 2, "other": 1}
    rows = _rows(out)
    assert [(r["message"], r["type"], r["subject"], r["copies"], r["status"].split(":")[0]) for r in rows] == [
        ("1", "Teams message", "Chat", "1", "In the volumes"),
        ("", "Teams message", "Chat", "", "In the volumes, but incomplete"),
        ("", "Message", "Mail", "1", "Left out"),
        ("", "Meeting message", "Join us", "2", "Left out"),
        ("", "Task", "Chore", "1", "Left out"),
    ]
    assert rows[3]["attachment_details"] == "1. plan.txt" and rows[3]["volume"] == ""
    guide = _guide(recorded_render)
    assert "This run was limited to Teams messages." in guide
    assert ("It left out 1 email message, 2 calendar items and meeting invitations, and 1 task, note or other item, "
            "extra copies included. The message list has a row for each") in guide
    assert "treated as email" not in guide
    # Nothing that could be released says so, or names what was left out.
    for page in recorded_render:
        if "What this run found" not in page:
            assert "limited to" not in page and "Join us" not in page and "Chore" not in page
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["options"]["only"] == ["teams"] and manifest["counts"]["left_out"] == stats["left_out"]


def test_an_invitation_is_not_email(tmp_path, recorded_render):  # noqa: F811
    stats = cli.build_volumes(_tree(tmp_path), tmp_path / "out", _options(only=["email"]), tmp_path / "work")
    assert [r["subject"] for r in _rows(tmp_path / "out") if r["message"]] == ["Mail"]
    assert stats["messages_incomplete"] == 1  # the chat's missing file does not matter here


@pytest.mark.parametrize(("only", "subjects", "said"), [
    (["email"], {"Mail", "Join us"}, True), (["email", "calendar"], {"Mail", "Join us"}, False), (["teams"], {"Chat"}, False),
])
def test_invitations_that_cannot_be_told_apart_count_as_email(tmp_path, recorded_render, only, subjects, said):  # noqa: F811
    cli.build_volumes(_tree(tmp_path, known=False), tmp_path / "out", _options(only=only), tmp_path / "work")
    assert {r["subject"] for r in _rows(tmp_path / "out") if r["message"]} == subjects
    assert ("could not be told from email" in _guide(recorded_render)) == said


def test_without_the_option_nothing_is_said(tmp_path, recorded_render):  # noqa: F811
    stats = cli.build_volumes(_tree(tmp_path), tmp_path / "out", _options(), tmp_path / "work")
    assert stats["messages"] == 4 and stats["left_out"] == {}
    assert "limited to" not in _guide(recorded_render) and "chosen types" not in _guide(recorded_render)


@pytest.mark.parametrize("mode", ["survey", "triage"])
def test_a_survey_and_a_triage_run_say_it_too(tmp_path, recorded_render, mode):  # noqa: F811
    out = tmp_path / "out"
    cli.build_volumes(_tree(tmp_path), out, _options(only=["calendar"], **{mode: True}), tmp_path / "work")
    page = " ".join(next(h for h in recorded_render if "This run was limited to" in h).split())
    assert "limited to calendar items and meeting invitations." in page and "It left out 1 email message, 1 Teams message" in page
    assert "message list has a row for each" not in page  # neither writes one
    if mode == "triage":
        assert "plan.txt" in (out / natives.INDEX_CSV_NAME).read_text("utf-8-sig")


def test_an_archive_with_none_of_the_types_stops_the_run(tmp_path, fake_render):  # noqa: F811
    tree = _tree(tmp_path)
    for path in tree.rglob("item-*"):
        path.unlink()
    with pytest.raises(contenttypes.NothingSelected, match="holds no Teams messages.*\n.*1 email message and 2 calendar"):
        cli.build_volumes(tree, tmp_path / "out", _options(only=["teams"]), tmp_path / "work")
    assert not (tmp_path / "out" / report.START_HERE_NAME).exists()


@has_libpff
@has_readpst
def test_a_real_archive_is_split_by_type(tmp_path, fake_render):  # noqa: F811
    pst = PstFile()
    inbox = pst.folder("Inbox")
    for i, kind in enumerate(("IPM.Note", "IPM.Schedule.Meeting.Request", "IPM.SkypeTeams.Message", "IPM.Task", "IPM.Schedule.Meeting.Canceled")):
        pst.item(inbox, kind, f"item {i}", p0060=(TIME, filetime(WHEN)))
    tree = extract.extract_pst(pst.write(tmp_path / "a.pst"), tmp_path / "extract")
    for only, expected in (("email", {0}), ("calendar", {1, 4}), ("teams", {2}), ("other", {3})):
        out = tmp_path / only
        stats = cli.build_volumes(tree, out, _options(only=[only]), tmp_path / f"work-{only}")
        assert {r["subject"] for r in _rows(out) if r["message"]} == {f"item {i}" for i in expected}
        assert stats["types_known"] and sum(stats["left_out"].values()) == 5 - len(expected)
        assert {r["status"].split(":")[0] for r in _rows(out) if not r["message"]} == {"Left out"}
