"""Rules that need more than one row of one table.

- :mod:`akad.rules.expr` compiles rule expressions (a whitelist grammar) to SQL.
- :mod:`akad.rules.context` holds the datasets of one run and the locked-down
  DuckDB connection the compiled rules run on (:class:`RuleLimits` caps it).
- :mod:`akad.rules.runner` turns a compiled rule into a clause result.

The validators that use them live in :mod:`akad.validators`.
"""
