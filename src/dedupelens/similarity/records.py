"""Compare the rows of tables, allowing for typing mistakes and blanks."""

import math
import re
import unicodedata
from array import array
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations

import numpy as np
from rapidfuzz import fuzz, process

# Chosen on the tuning data in scripts/evaluate_similarity.py.
DEFAULT_THRESHOLD = 0.7
NAME_CONFLICT_PENALTY = 0.85
SAME_WORD_SCORE = 70
# A word shared by more rows than this says little, such as a common city.
MAX_BLOCK_SIZE = 100
PAIRS_AT_ONCE = 500_000

# A column is identified by its heading, so column order does not matter.
# The numbers keep repeated headings, and files without headings, apart.
Column = tuple[str, int, int]
Row = dict[Column, str]  # Only holds the cells that are filled in.
RowId = tuple[int, int]  # (table number, row number)


@dataclass(frozen=True)
class Table:
    header: list[str]
    rows: list[list[str]]


def normalize(value: str) -> str:
    """'  DOE, John ' -> 'doe john'"""
    value = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[\W_]+", " ", value).strip()


def find_similar_in_tables(
    tables: list[Table], threshold: float = DEFAULT_THRESHOLD
) -> list[tuple[RowId, RowId, float]]:
    """Compare every table's rows, within and across tables. Best matches first."""
    row_ids: list[RowId] = []
    rows: list[Row] = []
    table_columns: list[set[Column]] = []
    for number, table in enumerate(tables):
        columns, cleaned = clean_table(table, number)
        table_columns.append(columns)
        row_ids += [(number, index) for index in range(len(cleaned))]
        rows += cleaned

    shared, comparable = _compare_columns(table_columns)
    table_of = np.array([table for table, _ in row_ids], dtype=np.int64)
    weights = column_weights(rows)

    candidates = candidate_pairs(rows)
    tables_left, tables_right = table_of[candidates[:, 0]], table_of[candidates[:, 1]]
    candidates = candidates[comparable[tables_left, tables_right]]

    pairs = []
    # Batches let RapidFuzz do the slow part in fast compiled code.
    for start in range(0, len(candidates), PAIRS_AT_ONCE):
        left, right = candidates[start : start + PAIRS_AT_ONCE].T
        scores = score_pairs(
            rows, left, right, weights, shared[table_of[left], table_of[right]]
        )
        # The name check can only lower a score, so check just the likely matches.
        for i in np.flatnonzero(np.round(scores, 6) >= threshold):
            a, b = int(left[i]), int(right[i])
            score = round(float(scores[i]) * name_penalty(rows[a], rows[b]), 6)
            if score >= threshold:
                pairs.append((row_ids[a], row_ids[b], score))
    return sorted(pairs, key=lambda pair: (-pair[2], pair[0], pair[1]))


def find_similar_rows(
    header: list[str], rows: list[list[str]], threshold: float = DEFAULT_THRESHOLD
) -> list[tuple[int, int, float]]:
    """Compare the rows of a single table."""
    found = find_similar_in_tables([Table(header, rows)], threshold)
    return [(left, right, score) for (_, left), (_, right), score in found]


def candidate_pairs(rows: list[Row]) -> np.ndarray:
    """Pick the pairs worth comparing: rows that share a fairly rare word.

    Returns one [left row, right row] line per pair.

    This is called blocking. Comparing every pair would take 50 million
    comparisons for 10,000 rows.

    In a test with 11,000 rows, 6.5% of true matches shared no rare word and were
    missed. Also grouping by whole values found more of them, but it matched so
    many different people with the same name that the overall F1 score fell.
    """
    blocks: defaultdict[tuple[Column, str], list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        for column, value in row.items():
            for word in set(value.split()):
                blocks[(column, word)].append(index)

    # Storing each pair as one number uses far less memory than a set of tuples.
    count = len(rows)
    codes = array("q")
    for members in blocks.values():
        if 2 <= len(members) <= MAX_BLOCK_SIZE:
            codes.extend(a * count + b for a, b in combinations(members, 2))
    unique = np.unique(np.array(codes, dtype=np.int64))
    return np.column_stack(np.divmod(unique, max(count, 1)))


def column_weights(rows: list[Row]) -> dict[Column, float]:
    """Give columns with many different values, such as email, more influence.

    Many different people share a city, so a matching city proves little.
    """
    values: defaultdict[Column, set[str]] = defaultdict(set)
    for row in rows:
        for column, value in row.items():
            values[column].add(value)
    return {column: math.log(1 + len(distinct)) for column, distinct in values.items()}


def score_pairs(
    rows: list[Row],
    left: np.ndarray,
    right: np.ndarray,
    weights: dict[Column, float],
    shared_columns: np.ndarray,
) -> np.ndarray:
    """For each pair, average the similarity of the columns filled in on both sides."""
    total, weight_used, filled = (np.zeros(len(left)) for _ in range(3))
    for column, weight in weights.items():
        values = [row.get(column, "") for row in rows]
        has_value = np.array([bool(value) for value in values])
        both = np.flatnonzero(has_value[left] & has_value[right])
        if len(both) == 0:
            continue
        # token_sort_ratio sorts the words first, so "doe john" equals "john doe".
        alike = process.cpdist(
            [values[i] for i in left[both]],
            [values[i] for i in right[both]],
            scorer=fuzz.token_sort_ratio,
            dtype=np.float64,
        )
        # Squaring lowers weak matches most: 0.5 becomes 0.25, but 0.95 stays 0.90.
        total[both] += weight * (alike / 100) ** 2
        weight_used[both] += weight
        filled[both] += 1

    # Matching on one column out of many is not enough evidence.
    needed = np.maximum(np.minimum(2, shared_columns), shared_columns / 2)
    enough = filled >= np.maximum(needed, 1)
    return np.divide(total, weight_used, out=np.zeros(len(left)), where=enough)


def name_penalty(left: Row, right: Row) -> float:
    """Return a number to multiply the score by. 1 means no penalty.

    Relatives can share a surname, phone and city, so a different first name
    lowers the score. The exception is when at least three other columns all
    agree: that could be one person with a nickname, such as Bob for Robert.
    """
    filled = left.keys() & right.keys()
    if not any(_is_name(c) and names_conflict(left[c], right[c]) for c in filled):
        return 1
    others = [fuzz.token_sort_ratio(left[c], right[c]) for c in filled if not _is_name(c)]
    if len(others) >= 3 and min(others) >= 90:
        return 1
    return NAME_CONFLICT_PENALTY


def names_conflict(left: str, right: str) -> bool:
    """True if a word in the shorter name has no counterpart in the other name."""
    shorter, longer = sorted((left.split(), right.split()), key=len)
    unused = list(longer)
    for word in shorter:
        match = max(unused, key=lambda other: _word_score(word, other))
        if _word_score(word, match) < SAME_WORD_SCORE:
            return True
        unused.remove(match)
    return False


def _word_score(left: str, right: str) -> float:
    # An initial matches any word that starts with it: "j" and "jane".
    if 1 in (len(left), len(right)) and left[0] == right[0]:
        return 100
    return fuzz.ratio(left, right)


def _is_name(column: Column) -> bool:
    return "name" in column[0].split()


def clean_table(table: Table, number: int) -> tuple[set[Column], list[Row]]:
    """Tidy the values, and drop blank cells and ID columns."""
    columns: list[Column] = []
    for title in map(normalize, table.header):
        repeat = sum(column[0] == title for column in columns)
        # Without a heading, we can't tell whether columns in two files match.
        columns.append((title, repeat, -1 if title else number))

    rows = [
        {column: text for column, value in zip(columns, row) if (text := normalize(value))}
        for row in table.rows
    ]
    ids = {column for column in columns if _is_id_column(column, rows)}
    kept = [{c: value for c, value in row.items() if c not in ids} for row in rows]
    return set(columns) - ids, kept


def _is_id_column(column: Column, rows: list[Row]) -> bool:
    """An ID that never repeats would make true duplicates look different."""
    if column[0].split()[-1:] != ["id"]:
        return False
    values = [row[column] for row in rows if column in row]
    return len(values) == len(set(values))


def _compare_columns(tables: list[set[Column]]) -> tuple[np.ndarray, np.ndarray]:
    """For each two tables: how many columns they share, and if that is enough."""
    size = (len(tables), len(tables))
    shared, comparable = np.zeros(size, dtype=np.int64), np.zeros(size, dtype=bool)
    for a, left in enumerate(tables):
        for b, right in enumerate(tables):
            shared[a, b] = len(left & right)
            # Two different tables that share only "city" say nothing about a match.
            comparable[a, b] = shared[a, b] >= 2 or left == right
    return shared, comparable
