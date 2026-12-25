# Regulatory-invariant benchmark

A fault-injection benchmark for regulatory business rules in data-quality tools.
It holds 46 rules (RI-01 to RI-46) taken from Bank Negara Malaysia and MFRS 9
reporting requirements, a generator of synthetic Islamic-financing books, nine
classes of injected faults, an oracle written in plain pandas, and one rule set
per tool: Akad, dbt, Great Expectations and Pandera.

A second part, the authoring experiment, measures how the rule sets come about:
75 further rule sets, each written by an isolated AI coding session, are scored
as first drafts and as final versions. They cover the headline rules under four
conditions, 23 held-out rules from another regulator, the rules outside the
headline set, and two further tools (dbt-expectations and datacontract-cli).

It was built for an MSc project (Multimedia University, 2026). The stored
results are those of the project report, measured on Akad 3.4.0 (tag `v3.4.0`).
Earlier development rounds of the Akad rule set are kept at tag `benchmark-v1`;
`DEVIATIONS.md` records every change.

## What is here

| Path | Content |
|---|---|
| `spec/` | The rules (`rules.yaml`), table schemas, shared semantics, worked examples, and the instructions every rule-set author received (`IMPLEMENTER.md`) |
| `akadbench/` | Generator (`gen.py`), fault operators (`inject.py`), oracle (`oracle.py`), harness, scoring, timing, and the scripts that write the report tables |
| `tools/<tool>/` | The rule set and adapter of each tool, with the author's notes (`NOTES.md`) |
| `heldout/` | The 23 held-out rules: selection script, specification, examples, oracle, test batches (generated) |
| `sessions/` | The authoring experiment: protocol, session kit, the briefs, the cause of every wrong draft rule (`causes.csv`), and every draft and final rule set (`store.zip`) |
| `freeze/` | Hash manifests taken at each freeze point (F1 specification, F2 benchmark, F3 baselines, F4 Akad, F5 and F6 authoring experiment) |
| `runs/results/` | Raw result of every tool on every batch (JSON) |
| `runs/gate_results/` | Conformance-gate results |
| `runs/sessions/` | Verdict of every stored draft and final rule set at every check point |
| `runs/tables/` | Scored tables, timing and memory measurements, compatibility re-runs |
| `scripts/` | Freeze, checks, timing and re-run scripts |
| `DEVIATIONS.md` | Every change made after a freeze point, and what was found later |

Not stored, because they are generated again byte for byte from fixed seeds
(the `batch_sha` values in `freeze/F2-bench.json` prove it): the 159 benchmark
batches (`runs/batches`, about 500 MB), the gate books (`runs/gate`) and the
scaling books (`runs/scaling`). Virtual environments are not stored either, nor are
the trial sessions and the transcripts of the authoring sessions.

## How the rule sets were written

Each rule set in `tools/` was written by a separate AI coding-assistant session
from `spec/` and `spec/IMPLEMENTER.md`. A session was told not to read the oracle,
the other rule sets or any result; this was an instruction, not an access right.
A rule set had to pass the conformance gate
(the worked examples of the specification) before it was run on the benchmark.
The project report discusses what this means for the results.

The sessions of the authoring experiment (`sessions/`) were isolated by the
permission system: reads outside the session's own folder and the installed
source of its tool were refused. `sessions/PROTOCOL.md` gives the design, the
expectations stated before the counted sessions, and the log of changes.

## Reproduce

Measured on Windows 11, Python 3.12.10, uv 0.13. Peak-memory measurement uses
Windows job objects and runs on Windows only; everything else is portable.

```
uv sync                                            # benchmark environment (dbt, GX, Pandera, DuckDB)

# Akad from the public tag v3.4.0 of this repository (tools/akad/tool.yaml names the interpreter).
git -C .. archive --format=tar --prefix=benchmark/vendor/akad-3.4.0/ v3.4.0 | tar -x -C ..
uv venv vendor/venv-akad-3.4 --python 3.12
uv pip install --python vendor/venv-akad-3.4 "vendor/akad-3.4.0[rules]"

cd tools/dbt/project && uv run dbt deps && cd ../../..   # restores dbt_utils

uv run python -m akadbench.harness batches          # the 159 batches
uv run python -m akadbench.harness examples         # gate examples and gate books
uv run python -m akadbench.harness gate --tool dbt  # once per tool: dbt gx pandera akad
uv run python -m akadbench.harness run  --tool dbt  # once per tool

uv run python -m akadbench.score                    # four tools
uv run python -m akadbench.measure                  # size of every rule (tokens, lines)
uv run python -m akadbench.scaling --sizes 10000 20000 50000 100000 200000 --reps 3
uv run python -m akadbench.scaling --memory --sizes 10000 20000 50000 100000 200000
uv run python -m akadbench.fairtime --build         # Akad contract cut to the 35 headline rules
uv run python -m akadbench.fairtime                 # dbt and Akad on the same 35 rules
uv run python -m akadbench.tables                   # report tables and numbers
uv run python -m akadbench.figures
uv run python -m akadbench.catalogue                # classifier program and catalogue checks A1 to A9
uv run python scripts/trace_table.py
```

The authoring experiment:

```
uv run python -m heldout.data examples              # worked examples of the held-out rules
uv run python -m heldout.data batches               # their 4 clean and 69 faulty batches
uv venv vendor/venv-dcc --python 3.12               # datacontract-cli has an environment of its own
uv pip install --python vendor/venv-dcc "datacontract-cli[duckdb]==1.3.1"
# dbt-expectations: run `dbt deps` with sessions/kit/packages_dbt_expectations.yml as packages.yml
# and put the packages in sessions/kit/dbt_packages
unzip sessions/store.zip -d sessions                # the stored rule sets, as sessions/store/
uv run python -m akadbench.authoring score          # tables from the stored verdicts
```

To run the stored rule sets again and not only read their verdicts, delete
`runs/sessions` first. This takes several hours, mostly for Great Expectations on SQLite.

New sessions need the Claude Code command line and an account
(`akadbench.authoring build` and `launch`). They will not repeat the stored rule sets
word for word, because a language model is not deterministic.

To check the stored results without running any tool, unpack the Akad sources
into `vendor/akad-3.4.0` and `sessions/store.zip` as shown above, write the
batches (`harness batches`; the scorer reads the oracle's verdicts from them), and
run `score`, `measure`, `authoring score`, `tables` and
`scripts/trace_table.py`. They read the stored results and write the same tables
again, to `../report/generated/`.

## Limits

Read the threats-to-validity section of the report before using these numbers.
In short: the data are synthetic; the catalogue, the scoring scale and one of
the tools have the same author; every tool reaches 100% detection because of
the conformance gate, so detection does not rank the tools; the size
comparison of the main run is one implementation per tool; runtimes come from
one desktop PC.

## Licence

MIT, as the rest of this repository, with one exception. The rules in
`heldout/spec/rules.yaml` restate checks of the European Central Bank's *AnaCredit
Validation Checks* (version 1.8, January 2024); the source is acknowledged here and
the rule texts are not covered by the MIT licence. `dbt_utils` and
`dbt_expectations` (both Apache-2.0) are not stored here; `dbt deps` downloads them.
