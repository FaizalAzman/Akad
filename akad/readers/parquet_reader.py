from __future__ import annotations

from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from akad.models.contract import DatasetSpec
from akad.readers.base import DataReader, DataReadError


def _fs_from_uri(uri: str) -> tuple[pafs.FileSystem, str]:
    fs, rel_path = pafs.FileSystem.from_uri(uri)
    return fs, str(rel_path)


class ParquetReader(DataReader):
    def read_arrow(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | None = None,
    ) -> pa.Table:
        """Read a Parquet file/dataset into a PyArrow Table with optional column pruning and filters."""
        if spec.location is None:
            raise DataReadError("Parquet dataset spec is missing 'location'")
        try:
            fs = None
            target = spec.location
            if "://" in spec.location:
                fs, target = _fs_from_uri(spec.location)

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
            raise DataReadError(f"Cannot read Parquet at '{spec.location}': {exc}") from exc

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
        if spec.location is None:
            raise DataReadError("Parquet dataset spec is missing 'location'")
        try:
            return int(pq.ParquetFile(spec.location).metadata.num_rows)
        except Exception as exc:
            raise DataReadError(f"Cannot read Parquet metadata at '{spec.location}': {exc}") from exc

    def get_last_modified(self, spec: DatasetSpec) -> float:
        if spec.location is None:
            raise DataReadError("Parquet dataset spec is missing 'location'")
        path = Path(spec.location)
        if path.exists():
            if path.is_dir():
                mtimes = [p.stat().st_mtime for p in path.rglob("*.parquet")]
                return max(mtimes) if mtimes else path.stat().st_mtime
            return path.stat().st_mtime
        try:
            fs, rel_path = _fs_from_uri(spec.location)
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
            raise DataReadError(
                f"Cannot determine last-modified time for '{spec.location}': {exc}"
            ) from exc
        raise DataReadError(f"Cannot determine last-modified time for '{spec.location}'")
