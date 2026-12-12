from __future__ import annotations

from pathlib import Path

import pandas as pd
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from akad.models.contract import DatasetSpec
from akad.readers.base import DataReader, DataReadError


def _fs_from_uri(uri: str) -> tuple[pafs.FileSystem, str]:
    fs, rel_path = pafs.FileSystem.from_uri(uri)
    return fs, str(rel_path)


class ParquetReader(DataReader):
    def read(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | None = None,
    ) -> pd.DataFrame:
        if spec.location is None:
            raise DataReadError("Parquet dataset spec is missing 'location'")
        try:
            kwargs: dict = {}
            if columns is not None:
                kwargs["columns"] = columns
            if filters is not None:
                kwargs["filters"] = filters
            if "://" in spec.location:
                fs, rel_path = _fs_from_uri(spec.location)
                table = pq.read_table(rel_path, filesystem=fs, **kwargs)
            else:
                table = pq.read_table(spec.location, **kwargs)
            return table.to_pandas()
        except Exception as exc:
            raise DataReadError(f"Cannot read Parquet at '{spec.location}': {exc}") from exc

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
