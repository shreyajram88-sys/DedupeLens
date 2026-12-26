"""Find files and rows that are almost, but not exactly, the same.

Results are for a person to review. Nothing here can change or remove a file.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SimilarPair:
    kind: str  # "document", "row", "photo" or "related" (documents on the same topic)
    left: str  # A file path, plus "#row=N" for a CSV row
    right: str
    score: float  # 0 = nothing in common, 1 = the same after tidying up
    method: str
    # Shown on screen only. Rows may be personal, so they are not saved.
    left_text: str = ""
    right_text: str = ""
