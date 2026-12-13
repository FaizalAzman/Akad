"""The rule expression compiler (akad.rules.expr).

Expressions are parsed with `ast` against a whitelist and compiled to DuckDB
SQL. Most tests EXECUTE the compiled SQL in DuckDB, so they check what the SQL
means and not only how it is spelled.
"""
from __future__ import annotations

import datetime as dt

import duckdb
import pytest

from akad.rules.expr import (
    ExpressionError,
    Scope,
    Tolerance,
    check_expression,
    guard,
    literal,
    quote,
    to_sql,
    violated,
)

COLUMNS = frozenset({
    "dpd", "stage", "account", "amount", "d1", "d2", "period", "flag", "name", "a", "b", "x",
})

# type of each column when a test gives no value for it
_DEFAULTS = {
    "name": "CAST(NULL AS VARCHAR)", "account": "CAST(NULL AS VARCHAR)",
    "d1": "CAST(NULL AS DATE)", "d2": "CAST(NULL AS DATE)", "period": "CAST(NULL AS DATE)",
    "flag": "CAST(NULL AS BOOLEAN)",
}

ONE_TABLE = Scope(tables={"t": ("t", COLUMNS)}, default="t")
TWO_TABLES = Scope(tables={"left": ("l", COLUMNS), "right": ("r", COLUMNS)})


def run(sql: str, **values: str):
    """Evaluate compiled SQL against one row. Values are SQL text; unset columns are NULL."""
    cols = {c: _DEFAULTS.get(c, "CAST(NULL AS DOUBLE)") for c in sorted(COLUMNS)} | values
    select = ", ".join(f"{v} AS {c}" for c, v in cols.items())
    query = f"SELECT {sql} FROM (SELECT {select}) t"  # noqa: S608
    return duckdb.sql(query).fetchall()[0][0]


def ev(text: str, **values: str):
    return run(to_sql(text, ONE_TABLE), **values)


class TestOperators:
    @pytest.mark.parametrize(("text", "expected"), [
        ("a == b", False), ("a != b", True), ("a < b", True),
        ("a <= b", True), ("a > b", False), ("a >= b", False),
    ])
    def test_comparisons(self, text, expected):
        assert ev(text, a="1", b="2") is expected

    @pytest.mark.parametrize(("text", "expected"), [
        ("a == b", True), ("a <= b", True), ("a >= b", True), ("a < b", False), ("a != b", False),
    ])
    def test_equal_operands(self, text, expected):
        assert ev(text, a="3", b="3") is expected

    def test_and_or_not(self):
        assert ev("flag and a > 1", flag="TRUE", a="2") is True
        assert ev("flag and a > 1", flag="FALSE", a="2") is False
        assert ev("flag or a > 1", flag="FALSE", a="0") is False
        assert ev("flag or a > 1", flag="FALSE", a="5") is True
        assert ev("not flag", flag="TRUE") is False
        assert ev("not (a > 1 and b > 1)", a="2", b="0") is True

    @pytest.mark.parametrize(("text", "expected"), [
        ("a + b", 12), ("a - b", 8), ("a * b", 20), ("a / b", 5),
        ("-a", -10), ("a - b * 2", 6), ("(a - b) * 2", 16),
    ])
    def test_arithmetic(self, text, expected):
        assert ev(text, a="10", b="2") == expected

    def test_unary_plus(self):
        assert ev("+a", a="4") == 4

    def test_chained_comparison(self):
        assert ev("1 < a < 5", a="3") is True
        assert ev("1 < a < 5", a="5") is False
        assert ev("1 < a < 5", a="1") is False
        assert ev("0 <= a <= 5 < b", a="5", b="6") is True

    def test_in_numbers(self):
        assert ev("stage in (1, 2)", stage="2") is True
        assert ev("stage in (1, 2)", stage="3") is False
        assert ev("stage in [1, 2]", stage="1") is True

    def test_not_in_numbers(self):
        assert ev("stage not in (1, 2)", stage="3") is True
        assert ev("stage not in (1, 2)", stage="1") is False

    def test_in_negative_number(self):
        assert ev("a in (-1, 2)", a="-1") is True

    def test_in_strings(self):
        assert ev("account in ('ECL_S1', 'ECL_S2')", account="'ECL_S2'") is True
        assert ev("account in ('ECL_S1', 'ECL_S2')", account="'GL'") is False
        assert ev("account not in ('ECL_S1', 'ECL_S2')", account="'GL'") is True

    def test_string_with_single_quote(self):
        assert ev('name == "O\'Brien"', name="'O''Brien'") is True
        assert ev('name == "O\'Brien"', name="'OBrien'") is False

    def test_in_string_with_single_quote(self):
        assert ev('name in ("O\'Brien", "x")', name="'O''Brien'") is True

    def test_boolean_literals(self):
        assert ev("flag == True", flag="TRUE") is True
        assert ev("flag == False", flag="TRUE") is False
        assert ev("True") is True
        assert ev("False or flag", flag="TRUE") is True


class TestFunctions:
    def test_period_of(self):
        # date_trunc on a TIMESTAMP returns DATE before DuckDB 1.5 and TIMESTAMP from 1.5 on.
        assert ev("period_of(d1)", d1="DATE '2024-06-17'") in (dt.datetime(2024, 6, 1), dt.date(2024, 6, 1))

    def test_period_end(self):
        assert ev("period_end(d1)", d1="DATE '2024-02-10'") == dt.date(2024, 2, 29)

    def test_period_end_non_leap(self):
        assert ev("period_end(d1)", d1="DATE '2023-02-10'") == dt.date(2023, 2, 28)

    def test_days_in_period(self):
        assert ev("days_in_period(d1)", d1="DATE '2024-02-10'") == 29
        assert ev("days_in_period(d1)", d1="DATE '2024-06-10'") == 30

    def test_days_between(self):
        assert ev("days_between(d1, d2)", d1="DATE '2024-06-01'", d2="DATE '2024-06-30'") == 29
        assert ev("days_between(d1, d2)", d1="DATE '2024-06-30'", d2="DATE '2024-06-01'") == -29

    def test_days_between_with_period_end(self):
        assert ev("days_between(d1, period_end(d1))", d1="DATE '2024-06-10'") == 20

    def test_isnull_notnull(self):
        assert ev("isnull(a)") is True
        assert ev("isnull(a)", a="1") is False
        assert ev("notnull(a)") is False
        assert ev("notnull(a)", a="1") is True

    def test_coalesce(self):
        assert ev("coalesce(a, 0)") == 0
        assert ev("coalesce(a, 0)", a="7") == 7
        assert ev("coalesce(a, b, 9)", b="4") == 4


class TestNullRule:
    def test_guard_null_is_false(self):
        assert run(guard("dpd > 90", ONE_TABLE)) is False

    def test_guard_true_and_false(self):
        assert run(guard("dpd > 90", ONE_TABLE), dpd="95") is True
        assert run(guard("dpd > 90", ONE_TABLE), dpd="10") is False

    def test_guard_none_selects_every_row(self):
        assert guard(None, ONE_TABLE) == "TRUE"

    def test_violated_null_is_a_violation(self):
        sql = violated("dpd > 90", ONE_TABLE)
        assert run(sql) is True

    def test_violated_follows_the_assertion(self):
        sql = violated("dpd > 90", ONE_TABLE)
        assert run(sql, dpd="10") is True
        assert run(sql, dpd="95") is False

    def test_isnull_escape_hatch(self):
        sql = violated("isnull(dpd) or dpd > 90", ONE_TABLE)
        assert run(sql) is False


class TestTolerance:
    def test_round_equal(self):
        sql = to_sql("a == b", ONE_TABLE, Tolerance(round=2))
        assert run(sql, a="10.004", b="10.0") is True
        assert run(sql, a="10.006", b="10.0") is False

    def test_abs_equal(self):
        sql = to_sql("a == b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.4", b="10.0") is True
        assert run(sql, a="10.6", b="10.0") is False
        assert run(sql, a="9.6", b="10.0") is True
        assert run(sql, a="9.4", b="10.0") is False

    def test_abs_greater_equal(self):
        sql = to_sql("a >= b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="9.6", b="10.0") is True
        assert run(sql, a="9.4", b="10.0") is False

    def test_abs_less_equal(self):
        sql = to_sql("a <= b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.4", b="10.0") is True
        assert run(sql, a="10.6", b="10.0") is False

    def test_abs_not_equal(self):
        sql = to_sql("a != b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.4", b="10.0") is False
        assert run(sql, a="10.6", b="10.0") is True

    def test_strict_comparisons_ignore_slack(self):
        sql = to_sql("a > b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.2", b="10.0") is True
        assert run(sql, a="10.0", b="10.0") is False

    def test_no_tolerance_is_exact(self):
        sql = to_sql("a == b", ONE_TABLE)
        assert run(sql, a="10.004", b="10.0") is False

    def test_tolerance_reaches_every_comparison(self):
        sql = to_sql("a == b and b == a", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.4", b="10.0") is True

    def test_tolerance_applies_in_violated(self):
        sql = violated("a == b", ONE_TABLE, Tolerance(abs=0.5))
        assert run(sql, a="10.4", b="10.0") is False
        assert run(sql, a="10.6", b="10.0") is True


class TestScoping:
    def test_unknown_column(self):
        with pytest.raises(ExpressionError, match="unknown column 'nope'"):
            to_sql("nope > 1", ONE_TABLE)

    def test_unknown_qualified_column(self):
        with pytest.raises(ExpressionError, match="unknown column"):
            to_sql("left.nope > 1", TWO_TABLES)

    def test_unknown_prefix(self):
        with pytest.raises(ExpressionError, match="unknown prefix 'other'"):
            to_sql("other.dpd > 1", TWO_TABLES)

    def test_bare_name_needs_qualifier_without_default(self):
        with pytest.raises(ExpressionError, match="must be qualified"):
            to_sql("dpd > 1", TWO_TABLES)

    def test_qualified_names_in_two_tables(self):
        sql = to_sql("left.dpd == right.dpd", TWO_TABLES)
        assert duckdb.sql(
            f"SELECT {sql} FROM (SELECT 5 AS dpd) l, (SELECT 5 AS dpd) r"  # noqa: S608
        ).fetchall()[0][0] is True

    def test_columns_none_accepts_any_name(self):
        scope = Scope(tables={"t": ("t", None)}, default="t")
        assert to_sql("anything > 1", scope) == '(t."anything" > 1)'

    def test_names_resolve_a_bare_measure(self):
        scope = Scope(names={"m": 'g."m"'})
        assert to_sql("m > 1", scope) == '(g."m" > 1)'

    def test_names_resolve_a_qualified_measure(self):
        scope = Scope(names={("s", "m"): "X"})
        assert to_sql("s.m > 1", scope) == "(X > 1)"

    def test_unknown_name_without_tables(self):
        with pytest.raises(ExpressionError, match="unknown name 'zzz'"):
            to_sql("zzz > 1", Scope(names={"m": "1"}))

    def test_measure_beside_columns(self):
        scope = Scope(tables={"t": ("t", COLUMNS)}, default="t", names={"m": "7"})
        assert run(to_sql("m + dpd", scope), dpd="3") == 10


class TestRejectedSyntax:
    @pytest.mark.parametrize("text", [
        "__import__('os')",
        "x.y.z",
        "x[0]",
        "lambda: 1",
        "f(x)",
        "x if y else z",
        "x ** 2",
        "x is None",
        "x == None",
        "len(x)",
        "coalesce(x)",
        "period_of(a, b)",
        "isnull(x=1)",
        "x in y",
        "x in ()",
        "a; b",
        "",
        "x.notnull()",
        "[i for i in x]",
        "x % 2",
        "~x",
    ])
    def test_outside_the_grammar(self, text):
        with pytest.raises(ExpressionError):
            check_expression(text)

    def test_error_is_a_value_error(self):
        assert issubclass(ExpressionError, ValueError)

    def test_function_error_lists_the_allowed_ones(self):
        with pytest.raises(ExpressionError, match="period_of"):
            check_expression("len(x)")

    def test_in_with_a_column_inside_the_list(self):
        with pytest.raises(ExpressionError, match="literals"):
            check_expression("x in (1, y)")


# every where / expect / match_where / cond / requires string of design.md section 9.2
DESIGN_EXPRESSIONS = [
    # business rules
    "not (dpd > 90) or impaired_flag",
    "not (dpd > 30) or stage >= 2",
    # RI-27
    "account in ('ECL_S1', 'ECL_S2')",
    "account == 'REG_RESERVE'",
    "account == 'FLOOR_BASE'",
    "account == 'ECL_S3'",
    "ecl12 + rr >= 0.01 * (base - ecl3)",
    # RI-29
    "stage in (1, 2)",
    "not floor_excluded",
    "stage == 3",
    "s.ecl12 + g.rr >= 0.01 * (s.base - s.ecl3)",
    # RI-33
    "rr_flag",
    "right.event_date <= period_end(left.period)",
    # RI-34
    "stage >= 2 and not ccris_rr_flag",
    "not moratorium_only and not akpk_flag",
    "period_of(right.event_date) == left.period\n"
    "and not (left.segment == 'retail' and right.retail_rate_increase_rm < 50)",
    # RI-36
    "right.due_date <= period_end(left.period)\n"
    "and (isnull(right.paid_date) or right.paid_date > period_end(left.period)\n"
    "     or right.amount_paid < right.amount_due)",
    "notnull(right.moratorium_start)",
    "mor.n > 0 or dpd == coalesce(days_between(u.oldest_due, period_end(period)), 0)",
    # RI-38, RI-39, RI-45
    "outstanding_balance > 0 and status == 'active'",
    "line == 'opening'",
    "line == 'closing'",
    "cur.amount == prev.amount",
    "moratorium_flag",
    # RI-41, RI-42, RI-44
    "period_of(right.event_date) == left.period",
    "period_paid_in_full and on_revised_terms",
    "period_paid_in_full",
    "segment == 'retail'",
]


class TestDesignExpressions:
    @pytest.mark.parametrize("text", DESIGN_EXPRESSIONS)
    def test_accepted(self, text):
        check_expression(text)

    def test_multi_line_expression_runs(self):
        text = "a > 1\nand b > 1"
        assert ev(text, a="2", b="2") is True
        assert ev(text, a="2", b="0") is False


class TestQuoteAndLiteral:
    @pytest.mark.parametrize("name", ["a b", 'x"; DROP', "1abc", "", "a-b"])
    def test_quote_rejects_non_identifiers(self, name):
        with pytest.raises(ExpressionError):
            quote(name)

    def test_quote_accepts_identifiers(self):
        assert quote("period_1") == '"period_1"'

    @pytest.mark.parametrize(("value", "sql"), [
        (True, "TRUE"), (False, "FALSE"), (3, "3"), (2.5, "2.5"),
        ("abc", "'abc'"), ("it's", "'it''s'"), (None, "NULL"),
    ])
    def test_literal(self, value, sql):
        assert literal(value) == sql

    def test_literal_rejects_other_types(self):
        with pytest.raises(ExpressionError):
            literal([1])
