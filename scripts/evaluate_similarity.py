"""Measure how well near-duplicate matching works on labelled, made-up data.

Thresholds are chosen on one dataset and scored on another that was not used for
choosing. Scoring on the same data would make the results look too good.

The data is synthetic, so expect lower scores on messy real files.
"""

import argparse
import random
import statistics
from itertools import combinations

from dedupelens.similarity import documents, records

TUNING_SEED = 1
# Seed 2 was retired after its mistakes were studied to improve the matching.
TEST_SEEDS = range(3, 8)
Pairs = set[tuple[int, int]]

WORDS = """
account action agreement answer area balance benefit board budget building business
campaign capacity centre change city client committee community company computer
contract cost course customer data deadline decision delivery demand department design
detail development director discount district document economy education effect energy
engineer equipment error estimate evening event evidence example expert factor failure
feature figure finance floor future garden government group growth guide harbour health
history hospital hotel idea image impact income increase industry information interest
invoice island journey kitchen language leader lesson letter library limit loan machine
manager market material measure medicine meeting member method model money morning
museum network number office option order owner package paper partner patient payment
people performance permit phone plan platform policy population position price problem
process product profit programme project property quality quarter question rate reason
record region report request research resource result review risk river road room rule
safety sales sample schedule school science season security service session software
solution staff standard station storage store strategy street student summary supplier
support survey system target task teacher team technology test theory ticket tool town
trade traffic training transport travel trend unit update value vehicle version village
visitor volunteer water weather website window winter worker workshop zone
accept agree allow announce arrange avoid begin build buy call check choose close collect
compare complete confirm consider continue create cut decide deliver describe discuss
drive earn explain find finish follow gather help hire improve include inspect install
keep launch learn lose manage meet move need offer open pay prepare prevent produce
promise protect provide publish raise reach receive reduce remove repair replace return
save sell send share show start stop study suggest teach train use visit wait win write
annual basic busy careful central clean clear cold common complex correct daily digital
early easy empty final fresh full general good heavy important large late local long
major medical modern monthly new old open private public quick quiet rapid ready recent
regular safe short simple small special steady strong sudden useful warm weekly wide
""".split()
LINKING_WORDS = "the a of and to in for with on by from at".split()

FIRST_NAMES = """
Aisha Alan Amelia Anand Anna Arjun Beth Carlos Chen Chloe Daniel David Diya Elena Emma
Farah Fatima George Grace Hannah Hassan Helen Ibrahim Isla Ivan Jack James Jane Jon Julia
Kavya Kenji Laura Leo Lina Lucy Maria Mark Maya Meera Mia Mohan Nadia Nina Noah Olga Omar
Oscar Paul Priya Rahul Rosa Ryan Sana Sara Sofia Tara Thomas Uma Victor Wei Yusuf Zara
""".split()
LAST_NAMES = """
Adams Ahmed Ali Baker Bose Brown Chen Clark Costa Das Davies Diaz Evans Fischer Garcia
Green Gupta Hall Harris Hughes Iyer Jackson Jones Joshi Khan Kim King Kumar Lee Lewis Lopez
Martin Mehta Miller Moore Morris Nair Novak Okafor Patel Perez Reddy Roberts Rossi Santos
Shah Sharma Silva Singh Smith Taylor Thomas Turner Walker Wang White Wilson Wood Wright Young
""".split()
CITIES = "Berlin Chennai Delhi Dublin Lagos Leeds London Madrid Mumbai Paris".split()


# --- Documents ---------------------------------------------------------------


def make_documents(seed: int) -> tuple[list[str], Pairs]:
    """Return texts, and the pairs of texts that are versions of each other."""
    rng = random.Random(seed)
    # Each family is one original plus any edited versions of it.
    families: list[list[str]] = []

    for _ in range(120):
        original = [_sentence(rng) for _ in range(rng.randint(4, 30))]
        versions = [_edit(rng, original) for _ in range(rng.choice([0, 0, 1, 1, 2]))]
        families.append([" ".join(version) for version in [original, *versions]])

    # Tricky look-alikes: different letters written from the same template.
    for _ in range(25):
        template = [_sentence(rng) for _ in range(rng.randint(4, 8))]
        for _ in range(3):
            own = [_sentence(rng) for _ in range(rng.randint(4, 8))]
            families.append([" ".join(template[:2] + own + template[2:])])

    return _shuffle(rng, families)


def _sentence(rng: random.Random) -> str:
    words = [
        rng.choice(LINKING_WORDS) if rng.random() < 0.35 else rng.choice(WORDS)
        for _ in range(rng.randint(7, 16))
    ]
    return " ".join(words).capitalize() + "."


def _edit(rng: random.Random, sentences: list[str]) -> list[str]:
    """Change 2-25% of the words, and sometimes add, drop or move a sentence."""
    strength = rng.uniform(0.02, 0.25)
    edited = [
        " ".join(
            rng.choice(WORDS) if rng.random() < strength else word
            for word in sentence.split()
        )
        for sentence in sentences
    ]
    if rng.random() < 0.4:
        edited.insert(rng.randrange(len(edited)), _sentence(rng))
    if rng.random() < 0.4:
        edited.pop(rng.randrange(len(edited)))
    if rng.random() < 0.3:
        edited.append(edited.pop(0))
    return edited


# --- CSV rows ----------------------------------------------------------------

HEADER = ["id", "name", "email", "phone", "city"]


def make_rows(seed: int) -> tuple[list[list[str]], Pairs]:
    """Return rows, and the pairs of rows that describe the same person."""
    rng = random.Random(seed)
    families: list[list[list[str]]] = []

    for _ in range(700):
        person = _person(rng)
        copies = [_corrupt(rng, person) for _ in range(rng.choice([0, 0, 0, 1, 1, 2]))]
        families.append([person, *copies])

    # Tricky look-alikes: relatives who share a surname, phone and city.
    for _ in range(80):
        person = _person(rng)
        relative = _person(rng, last=person[0].split()[1])
        while relative[0] == person[0]:
            relative = _person(rng, last=person[0].split()[1])
        families += [[person], [[*relative[:2], *person[2:]]]]

    rows, pairs = _shuffle(rng, families)
    return [[str(number), *row] for number, row in enumerate(rows, start=1)], pairs


def _person(rng: random.Random, last: str | None = None) -> list[str]:
    first, last = rng.choice(FIRST_NAMES), last or rng.choice(LAST_NAMES)
    email = f"{first}.{last}{rng.randint(1, 99)}@example.com".lower()
    phone = f"0{rng.randint(1000, 9999)} {rng.randint(100_000, 999_999)}"
    return [f"{first} {last}", email, phone, rng.choice(CITIES)]


def _corrupt(rng: random.Random, person: list[str]) -> list[str]:
    """Make one to three realistic data-entry mistakes."""
    name, email, phone, city = person
    first, last = name.split()
    for mistake in rng.sample(range(7), rng.randint(1, 3)):
        if mistake == 0:
            name = _typo(rng, name)
        elif mistake == 1:
            name = f"{last.upper()}, {first}"
        elif mistake == 2:
            name = f"{first[0]}. {last}"
        elif mistake == 3:
            email = rng.choice(["", _typo(rng, email)])
        elif mistake == 4:
            phone = rng.choice(["", phone.replace(" ", "-")])
        elif mistake == 5:
            email = f"{last}{rng.randint(1, 99)}@example.org".lower()  # New address
        else:
            city = rng.choice(CITIES)  # Moved house
    return [name, email, phone, city]


def _typo(rng: random.Random, text: str) -> str:
    position = rng.randrange(1, len(text) - 1)
    replacement = rng.choice(["", rng.choice("aeiorstn"), text[position] * 2])
    return text[:position] + replacement + text[position + 1 :]


# --- Scoring -----------------------------------------------------------------


def _shuffle(rng: random.Random, families: list[list]) -> tuple[list, Pairs]:
    """Mix the items up, remembering which ones belong together."""
    labelled = [(number, item) for number, family in enumerate(families) for item in family]
    rng.shuffle(labelled)
    pairs = {
        (a, b)
        for (a, left), (b, right) in combinations(enumerate(labelled), 2)
        if left[0] == right[0]
    }
    return [item for _, item in labelled], pairs


def precision_recall_f1(found: Pairs, truth: Pairs) -> tuple[float, float, float]:
    """Precision: how many matches were right. Recall: how many were found."""
    correct = len(found & truth)
    if correct == 0:
        return 0.0, 0.0, 0.0
    precision, recall = correct / len(found), correct / len(truth)
    return precision, recall, 2 * precision * recall / (precision + recall)


def scores_at(scored: list[tuple[int, int, float]], truth: Pairs, threshold: float):
    return precision_recall_f1({(a, b) for a, b, s in scored if s >= threshold}, truth)


def evaluate(name: str, make, find, default: float) -> None:
    items, truth = make(seed=TUNING_SEED)
    scored = find(items)
    print(f"\n{name}\nTuning data: {len(items):,} items, {len(truth):,} true pairs")
    print("  threshold  precision  recall     F1")
    thresholds = [step / 100 for step in range(30, 100, 5)]
    for threshold in thresholds:
        p, r, f1 = scores_at(scored, truth, threshold)
        print(f"       {threshold:.2f}      {p:.3f}   {r:.3f}  {f1:.3f}")
    best = max(thresholds, key=lambda t: scores_at(scored, truth, t)[2])
    print(f"Best threshold here: {best:.2f}. The app uses {default:.2f}.")

    # One dataset can be lucky or unlucky, so average several.
    results = []
    for seed in TEST_SEEDS:
        items, truth = make(seed=seed)
        results.append(scores_at(find(items), truth, default))
    p, r, f1 = (statistics.mean(values) for values in zip(*results))
    lowest, highest = min(f for *_, f in results), max(f for *_, f in results)
    print(f"Average of {len(results)} unseen test datasets:")
    print(f"  precision {p:.3f}   recall {r:.3f}   F1 {f1:.3f}", end="")
    print(f"   (F1 ranged from {lowest:.3f} to {highest:.3f})")


def evaluate_blocking() -> None:
    rows, truth = make_rows(seed=TEST_SEEDS[0])
    _, cleaned = records.clean_table(records.Table(HEADER, rows), 0)
    candidates = {(a, b) for a, b in records.candidate_pairs(cleaned).tolist()}
    possible = len(rows) * (len(rows) - 1) // 2
    print("\nBlocking (choosing which rows to compare), on one unseen dataset")
    print(f"  Compared {len(candidates):,} of {possible:,} possible pairs")
    print(f"  True pairs kept: {len(candidates & truth):,} of {len(truth):,}")


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    evaluate(
        "DOCUMENTS (TF-IDF + cosine similarity)",
        make_documents,
        lambda texts: documents.find_similar_documents(texts, threshold=0.3),
        documents.DEFAULT_THRESHOLD,
    )
    evaluate(
        "CSV ROWS (RapidFuzz)",
        make_rows,
        lambda rows: records.find_similar_rows(HEADER, rows, threshold=0.3),
        records.DEFAULT_THRESHOLD,
    )
    evaluate_blocking()


if __name__ == "__main__":
    main()
