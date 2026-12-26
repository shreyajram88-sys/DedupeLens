import pytest

from dedupelens.metrics import deduplication_ratio


@pytest.mark.parametrize(
    ("total", "reclaimable", "expected"),
    [(300, 200, 3.0), (150, 50, 1.5), (100, 0, 1.0), (0, 0, 1.0)],
)
def test_ratio_is_total_size_divided_by_unique_size(total, reclaimable, expected):
    assert deduplication_ratio(total, reclaimable) == expected
