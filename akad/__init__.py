"""Akad — Data Contract Framework.

Public API::

    from akad import DataContractValidator, DataContractBreachError

Every name in ``__all__`` is public; anything else may change without notice.
"""
from akad.checks import (
    CheckData,
    CheckParams,
    CustomCheck,
    register_check,
    registered_checks,
    unregister_check,
)
from akad.compat import check_compatibility
from akad.contract_loader import load_contract
from akad.differ import DiffEntry, DiffSeverity, diff_contracts
from akad.engine import validate, validate_dataframe
from akad.errors import AkadError, ContractLoadError
from akad.models.contract import DataContract, DatasetSpec, UnknownContractKeyWarning
from akad.models.result import (
    RESULT_SCHEMA_VERSION,
    ClauseResult,
    ClauseStatus,
    OverallStatus,
    ValidationResult,
)
from akad.policy import SecurityPolicy, SecurityPolicyError
from akad.readers.base import DataReader, DataReadError
from akad.readers.registry import get_reader, register_reader, registered_formats, unregister_reader
from akad.rules.context import RuleLimits
from akad.sdk import (
    DataContractBreachError,
    DataContractError,
    DataContractEvaluationError,
    DataContractValidator,
)
from akad.secrets import redact_result
from akad.validators.base import ContextValidator, Validator

__all__ = [
    "RESULT_SCHEMA_VERSION",
    "AkadError",
    "CheckData",
    "CheckParams",
    "ClauseResult",
    "ClauseStatus",
    "ContextValidator",
    "ContractLoadError",
    "CustomCheck",
    "DataContract",
    "DataContractBreachError",
    "DataContractError",
    "DataContractEvaluationError",
    "DataContractValidator",
    "DataReadError",
    "DataReader",
    "DatasetSpec",
    "DiffEntry",
    "DiffSeverity",
    "OverallStatus",
    "RuleLimits",
    "SecurityPolicy",
    "SecurityPolicyError",
    "UnknownContractKeyWarning",
    "ValidationResult",
    "Validator",
    "__version__",
    "check_compatibility",
    "diff_contracts",
    "get_reader",
    "load_contract",
    "redact_result",
    "register_check",
    "register_reader",
    "registered_checks",
    "registered_formats",
    "unregister_check",
    "unregister_reader",
    "validate",
    "validate_dataframe",
]
__version__ = "3.4.0"
