"""What people added to a PDF: notes, stamps, highlights, typed text, form
values and attached files.

They sit in annotations beside the page, and all annotations go when a PDF is
made safe (``convert.sanitize_pdf``), since they can carry links, scripts and
text nobody sees. What an annotation shows is therefore drawn onto the page
first, and :func:`collect` lists what is then still missing for a page added
at the end: the text of notes, who wrote them, and the names of attached files.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

#: Never drawn or listed: links show nothing, and a popup is the window of a
#: note that is listed itself.
SILENT = frozenset({"/Link", "/Popup"})
_KINDS = {
    "/Text": "note", "/FreeText": "typed text", "/Stamp": "stamp", "/Highlight": "highlight", "/Underline": "underline",
    "/Squiggly": "underline", "/StrikeOut": "strikeout", "/Ink": "drawing", "/Line": "line", "/Square": "box", "/Circle": "circle",
    "/Polygon": "shape", "/PolyLine": "line", "/Caret": "insertion mark", "/FileAttachment": "attached file",
    "/Redact": "redaction mark", "/Widget": "form field", "/Watermark": "watermark", "/Sound": "sound", "/Movie": "movie",
    "/Screen": "video or sound", "/3D": "3D model", "/RichMedia": "video or sound",
}  # fmt: skip
_HIDDEN = 2 | 32  # Hidden, NoView
_TEXT_MAX = 20_000


def hidden(annot) -> bool:
    return bool(int(annot.get("/F", 0) or 0) & _HIDDEN)


def _text(value) -> str:
    if value is None:
        return ""
    value = value.get_object() if hasattr(value, "get_object") else value
    if hasattr(value, "get_data"):  # a long text can be a stream
        value = value.get_data()
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if isinstance(value, list):
        return ", ".join(filter(None, (_text(v) for v in value)))
    return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()[:_TEXT_MAX]


def _name(value) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", _text(value).lstrip("/#"))


def _date(value) -> str:
    match = re.match(r"D?:?(\d{4})(\d\d)(\d\d)(?:(\d\d)(\d\d))?", _text(value))
    if not match:
        return ""
    year, month, day, hour, minute = match.groups()
    return f"{year}-{month}-{day}" + (f" {hour}:{minute}" if hour else "")


def _inherited(annot, key: str):
    """A form field's value can be on the field its box belongs to."""
    for _ in range(20):
        if annot is None:
            return None
        if key in annot:
            return annot[key]
        parent = annot.get("/Parent")
        annot = parent.get_object() if parent is not None else None
    return None


def _file_name(spec) -> str:
    spec = spec.get_object() if spec is not None else None
    if spec is None:
        return ""
    return _text(spec.get("/UF") or spec.get("/F")) if hasattr(spec, "get") else _text(spec)


def _describe(annot, drawn: bool) -> str:
    """One entry of the list, or "" when the page shows it all."""
    kind = str(annot.get("/Subtype", ""))
    if kind in SILENT:
        return ""
    if kind == "/Widget":
        value = _inherited(annot, "/V")
        field = _text(_inherited(annot, "/T"))
        button = _text(_inherited(annot, "/FT")) == "/Btn"
        text = _name(value) if button else _text(value)
        if drawn or not text or (button and text == "Off") or _text(_inherited(annot, "/FT")) == "/Sig":
            return ""
        return f"form field{f' “{field}”' if field else ''}{', hidden' if hidden(annot) else ''}:\n{text}"
    what = _KINDS.get(kind, kind.lstrip("/") or "annotation")
    text = _text(annot.get("/Contents"))
    if kind == "/FileAttachment":
        text = "\n".join(filter(None, [f"{_file_name(annot.get('/FS')) or 'no name'} (the file itself is not included)", text]))
    elif kind == "/Redact":
        what = "area marked for redaction, which was never applied"
        text = "\n".join(filter(None, [_text(annot.get("/OverlayText")), text]))
    elif kind == "/FreeText" and drawn:
        return ""
    elif kind == "/Stamp" and not text and not drawn:
        text = _name(annot.get("/Name")) or "(no text)"
    if not text and drawn and kind != "/Redact":
        return ""
    author, when = _text(annot.get("/T")), _date(annot.get("/CreationDate") or annot.get("/M"))
    who = (f" by {author}" if author else "") + (f" on {when}" if when else "")
    reply = "reply, " if annot.get("/IRT") is not None else ""
    where = ", hidden" if hidden(annot) else ("" if drawn else ", not shown on the page")
    return f"{reply}{what}{who}{where}:\n{text}" if text else f"{reply}{what}{who}{where}"


def collect(number: int, annots: Iterable, drawn: set[int]) -> list[str]:
    """The entries for page *number*. *drawn* are the positions of the
    annotations whose look is now part of the page."""
    out = []
    for at, ref in enumerate(annots):
        try:
            annot = ref.get_object()
            entry = _describe(annot, at in drawn) if annot is not None else ""
        except Exception:  # noqa: BLE001 - say that there was one
            entry = "an annotation that could not be read"
        if entry:
            out.append(f"Page {number}, {entry}")
    return out


def attached_files(reader) -> list[str]:
    try:
        names = [_text(name) for name in reader.attachments]
    except Exception:  # noqa: BLE001
        return ["This PDF may have files attached to it. The list could not be read."]
    return ["Files attached to this PDF, which are not included:\n" + "\n".join(names)] if names else []


def supplement(entries: list[str]) -> str:
    if not entries:
        return ""
    return (
        "Added during conversion. This page is not part of the PDF.\n\n"
        "Notes, comments and other additions that the pages before this one do not show in full:\n\n" + "\n\n".join(entries) + "\n"
    )
