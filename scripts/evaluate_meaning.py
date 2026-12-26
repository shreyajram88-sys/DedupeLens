"""Compare TF-IDF with an AI model at finding documents that were reworded.

The examples in paraphrases.txt were written for this test, so they are few and
short, and they were chosen to be hard for a method that only compares words.
Use the results to compare the methods, not as the accuracy on real files.
"""

import statistics
from pathlib import Path

from evaluate_similarity import Pairs, precision_recall_f1

from dedupelens.service import default_data_dir
from dedupelens.similarity import documents, meaning

EXAMPLES = Path(__file__).with_name("paraphrases.txt")
TUNING_TOPICS = 12


def load_topics() -> list[list[str]]:
    """Return [original, reworded, trap] for each topic."""
    text = EXAMPLES.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if not line.startswith("#")]
    blocks = "\n".join(lines).strip().split("\n\n")
    return [block.strip().splitlines() for block in blocks]


def make_collection(topics: list[list[str]]) -> tuple[list[str], Pairs]:
    """Return all the texts, and the pairs that say the same thing."""
    texts = [text for topic in topics for text in topic]
    return texts, {(start, start + 1) for start in range(0, len(texts), 3)}


def at(scored: list[tuple[int, int, float]], threshold: float) -> Pairs:
    return {(a, b) for a, b, score in scored if score >= threshold}


def best_threshold(scored: list[tuple[int, int, float]], truth: Pairs) -> float:
    steps = [step / 100 for step in range(5, 100)]
    f1 = [precision_recall_f1(at(scored, step), truth)[2] for step in steps]
    # Several thresholds often tie. The middle one is the least fragile.
    return round(statistics.median_low([s for s, f in zip(steps, f1) if f == max(f1)]), 2)


def show(name: str, found: Pairs, truth: Pairs) -> None:
    p, r, f1 = precision_recall_f1(found, truth)
    same_topic = sum(a // 3 == b // 3 for a, b in found - truth)
    unrelated = len(found - truth) - same_topic
    print(
        f"  {name:<30} {p:.3f}      {r:.3f}   {f1:.3f}  {same_topic:>5}  {unrelated:>9}"
    )


def main() -> None:
    topics = load_topics()
    tuning, tuning_truth = make_collection(topics[:TUNING_TOPICS])
    test, truth = make_collection(topics[TUNING_TOPICS:])
    print(f"Tuning: {len(tuning)} texts. Test: {len(test)} texts, {len(truth)} true pairs.")
    print(f"\n  {'Method (on the test texts)':<30} Precision  Recall  F1     Traps  Unrelated")

    scored = documents.find_similar_documents(test, threshold=0.01)
    show("TF-IDF, as the app uses it", at(scored, documents.DEFAULT_THRESHOLD), truth)
    own = best_threshold(documents.find_similar_documents(tuning, 0.01), tuning_truth)
    show(f"TF-IDF, tuned for this ({own:.2f})", at(scored, own), truth)

    folder = default_data_dir() / "models" / meaning.MODEL_NAME
    embed = meaning.MeaningModel(folder).embed
    own = best_threshold(
        meaning.find_similar_by_meaning(tuning, embed, 0.01), tuning_truth
    )
    scored = meaning.find_similar_by_meaning(test, embed, 0.01)
    show(f"AI model ({own:.2f})", at(scored, own), truth)


if __name__ == "__main__":
    main()
