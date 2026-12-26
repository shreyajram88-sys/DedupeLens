"""Read the text in scanned PDFs.

On Windows this uses the text recognition that is built in. Elsewhere, it uses the
free programs Tesseract and Poppler if they are installed, as they are in the Docker
image. Either way, everything happens on this computer.
"""

import os
import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

MAX_SCANNED_PAGES = 1000  # Several minutes. Longer scans are judged by these pages.
WINDOWS_WORKERS = 2  # Twice as fast as one. More than two made no difference.
TESSERACT_WORKERS = min(4, os.cpu_count() or 1)  # Each one uses a whole core.
SCALE = 1.5  # 144 dots per inch. Sharper pictures were slower and no more accurate.
MAX_SIDE = 4000  # In pixels, for scans of posters and plans.
TESSERACT_SIDE = 2400  # In pixels. Tesseract works best with about 200 dots per inch.
SECONDS_PER_PAGE = 60  # Give up on a page that takes longer.

# Takes a PDF and some page numbers, counted from 0. Returns the text of each page.
Reader = Callable[[bytes, list[int]], list[str]]


@lru_cache
def _find_reader() -> Reader | None:
    try:
        if _windows_engine() is not None:
            return _read_with_windows
    except (ImportError, OSError):  # Not Windows, or the packages are blocked.
        pass
    if shutil.which("tesseract") and shutil.which("pdftoppm"):
        return _read_with_tesseract
    return None


def is_available() -> bool:
    return _find_reader() is not None


def read_scan(data: bytes, page_count: int) -> str:
    """Draw each page of a PDF as a picture, then recognise the words in it."""
    read = _find_reader()
    assert read is not None, "Check is_available() first"
    pages = list(range(min(page_count, MAX_SCANNED_PAGES)))
    texts = [""] * len(pages)
    workers = WINDOWS_WORKERS if read is _read_with_windows else TESSERACT_WORKERS
    with ThreadPoolExecutor(workers) as pool:
        # With two workers, each takes every second page. Slots keep them in order.
        shares = [pages[start::workers] for start in range(workers)]
        for start, share in enumerate(pool.map(lambda numbers: read(data, numbers), shares)):
            texts[start::workers] = share
    return "\n".join(texts)


# --- Windows -----------------------------------------------------------------


def _windows_engine():
    from winrt.windows.media.ocr import OcrEngine

    return OcrEngine.try_create_from_user_profile_languages()


def _read_with_windows(data: bytes, numbers: list[int]) -> list[str]:
    import winrt.windows.foundation
    import winrt.windows.foundation.collections  # noqa: F401  (used by the others)
    from winrt.windows.data.pdf import PdfDocument, PdfPageRenderOptions
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    if not numbers:
        return []
    engine = _windows_engine()
    texts = []
    with InMemoryRandomAccessStream() as stream:
        writer = DataWriter(stream)
        writer.write_bytes(data)
        writer.store_async().get()
        writer.detach_stream()
        stream.seek(0)
        document = PdfDocument.load_from_stream_async(stream).get()

        for number in numbers:
            with document.get_page(number) as page, InMemoryRandomAccessStream() as picture:
                longest = max(page.size.width, page.size.height, 1)
                scale = min(SCALE, MAX_SIDE / longest)
                options = PdfPageRenderOptions()
                options.destination_width = max(int(page.size.width * scale), 1)
                options.destination_height = max(int(page.size.height * scale), 1)
                page.render_to_stream_async(picture, options).get()
                decoder = BitmapDecoder.create_async(picture).get()
                with decoder.get_software_bitmap_async().get() as bitmap:
                    texts.append(engine.recognize_async(bitmap).get().text)
    return texts


# --- Linux and macOS ---------------------------------------------------------


def _read_with_tesseract(data: bytes, numbers: list[int]) -> list[str]:
    def run(command: list[str], given: bytes) -> bytes:
        return subprocess.run(
            command, input=given, capture_output=True, check=True, timeout=SECONDS_PER_PAGE
        ).stdout

    texts = []
    for number in numbers:
        page = str(number + 1)
        # "-" and "stdin" mean that no temporary files are needed.
        draw = ["pdftoppm", "-f", page, "-l", page, "-scale-to", str(TESSERACT_SIDE)]
        picture = run([*draw, "-gray", "-"], data)
        texts.append(run(["tesseract", "stdin", "stdout"], picture).decode("utf-8", "replace"))
    return texts
