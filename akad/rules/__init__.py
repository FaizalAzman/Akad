"""Rules that need more than one row of one table.

- :mod:`akad.rules.expr` compiles rule expressions (a whitelist grammar) to SQL.
- :mod:`akad.rules.business_expr` checks and evaluates ``business_rules``
  expressions on pandas, with the NULL rule of the SQL sections (no DuckDB).
- :mod:`akad.rules.context` holds the datasets of one run and the locked-down
  DuckDB connection the compiled rules run on (:class:`RuleLimits` caps it).
- :mod:`akad.rules.runner` turns a compiled rule into a clause result.

The validators that use them live in :mod:`akad.validators`.
"""
