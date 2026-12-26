"""Compare whole documents with TF-IDF and cosine similarity."""

from collections.abc import Iterable

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

# Chosen on the tuning data in scripts/evaluate_similarity.py.
DEFAULT_THRESHOLD = 0.75
ROWS_AT_ONCE = 256


def find_similar_documents(
    texts: Iterable[str], threshold: float = DEFAULT_THRESHOLD
) -> list[tuple[int, int, float]]:
    """Return (left index, right index, score) for each pair, best first."""
    vectorizer = TfidfVectorizer(
        lowercase=True,
        token_pattern=r"(?u)\b\w+\b",  # Keep one-character words such as "5".
        sublinear_tf=True,  # A word used 100 times is not 100 times as important.
    )
    try:
        # One row per document, one column per word. Each row has length 1.
        vectors = vectorizer.fit_transform(texts)
    except ValueError:
        return []  # None of the documents contain any words.

    pairs = []
    # Compare in batches, so the full table of scores is never in memory.
    for start in range(0, vectors.shape[0], ROWS_AT_ONCE):
        # For rows of length 1, multiplying them gives the cosine similarity.
        scores = (vectors[start : start + ROWS_AT_ONCE] @ vectors.T).tocoo()
        left = scores.row + start
        # left < right skips self-matches and counts each pair only once.
        keep = (left < scores.col) & (np.round(scores.data, 6) >= threshold)
        pairs += [
            (int(a), int(b), round(float(score), 6))
            for a, b, score in zip(left[keep], scores.col[keep], scores.data[keep])
        ]
    return sorted(pairs, key=lambda pair: (-pair[2], pair[0], pair[1]))
