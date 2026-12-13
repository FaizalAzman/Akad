from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from akad.errors import ContractLoadError
from akad.models.contract import DataContract, UnknownContractKeyWarning


def load_contract(path: str | Path, *, strict: bool = False) -> DataContract:
    """Load and validate a contract YAML file.

    Raises :class:`akad.ContractLoadError` (a ``ValueError``) if the file is
    missing or unreadable, is not valid YAML, or does not validate; the
    original exception (``FileNotFoundError``, ``yaml.YAMLError``,
    ``pydantic.ValidationError``) is its ``__cause__`` and its message is
    repeated in the error's. When *strict* is True, unknown contract keys
    raise :class:`akad.ContractLoadError` instead of emitting
    :class:`UnknownContractKeyWarning`.
    """
    where = str(path)
    try:
        with Path(path).open(encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
    except FileNotFoundError as exc:
        raise ContractLoadError(f"Contract file not found: {where}", where) from exc
    except OSError as exc:
        raise ContractLoadError(f"Cannot read contract {where}: {exc}", where) from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ContractLoadError(f"Contract {where} is not valid YAML: {exc}", where) from exc
    if not strict:
        return _validate(raw, where)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", UnknownContractKeyWarning)
        contract = _validate(raw, where)
    unknown_msgs = [
        str(w.message) for w in caught if issubclass(w.category, UnknownContractKeyWarning)
    ]
    if unknown_msgs:
        raise ContractLoadError(f"Contract {where} has unknown keys (strict): " + "; ".join(unknown_msgs), where)
    return contract


def _validate(raw: Any, where: str) -> DataContract:
    try:
        return DataContract.model_validate(raw)
    except ValidationError as exc:
        raise ContractLoadError(f"Contract {where} is invalid: {exc}", where) from exc
