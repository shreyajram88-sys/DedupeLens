import random

import pytest
from PIL import Image, ImageDraw

from dedupelens.cli import main
from dedupelens.service import Service
from dedupelens.similarity import photos
from dedupelens.similarity.files import find_similar_files
from dedupelens.similarity.photos import (
    find_similar_photos,
    fingerprint,
    make_thumbnail,
    open_photo,
)

ROTATION_TAG = 0x0112


def picture(seed, size=(640, 480)):
    """Draw a simple picture that is different for each seed."""
    rng = random.Random(seed)
    image = Image.new("RGB", size, (90, 120, 160))
    draw = ImageDraw.Draw(image)
    for _ in range(25):
        x, y = rng.randrange(size[0]), rng.randrange(size[1])
        w, h = rng.randrange(40, 260), rng.randrange(40, 260)
        color = tuple(rng.randrange(256) for _ in range(3))
        draw.ellipse((x - w, y - h, x + w, y + h), fill=color)
    return image


def names(pairs):
    return [(p.kind, p.left.split("photos")[-1][1:], p.right.split("photos")[-1][1:]) for p in pairs]


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "photos"
    path.mkdir()
    return path


# --- Matching ----------------------------------------------------------------


def test_finds_a_smaller_copy_in_another_format(folder):
    picture(1).save(folder / "a.png")
    picture(1).resize((320, 240)).save(folder / "b.jpg", quality=40)
    picture(2).save(folder / "c.jpg")

    result = find_similar_files(sorted(folder.iterdir()))

    assert names(result.pairs) == [("photo", "a.png", "b.jpg")]
    assert result.skipped == []


def test_photo_turned_by_the_camera_matches_the_upright_one(folder):
    # Phones save a sideways photo plus a note that says how to turn it.
    exif = Image.Exif()
    exif[ROTATION_TAG] = 6
    picture(1).save(folder / "upright.png")
    sideways = picture(1).transpose(Image.Transpose.ROTATE_90)
    sideways.save(folder / "sideways.jpg", exif=exif)

    assert len(find_similar_files(sorted(folder.iterdir())).pairs) == 1


def test_transparent_parts_are_treated_as_white(folder):
    # The hidden colour under a transparent pixel must not affect the result.
    for name, hidden in (("a.png", (0, 0, 0, 0)), ("b.png", (200, 0, 90, 0))):
        image = picture(1).convert("RGBA")
        image.paste(hidden, (300, 0, 640, 480))
        image.save(folder / name)

    assert fingerprint(folder / "a.png") == fingerprint(folder / "b.png")


def test_plain_images_are_left_out(folder):
    # All plain images look alike to a fingerprint, so matching them means nothing.
    Image.new("RGB", (400, 300), "white").save(folder / "white.png")
    Image.new("RGB", (400, 300), "navy").save(folder / "navy.png")

    result = find_similar_files(sorted(folder.iterdir()))

    assert result.pairs == [] and result.skipped == []


def test_pairs_are_closest_first_and_listed_once():
    prints = [0b0000, 0b0111, 0b0001]

    pairs = find_similar_photos(prints, max_distance=2)

    assert [(a, b) for a, b, _ in pairs] == [(0, 2), (1, 2)]
    assert pairs[0][2] > pairs[1][2]


def test_no_photos_gives_no_pairs():
    assert find_similar_photos([], max_distance=5) == []


# --- Problem files -----------------------------------------------------------


def test_unreadable_photos_are_reported_and_do_not_stop_the_rest(folder):
    picture(1).save(folder / "a.png")
    picture(1).save(folder / "b.jpg")
    (folder / "broken.jpg").write_bytes(b"not a photo")
    data = (folder / "a.png").read_bytes()
    (folder / "half.png").write_bytes(data[: len(data) // 2])

    result = find_similar_files([*sorted(folder.iterdir()), folder / "gone.jpg"])

    assert len(result.pairs) == 1
    assert [error.path.name for error in result.skipped] == [
        "broken.jpg",
        "half.png",
        "gone.jpg",
    ]


def test_very_large_photos_are_refused_before_they_fill_the_memory(folder, monkeypatch):
    monkeypatch.setattr(photos, "MAX_PIXELS", 1000)
    picture(1).save(folder / "a.png")

    with pytest.raises(ValueError, match="Too large"):
        open_photo(folder / "a.png")


def test_only_common_photo_formats_are_opened(folder):
    # Pillow can open rarer formats that need outside programs. We never want that.
    picture(1).save(folder / "a.eps")
    (folder / "a.eps").rename(folder / "a.jpg")

    with pytest.raises(OSError):
        open_photo(folder / "a.jpg")


# --- Previews ----------------------------------------------------------------


def test_preview_is_small_and_leaves_out_private_details(folder):
    exif = Image.Exif()
    exif[0x010F] = "SecretCamera"
    picture(1, (2000, 1000)).save(folder / "a.jpg", exif=exif)

    data = make_thumbnail(folder / "a.jpg")

    (folder / "small.jpg").write_bytes(data)
    with Image.open(folder / "small.jpg") as small:
        assert small.size == (480, 240)
    assert b"SecretCamera" not in data


# --- In the app --------------------------------------------------------------


def test_photos_are_never_offered_for_cleanup(data_dir, folder):
    picture(1).save(folder / "a.png")
    picture(1).save(folder / "b.jpg")
    with Service(data_dir) as service:
        scan_id, _ = service.scan(folder)
        service.find_similar(scan_id)

        assert names(service.saved_pairs(scan_id)) == [("photo", "a.png", "b.jpg")]
        assert service.preview(scan_id).items == []


def test_command_line_lists_photos_with_their_sizes(folder, capsys):
    picture(1).save(folder / "a.png")
    picture(1).resize((320, 240)).save(folder / "b.jpg")
    main(["scan", str(folder)])
    capsys.readouterr()

    assert main(["similar", "1"]) == 0

    output = capsys.readouterr().out
    assert "Similar photos: 1 pair(s)" in output
    assert "640 x 480" in output and "320 x 240" in output
    assert "0 near-duplicate" in output


# --- Huge photos on a small computer -------------------------------------------


def stripes(path, size=(300, 200)):
    picture = Image.linear_gradient("L").resize(size).rotate(90).convert("RGB")
    picture.save(path)
    return path


def test_a_photo_that_ran_out_of_memory_is_tried_again_alone(tmp_path, monkeypatch):
    paths = [stripes(tmp_path / f"{n}.png") for n in range(4)]
    real, failed = photos.fingerprint, []

    def crowded(path):
        if path == paths[1] and not failed:
            failed.append(path)
            raise MemoryError
        return real(path)

    monkeypatch.setattr(photos, "fingerprint", crowded)
    used, skipped = [], []
    prints = photos.fingerprint_all(paths, used, skipped)

    assert failed and not skipped
    assert sorted(used) == paths
    assert len(prints) == 4


def test_a_photo_that_never_fits_is_not_called_damaged(tmp_path, monkeypatch):
    def too_big(path):
        raise MemoryError

    monkeypatch.setattr(photos, "fingerprint", too_big)
    skipped = []
    photos.fingerprint_all([stripes(tmp_path / "a.png")], [], skipped)

    assert "too large" in skipped[0].message.lower()


def test_preview_can_refuse_photos_that_need_too_much_memory(tmp_path):
    png = stripes(tmp_path / "a.png", (3000, 2000))
    jpeg = stripes(tmp_path / "a.jpg", (3000, 2000))

    with pytest.raises(ValueError, match="preview"):
        photos.make_thumbnail(png, max_pixels=1_000_000)
    # A JPEG can be opened at a smaller size, so it needs far less.
    assert photos.make_thumbnail(jpeg, max_pixels=1_000_000)
