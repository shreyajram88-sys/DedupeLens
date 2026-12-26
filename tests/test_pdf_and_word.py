import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter

from dedupelens.cli import main
from dedupelens.samples import make_docx, make_pdf
from dedupelens.service import Service
from dedupelens.similarity import extract, meaning, ocr
from dedupelens.similarity.extract import read_word, read_pdf
from dedupelens.similarity.files import find_similar_files

TEXT = (
    "The northern office opened in March and hired twelve engineers this year. "
    "Rent is lower than in the old building, and the train station is close. "
    "We plan to add a training room and a small library before the winter."
)


def save(path, data):
    path.write_bytes(data)
    return path


def word_file(body):
    """Build a Word file around some XML, laid out the way Word writes it."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
            ' xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            f"<w:body>{body}</w:body></w:document>",
        )
    return data.getvalue()


# --- Matching ----------------------------------------------------------------


def test_versions_match_across_text_pdf_and_word(tmp_path):
    paths = [
        save(tmp_path / "a.txt", TEXT.encode()),
        save(tmp_path / "b.PDF", make_pdf(TEXT.replace("twelve", "ten"))),
        save(tmp_path / "c.docx", make_docx(TEXT.replace("March", "April"))),
        save(tmp_path / "d.pdf", make_pdf("Water the tomato plants in the morning.")),
    ]

    result = find_similar_files(paths)

    matched = {(p.left[-5:], p.right[-5:]) for p in result.pairs}
    assert matched == {("a.txt", "b.PDF"), ("a.txt", ".docx"), ("b.PDF", ".docx")}
    assert result.skipped == []


def test_related_documents_reuse_the_text_already_read(tmp_path, monkeypatch):
    reads = []
    monkeypatch.setattr(extract, "read_pdf", lambda path, *_: reads.append(path) or "words")
    paths = [save(tmp_path / f"{n}.pdf", b"") for n in "ab"]
    seen = []

    def embed(texts):
        seen.extend(texts)
        return meaning.np.eye(len(texts))

    find_similar_files(paths, embed=embed)

    assert seen == ["words", "words"]
    assert reads == paths


# --- PDF ---------------------------------------------------------------------


def test_reads_every_page_of_a_pdf(tmp_path):
    text = "\n".join(f"Line number {n}" for n in range(200))
    path = save(tmp_path / "a.pdf", make_pdf(text))

    assert len(PdfReader(path).pages) > 1
    assert read_pdf(path).split() == text.split()


def test_words_split_at_the_end_of_a_line_are_joined(tmp_path):
    path = save(tmp_path / "a.pdf", make_pdf("good manage-\nment of time"))

    assert "management" in read_pdf(path)


def test_only_the_first_pages_of_a_huge_pdf_are_read(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "MAX_PAGES", 1)
    text = "\n".join(f"Line number {n}" for n in range(200))

    read = read_pdf(save(tmp_path / "a.pdf", make_pdf(text)))

    assert "number 0" in read and "number 199" not in read


def test_problem_pdfs_say_what_is_wrong(tmp_path):
    Image.new("RGB", (200, 200), "white").save(tmp_path / "scan.pdf")
    locked = PdfWriter(clone_from=io.BytesIO(make_pdf(TEXT)))
    locked.encrypt("secret", algorithm="RC4-128")
    locked.write(tmp_path / "locked.pdf")
    save(tmp_path / "broken.pdf", b"not a pdf")
    save(tmp_path / "half.pdf", make_pdf(TEXT)[:150])

    result = find_similar_files(sorted(tmp_path.iterdir()))

    problems = {error.path.name: error.message for error in result.skipped}
    assert problems == {
        "scan.pdf": extract.NO_TEXT,
        "locked.pdf": extract.LOCKED,
        "broken.pdf": "Not a readable PDF",
        "half.pdf": "Not a readable PDF",
    }


def test_pdf_that_only_limits_printing_can_be_read(tmp_path):
    # These open without a password in any PDF viewer.
    limited = PdfWriter(clone_from=io.BytesIO(make_pdf(TEXT)))
    limited.encrypt("", "owner", algorithm="RC4-128")
    limited.write(tmp_path / "a.pdf")

    assert "northern office" in read_pdf(tmp_path / "a.pdf")


# --- Word --------------------------------------------------------------------


def test_word_text_is_joined_the_way_it_is_displayed(tmp_path):
    body = (
        # Word often splits one word into several pieces.
        "<w:p><w:r><w:t>Quar</w:t></w:r><w:r><w:t>terly</w:t></w:r>"
        "<w:r><w:tab/><w:t>report</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Second</w:t><w:br/><w:t>line</w:t></w:r></w:p>"
    )
    path = save(tmp_path / "a.docx", word_file(body))

    assert read_word(path).split() == ["Quarterly", "report", "Second", "line"]


def test_deleted_text_and_repeated_text_boxes_are_left_out(tmp_path):
    body = (
        "<w:p><w:del><w:r><w:delText>old</w:delText></w:r></w:del>"
        "<w:ins><w:r><w:t>new</w:t></w:r></w:ins></w:p>"
        # Word saves a text box twice, once for older programs.
        "<mc:AlternateContent>"
        "<mc:Choice><w:p><w:r><w:t>box</w:t></w:r></w:p></mc:Choice>"
        "<mc:Fallback><w:p><w:r><w:t>box</w:t></w:r></w:p></mc:Fallback>"
        "</mc:AlternateContent>"
    )
    path = save(tmp_path / "a.docx", word_file(body))

    assert read_word(path).split() == ["new", "box"]


def test_problem_word_files_say_what_is_wrong(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "MAX_TEXT_BYTES", 5_000)
    save(tmp_path / "broken.docx", b"not a word file")
    save(tmp_path / "locked.docx", bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 100)
    # A tiny file that unpacks into something huge.
    save(tmp_path / "bomb.docx", word_file(" " * 100_000))
    save(tmp_path / "bad_xml.docx", word_file("<w:p>"))

    result = find_similar_files(sorted(tmp_path.iterdir()))

    problems = {error.path.name: error.message for error in result.skipped}
    assert problems == {
        "broken.docx": "Not a readable Word file",
        "locked.docx": "Not a readable Word file",
        "bomb.docx": "Too large to compare",
        "bad_xml.docx": "Not a readable Word file",
    }


# --- Files saved by Microsoft Word itself ------------------------------------

DATA = Path(__file__).parent / "data"


@pytest.mark.parametrize("name", ["word.docx", "word.doc"])
def test_reads_files_saved_by_word(name):
    text = " ".join(read_word(DATA / name).split())

    assert text.startswith("Harbour project update The harbour wall was repaired in July")
    assert "caf\u00e9 beside it reopened. Visitors rose by a quarter." in text
    assert "Quotes \u201clike these\u201d and Greek \u03b1\u03b2\u03b3 must survive." in text
    assert "Boats Forty Moorings Sixty See the tide tables for details." in text
    assert "June" not in text  # Deleted with Track Changes.
    assert "HYPERLINK" not in text and "example.com" not in text


def test_old_word_text_is_left_out_only_where_it_was_deleted():
    main = "one TWO three four".encode("utf-16le")
    deleted = [(8, 14), (28, 36)]  # In bytes: "TWO" and "four"

    kept = extract._without(main, 0, len(main), deleted)
    middle = extract._without(main, 10, 24, deleted)  # Starts inside "TWO".

    assert kept.decode("utf-16le") == "one  three "
    assert middle.decode("utf-16le") == " thre"


def test_old_and_new_word_formats_match(tmp_path):
    [pair] = find_similar_files([DATA / "word.doc", DATA / "word.docx"]).pairs

    assert pair.score > 0.9


def test_damaged_old_word_files_are_reported(tmp_path):
    data = (DATA / "word.doc").read_bytes()
    for number in range(40):  # Damage a different part each time.
        start = 512 + number * 800
        broken = data[:start] + b"\xff" * 60 + data[start + 60 :]
        save(tmp_path / f"{number}.doc", broken)
    save(tmp_path / "short.doc", data[:3000])

    result = find_similar_files(sorted(tmp_path.iterdir()), document_threshold=1.0)

    assert "short.doc" in {error.path.name for error in result.skipped}
    assert {error.message for error in result.skipped} <= {
        "Not a readable Word file",
        extract.LOCKED,
    }


# --- Passwords ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["locked.docx", "locked.doc"])
def test_locked_word_files_open_with_the_right_password(name):
    with pytest.raises(ValueError, match=extract.LOCKED):
        read_word(DATA / name)
    with pytest.raises(ValueError, match=extract.LOCKED):
        read_word(DATA / name, ["wrong"])

    assert "harbour wall" in read_word(DATA / name, ["wrong", "tide"])


@pytest.mark.parametrize("algorithm", ["RC4-128", "AES-128", "AES-256"])
def test_locked_pdfs_open_with_the_right_password(tmp_path, algorithm):
    locked = PdfWriter(clone_from=io.BytesIO(make_pdf(TEXT)))
    locked.encrypt("tide", algorithm=algorithm)
    locked.write(tmp_path / "a.pdf")

    with pytest.raises(ValueError, match=extract.LOCKED):
        read_pdf(tmp_path / "a.pdf", ["wrong"])

    assert "northern office" in read_pdf(tmp_path / "a.pdf", ["wrong", "tide"])


def test_passwords_are_never_saved(tmp_path, data_dir):
    folder = tmp_path / "files"
    folder.mkdir()
    for name in ("locked.docx", "locked.doc"):
        save(folder / name, (DATA / name).read_bytes())
    with Service(data_dir) as service:
        scan_id, _ = service.scan(folder)
        result = service.find_similar(scan_id, passwords=["tide"])
        assert len(result.pairs) == 1

    for path in data_dir.rglob("*"):
        assert path.is_dir() or b"tide" not in path.read_bytes()


def test_command_line_asks_for_the_password(tmp_path, monkeypatch, capsys):
    for name in ("locked.docx", "locked.doc"):
        save(tmp_path / name, (DATA / name).read_bytes())
    main(["scan", str(tmp_path)])
    capsys.readouterr()

    assert main(["similar", "1"]) == 1
    assert "--password" in capsys.readouterr().err

    # Typed answers are hidden, and an empty one ends the list.
    answers = iter(["wrong", "tide", ""])
    monkeypatch.setattr("dedupelens.cli.getpass", lambda prompt: next(answers))
    assert main(["similar", "1", "--password"]) == 0
    assert "1 near-duplicate" in capsys.readouterr().out


# --- Scans -------------------------------------------------------------------


def make_scan(path, lines, **options):
    page = Image.new("L", (1240, 1754), 245)
    for number, line in enumerate(lines):
        ImageDraw.Draw(page).text((110, 150 + 50 * number), line, fill=30, font_size=30)
    page.save(path, resolution=150, **options)
    return path


LINES = TEXT.replace(". ", ".|").replace(", ", ",|").split("|")
needs_ocr = pytest.mark.skipif(not ocr.is_available(), reason="no text recognition")


@needs_ocr
def test_scans_are_read_only_when_asked(tmp_path):
    scan = make_scan(tmp_path / "scan.pdf", LINES)
    text = save(tmp_path / "text.docx", make_docx(TEXT))

    ignored = find_similar_files([scan, text])
    read = find_similar_files([scan, text], read_scans=True)

    assert [e.message for e in ignored.skipped] == [extract.NO_TEXT]
    assert len(read.pairs) == 1 and read.skipped == []


@needs_ocr
def test_locked_scans_can_be_read(tmp_path):
    locked = PdfWriter(clone_from=make_scan(tmp_path / "scan.pdf", LINES))
    locked.encrypt("tide", algorithm="AES-256")
    locked.write(tmp_path / "locked.pdf")

    assert "engineers" in read_pdf(tmp_path / "locked.pdf", ["tide"], read_scans=True)


@needs_ocr
def test_blank_scans_are_reported(tmp_path):
    blank = make_scan(tmp_path / "blank.pdf", [])

    with pytest.raises(ValueError, match=extract.NO_TEXT):
        read_pdf(blank, read_scans=True)


@needs_ocr
def test_scan_pages_stay_in_order_and_stop_at_the_limit(tmp_path, monkeypatch):
    words = "apple bridge candle dragon engine forest garden".split()
    pages = [Image.open(io.BytesIO(page_picture([w.upper()] * 3))) for w in words]
    path = tmp_path / "scan.pdf"
    pages[0].save(path, save_all=True, append_images=pages[1:], resolution=150)
    monkeypatch.setattr(ocr, "MAX_SCANNED_PAGES", 5)

    text = read_pdf(path, read_scans=True).lower().split()

    assert text == [word for word in words[:5] for _ in range(3)]


def page_picture(lines):
    page = Image.new("L", (1240, 1754), 245)
    for number, line in enumerate(lines):
        ImageDraw.Draw(page).text((110, 150 + 90 * number), line, fill=30, font_size=44)
    data = io.BytesIO()
    page.save(data, "PNG")
    return data.getvalue()


def test_unclear_writing_is_reported_instead_of_compared(tmp_path, monkeypatch):
    # What Windows really returned for joined-up handwriting.
    unclear = "v4u-o-ry repaired/ bezow bg row re.o-pezw.ed/ reo-p.eeu,eu by v-uu-o-ry be.'ole"
    monkeypatch.setattr(ocr, "is_available", lambda: True)
    monkeypatch.setattr(ocr, "read_scan", lambda *_: unclear)
    scan = make_scan(tmp_path / "scan.pdf", LINES)

    with pytest.raises(ValueError, match="not clear enough"):
        read_pdf(scan, read_scans=True)


def test_scans_explain_when_reading_is_not_possible(tmp_path, monkeypatch):
    monkeypatch.setattr(ocr, "is_available", lambda: False)
    scan = make_scan(tmp_path / "scan.pdf", LINES)

    with pytest.raises(ValueError, match="needs Windows or Tesseract"):
        read_pdf(scan, read_scans=True)


# --- In the app --------------------------------------------------------------


def test_command_line_compares_pdf_and_word(tmp_path, capsys):
    save(tmp_path / "report.pdf", make_pdf(TEXT))
    save(tmp_path / "report.docx", make_docx(TEXT.replace("twelve", "ten")))
    main(["scan", str(tmp_path)])
    capsys.readouterr()

    assert main(["similar", "1"]) == 0
    assert "1 near-duplicate" in capsys.readouterr().out
