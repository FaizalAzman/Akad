"""Akad's exception base classes.

Every exception Akad raises on purpose derives from :class:`AkadError`, so
one ``except AkadError`` catches them all:

- :class:`ContractLoadError`: :func:`akad.load_contract` could not load a contract;
- :class:`akad.DataReadError` and its subclass :class:`akad.SecurityPolicyError`
  (messages start with ``Refused by the security policy``);
- :class:`akad.DataContractError` and its subclasses, raised for gating;
- ``akad.rules.context.RuleEvaluationError``, ``akad.rules.expr.ExpressionError`` and
  ``akad.rules.grain.PeriodParseError``.

Akad does not wrap errors from user code (custom validators, readers,
callbacks); they keep their own types.
"""
from __future__ import annotations


class AkadError(Exception):
    """Base class of every exception Akad raises on purpose."""


class ContractLoadError(AkadError, ValueError):
    """A contract file could not be loaded: it is missing or unreadable, is not
    valid YAML, or does not validate (also unknown keys under ``strict=True``).

    The original exception (``FileNotFoundError``, ``yaml.YAMLError``,
    ``pydantic.ValidationError`` ...) is the ``__cause__``. The message names
    the contract path and, except for a missing file, repeats the original
    message. *path* is the contract path.

    Subclasses :class:`ValueError`, so ``except ValueError`` around
    ``load_contract`` keeps working. ``except ValidationError`` or
    ``except FileNotFoundError`` no longer matches: catch this class instead.
    """

    def __init__(self, message: str, path: str | None = None):
        super().__init__(message)
        self.path = path
