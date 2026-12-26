"""These tests use a stand-in for the AI model, so they need no download."""

import hashlib
from pathlib import Path

import numpy as np
import pytest

from dedupelens.cli import main
from dedupelens.service import Service
from dedupelens.similarity import meaning
from dedupelens.similarity.meaning import (
    ModelFile,
    ModelUnavailable,
    download_model,
    find_similar_by_meaning,
    split_into_windows,
)

TOPICS = {"car": 0, "vehicle": 0, "cat": 1, "kitten": 1, "rain": 2}


def fake_embed(texts):
    """Give words with the same meaning the same direction."""
    vectors = np.zeros((len(texts), 3), dtype=np.float32)
    for row, text in enumerate(texts):
        for word in text.lower().split():
            if word in TOPICS:
                vectors[row, TOPICS[word]] += 1
    lengths = np.linalg.norm(vectors, axis=1, keepdims=True)
    return vectors / np.maximum(lengths, 1e-9)


# --- Matching ----------------------------------------------------------------


def test_texts_with_the_same_meaning_match_without_sharing_words():
    texts = ["car", "kitten", "vehicle", "rain"]

    assert find_similar_by_meaning(texts, fake_embed, 0.8) == [(0, 2, 1.0)]


def test_texts_without_meaning_never_match():
    assert find_similar_by_meaning(["", "???", ""], fake_embed, 0.8) == []


def test_no_texts_gives_no_matches():
    assert find_similar_by_meaning([], fake_embed, 0.8) == []


def test_best_match_comes_first():
    texts = ["car", "car cat cat", "vehicle", "car car cat"]

    scores = [score for *_, score in find_similar_by_meaning(texts, fake_embed, 0.1)]

    assert len(scores) == 6
    assert scores == sorted(scores, reverse=True)


# --- Long documents ----------------------------------------------------------


def test_long_documents_are_split_so_the_end_is_read_too():
    windows = split_into_windows(list(range(600)), size=254, limit=16)

    assert [len(window) for window in windows] == [254, 254, 92]
    assert [token for window in windows for token in window] == list(range(600))


def test_very_long_documents_are_cut_off():
    assert len(split_into_windows(list(range(10_000)), size=254, limit=16)) == 16


# --- The model files ---------------------------------------------------------


@pytest.fixture
def website(tmp_path, monkeypatch):
    """Serve a tiny "model" from a folder instead of the internet."""
    source = tmp_path / "website"
    source.mkdir()
    (source / "model.onnx").write_bytes(b"model")
    file = ModelFile("model.onnx", "model.onnx", 5, hashlib.sha256(b"model").hexdigest())
    monkeypatch.setattr(meaning, "MODEL_URL", source.as_uri())
    monkeypatch.setattr(meaning, "MODEL_FILES", [file])
    return source


def test_model_is_downloaded_once(website, tmp_path):
    folder = tmp_path / "models"

    download_model(folder)
    (website / "model.onnx").unlink()  # A second download would now fail.
    download_model(folder)

    assert (folder / "model.onnx").read_bytes() == b"model"


@pytest.mark.parametrize("content", [b"wrong", b"much longer than it should be"])
def test_a_changed_download_is_thrown_away(website, tmp_path, content):
    (website / "model.onnx").write_bytes(content)
    folder = tmp_path / "models"

    with pytest.raises(ModelUnavailable):
        download_model(folder)

    assert list(folder.iterdir()) == []


def test_failed_download_gives_a_clear_error(website, tmp_path):
    (website / "model.onnx").unlink()

    with pytest.raises(ModelUnavailable, match="Could not download"):
        download_model(tmp_path / "models")


def test_missing_model_explains_what_to_do(tmp_path):
    with pytest.raises(ModelUnavailable, match="download-model"):
        meaning.MeaningModel(tmp_path)


def test_padding_added_to_short_texts_does_not_change_their_numbers():
    class Session:
        def run(self, names, inputs):
            # A real model also returns numbers for padding. They must be ignored.
            ids, mask = inputs["input_ids"], inputs["attention_mask"]
            return [np.where(mask[..., None] == 1, np.eye(384)[ids], 99.0)]

    model = object.__new__(meaning.MeaningModel)
    model._session = Session()

    alone = model._embed_windows([[1, 5, 2]])
    with_a_longer_text = model._embed_windows([[1, 5, 2], [1, 6, 7, 8, 9, 2]])

    assert np.allclose(alone[0], with_a_longer_text[0])


# --- In the app --------------------------------------------------------------


@pytest.fixture
def model(monkeypatch):
    class FakeModel:
        def __init__(self, folder):
            pass

        embed = staticmethod(fake_embed)

    monkeypatch.setattr(meaning, "MeaningModel", FakeModel)
    monkeypatch.setattr(meaning, "is_ready", lambda folder: True)


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "root"
    folder.mkdir()
    for name, text in {
        "a.txt": "the red car",
        "b.txt": "one old vehicle",
        "c.txt": "heavy rain",
        # Also near-duplicates, so TF-IDF finds this pair by itself.
        "d.txt": "my kitten sleeps all day on the sofa near the window",
        "e.txt": "my kitten sleeps all day on the sofa near the door",
    }.items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def found(pairs):
    return [(p.kind, Path(p.left).name, Path(p.right).name) for p in pairs]


def test_related_documents_are_off_unless_asked_for(data_dir, root, model):
    with Service(data_dir) as service:
        scan_id, _ = service.scan(root)

        assert found(service.find_similar(scan_id).pairs) == [
            ("document", "d.txt", "e.txt")
        ]


def test_related_documents_are_listed_apart_and_not_twice(data_dir, root, model):
    with Service(data_dir) as service:
        scan_id, _ = service.scan(root)
        service.find_similar(scan_id, meaning=True)

        assert found(service.saved_pairs(scan_id)) == [
            ("document", "d.txt", "e.txt"),
            ("related", "a.txt", "b.txt"),
        ]
        assert service.get_scan(scan_id).similar_count == 1
        assert service.preview(scan_id).items == []


def test_missing_model_keeps_the_earlier_results(data_dir, root):
    with Service(data_dir) as service:
        scan_id, _ = service.scan(root)
        service.find_similar(scan_id)

        with pytest.raises(ModelUnavailable):
            service.find_similar(scan_id, meaning=True)

        assert len(service.saved_pairs(scan_id)) == 1


def test_command_line_warns_that_related_is_not_the_same(root, model, capsys):
    main(["scan", str(root)])
    capsys.readouterr()

    assert main(["similar", "1", "--meaning"]) == 0

    output = capsys.readouterr().out
    assert "Possibly related" in output
    assert "may disagree" in output
    assert "a.txt" in output


def test_command_line_explains_a_missing_model(root, capsys):
    main(["scan", str(root)])

    assert main(["similar", "1", "--meaning"]) == 1
    assert "download-model" in capsys.readouterr().err


def test_download_command(website, data_dir, capsys):
    assert main(["download-model"]) == 0

    [file] = (data_dir / "models").rglob("model.onnx")
    assert file.read_bytes() == b"model"
