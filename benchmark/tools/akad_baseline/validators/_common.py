"""Set-up code shared by the custom validators: result building and money rounding (S7)."""
from __future__ import annotations

import numpy as np
import pandas as pd

from akad.models.result import ClauseResult, ClauseStatus


def verdict(name: str, n: int) -> list[ClauseResult]:
    n = int(n)
    return [ClauseResult.check(
        name, name.replace("_", "-"), n == 0,
        expected="0 violating keys", observed=f"{n} violating key(s)",
        fail_message=f"{name} violated by {n} key(s)")]


def failure(name: str, exc: Exception) -> list[ClauseResult]:
    return [ClauseResult(
        clause_type=name, clause_target=name.replace("_", "-"), status=ClauseStatus.ERROR,
        expected="validator to complete", observed="validator raised exception", message=str(exc))]


def units(s: pd.Series) -> np.ndarray:
    """Money as integer units of 1e-5 (exact for 2 dp values, keeps sub-cent noise visible)."""
    x = pd.to_numeric(s, errors="coerce").fillna(0).to_numpy(dtype="float64")
    return np.rint(x * 1e5).astype("int64")


def cents(t):
    """Total in units -> whole cents, half away from zero."""
    return np.sign(t) * ((np.abs(t) + 500) // 1000)


def pct1(t):
    """1% of a total in units -> whole cents, half away from zero."""
    return np.sign(t) * ((np.abs(t) + 50000) // 100000)


def usum(df: pd.DataFrame, by: list[str], col: str, mask=None) -> pd.Series:
    d = df if mask is None else df[mask]
    keys = [d[b].astype("float64") if b == "stage" else d[b] for b in by]
    return pd.Series(units(d[col]), index=d.index).groupby(keys).sum()


def table(*series: pd.Series) -> pd.DataFrame:
    t = pd.concat(list(series), axis=1, keys=range(len(series))).fillna(0)
    return t.astype("int64")
