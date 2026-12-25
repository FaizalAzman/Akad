"""datacontract-cli adapter.

    <python> tools/dcc/adapter.py --out <results folder> <batch folder> [<batch folder> ...]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
logging.disable(logging.CRITICAL)

import common  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("folders", nargs="+")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name in args.folders:
        folder = Path(name)
        result = common.run_batch(folder)
        (out / f"{folder.name}.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
        print(f"dcc {folder.name}: {result['runtime_s']}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
