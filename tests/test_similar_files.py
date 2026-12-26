import pytest

from dedupelens.similarity import files
from dedupelens.similarity.files import find_similar_files

TEXT = "The northern office opened in March and hired twelve engineers this year."


def test_reports_documents_and_rows_with_locations(tmp_path):
    first, second, table = (tmp_path / n for n in ("a.txt", "b.md", "people.csv"))
    first.write_text(TEXT, encoding="utf-8")
    second.write_text(TEXT.replace("twelve", "ten"), encoding="utf-8")
    table.write_text(
        'name,note\nJohn Doe,"likes\ntea"\nPriya Shah,none\nJon Doe,likes tea\n',
        encoding="utf-8",
    )

    result = find_similar_files([first, second, table], document_threshold=0.5)

    assert [(p.kind, p.left, p.right) for p in result.pairs] == [
        ("document", str(first), str(second)),
        ("row", f"{table}#row=2", f"{table}#row=4"),  # The header is row 1.
    ]


def test_excel_style_csv_with_a_byte_order_mark_hides_the_id_column(tmp_path):
    table = tmp_path / "people.csv"
    table.write_text("id,name\n1,John Doe\n999,John Doe\n", encoding="utf-8-sig")

    [pair] = find_similar_files([table]).pairs

    assert pair.score == 1.0


def test_problem_files_are_skipped_with_a_reason(tmp_path):
    binary = tmp_path / "binary.txt"
    binary.write_bytes(b"\xff\xfe\x00\xd8")
    missing = tmp_path / "missing.txt"
    huge = tmp_path / "huge.txt"
    with huge.open("wb") as file:
        file.truncate(files.MAX_FILE_BYTES + 1)

    result = find_similar_files([binary, missing, huge])

    assert result.pairs == []
    assert sorted(error.path.name for error in result.skipped) == [
        "binary.txt",
        "huge.txt",
        "missing.txt",
    ]
    assert all(error.message for error in result.skipped)


def test_other_file_types_are_ignored(tmp_path):
    for name in ("a.zip", "b.zip"):
        (tmp_path / name).write_text(TEXT, encoding="utf-8")

    result = find_similar_files([tmp_path / "a.zip", tmp_path / "b.zip"])

    assert result.pairs == [] and result.skipped == []


def test_rows_are_compared_across_files(tmp_path):
    old, new = tmp_path / "old.csv", tmp_path / "new.csv"
    old.write_text("name,email\nJohn Doe,john@mail.com\n", encoding="utf-8")
    new.write_text("email,name\njohn@mail.com,Jon Doe\n", encoding="utf-8")

    [pair] = find_similar_files([old, new]).pairs

    assert (pair.left, pair.right) == (f"{old}#row=2", f"{new}#row=2")
    assert pair.right_text == "john@mail.com, Jon Doe"


@pytest.mark.parametrize("separator", [",", ";", "\t", "|"])
def test_common_column_separators_are_recognised(tmp_path, separator):
    table = tmp_path / "people.csv"
    rows = [
        ["id", "name", "salary, yearly"],
        ["1", "John Doe", "50,5"],
        ["2", "Priya Shah", "61,2"],
        ["3", "Jon Doe", "50,5"],
    ]
    if separator == ",":
        rows = [[cell.replace(",", "") for cell in row] for row in rows]
    table.write_text("\n".join(map(separator.join, rows)), encoding="utf-8")

    [pair] = find_similar_files([table]).pairs

    assert (pair.left, pair.right) == (f"{table}#row=2", f"{table}#row=4")
    assert pair.right_text == ", ".join(rows[3])


def test_tsv_files_are_supported(tmp_path):
    table = tmp_path / "people.tsv"
    table.write_text("name\tcity\nJohn Doe\tLeeds\nJon Doe\tLeeds\n", encoding="utf-8")

    assert len(find_similar_files([table]).pairs) == 1


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_common_windows_encodings_give_the_same_text(tmp_path, encoding):
    text = "Le caf\u00e9 d\u00e9j\u00e0 vu a \u00e9t\u00e9 cr\u00e9\u00e9 en 1998 \u00e0 Paris."
    (tmp_path / "a.txt").write_bytes(text.encode("utf-8"))
    (tmp_path / "b.txt").write_bytes(text.encode(encoding))

    [pair] = find_similar_files([tmp_path / "a.txt", tmp_path / "b.txt"]).pairs

    assert pair.score == 1.0


def test_binary_data_with_a_text_file_name_is_skipped(tmp_path):
    fake = tmp_path / "program.txt"
    fake.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00")

    [error] = find_similar_files([fake]).skipped

    assert error.path == fake


def test_documents_over_ten_megabytes_are_compared(tmp_path):
    line = "The northern office opened in March and hired twelve engineers.\n"
    (tmp_path / "a.txt").write_text(line * 180_000, encoding="utf-8")
    (tmp_path / "b.txt").write_text(line * 180_000 + "The end.", encoding="utf-8")

    result = find_similar_files([tmp_path / "a.txt", tmp_path / "b.txt"])

    assert result.skipped == []
    assert len(result.pairs) == 1


def test_tables_beyond_the_total_row_limit_are_skipped_with_a_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "MAX_TABLE_ROWS", 5)
    names = ["a.csv", "too_long.csv", "b.csv"]
    for name, rows in zip(names, (2, 4, 2)):
        lines = ["name,email", *["John Doe,john@mail.com"] * rows]
        (tmp_path / name).write_text("\n".join(lines), encoding="utf-8")

    result = find_similar_files([tmp_path / name for name in names])

    assert [error.path.name for error in result.skipped] == ["too_long.csv"]
    assert len(result.pairs) == 6  # Every pair among the other four rows.


def test_a_malformed_table_does_not_stop_the_others(tmp_path):
    good, broken = tmp_path / "good.csv", tmp_path / "broken.csv"
    good.write_text("name,city\nJohn Doe,Leeds\nJon Doe,Leeds\n", encoding="utf-8")
    # A quote that is never closed makes the rest of the file one huge cell.
    broken.write_text('name,city\n"John Doe,Leeds\n' + "x" * 200_000, encoding="utf-8")

    result = find_similar_files([broken, good])

    assert [error.path.name for error in result.skipped] == ["broken.csv"]
    assert len(result.pairs) == 1
