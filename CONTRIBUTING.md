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
extra installed. If you change a dependency range, run `uv lock` and commit
`uv.lock`; CI installs with `--locked` and fails if the lock is stale.

Add tests for every behaviour change: unit tests in `tests/unit/` (in-memory,
no storage or network), Parquet, SQLite, DuckDB and Iceberg tests in
`tests/integration/`. Update the docs in `website/content/docs/` and
`README.md` when behaviour, options or output change.

## Issue, branch, pull request

1. Every change starts with a GitHub issue.
2. Work on a branch per issue, named `fix/<n>-<slug>` (bug), `feat/<n>-<slug>`
   (feature) or `chore/<n>-<slug>` (CI, packaging, docs).
3. Open a pull request against `main` that says `Closes #<n>`, fill in the
   template, and wait for CI to pass.

Releases are separate: a release PR bumps the version and adds the
`CHANGELOG.md` section, and the `Release` workflow publishes it. See the
Contributing page for the details.
