"""Runs the contract's ``custom_checks`` (see :mod:`akad.checks`)."""
from __future__ import annotations

import pandas as pd
import pyarrow as pa

from akad.checks import CheckData, run_custom_check
from akad.models.contract import DataContract
from akad.models.result import ClauseResult
from akad.validators.base import Validator


class CustomCheckValidator(Validator):
    """Each ``custom_checks`` entry in contract order. A check that raises or
    returns a malformed result gives an ERROR clause; the others still run."""

    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        reader_last_modified: float | None,
        *,
        table: pa.Table | None = None,
    ) -> list[ClauseResult]:
        if not contract.custom_checks:
            return []
        data = CheckData(df=df, contract=contract, table=table, reader_last_modified=reader_last_modified)
        return [clause for spec in contract.custom_checks for clause in run_custom_check(spec, data)]
