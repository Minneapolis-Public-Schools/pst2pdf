"""scripts/teams_fields.py: what an archive records about its Teams chats, in counts."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from pstfile import BINARY, TEXT, TIME, PstFile, filetime, datetime
from test_recover import has_libpff

_spec = importlib.util.spec_from_file_location("teams_fields", Path(__file__).parent.parent / "scripts" / "teams_fields.py")
teams_fields = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(teams_fields)

CHATS = ["19:secretalpha@thread.v2", "19:secretbeta_guid@unq.gbl.spaces"]


def _archive(tmp_path) -> Path:
    """Six messages in two chats over two days, one subject on all, and an email."""
    pst = PstFile(encoded=True)
    folder = pst.folder("Secretfolder")
    for i in range(6):
        chat = i % 2
        pst.item(
            folder, "IPM.SkypeTeams.Message", "Secretsubject", to="Secretjane; Secretbob" if chat else "Secretann", body="Secretbody " * (i * 20),
            files=[("Secretfile.txt", b"x")] if i == 0 else [], p0039=(TIME, filetime(datetime(2026, 3, 1 + i // 4, 12, i))),
            p0C1A=(TEXT, ["Secretpat", "Secretjane"][chat]), p0042=None, p1035=(TEXT, f"<secret{i}@x>"),
            p0071=(BINARY, bytes([chat]) * 22 + bytes([i]) * 5), p8002=(TEXT, f'{{"thread":"{CHATS[chat]}"}}'),
        )
    pst.item(folder, "IPM.Note", "Secretmail")
    return pst.write(tmp_path / "Secretname.pst")


@has_libpff
def test_the_field_that_names_the_chat_is_found(tmp_path):
    found = teams_fields.read(_archive(tmp_path))
    assert (found["items"], found["read"], found["unreadable"], len(found["messages"])) == (7, 7, 0, 6)
    assert list(found["threads"]) == [0x8002]
    group = teams_fields._grouping(found["threads"][0x8002], found["messages"])
    assert group == {"filled": 6, "groups": 2, "several": 2, "largest": 3, "together": 1.0, "days": 4}
    index = teams_fields._grouping(found["fields"]["the first 22 bytes of ConversationIndex"], found["messages"])
    assert index["groups"] == 2


@has_libpff
def test_the_report_holds_no_value_from_the_archive(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv(teams_fields.INSIDE, "1")
    assert teams_fields.main([str(_archive(tmp_path))]) == 0
    text = capsys.readouterr().out
    assert "secret" not in text.lower() and "19:" not in text and "@" not in text
    assert "Teams items read: 6" in text and "6 IPM.SkypeTeams.Message" in text
    line = next(row for row in text.splitlines() if row.endswith("number 0x811f (0x8002)"))
    assert line.split()[:6] == ["100%", "2", "2", "3", "100%", "4"]
    assert "Different on every message: " in text and "InternetMessageId (0x1035)" in text


@has_libpff
def test_an_archive_without_teams_messages_says_so(tmp_path):
    pst = PstFile()
    pst.item(pst.folder("Inbox"), "IPM.Note", "x")
    assert "There are no Teams messages" in teams_fields.report(teams_fields.read(pst.write(tmp_path / "a.pst")))


def test_a_failure_does_not_quote_the_archive(tmp_path, monkeypatch):
    def read(path):
        raise ValueError("Secretname")

    monkeypatch.setenv(teams_fields.INSIDE, "1")
    monkeypatch.setattr(teams_fields, "read", read)
    (tmp_path / "a.pst").write_bytes(b"x")
    with pytest.raises(SystemExit, match=r"could not be read \(ValueError\)$"):
        teams_fields.main([str(tmp_path / "a.pst")])
