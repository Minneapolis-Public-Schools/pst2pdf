"""Teams messages as transcripts, one section for each chat and day, instead of
a page for each message (``--no-teams-transcript``).

A section is an ``Organized`` entry like any other. Its model stands for the
whole section and carries every attachment, so volumes, page numbers,
decisions, cross-references and the appendix work on it unchanged, and
``MessageModel.parts`` holds the messages themselves. Each attachment says
which of them it came with (``Attachment.part``).

Messages are grouped only by the chat ID Teams recorded (recover.py reads it).
Never by who took part: people join and leave a chat, and two chats can have
the same people. A message without an ID, or without a date, keeps a page of
its own.

Many messages share a page here, so one sender's markup could run into the next
message. ``balanced`` closes whatever a body leaves open.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from html import escape
from html.parser import HTMLParser

from . import parse, render
from .model import AttachmentEntry, MessageBundle, MessageModel, Participant
from .organize import Organized, _date_key, _source_key
from .render import split_addresses

# Longer days are split. One layout then stays well inside its time limit.
MOST_MESSAGES = 200


def _is_copilot(model: MessageModel) -> bool:
    return ".copilot" in model.message_class.lower()


def _belongs(model: MessageModel) -> bool:
    return bool(model.chat_id) and model.date is not None and is_teams_message(model)


def is_teams_message(model: MessageModel) -> bool:
    name = model.message_class.lower()
    return name == "ipm.skypeteams.message" or name.startswith("ipm.skypeteams.message.")


def _quoted(person: str) -> str:
    """*person* as split_addresses gives it, so that it reads it back whole."""
    name, _, address = person.rpartition(" <")
    if name and address.endswith(">"):
        return f'"{name.replace(chr(34), chr(39))}" <{address}'
    return person if "@" in person else f'"{person.replace(chr(34), chr(39))}"'


def _distinct(headers: list[str]) -> list[str]:
    return list(dict.fromkeys(p for header in headers for p in split_addresses(header)))


def _section(members: list[Organized], continued: bool) -> Organized:
    models = [m.model for m in members]
    first = models[0]
    senders = _distinct([m.from_addr for m in models])
    others = [p for p in _distinct([h for m in models for h in (m.to_addrs, m.cc_addrs, m.bcc_addrs)]) if p not in senders]
    label = "Copilot chat" if _is_copilot(first) else "Teams chat"
    participants: dict[tuple[str, str], Participant] = {(p.name, p.address): p for m in models for p in m.participants}
    model = MessageModel(
        source=first.source,
        folder=first.folder,
        subject=label + (", continued" if continued else ""),
        from_addr=", ".join(map(_quoted, senders)),
        to_addrs=", ".join(map(_quoted, others)),
        cc_addrs="",
        date=first.date,
        body_html="",
        participants=list(participants.values()),
        has_images=any(m.has_images for m in models),
        content_hash=first.content_hash,
        item_type=label,
        message_class=first.message_class,
        chat_id=first.chat_id,
        parts=members,
    )
    gather_attachments(model)
    return Organized(
        model=model,
        folders=list(dict.fromkeys(f for m in members for f in m.folders)),
        thread_id="chat-" + hashlib.sha256(first.chat_id.encode("utf-8", "replace")).hexdigest()[:12],
    )


def sections(entries: list[Organized]) -> tuple[list[Organized], list[Organized]]:
    """(one entry for each chat and day, every entry that is not in one)."""
    chats: dict[tuple, list[Organized]] = {}
    rest: list[Organized] = []
    for entry in entries:
        m = entry.model
        if _belongs(m):
            # Outlook stores UTC, in which an evening's messages are the next
            # day's. The wrapper gives the container this computer's zone.
            m.date = m.date.astimezone()
            chats.setdefault((m.chat_id, _is_copilot(m), m.date.date()), []).append(entry)
        else:
            rest.append(entry)
    out = []
    for members in chats.values():
        members.sort(key=lambda e: (*_date_key(e.model.date), _source_key(e.model)))
        for at in range(0, len(members), MOST_MESSAGES):
            out.append(_section(members[at : at + MOST_MESSAGES], continued=at > 0))
    if sum(len(e.model.parts) for e in out) + len(rest) != len(entries):
        raise RuntimeError("a message is missing from the transcripts")
    return out, rest


def gather_attachments(section: MessageModel) -> None:
    """Give a section the attachments of its messages, each saying whose it is.
    Again after anything (an expanded zip) changes what a message carries."""
    section.attachments = []
    for part, entry in enumerate(section.parts):
        for att in entry.model.attachments:
            att.part = part
            section.attachments.append(att)


def part_of(model: MessageModel, index: int) -> int | None:
    """Which message of a section carried attachment *index* (from 1); None in
    an ordinary message."""
    return model.attachments[index - 1].part if model.parts else None


def carrier(model: MessageModel, index: int) -> MessageModel:
    """The message that carried attachment *index*: *model*, or one inside it."""
    part = part_of(model, index)
    return model if part is None else model.parts[part].model


def carrier_of(bundle: MessageBundle, entry: AttachmentEntry) -> MessageModel:
    return carrier(bundle.model, entry.index)


def reply_targets(entries: list[Organized]) -> dict[str, MessageModel]:
    """{Message-ID: message} for every message shown in a section."""
    return {p.model.message_id: p.model for e in entries for p in e.model.parts if p.model.message_id}


def fallback(model: MessageModel, level: str) -> tuple[str, str]:
    """(notice, body) for a message whose own layout failed, as
    render.fallback_html has them: "text", "offpage" or "header"."""
    if level == "header":
        return render.HEADER_FALLBACK_NOTICE, ""
    notice = render.OFFPAGE_FALLBACK_NOTICE if level == "offpage" else render.TEXT_FALLBACK_NOTICE
    return notice, f"<pre>{escape(render.html_to_text(model.body_html))}</pre>"


def context(
    model: MessageModel, replies: dict[str, MessageModel],
    shown: dict[int, tuple[str, str]] | None = None, only: Iterable[int] | None = None,
) -> dict:
    """For chat.html. *shown*: {part: (notice, body)} for messages whose own
    layout failed. *only*: leave out every other message."""
    shown = shown or {}
    wanted = set(range(len(model.parts)) if only is None else only)
    rows = []
    received = set()
    for number, entry in enumerate(model.parts):
        m = entry.model
        received.add(frozenset(split_addresses(", ".join(h for h in (m.from_addr, m.to_addrs, m.cc_addrs, m.bcc_addrs) if h))))
        if number not in wanted:
            continue
        notice, body = shown.get(number, ("", balanced(m.body_html)))
        target = replies.get(m.in_reply_to or "")
        rows.append({
            "part": number,
            "time": _time(m.date),
            "sender": ", ".join(split_addresses(m.from_addr)) or "(unknown sender)",
            "subject": m.subject,
            "reply": f"{', '.join(split_addresses(target.from_addr)) or 'unknown sender'}, {_when(target.date)}" if target and target is not m else "",
            "copies": entry.copies,
            "notice": notice,
            "body": body,
            "attachments": [
                {"index": i, "filename": a.filename, "size": a.size}
                for i, a in enumerate(model.attachments, start=1) if a.part == number
            ],
        })
    return {
        "day": model.date.strftime("%A, %B ") + f"{model.date.day}, {model.date.year}",
        "people": split_addresses(", ".join(h for h in (model.from_addr, model.to_addrs) if h)),
        "same_people": len(received) == 1,
        "total": len(model.attachments),
        "rows": rows,
    }


def _time(when: datetime | None) -> str:
    return when.strftime("%H:%M %Z").strip() if when else ""


def _when(when: datetime | None) -> str:
    return when.strftime("%a, %d %b %Y %H:%M %Z").strip() if when else "undated"


# ---------------------------------------------------------------------------
# One body among many
# ---------------------------------------------------------------------------

# Elements the parser closes by itself. A closing tag for one that is already
# closed would add an empty paragraph.
_SELF_CLOSING = frozenset({"p", "li", "dd", "dt", "tr", "td", "th", "thead", "tbody", "tfoot", "colgroup", "caption", "rt", "rp"})
# Elements that change how everything after them is read, or belong to a whole page.
_UNSAFE = frozenset({
    "html", "body", "frameset", "frame", "textarea", "plaintext", "xmp", "listing", "select", "option", "optgroup",
    "template", "svg", "math", "button", "noembed", "noframes",
})  # fmt: skip
# A float hangs into the message below, and a page break wastes a page.
_DROP_PROPS = ("float", "clear", "page-break-", "break-", "column")


class _Balancer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self.open: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in _UNSAFE:
            return
        text = ""
        for name, value in attrs:
            if name == "style":
                value = "; ".join(d.strip() for d in parse._split_declarations(value or "")
                                  if d.strip() and not d.strip().lower().startswith(_DROP_PROPS))
            text += f" {name}" if value is None else f' {name}="{escape(value, quote=True)}"'
        self.out.append(f"<{tag}{text}>")
        if tag not in parse._VOID_ELEMENTS:
            self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self.open:
            return
        while (last := self.open.pop()) != tag:
            self._close(last)
        self.out.append(f"</{tag}>")

    def _close(self, tag: str) -> None:
        if tag not in _SELF_CLOSING:
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.out.append(data.replace("<", "&lt;").replace(">", "&gt;"))

    def handle_entityref(self, name: str) -> None:
        self.out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.out.append(f"&#{name};")


def balanced(fragment: str) -> str:
    """*fragment* (from parse.clean_html) with every element it opens closed,
    and none closed that it did not open."""
    parser = _Balancer()
    parser.feed(fragment)
    parser.close()
    while parser.open:
        parser._close(parser.open.pop())
    return "".join(parser.out)
