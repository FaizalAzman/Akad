"""Reading and writing a batch of the held-out rule set (eight tables) as Parquet files.

A copy of akadbench/batchio.py that takes its tables from heldout/spec/schema.yaml.

Types on disk follow spec/schema.yaml: string, int (64-bit), float (double),
bool, and DATE for both `date` and `month` columns. A NULL is a Parquet null.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

SPEC = Path(__file__).resolve().parent / "spec"
_ARROW = {"string": pa.string(), "int": pa.int64(), "float": pa.float64(), "bool": pa.bool_(),
          "date": pa.date32(), "month": pa.date32()}


def schema() -> dict:
    return yaml.safe_load((SPEC / "schema.yaml").read_text(encoding="utf-8"))["tables"]


TABLES = tuple(schema())


def _arrow_table(frame: pd.DataFrame, columns: dict) -> pa.Table:
    arrays, names = [], []
    for name, spec in columns.items():
        kind = spec["type"]
        col = frame[name]
        if kind in ("date", "month"):
            values = pd.to_datetime(col).dt.date
            values = [None if pd.isna(v) else v for v in values]
        elif kind == "bool":
            values = [None if pd.isna(v) else bool(v) for v in col]
        elif kind == "int":
            values = [None if pd.isna(v) else int(v) for v in col]
        elif kind == "float":
            values = [None if pd.isna(v) else float(v) for v in col]
        else:
            values = [None if pd.isna(v) else str(v) for v in col]
        arrays.append(pa.array(values, type=_ARROW[kind]))
        names.append(name)
    return pa.Table.from_arrays(arrays, names=names)


def write(batch: dict[str, pd.DataFrame], folder: Path, meta: dict | None = None) -> str:
    """Write the eight tables and meta.json; return the SHA-256 of the data files."""
    folder.mkdir(parents=True, exist_ok=True)
    tables = schema()
    digest = hashlib.sha256()
    for name in TABLES:
        path = folder / f"{name}.parquet"
        pq.write_table(_arrow_table(batch[name], tables[name]["columns"]), path, compression="zstd")
        digest.update(path.read_bytes())
    sha = digest.hexdigest()
    (folder / "meta.json").write_text(json.dumps({**(meta or {}), "batch_sha": sha}, indent=1), encoding="utf-8")
    return sha


def read(folder: Path) -> dict[str, pd.DataFrame]:
    """The eight tables as pandas frames; DATE columns become datetime64[ns]."""
    tables = schema()
    out = {}
    for name in TABLES:
        frame = pq.read_table(folder / f"{name}.parquet").to_pandas()
        for column, spec in tables[name]["columns"].items():
            if spec["type"] in ("date", "month"):
                frame[column] = pd.to_datetime(frame[column])
        out[name] = frame
    return out


def meta(folder: Path) -> dict:
    return json.loads((folder / "meta.json").read_text(encoding="utf-8"))
