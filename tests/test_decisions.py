"""--decisions: the reviewers' per-attachment decisions, read from the survey CSV."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from pst2pdf import cli, decisions, render, survey
from pst2pdf.model import Attachment, BatesSpec, Options

from conftest import make_message, write_eml
from test_volumes import _fake_render_pdf

CENTRAL = timezone(timedelta(hours=-5))


def _csv(path: Path, rows: list[dict], columns=survey.CSV_COLUMNS, encoding="utf-8-sig", delimiter=",") -> Path:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(columns), delimiter=delimiter, lineterminator="\r\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in columns})
    path.write_bytes(buf.getvalue().encode(encoding))
    return path


def _entries(*messages):
    """(date, [(filename, bytes)]) per message, as organize would hand them on.
    Message N's subject is "Report N"."""
    return [
        SimpleNamespace(
            model=SimpleNamespace(
                parts=[],
                date=date, subject=f"Report {seq}", attachments=[Attachment(n, b, "text/plain") for n, b in atts]
            )
        )
        for seq, (date, atts) in enumerate(messages, start=1)
    ]


def _day(n: int) -> datetime:
    return datetime(2026, 3, 1, 7, 30, tzinfo=CENTRAL) + timedelta(days=n)


# --- reading the file ---------------------------------------------------------------


def test_load_reads_only_rows_with_a_decision(tmp_path):
    path = _csv(
        tmp_path / "d.csv",
        [
            {"filename": "Daily summary.XLS", "sha256": "AB" * 32, "decision": "Latest", "note": "daily export"},
            {"filename": "notes.txt", "sha256": "cd" * 32},  # no decision: ignored
            {"filename": "DailyReport_*.xlsx", "decision": "latest"},
            {"sha256": "ef" * 32, "decision": "produce"},
        ],
    )
    rules = decisions.load(path)
    assert [(r.decision, r.filename, r.sha256, r.note) for r in rules] == [
        ("latest", "Daily summary.XLS", "ab" * 32, "daily export"),
        ("latest", "DailyReport_*.xlsx", "", ""),
        ("produce", "", "ef" * 32, ""),
    ]
    assert [r.line for r in rules] == [2, 4, 5]
    assert rules[1].pattern and not rules[0].pattern


def test_load_reads_excel_unicode_text(tmp_path):
    """Excel's "Unicode Text" save is tab-separated UTF-16."""
    path = _csv(tmp_path / "d.txt", [{"filename": "a.xls", "decision": "latest"}], encoding="utf-16", delimiter="\t")
    assert [(r.filename, r.decision) for r in decisions.load(path)] == [("a.xls", "latest")]


@pytest.mark.parametrize(
    "row, message",
    [
        ({"filename": "a.xls", "decision": "keep newest"}, "unknown decision 'keep newest'"),
        ({"decision": "latest"}, "no filename or sha256"),
    ],
)
def test_load_rejects_bad_rows_with_their_line(tmp_path, row, message):
    path = _csv(tmp_path / "d.csv", [{"filename": "ok.txt"}, row])
    with pytest.raises(ValueError, match=f"d.csv:3: .*{message}"):
        decisions.load(path)


def test_load_needs_a_decision_column(tmp_path):
    path = _csv(tmp_path / "d.csv", [{"filename": "a"}], columns=("filename", "sha256"))
    with pytest.raises(ValueError, match="no 'decision' column"):
        decisions.load(path)


# --- applying the rules ---------------------------------------------------------------


def test_latest_keeps_the_copy_from_the_most_recent_message():
    entries = _entries(
        (_day(2), [("Daily summary.XLS", b"v2")]),
        (_day(0), [("Daily summary.XLS", b"v0")]),
        (_day(5), [("daily summary.xls", b"v5")]),  # case differs: same report
        (_day(1), [("Daily summary.XLS", b"v1"), ("other.txt", b"x")]),
        (_day(3), [("Daily summary.XLS", b"v5")]),  # the latest bytes, sent earlier too
    )
    rules = [decisions.Rule(2, "latest", "Daily summary.XLS", "")]
    outcome = decisions.apply(entries, rules)
    v = {name: Attachment("x", name.encode(), "").sha256 for name in ("v0", "v1", "v2", "v5", "x")}
    assert set(outcome.withheld) == {v["v0"], v["v1"], v["v2"]}
    assert outcome.kept == {2: [v["v5"]]}
    assert outcome.matched == {2: 5}
    w = outcome.withheld[v["v0"]]
    assert (w.copies, w.kept_seq, w.kept_date) == (4, 3, _day(5))  # message 3 is the first to show v5 in full
    # A count of copies on a released page says how much was collected.
    assert "an earlier copy of the recurring report “daily summary.xls”" in w.reason()
    assert "4" not in w.reason()
    # The note page is released, so it names the message by date and subject;
    # the exceptions table below keeps the number.
    assert "only the latest is included, attached to the message of March 6, 2026, “Report 3”" in w.reason()
    assert "message 3" not in w.reason()
    assert w.reason().startswith("it was withheld at the reviewer's direction: it is an earlier copy")
    assert w.reason("the records custodian").startswith("it was withheld at the direction of the records custodian: it is an earlier copy")
    assert w.summary() == (
        "Withheld: an earlier copy of a recurring report (4 copies); the latest is attached to message 3 (March 6, 2026)"
    )


def test_a_pattern_covers_names_that_change_daily_and_files_from_zips():
    entries = _entries(
        (_day(0), [("DailyReport_2026-03-01.xlsx", b"a")]),
        (_day(1), [("DailyReport_2026-03-02.xlsx", b"b")]),
        (_day(2), [("export.zip/DailyReport_2026-03-03.xlsx", b"c")]),
        (_day(3), [("Weekly report.xlsx", b"d")]),
    )
    outcome = decisions.apply(entries, [decisions.Rule(9, "latest", "dailyreport_*.XLSX", "", "superseded daily")])
    sha = {k: Attachment("x", k, "").sha256 for k in (b"a", b"b", b"c", b"d")}
    assert set(outcome.withheld) == {sha[b"a"], sha[b"b"]}
    assert outcome.kept[9] == [sha[b"c"]]
    assert outcome.withheld[sha[b"a"]].reason().endswith("Note: superseded daily")


def test_a_sha256_row_groups_by_that_attachments_filename_and_produce_exempts():
    entries = _entries(
        (_day(0), [("roster.xls", b"a")]),
        (_day(1), [("roster.xls", b"b")]),
        (_day(2), [("roster.xls", b"c")]),
        (_day(3), [("other.xls", b"z")]),
    )
    sha = {k: Attachment("x", k, "").sha256 for k in (b"a", b"b", b"c")}
    rules = [decisions.Rule(2, "latest", "", sha[b"b"]), decisions.Rule(3, "produce", "", sha[b"a"])]
    outcome = decisions.apply(entries, rules)
    assert set(outcome.withheld) == {sha[b"b"]}  # a is exempt, c is the latest
    assert outcome.unmatched(rules) == []


def test_a_rule_that_matches_nothing_is_reported():
    rules = [decisions.Rule(4, "latest", "Staf Directory*.xls", "")]
    outcome = decisions.apply(_entries((_day(0), [("Daily summary.xls", b"a")])), rules)
    assert outcome.withheld == {} and outcome.unmatched(rules) == rules


def test_undated_copies_count_as_oldest():
    entries = _entries((None, [("r.xls", b"a")]), (_day(0), [("r.xls", b"b")]))
    outcome = decisions.apply(entries, [decisions.Rule(2, "latest", "r.xls", "")])
    assert list(outcome.withheld) == [Attachment("x", b"a", "").sha256]


# --- end to end -------------------------------------------------------------------------


@pytest.fixture
def recorded_render(monkeypatch):
    seen: list[str] = []

    def record(html: str, out_path: Path) -> int:
        seen.append(html)
        return _fake_render_pdf(html, out_path)

    monkeypatch.setattr(render, "render_pdf", record)
    return seen


def _report_tree(root: Path) -> None:
    """Five daily copies of one report (the last one sent twice), and a note."""
    inbox = root / "Inbox"
    inbox.mkdir(parents=True)
    for day in range(5):
        body = "\n".join(f"{1000 + i}\tDOE\tJANE\tday {day}" for i in range(3)).encode()
        write_eml(
            make_message(
                subject=f"Daily summary {day}",
                attachments=[("Daily summary.xls", body)],
                date=f"Mon, {day + 2:02d} Mar 2026 07:30:00 -0600",
            ),
            inbox / f"{day}.eml",
        )
    latest = "\n".join(f"{1000 + i}\tDOE\tJANE\tday 4" for i in range(3)).encode()
    write_eml(
        make_message(subject="Fwd: summary", attachments=[("Daily summary.xls", latest), ("notes.txt", b"hi")],
                     date="Mon, 09 Mar 2026 09:00:00 -0600"),
        inbox / "9.eml",
    )


def test_decisions_end_to_end(tmp_path, recorded_render, monkeypatch):
    extract_root = tmp_path / "extract"
    _report_tree(extract_root)
    rules_file = _csv(tmp_path / "decisions.csv", [{"filename": "Daily summary.xls", "decision": "latest", "note": "daily export."}])
    from pst2pdf import convert

    converted: list[str] = []
    real_submit = convert.Converter.submit
    monkeypatch.setattr(convert.Converter, "submit", lambda self, att: converted.append(att.filename) or real_submit(self, att))
    opts = Options(request_id="Request 1", jobs=1, bates=BatesSpec(prefix="T-"), decisions_file=rules_file)
    out = tmp_path / "out"
    stats = cli.build_volumes(extract_root, out, opts, tmp_path / "work")

    assert stats["errors"] == 0
    assert stats["attachments"] == 7
    assert stats["attachments_withheld"] == 4  # days 0-3; day 4 is produced, its forward cross-referenced
    assert stats["attachments_crossref"] == 1 and stats["attachments_converted"] == 2
    assert sorted(converted) == ["Daily summary.xls", "notes.txt"]  # withheld copies never converted

    notes = [h for h in recorded_render if "This attachment was withheld" in h]
    assert len(notes) == 4
    assert all("it is an earlier copy of the recurring report" in " ".join(n.split()) for n in notes)
    assert not any("5 copies" in n for n in notes)
    assert all("Note: daily export.</p>" in n for n in notes)  # the note's own period, not a second one
    assert not any("<th>Pages</th>" in n for n in notes)  # never converted: no count to give
    exceptions = " ".join(next(h for h in recorded_render if "Exceptions, page" in h).split())
    assert "4 attachments withheld at the reviewer" in exceptions  # no --withheld-by: the neutral wording
    # One row for the report, not one per copy; the manifest keeps them all.
    assert exceptions.count("Daily summary.xls") == 1
    assert (
        "Withheld: 4 attachments, earlier copies of a recurring report, each replaced by a note where it was attached "
        "(messages 1 to 4); the latest is attached to message 5 (March 6, 2026)" in exceptions
    )
    start_here = next(h for h in recorded_render if "Start here" in h and "What this run found" in h)
    assert "4 were earlier copies of a recurring report" in " ".join(start_here.split())

    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["counts"]["attachments_withheld"] == 4
    assert manifest["options"]["decisions_file"] is True
    (rule,) = manifest["decisions"]["rules"]
    assert (rule["line"], rule["decision"], rule["attachments_matched"]) == (2, "latest", 6)
    assert len(rule["withheld_sha256"]) == 4 and len(rule["kept_sha256"]) == 1
    withheld_rows = [e for e in manifest["exceptions"] if e["reason"].startswith("Withheld")]
    assert len(withheld_rows) == 4
    # One line each in the table; the full wording and the reviewers' note are on the note page.
    # Message 5 (March 6) shows the latest bytes in full; message 6 forwards
    # the same file on March 9 and cross-references it.
    assert withheld_rows[0]["reason"] == (
        "Withheld: an earlier copy of a recurring report (5 copies); the latest is attached to message 5 (March 6, 2026)"
    )


def test_survey_csv_carries_decisions_forward(tmp_path, recorded_render):
    extract_root = tmp_path / "extract"
    _report_tree(extract_root)
    sha_latest = Attachment("x", "\n".join(f"{1000 + i}\tDOE\tJANE\tday 4" for i in range(3)).encode(), "").sha256
    rules_file = _csv(
        tmp_path / "decisions.csv",
        [
            {"filename": "Daily summary.xls", "sha256": sha_latest, "decision": "latest"},
            {"filename": "DailyReport_*.xlsx", "decision": "latest", "note": "hand-added pattern"},
        ],
    )
    opts = Options(request_id="Request 1", jobs=1, survey=True, decisions_file=rules_file)
    stats = cli.build_volumes(extract_root, tmp_path / "out", opts, tmp_path / "work")
    rows = list(csv.DictReader(io.StringIO((tmp_path / "out" / survey.SURVEY_CSV_NAME).read_text(encoding="utf-8-sig"))))
    by_sha = {r["sha256"]: r for r in rows if r["sha256"]}
    assert by_sha[sha_latest]["decision"] == "latest"
    assert by_sha[sha_latest]["outcome"] == "produced: the latest of 5 copies"
    withheld = [r for r in rows if r["outcome"].startswith("withheld")]
    assert len(withheld) == 4 and all(r["type"] == "Withheld by decision" and r["pages"] == "0" for r in withheld)
    assert rows[-1]["filename"] == "DailyReport_*.xlsx" and rows[-1]["note"] == "hand-added pattern"
    # Fed back unchanged, the same rules come out.
    again = decisions.load(tmp_path / "out" / survey.SURVEY_CSV_NAME)
    assert [(r.decision, r.filename, r.sha256) for r in again] == [
        ("latest", "Daily summary.xls", sha_latest),
        ("latest", "DailyReport_*.xlsx", ""),
    ]
    assert stats["page_budget"].attachment_pages < 10


def test_cli_rejects_a_bad_decisions_file_before_converting(tmp_path, capsys):
    pst = tmp_path / "a.pst"
    pst.write_bytes(b"!BDN")
    bad = _csv(tmp_path / "d.csv", [{"filename": "a.xls", "decision": "oldest"}])
    with pytest.raises(SystemExit):
        cli.main([str(pst), str(tmp_path / "out"), "--decisions", str(bad)])
    assert "d.csv:2: unknown decision 'oldest'" in capsys.readouterr().err


def test_a_report_with_one_withheld_copy_reads_in_the_singular_and_keeps_its_size():
    from pst2pdf.report import ExceptionRow, group_withheld

    reason = "Withheld: an earlier copy of a recurring report (2 copies); the latest is attached to message 15 (March 3, 2026)"
    row = ExceptionRow(12, 1, "Weekly summary.pdf", 150000, "a" * 64, "application/pdf", reason, "", "", None, "Weekly summary", withheld=True)
    (grouped,) = group_withheld([row])
    assert (grouped.count, grouped.size) == (1, 150000)
    assert grouped.reason == (
        "Withheld: an earlier copy of a recurring report, replaced by a note where it was attached (message 12); "
        "the latest is attached to message 15 (March 3, 2026)"
    )


# --- omit -------------------------------------------------------------------------------


def test_load_needs_a_note_on_an_omit_row(tmp_path):
    path = _csv(tmp_path / "d.csv", [{"filename": "a.log", "sha256": "ab" * 32, "decision": "Omit"}])
    with pytest.raises(ValueError, match="d.csv:2: an omit row needs a note"):
        decisions.load(path)
    path = _csv(tmp_path / "d.csv", [{"filename": "a.log", "decision": "omit", "note": "Not responsive"}])
    assert [(r.decision, r.note) for r in decisions.load(path)] == [("omit", "Not responsive")]


def test_the_unknown_decision_message_lists_omit(tmp_path):
    path = _csv(tmp_path / "d.csv", [{"filename": "a.xls", "decision": "drop"}])
    with pytest.raises(ValueError, match="use latest, omit or produce"):
        decisions.load(path)


def test_omit_by_sha256_leaves_a_different_file_with_the_same_name():
    entries = _entries(
        (_day(0), [("Budget.xlsx", b"first budget")]),
        (_day(1), [("Budget.xlsx", b"second budget"), ("Budget.xlsx", b"first budget")]),
    )
    first = Attachment("x", b"first budget", "").sha256
    rules = [decisions.Rule(2, "omit", "Budget.xlsx", first, "Not responsive to the request")]
    outcome = decisions.apply(entries, rules)
    assert set(outcome.withheld) == {first}
    assert outcome.matched == {2: 2}  # both slots that carried those bytes
    assert outcome.kept == {}
    why = outcome.withheld[first]
    assert why.reason() == "Not responsive to the request."
    assert why.summary() == "Not included: Not responsive to the request."
    assert why.outcome() == "not included (omit)"


def test_omit_by_pattern_covers_every_matching_name_and_produce_exempts():
    entries = _entries(
        (_day(0), [("sync-0301.log", b"a"), ("notes.txt", b"n")]),
        (_day(1), [("sync-0302.log", b"b")]),
        (_day(2), [("jobs.zip/sync-0303.log", b"c")]),
    )
    sha = {k: Attachment("x", k, "").sha256 for k in (b"a", b"b", b"c", b"n")}
    rules = [
        decisions.Rule(2, "omit", "sync-*.log", "", "System logs, not public data."),
        decisions.Rule(3, "produce", "", sha[b"b"]),
    ]
    outcome = decisions.apply(entries, rules)
    assert set(outcome.withheld) == {sha[b"a"], sha[b"c"]}
    assert outcome.withheld[sha[b"a"]].reason() == "System logs, not public data."  # the note's own full stop, not a second


def test_an_earlier_rule_stands_between_omit_and_latest():
    entries = _entries(
        (_day(0), [("Daily.xls", b"d0")]),
        (_day(1), [("Daily.xls", b"d1")]),
        (_day(2), [("Daily.xls", b"d2")]),
    )
    d0 = Attachment("x", b"d0", "").sha256
    rules = [decisions.Rule(2, "omit", "", d0, "Out of scope"), decisions.Rule(3, "latest", "Daily.xls", "")]
    outcome = decisions.apply(entries, rules)
    assert isinstance(outcome.withheld[d0], decisions.Omitted)
    assert [type(w).__name__ for s, w in outcome.withheld.items() if s != d0] == ["Withheld"]
    assert outcome.withheld[Attachment("x", b"d1", "").sha256].copies == 2  # the omitted copy is not one of the report's


def test_omit_end_to_end(tmp_path, recorded_render, monkeypatch):
    extract_root = tmp_path / "extract"
    _report_tree(extract_root)
    rules_file = _csv(
        tmp_path / "decisions.csv",
        [{"filename": "Daily summary.xls", "decision": "omit", "note": "Not responsive to the request"}],
    )
    from pst2pdf import convert

    converted: list[str] = []
    real_submit = convert.Converter.submit
    monkeypatch.setattr(convert.Converter, "submit", lambda self, att: converted.append(att.filename) or real_submit(self, att))
    opts = Options(request_id="Request 1", jobs=1, bates=BatesSpec(prefix="T-"), decisions_file=rules_file)
    out = tmp_path / "out"
    stats = cli.build_volumes(extract_root, out, opts, tmp_path / "work")

    assert stats["errors"] == 0
    # Five distinct copies on six messages; the forward's copy gets its own note, not a cross-reference.
    assert stats["attachments_omitted"] == 6 and stats["attachments_withheld"] == 0
    assert stats["attachments_crossref"] == 0 and stats["attachments_converted"] == 1
    assert converted == ["notes.txt"]

    notes = [" ".join(h.split()) for h in recorded_render if "This attachment is not included" in h]
    assert len(notes) == 6
    assert all("<strong>Not included.</strong> Not responsive to the request.</p>" in n for n in notes)
    assert not any("at the direction" in n or "because" in n for n in notes)
    exceptions = " ".join(next(h for h in recorded_render if "Exceptions, page" in h).split())
    assert "6 attachments not included" in exceptions and "withheld at the direction" not in exceptions
    assert exceptions.count("Daily summary.xls") == 1
    assert (
        "Not included: 6 attachments (messages 1 to 6), each replaced by a note where it was attached. "
        "Not responsive to the request." in exceptions
    )
    start_here = " ".join(next(h for h in recorded_render if "Start here" in h and "What this run found" in h).split())
    assert "6 were not included as you directed. Each has a one-page note in its place giving your reason" in start_here

    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["counts"]["attachments_omitted"] == 6
    omitted = [e for e in manifest["exceptions"] if e["decision"] == "omit"]
    assert len(omitted) == 6 and omitted[0]["reason"] == "Not included: Not responsive to the request."
    (rule,) = manifest["decisions"]["rules"]
    assert (rule["decision"], rule["attachments_matched"], rule["kept_sha256"]) == ("omit", 6, [])
    assert len(rule["withheld_sha256"]) == 5


def test_a_single_omitted_attachment_keeps_its_row_as_it_is():
    from pst2pdf.report import ExceptionRow, group_withheld

    row = ExceptionRow(4, 1, "a.log", 99, "a" * 64, "text/plain", "Not included: Out of scope.", "", "", None, "Logs",
                       withheld=True, decision="omit")
    (grouped,) = group_withheld([row])
    assert grouped == row


# --- a withheld zip or attached email covers what is inside it ----------------------


def _sha(content: bytes) -> str:
    return Attachment("x", content, "").sha256


def test_omitting_a_zip_omits_the_files_inside_it():
    entries = _entries(
        (_day(0), [("case.zip", b"zip"), ("case.zip/memo.txt", b"memo"), ("case.zip/list.txt", b"list"), ("cover.txt", b"cover")]),
        (_day(1), [("list.txt", b"list")]),
    )
    outcome = decisions.apply(entries, [decisions.Rule(2, "omit", "case.zip", _sha(b"zip"), "Privileged")])
    assert sorted(outcome.slots) == [(1, 1), (1, 2), (1, 3)]
    # The loose copy on message 2 was never part of the zip, so it is produced.
    assert set(outcome.withheld) == {_sha(b"zip"), _sha(b"memo")}


def test_a_file_inside_an_omitted_zip_can_be_produced_by_its_own_row():
    entries = _entries((_day(0), [("case.zip", b"zip"), ("case.zip/memo.txt", b"memo"), ("case.zip/list.txt", b"list")]))
    rules = [
        decisions.Rule(2, "omit", "case.zip", _sha(b"zip"), "Privileged"),
        decisions.Rule(3, "produce", "", _sha(b"list")),
    ]
    assert sorted(decisions.apply(entries, rules).slots) == [(1, 1), (1, 2)]


def test_only_the_omitted_one_of_two_zips_with_one_name_is_covered():
    entries = _entries(
        (_day(0), [("a.zip", b"first"), ("a.zip/1.txt", b"one"), ("a.zip", b"second"), ("a.zip/2.txt", b"two")]),
    )
    outcome = decisions.apply(entries, [decisions.Rule(2, "omit", "a.zip", _sha(b"first"), "Privileged")])
    assert sorted(outcome.slots) == [(1, 1), (1, 2)]


def test_omitting_an_attached_email_omits_its_files_at_any_depth():
    entries = _entries(
        (_day(0), [("Advice.eml", b"eml"), ("Advice.eml/a.zip", b"zip"), ("Advice.eml/a.zip/memo.txt", b"memo"), ("b.txt", b"b")]),
    )
    outcome = decisions.apply(entries, [decisions.Rule(2, "omit", "Advice.eml", _sha(b"eml"), "Privileged")])
    assert sorted(outcome.slots) == [(1, 1), (1, 2), (1, 3)]


def _zip_bytes(**files: str) -> bytes:
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name.replace("_", "."), text)
    return buf.getvalue()


@pytest.mark.parametrize("triage", [False, True])
def test_omitted_zip_end_to_end(tmp_path, recorded_render, triage):
    """The zip's contents used to be produced, behind a page saying so."""
    inbox = tmp_path / "extract" / "Inbox"
    inbox.mkdir(parents=True)
    data = _zip_bytes(memo_txt="privileged memo", list_txt="shared list")
    write_eml(make_message(subject="Case", attachments=[("case.zip", data)], date="Mon, 01 Jan 2024 09:00:00 -0600"), inbox / "1.eml")
    write_eml(make_message(subject="List", attachments=[("list.txt", b"shared list")], date="Tue, 02 Jan 2024 09:00:00 -0600"), inbox / "2.eml")
    rules = _csv(tmp_path / "d.csv", [{"filename": "case.zip", "sha256": _sha(data), "decision": "omit", "note": "Privileged"}])
    out = tmp_path / "out"
    opts = Options(request_id="R", jobs=1, decisions_file=rules, triage=triage)
    stats = cli.build_volumes(tmp_path / "extract", out, opts, tmp_path / "work")
    assert stats["errors"] == 0
    assert stats["attachments_omitted"] == 3 and stats["attachments_containers"] == 0
    if triage:
        originals = [p for p in (out / "Original attachments - DO NOT RELEASE").iterdir() if p.name != "README.txt"]
        assert [p.read_bytes() for p in originals] == [b"shared list"]
    else:
        assert stats["attachments_converted"] == 1 and stats["attachments_crossref"] == 0


def test_survey_counts_a_file_withheld_in_a_zip_but_produced_on_its_own(tmp_path, recorded_render):
    inbox = tmp_path / "extract" / "Inbox"
    inbox.mkdir(parents=True)
    data = _zip_bytes(list_txt="shared list")
    write_eml(make_message(subject="Case", attachments=[("case.zip", data)], date="Mon, 01 Jan 2024 09:00:00 -0600"), inbox / "1.eml")
    write_eml(make_message(subject="List", attachments=[("list.txt", b"shared list")], date="Tue, 02 Jan 2024 09:00:00 -0600"), inbox / "2.eml")
    rules = _csv(tmp_path / "d.csv", [{"sha256": _sha(data), "decision": "omit", "note": "Privileged"}])
    out = tmp_path / "out"
    cli.build_volumes(tmp_path / "extract", out, Options(request_id="R", jobs=1, survey=True, decisions_file=rules), tmp_path / "work")
    with (out / "Attachment survey.csv").open(encoding="utf-8-sig", newline="") as fh:
        rows = {r["sha256"]: r for r in csv.DictReader(fh)}
    assert set(rows) == {_sha(data), _sha(b"shared list")}
    assert int(rows[_sha(b"shared list")]["pages"]) >= 1


# --- rows that match nothing, or too much -------------------------------------------


def _rule(filename="", sha="", decision="omit", line=2):
    return decisions.Rule(line, decision, filename, sha, "Privileged")


@pytest.mark.parametrize(
    ("wanted", "matches", "misses"),
    [
        ("Budget [final].xlsx", ["budget [FINAL].xlsx", "x.zip/Budget [final].xlsx"], ["Budget f.xlsx", "Budget [draft].xlsx"]),
        ("Notes [HR]*.docx", ["Notes [HR] March.docx"], ["Notes H March.docx", "Notes R.docx"]),
        ("[a-z]*", ["[a-z] list.txt"], ["memo.txt"]),
        ("re\u0301sume\u0301.pdf", ["R\u00e9sum\u00e9.pdf"], ["resume.pdf"]),
    ],
)
def test_a_filename_matches_as_it_reads(wanted, matches, misses):
    rule = _rule(wanted)
    assert all(rule.covers_name(n) for n in matches) and not any(rule.covers_name(n) for n in misses)


def test_a_name_the_csv_had_to_quote_still_matches(tmp_path):
    name = "-report.xlsx"
    path = _csv(tmp_path / "d.csv", [{"filename": survey.excel_cell(name), "decision": "latest"}])
    (rule,) = decisions.load(path)
    assert rule.covers_name(name)


@pytest.mark.parametrize("sha", ["abc123", "1.23E+63", "g" * 64, "a" * 63])
def test_load_rejects_a_damaged_sha256(tmp_path, sha):
    path = _csv(tmp_path / "d.csv", [{"filename": "a.xls", "sha256": sha, "decision": "omit", "note": "n"}])
    with pytest.raises(ValueError, match="d.csv:2: the sha256 is not a whole SHA-256"):
        decisions.load(path)


def test_an_unmatched_row_says_what_it_may_have_meant():
    entries = _entries((_day(0), [("Smith settlement memo.docx", b"a"), ("mail.zip/Budget.xlsx", b"b")]))
    rules = [
        _rule("Smith setlement memo.docx", line=2), _rule("budget.xlsx", "f" * 64, line=3),
        _rule("Payroll*.xls", decision="latest", line=4), _rule("", "e" * 64, line=5),
        _rule("nothing\x1b[2J like it.txt", line=6),
    ]
    outcome = decisions.apply(entries, rules)
    assert decisions.describe_unmatched(entries, outcome.unmatched(rules)) == [
        "row 2, omit: Smith setlement memo.docx (did you mean Smith settlement memo.docx?)",
        "row 3, omit: budget.xlsx (a file with this name is attached, but its contents, and so its sha256, are different)",
        "row 4, latest: Payroll*.xls",
        f"row 5, omit: {'e' * 64}",
        "row 6, omit: nothing [2J like it.txt",
    ]


def _typo_run(tmp_path, rows, **options):
    inbox = tmp_path / "extract" / "Inbox"
    if not inbox.exists():
        inbox.mkdir(parents=True)
        write_eml(make_message(subject="S", attachments=[("Settlement memo.txt", b"privileged words")]), inbox / "1.eml")
    options = Options(
        request_id="R", jobs=1, bates=BatesSpec(prefix="T-", start=1), decisions_file=_csv(tmp_path / "d.csv", rows), **options
    )
    out = tmp_path / "out"
    return cli.build_volumes(tmp_path / "extract", out, options, tmp_path / "work"), out


@pytest.mark.parametrize("decision", ["omit", "latest"])
def test_a_typo_stops_a_production_run_before_anything_is_rendered(tmp_path, recorded_render, decision):
    rows = [{"filename": "Setlement memo.txt", "decision": decision, "note": "Privileged"}]
    with pytest.raises(decisions.Unmatched, match=r"(?s)1 row of .*did you mean Settlement memo.txt\?.*--allow-unmatched-decisions"):
        _typo_run(tmp_path, rows)
    assert recorded_render == [] and not list((tmp_path / "out").glob("*"))


def test_a_run_told_to_go_on_lists_the_rows_on_start_here(tmp_path, recorded_render):
    rows = [{"filename": "Setlement memo.txt", "decision": "omit", "note": "Privileged"}]
    stats, out = _typo_run(tmp_path, rows, allow_unmatched_decisions=True)
    guide = " ".join(next(h for h in recorded_render if "What this run found" in h).split())
    assert "1 row of the decisions file matches no attachment, so it changed nothing." in guide
    assert "row 2, omit: Setlement memo.txt (did you mean Settlement memo.txt?)" in guide
    (rule,) = json.loads((out / "manifest.json").read_text())["decisions"]["rules"]
    assert rule["attachments_matched"] == 0


def test_an_unmatched_produce_row_does_not_stop_the_run(tmp_path, recorded_render):
    stats, _ = _typo_run(tmp_path, [{"filename": "other.txt", "decision": "produce"}])
    assert stats["decisions_unmatched"] == ["row 2, produce: other.txt"]


@pytest.mark.parametrize("kind", ["survey", "triage"])
def test_a_survey_or_triage_run_keeps_the_row_and_says_so(tmp_path, recorded_render, kind):
    rows = [{"filename": "gone.txt", "sha256": "a" * 64, "decision": "omit", "note": "Privileged"}]
    stats, _ = _typo_run(tmp_path, rows, **{kind: True})
    assert any("matches no attachment" in " ".join(h.split()) for h in recorded_render)
    path = Path(stats["survey_csv" if kind == "survey" else "index_csv"])
    with path.open(encoding="utf-8-sig", newline="") as fh:
        row = list(csv.DictReader(fh))[-1]
    assert (row["filename"], row["sha256"], row["decision"], row["outcome"]) == ("gone.txt", "a" * 64, "omit", "matched no attachment")
    (rule,) = decisions.load(path)  # and the file can go back as it is
    assert rule.sha256 == "a" * 64


def test_the_cli_reports_it_as_an_error_not_a_warning(tmp_path, monkeypatch, capsys):
    pst = tmp_path / "a.pst"
    pst.write_bytes(b"!BDN")

    def extract_pst(path, work):
        write_eml(make_message(attachments=[("Settlement memo.txt", b"x")]), (work / "Inbox").mkdir(parents=True) or work / "Inbox" / "1.eml")
        return work

    monkeypatch.setattr(cli.extract, "extract_pst", extract_pst)
    bad = _csv(tmp_path / "d.csv", [{"filename": "Setlement memo.txt", "decision": "omit", "note": "Privileged"}])
    assert cli.main([str(pst), str(tmp_path / "out"), "--jobs", "1", "--request-id", "R", "--decisions", str(bad)]) == 2
    err = capsys.readouterr().err
    # The wrapper hides lines that start with INFO or WARNING.
    assert "error: 1 row of the decisions file matched no attachment" in err
    assert not [line for line in err.splitlines() if line.startswith("WARNING")]


# --- the order of the rows, and what a note may point to -----------------------------


def _sha(data: bytes) -> str:
    return Attachment("x", data, "").sha256


def _check_pointers(entries, outcome):
    """Every copy a note points to is shown in full where the note says."""
    for why in outcome.withheld.values():
        if isinstance(why, decisions.Withheld):
            shown = [a.sha256 for i, a in enumerate(entries[why.kept_seq - 1].model.attachments, start=1)
                     if (why.kept_seq, i) not in outcome.slots]
            assert why.kept_sha256 in shown


def _daily():
    return _entries(*((_day(n), [("Daily.xls", b"d%d" % n)]) for n in range(3)))


@pytest.mark.parametrize("omit_first", [True, False])
def test_omitting_the_newest_copy_keeps_the_one_before_it(omit_first):
    """With latest first, nothing was produced and the notes pointed at the omitted copy."""
    entries = _daily()
    rules = [_rule("", _sha(b"d2"), line=2), _rule("Daily.xls", decision="latest", line=3)]
    outcome = decisions.apply(entries, rules if omit_first else rules[::-1])
    assert isinstance(outcome.withheld[_sha(b"d2")], decisions.Omitted)
    assert outcome.withheld[_sha(b"d0")].kept_sha256 == _sha(b"d1") and _sha(b"d1") not in outcome.withheld
    _check_pointers(entries, outcome)


def test_an_older_copy_with_its_own_omit_row_shows_that_note():
    rules = [_rule("Daily.xls", decision="latest", line=2), _rule("", _sha(b"d0"), line=3)]
    assert decisions.apply(_daily(), rules).withheld[_sha(b"d0")].reason() == "Privileged."


def test_two_latest_rows_that_overlap_never_point_at_a_withheld_copy():
    entries = _entries(
        (_day(0), [("Daily A.xls", b"a0")]), (_day(1), [("Daily A.xls", b"a1")]),
        (_day(2), [("Daily B.xls", b"b0")]), (_day(3), [("Daily B.xls", b"b1")]),
    )
    rules = [_rule("Daily A.xls", decision="latest", line=2), _rule("Daily*.xls", decision="latest", line=3)]
    outcome = decisions.apply(entries, rules)
    assert set(outcome.withheld) == {_sha(b"a0"), _sha(b"b0")}
    _check_pointers(entries, outcome)


@pytest.mark.parametrize("zip_rule", [
    _rule("new.zip", line=3), _rule("*.zip", decision="latest", line=3),
])
def test_a_copy_inside_a_withheld_zip_is_not_the_one_kept(zip_rule):
    entries = _entries(
        (_day(0), [("Daily.xls", b"d0")]),
        (_day(1), [("Daily.xls", b"d1")]),
        (_day(2), [("new.zip", b"z"), ("new.zip/Daily.xls", b"d2")]),
        (_day(3), [("later.zip", b"z2")]),
    )
    rules = [_rule("Daily.xls", decision="latest", line=2), zip_rule]
    for order in (rules, rules[::-1]):
        outcome = decisions.apply(entries, order)
        assert outcome.withheld[_sha(b"d0")].kept_sha256 == _sha(b"d1") and _sha(b"d1") not in outcome.withheld
        assert (3, 2) in outcome.slots
        _check_pointers(entries, outcome)


# --- a note without a decision ---------------------------------------------------------


def test_a_note_without_a_decision_names_its_row_in_excel(tmp_path):
    path = _csv(tmp_path / "d.csv", [
        {"filename": "a.txt", "decision": "omit", "note": "one\ntwo\nthree"},  # one row in Excel, three lines in the file
        {"filename": "b.txt", "note": "privileged"},
        {"filename": "c.txt"},
        {"filename": "d.txt", "decision": "produce", "note": "fine"},
    ])
    rules = decisions.load(path)
    assert [(r.line, r.decision) for r in rules] == [(2, "omit"), (3, ""), (5, "produce")]
    with pytest.raises(ValueError, match=r"(?s)1 row has a note but no decision.*row 3: b.txt \(note: privileged\)"):
        decisions.check_notes(rules, path)
    decisions.check_notes([r for r in rules if r.decision], path)


def test_a_production_run_stops_before_extraction(tmp_path, monkeypatch, capsys):
    pst = tmp_path / "a.pst"
    pst.write_bytes(b"!BDN")
    monkeypatch.setattr(cli.extract, "extract_pst", lambda *a: pytest.fail("extracted"))
    path = _csv(tmp_path / "d.csv", [{"filename": "memo.txt", "note": "privileged"}])
    with pytest.raises(SystemExit):
        cli.main([str(pst), str(tmp_path / "out"), "--decisions", str(path), "--allow-unmatched-decisions"])
    assert "row 2: memo.txt (note: privileged)" in capsys.readouterr().err
    with pytest.raises(ValueError, match="note but no decision"):
        _typo_run(tmp_path, [{"filename": "Settlement memo.txt", "note": "privileged"}])


@pytest.mark.parametrize("kind", ["survey", "triage"])
def test_a_survey_or_triage_run_reports_the_note_and_keeps_it(tmp_path, recorded_render, kind):
    rows = [{"filename": "Settlement memo.txt", "sha256": _sha(b"privileged words"), "note": "ask counsel"},
            {"filename": "other*.txt", "note": "these too"}]
    stats, _ = _typo_run(tmp_path, rows, **{kind: True})
    assert any("2 rows of the decisions file have a note but no decision" in " ".join(h.split()) for h in recorded_render)
    assert stats["attachments_omitted"] == 0 and stats["decisions_unmatched"] == []
    rules = decisions.load(stats["survey_csv" if kind == "survey" else "index_csv"])
    assert [(r.filename, r.decision, r.note) for r in rules] == [
        ("Settlement memo.txt", "", "ask counsel"), ("other*.txt", "", "these too")]
