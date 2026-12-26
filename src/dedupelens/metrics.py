"""Calculations shared by the command line and, later, the web dashboard."""


def deduplication_ratio(total_bytes: int, reclaimable_bytes: int) -> float:
    """Return total size / unique size. 1.0 means nothing is duplicated."""
    unique_bytes = total_bytes - reclaimable_bytes
    if unique_bytes <= 0:
        return 1.0  # An empty scan would otherwise divide by zero.
    return total_bytes / unique_bytes
