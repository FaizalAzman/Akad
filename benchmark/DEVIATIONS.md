# Deviations and fixes log

Changes made to frozen parts of the benchmark or to the tools after a freeze point.
The report's appendix lists the changes to the plan as D1-D20. This file records the
code-level events behind them and has its own numbering (D-01, D-02, ...): D-05 here is
not D5 of the report.

## D-01: Akad run-length query counted a doubled month twice

- Found: 2026-12-04, first Akad-ext run. Key counts of RI-42 and RI-43 differed from the
  oracle on FC7-high-1..4 (rows of whole months doubled). Verdicts were right
  (no PASS/FAIL changed); 668 of 672 key counts matched.
- Cause: `akad/rules/runner.py` `run_lengths` numbered the rows of a run, so a duplicated
  month row counted as an extra month.
- Fix: both rankings now use DENSE_RANK over the month, so a doubled month counts once;
  regression test
  `tests/integration/test_temporal_and_transition_rules.py::TestMaxRun::test_a_duplicated_month_counts_once`.
  Akad suite: 732 passed, 6 skipped.
- After the fix: gate passed again; manifest `freeze/F4-akad-engine.json` written;
  all 159 batches re-run. Results before the fix are kept in `runs/results/akad_prefix/`.
  All 672 key counts now match the oracle.

## D-02: oracle fixes before the freeze of the benchmark (F2)

- RI-36: empty `oldest` series crashed `.map` on small books; replaced by `reindex`.
- RI-02: oracle did not round before comparing with 0 (S7); `r2()` applied.
  Found by the examples session. Examples (159) and Parquet round trip (33 batches)
  re-checked: 0 problems.

## Known, not fixed

- Oracle: a row with `moratorium_start` set and `moratorium_end` NULL raises an error.
  Such rows do not occur in any generated batch.
- Akad 2.1 engine findings reported by the Akad-ext session (see `tools/akad/NOTES.md`,
  "Engine findings"): business rules and NULL booleans, `tolerance` on non-numeric
  comparisons, `datasets={"snapshot": ...}` replacing the primary, no rounding in
  business rules, no calendar-month / min / max functions. Listed as future work.
- RI-40 and RI-46 (non-headline) in Akad-ext report ERROR on all 15 FC7 batches
  (two previous rows for one key); fail-closed by design (FR-12).
- Pandera RI-30 reports fewer violating keys than the oracle on the 10 FC0 batches of
  medium and high severity (keys present only in the snapshot are not counted);
  verdicts are right.

## D-03: runtime and memory measurements repeated (2026-12-05)

- Peak memory: the first scaling run read the peak working set of the launched process.
  On Windows a virtual-environment `python.exe` is a launcher that starts the real
  interpreter as a child, so the value was the launcher's (about 4 MB) and is invalid.
  `akadbench/scaling.py` now puts each run in a Windows job object and records the peak
  committed memory of the whole process tree. A separate pass
  (`python -m akadbench.scaling --memory --sizes 10000 20000 50000 100000 200000`, one run
  per tool and size) wrote `runs/tables/memory_raw.csv`; the report quotes the largest size.
- 10,000-facility size: the first timings of this size were taken while other work ran on
  the machine (dbt spread 21% of the median). They were dropped and the size was timed
  again on the idle machine. The first complete file is kept as
  `runs/tables/scaling_raw_run1.csv`.
- H3(c): the first measurements (five runs per release) gave ratios of 0.99 and 1.30 and
  were made on a busy machine (`runs/tables/h3c_run1.json` holds the second). The reported
  measurement uses two alternating blocks of 15 runs per release on the idle machine,
  run by `scripts/h3c.py` (`runs/tables/h3c_runs_n100000.jsonl`, pooled in `h3c.json`):
  median 0.153 s (2.0.0) and 0.152 s (2.1), ratio 1.00, identical results. The same on the
  10,000-facility book (`h3c_n10000.json`): 0.027 and 0.028 s. A first pass of the same
  design, run by hand before the script existed, gave 0.154 s for both releases.

## D-04: second iteration, Akad 2.2 (2026-12-05)

Decision of the student after the first results: fix the two weak points the benchmark
found in Akad 2.1 and measure again. Only Akad was measured again. The first round is
unchanged; the report shows both rounds (report deviation D19).

- Akad 2.1 frozen as a source copy in `vendor/akad-2.1` (matches
  `freeze/F4-akad-engine.json`: 51 files, none differ). `vendor/venv-akad` is an editable
  install of this copy and reproduces the stored results of the first round.
- Akad 2.2 (working tree of the Akad repository, environment `vendor/venv-akad-2.2`): new
  section `row_rules`, functions `min`, `max`, `round`, `add_months`, tolerance on numeric
  comparisons only, a further dataset named `snapshot` refused, RI-34 example in the
  documentation corrected. Tests: 811 passed, 6 skipped (2.1: 732).
- Compatibility: the first rule set (`tools/akad`) under the 2.2 engine gives identical
  results on 159 of 159 batches (`runs/tables/compat_rules21_engine22.json`,
  `runs/results/akad_rules21_engine22/`).
- Rule set `tools/akad22`: written by a new AI assistant session with the first-round
  instructions. Differences in the instructions: release number 2.2.0, environment
  `venv-akad-2.2`, folder `tools/akad22`, `row_rules` named in the list of contract
  sections, and an explicit ban on reading `tools/akad`, `tools/akad_baseline`, `vendor/`,
  the report, the research notes, this file and `freeze/`.
- Protocol slip, corrected: the first instructions I wrote for this session held one extra
  sentence ("Write each rule in the shortest form ..."), which the first round did not
  have. I stopped that session before it finished, deleted its `tools/akad22` folder and
  started a new session with the first-round wording. Nothing of the stopped session is used.
- Gate passed; frozen as `freeze/F5-akad22-pack.json` and `freeze/F5-akad22-engine.json`
  (engine files changed since F4: `akad/__init__.py`, `differ.py`, `engine.py`,
  `models/contract.py`, `rules/context.py`, `rules/expr.py`, new
  `validators/row_validator.py`).
- Results in files of their own: `runs/results/akad22/`, `runs/tables/*_r2.*`
  (`score --tools akad22 --suffix _r2`), `artefacts_r2.csv`, rows `tool=akad22` in
  `scaling_raw.csv` and `memory_raw.csv`, `h3c_r2.json` (three alternating blocks of 15
  runs, release 2.0.0 against 2.2; a first run with one disturbed block is kept as
  `h3c_r2_run1*`). `akadbench/iteration.py` writes `tab-iteration.tex` and the `it...`
  numbers; `runs/tables/round2_facts.json` holds the test counts, line counts and the
  compatibility count.
- The `akad22` adapter converts object-typed boolean columns to the pandas `boolean` type.
  Checked: without that line all 159 results are identical.
- Not changed in 2.2: no lookup that feeds another lookup; `compare_previous` still
  reports ERROR on doubled rows (RI-40 on the 15 FC7 batches; RI-46 no longer, because the
  second session wrote it as a transition rule). New limits reported by the second session
  (`tools/akad22/NOTES.md`): a transition rule cannot select a NULL state; a rule without
  a document cannot carry a source.
- The timings of the two Akad rule sets on the scaling books were taken at different
  times, not in alternating blocks.
- Found while the second round was reviewed, and true for both rounds: the Akad repository
  shows rules of the catalogue as examples. Its documentation, example contract and tests
  name 19 of the 46 rules (release 2.1; 20 in release 2.2), among them 13 of the 18 C2-C5
  headline rules. The Akad sessions could read them. The five C2-C5 headline rules not
  shown are RI-25, RI-26, RI-31, RI-32 and RI-37; on these Akad is smaller than dbt on 3
  and larger on 2, in both rounds (`akadbench/iteration.py`, numbers `ex...`). Reported
  in the report under threats ("Own tool").
- RI-41 in `tools/akad22` (forbidden change true -> false) does not report an impaired
  flag that becomes NULL in the month of a restructuring event; the form in `tools/akad`
  (allowed changes `[[true, true]]`) does. Checked by hand on a three-facility example
  under both engines. No benchmark batch contains the case.

## D-05: frozen rule sets re-run under Akad 3.0.0 (2026-12-13), after the study

Not part of the reported results; a check that they still hold on the current release.
Akad 2.2.1 to 3.0.0 were all released on 2026-12-13 (fail-closed gates in 2.6.0, safe AST
evaluator for `business_rules` in 2.2.2, stricter schema types in 2.3.0, shallow copies in
2.14.0, Registry/Dashboard/notifiers removed in 3.0.0).

- Environment fix found first: `vendor/venv-akad-2.2` was an editable install of
  the Akad working tree, so after `git pull` it imported 3.0.0. It now points at
  `vendor/akad-2.2` (`git archive v2.2.0`; equal to `freeze/F5-akad22-engine.json` up to
  line endings in 5 files). Release 3.0.0 is in `vendor/akad-3.0.0` (`git archive v3.0.0`).
- Two 3.0.0 environments: `vendor/venv-akad-3.0` as released (Akad declares `pyarrow<25`,
  so pyarrow 24.0.0) and `vendor/venv-akad-3.0-pinned` (pyarrow 26.0.1 and every other
  package as in `venv-akad-2.2`).
- `scripts/engine_rerun.py` (gate + 159 batches, compared with the stored results;
  `runs/tables/compat_<tool>_<label>.json`, gate output in `runs/engines/<label>/`):
  - `akad22` on 3.0.0, both environments: gate PASSED, 159/159 identical (status and key count).
  - `akad` (first round) on 3.0.0 with the frozen adapter: gate FAILED, 0/159 identical.
    RI-16..RI-20 and RI-22 become ERROR on every batch: "Cannot apply periods ...: period
    column 'period' not found". The adapter passes `periods=` to the facility and
    restructuring contracts, whose tables have no period column; up to 2.2 Akad ignored
    it, since 2.6.0 it is an ERROR. Rules unchanged; the adapter call is the cause.
  - `akad` on 3.0.0 with `tools/akad/adapter_v3.py` (the same adapter, `periods=` passed
    only when the table has a `period` column): gate PASSED, 159/159 identical.
- Runtime and memory, `scripts/engine_timing.py` (akad22 rule set, 2.2.0 vs 3.0.0 as
  released, 5 alternating runs per size after one warm-up each,
  `runs/tables/engine_timing_akad22.csv`). Median runtime / median peak memory:
  10k 0.815 vs 0.831 s, 836 vs 831 MB; 50k 1.351 vs 1.357 s, 1144 vs 1145 MB;
  100k 2.133 vs 2.136 s, 1534 vs 1553 MB; 200k 3.543 vs 3.648 s (+3%), 2229 vs 2258 MB (+1%).
  No real change. The 200k values of both engines differ from the stored ones
  (3.9 s, 2.0 GB) because this is another day and another run; the report keeps the stored values.

## D-06: independent audit and re-run under Akad 3.4.0 (2026-12-13), after the study

Not part of the reported results. An audit of this folder checked that the stored
results still reproduce and that the frozen rule sets hold on the current release.

- Freeze manifests: F1, every F3 and F5-pack verify with no change; all 321 batch and
  gate `batch_sha` values match. F2 lists 14 changes: 12 files written after that freeze
  (`akadbench/score.py`, `measure.py`, `tables.py`, `scaling.py`, `figures.py`,
  `iteration.py` and six scripts) plus `pyproject.toml` and `uv.lock`. The scoring code
  was therefore never part of a freeze; the generator, fault operators, oracle, harness
  and data are unchanged. `scripts/freeze.py --verify` does not read the two engine
  manifests (they have no `paths` key); checked by hand they match the v2.1.0 and v2.2.0
  sources (5 files differ in line endings only).
- Scoring: `score`, `measure`, `tables` and `scripts/trace_table.py`, run again from the
  stored raw results into an empty folder, wrote all 16 generated report files and all
  score tables byte for byte as stored. An independent recount with pandas gave the same
  headline numbers.
- Spot re-execution: the oracle and the three Akad rule sets on 4 batches, and dbt,
  Great Expectations and Pandera on one batch each, gave the stored status and key count.
  Three batches generated again from their seeds are byte-identical.
- Akad 3.4.0 (PyPI, every other package as in the pinned 3.0 environment):
  - `tools/akad22` with the frozen `adapter.py`: the adapter stops on the first gate
    example. Since Akad 3.3.0 (result format 1.0) `observed` is a JSON object
    (`{"violating_keys": 1126}`), not a display string; the adapter read the count from
    the string.
  - `tools/akad22` with `tools/akad22/adapter_v34.py` (the same adapter; the count is
    read from the object when there is one, six lines differ): gate PASSED, 159 of 159
    batches identical (`runs/tables/compat_akad22_engine34.json`).
  - `tools/akad` (first round) with `tools/akad/adapter_v3.py`, unchanged: gate PASSED,
    159 of 159 identical (`runs/tables/compat_akad_engine34.json`).
  - No verdict or key count changed through the 3.3.0 changes of meaning (NULL as a
    violation in business rules, unknown contract keys as errors, nullable integer
    types). RI-40 still reports ERROR on the 15 FC7 batches.
  - Runtime and memory were not measured under 3.4.0.
- Noted, not changed: each adapter reports its own runtime (dbt: 3.6 s reported, 8.6 s for
  the whole process on one batch); `akadbench/iteration.py` reads one number (the count of
  catalogue rules shown in the Akad documentation) from an Akad working tree, which must
  be at tag v2.2.0 to give the reported value; the Akad test counts 732 and 811 in
  `runs/tables/round2_facts.json` were entered by hand from the test runs.

## D-07: benchmark consolidated on one Akad release, 3.4.0 (2026-12-16)

Decision of the student: the report compares one Akad, the current release, with dbt,
Great Expectations and Pandera. The older Akad engine is no longer a compared tool.

- `tools/akad` is now the rule set written under D-04 (until now `tools/akad22`); its
  contract, mapping, levels and notes are unchanged. `adapter.py` is the 3.3.0+ adapter
  of D-06 (`adapter_v34.py`, count read from the `observed` object); the tool name in
  its output is `akad`. `tool.yaml` points at `vendor/venv-akad-3.4` (`git archive v3.4.0`,
  every other package as in `venv-akad-3.0-pinned`; httpx and its dependencies are no
  longer needed by Akad).
- Gate on 3.4.0: PASSED, 46 rules, 160 examples and 2 gate books. All 159 batches run
  again into `runs/results/akad`: status and key count identical to the stored results of
  this rule set on every rule of every batch.
- Runtime and memory of all four tools measured again in one session
  (`scaling --sizes 10000 20000 50000 100000 200000 --reps 3`, then `--memory`), so the
  runtime table compares tools from the same run.
- `score`, `measure`, `tables`, `figures` and `scaling` now cover dbt, gx, pandera, akad.
  `akadbench/akadfacts.py` replaces `akadbench/iteration.py`; it counts the catalogue
  rules named in the Akad 3.4.0 source tree (docs, contracts, tests, examples).
- Removed from this folder (they are in tag `benchmark-v1` of the Akad repository): the
  rule sets of the first Akad round (`tools/akad`, release 2.1) and of the old core engine
  (`tools/akad_baseline`), their results, freeze manifests F3-akad-baseline, F4, F5, the
  H3(c), iteration and engine re-run scripts and tables.
- Freeze: `freeze/F4-akad.json` (tools/akad and the Akad 3.4.0 package sources) was written
  after the 3.4.0 gate and run. The rule files themselves (`contracts/book.yaml`,
  `levels.yaml`, `mapping.yaml`, `trace.*`) have the same SHA-256 as in the earlier pack
  manifest (F5-akad22-pack, tag benchmark-v1); only adapter.py, tool.yaml and the first
  line of NOTES.md differ, as described above.

## D-08: benchmark extended; the main run is unchanged (2026-12-26)

Nothing of the main run changed: specification, batches, oracle, the four rule sets in `tools/`, the raw results and
their scores are those of D-07. The following was added.

- **Authoring experiment** (`sessions/`, `akadbench/authoring.py`, `sessions/PROTOCOL.md`): 48 sessions write the 35 headline rules under four
  conditions (part A), 12 write the held-out rules (part B), 3 write the 18 rules beyond one row in dbt with dbt-expectations (part C). Frozen as
  `freeze/F5-sessions.json` before the first counted session. Later parts, with their own manifest `freeze/F6-sessions-more.json`: 9 sessions write the 11 rules
  outside the headline set in dbt, Great Expectations and Pandera (part D), 3 write all 46 rules in datacontract-cli 1.3.1 (part E).
  Against F5, three files differ because of parts D and E: `sessions/PROTOCOL.md`, `akadbench/authoring.py` and `akadbench/measure.py`. F6 holds their present hashes.
- **AI models**: the four rule sets of the main run (`tools/dbt`, `tools/gx`, `tools/pandera`, `tools/akad`) were written with Claude Sonnet 5.5
  (`claude-sonnet-5-5`). The larger model of the authoring experiment is the next release, `claude-sonnet-5-6`, and the smaller one is `claude-haiku-5-5`.
- **Sessions without a final version** (part A, smaller model without the note). `smallplain-pandera-2` and `smallplain-pandera-3` stopped to ask a question
  because one rule alarmed on the clean batch, and never handed in a draft. Every session counts as it stands, so their working folders were stored as drafts afterwards
  (`log.jsonl` says so). `smallplain-dbt-2` handed in a draft and gave up on one worked example of RI-42. None of the three has a final version.
- **Causes of wrong drafts** (`sessions/causes.csv`): one line per wrong draft rule of part A, assigned by hand from the failing check point and the later repair.
- **One session scored in blocks** (`small-pandera-3`). Its rules RI-36 and RI-37 scan the whole repayment table once per snapshot row, about 11 minutes per batch.
  Their code is unchanged, but on the test batches they received the data in blocks of 20 facilities. The verdict of a row uses only rows of its own facility, so it is the same. For RI-37, facilities without a moratorium were left out: the rule passes them
  whatever the computed value is.
  On four batches the result was compared with a run without blocks: status and number of reported keys were equal for every rule.
- **Held-out rules** (`heldout/`): 23 AnaCredit validation checks of the European Central Bank, chosen by script, with their own schema, semantics note, 92
  worked examples, oracle and 73 batches. The plan named unused clauses of the Bank Negara Malaysia documents; they were open while Akad was designed.
- **Like-for-like timing** (`akadbench/fairtime.py`, `tools/akad_headline`): dbt and Akad on the same 35 rules, in alternation, one warm-up and five timed runs per size.
- **Catalogue checks** (`akadbench/catalogue.py`): the classifier program and the checks A1, A2 and A4 to A9 of the plan, run after the measurements. The computed class equals the assigned class for
  46 of 46 rules. A6 finds the six wrong document keys that the report already lists. A3 needs quotations, which the records do not hold.
- **Scoring**: Cliff's delta, planned for H3(b), is now a column of the size table. The count of catalogue rules that the Akad source tree names is 21, not
  20 as stored before: the script had not looked in `website/content`, where release 3.4.0 keeps its documentation. The five headline rules beyond one row that are not named there are the same.
- **A note that is wrong for the measured release**: `tools/akad/NOTES.md` says that a transition rule cannot select a NULL state. Akad 3.4.0 accepts `from: null` and
  `to: null` (checked on a copy: a second entry with `to: null` reports an impaired flag that becomes NULL). The measured rule set does not use it, so it misses this case of RI-41.
  No batch contains the case, so no result changes. The note and the rule set stay as frozen.
- **Akad documentation for the sessions** (`sessions/_docs/akad`): two pages of the 3.4.0 documentation with examples from an online shop. Some examples keep the shape of a catalogue
  rule (SHOP-07 and RI-29, SHOP-09 and RI-34, SHOP-10 and RI-36, SHOP-11 to SHOP-13 and RI-38, RI-39, RI-45). The baseline sessions had no example pages.
- **Figures**: Akad is drawn in near-black instead of pink. The earlier pink was hard to tell from the green of Great Expectations for readers with red-green colour blindness.
