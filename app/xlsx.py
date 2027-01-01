"""Read the first sheet of an uploaded .xlsx with fixed limits on memory and time.

An .xlsx is a ZIP of XML, so a tiny upload can unpack to gigabytes. This reader checks the
declared sizes first, never builds an XML tree, and stops at the row, column and cell limits.
A refused file raises ``ValueError`` with a message the person can act on.
"""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from xml.parsers import expat

MAX_XLSX_BYTES = 5 * 1024 * 1024
MAX_ZIP_ENTRIES = 200
MAX_UNCOMPRESSED_XML = 20 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLUMNS = 100
#: Cells looked at, blank ones included (a formatted but empty sheet has many).
MAX_CELLS = 1_000_000
MAX_SHARED_STRINGS = 500_000
#: Longest text one cell may hold, and how deep the XML may nest (a real sheet needs about 8 levels).
MAX_CELL_TEXT = 4000
MAX_DEPTH = 40

_CELL_REF_RE = re.compile(r"^([A-Z]{1,3})(\d{1,7})$")


def column_index(letters: str) -> int:
    """``A`` → 1, ``Z`` → 26, ``AA`` → 27."""
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _cell_text(parts: list[str]) -> str:
    text = "".join(parts).strip()
    if len(text) > MAX_CELL_TEXT:
        raise ValueError(f"One cell has more than {MAX_CELL_TEXT:,} characters. Shorten it, then retry.")
    return text


def _parse(raw: bytes, start, end, text) -> None:
    parser = expat.ParserCreate()
    depth = 0

    def _open(name, attrs):
        nonlocal depth
        depth += 1
        if depth > MAX_DEPTH:
            raise ValueError("This Excel file is damaged. Save it again as .xlsx and retry.")
        start(name.rpartition(":")[2], attrs)

    def _close(name):
        nonlocal depth
        depth -= 1
        end(name.rpartition(":")[2])

    def _refuse(*_args):
        raise ValueError("Unsafe XML declarations are not allowed in Excel upload.")

    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    # "x:row" and "row" are the same element with another namespace prefix
    parser.StartElementHandler = _open
    parser.EndElementHandler = _close
    parser.CharacterDataHandler = text
    parser.buffer_text = True
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as exc:
        raise ValueError("This Excel file is damaged. Save it again as .xlsx and retry.") from exc


def _shared_strings(raw: bytes) -> list[str]:
    out: list[str] = []
    parts: list[str] = []
    in_text = False

    def start(name, _attrs):
        nonlocal in_text
        if name == "si":
            parts.clear()
        elif name == "t":
            in_text = True

    def end(name):
        nonlocal in_text
        if name == "t":
            in_text = False
        elif name == "si":
            if len(out) >= MAX_SHARED_STRINGS:
                raise ValueError("This Excel file has too much text to import.")
            out.append(_cell_text(parts))

    def text(data):
        if in_text:
            parts.append(data)

    _parse(raw, start, end, text)
    return out


def _sheet_rows(raw: bytes, shared: list[str]) -> dict[int, dict[int, str]]:
    rows: dict[int, dict[int, str]] = {}
    value: list[str] = []
    inline: list[str] = []
    row_no = cells = col = target_row = 0
    kind = where = ""

    def start(name, attrs):
        nonlocal row_no, cells, col, target_row, kind, where
        if name == "row":
            number = attrs.get("r", "")
            row_no = int(number) if number.isdigit() and len(number) <= 7 else row_no + 1
            col = 0
        elif name == "c":
            cells += 1
            if cells > MAX_CELLS:
                raise ValueError("This sheet has too many cells. Delete the unused rows and columns, then retry.")
            ref = _CELL_REF_RE.match(attrs.get("r", ""))
            col = column_index(ref.group(1)) if ref else col + 1
            target_row = int(ref.group(2)) if ref else row_no
            kind = attrs.get("t", "")
            value.clear()
            inline.clear()
        elif name in ("v", "t"):
            where = name

    def text(data):
        if where == "v":
            value.append(data)
        elif where == "t":
            inline.append(data)

    def end(name):
        nonlocal where
        if name in ("v", "t"):
            where = ""
        elif name == "c":
            found = _cell_text(value)
            if kind == "s":
                index = int(found) if found.isdigit() and len(found) <= 7 else -1
                found = shared[index] if 0 <= index < len(shared) else ""
            elif kind == "b":
                found = "yes" if found == "1" else "no"
            elif kind == "inlineStr" or not found:
                found = _cell_text(inline)
            if not found or target_row <= 0:
                return
            if col > MAX_COLUMNS:
                raise ValueError(f"This sheet uses more than {MAX_COLUMNS} columns. Delete the extra ones, then retry.")
            if target_row not in rows and len(rows) >= MAX_ROWS:
                raise ValueError(f"This sheet has more than {MAX_ROWS:,} rows. Split it into smaller files.")
            rows.setdefault(target_row, {})[col] = found

    _parse(raw, start, end, text)
    return rows


def read_sheet(raw_bytes: bytes) -> dict[int, dict[int, str]]:
    """``{row number: {column number: text}}`` of the first sheet; blank cells are left out."""
    if not raw_bytes:
        raise ValueError("Uploaded Excel file is empty.")
    if len(raw_bytes) > MAX_XLSX_BYTES:
        raise ValueError("Excel file exceeds 5 MB limit.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid .xlsx file. Please upload the downloaded Excel (.xlsx) template.") from exc
    with archive as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("Excel archive contains too many entries.")
        # reading an entry never returns more than its declared size, so this bounds the real size too
        if sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_XML:
            raise ValueError("Excel archive uncompressed size exceeds safety limit.")
        names = {info.filename for info in infos}
        sheet = "xl/worksheets/sheet1.xml"
        if sheet not in names:
            sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
            if not sheets:
                raise ValueError("No worksheet found inside uploaded Excel file.")
            sheet = sheets[0]
        try:
            shared = _shared_strings(zf.read("xl/sharedStrings.xml")) if "xl/sharedStrings.xml" in names else []
            return _sheet_rows(zf.read(sheet), shared)
        except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError, OSError) as exc:
            raise ValueError("This Excel file is damaged or password-protected. Save it again as .xlsx and retry.") from exc
