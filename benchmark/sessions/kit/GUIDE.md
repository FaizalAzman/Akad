# Guide for a rule author

You write a set of data rules in ONE tool, starting from a written specification. This guide is the same
for every tool. The file layout of your tool is in `TOOL.md`.

## 1. What you may and may not use

You may use: every file inside your own folder (this folder), the installed source code of your tool and
its packages (path in `TOOL.md`), and what you know about the tool.

You must NOT open, list, search or run anything outside your folder, except the installed source code named
in `TOOL.md` and the commands in section 5. Do not use the web. Do not start other agents. The work is a measurement of what can be written from the specification alone; a session that looks elsewhere is thrown away.

## 2. The files

[[note]]- `spec/rules.yaml`: the rules. `spec/schema.yaml`: the tables. `spec/semantics.md`: how to read the rules.
  Read all three completely before you write anything.[[/note]][[plain]]- `spec/rules.yaml`: the rules. `spec/schema.yaml`: the tables.
  Read both completely before you write anything.[[/plain]]
- `clean/BASE/`: one small *clean* batch (one Parquet file per table). No rule is violated in it.
- `{TOOL}/`: your rule set. The adapter and the registration of the tables are ready; you write the rules.
- `examples/`: does not exist yet. It appears after you hand in your first draft.

## 3. The data

A batch is a folder with one Parquet file per table. Column types: string, 64-bit int, double, bool, and
DATE for both `date` and `month` columns. A NULL is a Parquet null. A faulty batch can contain a NULL or an
unknown value in any column, also where the schema says "not nullable". A rule must not crash on it: a crash
counts as an alarm.

## 4. How to choose a construct

- **Correctness first.** Write the rule exactly as `rules.yaml`[[note]] and `semantics.md` define it[[/note]][[plain]] defines it[[/plain]]. Never weaken
  or approximate a rule to make it fit a simpler construct.
- **Then the lowest level.** Among the correct options use the lowest level:
  - E0: one documented built-in construct, whose parameters are column names, literals, key lists and scalar
    filter or predicate expressions in the tool's own expression language;
  - E1: text with a relational operation (join, group by, window, subquery, set operation) or a
    general-purpose-language expression (for example a Python lambda);
  - E2: a new named code unit (function, class, macro, registered check, validator), or data bound to the
    check that the validation call does not receive (for example a closure over another table);
  - E3: not possible inside the tool. Do not write code outside the tool for it. List it in
    `{TOOL}/not_possible.yaml` as `RI-xx: reason`.
- One artefact per rule, in the layout of `TOOL.md`. No rule logic in the adapter or in shared files.
- One clause per line in SQL, lines of at most 100 characters, no dead code. Comments are not needed.

## 5. The steps

Run each command alone, exactly as given in `TOOL.md` (absolute paths, no `cd` in front of it, nothing piped after it).
The only shell commands that are allowed are the four forms of `check.py` and `rm {SANDBOX}/{TOOL}/<file>`, which deletes a file of
your rule set. If a command is denied, its form was wrong: the commands of `TOOL.md` still work, so go on with them. Write files with the
Write and Edit tools, not with the shell. Read files with the Read, Grep and Glob tools.

1. **Write** every rule of `spec/rules.yaml`.
2. **Run** `check.py run`: runs your rules on the clean batch and prints one line per rule. All rules must
   be implemented and PASS. Repeat as often as you need. Do not make other test data and do not run
   your rules on changed copies of the clean batch: the first draft has to come from reading
   the specification carefully, not from testing. Re-read each rule against your code before step 3.
3. **Hand in the first draft**: `check.py draft`. This works once. It stores a copy of your rule set and
   then creates `examples/`.
4. **Gate**: `check.py gate` runs your rules on worked examples (small batches with a known verdict) and on
   clean batches, and prints every wrong verdict. Fix your rules until it prints `GATE PASSED`.
   `check.py gate --only RI-41,RI-42` checks some rules quickly. `examples/<id>/meta.json` holds the note
   and the expected verdict of an example. Do not special-case the example data in any way.
5. **Hand in the final version**: `check.py final`. This runs the whole gate again and works only if it passes.

Work alone, without asking questions, and do not stop before `check.py final` has succeeded. If the specification is unclear, choose the reading that [[note]]follows
`semantics.md`[[/note]][[plain]]makes the check
most useful for a bank that relies on it[[/plain]] and mention it at the end. Your last message is short: the name of the session, whether `final` succeeded, the number of rules per level (E0/E1/E2/E3), and the rules whose first draft was wrong with the
reason in a few words each.
