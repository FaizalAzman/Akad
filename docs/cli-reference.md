# CLI Reference

```
akad infer     --name NAME      [--format parquet|sql]  [--location PATH | --connection-string URL --table-name NAME]  [--output PATH]
akad diff      --old PATH --new PATH | --name NAME --old-version V --new-version V --registry-url URL  [--output text|json]
akad check     --contract PATH  [--strict]
akad publish   --contract PATH  --registry-url URL
akad validate  --contract PATH  [--registry-url URL]  [--output text|json]  [--periods RANGE]  [--max-keys N]
akad trace     --contract PATH  [--format csv|md]  [--output PATH]
akad list      --registry-url URL
akad history   --name NAME      --registry-url URL     [--limit N]
```

Every command that talks to the registry accepts `--token`, defaulting to `$AKAD_API_TOKEN`. Publishing needs a token; reads only need one if the registry requires auth for reads (see [Running the Registry](registry.md#authentication)).

| Command | Purpose | CI-friendly |
|---|---|---|
| `akad infer` | Profile an existing dataset and scaffold a starter contract YAML | — |
| `akad diff` | Compare two contract versions; flag breaking vs non-breaking changes | Yes — fail the build on a breaking contract change |
| `akad check` | Parse and validate contract YAML syntax without touching data. Warns about unknown keys; `--strict` fails on them | Yes — run with `--strict` to catch typos before they hit a pipeline |
| `akad publish` | Register a contract version with the registry. Re-publishing identical content is a no-op; changed content under an existing version is rejected, and the command exits `1` | Yes — publish on merge |
| `akad validate` | Run full validation against the dataset; exits `0` compliant, `1` breach, `2` could not be evaluated (unreadable dataset, erroring rule, bad contract) | Yes — fail the build on a breach or error |
| `akad trace` | Write the clause-to-rule matrix of a contract (CSV or Markdown). Needs no data | Yes: publish it with the contract |
| `akad list` | List all current contracts in the registry | — |
| `akad history` | Show recent validation runs for a contract | — |

## `akad validate`: options for multi-row rules

| Option | Meaning |
|---|---|
| `--periods RANGE` | The months to check, for contracts with a `periods` section: `2023-12..2024-12`, or one month `2024-06`. Default: every month present in the data. |
| `--max-keys N` | Violating keys reported per rule. Default `20`; `0` reports all of them. |

```bash
akad validate -c contracts/financing_book.yaml --periods 2023-12..2024-12 --max-keys 0 -o json
```

See [Rules across rows, tables and months](rule-types.md#setup) for how months are chosen.

## `akad trace`: which clause does each rule enforce

Writes one line per (source clause, rule). A rule without a `source` appears with status `NO-SOURCE`. Reads the contract only, not the data.

```bash
akad trace -c contracts/example_financing_book.yaml                   # CSV to stdout
akad trace -c contracts/example_financing_book.yaml -f md -o trace.md # Markdown to a file
```

Columns: `clause, doc, ref, status, rule, rule_type, severity, effective_from, effective_to`. Sample output is in [Rules across rows, tables and months](rule-types.md#akad-trace). Exits `2` on an unknown format or an invalid contract.

## `akad infer` — scaffold a starter contract

Profiles an existing dataset and writes a starter contract YAML — column types, nullability, low-cardinality `allowed_values`, key-like column quality rules, and a volume band around the observed row count.

```bash
akad infer --name daily_sales --location data/daily_sales.parquet \
  --owner-team "Data Engineering" --owner-email data@example.com \
  --output contracts/daily_sales.yaml
```

For a SQL dataset, use `--format sql --connection-string ... --table-name ...` instead of `--location`.

This is a **starting point, not a finished contract** — every inferred rule reflects only what the data looked like when profiled, not the rules it's actually supposed to follow:

- `allowed_values` is only inferred for string columns where values repeat and stay under a cardinality cap — but it still only knows about values seen in the sample. A rare-but-valid value not present when you ran `infer` will show up as a breach later.
- Volume bounds are a 0.5×–2× band around the observed row count — adjust to your pipeline's actual expected range.
- `on_breach` always defaults to `warn` — switch to `fail` deliberately once you trust the contract.
- Freshness rules are never inferred — there's no reliable signal for `max_age_hours` from a single snapshot.

Review and tighten the output before relying on it in CI or production.

## `akad diff` — flag breaking changes before you publish

Compares two contract versions and classifies every change as **breaking** or **non-breaking** for a consumer relying on the old contract's guarantees.

```bash
# Two local files
akad diff --old contracts/daily_sales.yaml --new contracts/daily_sales.next.yaml

# Two versions already published to the registry
akad diff --name daily_sales --old-version 1.0.0 --new-version 1.1.0 --registry-url http://localhost:8000
```

Exits `1` if any breaking change is found — wire it into CI on the contracts repo to catch breaking changes before they're published, not after a consumer's pipeline breaks.

The rule applied throughout: **loosening** a guarantee is breaking, **tightening** one is not.

| Change | Breaking? | Why |
|---|---|---|
| Column removed | Breaking | A consumer reading that column fails |
| Column added | Non-breaking | Additive — nothing existing depends on it |
| Column type changed | Breaking | Consumer parsing/casting logic may fail |
| `nullable: false → true` | Breaking | Consumer assuming non-null may fail on a null |
| `nullable: true → false` | Non-breaking | Stronger guarantee, strictly compatible |
| `allowed_values` gains a value | Breaking | Exhaustive consumer handling (switch/case) may not cover it |
| `allowed_values` loses a value only | Non-breaking | Strictly fewer cases than before |
| `min_rows` decreased, or removed | Breaking | Weaker lower bound — consumer expecting at least N rows may not get them |
| `max_rows` increased, or removed | Breaking | Weaker upper bound — consumer with a fixed-size assumption may break |
| `max_age_hours` increased, or removed | Breaking | Data may now be staler than a consumer expects |
| `max_null_percentage` / `max_duplicate_percentage` increased, or removed | Breaking | Consumer assuming a stricter cap may break |
| `min_value` decreased, or removed | Breaking | Consumer assuming a stricter floor may break |
| `max_value` increased, or removed | Breaking | Consumer assuming a stricter ceiling may break |
| A quality rule removed entirely | Breaking | A guarantee is gone |
| A quality rule added | Non-breaking | A new guarantee, doesn't affect existing consumers |
| A business rule removed entirely | Breaking | A guarantee is gone |
| A business rule added | Non-breaking | A new guarantee, doesn't affect existing consumers |
| A business rule's expression changed | Breaking (always) | Strictness can't be inferred statically from arbitrary code — flagged conservatively for human review |
| A business rule's `severity`, `override_column`, `effective_from` or `effective_to` changed | Breaking | Enforcement may be weaker; flagged conservatively |
| Only a rule's `source` or `description` changed | Non-breaking | Documentation only |
| A row, aggregate, reconciliation, temporal or transition rule removed | Breaking | A guarantee is gone |
| One of those rules added | Non-breaking | A new guarantee |
| One of those rules' definition changed (expression, measure, key, tolerance, dates, ...) | Breaking | Strictness can't be judged statically |
| A further dataset removed from `datasets` | Breaking | A consumer may read it |
| A further dataset added | Non-breaking | Additive |
| `periods` changed or removed | Breaking | The meaning of every month-based rule changes |
| `periods` added | Non-breaking | Additive |

Out of scope by design: metadata (name, owner, tags), notifications, and consumer lists aren't compared — they don't affect what the data looks like to a consumer. `on_breach` and `check_column` changes are pipeline-internal, not surfaced either.
