"""The reviewers' per-attachment decisions (``--decisions``).

The input is the survey's own ``Attachment survey.csv`` with its
``decision`` column filled in, in Excel. A row's ``filename`` (exact, any
case, or a pattern with ``*`` and ``?``; brackets are ordinary characters) or its ``sha256`` says which
attachments it covers; a row may be added by hand with only a pattern, for a
report whose name changes daily (``DailyReport_*.xlsx``).

Decisions:

``latest``
    The attachments the row covers are copies of one recurring report. Only
    the copy from the most recent message is produced; every other copy is
    withheld: not converted, represented by a one-page note that names it and
    points at the latest copy, and listed in the exceptions table. Rows with
    a filename (or pattern) group by it; a row with only a sha256 groups the
    attachments that share that attachment's filename.
``omit``
    The attachments the row covers are not produced at all: not converted,
    a one-page note in every slot that carried them, a row in the exceptions
    table. The row must carry a note, and the note is what those pages say:
    whether an attachment is out of scope or not public, and on what
    authority, is the reviewers' call, so the tool adds no wording of its own. A row
    with a sha256 omits exactly those bytes (the triage index and the survey
    have one on every row); only a row with a filename or pattern and no
    sha256 omits by name.
``produce`` (or blank)
    The default. On a sha256 row it also exempts those exact bytes from any
    ``latest`` or ``omit`` rule.

``omit`` rows are applied first, wherever they are in the file, then ``latest``
rows in file order. So the copy a ``latest`` row keeps, which the notes on the
other copies point to, is always one that is shown.

A row with a note and no decision is a decision someone forgot to make
("privileged", and nothing else): it stops a production run (``check_notes``).

Nothing is withheld silently: every withheld slot keeps a page, and the
manifest records every rule and what it matched. Nothing is produced silently
against a decision either: an ``omit`` or ``latest`` row that matches no
attachment (a typo, usually) stops a production run (``Unmatched``).
"""

from __future__ import annotations

import csv
import difflib
import fnmatch
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import chats

DECISIONS = ("latest", "omit", "produce")
WILDCARDS = ("*", "?")
OVERRIDE = "--allow-unmatched-decisions"


class Unmatched(ValueError):
    """Rows that ask for something to be left out and match no attachment."""


def _fold(name: str) -> str:
    """For comparing names: any case, and an accent typed on a Mac (a letter
    and a combining mark) is the same as one from Windows (a single letter)."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


@dataclass(frozen=True)
class Rule:
    line: int  # 1-based line of the row in the file, for messages
    decision: str  # "latest" | "omit" | "produce", or "" for a row with a note and no decision
    filename: str  # exact name or pattern, "" when the row has only a sha256
    sha256: str  # "" when the row has only a filename
    note: str = ""  # the reviewers' words: added to a latest note, the whole of an omit note

    @property
    def pattern(self) -> bool:
        return any(ch in self.filename for ch in WILDCARDS)

    def covers_name(self, name: str) -> bool:
        if not self.filename:
            return False
        name, wanted = _fold(name), _fold(self.filename)
        base = name.rsplit("/", 1)[-1]  # a file that came out of a zip is "zip/name"
        if self.pattern:
            wanted = wanted.replace("[", "[[]")  # "Budget [final].xlsx" is a name, not a set of letters
            return fnmatch.fnmatchcase(name, wanted) or fnmatch.fnmatchcase(base, wanted)
        return wanted in (name, base)


def withheld_at(withheld_by: str = "") -> str:
    """How the pages say who withheld a copy: "withheld at the direction of"
    and ``--withheld-by``'s name, or the neutral wording when none is given."""
    return f"withheld at the direction of {withheld_by}" if withheld_by else "withheld at the reviewer's direction"


@dataclass
class Withheld:
    """Why one attachment's bytes are not produced."""

    rule: Rule
    group: str  # the report's name, as the kept copy carries it
    copies: int  # distinct copies in the group, the kept one included
    kept_sha256: str
    kept_seq: int  # the message that shows the kept copy in full
    kept_date: datetime | None  # that message's date
    kept_subject: str = ""  # and its subject

    def reason(self, withheld_by: str = "") -> str:
        text = (
            f"it was {withheld_at(withheld_by)}: it is an earlier copy of the recurring "
            f"report “{self.group}”, and only the latest is included, attached to {self._message()}"
        )
        if self.rule.note:
            text += f". Note: {self.rule.note}"
        return text

    def summary(self) -> str:
        """One line for the exceptions table, which lists every withheld copy:
        the full reason (and the reviewers' note) is on the copy's own note page."""
        return (
            f"Withheld: an earlier copy of a recurring report ({self.copies:,} copies); "
            f"the latest is attached to message {self._where()}"
        )

    def _where(self) -> str:
        """The message showing the kept copy, with that message's own date."""
        d = self.kept_date
        return f"{self.kept_seq} ({d:%B} {d.day}, {d.year})" if d else str(self.kept_seq)

    def _message(self) -> str:
        """The same message named by date and subject for the note page, which
        is released: a message number or a count of copies there would tell
        the requester how much was collected. The exceptions table and the CSV
        keep both."""
        d = self.kept_date
        subject = self.kept_subject or "(no subject)"
        return f"the message of {d:%B} {d.day}, {d.year}, “{subject}”" if d else f"the undated message “{subject}”"

    def outcome(self) -> str:
        """The survey or triage CSV's outcome column."""
        return f"withheld: an earlier copy; the latest of {self.copies:,} is attached to message {self.kept_seq}"


@dataclass
class Omitted:
    """An attachment an ``omit`` row keeps out of the production. The
    reviewers' note is the whole of what the pages say about why."""

    rule: Rule

    def reason(self, withheld_by: str = "") -> str:  # the note says it all; withheld_by is not used
        note = " ".join(self.rule.note.split())
        return note if note[-1:] in ".!?" else note + "."

    def summary(self) -> str:
        return f"Not included: {self.reason()}"

    def outcome(self) -> str:
        return "not included (omit)"


@dataclass
class Outcome:
    """What the rules did, for the run and the manifest."""

    withheld: dict[str, Withheld | Omitted] = field(default_factory=dict)  # sha256 -> why
    matched: dict[int, int] = field(default_factory=dict)  # rule line -> attachment slots covered
    kept: dict[int, list[str]] = field(default_factory=dict)  # rule line -> sha256 kept per group
    # (seq, attachment index) -> why, for every slot withheld, the files inside
    # a withheld zip or attached email included.
    slots: dict[tuple[int, int], Withheld | Omitted] = field(default_factory=dict)

    def unmatched(self, rules: list[Rule]) -> list[Rule]:
        return [r for r in rules if r.decision and not self.matched.get(r.line)]

    def results(self) -> dict[str, str]:
        """sha256 -> what a decision did to those bytes, for the outcome
        column of the survey CSV and the triage index."""
        out = {sha: why.outcome() for sha, why in self.withheld.items()}
        for shas in self.kept.values():
            for sha in shas:
                copies = 1 + sum(1 for w in self.withheld.values() if getattr(w, "kept_sha256", None) == sha)
                out[sha] = f"produced: the latest of {copies:,} copies"
        return out


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


def load(path: Path | str) -> list[Rule]:
    """Rows with a decision or a note, from a survey CSV saved by Excel (comma-separated
    UTF-8 or cp1252, or tab-separated "Unicode Text"). Raises ValueError, with
    the line, on a decision it does not know or a row that names nothing."""
    text = _decode(Path(path).read_bytes())
    first = text.split("\n", 1)[0]
    delimiter = "\t" if first.count("\t") > first.count(",") else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    fields = {name.strip().casefold(): at for at, name in enumerate(next(reader, []))}
    if "decision" not in fields:
        raise ValueError(f"{path}: no 'decision' column (fill one in on the survey's Attachment survey.csv)")

    def get(row: list[str], key: str) -> str:
        at = fields.get(key, len(row))
        return row[at].strip() if at < len(row) else ""

    rules: list[Rule] = []
    # The row's number in Excel. A note can hold line breaks, so it is not the line.
    for line, row in enumerate(reader, start=2):
        decision = get(row, "decision").casefold()
        if not decision and not get(row, "note"):
            continue
        if decision and decision not in DECISIONS:
            raise ValueError(
                f"{path}:{line}: unknown decision {decision!r} (use {', '.join(DECISIONS[:-1])} or {DECISIONS[-1]}, or leave it blank)"
            )
        filename, sha = get(row, "filename"), get(row, "sha256").lower()
        if filename[:1] == "'" and filename[1:2] in ("=", "+", "-", "@"):
            filename = filename[1:]  # the quote survey.excel_cell put there
        if decision and not filename and not sha:
            raise ValueError(f"{path}:{line}: the row has a decision but no filename or sha256 to apply it to")
        if decision and sha and not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError(
                f"{path}:{line}: the sha256 is not a whole SHA-256 (64 digits and letters a to f): copy the cell again from the "
                "survey or the attachment index, or clear it to match by filename"
            )
        if decision == "omit" and not get(row, "note"):
            raise ValueError(
                f"{path}:{line}: an omit row needs a note: it is printed where the attachment was attached, "
                "and in the exceptions table"
            )
        rules.append(Rule(line, decision, filename, sha, get(row, "note")))
    return rules


def check_notes(rules: list[Rule], path: Path | str) -> None:
    """Raises ValueError when a row has a note but no decision."""
    rows = [r for r in rules if not r.decision]
    if not rows:
        return
    one = len(rows) == 1
    lines = describe_undecided(rows)
    more = f"\n  and {len(lines) - 20:,} more" if len(lines) > 20 else ""
    raise ValueError(
        f"{path}: {len(rows):,} row{' has' if one else 's have'} a note but no decision, so "
        f"{'its attachment' if one else 'their attachments'} would be produced. Type omit, latest or produce in the "
        "decision column, or clear the note:\n" + "\n".join(f"  {line}" for line in lines[:20]) + more
    )


def describe_undecided(rules: list[Rule]) -> list[str]:
    """One line for each row with a note and no decision."""
    return [
        f"row {r.line}: {_plain(r.filename) or r.sha256 or 'no filename'} (note: {_plain(' '.join(r.note.split()))[:200]})"
        for r in rules
        if not r.decision
    ]


def _plain(text: str) -> str:
    """An attachment's name on one line of a terminal."""
    return "".join(ch if ch.isprintable() else " " for ch in text)


def describe_unmatched(entries, rules: list[Rule]) -> list[str]:
    """One line for each of *rules* (rows that matched no attachment), with
    what it may have been meant to match."""
    names: dict[str, str] = {}  # folded -> as attached
    for entry in entries:
        for att in entry.model.attachments:
            base = att.filename.rsplit("/", 1)[-1]
            names.setdefault(_fold(base), base)
    lines = []
    for rule in rules:
        line = f"row {rule.line}, {rule.decision}: {_plain(rule.filename) or rule.sha256}"
        if rule.sha256 and rule.filename:
            if any(rule.covers_name(name) for name in names.values()):
                line += " (a file with this name is attached, but its contents, and so its sha256, are different)"
        elif rule.filename and not rule.pattern:
            close = difflib.get_close_matches(_fold(rule.filename), names, n=1, cutoff=0.75)
            if close:
                line += f" (did you mean {_plain(names[close[0]])}?)"
        lines.append(line)
    return lines


def _when(dt: datetime | None) -> float:
    return dt.timestamp() if dt else float("-inf")


def _cover_contents(entries, outcome: Outcome, produce: set[str]) -> None:
    """Withholding a zip or an attached email withholds the files that came
    out of it, which follow it as ``<name>/<file>`` with a sha256 of their own
    that no rule named. Only there: the same bytes attached to another message
    are not part of what was withheld. A file with its own ``produce`` row is
    produced."""
    whys: dict[str, list[Withheld | Omitted | None]] = {}
    for seq, entry in enumerate(entries, start=1):
        around: list[tuple[str, Withheld | Omitted]] = []  # the withheld attachments this one is inside
        for index, att in enumerate(entry.model.attachments, start=1):
            while around and not att.filename.startswith(around[-1][0]):
                around.pop()
            why = outcome.withheld.get(att.sha256)
            if why is not None:
                around.append((att.filename + "/", why))
            elif around and att.sha256 not in produce:
                why = around[-1][1]
            if why is not None:
                outcome.slots[(seq, index)] = why
            whys.setdefault(att.sha256, []).append(why)
    for sha, found in whys.items():
        if sha not in outcome.withheld and all(found):  # produced nowhere, so never converted
            outcome.withheld[sha] = found[0]


def apply(entries, rules: list[Rule]) -> Outcome:
    """Decide which attachment bytes to withhold. *entries* are the organized
    messages in final order (message ``seq`` is position + 1)."""
    # A copy inside a withheld zip or attached email is not shown there, so a
    # latest rule must not keep that one. Which are withheld is known only
    # once every rule has been applied: start again without those slots until
    # every copy kept is one that is shown. The set only grows, so this ends.
    hidden: set[tuple[int, int]] = set()
    while True:
        outcome = _apply(entries, rules, hidden)
        kept = {w.kept_sha256 for w in outcome.withheld.values() if isinstance(w, Withheld)}
        kept.update(sha for shas in outcome.kept.values() for sha in shas)
        found = {
            (seq, index) for seq, index in outcome.slots if entries[seq - 1].model.attachments[index - 1].sha256 in kept
        }
        if found <= hidden:
            return outcome
        hidden |= found


def _apply(entries, rules: list[Rule], hidden: set[tuple[int, int]]) -> Outcome:
    outcome = Outcome()
    slots = [
        (seq, chats.carrier(entry.model, index).date, att, (seq, index) in hidden)
        for seq, entry in enumerate(entries, start=1)
        for index, att in enumerate(entry.model.attachments, start=1)
    ]
    subjects = {seq: entry.model.subject for seq, entry in enumerate(entries, start=1)}
    produce = {r.sha256 for r in rules if r.decision == "produce" and r.sha256}
    for rule in rules:
        if rule.decision == "produce":
            outcome.matched[rule.line] = sum(1 for s in slots if s[2].sha256 == rule.sha256 or rule.covers_name(s[2].filename))
        elif rule.decision == "omit":
            # The sha256 wins: the row for one Budget.xlsx must not also omit
            # a different file that happens to share its name.
            if rule.sha256:
                members = [s for s in slots if s[2].sha256 == rule.sha256]
            else:
                members = [s for s in slots if rule.covers_name(s[2].filename)]
            outcome.matched[rule.line] = len(members)
            for _, _, att, _ in members:
                if att.sha256 not in outcome.withheld and att.sha256 not in produce:
                    outcome.withheld[att.sha256] = Omitted(rule)
    decided: set[str] = set()  # kept by an earlier latest rule, whose notes point there
    for rule in rules:
        if rule.decision != "latest":
            continue
        if rule.filename:
            members = [s for s in slots if rule.covers_name(s[2].filename)]
        else:
            names = {s[2].filename.casefold() for s in slots if s[2].sha256 == rule.sha256}
            members = [s for s in slots if s[2].filename.casefold() in names]
        outcome.matched[rule.line] = len(members)
        members = [s for s in members if s[2].sha256 not in outcome.withheld and s[2].sha256 not in decided and not s[3]]
        if not members:
            continue
        latest: dict[str, tuple[float, int]] = {}  # sha256 -> (latest carrier date, its seq)
        first_seq: dict[str, int] = {}
        for seq, date, att, _ in members:
            latest[att.sha256] = max(latest.get(att.sha256, (float("-inf"), 0)), (_when(date), seq))
            first_seq.setdefault(att.sha256, seq)
        kept = max(latest, key=lambda sha: latest[sha])
        kept_date = next(date for _, date, att, _ in members if att.sha256 == kept)
        kept_name = next(att.filename for _, _, att, _ in members if att.sha256 == kept)
        outcome.kept.setdefault(rule.line, []).append(kept)
        decided.add(kept)
        for sha in latest:
            if sha == kept or sha in produce:
                continue
            outcome.withheld[sha] = Withheld(
                rule=rule,
                group=kept_name.rsplit("/", 1)[-1],
                copies=len(latest),
                kept_sha256=kept,
                kept_seq=first_seq[kept],
                kept_date=kept_date,
                kept_subject=subjects[first_seq[kept]],
            )
    _cover_contents(entries, outcome, produce)
    return outcome
