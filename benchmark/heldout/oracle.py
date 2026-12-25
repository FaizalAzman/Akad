"""Reference oracle for the held-out rules RI-51 .. RI-73, in plain pandas.

Written from spec/schema.yaml, spec/semantics.md and spec/rules.yaml only.

violations(batch) -> {rule id: DataFrame of distinct violating keys}
violated(batch)   -> {rule id: number of violating keys}, violated rules only

Treatment of NULL (S4), applied explicitly in every rule:
  * a comparison with a NULL operand is not true (also "<>");
  * in "A => B" a NULL A skips the row, a NULL B under a true A is a violation;
  * a NULL in a join column matches nothing.
"""
import pandas as pd

INSTRUMENT = ["agent_id", "contract_id", "instrument_id"]
ROW = INSTRUMENT + ["period"]
PARTY = ["counterparty_id", "period"]
PROTECTION = ["agent_id", "protection_id", "period"]

DATE_COLUMNS = {
    "period", "inception_date", "settlement_date", "interest_only_end", "legal_maturity_date",
    "next_rate_reset_date", "default_status_date", "forbearance_date", "legal_date",
    "value_date", "original_value_date",
}
MONEY_COLUMNS = {"outstanding_amount", "off_balance_amount", "off_balance_provisions", "accrued_interest"}
NUMBER_COLUMNS = MONEY_COLUMNS | {"interest_rate"}

PROPERTY_TYPES = ["Residential real estate", "Commercial real estate", "Offices and commercial premises"]


# ---------------------------------------------------------------- helpers

def table(batch, name):
    """A copy of a table with uniform dtypes; money rounded to 2 decimals (S7)."""
    df = batch[name].copy().reset_index(drop=True)
    for col in df.columns:
        if col in DATE_COLUMNS:
            df[col] = pd.to_datetime(df[col]).astype("datetime64[ns]")
        elif col in NUMBER_COLUMNS:
            df[col] = pd.to_numeric(df[col]).astype("float64")
            if col in MONEY_COLUMNS:
                df[col] = df[col].round(2)
        else:
            values = df[col].astype(object)
            df[col] = values.where(values.notna(), None)
    return df


def join(left, right, on):
    """Inner join in which a NULL join value matches nothing."""
    return left.dropna(subset=on).merge(right.dropna(subset=on), on=on, how="inner")


def has_match(left, right, left_on, right_on=None):
    """For each row of left: is there a row of right with equal, non-NULL values?"""
    right_on = right_on or left_on
    found = set(right[right_on].dropna().itertuples(index=False, name=None))
    return pd.Series(
        [row in found for row in left[left_on].itertuples(index=False, name=None)],
        index=left.index, dtype=bool,
    )


def shift_month(periods, months):
    """Move a DATE column by a number of calendar months."""
    if len(periods) == 0:
        return periods
    return (periods + pd.DateOffset(months=months)).astype("datetime64[ns]")


def month_end(periods):
    """Reference date: the last calendar day of the month."""
    if len(periods) == 0:
        return periods
    return periods + pd.offsets.MonthEnd(0)


def with_previous(df, entity):
    """Pair each row with the row(s) of the same entity one month earlier (columns *_prev), S8."""
    previous = df.copy()
    previous["period"] = shift_month(previous["period"], 1)
    on = entity + ["period"]
    previous = previous.rename(columns={c: c + "_prev" for c in previous.columns if c not in on})
    return join(df, previous, on)


def differs(a, b):
    """a <> b, true only when both are non-NULL."""
    return a.notna() & b.notna() & (a != b)


def keys(df, bad, key):
    """Distinct, sorted violating keys."""
    out = df.loc[bad, key].drop_duplicates()
    return out.sort_values(key).reset_index(drop=True)


# ---------------------------------------------------------------- one row

def ri_51(batch):
    """settlement_date is not NULL => settlement_date >= inception_date."""
    df = table(batch, "instrument")
    guard = df["settlement_date"].notna()
    ok = df["settlement_date"] >= df["inception_date"]
    return keys(df, guard & ~ok, ROW)


def ri_52(batch):
    """interest_only_end is not NULL and settlement_date is not NULL => interest_only_end >= settlement_date."""
    df = table(batch, "instrument")
    guard = df["interest_only_end"].notna() & df["settlement_date"].notna()
    ok = df["interest_only_end"] >= df["settlement_date"]
    return keys(df, guard & ~ok, ROW)


def ri_53(batch):
    """legal_date is not NULL => legal_date <= the reference date (last day) of t."""
    df = table(batch, "counterparty")
    guard = df["legal_date"].notna()
    ok = df["legal_date"] <= month_end(df["period"])
    return keys(df, guard & ~ok, PARTY)


def ri_54(batch):
    """default_status_date is NULL and default_status <> 'Non-applicable' => default_status = 'Not in default'."""
    df = table(batch, "counterparty_default")
    status = df["default_status"]
    guard = df["default_status_date"].isna() & status.notna() & (status != "Non-applicable")
    ok = status == "Not in default"
    return keys(df, guard & ~ok, PARTY)


def ri_55(batch):
    """off_balance_amount > 0 and outstanding_amount = 0 => securitisation_type <> 'Traditional'."""
    df = table(batch, "financial")
    guard = (df["off_balance_amount"] > 0) & (df["outstanding_amount"] == 0)
    ok = df["securitisation_type"].notna() & (df["securitisation_type"] != "Traditional")
    return keys(df, guard & ~ok, ROW)


def ri_56(batch):
    """performing_status = 'Non-applicable' => recognition = 'Entirely derecognised'."""
    df = table(batch, "accounting")
    guard = df["performing_status"] == "Non-applicable"
    ok = df["recognition"] == "Entirely derecognised"
    return keys(df, guard & ~ok, ROW)


# ---------------------------------------------------------------- a group of rows

def ri_57(batch):
    """For every instrument, counterparty and month: not both role 'Creditor' and role 'Debtor'."""
    df = table(batch, "counterparty_instrument")
    group = INSTRUMENT + ["counterparty_id", "period"]
    creditor = df[df["role"] == "Creditor"]
    debtor = df[df["role"] == "Debtor"]
    bad = has_match(creditor, debtor, group)
    return keys(creditor, bad, group)


# ---------------------------------------------------------------- two or more tables

def ri_58(batch):
    """next_rate_reset_date and legal_maturity_date not NULL and legal_maturity_date > last day of t => legal_maturity_date >= next_rate_reset_date."""
    fin = table(batch, "financial")[ROW + ["next_rate_reset_date"]]
    ins = table(batch, "instrument")[ROW + ["legal_maturity_date"]]
    df = join(fin, ins, ROW)
    maturity, reset = df["legal_maturity_date"], df["next_rate_reset_date"]
    guard = reset.notna() & maturity.notna() & (maturity > month_end(df["period"]))
    ok = maturity >= reset
    return keys(df, guard & ~ok, ROW)


def ri_59(batch):
    """default_status neither 'Not in default' nor 'Non-applicable' => accounting performing_status = 'Non-performing' (months with an accounting row)."""
    fin = table(batch, "financial")[ROW + ["default_status"]]
    acc = table(batch, "accounting")[ROW + ["performing_status"]]
    df = join(fin, acc, ROW)
    status = df["default_status"]
    guard = status.notna() & ~status.isin(["Not in default", "Non-applicable"])
    ok = df["performing_status"] == "Non-performing"
    return keys(df, guard & ~ok, ROW)


def ri_60(batch):
    """securitisation_type = 'Traditional' and a 'Creditor' of sector 'FVC' => at least one 'Originator'."""
    fin = table(batch, "financial")
    roles = table(batch, "counterparty_instrument")
    party = table(batch, "counterparty")
    fvc = party[party["sector"] == "FVC"]
    creditors = roles[roles["role"] == "Creditor"]
    fvc_creditors = creditors[has_match(creditors, fvc, PARTY)]
    originators = roles[roles["role"] == "Originator"]
    guard = (fin["securitisation_type"] == "Traditional") & has_match(fin, fvc_creditors, ROW)
    ok = has_match(fin, originators, ROW)
    return keys(fin, guard & ~ok, ROW)


def _accounting_with_financial(batch):
    acc = table(batch, "accounting")[ROW + ["recognition", "off_balance_provisions"]]
    fin = table(batch, "financial")[ROW + ["off_balance_amount"]]
    return join(acc, fin, ROW)


def ri_61(batch):
    """recognition 'Entirely recognised' or 'Continuing involvement' => (off_balance_amount is not NULL exactly when off_balance_provisions is not NULL)."""
    df = _accounting_with_financial(batch)
    guard = df["recognition"].isin(["Entirely recognised", "Continuing involvement"])
    ok = df["off_balance_amount"].notna() == df["off_balance_provisions"].notna()
    return keys(df, guard & ~ok, ROW)


def ri_62(batch):
    """off_balance_provisions is not NULL => off_balance_provisions <= off_balance_amount."""
    df = _accounting_with_financial(batch)
    guard = df["off_balance_provisions"].notna()
    ok = df["off_balance_provisions"] <= df["off_balance_amount"]
    return keys(df, guard & ~ok, ROW)


def ri_63(batch):
    """interest_rate not NULL and country of the observed agent in ('DE','FR','IT') => accrued_interest is not NULL."""
    fin = table(batch, "financial")
    party = table(batch, "counterparty")
    listed = party[party["country"].isin(["DE", "FR", "IT"])]
    guard = fin["interest_rate"].notna() & has_match(fin, listed, ["agent_id", "period"], PARTY)
    ok = fin["accrued_interest"].notna()
    return keys(fin, guard & ~ok, ROW)


def ri_64(batch):
    """Every accounting row has a financial row of the same instrument and the same period."""
    acc = table(batch, "accounting")
    fin = table(batch, "financial")
    return keys(acc, ~has_match(acc, fin, ROW), ROW)


def ri_65(batch):
    """ultimate_parent_id is not NULL => the counterparty table has a row of the same period with that counterparty_id."""
    df = table(batch, "counterparty")
    guard = df["ultimate_parent_id"].notna()
    ok = has_match(df, df, ["ultimate_parent_id", "period"], PARTY)
    return keys(df, guard & ~ok, PARTY)


def ri_66(batch):
    """provider_id is not NULL => the counterparty table has a row of the same period with that counterparty_id."""
    df = table(batch, "protection")
    party = table(batch, "counterparty")
    guard = df["provider_id"].notna()
    ok = has_match(df, party, ["provider_id", "period"], PARTY)
    return keys(df, guard & ~ok, PROTECTION)


# ---------------------------------------------------------------- two months

def ri_67(batch):
    """default_status at t <> at t-1 => default_status_date at t > default_status_date at t-1."""
    df = with_previous(table(batch, "financial")[ROW + ["default_status", "default_status_date"]], INSTRUMENT)
    guard = differs(df["default_status"], df["default_status_prev"])
    ok = df["default_status_date"] > df["default_status_date_prev"]
    return keys(df, guard & ~ok, ROW)


def ri_68(batch):
    """legal_date changes between t-1 and t exactly when legal_status changes."""
    df = with_previous(table(batch, "counterparty")[PARTY + ["legal_status", "legal_date"]], ["counterparty_id"])
    date, date_prev = df["legal_date"], df["legal_date_prev"]
    # NULL-safe for legal_date: NULL/date is a change, NULL/NULL is not.
    date_changed = (date.isna() != date_prev.isna()) | differs(date, date_prev)
    status, status_prev = df["legal_status"], df["legal_status_prev"]
    status_changed = differs(status, status_prev)
    # two implications (S4): date changed => status changed; status changed => date changed
    bad = (date_changed & ~status_changed) | (status_changed & ~date_changed)
    return keys(df, bad, PARTY)


def ri_69(batch):
    """value_date at t >= value_date at t-1."""
    df = with_previous(table(batch, "protection")[PROTECTION + ["value_date"]], ["agent_id", "protection_id"])
    ok = df["value_date"] >= df["value_date_prev"]
    return keys(df, ~ok, PROTECTION)


def _changed_without_forbearance(batch, column):
    """RI-70 / RI-71: a change of `column` needs forbearance_date > last day of t-1."""
    df = with_previous(table(batch, "instrument")[ROW + [column]], INSTRUMENT)
    df = df[differs(df[column], df[column + "_prev"])].copy()
    # the accounting month: last month of the quarter that contains t
    df["quarter_end"] = pd.to_datetime(
        [t + pd.DateOffset(months=(3 - t.month) % 3) for t in df["period"]]
    ).astype("datetime64[ns]")
    acc = table(batch, "accounting")[ROW + ["forbearance_date"]].rename(columns={"period": "quarter_end"})
    df = join(df, acc, INSTRUMENT + ["quarter_end"])  # no accounting row: not checked
    last_day_previous = month_end(shift_month(df["period"], -1))
    ok = df["forbearance_date"] > last_day_previous
    return keys(df, ~ok, ROW)


def ri_70(batch):
    """project_finance_loan changes from t-1 to t => forbearance_date (quarter of t) > last day of t-1."""
    return _changed_without_forbearance(batch, "project_finance_loan")


def ri_71(batch):
    """repayment_rights changes from t-1 to t => forbearance_date (quarter of t) > last day of t-1."""
    return _changed_without_forbearance(batch, "repayment_rights")


def ri_72(batch):
    """Protection secures one and the same instrument in t and t-1 => original_value_date at t = at t-1."""
    links = table(batch, "instrument_protection")
    link_key = INSTRUMENT + ["protection_id"]
    both = with_previous(links[link_key + ["period"]], link_key)
    df = with_previous(table(batch, "protection")[PROTECTION + ["original_value_date"]], ["agent_id", "protection_id"])
    guard = has_match(df, both, PROTECTION)
    now, before = df["original_value_date"], df["original_value_date_prev"]
    ok = now.notna() & before.notna() & (now == before)
    return keys(df, guard & ~ok, PROTECTION)


# ---------------------------------------------------------------- allowed changes of a state

def ri_73(batch):
    """protection_type changes between t-1 and t => old and new value are both real estate / premises types."""
    df = with_previous(table(batch, "protection")[PROTECTION + ["protection_type"]], ["agent_id", "protection_id"])
    guard = differs(df["protection_type"], df["protection_type_prev"])
    ok = df["protection_type"].isin(PROPERTY_TYPES) & df["protection_type_prev"].isin(PROPERTY_TYPES)
    return keys(df, guard & ~ok, PROTECTION)


# ---------------------------------------------------------------- interface

RULES = {f"RI-{n}": globals()[f"ri_{n}"] for n in range(51, 74)}


def violations(batch: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """All rules: rule id -> DataFrame of distinct violating keys (empty if the rule holds)."""
    return {rule_id: rule(batch) for rule_id, rule in RULES.items()}


def violated(batch: dict[str, pd.DataFrame]) -> dict[str, int]:
    """Rule id -> number of violating keys, only for violated rules."""
    return {rule_id: len(df) for rule_id, df in violations(batch).items() if len(df)}
