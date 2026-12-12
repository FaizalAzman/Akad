"""Pluggable reader registry for Akad dataset formats."""
from __future__ import annotations

from akad.readers.base import DataReader

_READERS: dict[str, type[DataReader]] = {}


def register_reader(fmt: str, reader_cls: type[DataReader]) -> None:
    """Register a :class:`DataReader` subclass for dataset format *fmt*."""
    key = fmt.strip().lower()
    if not key:
        raise ValueError("Format name must be non-empty")
    _READERS[key] = reader_cls


def unregister_reader(fmt: str) -> None:
    """Remove a registered reader format (useful in tests)."""
    _READERS.pop(fmt.strip().lower(), None)


def get_reader(fmt: str) -> type[DataReader] | None:
    """Look up the registered reader class for *fmt*, or None."""
    return _READERS.get(fmt.strip().lower())


def registered_formats() -> tuple[str, ...]:
    """Return all currently registered dataset format names."""
    return tuple(sorted(_READERS))


def _register_builtins() -> None:
    from akad.readers.iceberg_reader import IcebergReader
    from akad.readers.parquet_reader import ParquetReader
    from akad.readers.sql_reader import SQLReader

    register_reader("parquet", ParquetReader)
    register_reader("sql", SQLReader)
    register_reader("iceberg", IcebergReader)


_register_builtins()
