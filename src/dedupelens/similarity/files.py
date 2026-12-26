"""Look for near-duplicates among documents, table rows and photos."""

import csv
import io
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

from ..scanner import ScanError
from . import SimilarPair, documents, extract, meaning, photos, records

DOCUMENT_TYPES = {".txt", ".md", ".pdf", ".docx", ".doc"}
TABLE_TYPES = {".csv", ".tsv"}
SEPARATORS = ",;\t|"
# Unlike hashing, comparing needs a whole file in memory, so there is a limit.
MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_TABLE_ROWS = 200_000  # In total, because all tables are compared together.


@dataclass
class SimilarityResult:
    pairs: list[SimilarPair] = field(default_factory=list)
    skipped: list[ScanError] = field(default_factory=list)


def find_similar_files(
    paths: list[Path],
    document_threshold: float = documents.DEFAULT_THRESHOLD,
    row_threshold: float = records.DEFAULT_THRESHOLD,
    embed: meaning.Embed | None = None,
    passwords: Sequence[str] = (),
    read_scans: bool = False,
) -> SimilarityResult:
    """Compare documents, table rows and photos, each with their own kind.

    With "embed", documents on the same topic are listed too, as "related".
    The passwords are tried on locked files, and are not kept.
    """
    result = SimilarityResult()

    document_paths: list[Path] = []
    beginnings: list[str] = []  # Kept for "embed", so files are read only once.

    def read_documents() -> Iterator[str]:
        texts = _read_files(
            paths, DOCUMENT_TYPES, document_paths, result.skipped, passwords, read_scans
        )
        for text in texts:
            if embed:
                beginnings.append(text[: meaning.MAX_CHARACTERS])
            yield text

    texts = read_documents()
    for a, b, score in documents.find_similar_documents(texts, document_threshold):
        left, right = str(document_paths[a]), str(document_paths[b])
        result.pairs.append(SimilarPair("document", left, right, score, "tfidf-cosine"))

    table_paths: list[Path] = []
    texts = _read_files(paths, TABLE_TYPES, table_paths, result.skipped)
    tables: list[records.Table] = []
    rows_left = MAX_TABLE_ROWS
    for text in texts:
        try:
            table = parse_table(text, max_rows=rows_left + 1)
        except csv.Error as error:
            reason = f"Not a readable table ({error})"
            result.skipped.append(ScanError(table_paths.pop(), reason))
            continue
        if len(table.rows) > rows_left:
            reason = f"Too many rows to compare (over {MAX_TABLE_ROWS:,} in total)"
            result.skipped.append(ScanError(table_paths.pop(), reason))
            continue
        rows_left -= len(table.rows)
        tables.append(table)
    for left, right, score in records.find_similar_in_tables(tables, row_threshold):
        result.pairs.append(
            SimilarPair(
                "row",
                _row_location(table_paths, left),
                _row_location(table_paths, right),
                score,
                "rapidfuzz-weighted",
                ", ".join(tables[left[0]].rows[left[1]]),
                ", ".join(tables[right[0]].rows[right[1]]),
            )
        )

    photo_paths: list[Path] = []
    prints = photos.fingerprint_all(paths, photo_paths, result.skipped)
    for a, b, score in photos.find_similar_photos(prints):
        left, right = str(photo_paths[a]), str(photo_paths[b])
        result.pairs.append(SimilarPair("photo", left, right, score, "difference-hash"))

    if embed:
        known = {(pair.left, pair.right) for pair in result.pairs}
        for a, b, score in meaning.find_similar_by_meaning(beginnings, embed):
            left, right = str(document_paths[a]), str(document_paths[b])
            if (left, right) not in known:
                pair = SimilarPair("related", left, right, score, meaning.MODEL_NAME)
                result.pairs.append(pair)
    return result


def _read_files(
    paths: list[Path],
    types: set[str],
    used: list[Path],
    skipped: list[ScanError],
    passwords: Sequence[str] = (),
    read_scans: bool = False,
) -> Iterator[str]:
    """Yield one file's text at a time, noting which files were used or skipped."""
    for path in paths:
        if path.suffix.lower() not in types:
            continue
        try:
            text = _read_file(path, passwords, read_scans)
        except OSError as error:
            skipped.append(ScanError(path, error.strerror or str(error)))
        except ValueError as error:
            skipped.append(ScanError(path, str(error)))
        else:
            used.append(path)
            yield text


def _read_file(path: Path, passwords: Sequence[str], read_scans: bool) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        limit = MAX_FILE_BYTES // (1024 * 1024)
        raise ValueError(f"Too large to compare (over {limit} MB)")
    match path.suffix.lower():
        case ".pdf":
            return extract.read_pdf(path, passwords, read_scans)
        case ".docx" | ".doc":
            return extract.read_word(path, passwords)
        case _:
            return read_text(path)


def read_text(path: Path) -> str:
    """Read text saved in the encodings that are common on Windows."""
    data = path.read_bytes()

    # Notepad and Excel mark UTF-16 files with these first two bytes.
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise ValueError("Not readable as text") from None
    if b"\x00" in data:  # Normal text never contains zero bytes.
        raise ValueError("Not readable as text")
    try:
        # "-sig" removes the invisible marker Excel adds to the start of a file.
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Older Windows programs. This is a guess: the file doesn't say.
        return data.decode("cp1252", errors="replace")


def parse_table(text: str, max_rows: int) -> records.Table:
    """Split a table into a header and rows, working out the column separator."""
    header, *rows = _parse(text, _find_separator(text), limit=max_rows + 1) or [[]]
    return records.Table(header, rows)


def _parse(text: str, separator: str, limit: int) -> list[list[str]]:
    # csv handles quoted separators and line breaks, which split() would not.
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
    return list(islice(reader, limit))


def _find_separator(text: str) -> str:
    """Pick the separator that gives the first rows the same number of columns."""

    def how_regular(separator: str) -> tuple[float, int]:
        rows = _parse(text[:100_000], separator, limit=20)
        width = len(rows[0]) if rows else 0
        if width < 2:
            return (0, 0)
        return (sum(len(row) == width for row in rows) / len(rows), width)

    return max(SEPARATORS, key=how_regular)


def _row_location(paths: list[Path], row_id: records.RowId) -> str:
    table, row = row_id
    # Counted as in a spreadsheet, where the header is row 1.
    return f"{paths[table]}#row={row + 2}"
