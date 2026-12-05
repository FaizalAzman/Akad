from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import pandas as pd

from akad.models.contract import DataContract
from akad.models.result import ClauseResult

if TYPE_CHECKING:
    from akad.rules.context import RuleContext


class Validator(ABC):
    @abstractmethod
    def validate(
        self,
        df: pd.DataFrame,
        contract: DataContract,
        reader_last_modified: float | None,
    ) -> list[ClauseResult]:
        """Evaluate clauses. Never raise — catch internally and return ERROR ClauseResult."""
        ...


class ContextValidator(ABC):
    """A validator for rules that span rows, datasets or months.

    It receives the whole :class:`~akad.rules.context.RuleContext` (every
    declared dataset) instead of the primary DataFrame.
    """

    @abstractmethod
    def validate(self, ctx: RuleContext, contract: DataContract) -> list[ClauseResult]:
        """Evaluate clauses. Never raise: a rule that cannot run gives an ERROR ClauseResult."""
        ...
