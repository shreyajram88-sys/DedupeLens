"""Get the plain text out of PDF and Word files."""

import io
import logging
import re
import struct
import zipfile
from bisect import bisect_right
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO
from xml.etree import ElementTree

from . import ocr

MAX_PAGES = 10_000  # Longer PDFs are judged by their first pages.
MAX_TEXT_BYTES = 100 * 1024 * 1024  # Once unpacked.
MIN_CLEAR_WORDS = 0.65  # Share of a scan that must look like words. Print gets 0.94.
OLE_FILE = bytes.fromhex("d0cf11e0")  # Used by .doc files and by locked .docx files.

LOCKED = "Protected by a password"
NO_TEXT = "No text found. It may be a scan"

# Many PDFs break small rules. pypdf copes, so its warnings would only be noise.
logging.getLogger("pypdf").setLevel(logging.CRITICAL)


# --- PDF ---------------------------------------------------------------------


def read_pdf(path: Path, passwords: Sequence[str] = (), read_scans: bool = False) -> str:
    # Loaded here, so that folders without PDFs do not wait for it.
    from pypdf import PasswordType, PdfReader, PdfWriter

    locked = False
    text = ""
    data = b""
    page_count = 0
    with open(path, "rb") as file:
        try:
            reader = PdfReader(file)
            if reader.is_encrypted:
                # An empty password opens PDFs that only restrict printing or copying.
                locked = all(
                    reader.decrypt(password) == PasswordType.NOT_DECRYPTED
                    for password in ("", *passwords)
                )
            if not locked:
                page_count = len(reader.pages)
                pages = reader.pages[:MAX_PAGES]
                text = "\n".join(page.extract_text() for page in pages)
            if not locked and not text.strip() and read_scans:
                # Windows cannot open every kind of lock, so give it an open copy.
                # The copy stays in memory.
                copy = io.BytesIO()
                PdfWriter(clone_from=reader).write(copy)
                data = copy.getvalue()
        except Exception:  # Damaged PDFs fail in many ways, and none may stop us.
            raise ValueError("Not a readable PDF") from None
    if locked:
        raise ValueError(LOCKED)
    if data:
        text = _read_scan(data, page_count)
    if not text.strip():
        raise ValueError(NO_TEXT)
    # Join words that were split at the end of a line: "manage-" + "ment".
    return re.sub(r"(\w)-\n(\w)", r"\1\2", text)


def _read_scan(data: bytes, page_count: int) -> str:
    if not ocr.is_available():
        raise ValueError(f"{NO_TEXT}, and reading scans needs Windows or Tesseract")
    try:
        text = ocr.read_scan(data, page_count)
    except Exception:
        raise ValueError("This scan could not be read") from None
    # Joined-up handwriting often turns into something like "v4u-o-ry bezow be.'ole".
    words = text.split()
    clear = sum(bool(re.fullmatch(r"\W?([^\W\d]+|\d+)(['\u2019-]\w+)?\W{0,2}", w)) for w in words)
    if clear < MIN_CLEAR_WORDS * len(words):
        raise ValueError("The writing in this scan is not clear enough to read")
    return text


# --- Word --------------------------------------------------------------------


def read_word(path: Path, passwords: Sequence[str] = ()) -> str:
    """Read a .docx or .doc file. The contents decide which, not the name."""
    with open(path, "rb") as file:
        try:
            unlocked = _unlock(file, passwords)
            if unlocked is None:
                raise ValueError(LOCKED)
            unlocked.seek(0)
            is_old_format = unlocked.read(4) == OLE_FILE
            return _read_doc(unlocked) if is_old_format else _read_docx(unlocked)
        except ValueError as error:
            if str(error) in (LOCKED, "Too large to compare"):
                raise
            raise ValueError("Not a readable Word file") from None
        except Exception:
            raise ValueError("Not a readable Word file") from None


def _unlock(file: BinaryIO, passwords: Sequence[str]) -> BinaryIO | None:
    """Return the file, decrypted if needed, or None if no password fits."""
    if file.read(4) != OLE_FILE:
        return file
    from msoffcrypto import OfficeFile
    from msoffcrypto.exceptions import InvalidKeyError

    file.seek(0)
    office = OfficeFile(file)
    if not office.is_encrypted():
        return file
    for password in passwords:
        try:
            if office.format == "ooxml":
                office.load_key(password=password, verify_password=True)
            else:  # The old format always checks the password.
                office.load_key(password=password)
        except InvalidKeyError:
            continue
        unlocked = io.BytesIO()
        office.decrypt(unlocked)
        return unlocked
    return None


def _read_docx(file: BinaryIO) -> str:
    """A .docx file is a ZIP archive with the text in one XML file."""
    with zipfile.ZipFile(file) as archive, archive.open("word/document.xml") as document:
        # A small archive can unpack into something huge, so stop early.
        data = document.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        raise ValueError("Too large to compare")
    root = ElementTree.fromstring(data)

    def name(element: ElementTree.Element) -> str:
        return element.tag.rpartition("}")[2]  # Without the long XML namespace.

    # Word saves text boxes twice. The "Fallback" copy is for older programs.
    for parent in list(root.iter()):
        for child in list(parent):
            if name(child) == "Fallback":
                parent.remove(child)

    parts = []
    for element in root.iter():
        if name(element) == "t":
            parts.append(element.text or "")
        elif name(element) in ("p", "br", "tab"):
            parts.append("\n")
    return "".join(parts)


def number(data: bytes, position: int, kind: str = "I") -> int:
    """Read one little-endian number. "I" is 4 bytes and "H" is 2 bytes."""
    return struct.unpack_from(f"<{kind}", data, position)[0]


def _read_doc(file: BinaryIO) -> str:
    """Read the format used up to Word 2003, as described in Microsoft's [MS-DOC].

    The text is stored in pieces, in any order. A table says where each piece starts.
    """
    import olefile

    with olefile.OleFileIO(file) as storage:
        main = storage.openstream("WordDocument").read()
        # One flag says which of two table streams is in use.
        table_name = "1Table" if number(main, 0x0A, "H") & 0x0200 else "0Table"
        table = storage.openstream(table_name).read()

    length = number(main, 0x4C)  # Of the body, without footnotes and footers.
    start, size = number(main, 0x1A2), number(main, 0x1A6)
    layout = table[start : start + size]
    position = 0
    while layout[position] == 1:  # Skip formatting, which comes first.
        position += 3 + number(layout, position + 1, "H")
    pieces = layout[position + 5 :]
    count = (number(layout, position + 1) - 4) // 12

    deleted = _deleted_ranges(main, table)
    parts: list[str] = []
    total = 0
    for piece in range(count):
        if total >= length:
            break
        characters = number(pieces, 4 * piece + 4) - number(pieces, 4 * piece)
        characters = min(characters, length - total)
        place = number(pieces, 4 * (count + 1) + 8 * piece + 2)
        if characters < 0 or total + characters > MAX_TEXT_BYTES:
            raise ValueError("Damaged table of pieces")
        total += characters
        if place & 0x40000000:  # One byte per character.
            place = (place & 0x3FFFFFFF) // 2
            kept = _without(main, place, place + characters, deleted)
            parts.append(kept.decode("cp1252", "replace"))
        else:
            kept = _without(main, place, place + 2 * characters, deleted)
            parts.append(kept.decode("utf-16le", "replace"))
    text = "".join(parts)

    # A link is stored as: \x13 its address \x14 the words shown \x15. Links can sit
    # inside each other, so work outwards, but not forever.
    for _ in range(20):
        text, changes = re.subn(
            r"\x13(?:[^\x13-\x15]*\x14)?([^\x13-\x15]*)\x15", r"\1", text
        )
        if not changes:
            break
    return re.sub(r"[\x00-\x1f]", "\n", text)  # Ends of paragraphs, cells and pages.


def _deleted_ranges(main: bytes, table: bytes) -> list[tuple[int, int]]:
    """Find text that was deleted with Track Changes. It stays in the file, marked.

    Formatting is kept in 512-byte pages. Each lists runs of text and their settings.
    """
    start, size = number(main, 0xFA), number(main, 0xFE)
    index = table[start : start + size]
    count = (len(index) - 4) // 8
    # A set, because a damaged file could list the same page millions of times.
    pages = {number(index, 4 * (count + 1) + 4 * n) & 0x3FFFFF for n in range(count)}

    ranges = []
    for page_number in pages:
        page = main[512 * page_number : 512 * page_number + 512]
        if len(page) < 512:
            continue
        runs = min(page[511], 101)  # The most that fit in a page.
        for run in range(runs):
            place = 2 * page[4 * (runs + 1) + run]
            if place and _is_marked_deleted(page[place + 1 : place + 1 + page[place]]):
                ranges.append((number(page, 4 * run), number(page, 4 * run + 4)))
    return sorted(ranges)


def _is_marked_deleted(settings: bytes) -> bool:
    """Look for the "deleted" setting. Each one is a 2-byte code, then its value."""
    position = 0
    while position + 2 < len(settings):
        code = number(settings, position, "H")
        if code == 0x0800:
            # 1 means on. 0x81 means the opposite of the style, which is never deleted.
            return settings[position + 2] in (1, 0x81)
        # The top three bits give the length of the value. For 6, it is stored first.
        length = (1, 1, 2, 4, 2, 2, settings[position + 2] + 1, 3)[code >> 13]
        position += 2 + length
    return False


def _without(
    data: bytes, start: int, end: int, removed: list[tuple[int, int]]
) -> bytes:
    """Return data[start:end], less the parts inside the sorted removed ranges."""
    kept = []
    first = max(bisect_right(removed, (start, 0)) - 1, 0)
    for cut_start, cut_end in removed[first:]:
        if cut_start >= end:
            break
        if cut_end > start:
            kept.append(data[start : max(cut_start, start)])
            start = cut_end
    kept.append(data[start:end])
    return b"".join(kept)
