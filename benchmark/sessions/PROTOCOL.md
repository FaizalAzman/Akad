# Authoring experiment: protocol

Written on 2026-12-26, before the first counted session. The manifest `freeze/F5-sessions.json` holds the
hashes of this file, the specifications, the examples, the oracle, the test batches, the session kit and
the harness. After that point only defects of the harness may be fixed, and each fix is logged at the
end of this file.

## 1. Why this experiment

The main detection run uses one finished rule set per tool, and every rule set had to pass the worked
examples first. All four tools then detected everything (35 of 35 rules), so that run cannot show a
difference between the tools. It also leaves three questions open:

1. Where do the perfect scores come from? The gate may have caught the authors' mistakes, or the written specification may
   have prevented them.
2. What happens when the specification gives the rules but not the semantics note (how to read NULLs, gaps, runs, rounding)?
3. Can Akad express rules that it was not developed on? This is target H3(c) of the plan (at least 75% of a
   held-out rule set at level E0 and correct), which was not evaluated until now.

## 2. Design

| Item | Choice |
|---|---|
| Part A: 35 headline rules | 2 authors x 2 inputs x 4 tools x 3 repetitions = 48 sessions |
| Part B: 23 held-out rules | 1 author x 1 input x 4 tools x 3 repetitions = 12 sessions (section 3) |
| Tools | dbt (with dbt_utils), Great Expectations, Pandera, Akad 3.4.0; same versions as the main run |
| Authors | a fresh AI coding session per rule set (Claude Code, effort `medium`): a larger model (`claude-sonnet-5-6`) and a smaller one (`claude-haiku-5-5`). Part B uses the larger one |
| Inputs | with the semantics note, or without it. Everything else is the same: the rules, the table definitions, one clean batch, a layout sheet for the tool. For Akad also two pages of its documentation, because the model cannot know the tool well. Their examples were moved to an online shop, so that they do not show rules of this benchmark |
| Isolation | the session works in its own folder. Reading outside that folder and the installed source of its tool is denied by the permission system, not only by instruction. No web, no memory, no other agents |
| First draft | the author hands in the rule set once it runs and passes on the clean batch. A copy is stored. Only then do the worked examples appear |
| Final version | the author repairs the rule set until it passes the gate (worked examples and clean batches) |

Pack names in the files: `main` (larger model, with note), `plain` (larger, without), `small` (smaller, with), `smallplain`
(smaller, without), `heldout` (larger, with its own note).

One extra set of sessions (`set18-dbt_expectations`, 3 sessions) writes the 18 headline rules beyond one row (C2-C5) in dbt with the package
dbt-expectations added. It answers one question: does a larger library of ready-made tests bring these rules to E0 in dbt?

A session that fails for a technical reason (crash, usage limit) before it hands in a draft is started again
from an empty folder. A session that hands in a draft counts, whatever its result. If time runs out, complete repetitions
(all four tools) are kept and incomplete ones are dropped.

## 3. The held-out rules

Source: European Central Bank, *AnaCredit Validation Checks*, version 1.8 (January 2024). They are the checks
that euro-area banks' loan data must pass, so they come from the same field (credit data of banks) but
from another regulator, another data model and another author than the 46 catalogue rules.

`heldout/select_rules.py` chooses them without judgement: it assigns a class to every check from its formula and takes every k-th check
per class, which gives 6 row, 1 aggregate, 9 cross-table, 6 temporal and 1 transition rule. The plan
named the unused clauses of the Bank Negara Malaysia documents as the first source. They
were not used, because Akad was designed with those same documents open. The plan's fallback was another European rule
set (EBA validation rules); AnaCredit replaces it because its checks work on loan-level data.

Akad cannot have been shaped by these rules: release 3.4.0 was published on 13 December 2026 (13:24 UTC) and is used
unchanged, and the ECB document was first downloaded for this project on 14 December 2026.

`heldout/spec/rules.yaml` restates each formula with the column names of `heldout/spec/schema.yaml`. Readings that
the source leaves open:

- CN0621: read as "not both creditor and debtor" (its description). The literal formula ("creditor if and only if
  not debtor") would also flag a party that is only a servicer.
- CN0805, CN0809: the accounting data are quarterly, so the forbearance date is taken from the quarter-end
  that contains the month of the change.
- "Non-applicable" is NULL in date and number columns.
- Checks that compare two tables are checked only where both rows exist; checks that require a row
  are violated when it is missing.

The oracle (`heldout/oracle.py`) was written by a separate session from the specification only. The 92 worked
examples were written by hand with their verdicts; oracle and examples agreed on all 92 at the first comparison. The test batches are 4 clean
books and 69 faulty ones (3 variants per rule).

## 4. Measures

All are counts per session; the report gives the three values (or their range), no significance tests.

- **Right**: a rule is right if its verdict equals the oracle's at every check point: all its worked
  examples and all test batches. Part A uses 33 of the 159 batches (one faulty batch per fault class and severity, 3 clean, 3
  near-miss; every headline rule is violated in at least one). Part B uses all 73.
- **Kind of error**: a *miss* (the rule stays silent on a violation) or a *false alarm* (it reports data that is right, or it crashes).
- **Drafts and finals**: both are scored. The final version has seen the worked examples, so for it only the test batches are new.
- **Effort**: gate runs until the final version.
- **Level and size**: E0-E3, lines and tokens per rule, by the same scanner as in the main run (`akadbench/measure.py`).

## 5. Expectations, stated in advance

The pilots (section 7) were seen before A1 to A3 were written, so these three are expectations, not blind predictions. No pilot used
the held-out rules, so H3(c) and A5 are blind.

- **A1.** With the note, first drafts are nearly all right in every tool (at least 32 of 35 rules per session). If so, the perfect scores of the
  main run come mostly from the specification and not from the gate.
- **A2.** Leaving out the note or taking the smaller model gives more wrong rules, and both together give the most.
- **A3.** Akad's first drafts have at most as many wrong rules as each baseline's in all four conditions, because rounding, NULLs, gaps and runs are
  options of its rule types and not code. This is not a neutral test: the note and Akad's rule types have the same author.
- **A4.** After the gate, every rule of every session is right on the test batches as well.
- **A5.** In part B every baseline needs hand-written code (E1 or E2) for most of the 17 rules beyond one row.
- **H3(c).** Met if at least 18 of the 23 held-out rules (75%) are at E0 and right in Akad's final versions, in every one of
  the three sessions. Predicted: 20 of 23; the three rules expected to need more than one contract entry's
  power are RI-70, RI-71 (change of a monthly value against a quarterly table) and RI-72 (same link in two months).

## 6. Limits known in advance

- The authors are AI sessions of two models from one vendor. The result says how often *this* author is right, not how often a human engineer is.
- Three repetitions show whether a result is stable, not how it is distributed.
- I wrote the specification, the examples and Akad. Akad reads NULLs the way the note does, so the comparison without the note favours it by design. The held-out rules come from the ECB, but their restatement is mine.
- The amount of help differs: the model knows dbt, Great Expectations and Pandera from training, and receives documentation only for Akad.

## 7. Log

- Pilot sessions (numbers 90 and above) check the kit and the harness. They use part A only and are not counted.
- The pilots changed the design before any counted session. The first complete pilots (dbt, GX and Akad, larger model, with the note) passed the
  gate with their first draft, so a comparison of drafts and finals would show little. The input without the note and the smaller
  model were added for this reason. Pilot drafts under the new conditions gave 0 to 5 wrong verdicts on the worked examples.
- Harness fixes found by the pilots: the write permission is now an absolute path (a session that changed its directory
  lost its write access), the pattern files moved out of the rule folders, `rm` is allowed inside the rule set, and the guide says what a denied command means
  (one session had stopped after a single denial).

## 8. Parts D and E, added after parts A to C had finished

Both parts fill cells that the design planned and the main run left out. They use the larger model with the semantics note,
3 sessions each, and every rule is checked on its worked examples and on all 159 batches.

- **Part D (`rest`, 9 sessions)**: the 11 catalogue rules outside the headline set (8 inferred rules, 3 with an uncertain in-force status) in dbt,
  Great Expectations and Pandera. Akad already implements them in the main run.
  Question: does the picture of expressiveness levels change when all 46 rules are counted? The design predicted level E0
  in the three tools for RI-24 (a duplicate-key rule of class C2), and in dbt for RI-35 (a plain foreign key).
  Five of the 11 rules (RI-15, RI-22, RI-23, RI-35, RI-46) are not violated in any batch, so for them only the worked examples test detection.
- **Part E (`all-dcc`, 3 sessions)**: all 46 rules in datacontract-cli 1.3.1, the open-source command line tool for data contracts in the
  Open Data Contract Standard. It is the closest existing tool to Akad, and the design had planned it as a baseline.
  Expectation: the levels that the design predicted for it (E0 for 2 of the 17 row-level headline rules and for none of the 18 others).
  While I wrote the adapter I saw that this version has a duplicate check on several columns and a foreign-key check, so RI-24 and RI-35, predicted at E1
  with a mark "unverified", should be at E0.
- Both parts were decided when the first repetition of parts A and B had been seen. They have their own manifest, `freeze/F6-sessions-more.json`.
- Changes of the harness made with them: the packs `rest` and `all`, the adapter, layout sheet and scanner rule for datacontract-cli, and scoring copies the
  dbt packages from the kit instead of the session folder, so stored rule sets can be scored again without the session folders.
