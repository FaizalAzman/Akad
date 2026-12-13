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
