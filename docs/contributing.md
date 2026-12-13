# Contributing

Issues and pull requests are welcome.

## Development setup

```bash
git clone https://github.com/FaizalAzman/Akad.git
cd Akad

pip install uv
uv sync --all-extras

uv run pytest
```

## Before submitting a change

```bash
uv run pytest                # full suite must pass
uv sync --group lint
uv run ruff check .          # lint
uv run mypy                  # type-check
```

All three run automatically on every push/PR via CI — a PR won't merge cleanly if any of them fail. Please keep new functionality covered by tests — the project maintains ~95% coverage (enforced at >=85% in CI). Unit tests live in `tests/unit/` and should not touch real storage or the network (use `validate_dataframe()`). Integration tests in `tests/integration/` exercise real Parquet/SQLite/DuckDB runs.

## Issues, branches and releases

Each change starts as a GitHub issue and gets its own branch (`fix/<n>-…`, `feat/<n>-…`, `chore/<n>-…`) and a pull request that closes it.

A pull request that changes the package also releases it. In the same PR:

1. bump `version` in `pyproject.toml` and `__version__` in `akad/__init__.py` (patch for fixes, minor for features, major for breaking changes);
2. run `uv lock` so `uv.lock` carries the new version;
3. add a `## [x.y.z] - YYYY-MM-DD` section at the top of `CHANGELOG.md`;
4. update the version in the README footer.

`tests/unit/test_release_consistency.py` fails if any of these disagree. When the PR is merged, the `Release` workflow (`.github/workflows/publish.yml`) sees that `v<version>` is not tagged yet. It runs the tests, publishes to PyPI, then creates the tag and a GitHub release whose notes are the changelog section. Merges that don't bump the version (docs, CI) release nothing.

## Project structure

```
akad/
├── akad/                   # Core package — install this on Airflow/Glue workers
│   ├── models/             # Contract and result Pydantic models
│   ├── readers/            # ParquetReader (local/S3), SQLReader, IcebergReader, pluggable registry
│   ├── rules/              # Whitelist AST expression compiler & DuckDB rule context
│   ├── validators/         # Schema, Freshness, Volume, Quality, Business, Row, Aggregate, Reconciliation, Temporal, Transition
│   ├── engine.py           # Orchestrates readers + validators + column pruning
│   ├── sdk.py              # DataContractValidator — main public API
│   ├── profiler.py         # akad infer — dataset profiling, starter contract generation
│   ├── differ.py           # akad diff — breaking change detection
│   ├── trace.py            # akad trace — regulatory traceability matrix
│   ├── secrets.py          # ${ENV_VAR} interpolation & result redaction
│   ├── metrics.py          # Lightweight operational counters
│   └── cli.py              # akad CLI
├── tests/
│   ├── unit/               # Validator, engine, CLI, SDK unit tests
│   ├── integration/        # Multi-table/multi-month & Parquet integration tests
│   └── fixtures/           # Sample contract YAML & golden JSON files
├── contracts/              # Example contracts
├── .github/workflows/      # CI (multi-OS/Python matrix + coverage gate), docs deploy, PyPI publish
└── pyproject.toml
```

See the [Changelog](https://github.com/FaizalAzman/Akad/blob/main/CHANGELOG.md) for release history.

## License

[MIT](https://github.com/FaizalAzman/Akad/blob/main/LICENSE) © Faizal Azman
