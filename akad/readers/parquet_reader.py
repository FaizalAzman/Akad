from __future__ import annotations

import posixpath
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.dataset as ds
import pyarrow.fs as pafs
import pyarrow.parquet as pq

from akad.models.contract import DatasetSpec
from akad.policy import current_policy, location_secrets, safe_location, scrub
from akad.readers.base import DataReader, DataReadError, arrow_to_pandas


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


def _open_dataset(location: str) -> ds.Dataset:
    """A pyarrow dataset over *location*: one Parquet file, or a directory of
    them (searched recursively). Directories named ``key=value`` are read as
    hive partitions: ``key`` becomes a column of the dataset, with its type
    inferred from the values (``year=2024`` an integer, ``period=2024-06`` a
    string)."""
    fs = None
    target = location
    if "://" in location:
        fs, target = _fs_from_uri(location)
    return ds.dataset(target, filesystem=fs, format="parquet", partitioning="hive")


# Threads that read file footers; each waits on storage, not on the CPU.
_FOOTER_THREADS = 16


def _describe_root(location: str) -> str:
    """The dataset's location as a prefix of its fragments' normalised paths."""
    root: str = _fs_from_uri(location)[1] if "://" in location else Path(location).as_posix()
    return posixpath.normpath(root) + "/"


class ParquetReader(DataReader):
    """Reads one Parquet file, a directory of Parquet files, or a hive-partitioned
    directory, through ``pyarrow.dataset``."""

    def open_dataset(self, spec: DatasetSpec) -> ds.Dataset:
        """The ``pyarrow.dataset`` over the spec's location, after the security
        policy has allowed it. Only the file list and footers are read."""
        location = _checked_location(spec)
        try:
            return _open_dataset(location)
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None

    def read_schema(self, spec: DatasetSpec) -> tuple[pa.Schema, frozenset[str]]:
        """The dataset's schema as :meth:`read_arrow` would read it, and the
        names of its hive partition columns (the columns no file holds).
        Only the file list and one footer are read, no rows.

        For a directory, the schema is the one ``pyarrow.dataset`` discovers
        (from the first file, plus the partition keys), as for every read."""
        location = _checked_location(spec)
        dataset = self.open_dataset(spec)
        try:
            first = next(iter(dataset.get_fragments()), None)
            in_files = set(first.physical_schema.names) if first is not None else set(dataset.schema.names)
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None
        return dataset.schema, frozenset(n for n in dataset.schema.names if n not in in_files)

    def first_file_schema(self, spec: DatasetSpec, dataset: ds.Dataset) -> pa.Schema:
        """The footer schema of the file that gives *dataset* its schema."""
        location = _checked_location(spec)
        try:
            return next(iter(dataset.get_fragments())).physical_schema
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None

    def read_file_schemas(
        self,
        spec: DatasetSpec,
        dataset: ds.Dataset,
        filters: ds.Expression | None = None,
    ) -> list[tuple[str, pa.Schema]]:
        """The footer schema of each file of *dataset* (from
        :meth:`open_dataset`), with its path below the dataset's location.
        With *filters*, the files whose hive partition cannot match are left
        out. Footers are read concurrently, and pyarrow keeps them for the
        scan that follows on the same *dataset*."""
        location = _checked_location(spec)
        try:
            fragments = list(dataset.get_fragments(filter=filters))
            with ThreadPoolExecutor(max_workers=_FOOTER_THREADS) as pool:
                schemas = list(pool.map(lambda f: f.physical_schema, fragments))
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None
        root = _describe_root(location)
        return [(posixpath.normpath(f.path).removeprefix(root), s) for f, s in zip(fragments, schemas, strict=True)]

    def read_arrow(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | ds.Expression | None = None,
        dataset: ds.Dataset | None = None,
    ) -> pa.Table:
        """Read the dataset into a PyArrow Table, with optional column pruning and
        filters: pyarrow's DNF filter list (e.g. ``[("period", "=", "2024-06")]``)
        or a ``pyarrow.dataset`` expression. Both are applied while scanning, so
        row groups and partitions that cannot match are skipped.

        Partition columns count as columns of the dataset for both. *dataset*
        reuses a dataset from :meth:`open_dataset` for the same spec."""
        location = _checked_location(spec)
        try:
            if dataset is None:
                dataset = _open_dataset(location)
            selected_cols = columns
            if selected_cols is not None:
                # Intersect with the dataset's schema (partition columns included)
                # so missing columns are reported by SchemaValidator instead of
                # failing inside PyArrow.
                names = dataset.schema.names
                available = set(names)
                selected_cols = [c for c in selected_cols if c in available]
                if not selected_cols and names:
                    # Preserve accurate row count / non-empty frame even when all target columns are missing.
                    selected_cols = [names[0]]
            if isinstance(filters, ds.Expression):
                expression = filters
            else:
                expression = pq.filters_to_expression(filters) if filters else None
            return dataset.to_table(columns=selected_cols, filter=expression)
        except Exception as exc:
            shown, detail = _describe(location, exc)
            raise DataReadError(f"Cannot read Parquet at '{shown}': {detail}") from None

    def read(
        self,
        spec: DatasetSpec,
        *,
        columns: list[str] | None = None,
        filters: list | ds.Expression | None = None,
    ) -> pd.DataFrame:
        """Read the dataset into pandas. Integer and boolean columns become
        nullable dtypes (``Int64``, ``boolean``), so a null never turns an
        integer column into floats (see :func:`akad.readers.base.arrow_to_pandas`)."""
        return arrow_to_pandas(self.read_arrow(spec, columns=columns, filters=filters))

    def read_metadata_row_count(self, spec: DatasetSpec) -> int:
        """Total row count from the Parquet footers, without loading column data."""
        location = _checked_location(spec)
        try:
            return int(_open_dataset(location).count_rows())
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
