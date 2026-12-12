"""Akad — Data Contract Framework.

Public API::

    from akad import DataContractValidator, DataContractBreachError
"""
from akad.contract_loader import load_contract
from akad.differ import DiffEntry, DiffSeverity, diff_contracts
from akad.engine import validate, validate_dataframe
from akad.models.contract import DataContract
from akad.models.result import ClauseResult, ClauseStatus, OverallStatus, ValidationResult
from akad.readers.base import DataReader, DataReadError
from akad.readers.registry import get_reader, register_reader, registered_formats, unregister_reader
from akad.sdk import (
    DataContractBreachError,
    DataContractError,
    DataContractEvaluationError,
    DataContractValidator,
)

__all__ = [
    "ClauseResult",
    "ClauseStatus",
    "DataContract",
    "DataContractBreachError",
    "DataContractError",
    "DataContractEvaluationError",
    "DataContractValidator",
    "DataReadError",
    "DataReader",
    "DiffEntry",
    "DiffSeverity",
    "OverallStatus",
    "ValidationResult",
    "__version__",
    "diff_contracts",
    "get_reader",
    "load_contract",
    "register_reader",
    "registered_formats",
    "unregister_reader",
    "validate",
    "validate_dataframe",
]
__version__ = "2.16.0"
