"""Create sample files with known duplicates, plus a manifest of the answers."""

import argparse
import io
import json
import random
import re
import shutil
import sys
import textwrap
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image, ImageDraw, ImageFilter

GENERATOR_NAME = "dedupelens-sample-data"
PHOTO_SIZE = (1200, 900)


class SampleDataError(Exception):
    """The sample folder cannot be created safely."""


def draw_scene(seed: int, shot: int = 0) -> Image.Image:
    """Draw hills, a sky and some objects. Another "shot" moves only the objects."""
    rng = random.Random(seed)

    def color(low: int, high: int) -> tuple[int, ...]:
        return tuple(rng.randint(low, high) for _ in range(3))

    width, height = PHOTO_SIZE
    sky = Image.linear_gradient("L").resize(PHOTO_SIZE)
    if rng.random() < 0.5:
        sky = sky.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    image = Image.composite(
        Image.new("RGB", PHOTO_SIZE, color(90, 255)), Image.new("RGB", PHOTO_SIZE, color(40, 200)), sky
    )
    draw = ImageDraw.Draw(image)
    for layer in range(rng.randint(1, 4)):
        level = height * (0.35 + 0.17 * layer)
        points = [(x, level + rng.uniform(-90, 90)) for x in range(0, width + 200, 200)]
        draw.polygon([(0, height), *points, (width, height)], fill=color(10, 220))
    objects = random.Random(f"{seed}-{shot}")
    for _ in range(rng.randint(3, 9)):
        w, h = rng.randint(40, 220), rng.randint(40, 260)
        fill = color(0, 255)
        x, y = objects.randint(0, width), objects.randint(height // 4, height)
        shape = rng.choice((draw.ellipse, draw.rectangle))
        shape((x - w // 2, y - h // 2, x + w // 2, y + h // 2), fill=fill)
    # Soft edges and grain, as in a real photo.
    image = image.filter(ImageFilter.GaussianBlur(2))
    grain = Image.frombytes("L", PHOTO_SIZE, rng.randbytes(width * height))
    return Image.blend(image, grain.convert("RGB"), 0.05)


def _as_jpeg(image: Image.Image, quality: int) -> bytes:
    data = io.BytesIO()
    image.save(data, "JPEG", quality=quality)
    return data.getvalue()


def make_pdf(text: str) -> bytes:
    """Write a simple PDF by hand, so that no PDF-writing package is needed."""
    lines = [part for line in text.splitlines() for part in textwrap.wrap(line, 85) or [""]]
    pages = [lines[start : start + 50] for start in range(0, len(lines), 50)] or [[]]

    kids = " ".join(f"{4 + 2 * n} 0 R" for n in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for number, page in enumerate(pages):
        rows = (re.sub(r"([\\()])", r"\\\1", line) for line in page)
        drawing = "BT /F1 11 Tf 14 TL 60 780 Td " + " ".join(f"({r}) Tj T*" for r in rows)
        stream = f"{drawing} ET".encode("cp1252", errors="replace")
        objects += [
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources "
            b"<< /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * number),
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        ]

    data = b"%PDF-1.4\n"
    positions = []
    for number, content in enumerate(objects, start=1):
        positions.append(len(data))
        data += b"%d 0 obj\n%s\nendobj\n" % (number, content)
    # A PDF ends with a table that says where each object starts.
    table = b"".join(b"%010d 00000 n \n" % position for position in positions)
    size = len(objects) + 1
    return data + (
        b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<< /Size %d /Root 1 0 R >>\n"
        b"startxref\n%d\n%%%%EOF\n" % (size, table, size, len(data))
    )


def make_docx(text: str) -> bytes:
    """Write the smallest Word file that Word will open."""
    header = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    schemas = "http://schemas.openxmlformats.org"
    paragraphs = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(line)}</w:t></w:r></w:p>'
        for line in text.splitlines()
    )
    word_type = "application/vnd.openxmlformats-officedocument.wordprocessingml"
    parts = {
        "[Content_Types].xml": f'<Types xmlns="{schemas}/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/word/document.xml" '
        f'ContentType="{word_type}.document.main+xml"/></Types>',
        "_rels/.rels": f'<Relationships xmlns="{schemas}/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{schemas}/officeDocument/2006/relationships/'
        'officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": f'<w:document xmlns:w="{schemas}/wordprocessingml/2006/main">'
        f"<w:body>{paragraphs}</w:body></w:document>",
    }
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            # A fixed date, so the file is identical on every run.
            archive.writestr(zipfile.ZipInfo(name, (2024, 1, 1, 0, 0, 0)), header + content)
    return data.getvalue()


def build_files() -> dict[str, bytes]:
    """Return every sample file as {relative path: content}."""
    # A fixed seed makes the "random" bytes identical on every run.
    rng = random.Random(42)
    report = b"Quarterly report. Sales grew in the north and south regions.\n" * 200
    photo = rng.randbytes(600_000)
    customers = b"id,name,city\n1,John Doe,London\n2,Priya Shah,Mumbai\n"

    proposal = (
        "Project proposal: a shared tool library for our neighbourhood. "
        "Members borrow drills, ladders and garden tools instead of buying them. "
        "The community centre has offered a storage room free of charge. "
        "We need volunteers for two evenings a week and a small repair budget. "
        "If the trial goes well, we will add a workshop for repairing bicycles.\n"
    )
    contacts = (
        "id,name,email,city\n"
        "1,John Doe,john.doe@example.com,London\n"
        "2,Priya Shah,priya.shah@example.com,Mumbai\n"
        "3,Jon Doe,john.doe@example.com,London\n"
        "4,Sarah Okafor,s.okafor@example.com,London\n"
        '5,"SHAH, Priya",priya.shah@example.com,\n'
    )

    newsletter = (
        "Spring newsletter\n"
        "The river path reopens on Saturday after a month of repairs. "
        "New benches face the water, and the steps now have a handrail. "
        "Thank you to the forty volunteers who cleared the fallen branches.\n"
        "The bakery on Mill Street is offering free coffee to all walkers. "
        "Our next clean-up starts at nine by the old bridge. Bring gloves.\n"
    )
    hills = draw_scene(1)

    return {
        # Exact duplicates with different names and folders
        "documents/report.txt": report,
        "documents/report_copy.txt": report,
        "archive/final.txt": report,
        "images/photo.bin": photo,
        "archive/photo_backup.bin": photo,
        "data/customers.csv": customers,
        "data/customers (1).csv": customers,
        # Same size as report.txt, but the first byte is different
        "documents/report_edited.txt": b"q" + report[1:],
        # Near-duplicates: an edited document, and rows describing the same person
        "documents/proposal.txt": proposal.encode(),
        "documents/proposal_v2.txt": proposal.replace("two", "three").encode(),
        # A Word file, and a slightly older version exported as PDF
        "documents/newsletter.docx": make_docx(newsletter),
        "documents/newsletter_draft.pdf": make_pdf(newsletter.replace("forty", "thirty")),
        "data/contacts.csv": contacts.encode(),
        # The same picture, made smaller and heavily compressed
        "photos/hills.jpg": _as_jpeg(hills, 90),
        "photos/hills_from_chat.jpg": _as_jpeg(hills.resize((600, 450)), 35),
        "photos/valley.jpg": _as_jpeg(draw_scene(2), 90),
        # Unique files
        "documents/notes.txt": b"Meeting notes: agree the launch date.\n",
        "documents/todo.txt": b"Buy milk. Finish DedupeLens Phase 1.\n",
        "images/diagram.bin": rng.randbytes(250_000),
        "data/orders.csv": b"id,total\n1,19.99\n2,45.50\n",
        "data/r\u00e9sum\u00e9.txt": b"A file with accented letters in its name.\n",
        # Empty files are identical but waste no space
        "archive/empty_1.txt": b"",
        "archive/empty_2.txt": b"",
    }


EXACT_DUPLICATE_GROUPS = [
    ["documents/report.txt", "documents/report_copy.txt", "archive/final.txt"],
    ["images/photo.bin", "archive/photo_backup.bin"],
    ["data/customers.csv", "data/customers (1).csv"],
]

# One path stands for each group of exact copies.
NEAR_DUPLICATES = [
    ["archive/final.txt", "documents/report_edited.txt"],
    ["documents/proposal.txt", "documents/proposal_v2.txt"],
    ["documents/newsletter.docx", "documents/newsletter_draft.pdf"],
    ["photos/hills.jpg", "photos/hills_from_chat.jpg"],
    ["data/contacts.csv#row=2", "data/contacts.csv#row=4"],
    ["data/contacts.csv#row=3", "data/contacts.csv#row=6"],
    # The same people also appear in the customer list, which has fewer columns.
    ["data/contacts.csv#row=2", "data/customers (1).csv#row=2"],
    ["data/contacts.csv#row=4", "data/customers (1).csv#row=2"],
    ["data/contacts.csv#row=3", "data/customers (1).csv#row=3"],
]


def create_sample_data(output: Path, reset: bool = False) -> int:
    """Create the sample folder and return the number of files written."""
    files_folder = output / "files"
    # The manifest sits outside files/ so that it is not scanned.
    manifest_path = output / "manifest.json"

    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        if not _is_our_folder(manifest_path):
            raise SampleDataError(f"{output} has files this script did not create.")
        if not reset:
            raise SampleDataError(f"{output} already exists. Use --reset to recreate it.")
        if files_folder.exists():
            shutil.rmtree(files_folder)

    output.mkdir(parents=True, exist_ok=True)
    manifest = {
        "generator": GENERATOR_NAME,
        "exact_duplicate_groups": EXACT_DUPLICATE_GROUPS,
        "near_duplicates": NEAR_DUPLICATES,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    files = build_files()
    for relative_path, content in files.items():
        path = files_folder / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return len(files)


def _is_our_folder(manifest_path: Path) -> bool:
    """Check for our manifest before deleting anything."""
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("generator") == GENERATOR_NAME


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("sample_data"))
    parser.add_argument(
        "--reset", action="store_true", help="delete and recreate the sample files"
    )
    args = parser.parse_args()
    try:
        count = create_sample_data(args.output, args.reset)
    except SampleDataError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(f"Created {count} files in {args.output / 'files'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
