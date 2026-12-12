from __future__ import annotations

import warnings
from pathlib import Path

import yaml

from akad.models.contract import DataContract, UnknownContractKeyWarning


def load_contract(path: str | Path, *, strict: bool = False) -> DataContract:
    """Load and validate a contract YAML file.

    Raises pydantic.ValidationError with clear messages if the file is invalid.
    When *strict* is True, unknown contract keys raise ValueError instead of
    emitting :class:`UnknownContractKeyWarning`.
    """
    with Path(path).open(encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not strict:
        return DataContract.model_validate(raw)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", UnknownContractKeyWarning)
        contract = DataContract.model_validate(raw)
    unknown_msgs = [
        str(w.message) for w in caught if issubclass(w.category, UnknownContractKeyWarning)
    ]
    if unknown_msgs:
        raise ValueError("; ".join(unknown_msgs))
    return contract
