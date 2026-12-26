"""Optional: compare what documents mean, not just which words they use.

A small AI model turns each text into 384 numbers. Texts that mean similar things
get similar numbers, even with no words in common. The model runs on this computer,
and no text is sent anywhere. Only "dedupelens download-model" uses the internet.

The model recognises the same topic, not the same facts. Two texts that disagree can
score above 0.9, so matches are called "related" and never "duplicates".
"""

import hashlib
import importlib.util
import os
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import NamedTuple

import numpy as np

from ..resolver import CleanupError

MODEL_NAME = "all-MiniLM-L6-v2"
# A fixed version, so everyone gets the same file and the same scores.
MODEL_URL = (
    "https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/"
    "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
)
# Chosen on the tuning topics in scripts/evaluate_meaning.py.
DEFAULT_THRESHOLD = 0.56
ROWS_AT_ONCE = 256
WINDOW_TOKENS = 254  # The model reads 256 at a time, including a start and end mark.
MAX_WINDOWS = 16  # About 3,000 words. Longer documents are judged by their start.
MAX_CHARACTERS = 40_000
WINDOWS_AT_ONCE = 16

Embed = Callable[[list[str]], np.ndarray]


class ModelFile(NamedTuple):
    name: str
    source: str
    size_bytes: int
    sha256: str


MODEL_FILES = [
    ModelFile(
        "model.onnx",
        "onnx/model.onnx",
        90_405_214,
        "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
    ),
    ModelFile(
        "tokenizer.json",
        "tokenizer.json",
        466_247,
        "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    ),
]


class ModelUnavailable(CleanupError):
    """The optional packages or the model files are missing."""


def find_similar_by_meaning(
    texts: Iterable[str], embed: Embed, threshold: float = DEFAULT_THRESHOLD
) -> list[tuple[int, int, float]]:
    """Return (left index, right index, score) for each pair, best first."""
    texts = list(texts)
    if not texts:
        return []
    vectors = embed(texts)  # One row per text. Each row has length 1.

    pairs = []
    for start in range(0, len(texts), ROWS_AT_ONCE):
        # As with TF-IDF, multiplying rows of length 1 gives the cosine similarity.
        scores = np.round(vectors[start : start + ROWS_AT_ONCE] @ vectors.T, 6)
        for row, other in zip(*np.nonzero(scores >= threshold)):
            left = start + int(row)
            if left < other:  # Skip self-matches and count each pair only once.
                pairs.append((left, int(other), min(float(scores[row, other]), 1.0)))
    return sorted(pairs, key=lambda pair: (-pair[2], pair[0], pair[1]))


def split_into_windows(tokens: list[int], size: int, limit: int) -> list[list[int]]:
    """Cut a long text into pieces that the model can read."""
    starts = range(0, len(tokens), size)
    return [tokens[start : start + size] for start in starts[:limit]]


def _is_downloaded(folder: Path) -> bool:
    return all((folder / file.name).is_file() for file in MODEL_FILES)


def is_ready(folder: Path) -> bool:
    """Check for the model and the optional packages without loading them."""
    packages = ("onnxruntime", "tokenizers")
    return _is_downloaded(folder) and all(map(importlib.util.find_spec, packages))


class MeaningModel:
    def __init__(self, folder: Path):
        if not _is_downloaded(folder):
            raise ModelUnavailable(
                "Matching by meaning needs a one-time download. "
                "Run: python -m dedupelens download-model"
            )
        try:
            import onnxruntime
            from tokenizers import Tokenizer
        except ImportError as error:
            raise ModelUnavailable(
                f'Matching by meaning needs: python -m pip install -e ".[meaning]" ({error})'
            ) from error

        onnxruntime.disable_telemetry_events()  # Off, so nothing is reported.
        self._session = onnxruntime.InferenceSession(
            folder / "model.onnx", providers=["CPUExecutionProvider"]
        )
        self._tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        # This class splits long texts itself, instead of losing the end.
        self._tokenizer.no_truncation()
        self._tokenizer.no_padding()
        self._start = self._tokenizer.token_to_id("[CLS]")
        self._end = self._tokenizer.token_to_id("[SEP]")

    def embed(self, texts: list[str]) -> np.ndarray:
        """Return one row of numbers per text. Texts with no words get zeros."""
        windows, owners = [], []
        for number, text in enumerate(texts):
            encoded = self._tokenizer.encode(
                text[:MAX_CHARACTERS], add_special_tokens=False
            )
            for window in split_into_windows(encoded.ids, WINDOW_TOKENS, MAX_WINDOWS):
                windows.append([self._start, *window, self._end])
                owners.append(number)

        totals = np.zeros((len(texts), 384), dtype=np.float32)
        # Similar lengths together, so little time is wasted on padding.
        order = sorted(range(len(windows)), key=lambda i: len(windows[i]))
        for start in range(0, len(order), WINDOWS_AT_ONCE):
            batch = order[start : start + WINDOWS_AT_ONCE]
            vectors = self._embed_windows([windows[i] for i in batch])
            for i, vector in zip(batch, vectors):
                # A short last piece should count for less than a full one.
                totals[owners[i]] += vector * len(windows[i])
        return _to_length_one(totals)

    def _embed_windows(self, windows: list[list[int]]) -> np.ndarray:
        shape = (len(windows), max(map(len, windows)))
        ids, mask = np.zeros(shape, np.int64), np.zeros(shape, np.int64)
        for row, window in enumerate(windows):
            ids[row, : len(window)] = window
            mask[row, : len(window)] = 1  # 1 = a real token, 0 = padding.
        inputs = {
            "input_ids": ids,
            "attention_mask": mask,
            "token_type_ids": np.zeros(shape, np.int64),
        }
        words = self._session.run(None, inputs)[0]
        # The model gives numbers for every token. Their average describes the text.
        weights = mask[:, :, None].astype(np.float32)
        return _to_length_one((words * weights).sum(axis=1) / weights.sum(axis=1))


def _to_length_one(vectors: np.ndarray) -> np.ndarray:
    return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-9)


def download_model(folder: Path) -> None:
    """Fetch the model files, and keep them only if they are exactly as expected."""
    folder.mkdir(parents=True, exist_ok=True)
    for file in MODEL_FILES:
        target = folder / file.name
        if target.is_file():
            continue
        partial = folder / f"{file.name}.part"
        try:
            _download(f"{MODEL_URL}/{file.source}", partial, file)
            os.replace(partial, target)
        except OSError as error:
            raise ModelUnavailable(f"Could not download {file.name}: {error}") from error
        finally:
            partial.unlink(missing_ok=True)


def _download(url: str, target: Path, file: ModelFile) -> None:
    digest, size = hashlib.sha256(), 0
    with urllib.request.urlopen(url, timeout=30) as response, open(target, "wb") as out:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > file.size_bytes:
                break
            digest.update(chunk)
            out.write(chunk)
    if size != file.size_bytes or digest.hexdigest() != file.sha256:
        raise ModelUnavailable(f"{file.name} was not the expected file, so it was deleted")
