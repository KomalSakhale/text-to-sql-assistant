"""Scoring: does a result contain the reference answer?

Rows are compared, not SQL, because different SQL can be correct. Column names, column
order and extra columns are ignored. Extra or missing rows are wrong.
"""

import re
from collections import Counter
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

Rows = Sequence[Sequence[Any]]

MIDNIGHT = re.compile(r"^(\d{4}-\d{2}-\d{2})T00:00:00(\+00:00)?$")


def normalise(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        # Rounds halves up, as PostgreSQL does, in case only one side was rounded in SQL.
        return Decimal(str(value)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    # A date and the same date as a timestamp at midnight are the same answer.
    return MIDNIGHT.sub(r"\1", str(value).strip())


def same_answer(reference: Rows, actual: Rows, *, ordered: bool) -> bool:
    """True if some choice of columns in `actual` gives exactly the reference rows."""
    if len(reference) != len(actual):
        return False
    if not reference:
        return True

    # As columns, which makes it cheap to find candidates for each reference column.
    wanted = [[normalise(value) for value in column] for column in zip(*reference, strict=True)]
    offered = [[normalise(value) for value in column] for column in zip(*actual, strict=True)]
    candidates = [
        [i for i, column in enumerate(offered) if Counter(column) == Counter(target)]
        for target in wanted
    ]

    def rows_match(chosen: list[int]) -> bool:
        left = list(zip(*wanted, strict=True))
        right = list(zip(*(offered[i] for i in chosen), strict=True))
        return left == right if ordered else Counter(left) == Counter(right)

    def search(chosen: list[int]) -> bool:
        if len(chosen) == len(wanted):
            return rows_match(chosen)
        return any(search([*chosen, i]) for i in candidates[len(chosen)] if i not in chosen)

    return search([])
