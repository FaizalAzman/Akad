"""H3(c): time the row-level (C0-C1) contracts of the Akad-baseline rule pack under an Akad version.

    <python of an Akad environment> scripts/akad_c01.py <batch folder> [repetitions]

Validates the `snapshot` and `restructuring` contracts of tools/akad_baseline (business rules only,
no custom validator) and prints the median validation time, the peak resident memory is not
measured here. It also prints a hash of the clause results, so the two Akad versions can be
compared for identical output on the same contract and data (NFR-01).
"""
from __future__ import annotations

import hashlib
import json
import statistics
import sys
import time
import warnings
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

warnings.filterwarnings("ignore")

import akad  # noqa: E402
from akad.contract_loader import load_contract  # noqa: E402
from akad.engine import validate_dataframe  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS = ROOT / "tools" / "akad_baseline" / "contracts"


def read(folder: Path, name: str) -> pd.DataFrame:
    table = pq.read_table(folder / f"{name}.parquet")
    frame = table.to_pandas()
    for field in table.schema:
        if pa.types.is_date(field.type):
            frame[field.name] = pd.to_datetime(frame[field.name]).astype("datetime64[ns]")
    return frame


def main() -> None:
    folder = Path(sys.argv[1])
    reps = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    frames = {name: read(folder, name) for name in ("snapshot", "restructuring")}
    contracts = {name: load_contract(CONTRACTS / f"{name}.yaml") for name in frames}
    times, digest = [], None
    for rep in range(reps + 1):                       # the first run is a warm-up
        started = time.perf_counter()
        results = {name: validate_dataframe(frames[name], contracts[name]) for name in frames}
        elapsed = time.perf_counter() - started
        if rep:
            times.append(elapsed)
        clauses = sorted(
            (name, c.clause_type, str(c.clause_target), c.status.value, str(c.observed), str(c.message))
            for name, r in results.items() for c in r.clause_results)
        digest = hashlib.sha256(json.dumps(clauses).encode()).hexdigest()
    print(json.dumps({"akad": akad.__version__, "batch": folder.name, "rows": len(frames["snapshot"]),
                      "clauses": len(clauses), "median_s": round(statistics.median(times), 3),
                      "min_s": round(min(times), 3), "max_s": round(max(times), 3),
                      "times_s": [round(t, 4) for t in times], "results_sha256": digest}))


if __name__ == "__main__":
    main()
