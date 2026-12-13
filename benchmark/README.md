# Regulatory-invariant benchmark

A fault-injection benchmark for regulatory business rules in data-quality tools.
It holds 46 rules (RI-01 to RI-46) taken from Bank Negara Malaysia and MFRS 9
reporting requirements, a generator of synthetic Islamic-financing books, nine
classes of injected faults, an oracle written in plain pandas, and one rule set
per tool: Akad (three releases), dbt, Great Expectations and Pandera.

It was built for an MSc project (Multimedia University, 2026). The stored
results are those of the project report. They were measured on Akad v2.1.0 and
v2.2.0, not on the current release; `DEVIATIONS.md` D-05 and D-06 record
re-runs of the frozen rule sets on Akad 3.0.0 and 3.4.0 (159 of 159 batches
identical).

## What is here

| Path | Content |
|---|---|
| `spec/` | The rules (`rules.yaml`), table schemas, shared semantics, worked examples, and the instructions every rule-set author received (`IMPLEMENTER.md`) |
| `akadbench/` | Generator (`gen.py`), fault operators (`inject.py`), oracle (`oracle.py`), harness, scoring, timing, and the scripts that write the report tables |
| `tools/<tool>/` | The rule set and adapter of each tool, with the author's notes (`NOTES.md`) |
| `freeze/` | Hash manifests taken at each freeze point (F1 specification, F2 benchmark, F3 baselines, F4 Akad 2.1, F5 Akad 2.2) |
| `runs/results/` | Raw result of every tool on every batch (JSON) |
| `runs/gate_results/` | Conformance-gate results |
| `runs/tables/` | Scored tables, timing and memory measurements, compatibility re-runs |
| `runs/engines/` | Gate output of the re-runs on later Akad releases |
| `scripts/` | Freeze, checks, timing and re-run scripts |
| `DEVIATIONS.md` | Every change made after a freeze point, and what was found later |

Not stored, because they are generated again byte for byte from fixed seeds
(the `batch_sha` values in `freeze/F2-bench.json` prove it): the 159 benchmark
batches (`runs/batches`, about 500 MB), the gate books (`runs/gate`) and the
scaling books (`runs/scaling`). Virtual environments are not stored either.

## How the rule sets were written

Each rule set was written by a separate AI coding-assistant session from
`spec/` and `spec/IMPLEMENTER.md` alone. A session could not read the oracle,
the other rule sets or any result. A rule set had to pass the conformance gate
(the worked examples of the specification) before it was run on the benchmark.
The project report discusses what this means for the results.

## Reproduce

Measured on Windows 11, Python 3.12.10, uv 0.13. Peak-memory measurement uses
Windows job objects and runs on Windows only; everything else is portable.

```
uv sync                                            # benchmark environment (dbt, GX, Pandera, DuckDB)

# One environment per Akad release, from the public tags of this repository.
# tools/<tool>/tool.yaml names the interpreter each rule set uses.
#   tools/akad_baseline -> vendor/venv-akad-baseline   commit 30acf74 (v2.0.0 plus fixes)
#   tools/akad          -> vendor/venv-akad            tag v2.1.0
#   tools/akad22        -> vendor/venv-akad-2.2        tag v2.2.0
git archive --format=tar --prefix=vendor/akad-2.2/ v2.2.0 | tar -x
uv venv vendor/venv-akad-2.2 --python 3.12
uv pip install --python vendor/venv-akad-2.2 -e "vendor/akad-2.2[rules]"
# ... the same for v2.1.0 and 30acf74

cd tools/dbt/project && uv run dbt deps && cd ../../..   # restores dbt_utils

uv run python -m akadbench.harness batches          # the 159 batches
uv run python -m akadbench.harness examples         # gate examples and gate books
uv run python -m akadbench.harness gate --tool dbt  # once per tool: akad_baseline akad akad22 dbt gx pandera
uv run python -m akadbench.harness run  --tool dbt  # once per tool

uv run python -m akadbench.score                    # first round, five tools
uv run python -m akadbench.score --tools akad22 --suffix _r2
uv run python -m akadbench.measure                  # size of every rule (tokens, lines)
uv run python -m akadbench.scaling                  # runtime at 10k to 100k facilities
uv run python -m akadbench.scaling --memory --sizes 10000 20000 50000 100000 200000
uv run python scripts/h3c.py                        # Akad 2.0.0 against the new release, row-level rules
uv run python -m akadbench.tables                   # report tables and numbers
uv run python scripts/trace_table.py
```

To check the stored results without running any tool, run only `score`,
`measure`, `tables` and `scripts/trace_table.py`: they read `runs/results` and
write the same tables again.

To run a frozen rule set on a later Akad release, see
`scripts/engine_rerun.py`. From Akad 3.3.0 on, use
`tools/akad22/adapter_v34.py` (the result format changed) and
`tools/akad/adapter_v3.py`.

`akadbench/iteration.py` counts the catalogue rules shown as examples in the
Akad documentation; it expects an Akad source tree at tag v2.2.0.

## Limits

Read the threats-to-validity section of the report before using these numbers.
In short: the data are synthetic; the catalogue, the scoring scale and one of
the tools have the same author; every tool reaches 100% detection because of
the conformance gate, so detection does not rank the tools; the size
comparison is one implementation per tool; runtimes come from one laptop.

## Licence

MIT, as the rest of this repository. `dbt_utils` (Apache-2.0) is not stored
here; `dbt deps` downloads it.
