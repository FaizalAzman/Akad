from __future__ import annotations

from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from akad.models.contract import DatasetSpec
from akad.policy import current_policy, location_secrets, safe_location, scrub
from akad.readers.base import DataReader, DataReadError


def _fs_from_uri(uri: str) -> tuple[pafs.FileSystem, str]:
    fs, rel_path = pafs.FileSystem.from_uri(uri)
    return fs, str(rel_path)


def _checked_location(spec: DatasetSpec) -> str:
    """The spec's location, after the operator's security policy has allowed it."""
    if spec.location is None:
        raise DataReadError("Parquet dataset spec is missing 'location'")
    current_policy().check_location(spec.location)
    return spec.location


def _describe(location: str, exc: Exception) -> tuple[str, str]:
    """Location and exception text for an error message, with URI credentials
    and option values replaced by ``[REDACTED]``."""
    shown = safe_location(location)
    detail = str(exc).replace(location, shown) if "://" in location else str(exc)
    return shown, scrub(detail, location_secrets(location))


class ParquetReader(DataReader):
    def read_arrow(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | None = None,
    ) -> pa.Table:
        """Read a Parquet file/dataset into a PyArrow Table with optional column pruning and filters."""
        location = _checked_location(spec)
        try:
            fs = None
            target = location
            if "://" in location:
                fs, target = _fs_from_uri(location)

            selected_cols = columns
            if selected_cols is not None:
                # Intersect with actual file schema so missing columns are reported
                # by SchemaValidator instead of failing inside PyArrow.
                schema = pq.read_schema(target, filesystem=fs)
                available = set(schema.names)
                selected_cols = [c for c in selected_cols if c in available]
                if not selected_cols and schema.names:
                    # Preserve accurate row count / non-empty frame even when all target columns are missing.
                    selected_cols = [schema.names[0]]

            kwargs: dict = {}
            if selected_cols is not None:
                kwargs["columns"] = selected_cols
            if filters is not None:
                kwargs["filters"] = filters
            if fs is not None:
                kwargs["filesystem"] = fs
            return pq.read_table(target, **kwargs)
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None

    def read(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | None = None,
    ) -> pd.DataFrame:
        return self.read_arrow(spec, columns=columns, filters=filters).to_pandas()

    def read_metadata_row_count(self, spec: DatasetSpec) -> int:
        """Read total row count from Parquet footer metadata without loading column data."""
        location = _checked_location(spec)
        try:
            return int(pq.ParquetFile(location).metadata.num_rows)
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet metadata at '{shown}': {detail}") from None

    def get_last_modified(self, spec: DatasetSpec) -> float:
        location = _checked_location(spec)
        path = Path(location)
        if path.exists():
            if path.is_dir():
                mtimes = [p.stat().st_mtime for p in path.rglob("*.parquet")]
                return max(mtimes) if mtimes else path.stat().st_mtime
            return path.stat().st_mtime
        try:
            fs, rel_path = _fs_from_uri(location)
            info = fs.get_file_info(rel_path)
            if info.type == pafs.FileType.Directory:
                entries = fs.get_file_info(pafs.FileSelector(rel_path, recursive=True))
                mtimes = [
                    e.mtime_ns / 1e9 for e in entries
                    if e.type == pafs.FileType.File and e.mtime_ns is not None
                ]
                if mtimes:
                    return max(mtimes)
            if info.mtime_ns is not None:
                return float(info.mtime_ns) / 1e9
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot determine last-modified time for '{shown}': {detail}") from None
        raise DataReadError(f"Cannot determine last-modified time for '{safe_location(location)}'")
