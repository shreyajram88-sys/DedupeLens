import pytest

from dedupelens.similarity.records import (
    Table,
    candidate_pairs,
    find_similar_in_tables,
    find_similar_rows,
)

HEADER = ["id", "name", "email", "city"]


def pairs(rows, header=HEADER):
    return [(left, right) for left, right, _ in find_similar_rows(header, rows)]


@pytest.mark.parametrize(
    "variant",
    [
        ["7", "Jon Doe", "john.doe@mail.com", "London"],  # typing mistake
        ["7", "DOE, John", "john.doe@mail.com", " london "],  # order and format
        ["7", "John Doe", "", "London"],  # missing value
    ],
)
def test_finds_variants_of_the_same_person(variant):
    original = ["1", "John Doe", "john.doe@mail.com", "London"]
    other = ["2", "Priya Shah", "priya.shah@mail.com", "Mumbai"]

    assert pairs([original, other, variant]) == [(0, 2)]


def test_different_people_in_the_same_city_do_not_match():
    rows = [
        ["1", "John Doe", "john.doe@mail.com", "London"],
        ["2", "Sarah Okafor", "s.okafor@mail.com", "London"],
    ]

    assert pairs(rows) == []


def test_rows_that_are_mostly_blank_do_not_match():
    rows = [["1", "", "", "London"], ["2", "", "", "London"]]

    assert pairs(rows) == []


def test_short_rows_are_treated_as_having_blank_cells():
    rows = [["1", "John Doe", "john.doe@mail.com"], ["2", "Jon Doe", "john.doe@mail.com"]]

    assert pairs(rows) == [(0, 1)]


def test_common_values_do_not_cause_every_row_to_be_compared():
    # 2,000 rows have about 2 million possible pairs. All share one city.
    rows = [{"name": f"name{n // 2}", "city": "london"} for n in range(2_000)]

    found = candidate_pairs(rows).tolist()

    assert len(found) == 1_000
    assert [0, 1] in found


def test_a_shared_city_counts_less_than_a_shared_email():
    header = ["email", "city"]
    people = [[f"person{n}@mail.com", ["London", "Paris"][n % 2]] for n in range(40)]
    same_email = [["zoe.quinn@web.org", "London"], ["zoe.quinn@web.org", "Paris"]]
    same_city = [["bob@alpha.net", "Paris"], ["ivy@alpha.net", "Paris"]]

    found = find_similar_rows(header, people + same_email + same_city, threshold=0)
    scores = {(left, right): score for left, right, score in found}

    assert scores[(40, 41)] > scores[(42, 43)]


# --- People in the same household --------------------------------------------

PEOPLE = ["name", "email", "phone", "city"]
JANE = ["Jane Doe", "jane.doe7@mail.com", "01234 567890", "Leeds"]


def test_relatives_who_share_a_phone_and_city_do_not_match():
    relatives = [
        ["Mark Doe", "mark.doe7@mail.com", "01234 567890", "Leeds"],
        ["Emma Doe", "emma.doe7@mail.com", "01234 567890", "Leeds"],
    ]

    assert pairs([JANE, *relatives], PEOPLE) == []


def test_relatives_do_not_match_when_the_table_has_no_email():
    header = ["name", "phone", "city"]
    others = [[f"Person{n} Smith{n}", f"0777 {n:06}", "York"] for n in range(20)]
    family = [["Jane Doe", "01234 567890", "Leeds"], ["Mark Doe", "01234 567890", "Leeds"]]

    assert (20, 21) not in pairs(others + family, header)


@pytest.mark.parametrize("name", ["J. Doe", "DOE, Jane", "Jaen Doe", "Janey Doe"])
def test_other_ways_of_writing_a_name_still_match(name):
    assert pairs([JANE, [name, *JANE[1:]]], PEOPLE) == [(0, 1)]


def test_a_nickname_still_matches_when_everything_else_agrees():
    robert = ["Robert Hall", "r.hall@mail.com", "01234 567890", "Leeds"]

    assert pairs([robert, ["Bob Hall", *robert[1:]]], PEOPLE) == [(0, 1)]


# --- Several files -----------------------------------------------------------


def test_matches_rows_across_files_with_different_column_orders():
    customers = Table(["id", "Name", "Email"], [["1", "John Doe", "john.doe@mail.com"]])
    leads = Table(
        ["E-mail", "email", "ID", "name", "source"],
        [
            ["", "p.shah@mail.com", "1", "Priya Shah", "web"],
            ["", "john.doe@mail.com", "2", "Jon Doe", "web"],
        ],
    )

    found = find_similar_in_tables([customers, leads])

    assert [(left, right) for left, right, _ in found] == [((0, 0), (1, 1))]


def test_one_shared_column_is_not_enough_to_match_across_files():
    people = Table(["name", "city"], [["John Doe", "London"]])
    offices = Table(["city", "rent"], [["London", "5000"]])

    assert find_similar_in_tables([people, offices]) == []


def test_columns_without_a_heading_are_not_mixed_up_between_files():
    first = Table(["", ""], [["John Doe", "London"]])
    second = Table(["", ""], [["John Doe", "London"]])

    assert find_similar_in_tables([first, second]) == []
