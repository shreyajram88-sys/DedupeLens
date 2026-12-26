"""Measure how well similar-photo matching works on drawn pictures.

Each picture is saved again with common edits, which should match. Each one also has
a "next shot": the same view with the objects moved, which should not match.
"""

import io
import tempfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance

from dedupelens.samples import draw_scene
from dedupelens.similarity import photos

TUNING, TEST = range(0, 60), range(1000, 1200)


def crop(share: float) -> Callable[[Image.Image], Image.Image]:
    def edit(image: Image.Image) -> Image.Image:
        x, y = int(image.width * share / 2), int(image.height * share / 2)
        return image.crop((x, y, image.width - x, image.height - y))

    return edit


def add_caption(image: Image.Image) -> Image.Image:
    image = image.copy()
    ImageDraw.Draw(image).text((40, 820), "Summer 2024", fill="white", font_size=48)
    return image


def as_jpeg(quality: int) -> Callable[[Image.Image], Image.Image]:
    def edit(image: Image.Image) -> Image.Image:
        data = io.BytesIO()
        image.save(data, "JPEG", quality=quality)
        return Image.open(data)

    return edit


EDITS: dict[str, Callable[[Image.Image], Image.Image]] = {
    "Heavily compressed": as_jpeg(20),
    "Resized to a quarter": lambda image: image.resize((300, 225)),
    "Brighter": lambda image: ImageEnhance.Brightness(image).enhance(1.25),
    "Black and white": lambda image: image.convert("L"),
    "Small caption added": add_caption,
    "Edges cropped by 5%": crop(0.05),
}
# Reported apart, because the method is not designed for these.
HARD_EDITS: dict[str, Callable[[Image.Image], Image.Image]] = {
    "Edges cropped by 20%": crop(0.20),
    "Turned on its side": lambda image: image.transpose(Image.Transpose.ROTATE_90),
    "Mirrored": lambda image: image.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
}


def fingerprints(seed: int) -> dict[str, int | None]:
    original = draw_scene(seed)
    versions = {"Original": original, "Next shot": draw_scene(seed, shot=1)}
    versions |= {name: edit(original) for name, edit in (EDITS | HARD_EDITS).items()}
    result = {}
    with tempfile.TemporaryDirectory() as folder:
        for name, image in versions.items():
            path = Path(folder) / "photo.jpg"
            image.convert("RGB").save(path, quality=90)
            result[name] = photos.fingerprint(path)
    return result


def distance(a: int | None, b: int | None) -> int:
    return 999 if a is None or b is None else (a ^ b).bit_count()


def score(scenes: list[dict[str, int | None]], limit: int) -> dict[str, float]:
    """Compare every picture with its own versions and with every other scene."""
    originals = [scene["Original"] for scene in scenes]
    found = sum(
        distance(scene["Original"], scene[name]) <= limit
        for scene in scenes
        for name in EDITS
    )
    next_shots = sum(distance(s["Original"], s["Next shot"]) <= limit for s in scenes)
    unrelated = sum(
        distance(a, b) <= limit for i, a in enumerate(originals) for b in originals[:i]
    )
    precision = found / max(found + next_shots + unrelated, 1)
    recall = found / (len(scenes) * len(EDITS))
    return {
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / max(precision + recall, 1e-9),
        "next_shots": next_shots,
        "unrelated": unrelated,
    }


def main() -> None:
    with ProcessPoolExecutor(6) as pool:
        scenes = list(pool.map(fingerprints, [*TUNING, *TEST], chunksize=10))
    tuning, test = scenes[: len(TUNING)], scenes[len(TUNING) :]

    print(f"Choosing the cut-off on {len(tuning)} scenes:")
    print("  Bits allowed to differ  Precision  Recall  F1")
    for limit in range(0, 21, 2):
        s = score(tuning, limit)
        print(f"  {limit:>22}  {s['precision']:.3f}      {s['recall']:.3f}   {s['f1']:.3f}")

    limit = photos.MAX_DISTANCE
    s = score(test, limit)
    others = len(test) * (len(test) - 1) // 2
    print(f"\n{len(test)} other scenes, at the app's cut-off of {limit}:")
    print(f"  Precision {s['precision']:.3f}, recall {s['recall']:.3f}, F1 {s['f1']:.3f}")
    print(f"  Next shots wrongly matched: {s['next_shots']} of {len(test)}")
    print(f"  Unrelated scenes wrongly matched: {s['unrelated']} of {others:,}")
    print("\n  Edit                    Found")
    for name in EDITS | HARD_EDITS:
        found = sum(distance(x["Original"], x[name]) <= limit for x in test)
        note = "  (not designed for this)" if name in HARD_EDITS else ""
        print(f"  {name:<22}  {found / len(test):.1%}{note}")


if __name__ == "__main__":
    main()
