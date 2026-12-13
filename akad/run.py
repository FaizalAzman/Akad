"""Identity of a validation run, and the structured fields of Akad's log records.

The engine starts a :class:`Run` when :func:`akad.validate` or
:func:`akad.validate_dataframe` is called. Its ``run_id`` and start time go
into the result and into every log record of the run, through ``extra=``::

    record.akad_run_id    # "3f2a..." (32 hex characters)
    record.akad_contract  # contract name

The keys carry an ``akad_`` prefix so they never clash with the attributes
of :class:`logging.LogRecord`. Some records add more ``akad_*`` fields; see
the "Result format" docs page.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


def log_fields(run_id: str | None, contract: str, **fields: Any) -> dict[str, Any]:
    """The ``extra=`` dict of an Akad log record: ``akad_run_id``,
    ``akad_contract`` and each of *fields* as ``akad_<name>``."""
    return {"akad_run_id": run_id, "akad_contract": contract, **{f"akad_{k}": v for k, v in fields.items()}}


@dataclass(frozen=True)
class Run:
    """One validation run: its id, contract and start time."""

    run_id:      str
    contract:    str
    started_at:  datetime                                   # wall clock, UTC
    _t0:         float = field(default_factory=time.perf_counter, repr=False)

    @classmethod
    def start(cls, contract: str, started_at: datetime | None = None) -> Run:
        return cls(run_id=uuid.uuid4().hex, contract=contract, started_at=started_at or datetime.now(UTC))

    def elapsed_ms(self) -> float:
        """Milliseconds since the run started, to two decimals."""
        return round((time.perf_counter() - self._t0) * 1000.0, 2)
