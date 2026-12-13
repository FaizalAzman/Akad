"""Apache Iceberg reader (requires optional ``pyiceberg`` dependency)."""
from __future__ import annotations

from typing import Any

import pandas as pd

from akad.models.contract import DatasetSpec
from akad.policy import catalog_secrets, current_policy, scrub
from akad.readers.base import DataReader, DataReadError, arrow_to_pandas


def _load_iceberg_table(spec: DatasetSpec) -> Any:
    # Checked before anything is imported or connected: catalog properties can
    # name classes for pyiceberg to import and hosts to send credentials to.
    current_policy().check_catalog_properties(spec.catalog_properties)
    try:
        from pyiceberg.catalog import load_catalog
    except ImportError as exc:
        raise DataReadError(
            "Iceberg datasets require pyiceberg: pip install 'akad-framework[iceberg]'"
        ) from exc

    if not spec.table_name:
        raise DataReadError("Iceberg dataset spec is missing 'table_name'")
    catalog_name = spec.catalog_name or "default"
    props = dict(spec.catalog_properties or {})
    catalog = load_catalog(catalog_name, **props)
    return catalog.load_table(spec.table_name)


class IcebergReader(DataReader):
    """Reads Apache Iceberg tables via ``pyiceberg`` with snapshot metadata freshness."""

    def read(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
    ) -> pd.DataFrame:
        try:
            table = _load_iceberg_table(spec)
            scan_kwargs: dict[str, Any] = {}
            if columns is not None:
                scan_kwargs["selected_fields"] = tuple(columns)
            scan = table.scan(**scan_kwargs)
            df: pd.DataFrame = arrow_to_pandas(scan.to_arrow())
            return df
        except DataReadError:
            raise
        except Exception as exc:
            detail = scrub(str(exc), catalog_secrets(spec.catalog_properties))
            raise DataReadError(f"Cannot read Iceberg table '{spec.table_name}': {detail}") from None

    def read_schema(self, spec: DatasetSpec) -> Any:
        """The table's current Iceberg schema (``pyiceberg.schema.Schema``),
        from the catalog and table metadata only: no data file is read. The
        operator's security policy applies as for :meth:`read`."""
        try:
            return _load_iceberg_table(spec).schema()
        except DataReadError:
            raise
        except Exception as exc:
            detail = scrub(str(exc), catalog_secrets(spec.catalog_properties))
            raise DataReadError(f"Cannot read the schema of Iceberg table '{spec.table_name}': {detail}") from None

    def get_last_modified(self, spec: DatasetSpec) -> float:
        try:
            table = _load_iceberg_table(spec)
            snap = table.current_snapshot()
            if snap is None or getattr(snap, "timestamp_ms", None) is None:
                raise DataReadError(f"Iceberg table '{spec.table_name}' has no snapshots")
            return float(snap.timestamp_ms) / 1000.0
        except DataReadError:
            raise
        except Exception as exc:
            detail = scrub(str(exc), catalog_secrets(spec.catalog_properties))
            raise DataReadError(
                f"Cannot determine last-modified time for Iceberg table '{spec.table_name}': {detail}"
            ) from None
