from dedupelens.similarity.documents import find_similar_documents

REPORT = (
    "The northern office opened in March and hired twelve engineers. "
    "Customer visits doubled after the new booking system launched. "
    "Next year the team plans to open a second workshop near the harbour."
)
EDITED = REPORT.replace("twelve", "fourteen").replace("doubled", "increased")
RECIPE = (
    "Chop the onions and fry them slowly in butter until golden. "
    "Add stock, lentils and cumin, then simmer for thirty minutes."
)


def pairs(texts, **options):
    return [(left, right) for left, right, _ in find_similar_documents(texts, **options)]


def test_lightly_edited_document_is_found_among_unrelated_ones():
    assert pairs([RECIPE, REPORT, "Buy milk and bread.", EDITED]) == [(1, 3)]


def test_works_when_there_are_only_two_documents():
    assert pairs([REPORT, EDITED]) == [(0, 1)]


def test_case_spacing_and_punctuation_do_not_matter():
    reformatted = REPORT.upper().replace(". ", "\n\n  ")

    [(_, _, score)] = find_similar_documents([REPORT, reformatted])

    assert score > 0.999


def test_higher_threshold_rejects_the_edited_document():
    assert pairs([REPORT, EDITED], threshold=0.999) == []


def test_documents_without_words_never_match():
    assert pairs(["", "   ", "!!!", "..."]) == []


def test_most_similar_pair_comes_first():
    barely_edited = REPORT.replace("harbour", "station")

    found = find_similar_documents([EDITED, REPORT, barely_edited], threshold=0.1)

    assert found[0][:2] == (1, 2)
    assert [score for *_, score in found] == sorted(
        (score for *_, score in found), reverse=True
    )
