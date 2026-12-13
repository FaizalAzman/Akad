# Implementer guide (spec-only protocol)

You implement the catalogue rules in ONE tool. This guide is the same for
every tool; the tool-specific layout is given to you separately.

## 1. What you may and may not use

You may use:

- `spec/rules.yaml` (the rules), `spec/schema.yaml` (the tables),
  `spec/semantics.md` (how to read the rules), `spec/examples.yaml`
  (worked examples with the expected verdict), this guide;
- the example and gate data in `runs/gate/` (Parquet files);
- the tool's own documentation and installed source code.

You must NOT open, read, import or run:

- `akadbench/gen.py`, `akadbench/inject.py`, `akadbench/oracle.py`,
  `akadbench/mini.py`, anything in `scripts/`;
- `runs/batches/` and `runs/results/` (the benchmark data and results);
- the folder of any other tool under `tools/`.

The benchmark measures what a tool can express when its rules are written
from the specification alone, so this separation is the point of the
exercise. Do not special-case the example or gate data in any way.

## 2. The batch

A batch is a folder with six Parquet files: `facility`, `snapshot`,
`repayment`, `restructuring`, `gl`, `movement` (`.parquet`). Column types
are those of `spec/schema.yaml`: string, 64-bit int, double, bool, and
DATE for both `date` and `month` columns. A NULL is a Parquet null.
`akadbench.batchio.read(folder)` returns the six tables as pandas frames
with DATE columns converted to `datetime64[ns]`; you may use it or read the
files yourself in the tool's documented way.

A column declared non-nullable can still contain a NULL or an out-of-domain
value in a faulty batch. Your rules must not crash on such data: a crash is
scored as an alarm on every rule it affects (S16).

## 3. What to deliver

1. One artefact per rule, in the layout given for your tool, so that the
   code of one rule can be counted separately from the code of every other
   rule and from shared set-up code.
2. `tools/<tool>/adapter.py` with this command line:

       <python> tools/<tool>/adapter.py --out <results folder> <batch folder> [<batch folder> ...]

   For each batch folder it writes `<results folder>/<batch folder name>.json`:

       {"tool": "<tool>", "version": "<tool version>", "runtime_s": 1.23,
        "rules": {"RI-01": {"status": "PASS", "n": 0, "detail": null},
                  "RI-05": {"status": "FAIL", "n": 3, "detail": null},
                  "RI-19": {"status": "ERROR", "n": null, "detail": "message"}}}

   - `status`: PASS = no violation reported, FAIL = at least one violation,
     ERROR = the tool raised an error for this rule.
   - `n`: the number of violating keys the tool reports (the key columns are
     in `rules.yaml`); null if the tool cannot say.
   - `runtime_s`: wall time to load the batch into the tool and check all
     rules, excluding interpreter start-up and imports.
   - A rule you did not implement is left out of `rules`.
   - One batch must not affect the next (no state carried over).
3. `tools/<tool>/levels.yaml`: for every rule, the level you claim (section 4)
   and the construct used, for example

       RI-05: {level: E0, construct: "expression_is_true with where"}

4. `tools/<tool>/NOTES.md`: short notes. Which semantics items (S1-S16) the
   tool's constructs could not follow exactly and what you did about it;
   anything in the spec that was ambiguous to you and how you read it.

## 4. Expressiveness levels

Every rule artefact is classified by asking three questions in order; the
first "yes" decides. An artefact made of several constructs takes the
highest level among them.

| Q | Question | Level |
|---|---|---|
| Q1 | Does the rule need code that runs before the tool (a join, lag, aggregate or derived column computed outside the tool), given the batch registered in the tool's documented way? | E3 |
| Q2 | Does it define a new named code unit (function, class, macro, registered check, user-defined operator), or bind data the validation call does not receive (a closure over another table)? | E2 |
| Q3 | Does any text you write contain a relational operation (join, group by / aggregate, window / lag, subquery, set operation), or is it a general-purpose-language expression (for example a Python lambda)? | E1 |
| - | Otherwise: one documented built-in construct whose parameters are column names, literals, key lists and scalar filter or predicate expressions in the tool's expression sub-language. | E0 |

Rules for choosing a construct:

- **Correctness first.** Implement the rule exactly as `rules.yaml` and
  `semantics.md` define it. Never weaken or approximate a rule to make it
  fit a simpler construct.
- **Then the lowest level.** Among the correct options, use the lowest
  level (E0 before E1 before E2). Use only constructs documented by the
  tool vendor (or by a package the layout allows). A construct whose name
  contains a domain term of this catalogue (dpd, stage, impaired, ...) does
  not count as built-in.
- **E3 is not implemented.** If a rule cannot be written inside the tool at
  E0-E2, do not write code outside the tool for it. Leave it out of the
  adapter output and record it in `levels.yaml` as
  `RI-xx: {level: E3, construct: null, reason: "..."}`.
- If a built-in construct is *almost* right but cannot follow one semantics
  item, prefer the next level that is exactly right, and say so in NOTES.md.

## 5. The conformance gate

    uv run python -m akadbench.harness gate --tool <tool>

runs your adapter on every specification example, on the unedited example
book (`BASE`) and on two large clean gate books, and compares:

- for each example, the verdict of the rules listed in its `expect`;
- on `BASE` and on the gate books, no implemented rule may report FAIL or ERROR.

Your work is finished when the gate prints `gate PASSED` for the rules you
implemented. The gate is the same for every tool. The data under
`runs/gate/examples/<example id>/` are the materialised examples (each with
a `meta.json` holding the note and the expected verdicts); read them freely
when a verdict surprises you.

## 6. Style of the rule artefacts

- One clause per line in SQL; lines at most 100 characters; no dead code.
- No comment is required; comments and blank lines are not counted.
- Do not share rule logic between rules through helper functions or macros
  unless the rule needs that level anyway (a helper is a named code unit,
  so it makes the rule E2). Set-up code that contains no rule logic
  (connecting, registering the six tables, collecting results) belongs in
  the adapter or a `common` module and is counted separately.
