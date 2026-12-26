import pytest
from evaluate_similarity import make_documents, make_rows, precision_recall_f1


def test_scores_match_a_hand_worked_example():
    truth = {(0, 1), (2, 3), (4, 5), (6, 7)}
    found = {(0, 1), (2, 3), (8, 9)}  # 2 correct, 1 wrong, 2 missed

    precision, recall, f1 = precision_recall_f1(found, truth)

    assert precision == pytest.approx(2 / 3)
    assert recall == pytest.approx(1 / 2)
    assert f1 == pytest.approx(4 / 7)


def test_finding_nothing_scores_zero_instead_of_crashing():
    assert precision_recall_f1(set(), {(0, 1)}) == (0.0, 0.0, 0.0)


@pytest.mark.parametrize("make", [make_documents, make_rows])
def test_tuning_and_test_data_are_different_but_repeatable(make):
    assert make(seed=1) == make(seed=1)
    assert make(seed=1) != make(seed=2)
