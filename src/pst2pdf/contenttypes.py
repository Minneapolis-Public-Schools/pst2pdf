"""What kind of content an item is (Teams message, email, calendar item,
something else): ``--only``, which limits a run to some kinds, and the word
for each item in the index and the bookmarks.

What an item is comes from its Outlook message class, which recover.py reads
from readpst's log for the files readpst wrote and from the archive for the
rest. It matters most for meeting invitations: readpst writes those as mail,
and nothing in the file says for certain that they are not.

A run that leaves items out must say so, or a production could pass for
everything the archive held. So nothing is dropped here without being counted,
and an item whose kind cannot be known is never among those left out.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

from .model import MessageModel

#: name on the command line -> (one of them, several of them), as START HERE says it
TYPES: dict[str, tuple[str, str]] = {
    "email": ("email message", "email messages"),
    "teams": ("Teams message", "Teams messages"),
    "calendar": ("calendar item or meeting invitation", "calendar items and meeting invitations"),
    "other": ("task, note or other item", "tasks, notes and other items"),
}


class NothingSelected(Exception):
    """The archive holds nothing of the chosen types."""


def parse_list(text: str) -> list[str]:
    """``--only``'s value, for argparse: names in TYPES's order. Naming every
    type is the same as not asking."""
    names = {n.strip().lower() for n in text.split(",") if n.strip()}
    unknown = sorted(names - TYPES.keys())
    if unknown or not names:
        problem = f"unknown type{'' if len(unknown) == 1 else 's'} {', '.join(unknown)}" if unknown else "no type given"
        raise argparse.ArgumentTypeError(f"{problem}; choose from {', '.join(TYPES)}")
    return [] if names == TYPES.keys() else [t for t in TYPES if t in names]


def is_meeting_message(message_class: str) -> bool:
    """An invitation, a reply to one, or a cancellation."""
    return message_class.lower().startswith("ipm.schedule.")


def type_of(model: MessageModel) -> str:
    """The TYPES name of an item."""
    name = model.message_class.lower()
    if "skypeteams" in name.split("."):  # IPM.SkypeTeams.Message, IPM.AppointmentSnapshot.SkypeTeams.Meeting
        return "teams"
    if model.kind == "calendar" or is_meeting_message(name) or name == "ipm.appointment" or name.startswith("ipm.appointment."):
        return "calendar"
    # The rest of what readpst writes is mail: signed messages, bounces, receipts.
    return "other" if model.item_type else "email"


#: item types whose name is too long, or says too little, for the index
_SHORT = {"Journal entry": "Journal", "Sharing message": "Sharing", "Outlook item": "Other"}


def label(model: MessageModel) -> str:
    """The word for an item in the index and the bookmarks. Bookmarks are not
    redacted, so it only ever comes from the fixed lists here and in
    recover.py, never from the item's own text."""
    kind = type_of(model)
    if kind == "calendar":
        return "Invite" if is_meeting_message(model.message_class) else "Calendar"
    if kind == "other":
        return _SHORT.get(model.item_type, model.item_type)
    return {"email": "Email", "teams": "Teams"}[kind]


def may_hide_invitations(models: Iterable[MessageModel]) -> bool:
    """Whether something labeled "Email" could be a meeting invitation: its
    file was never matched with an item of the archive, so its class is not known."""
    return any(not m.node_id and type_of(m) == "email" for m in models)


def split(models: Iterable[MessageModel], only: list[str]) -> tuple[list[MessageModel], list[MessageModel]]:
    """(the items of the chosen types, the others)."""
    chosen: list[MessageModel] = []
    left_out: list[MessageModel] = []
    for model in models:
        (chosen if type_of(model) in only else left_out).append(model)
    return chosen, left_out


def count(models: Iterable[MessageModel]) -> dict[str, int]:
    """{type: how many}, in TYPES's order, without the types there are none of."""
    found = Counter(type_of(m) for m in models)
    return {t: found[t] for t in TYPES if found[t]}


def _join(parts: list[str]) -> str:
    return " and ".join(parts) if len(parts) < 3 else f"{', '.join(parts[:-1])}, and {parts[-1]}"


def names(only: Iterable[str]) -> str:
    """"email messages and Teams messages"."""
    return _join([TYPES[t][1] for t in only])


def describe(counts: Mapping[str, int]) -> str:
    """"12 email messages and 1 Teams message"."""
    return _join([f"{n:,} {TYPES[t][n != 1]}" for t, n in counts.items()])


def context(only: list[str], left_out: Mapping[str, int] | None, types_known: bool) -> dict[str, Any] | None:
    """For _only.html on the pages that are kept back; None without --only."""
    if not only:
        return None
    left_out = left_out or {}
    return {
        "types": names(only),
        "left_out": sum(left_out.values()),
        "breakdown": describe(left_out),
        # Only a choice between the two needs to tell an invitation from mail.
        "invitations_unknown": not types_known and ("email" in only) != ("calendar" in only),
    }
