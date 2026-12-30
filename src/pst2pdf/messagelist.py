"""Message list - DO NOT RELEASE.csv: one row for every message, with where
it is in the volumes.

The index in Volume 01 is made for a reviewer reading the volumes. This is for
whoever has to account for them: the full sender, recipient and folder lists,
the Message-ID each message can be found by in the mailbox, and the pages each
one and each of its attachments fills. A log of withheld messages can start as
a copy of it.

It is built from what was found in the archive, not from what reached the
volumes, so a message that could not be read or shown has a row that says so.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

from . import chats, contenttypes, report, survey
from .model import AttachmentEntry, MessageBundle, MessageModel, Options, Plan

COLUMNS = (
    "message",
    "first_page",  # the message and its attachments; empty when the pages carry no numbers
    "last_page",
    "pages",
    "volume",
    "volume_page",  # the page of that PDF the message starts on
    "type",
    "date",
    "from",
    "to",
    "cc",
    "bcc",
    "subject",
    "folders",
    "copies",
    "message_id",
    "attachments",
    "attachment_details",
    "status",
)

IN_VOLUMES = "In the volumes"
INCOMPLETE = "In the volumes, but incomplete"
MISSING = "NOT IN THE VOLUMES"
LEFT_OUT = "Left out: not one of the types this run was limited to"  # --only


def _line(text: str | None) -> str:
    return " ".join((text or "").split())


def _attachment(entry: AttachmentEntry, bundle: MessageBundle, plan: Plan, options: Options) -> str:
    """'2. list.txt, DOC-000008: Not included: Privileged'."""
    text = f"{entry.index}. {_line(entry.filename)}"
    rng = plan.attachment_ranges.get((bundle.seq, entry.index))
    if options.stamp_bates and rng is not None:
        text += f", {report.page_range_text(options.bates, rng)}"
    conv = entry.converted
    if entry.appendix_item is not None:
        what = f"in {report.appendix_volume_name(plan, entry.appendix_item)}"
        item = plan.appendix_ranges.get(entry.appendix_item)
        if options.stamp_bates and item is not None:
            what += f", {report.page_range_text(options.bates, item)}"
    elif entry.duplicate_of is not None:
        what = f"the same file as in message {entry.duplicate_of}, shown there"
    elif conv is None:
        what = ""
    elif conv.status == "withheld":
        what = _line(conv.summary or conv.reason)
    elif conv.status == "placeholder":
        reason = _line((conv.reason or "").strip().split("\n")[0]) or "unsupported file type"
        what = f"not converted: {reason}"
    elif conv.status == "container":
        what = "zip archive, its files follow"
        if conv.reason:
            what += f", except: {_line('; '.join(conv.reason.splitlines()))}"
    else:
        what = ""
    return f"{text}: {what}" if what else text


def _type(m: MessageModel) -> str:
    if m.kind == "calendar":
        return "Calendar item"
    return m.item_type or ("Meeting message" if contenttypes.is_meeting_message(m.message_class) else "Message")


def _about(entry) -> dict:
    """What a row says about the item itself."""
    m = entry.model
    return {
        "type": _type(m),
        "date": m.date.isoformat() if m.date else "",
        "from": _line(m.from_addr),
        "to": _line(m.to_addrs),
        "cc": _line(m.cc_addrs),
        "bcc": _line(m.bcc_addrs),
        "subject": _line(m.subject),
        "folders": "; ".join(entry.folders) or m.folder,
        "copies": entry.copies,
        "message_id": m.message_id or "",
        "attachments": len(m.attachments),
    }


def _names(m: MessageModel) -> str:
    return " | ".join(f"{i}. {_line(a.filename)}" for i, a in enumerate(m.attachments, start=1))


def _chat_rows(seq: int, entry, bundle: MessageBundle | None, plan: Plan, options: Options, header_only: dict) -> list[dict]:
    """A row for each message of a chat section (--teams-transcript), with its
    own sender and recipients. They share the section's number. The pages are
    those of the transcript the message is on, which others are on too, and
    each attachment, numbered as in the section, gives its own."""
    rows = []
    rng = plan.message_ranges.get(seq)
    for part, member in enumerate(entry.model.parts):
        row = {"message": seq, **_about(member)}
        rows.append(row)
        pages = bundle.part_pages[part] if bundle is not None and part < len(bundle.part_pages) else None
        if pages is None or rng is None:
            row["status"] = f"{MISSING}: it could not be shown as a page"
            row["attachment_details"] = _names(member.model)
            continue
        first, last = rng.start + pages[0], rng.start + pages[1]
        if options.stamp_bates:
            row["first_page"], row["last_page"] = options.bates.label(first), options.bates.label(last)
        row["pages"] = last - first + 1
        volume = report.volume_for(plan, first)
        if volume is not None:
            row["volume"] = report.volume_name(plan, first)
            row["volume_page"] = first - volume.bates.start + 1
        row["attachment_details"] = " | ".join(
            _attachment(e, bundle, plan, options) for e in bundle.attachments if chats.part_of(bundle.model, e.index) == part
        )
        row["status"] = f"{IN_VOLUMES}, header only: {header_only[seq, part]}" if (seq, part) in header_only else IN_VOLUMES
    return rows


def build_csv(entries, bundles: list[MessageBundle], plan: Plan, options: Options, render_failures=(), unread=(), not_shown=(), left_out=()) -> str:
    """*entries*: the organized messages, in final order (message number is
    position + 1). *unread*: {"folder", "file", "reason"} for each item
    of the archive that could not be parsed. *not_shown*: the items, and parts
    of items, that recover.py could not turn into a page. A part ("problem")
    has a row beside the item's own, whose page is in the volumes. *left_out*:
    organized messages of the types ``--only`` did not name."""
    by_seq = {b.seq: b for b in bundles}
    header_only = {(int(f["message"]), f.get("part")): _line(f.get("reason")) for f in render_failures or ()}
    rows = []
    for seq, entry in enumerate(entries, start=1):
        row = {"message": seq, **_about(entry)}
        bundle = by_seq.get(seq)
        if entry.model.parts:
            rows += _chat_rows(seq, entry, bundle, plan, options, header_only)
            continue
        rng = plan.bundle_ranges.get(seq)
        if bundle is None or rng is None:
            row["status"] = f"{MISSING}: it could not be shown as a page"
            row["attachment_details"] = _names(entry.model)
            rows.append(row)
            continue
        volume = report.volume_for(plan, rng.start)
        if options.stamp_bates:
            row["first_page"], row["last_page"] = options.bates.label(rng.start), options.bates.label(rng.end)
        row["pages"] = rng.end - rng.start + 1
        if volume is not None:
            row["volume"] = report.volume_name(plan, rng.start)
            row["volume_page"] = rng.start - volume.bates.start + 1
        row["attachment_details"] = " | ".join(_attachment(e, bundle, plan, options) for e in bundle.attachments)
        row["status"] = f"{IN_VOLUMES}, header only: {header_only[seq, None]}" if (seq, None) in header_only else IN_VOLUMES
        rows.append(row)
    for item in unread or ():
        rows.append(
            {"folders": item["folder"], "status": f"{MISSING}: it could not be read ({item['file']}: {_line(item['reason'])})"}
        )
    for item in not_shown or ():
        rows.append({
            "folders": item["folder"],
            **{k: _line(item.get(k)) for k in ("type", "date", "from", "subject")},
            "status": f"{INCOMPLETE if item.get('problem') else MISSING}: {_line(item['reason'])}",
        })
    rows += [{**_about(e), "attachment_details": _names(e.model), "status": LEFT_OUT} for e in left_out or ()]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow([survey.excel_cell(row.get(c, "")) for c in COLUMNS])
    return buf.getvalue()


def write(entries, bundles, plan: Plan, options: Options, output_dir: Path, render_failures=(), unread=(), not_shown=(), left_out=()) -> Path:
    text = build_csv(entries, bundles, plan, options, render_failures, unread, not_shown, left_out)
    return survey.write_excel_csv(Path(output_dir) / report.MESSAGE_LIST_NAME, text)
