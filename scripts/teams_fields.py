#!/usr/bin/env python3
"""What a .pst records about its Teams messages, to find out how they could be
grouped into chats.

    python3 scripts/teams_fields.py archive.pst

Prints counts only: which fields are filled in, how many different values each
has, and how many chats grouping by it would make. It never prints a value, so
no name, address, subject, message text or folder name is in the report. Field
names are printed when they look like a program's own labels.

Runs inside the pst2pdf image, with no network and the archive read-only. It
writes no files. The code comes from this checkout, not from the image.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "pst2pdf"
INSIDE = "PST2PDF_TEAMS_FIELDS"

STANDARD = {
    0x0037: "Subject", 0x0070: "ConversationTopic", 0x0071: "ConversationIndex", 0x3013: "ConversationId", 0x007D: "TransportHeaders",
    0x0E1D: "NormalizedSubject", 0x1035: "InternetMessageId", 0x1039: "InternetReferences", 0x1042: "InReplyToId",
    0x0C1A: "SenderName", 0x0042: "SentRepresentingName", 0x0E04: "DisplayTo", 0x0E03: "DisplayCc", 0x300B: "SearchKey",
    0x0E06: "DeliveryTime", 0x0039: "SubmitTime", 0x3007: "CreationTime", 0x3008: "LastModified", 0x001A: "MessageClass",
}  # fmt: skip
BODIES = {0x1000, 0x1009, 0x1013}  # text a person wrote: only its length is looked at
# A chat, a channel, or a one-to-one chat, as Teams names them.
THREAD_ID = re.compile(r"(?:19|48):[\w.+-]{4,200}@(?:thread\.\w+|unq\.gbl\.spaces)", re.ASCII)
LABEL = re.compile(r"[A-Za-z][A-Za-z0-9_.:/-]{0,79}")
MOST_ROWS = 60


def _label_names(archive, props) -> dict[int, str]:
    """{property ID: its name} for the archive's named properties."""
    try:
        entries = props(archive.get_name_to_id_map().get_record_set(0))
        table, text = entries[0x0003].data or b"", entries[0x0004].data or b""
    except (AttributeError, KeyError, OSError, TypeError):
        return {}
    out = {}
    for at in range(0, len(table) - 7, 8):
        number, guid, index = struct.unpack_from("<IHH", table, at)
        name = f"number 0x{number:04x}"
        if guid & 1:
            size = int.from_bytes(text[number : number + 4], "little")
            found = text[number + 4 : number + 4 + size].decode("utf-16-le", "replace")
            name = found if LABEL.fullmatch(found) else "(name not shown)"
        out[0x8000 + index] = name
    return out


def _text(entry) -> str:
    data = entry.data or b""
    if entry.value_type == 0x1F:
        return data.decode("utf-16-le", "replace")
    # Binary can hold text in either encoding.
    return data.decode("latin-1") + "\n" + data.decode("utf-16-le", "replace")


def read(path: Path) -> dict:
    """Everything the report needs, with each value replaced by its hash."""
    import pypff

    from pst2pdf import calpeople, recover

    with open(path, "rb") as fh:
        nodes = calpeople.message_nodes(fh)
    out = {"items": len(nodes), "read": 0, "unreadable": 0, "classes": defaultdict(int), "names": {},
           "fields": defaultdict(dict), "threads": defaultdict(dict), "messages": []}  # fmt: skip

    def digest(value: bytes) -> bytes:
        return hashlib.sha256(value).digest()[:12]

    archive = pypff.file()
    archive.open(str(path))
    try:
        out["names"] = _label_names(archive, calpeople._props)
        for item, folder in recover._items(archive, {n: parent for n, (parent, _) in nodes.items()}, set(nodes)):
            out["read"] += 1
            try:
                props = calpeople._props(item.get_record_set(0))
                kind = calpeople._string(props, 0x001A)
                if "skypeteams" not in kind.lower().split("."):
                    continue
                at = len(out["messages"])
                sender, to = recover._people(item, props)
                people = {p.strip().lower() for p in [sender, *re.split(r"[;,]\s*(?=\")", "; ".join(filter(None, to.values())))] if p.strip(" ;")}
                when = next((t for t in (recover._time(props, key) for key in (0x0039, 0x0E06, 0x3007)) if t), None)
                body = calpeople._string(props, 0x1000)
                if not body and 0x1013 in props:
                    body = re.sub(r"<[^>]*>", " ", (props[0x1013].data or b"").decode("utf-8", "replace")).strip()
                message = {"day": when.date() if when else None, "sender": bool(sender), "people": {digest(p.encode()) for p in people},
                           "length": len(body), "files": nodes[item.identifier][1]}  # fmt: skip
                values, threads = {}, {}
                for key, entry in props.items():
                    data = entry.data
                    if not data or key in BODIES:
                        continue
                    values[key] = digest(data)
                    if entry.value_type in (0x1F, 0x1E, 0x102) and (found := set(THREAD_ID.findall(_text(entry)))):
                        threads[key] = digest("\n".join(sorted(found)).encode())
                if len(index := (props[0x0071].data or b"") if 0x0071 in props else b"") >= 22:
                    values["the first 22 bytes of ConversationIndex"] = digest(index[:22])
                values["the folder it is in"] = digest("\0".join(folder).encode("utf-8", "replace"))
                if people:
                    values["exactly the same people"] = digest(b"".join(sorted(message["people"])))
            except (AttributeError, OSError, UnicodeError, ValueError, struct.error):
                out["unreadable"] += 1
                continue
            out["classes"][kind if LABEL.fullmatch(kind) else "(not shown)"] += 1
            out["messages"].append(message)
            for key, value in values.items():
                out["fields"][key][at] = value
            for key, value in threads.items():
                out["threads"][key][at] = value
    finally:
        archive.close()
    return out


def _grouping(found: dict[int, bytes], messages: list[dict]) -> dict:
    """What grouping by one field would do."""
    groups = defaultdict(list)
    for at, value in found.items():
        groups[value].append(messages[at])
    several = [g for g in groups.values() if len(g) > 1]
    known = [g for g in several if all(m["people"] for m in g)]
    return {
        "filled": len(found), "groups": len(groups), "several": len(several), "largest": max(map(len, groups.values())),
        # In a real chat, somebody is on every message.
        "together": sum(1 for g in known if set.intersection(*(m["people"] for m in g))) / len(known) if known else None,
        "days": sum(len({m["day"] for m in g}) for g in groups.values()),
    }  # fmt: skip


def _field(key, names: dict[int, str]) -> str:
    if isinstance(key, str):
        return key
    name = STANDARD.get(key) or names.get(key)
    return f"{name} (0x{key:04x})" if name else f"0x{key:04x}"


def _table(rows: list[tuple[str, dict]], total: int) -> list[str]:
    out = [f"{'filled':>7} {'groups':>8} {'of 2+':>7} {'largest':>8} {'together':>9} {'chat-days':>10}  field"]
    for name, g in rows[:MOST_ROWS]:
        together = "-" if g["together"] is None else f"{g['together']:.0%}"
        out.append(f"{g['filled'] / total:>7.0%} {g['groups']:>8,} {g['several']:>7,} {g['largest']:>8,} {together:>9} {g['days']:>10,}  {name}")
    if len(rows) > MOST_ROWS:
        out.append(f"(and {len(rows) - MOST_ROWS} more)")
    return out


def report(found: dict) -> str:
    messages, names = found["messages"], found["names"]
    total = len(messages)
    out = ["Teams messages in this archive (counts only: no names, text or other values)", "",
           f"Items in the archive: {found['items']:,}. Teams items read: {total:,}. "
           f"Could not be read: {found['unreadable'] + found['items'] - found['read']:,}."]  # fmt: skip
    if not total:
        return "\n".join([*out, "There are no Teams messages to look at."])
    out += [f"  {n:,} {kind}" for kind, n in sorted(found["classes"].items(), key=lambda c: -c[1])]

    def share(test) -> str:
        return f"{sum(1 for m in messages if test(m)) / total:.0%}"

    out += [
        "", "What a transcript would need:",
        f"  sender {share(lambda m: m['sender'])}, date {share(lambda m: m['day'])}, attachments {share(lambda m: m['files'])}",
        f"  text: none {share(lambda m: not m['length'])}, 1 to 80 characters {share(lambda m: 0 < m['length'] <= 80)}, "
        f"81 to 500 {share(lambda m: 80 < m['length'] <= 500)}, longer {share(lambda m: m['length'] > 500)}",
    ]  # fmt: skip

    out += ["", "Fields that hold a Teams chat or channel ID (the best way to group, when there is one):"]
    rows = [(_field(k, names), _grouping(v, messages)) for k, v in found["threads"].items()]
    out += _table(sorted(rows, key=lambda r: -r[1]["filled"]), total) if rows else ["  none"]

    # A field with one value, or a different one on every message, groups nothing.
    rows = [(k, _grouping(v, messages)) for k, v in found["fields"].items()]
    useful = [(_field(k, names), g) for k, g in rows if g["groups"] > 1 and g["several"]]
    out += ["", "Other fields that messages share:"]
    out += _table(sorted(useful, key=lambda r: (-r[1]["filled"], -(r[1]["together"] or 0), r[1]["groups"])), total) if useful else ["  none"]
    one = sorted(_field(k, names) for k, g in rows if g["groups"] == 1 and g["filled"] > 1)
    each = sorted(_field(k, names) for k, g in rows if not g["several"])
    out += ["", f"The same on every message that has it: {', '.join(one) or 'none'}",
            "", f"Different on every message: {', '.join(each) or 'none'}",
            "", "filled: messages with the field. groups: different values. of 2+: groups of two or more messages.",
            "together: of those, how many have someone who is on every message, as a real chat should.",
            "chat-days: sections a transcript with one section per chat per day (UTC) would have."]  # fmt: skip
    return "\n".join(out)


def _in_docker(path: Path) -> int:
    docker = next((d for c in ("docker", "/usr/local/bin/docker", "/opt/homebrew/bin/docker", "~/.orbstack/bin/docker")
                   if (d := shutil.which(os.path.expanduser(c)))), None)  # fmt: skip
    if docker is None:
        sys.exit("teams_fields: no docker CLI found")
    if subprocess.run([docker, "image", "inspect", IMAGE], capture_output=True).returncode:
        sys.exit(f"teams_fields: no {IMAGE} image, or Docker is not running; start Docker, or build the image with `docker build -t {IMAGE} .`")

    def mount(source: Path, target: str) -> list[str]:  # --mount: a colon in a path would break -v
        return ["--mount", f'type=bind,"source={source}",target={target},readonly']

    # The archive is untrusted input: the same limits as a conversion.
    return subprocess.run(
        [docker, "run", "--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512",
         "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp", "-e", f"{INSIDE}=1", "-e", "PYTHONPATH=/code/src",
         "-e", "PYTHONDONTWRITEBYTECODE=1", *mount(ROOT / "src", "/code/src"), *mount(ROOT / "scripts", "/code/scripts"),
         *mount(path, "/in/archive.pst"), "--entrypoint", "/usr/bin/tini", IMAGE, "--",
         "python", "/code/scripts/teams_fields.py", "/in/archive.pst"],
    ).returncode  # fmt: skip


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0].startswith("-"):
        print(__doc__)
        return 0 if argv in (["-h"], ["--help"]) else 2
    path = Path(argv[0]).expanduser().resolve()
    if not path.is_file():
        sys.exit("teams_fields: that file was not found")
    if not os.environ.get(INSIDE):
        return _in_docker(path)
    try:
        print(report(read(path)))
    except Exception as exc:  # noqa: BLE001 - its text could quote the archive
        sys.exit(f"teams_fields: the archive could not be read ({type(exc).__name__})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
