# Your tool: Akad 3.4.0 (a YAML data contract, checked with DuckDB)

Run the commands of the guide like this:

    {PYTHON} {SANDBOX}/check.py run        (or: draft | gate | gate --only RI-xx,RI-yy | final)

Installed source: `{SITE}/akad`. Documentation: `docs/rule-types.md` (read it completely) and
`docs/contract-reference.md`. Links to other pages in them do not work here.

- `akad/contracts/book.yaml`: the contract. The datasets and the batch periods are declared; add your rules in the sections
  `row_rules`, `aggregate_rules`, `reconciliation_rules`, `temporal_rules` and `transition_rules`. **Name every
  entry of rule RI-xx `RI-xx`** (or `RI-xx-a`, `RI-xx-b` if a rule needs several).
- The primary dataset is `{PRIMARY}`; a rule can name it by that name too. The adapter passes the months of the batch as `periods`.
- `akad/validators/RI_xx.py`: only if a rule cannot be written in the contract. The module defines a subclass of
  `akad.validators.base.Validator` or `ContextValidator` and `VALIDATOR = <an instance>`; its clause results carry `rule_id="RI-xx"`.

Levels: an entry of the contract is E0, a validator class of your own is E2.

`book.yaml` holds one rule as a pattern (`RI-00`). It is not a rule; delete it.
