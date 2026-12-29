"""Older spreadsheets with every formula replaced by its saved result.

LibreOffice works TODAY() and the like out again whenever it opens a file, so
a dated sheet seems to be from the day of the conversion. The result the sender
last saw is saved beside each formula. For .xlsx, ``spreadsheet.prepare`` uses
it; the formats LibreOffice has to rewrite first are changed here, before it
sees them:

* .xls: the records of the workbook stream. A formula's record becomes that of
  a plain number, text or truth value, and what is left of its length goes to
  a record with an unused number. Every offset in the file stays as it was.
* .xlsb: the same, on the records of each sheet, which may change in length.
* .ods: the formula attributes of the cells are dropped.

A file this cannot read comes back as it was, and ``spreadsheet.prepare`` then
finds the date formulas still in it and says so on the added page.
"""

from __future__ import annotations

import io
import re
import struct
import zipfile

from .spreadsheet import MAX_PART_BYTES, _Rewriter

_FORMULA, _STRING, _CONTINUE, _FILEPASS, _BOF = 0x0006, 0x0207, 0x003C, 0x002F, 0x0809
_BLANK, _NUMBER, _LABEL, _BOOLERR = 0x0201, 0x0203, 0x0204, 0x0205
_SHARED = frozenset({0x0221, 0x0236, 0x04BC})  # array, data table and shared formulas, after the first cell's record
_UNUSED = 0x0F0F  # no record has this number, so readers skip it
_RECORD_MAX = 8224


def freeze(content: bytes, ext: str) -> bytes:
    try:
        if ext in ("xls", "xlt"):
            return _xls(content)
        if ext == "xlsb":
            return _parts(content, re.compile(r"xl/worksheets/[^/]+\.bin"), _xlsb_sheet)
        if ext == "ods":
            return _parts(content, re.compile(r"content\.xml"), lambda xml: _Ods().run(xml))
    except MemoryError:
        raise
    except Exception:  # noqa: BLE001 - malformed in any of a hundred ways
        pass
    return content


def _parts(content: bytes, wanted: re.Pattern, change) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as target:
        if any(i.file_size > MAX_PART_BYTES for i in source.infolist()):
            return content
        for info in source.infolist():
            data = source.read(info)
            # An .ods has to begin with its type, stored as it is.
            how = zipfile.ZIP_STORED if info.filename == "mimetype" else None
            target.writestr(info.filename, change(data) if wanted.fullmatch(info.filename) else data, compress_type=how)
    return out.getvalue()


class _Ods(_Rewriter):
    def begin(self, local, attrs):
        if local in ("table-cell", "covered-table-cell") and any(k.endswith(":value-type") for k in attrs):
            return {k: v for k, v in attrs.items() if k.rsplit(":", 1)[-1] not in _ODS_FORMULA}
        return attrs


_ODS_FORMULA = frozenset({"formula", "number-matrix-columns-spanned", "number-matrix-rows-spanned"})


# --- .xls (BIFF8) -----------------------------------------------------------


def _xls(content: bytes) -> bytes:
    import olefile

    with olefile.OleFileIO(io.BytesIO(content)) as ole:
        if not ole.exists("Workbook"):
            return content  # Excel 95 and before
        before = ole.openstream("Workbook").read()
        after = _biff(before)
        if after == before:
            return content
        ole.write_stream("Workbook", after)
        return ole.fp.getvalue()


def _records(data: bytes) -> list[tuple[int, int, int]]:
    """(number, start, end), header included."""
    out, at = [], 0
    while at + 4 <= len(data):
        kind, size = struct.unpack_from("<HH", data, at)
        if at + 4 + size > len(data):
            raise ValueError("record past the end")
        if kind == 0 and size == 0:  # the stream's padding
            break
        out.append((kind, at, at + 4 + size))
        at += 4 + size
    return out


def _biff(data: bytes) -> bytes:
    records = _records(data)
    if not records or records[0][0] != _BOF or data[4:6] != b"\x00\x06" or any(kind == _FILEPASS for kind, _, _ in records):
        return data
    found: list[tuple[int, int, bytes]] = []  # start, end, the record to put there
    real = False
    for i, (kind, start, end) in enumerate(records):
        if kind != _FORMULA or end - start < 4 + 20:
            continue
        cell, result = data[start + 4 : start + 10], data[start + 10 : start + 18]
        j = i + 1
        while j < len(records) and records[j][0] in _SHARED:
            j += 1
        shared_end = records[j - 1][2]
        if result[6:] != b"\xff\xff":
            real = real or result != bytes(8)
            found.append((start, shared_end, _record(_NUMBER, cell + result)))
        elif result[0] == 0:
            if j >= len(records) or records[j][0] != _STRING or (j + 1 < len(records) and records[j + 1][0] == _CONTINUE):
                continue
            real = True
            found.append((start, records[j][2], _record(_LABEL, cell + data[records[j][1] + 4 : records[j][2]])))
        elif result[0] in (1, 2):
            real = True
            found.append((start, shared_end, _record(_BOOLERR, cell + bytes([result[2], result[0] - 1]))))
        elif result[0] == 3:
            real = True
            found.append((start, shared_end, _record(_BLANK, cell)))
    # Programs that cannot work formulas out save 0 for every one of them.
    if not real:
        return data
    out = bytearray(data)
    for start, end, record in found:
        spare = end - start - len(record)
        filler = b""
        while spare:
            size = min(spare, _RECORD_MAX)
            if 0 < spare - size < 4:
                size -= 4
            filler += struct.pack("<HH", _UNUSED, size - 4) + bytes(size - 4)
            spare -= size
        out[start:end] = record + filler
    return bytes(out)


def _record(kind: int, body: bytes) -> bytes:
    return struct.pack("<HH", kind, len(body)) + body


# --- .xlsb (BIFF12) ---------------------------------------------------------

_B_STRING, _B_NUMBER, _B_BOOL, _B_ERROR = 8, 9, 10, 11  # formulas, by the type of their result
_B_PLAIN = {_B_STRING: 6, _B_NUMBER: 5, _B_BOOL: 4, _B_ERROR: 3}
_B_SHARED = frozenset({426, 427, 428})


def _xlsb_sheet(data: bytes) -> bytes:
    out, at, real = bytearray(), 0, False
    while at < len(data):
        start = at
        kind = data[at]
        at += 1
        if kind & 0x80:
            kind = (kind & 0x7F) | (data[at] & 0x7F) << 7
            at += 1
        size = shift = 0
        while True:
            byte = data[at]
            at += 1
            size |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80 or shift == 28:
                break
        body = data[at : at + size]
        if len(body) != size:
            raise ValueError("record past the end")
        at += size
        if kind in _B_SHARED:
            continue
        if kind in _B_PLAIN:
            keep = 16 if kind == _B_NUMBER else 9
            if kind == _B_STRING:
                keep = 12 + 2 * struct.unpack_from("<I", body, 8)[0]
            if keep > size:
                raise ValueError("cell cut short")
            real = real or kind != _B_NUMBER or body[8:16] != bytes(8)
            out.append(_B_PLAIN[kind])
            length = keep
            while length > 0x7F:
                out.append(length & 0x7F | 0x80)
                length >>= 7
            out.append(length)
            out += body[:keep]
        else:
            out += data[start:at]
    return bytes(out) if real else data
