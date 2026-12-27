"""Find photos that look the same, even if they were resized or compressed.

SHA-256 changes completely when one byte changes. A "difference hash" does the
opposite: it describes what the photo looks like, so small changes barely affect it.
"""

import io
import warnings
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from ..scanner import ScanError

PHOTO_TYPES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
# Only these. Pillow opens some rarer formats with outside programs.
FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
# A small file can unpack into a huge picture, so the size is checked first.
MAX_PIXELS = Image.MAX_IMAGE_PIXELS or 89_478_485
warnings.filterwarnings("ignore", category=Image.DecompressionBombWarning)

GRID = 8  # Gives an 8 x 8 = 64-bit fingerprint.
MAX_DISTANCE = 10  # How many of the bits may differ.
MIN_CONTRAST = 8  # Out of 255. Below this, the picture is one plain colour.
PREVIEW_SIZE = 480
WORKERS = 4  # Pictures are large in memory, so only a few are opened at once.
ROWS_AT_ONCE = 512
OUT_OF_MEMORY = "Too large to open with the memory available here"


def open_photo(path: Path) -> Image.Image:
    """Open a photo without unpacking it yet. The caller must close it."""
    photo = Image.open(path, formats=FORMATS)
    if photo.width * photo.height > MAX_PIXELS:
        photo.close()
        raise ValueError(f"Too large to compare (over {MAX_PIXELS // 1_000_000} megapixels)")
    return photo


def fingerprint(path: Path) -> int | None:
    """Return 64 bits that describe how a photo looks, or None if it is plain."""
    with open_photo(path) as photo:
        # JPEGs can be unpacked at a smaller size, which is much faster.
        photo.draft("L", (256, 256))
        ImageOps.exif_transpose(photo, in_place=True)  # The way it is displayed.
        grey = _on_white(photo).convert("L")
    small = grey.resize((GRID + 1, GRID), Image.Resampling.LANCZOS)
    pixels = np.asarray(small, dtype=np.int16)
    if np.ptp(pixels) < MIN_CONTRAST:
        return None
    # One bit per pixel: is it brighter than the one to its left? Changing the size,
    # quality or brightness of a photo leaves most of these answers the same.
    bits = pixels[:, 1:] > pixels[:, :-1]
    return int.from_bytes(np.packbits(bits).tobytes(), "big")


def _on_white(photo: Image.Image) -> Image.Image:
    if not photo.has_transparency_data:
        return photo
    photo = photo.convert("RGBA")
    white = Image.new("RGBA", photo.size, "white")
    return Image.alpha_composite(white, photo).convert("RGB")


def fingerprint_all(
    paths: Iterable[Path], used: list[Path], skipped: list[ScanError]
) -> list[int]:
    """Fingerprint every photo, noting which files were used or skipped."""

    def attempt(path: Path) -> tuple[Path, int | None, str]:
        try:
            return path, fingerprint(path), ""
        except ValueError as error:
            return path, None, str(error)
        except MemoryError:
            return path, None, OUT_OF_MEMORY
        except OSError as error:
            return path, None, error.strerror or "Not a readable photo"
        except Exception:  # Damaged photos fail in many ways, and none may stop us.
            return path, None, "Not a readable photo"

    prints = []
    photos = [path for path in paths if path.suffix.lower() in PHOTO_TYPES]
    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(attempt, photos))
    for path, bits, problem in results:
        if problem == OUT_OF_MEMORY:  # Several were open at once. Try it alone.
            path, bits, problem = attempt(path)
        if problem:
            skipped.append(ScanError(path, problem))
        elif bits is not None:
            used.append(path)
            prints.append(bits)
    return prints


def find_similar_photos(
    prints: list[int], max_distance: int = MAX_DISTANCE
) -> list[tuple[int, int, float]]:
    """Return (left index, right index, score) for each pair, closest first."""
    values = np.array(prints, dtype=np.uint64)
    pairs = []
    for start in range(0, len(values), ROWS_AT_ONCE):
        rows = values[start : start + ROWS_AT_ONCE, None]
        # XOR leaves a 1 wherever two fingerprints differ. Then count the 1s.
        distances = np.bitwise_count(rows ^ values)
        for row, other in zip(*np.nonzero(distances <= max_distance)):
            left = start + int(row)
            if left < other:  # Skip self-matches and count each pair only once.
                score = 1 - int(distances[row, other]) / GRID**2
                pairs.append((left, int(other), score))
    return sorted(pairs, key=lambda pair: (-pair[2], pair[0], pair[1]))


def describe_photo(path: Path) -> str:
    """Return the size of a photo, to help choose between two copies."""
    with open_photo(path) as photo:
        width, height = photo.size
    size = path.stat().st_size
    readable = f"{size / 1_000_000:.1f} MB" if size >= 1_000_000 else f"{size / 1000:.0f} KB"
    return f"{width} x {height}, {readable}"


def make_thumbnail(path: Path, max_pixels: int = MAX_PIXELS) -> bytes:
    """Return a small JPEG. Details such as where a photo was taken are left out."""
    with open_photo(path) as photo:
        photo.draft("RGB", (PREVIEW_SIZE, PREVIEW_SIZE))
        if photo.width * photo.height > max_pixels:
            raise ValueError("Too large to preview")
        ImageOps.exif_transpose(photo, in_place=True)
        photo = _on_white(photo).convert("RGB")
    photo.thumbnail((PREVIEW_SIZE, PREVIEW_SIZE))
    output = io.BytesIO()
    photo.save(output, "JPEG", quality=80)
    return output.getvalue()
