"""Exact comparison of a share of rows with a percentage limit.

``7 / 100 * 100`` is ``7.000000000000001`` in floating point, so a float
comparison fails a limit of exactly 7%. These helpers compare in exact
rational arithmetic instead: ``part * 100 <= limit * whole``. The limit is
read as the decimal the contract writes (``7.1`` is 71/10, not the nearest
binary float), so a share that equals the limit always passes.
"""
from __future__ import annotations

import math
from fractions import Fraction


def _limit(limit: float) -> Fraction:
    # repr() gives the shortest decimal that reads back as the same float:
    # the number as written in the contract.
    return Fraction(repr(float(limit)))


def within_percentage(part: int, whole: int, limit: float) -> bool:
    """True if *part* is at most *limit* percent of *whole*, exactly.

    A *whole* of 0 makes any positive *part* an unbounded percentage, which
    only an infinite limit allows. A NaN limit allows nothing."""
    if math.isnan(limit):
        return False
    if math.isinf(limit):
        return limit > 0 or part <= 0
    if whole == 0:
        return part <= 0 and limit >= 0
    return Fraction(int(part) * 100, int(whole)) <= _limit(limit)


def within_violation_limit(
    violations: int, total: int, max_violations: int | None, max_violation_percentage: float | None,
) -> bool:
    """True if *violations* of *total* rows are within a check's violation
    limit: at most *max_violations* rows, or at most *max_violation_percentage*
    percent of *total* (exactly, see :func:`within_percentage`). With neither
    limit set, only 0 violations pass."""
    if max_violations is not None:
        return violations <= max_violations
    if max_violation_percentage is not None:
        return within_percentage(violations, total, max_violation_percentage)
    return violations == 0


def limit_text(max_violations: int | None, max_violation_percentage: float | None) -> str:
    """A violation limit for a message: ``5 row(s)`` or ``0.5% of the rows``."""
    if max_violations is not None:
        return f"{max_violations} row(s)"
    return f"{max_violation_percentage}% of the rows"


def limit_observed(violations: int, total: int) -> dict[str, int | float]:
    """The keys a check with a violation limit adds to its ``observed``."""
    return {
        "violating_rows": int(violations),
        "total_rows": int(total),
        "percentage": reported(percentage(violations, total)),
    }


def percentage(part: int, whole: int) -> float:
    """*part* as a percentage of *whole*, for display only (never compare it)."""
    if whole == 0:
        return 0.0 if part == 0 else math.inf
    return part / whole * 100


REPORT_DIGITS = 6
"""Decimal places of the derived numbers in a result's ``observed`` (percentages,
ages): enough for any display, without float noise such as ``7.000000000000001``."""


def reported(value: float) -> float:
    """*value* rounded to :data:`REPORT_DIGITS` places for a result's ``observed``
    (infinity stays infinity)."""
    return round(float(value), REPORT_DIGITS)
