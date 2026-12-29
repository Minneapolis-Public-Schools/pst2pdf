"""Organizers and attendees read from the .pst into readpst's .ics files."""

import io
import struct
import subprocess
import sys
import types
from datetime import datetime

import pytest

from pst2pdf import calpeople, cli, render, report
from pst2pdf.calendar import parse_ics

READPST_ICS = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:LibPST v0.6.76\nBEGIN:VEVENT\nUID:{uid:#x}\n"
    "SUMMARY:{subject}\nDTSTART;VALUE=DATE-TIME:20260417T160000Z\n"
    "BEGIN:VALARM\nTRIGGER:-PT15M\nACTION:DISPLAY\nDESCRIPTION:Reminder\nEND:VALARM\n"
    "END:VEVENT\nEND:VCALENDAR\n"
)
START = int((datetime(2026, 4, 17, 16) - datetime(1601, 1, 1)).total_seconds()) * 10**7  # a FILETIME
MESSAGE_A, MESSAGE_B, FOLDER = 0x200024, 0x200044, 0x8082


# -- a .pst reduced to its header, two B-trees and the subnode blocks --------


def _page(entries, size, level, ansi):
    body = b"".join(e.ljust(size, b"\0") for e in entries)
    at = 496 if ansi else 488
    return body.ljust(at, b"\0") + bytes([len(entries), 20, size, level]) + bytes(512 - at - 4)


def _pst(ansi=False, version=None) -> bytes:
    """Message A: data block 0x12, subnodes 0x20 and 0x24 behind a two-level
    subnode tree. Message B: data block 0x30, and it shares 0x40 with A. The
    folder owns 0x50."""
    i = "I" if ansi else "Q"
    pad = b"" if ansi else bytes(4)
    three, two, blk = f"<{i * 3}", f"<{i * 2}", f"<{i * 2}H"
    leaf = struct.pack("<BBH", 2, 0, 3) + pad + b"".join(
        struct.pack(three, nid, bid, 0) for nid, bid in ((0x692, 0x20), (0x8025, 0x24), (0x8045, 0x40)))
    inner = struct.pack("<BBH", 2, 1, 1) + pad + struct.pack(two, 0x692, 0x62)
    leaf_b = struct.pack("<BBH", 2, 0, 1) + pad + struct.pack(three, 0x692, 0x40, 0)
    nodes = [(MESSAGE_A, 0x12, 0x66), (MESSAGE_B, 0x30, 0x6A), (FOLDER, 0x50, 0)]
    # 0: header, 1024: node root, 1536: node leaf, 2048: block leaf, then the blocks
    blocks = [(0x62, 2560, leaf), (0x66, 2816, inner), (0x6A, 3072, leaf_b)]
    size = 12 if ansi else 24
    header = bytearray(1024)
    header[:4] = b"!BDN"
    struct.pack_into("<H", header, 10, version or (14 if ansi else 23))
    if ansi:
        struct.pack_into("<I", header, 188, 1024)
        struct.pack_into("<I", header, 196, 2048)
    else:
        struct.pack_into("<Q", header, 224, 1024)
        struct.pack_into("<Q", header, 240, 2048)
    out = bytearray(4096)
    out[:1024] = header
    out[1024:1536] = _page([struct.pack(three, FOLDER, 1, 1536)], size, 1, ansi)
    out[1536:2048] = _page([struct.pack(three, *n) for n in nodes], 16 if ansi else 32, 0, ansi)
    out[2048:2560] = _page([struct.pack(blk, bid, at, len(data)) for bid, at, data in blocks], size, 0, ansi)
    for _, at, data in blocks:
        out[at : at + len(data)] = data
    return bytes(out)


@pytest.mark.parametrize("ansi", [False, True])
def test_block_owners(ansi):
    owners = calpeople._block_owners(io.BytesIO(_pst(ansi)))
    assert owners[0x12] == owners[0x20] == owners[0x24] == {MESSAGE_A}
    assert owners[0x30] == {MESSAGE_B}
    assert owners[0x40] == {MESSAGE_A, MESSAGE_B}  # ambiguous, so never used
    assert 0x50 not in owners  # a folder is not a message


def test_block_owners_refuses_what_it_cannot_read():
    with pytest.raises(ValueError):
        calpeople._block_owners(io.BytesIO(b"not a pst"))
    with pytest.raises(ValueError):
        calpeople._block_owners(io.BytesIO(_pst(version=36)))
    looped = bytearray(_pst())
    struct.pack_into("<Q", looped, 1024 + 16, 1024)  # the root's child is the root
    with pytest.raises(ValueError):
        calpeople._block_owners(io.BytesIO(bytes(looped)))


# -- a stand-in for libpff ---------------------------------------------------


class Entry:
    def __init__(self, key, value):
        self.entry_type = key
        self.value_type = 0x1F if isinstance(value, str) else 0x14
        self.data_as_string = value if isinstance(value, str) else None
        self.data = value.encode("utf-16-le") if isinstance(value, str) else value.to_bytes(8, "little")


class Records:
    def __init__(self, *rows):
        self.rows = [[Entry(k, v) for k, v in row.items()] for row in rows]
        self.number_of_record_sets = len(self.rows)

    def get_record_set(self, i):
        row = self.rows[i]
        return types.SimpleNamespace(number_of_entries=len(row), get_entry=lambda j: row[j])


class Item(Records):
    def __init__(self, identifier, props, recipients=None):
        super().__init__(props)
        self.identifier = identifier
        if recipients is not None:
            self.recipients = Records(*recipients)


ALICE = {0x0042: "Alice Example", 0x5D02: "Alice@example.com", 0x0065: "/O=EXCHANGELABS/CN=RECIPIENTS/CN=1-ALICE"}
RECIPIENTS = [
    {0x3001: "Alice Example", 0x39FE: "alice@example.com", 0x0C15: 1, 0x5FFD: 3},
    {0x3001: "Dan Optional", 0x39FE: "dan@example.com", 0x0C15: 2, 0x5FFD: 1},
    {0x3001: "Example, Bob", 0x39FE: "bob@example.com", 0x0C15: 1, 0x5FFD: 1},
    {0x3001: "carol@example.com", 0x3003: "carol@example.com", 0x0C15: 1},
    {0x3001: "Erin Internal", 0x3003: "/o=ExchangeLabs/cn=Recipients/cn=2-erin", 0x0C15: 1},
]


def _run(tmp_path, monkeypatch, items, uid=0x20, subject="Planning meeting"):
    pst = tmp_path / "archive.pst"
    pst.write_bytes(_pst())
    tree = tmp_path / "tree"
    tree.mkdir()
    ics = tree / "1.ics"
    ics.write_text(READPST_ICS.format(uid=uid, subject=subject), newline="")
    folder = types.SimpleNamespace(
        number_of_sub_messages=len(items), get_sub_message=lambda i: items[i], number_of_sub_folders=0)
    root = types.SimpleNamespace(
        number_of_sub_messages=0, number_of_sub_folders=1, get_sub_folder=lambda i: folder)
    archive = types.SimpleNamespace(open=lambda p: None, close=lambda: None, get_root_folder=lambda: root)
    monkeypatch.setitem(sys.modules, "pypff", types.SimpleNamespace(file=lambda: archive))
    return calpeople._add_people(pst, tree), ics


def test_people_reach_the_page_and_the_index(tmp_path, monkeypatch):
    item = Item(MESSAGE_A, {0x0037: "Planning meeting", **ALICE}, RECIPIENTS)
    counts, ics = _run(tmp_path, monkeypatch, [item])
    assert counts == (1, 1)
    model = parse_ics(ics)
    assert model.subject == "Planning meeting"
    assert model.from_addr == "Alice Example <alice@example.com>"
    # The organizer is not repeated, optional attendees come last, and an
    # Exchange address is never shown.
    assert render.split_addresses(model.to_addrs) == [
        "Example, Bob <bob@example.com>", "carol@example.com", "Erin Internal", "Dan Optional <dan@example.com>"]
    assert "exchangelabs" not in ics.read_text().lower()
    assert report._names(model.from_addr) == "Alice Example"
    assert {p.address for p in model.participants} == {
        "alice@example.com", "bob@example.com", "carol@example.com", "", "dan@example.com"}


def test_an_appointment_without_attendees_shows_its_organizer(tmp_path, monkeypatch):
    _, ics = _run(tmp_path, monkeypatch, [Item(MESSAGE_A, {0x0037: "Planning meeting", **ALICE})])
    model = parse_ics(ics)
    assert model.from_addr == "Alice Example <alice@example.com>" and model.to_addrs == ""


def test_display_names_stand_in_for_a_missing_recipient_table(tmp_path, monkeypatch):
    props = {0x0037: "Planning meeting", **ALICE, 0x0E04: "Alice Example; Bob Example", 0x0E03: "Dan Optional"}
    _, ics = _run(tmp_path, monkeypatch, [Item(MESSAGE_A, props)])
    assert parse_ics(ics).to_addrs == "Bob Example, Dan Optional"


def test_people_never_go_to_an_item_that_does_not_match(tmp_path, monkeypatch):
    props = {0x0037: "Something else", 0x0060: START + 10**12, **ALICE}
    counts, ics = _run(tmp_path, monkeypatch, [Item(MESSAGE_A, props)])
    assert counts == (0, 1) and "ORGANIZER" not in ics.read_text()


def test_a_block_two_items_share_matches_neither(tmp_path, monkeypatch):
    items = [Item(n, {0x0037: "Planning meeting", **ALICE}) for n in (MESSAGE_A, MESSAGE_B)]
    counts, ics = _run(tmp_path, monkeypatch, items, uid=0x40)
    assert counts == (0, 1) and "ORGANIZER" not in ics.read_text()


def test_start_time_alone_is_enough(tmp_path, monkeypatch):
    # An old archive's subject may be in a code page readpst converts differently.
    props = {0x0037: "Pl\u00e4n", 0x0060: START, **ALICE}
    counts, _ = _run(tmp_path, monkeypatch, [Item(MESSAGE_A, props)], subject="Pl?n")
    assert counts == (1, 1)


def test_a_display_name_cannot_add_lines_or_parameters(tmp_path, monkeypatch):
    name = 'Eve "x"\r\nSUMMARY:changed ^n \\ end'
    props = {0x0037: "Planning meeting", 0x0042: name, 0x5D02: "eve@example.com"}
    _, ics = _run(tmp_path, monkeypatch, [Item(MESSAGE_A, props)])
    model = parse_ics(ics)
    assert model.subject == "Planning meeting"
    assert model.from_addr == "Eve 'x' SUMMARY:changed ^n \\ end <eve@example.com>"


@pytest.mark.parametrize("failure", ["exit", "timeout"])
def test_a_crash_or_hang_never_ends_the_run(tmp_path, monkeypatch, caplog, failure):
    (tmp_path / "1.ics").write_text("x")
    (tmp_path / "2.ics.part").write_text("half")

    def run(cmd, **kwargs):
        assert kwargs["timeout"]
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, -11, "", "")

    monkeypatch.setattr(calpeople.subprocess, "run", run)
    calpeople.add_people(tmp_path / "a.pst", tmp_path)
    assert "could not all be read" in caplog.text
    assert not (tmp_path / "2.ics.part").exists() and (tmp_path / "1.ics").exists()


def test_the_real_process_reports_a_file_it_cannot_open(tmp_path, caplog):
    (tmp_path / "1.ics").write_text(READPST_ICS.format(uid=0x20, subject="s"))
    (tmp_path / "a.pst").write_bytes(b"not a pst")
    calpeople.add_people(tmp_path / "a.pst", tmp_path)
    assert "could not all be read (exit 1)" in caplog.text


def test_items_without_people_are_counted(tmp_path):
    (tmp_path / "1.ics").write_text(READPST_ICS.format(uid=1, subject="Alone"))
    (tmp_path / "2.ics").write_text(
        READPST_ICS.format(uid=2, subject="Led").replace("SUMMARY", "ORGANIZER:mailto:a@example.com\nSUMMARY"))
    stats = {"calendar_items": 0, "calendar_without_people": 0, "skipped_non_mail": 0, "errors": 0}
    cli.parse_tree(tmp_path, stats)
    assert stats["calendar_items"] == 2 and stats["calendar_without_people"] == 1 and stats["errors"] == 0
