"""Take out of a PDF's pages what they carry but do not show.

A reviewer can only redact what is on the page. ``convert.sanitize_pdf``
copies an attachment's pages without scripts, annotations and embedded files;
this goes through what is left, the drawing instructions and the objects they
use:

* The replacement and alternate text that tagged PDFs attach to words and
  pictures (``/ActualText``, ``/Alt``, ``/E``), layer names, and comments.
* Images and forms a page lists and never draws.
* Every key of an image or form that drawing it does not need, which is where
  alternate images, file paths and authors' names are kept.
* Camera and editing data inside JPEG and JPEG 2000 pictures, and anything
  after a JPEG's end (a phone's second, uncropped photo).

With ``crop_images``, for LibreOffice's output, the parts of a picture that
were cropped off in the document are painted over too. LibreOffice writes the
whole picture and hides the rest behind a clipping path, so it came back with
a copy and paste. Only what is certainly out of view is painted, so nothing
visible can change. An attached PDF is left alone there: it is the evidence
itself, not a conversion of it.

When a page's instructions cannot be followed they are kept as they are, since
losing part of a page would be worse.
"""

from __future__ import annotations

import io
import logging
import math
import re
import struct
import zlib

log = logging.getLogger(__name__)

IMAGE_KEYS = frozenset(
    {
        "/Type", "/Subtype", "/Width", "/Height", "/ColorSpace", "/BitsPerComponent", "/Intent", "/ImageMask",
        "/Mask", "/Decode", "/Interpolate", "/SMask", "/SMaskInData", "/Matte", "/Filter", "/DecodeParms", "/Length",
    }
)
FORM_KEYS = frozenset(
    {
        "/Type", "/Subtype", "/FormType", "/BBox", "/Matrix", "/Resources", "/Group", "/Filter", "/DecodeParms", "/Length",
    }
)
RESOURCE_KEYS = frozenset({"/Font", "/XObject", "/ColorSpace", "/Pattern", "/Shading", "/ExtGState", "/ProcSet"})
#: Resources a page may list without using, and that can hold content.
PRUNED = ("/XObject", "/Pattern", "/Shading", "/ExtGState")

MAX_DEPTH = 12
MAX_DRAWN = 20_000  # forms drawn while following one page's clipping

# --------------------------------------------------------------------------
# Content streams
# --------------------------------------------------------------------------

_WS = rb"\x00\t\n\x0c\r "
_DELIM = _WS + rb"()<>\[\]{}/%"
_TOKEN = re.compile(
    rb"[" + _WS + rb"]+"
    rb"|(?P<num>[+-]?(?:\d+\.?\d*|\.\d+)(?=[" + _DELIM + rb"]|$))"
    rb"|(?P<name>/[^" + _DELIM + rb"]*)"
    rb"|(?P<op>[^" + _DELIM + rb"]+)"
    rb"|(?P<string>\([^()\\]*(?:\\.[^()\\]*)*\)|<<|>>|<[0-9A-Fa-f" + _WS + rb"]*>|[\[\]{}])"
    rb"|(?P<comment>%[^\r\n]*)"
    rb"|(?P<nested>\()",
    re.S,
)
_ESCAPED = re.compile(rb"#([0-9A-Fa-f]{2})")
_INLINE_END = re.compile(rb"[" + _WS + rb"]EI(?=[" + _WS + rb"]|$)")
_STRING_PART = re.compile(rb"\\.|[()]", re.S)


class Unreadable(Exception):
    """The content stream does not parse; it is left as it is."""


def _name(token: bytes) -> str:
    raw = _ESCAPED.sub(lambda m: bytes([int(m.group(1), 16)]), token)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _string_end(data: bytes, start: int) -> int:
    depth = 0
    for m in _STRING_PART.finditer(data, start):
        if m.group() == b"(":
            depth += 1
        elif m.group() == b")":
            depth -= 1
            if not depth:
                return m.end()
    raise Unreadable("a string has no end")


def _inline_image_end(data: bytes, start: int) -> int:
    """The end of the ``EI`` that closes the inline image whose data begins at
    *start*: the first one followed by something that reads as instructions."""
    for m in _INLINE_END.finditer(data, start):
        if all(b in b"\t\n\r\x0c\x00" or 32 <= b < 127 for b in data[m.end() : m.end() + 24]):
            return m.end()
    raise Unreadable("an inline image has no end")


def operations(data: bytes):
    """(operator, operands, start, end) for each instruction in *data*.
    Operands are floats, names as str, and None for everything else. Comments
    come as the operator ``%``."""
    pos, size = 0, len(data)
    operands: list = []
    first = None
    match = _TOKEN.match
    while pos < size:
        m = match(data, pos)
        if m is None:
            raise Unreadable(f"unexpected byte at {pos}")
        kind, start, pos = m.lastgroup, pos, m.end()
        if kind is None:
            continue
        if kind == "comment":
            yield "%", (), start, pos
            continue
        if kind != "op":
            if first is None:
                first = start
            if kind == "num":
                operands.append(float(m.group()))
            elif kind == "name":
                operands.append(_name(m.group()))
            else:
                if kind == "nested":
                    pos = _string_end(data, start)
                operands.append(None)
            continue
        op = m.group().decode("latin-1")
        if op in ("true", "false", "null"):
            if first is None:
                first = start
            operands.append(None)
            continue
        if op == "ID":
            pos = _inline_image_end(data, pos)
        yield op, operands, start if first is None else first, pos
        operands, first = [], None


def strip_hidden(data: bytes) -> tuple[bytes, set[str]]:
    """*data* without comments and marked-content properties, and every name
    it uses. What a mark contains is drawn as before."""
    names: set[str] = set()
    out: list[bytes] = []
    done = 0
    for op, operands, start, end in operations(data):
        if op in ("BDC", "DP"):
            new = b"/Span BMC" if op == "BDC" else b"/Span MP"
        elif op == "%":
            new = b" "
        else:
            names.update(v for v in operands if isinstance(v, str))
            continue
        out += (data[done:start], new)
        done = end
    if not done:
        return data, names
    out.append(data[done:])
    return b"".join(out), names


# --------------------------------------------------------------------------
# Pictures
# --------------------------------------------------------------------------


def strip_jpeg(data: bytes) -> bytes:
    """*data* without its APPn and comment segments, apart from Adobe's, which
    says how the colors are stored, and without anything after its end. As it
    was when it does not parse."""
    if data[:2] != b"\xff\xd8":
        return data
    out = [b"\xff\xd8"]
    pos, size = 2, len(data)
    while pos + 4 <= size:
        if data[pos] != 0xFF:
            return data
        marker = data[pos + 1]
        if marker == 0xFF:  # padding
            pos += 1
            continue
        if marker == 0xD9:
            return b"".join([*out, b"\xff\xd9"])
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        end = pos + 2 + length
        if length < 2 or end > size:
            return data
        if not (0xE0 <= marker <= 0xEF or marker == 0xFE) or (marker == 0xEE and data[pos + 4 : pos + 9] == b"Adobe"):
            out.append(data[pos:end])
        pos = end
        if marker != 0xDA:
            continue
        while True:  # the picture itself, up to the next real marker
            nxt = data.find(b"\xff", pos)
            if nxt < 0 or nxt + 1 >= size:
                out.append(data[end:])
                return b"".join(out)  # cut short: no end marker, nothing after it
            if data[nxt + 1] == 0 or 0xD0 <= data[nxt + 1] <= 0xD7:
                pos = nxt + 2
                continue
            if data[nxt + 1] == 0xFF:
                pos = nxt + 1
                continue
            break
        out.append(data[end:nxt])
        pos = nxt
    return b"".join([*out, b"\xff\xd9"]) if data[pos : pos + 2] == b"\xff\xd9" else data


def strip_jp2(data: bytes) -> bytes:
    """*data* without a JPEG 2000 file's XML and vendor boxes."""
    if data[4:8] != b"jP  ":
        return data
    out, pos = [], 0
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos : pos + 8])
        if length == 1 and pos + 16 <= len(data):
            length = int.from_bytes(data[pos + 8 : pos + 16], "big")
        elif length == 0:
            length = len(data) - pos
        if length < 8 or pos + length > len(data):
            return data
        if kind not in (b"xml ", b"uuid", b"uinf"):
            out.append(data[pos : pos + length])
        pos += length
    return b"".join(out)


def _filters(obj) -> list[str]:
    value = obj.get("/Filter")
    value = value.get_object() if value is not None else []
    return [str(v.get_object()) for v in value] if isinstance(value, list) else [str(value)]


def _store(obj, data: bytes, compress: bool = True) -> None:
    """Replace a stream's bytes. *compress*: *data* is plain, not already in
    the form its last filter reads."""
    from pypdf.generic import EncodedStreamObject, NameObject

    if compress:
        obj.pop("/DecodeParms", None)
        if isinstance(obj, EncodedStreamObject):
            data = zlib.compress(data)
            obj[NameObject("/Filter")] = NameObject("/FlateDecode")
    obj._data = data
    if hasattr(obj, "decoded_self"):
        obj.decoded_self = None


def _strip_picture(obj) -> None:
    strip = {"/DCTDecode": strip_jpeg, "/JPXDecode": strip_jp2}
    filters = _filters(obj)
    if len(filters) == 1 and filters[0] in strip:
        clean = strip[filters[0]](obj._data)
        if clean != obj._data:
            _store(obj, clean, compress=False)
    elif len(filters) == 2 and filters[0] == "/FlateDecode" and filters[1] in strip and "/DecodeParms" not in obj:
        try:
            inner = zlib.decompress(obj._data)
        except zlib.error:
            return
        clean = strip[filters[1]](inner)
        if clean != inner:
            _store(obj, zlib.compress(clean), compress=False)


def _components(space) -> int | None:
    """Samples per pixel in a color space, None when it is an unusual one."""
    space = space.get_object() if space is not None else None
    if isinstance(space, list) and space:
        kind = str(space[0].get_object())
        if kind == "/ICCBased":
            return int(space[1].get_object()["/N"])
        return {"/Indexed": 1, "/CalRGB": 3, "/CalGray": 1, "/Lab": 3}.get(kind)
    return {"/DeviceRGB": 3, "/DeviceGray": 1, "/DeviceCMYK": 4}.get(str(space))


def _extend_edges(im, left: int, top: int, right: int, bottom: int) -> None:
    """Repeat the outermost visible pixels as far as their JPEG block goes. A
    block that is part picture and part white would smear into the picture."""
    width, height = im.size
    # Not the pixel kept to spare: it can be the first of what was cropped off.
    if right - left > 4 and bottom - top > 4:
        left, right = left + 2 * (left > 0), right - 2 * (right < width)
        top, bottom = top + 2 * (top > 0), bottom - 2 * (bottom < height)
    block = 16
    x0, x1 = left // block * block, min(width, -(-right // block) * block)
    y0, y1 = top // block * block, min(height, -(-bottom // block) * block)
    for edge, band in (
        ((left, top, left + 1, bottom), (x0, top, left, bottom)),
        ((right - 1, top, right, bottom), (right, top, x1, bottom)),
        ((x0, top, x1, top + 1), (x0, y0, x1, top)),
        ((x0, bottom - 1, x1, bottom), (x0, bottom, x1, y1)),
    ):
        size = band[2] - band[0], band[3] - band[1]
        if size[0] > 0 and size[1] > 0:
            im.paste(im.crop(edge).resize(size), band)


def _blank_outside(obj, seen: tuple[float, float, float, float] | None, transparent: bool = False) -> bool:
    """Paint over everything in the image *obj* outside *seen* (left, bottom,
    right, top, as fractions of it; None when none of it shows). False when
    the image is of a kind this cannot paint."""
    width, height = int(obj["/Width"]), int(obj["/Height"])
    if seen is None:
        left = right = top = bottom = 0
    else:
        # A pixel to spare on each side, for rounding.
        left = max(0, math.floor(seen[0] * width) - 1)
        right = min(width, math.ceil(seen[2] * width) + 1)
        top = max(0, math.floor((1 - seen[3]) * height) - 1)
        bottom = min(height, math.ceil((1 - seen[1]) * height) + 1)
    if (left, top, right, bottom) == (0, 0, width, height):
        return True
    filters = _filters(obj)
    if filters == ["/DCTDecode"]:
        from PIL import Image

        with Image.open(io.BytesIO(obj._data)) as im:
            if im.size != (width, height) or im.mode not in ("L", "RGB"):
                return False
            im.load()
            white = 0 if transparent else (255 if im.mode == "L" else (255, 255, 255))
            for box in ((0, 0, width, top), (0, bottom, width, height), (0, top, left, bottom), (right, top, width, bottom)):
                if box[0] < box[2] and box[1] < box[3]:
                    im.paste(white, box)
            if seen is not None:
                _extend_edges(im, left, top, right, bottom)
            out = io.BytesIO()
            im.save(out, "JPEG", quality="keep")  # the same tables, so what shows is as it was
        _store(obj, strip_jpeg(out.getvalue()), compress=False)
        return True
    if any(f not in ("/FlateDecode", "/LZWDecode", "/ASCII85Decode", "/ASCIIHexDecode", "/RunLengthDecode") for f in filters):
        return False
    stencil = bool(obj.get("/ImageMask"))
    depth = 1 if stencil else int(obj.get("/BitsPerComponent", 8))
    samples = 1 if stencil else _components(obj.get("/ColorSpace"))
    if not samples:
        return False
    stride = (width * samples * depth + 7) // 8
    data = bytearray(obj.get_data())
    if len(data) != stride * height:
        return False  # readers would not agree on what this shows
    # White, except where a value is a place in a palette or means see-through.
    palette = str(getattr(obj.get("/ColorSpace"), "get_object", lambda: "")()).startswith("['/Indexed'")
    fill = b"\x00" if transparent or palette or samples == 4 else b"\xff"
    first, last = left * samples * depth // 8, (right * samples * depth + 7) // 8
    for row in range(height):
        at = row * stride
        if not top <= row < bottom:
            data[at : at + stride] = fill * stride
        else:
            data[at : at + first] = fill * first
            data[at + last : at + stride] = fill * (stride - last)
    _store(obj, bytes(data))
    return True


# --------------------------------------------------------------------------
# What of each picture shows
# --------------------------------------------------------------------------

Matrix = tuple[float, float, float, float, float, float]
Box = tuple[float, float, float, float]


def _times(m: Matrix, n: Matrix) -> Matrix:
    """First *m*, then *n*."""
    return (
        m[0] * n[0] + m[1] * n[2], m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2], m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4], m[4] * n[1] + m[5] * n[3] + n[5],
    )


def _bounds(points) -> Box:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _map(box: Box, m: Matrix) -> Box:
    """The upright box around *box* after *m*: never smaller than it."""
    x0, y0, x1, y1 = box
    return _bounds([(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))])


def _overlap(a: Box, b: Box) -> Box | None:
    box = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return box if box[0] < box[2] and box[1] < box[3] else None


_PAINT = frozenset(("n", "S", "s", "f", "F", "f*", "B", "B*", "b", "b*"))


class _Visible:
    """Follows a page's instructions and notes how much of each image shows.
    A clipping path counts as the upright box around it, so what is noted can
    be more than what shows, never less."""

    def __init__(self) -> None:
        self.images: dict[int, tuple[object, Box | None]] = {}  # id(image) -> image, fraction that shows
        self.drawn = 0

    def follow(self, data: bytes, resources, matrix: Matrix, clip: Box | None, depth: int = 0) -> None:
        self.drawn += 1
        if depth > MAX_DEPTH or self.drawn > MAX_DRAWN:
            raise Unreadable("too many forms inside forms")
        xobjects = _dict(resources, "/XObject")
        stack: list[tuple[Matrix, Box | None]] = []
        points: list[tuple[float, float]] = []
        clipping = False
        for op, args, _start, _end in operations(data):
            if op == "q":
                stack.append((matrix, clip))
            elif op == "Q":
                if stack:
                    matrix, clip = stack.pop()
            elif op == "cm":
                matrix = _times(self._numbers(args, 6), matrix)
            elif op == "re":
                x, y, w, h = self._numbers(args, 4)
                box = _map((min(x, x + w), min(y, y + h), max(x, x + w), max(y, y + h)), matrix)
                points += (box[:2], box[2:])
            elif op in ("m", "l", "c", "v", "y"):
                values = self._numbers(args, {"c": 6, "v": 4, "y": 4}.get(op, 2))
                for x, y in zip(values[::2], values[1::2]):
                    points.append((matrix[0] * x + matrix[2] * y + matrix[4], matrix[1] * x + matrix[3] * y + matrix[5]))
            elif op in ("W", "W*"):
                clipping = True
            elif op in _PAINT:
                if clipping and points and clip is not None:
                    clip = _overlap(clip, _bounds(points))
                points, clipping = [], False
            elif op == "Do" and args and args[-1] in xobjects:
                obj = xobjects[args[-1]].get_object()
                if obj.get("/Subtype") == "/Image":
                    self._note(obj, matrix, clip)
                elif obj.get("/Subtype") == "/Form":
                    inner = _times(tuple(float(v) for v in obj.get("/Matrix", (1, 0, 0, 1, 0, 0))), matrix)
                    bbox = [float(v) for v in obj["/BBox"]]
                    box = (min(bbox[0], bbox[2]), min(bbox[1], bbox[3]), max(bbox[0], bbox[2]), max(bbox[1], bbox[3]))
                    self.follow(
                        obj.get_data(), obj.get("/Resources", resources), inner,
                        _overlap(clip, _map(box, inner)) if clip is not None else None, depth + 1,
                    )

    @staticmethod
    def _numbers(args, count: int):
        values = tuple(args[-count:])
        if len(values) != count or not all(isinstance(v, float) for v in values):
            raise Unreadable("an instruction lacks its numbers")
        return values

    def _note(self, image, matrix: Matrix, clip: Box | None) -> None:
        _, before = self.images.get(id(image), (image, None))
        shows = None
        if clip is not None:
            a, b, c, d, e, f = matrix
            det = a * d - b * c
            if abs(det) < 1e-9:
                shows = (0.0, 0.0, 1.0, 1.0)
            else:
                inverse = (d / det, -b / det, -c / det, a / det, (c * f - d * e) / det, (b * e - a * f) / det)
                shows = _overlap(_map(clip, inverse), (0.0, 0.0, 1.0, 1.0))
        if before is not None:
            shows = before if shows is None else _bounds((before[:2], before[2:], shows[:2], shows[2:]))
        self.images[id(image)] = (image, shows)


# --------------------------------------------------------------------------
# Pages
# --------------------------------------------------------------------------


def _dict(parent, key: str):
    value = parent.get_object().get(key) if parent is not None else None
    value = value.get_object() if value is not None else None
    return value if isinstance(value, dict) else {}


def _page_data(page) -> bytes:
    contents = page.get("/Contents")
    contents = contents.get_object() if contents is not None else None
    if contents is None:
        return b""
    if isinstance(contents, list):
        parts = [part.get_object() for part in contents]
        return b"\n".join(part.get_data() for part in parts if hasattr(part, "get_data"))
    return contents.get_data()


def _keep(obj, allowed: frozenset[str]) -> None:
    for key in [k for k in obj if k not in allowed]:
        del obj[key]


class _Cleaner:
    def __init__(self, writer) -> None:
        self.writer = writer
        self.names: dict[int, set[str]] = {}  # id(stream) -> names it uses, its unnamed resources' users included
        self.active: set[int] = set()
        self.unread = 0

    def page(self, page) -> None:
        from pypdf.generic import EncodedStreamObject, NameObject

        try:
            before = _page_data(page)
            after, names = strip_hidden(before)
        except Unreadable as exc:
            log.warning("a page's instructions could not be checked for hidden data: %s", exc)
            self.unread += 1
            return
        if after != before:
            stream = EncodedStreamObject()
            _store(stream, after)
            page[NameObject("/Contents")] = self.writer._add_object(stream)
        page[NameObject("/Resources")] = self.resources(page.get("/Resources"), names)

    def resources(self, resources, names: set[str]):
        """A dictionary of its own for one page or form, holding what it uses.
        *names* grows by what forms without resources of their own use."""
        from pypdf.generic import DictionaryObject, NameObject

        own = DictionaryObject()
        if resources is None:
            return own
        resources = resources.get_object()
        entries = {key: _dict(resources, key) for key in PRUNED}
        fonts = _dict(resources, "/Font")
        done: set[tuple[str, str]] = set()
        # Until nothing is added: a form without its own resources can draw
        # another that is listed here too.
        while True:
            todo = [(k, n) for k, e in entries.items() for n in e if n in names and (k, n) not in done]
            todo += [("/Font", n) for n in fonts if ("/Font", n) not in done]
            if not todo:
                break
            for key, name in todo:
                done.add((key, name))
                names |= self.object((fonts if key == "/Font" else entries[key])[name].get_object())
        for key in resources:
            if key not in RESOURCE_KEYS:
                continue
            if key not in entries:
                own[NameObject(key)] = resources.raw_get(key)
                continue
            kept = DictionaryObject()
            for name in entries[key]:
                if (key, name) in done:
                    kept[NameObject(name)] = entries[key].raw_get(name)
            if kept:
                own[NameObject(key)] = kept
        return own

    def object(self, obj) -> set[str]:
        """Clean one resource. Returns the names it looks up in the resources
        of whatever draws it: empty when it has its own."""
        if not isinstance(obj, dict) or id(obj) in self.active:
            return set()
        if id(obj) in self.names:
            return self.names[id(obj)]
        self.active.add(id(obj))
        try:
            found = self._object(obj)
        finally:
            self.active.discard(id(obj))
        self.names[id(obj)] = found
        return found

    def _object(self, obj) -> set[str]:
        subtype = obj.get("/Subtype")
        if subtype == "/Image":
            _keep(obj, IMAGE_KEYS)
            _strip_picture(obj)
            for key in ("/SMask", "/Mask"):
                mask = obj.get(key)
                mask = mask.get_object() if mask is not None else None
                if hasattr(mask, "get_data"):
                    self.object(mask)
            return set()
        if subtype == "/Form":
            _keep(obj, FORM_KEYS)
            return self.stream(obj)
        if obj.get("/PatternType") == 1 and hasattr(obj, "get_data"):
            return self.stream(obj)
        if subtype == "/Type3":
            names: set[str] = set()
            for glyph in _dict(obj, "/CharProcs").values():
                names |= self.stream(glyph.get_object(), font=True)
            return self.owned(obj, names)
        mask = obj.get("/SMask")  # a graphics state's
        mask = mask.get_object() if mask is not None else None
        if isinstance(mask, dict) and mask.get("/G") is not None:
            return self.object(mask["/G"].get_object())
        return set()

    def stream(self, obj, font: bool = False) -> set[str]:
        from pypdf.errors import PyPdfError

        try:
            before = obj.get_data()
            after, names = strip_hidden(before)
        except (Unreadable, PyPdfError, zlib.error) as exc:
            log.warning("a drawing's instructions could not be checked for hidden data: %s", exc)
            self.unread += 1
            # Nothing it may use can be dropped.
            return {n for key in PRUNED for n in _dict(obj.get("/Resources"), key)}
        if after != before:
            _store(obj, after)
        return names if font else self.owned(obj, names)

    def owned(self, obj, names: set[str]) -> set[str]:
        from pypdf.generic import NameObject

        if obj.get("/Resources") is None:
            return names
        obj[NameObject("/Resources")] = self.resources(obj["/Resources"], names)
        return set()


def _shown_whole(writer) -> set[int]:
    """Images used other than by being drawn on a page or in a form: as part
    of a pattern, a mask or a font. How much of them shows is not worked out."""
    found: set[int] = set()
    seen: set[int] = set()

    def visit(resources, inside: bool) -> None:
        for key in PRUNED + ("/Font",):
            for name in _dict(resources, key):
                obj = _dict(resources, key)[name].get_object()
                if not isinstance(obj, dict):
                    continue
                if obj.get("/Subtype") == "/Image":
                    if inside:
                        found.add(id(obj))
                    continue
                within = inside or key != "/XObject"
                mark = hash((id(obj), within))
                if mark in seen:
                    continue
                seen.add(mark)
                if obj.get("/Resources") is not None:
                    visit(obj["/Resources"], within)
                group = _dict(obj, "/SMask").get("/G")
                if group is not None and group.get_object().get("/Resources") is not None:
                    visit(group.get_object()["/Resources"], True)

    for page in writer.pages:
        visit(page.get("/Resources"), False)
    return found


def _crop_images(writer) -> int:
    """Paint over the cropped-off parts of every image. Returns how many
    images have such parts and could not be painted."""
    visible = _Visible()
    for number, page in enumerate(writer.pages, start=1):
        box = page.cropbox
        clip = (float(box.left), float(box.bottom), float(box.right), float(box.top))
        visible.drawn = 0
        try:
            visible.follow(_page_data(page), page.get("/Resources"), (1, 0, 0, 1, 0, 0), clip)
        except (Unreadable, KeyError, TypeError, ValueError) as exc:
            # An image on this page may be on others, so none can be judged.
            log.warning("cropped pictures were left as they are: page %d: %s", number, exc)
            return len(visible.images) or 1
    whole = _shown_whole(writer)
    failed = 0
    for key, (image, shows) in visible.images.items():
        if key in whole or shows == (0.0, 0.0, 1.0, 1.0):
            continue
        try:
            done = _blank_outside(image, shows)
            for mask in ("/SMask", "/Mask"):
                value = image.get(mask)
                value = value.get_object() if value is not None else None
                if hasattr(value, "get_data"):
                    done = _blank_outside(value, shows, transparent=True) and done
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - a damaged picture must not lose the document
            log.debug("cropped picture: %s: %s", type(exc).__name__, exc)
            done = False
        if not done:
            failed += 1
    if failed:
        log.warning("%d cropped picture(s) still hold the part that was cropped off", failed)
    return failed


def clean(writer, crop_images: bool = False) -> dict[str, int]:
    """Clean every page of a ``PdfWriter`` in place. Returns how many
    drawings could not be checked and how many crops could not be painted."""
    cleaner = _Cleaner(writer)
    for page in writer.pages:
        cleaner.page(page)
    uncropped = _crop_images(writer) if crop_images else 0
    return {"unchecked": cleaner.unread, "uncropped": uncropped}
