# Contributing to Akad

Issues and pull requests are welcome. The full guide, including the project
layout and the docs website, is the
[Contributing page](https://faizalazman.github.io/Akad/docs/contributing/)
(source: `website/content/docs/contributing.mdx`). This file is the summary.

By taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md).
Report security problems privately as described in [SECURITY.md](SECURITY.md),
not in a public issue.

## Development setup

Akad supports Python 3.11 to 3.14. You need [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/FaizalAzman/Akad.git
cd Akad
uv sync --all-extras --group lint   # creates .venv from uv.lock
```

## Gates

All three must pass locally before you open a pull request; CI runs them too.

```bash
uv run pytest        # full suite, 85% coverage minimum
uv run ruff check .  # lint, including Bandit security rules
uv run mypy          # type-check (targets Python 3.11)
```

CI also runs the suite on Ubuntu and Windows with Python 3.11 to 3.14, with
the lowest dependency versions `pyproject.toml` allows
(`uv sync --resolution lowest-direct --all-extras`), and with the `iceberg`
and `polars` extras installed. If you change a dependency range, run `uv lock` and commit
`uv.lock`; CI installs with `--locked` and fails if the lock is stale.

CI also runs the PostgreSQL and S3 tests against real servers, and a
performance check on 1M rows (`benchmarks/check_regression.py --check`, Ubuntu
only).

Add tests for every behaviour change: unit tests in `tests/unit/` (in-memory,
no storage or network), Parquet, SQLite, DuckDB and Iceberg tests in
`tests/integration/`, property tests (Hypothesis) in `tests/property/`. The
PostgreSQL and S3 tests skip unless `AKAD_TEST_POSTGRES_URL` or
`AKAD_TEST_S3_ENDPOINT` is set; `HYPOTHESIS_PROFILE=thorough` runs many more
property examples. Details: the Contributing page. Update the docs in `website/content/docs/` and
`README.md` when behaviour, options or output change;
`tests/unit/test_docs_in_sync.py` fails when a command, option, contract key,
clause type or module is missing from them.

## Benchmarks

`benchmarks/bench_contract.py` times a validation on seeded synthetic data (a
21-column financing book over 12 months, plus the tables the SQL rules join
against). It is not part of the test suite; run it by hand before and after a
change that may affect speed or memory:

```bash
uv run python benchmarks/bench_contract.py                         # full contract, 1M rows
uv run python benchmarks/bench_contract.py --rows 10000000 --reps 1
uv run python benchmarks/bench_contract.py --contract schema --mode arrow
```

It prints the median time, rows per second and the peak memory of one
validation (measured in a fresh process). `--contract` picks one section
(`schema`, `quality`, `business_rules`, `sql_rules`, ...) or `full`;
`--data-dir` keeps the generated Parquet files for the next run. Use pandas 3
for numbers comparable with the ones in pull requests.

`benchmarks/check_regression.py --check` (run by the CI `perf` job on Ubuntu)
fails if the `full` contract at 1M rows takes more than 2x the time of
`benchmarks/baseline.json` (relative to a calibration workload on the same
machine) or more than 1.5x its peak memory. After a change that is meant to
cost more, record a new baseline on Ubuntu with `--write-baseline`.

## Issue, branch, pull request

1. Every change starts with a GitHub issue.
2. Work on a branch per issue, named `fix/<n>-<slug>` (bug), `feat/<n>-<slug>`
   (feature) or `chore/<n>-<slug>` (CI, packaging, docs).
3. Open a pull request against `main` that says `Closes #<n>`, fill in the
   template, and wait for CI to pass.

Releases are separate: a release PR bumps the version and adds the
`CHANGELOG.md` section, and the `Release` workflow publishes it. See the
Contributing page for the details.
