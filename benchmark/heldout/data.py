"""Data of the held-out rule set: a small example book, large clean books and faulty batches.

    python heldout/data.py examples     # runs/examples/<id>/ from examples.yaml, and runs/clean/BASE
    python heldout/data.py batches      # runs/batches: clean books and three faulty batches per rule

The clean books put valid rows on the thresholds of the rules on purpose (a settlement on the day of
inception, a provision equal to the off-balance amount, legal proceedings that start on the last day
of the month), so a rule that is off by one raises a false alarm.

Each rule has three faults: `a` breaks it plainly, `b` breaks it by the smallest step (one day, one
cent, one row), `c` breaks it through a NULL, a missing row or its less obvious side. A fault may
break other rules too; the oracle says which.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from heldout import batchio  # noqa: E402

D = pd.Timestamp
MONTHS = [D(f"2024-{m:02d}-01") for m in range(3, 10)]                      # 2024-03 .. 2024-09
QUARTER_ENDS = [m for m in MONTHS if m.month % 3 == 0]
INSTRUMENT = ["agent_id", "contract_id", "instrument_id"]
REAL_ESTATE = ["Residential real estate", "Commercial real estate", "Offices and commercial premises"]
DAY = pd.Timedelta(days=1)
SCHEMA = batchio.schema()


def month_end(month: pd.Timestamp) -> pd.Timestamp:
    return month + pd.offsets.MonthEnd(0)


def frame(table: str, rows: list[dict]) -> pd.DataFrame:
    """Rows of one table with the columns and dtypes of the schema."""
    out = pd.DataFrame(rows, columns=list(SCHEMA[table]["columns"]))
    for column, spec in SCHEMA[table]["columns"].items():
        if spec["type"] in ("date", "month"):
            out[column] = pd.to_datetime(out[column]).astype("datetime64[ns]")
        elif spec["type"] == "float":
            out[column] = out[column].astype("float64")
        else:
            out[column] = out[column].astype(object)
    return out


# ── the example book ───────────────────────────────────────────────────────
def base_batch() -> dict[str, pd.DataFrame]:
    """Five instruments, small enough to read by eye, clean under all 23 rules.

    K1/1  agent BANK-DE, a plain term loan; its provision equals its off-balance amount
    K1/2  agent BANK-DE, a loan in default from 2024-05 (secured by P1)
    K2/1  agent BANK-SE (not in the euro area), no accrued interest (secured by P2)
    K3/1  agent BANK-DE, traditionally securitised: creditor FVC-1, originator BANK-DE
    K4/1  agent BANK-DE, renegotiated on 2024-05-10: its project-finance mark changes in 2024-05
    """
    loans = [("BANK-DE", "K1", "1"), ("BANK-DE", "K1", "2"), ("BANK-SE", "K2", "1"),
             ("BANK-DE", "K3", "1"), ("BANK-DE", "K4", "1")]
    tables: dict[str, list[dict]] = {name: [] for name in SCHEMA}
    for month in MONTHS:
        for agent, contract, number in loans:
            key = {"agent_id": agent, "contract_id": contract, "instrument_id": number, "period": month}
            loan = contract + "/" + number
            tables["instrument"].append({
                **key, "inception_date": D("2022-04-15"), "settlement_date": D("2022-04-20"),
                "interest_only_end": D("2023-04-20") if loan == "K1/1" else None,
                "legal_maturity_date": D("2030-04-15"),
                "project_finance_loan": "Project finance loan" if loan == "K4/1" and month >= D("2024-05-01")
                else "Non-project finance loan",
                "repayment_rights": "Other"})
            default = loan == "K1/2" and month >= D("2024-05-01")
            off = {"K1/1": 500.0, "K1/2": 0.0, "K2/1": None, "K3/1": None, "K4/1": 2_000.0}[loan]
            tables["financial"].append({
                **key, "interest_rate": 0.04, "next_rate_reset_date": D("2025-01-15"),
                "default_status": "Unlikely to pay" if default else "Not in default",
                "default_status_date": D("2024-05-17") if default else D("2022-04-15"),
                "outstanding_amount": 100_000.0, "off_balance_amount": off,
                "securitisation_type": "Traditional" if loan == "K3/1" else "Not securitised",
                "accrued_interest": None if agent == "BANK-SE" else 120.0})
            if month in QUARTER_ENDS:
                tables["accounting"].append({
                    **key, "recognition": "Entirely derecognised" if loan == "K3/1" else "Entirely recognised",
                    "performing_status": "Non-performing" if default else
                    "Non-applicable" if loan == "K3/1" else "Performing",
                    "off_balance_provisions": {"K1/1": 500.0, "K1/2": 0.0, "K4/1": 25.0}.get(loan),
                    "forbearance_date": D("2024-05-10") if loan == "K4/1" and month >= D("2024-06-01")
                    else D("2022-04-15")})
            roles = [("FVC-1" if loan == "K3/1" else agent, "Creditor"), (agent, "Servicer"),
                     ("FIRM-1" if number == "1" else "FIRM-2", "Debtor")]
            if loan == "K3/1":
                roles.append(("BANK-DE", "Originator"))
            for party, role in roles:
                tables["counterparty_instrument"].append({**key, "counterparty_id": party, "role": role})
        for agent, item, provider, kind, loan_key in (
                ("BANK-DE", "P1", None, "Residential real estate", ("K1", "2")),
                ("BANK-SE", "P2", "GUAR-1", "Financial guarantee", ("K2", "1"))):
            tables["protection"].append({
                "agent_id": agent, "protection_id": item, "period": month, "provider_id": provider,
                "protection_type": "Commercial real estate" if item == "P1" and month >= D("2024-06-01") else kind,
                "value_date": D("2024-06-20") if month >= D("2024-06-01") else D("2023-12-31"),
                "original_value_date": D("2022-04-15")})
            tables["instrument_protection"].append({
                "agent_id": agent, "contract_id": loan_key[0], "instrument_id": loan_key[1],
                "protection_id": item, "period": month})
        for party, sector, country, parent in (
                ("BANK-DE", "Bank", "DE", None), ("BANK-SE", "Bank", "SE", None), ("FVC-1", "FVC", "IT", None),
                ("FIRM-1", "Company", "DE", "HOLD-1"), ("FIRM-2", "Company", "PL", None),
                ("HOLD-1", "Company", "FR", None), ("GUAR-1", "Bank", "FR", None)):
            legal = party == "FIRM-2" and month >= D("2024-06-01")
            tables["counterparty"].append({
                "counterparty_id": party, "period": month, "sector": sector, "country": country,
                "ultimate_parent_id": parent,
                "legal_status": "Under judicial administration" if legal else "No legal actions",
                "legal_date": D("2024-06-12") if legal else None})
            if sector == "Company":
                bad = party == "FIRM-2" and month >= D("2024-05-01")
                tables["counterparty_default"].append({
                    "counterparty_id": party, "period": month,
                    "default_status": "Unlikely to pay" if bad else "Not in default",
                    "default_status_date": D("2024-05-17") if bad else None})
    return {name: frame(name, rows) for name, rows in tables.items()}


def _match(table: pd.DataFrame, where: dict) -> pd.Series:
    mask = pd.Series(True, index=table.index)
    for column, value in where.items():
        values = value if isinstance(value, list) else [value]
        if pd.api.types.is_datetime64_any_dtype(table[column]):
            values = [D(v) for v in values]
        mask &= table[column].isin(values)
    if not mask.any():
        raise ValueError(f"no row matches {where}")
    return mask


def _value(table: pd.DataFrame, column: str, value):
    if pd.api.types.is_datetime64_any_dtype(table[column]):
        return pd.NaT if value is None else D(value)
    return value


def apply_example(case: dict) -> dict[str, pd.DataFrame]:
    """The example book with the edits of one case, in the order set, delete, add.

    set:    {table: [{where: {...}, values: {...}}]}
    delete: {table: [{...}]}
    add:    {table: [{like: {...}, values: {...}}]}     a copy of the first matching row, changed
    """
    batch = base_batch()
    case = copy.deepcopy(case)
    for name, edits in (case.get("set") or {}).items():
        for edit in edits:
            mask = _match(batch[name], edit["where"])
            for column, value in edit["values"].items():
                batch[name].loc[mask, column] = _value(batch[name], column, value)
    for name, wheres in (case.get("delete") or {}).items():
        for where in wheres:
            batch[name] = batch[name][~_match(batch[name], where)].reset_index(drop=True)
    for name, additions in (case.get("add") or {}).items():
        for addition in additions:
            row = batch[name][_match(batch[name], addition["like"])].iloc[[0]].copy()
            for column, value in addition["values"].items():
                row[column] = _value(batch[name], column, value)
            batch[name] = frame(name, pd.concat([batch[name], row], ignore_index=True).to_dict("records"))
    return batch


# ── large books ────────────────────────────────────────────────────────────
def book(seed: int, loans: int = 1_500) -> dict[str, pd.DataFrame]:
    """A clean book. Every random draw is per entity, then expanded over the months."""
    rng = np.random.default_rng(seed)
    agents = ["BANK-DE", "BANK-FR", "BANK-SE"]
    country = {"BANK-DE": "DE", "BANK-FR": "FR", "BANK-SE": "SE"}
    firms = [f"FIRM-{i:04d}" for i in range(loans // 2)]
    fvcs, holds = ["FVC-1", "FVC-2"], [f"HOLD-{i:02d}" for i in range(20)]
    t: dict[str, list[dict]] = {name: [] for name in SCHEMA}
    numbered = dict.fromkeys(agents, 0)

    def pick(options, p=None):
        return options[int(rng.choice(len(options), p=p))]

    def day(first: str, span: int) -> pd.Timestamp:
        return D(first) + int(rng.integers(0, span)) * DAY

    for i in range(loans):
        agent = pick(agents)
        # the same contract and instrument numbers occur under every agent: all three columns are the key
        number, numbered[agent] = numbered[agent], numbered[agent] + 1
        key = {"agent_id": agent, "contract_id": f"K{number // 3:04d}", "instrument_id": str(number % 3 + 1)}
        inception = day("2019-01-01", 1700)
        settled = rng.random() < 0.95
        settlement = inception + int(rng.choice([0, 1, 5, 30])) * DAY if settled else None
        only_end = (settlement or inception) + int(rng.choice([0, 180, 365])) * DAY if rng.random() < 0.3 else None
        matured = rng.random() < 0.04                                  # past its maturity, still on the book
        maturity = None if rng.random() < 0.05 else day("2023-10-01", 120) if matured else day("2027-01-01", 3000)
        reset = None if rng.random() < 0.3 else maturity if maturity is not None and not matured \
            and rng.random() < 0.2 else day("2024-10-15", 700)
        renegotiated = pick([None, "project_finance_loan", "repayment_rights"], [0.88, 0.06, 0.06])
        change = MONTHS[int(rng.integers(1, len(MONTHS)))]             # first month with the new value
        # valid boundary: the first day after the reference date of the month before
        renegotiation = change + int(rng.integers(0, 28)) * DAY if rng.random() < 0.6 else change
        project, rights = rng.random() < 0.1, rng.random() < 0.2
        recognition = pick(["Entirely recognised", "Continuing involvement", "Entirely derecognised"],
                           [0.85, 0.05, 0.10])
        securitised = pick(["Not securitised", "Traditional", "Synthetic"], [0.86, 0.09, 0.05])
        off = None if rng.random() < 0.4 else round(float(rng.integers(0, 40_000)) + 0.25, 2) \
            if rng.random() < 0.7 else 0.0
        unsettled = not settled and off and securitised != "Traditional"
        provision = None if off is None else round(off * float(rng.choice([1.0, 0.0, 0.03])), 2)
        rate = None if rng.random() < 0.05 else round(float(rng.uniform(0.01, 0.09)), 4)
        accrued = None if agent == "BANK-SE" and rng.random() < 0.5 else round(float(rng.uniform(0, 900)), 2)
        assessed = rng.random() < 0.9
        start = MONTHS[int(rng.integers(1, len(MONTHS)))] if assessed and rng.random() < 0.15 else None
        started = None if start is None else start + int(rng.integers(0, 28)) * DAY
        kind = pick(["Unlikely to pay", "More than 90 days past due", "Both"])
        debtor = pick(firms)
        creditor = pick(fvcs) if securitised == "Traditional" and rng.random() < 0.8 else agent
        amount = round(float(rng.integers(5_000, 900_000)) + 0.5, 2)
        for month in MONTHS:
            new, defaulted = month >= change, start is not None and month >= start
            t["instrument"].append({
                **key, "period": month, "inception_date": inception, "settlement_date": settlement,
                "interest_only_end": only_end, "legal_maturity_date": maturity,
                "project_finance_loan": "Project finance loan"
                if project != (renegotiated == "project_finance_loan" and new) else "Non-project finance loan",
                "repayment_rights": "Other"
                if rights == (renegotiated == "repayment_rights" and new) else "On demand or short notice"})
            t["financial"].append({
                **key, "period": month, "interest_rate": rate, "next_rate_reset_date": reset,
                "default_status": "Non-applicable" if not assessed else kind if defaulted else "Not in default",
                "default_status_date": None if not assessed else started if defaulted else inception,
                "outstanding_amount": 0.0 if unsettled else amount, "off_balance_amount": off,
                "securitisation_type": securitised, "accrued_interest": accrued})
            if month in QUARTER_ENDS:
                gone = recognition == "Entirely derecognised"
                t["accounting"].append({
                    **key, "period": month, "recognition": recognition,
                    "performing_status": "Non-performing" if defaulted else "Non-applicable" if gone else "Performing",
                    "off_balance_provisions": None if gone and rng.random() < 0.5 else provision,
                    "forbearance_date": renegotiation if renegotiated and new or (
                        renegotiated and change <= month) else inception})
            roles = [(creditor, "Creditor"), (agent, "Servicer"), (debtor, "Debtor")]
            if securitised == "Traditional":
                roles.append((agent, "Originator"))
            for party, role in roles:
                t["counterparty_instrument"].append({**key, "period": month, "counterparty_id": party, "role": role})
        if rng.random() < 0.6:                                          # one protection item for the instrument
            item, estate = f"P{i:05d}", rng.random() < 0.6
            kind0 = pick(REAL_ESTATE) if estate else pick(["Financial guarantee", "Securities", "Currency and deposits"])
            kind1 = pick(REAL_ESTATE) if estate and rng.random() < 0.3 else kind0
            provider = pick(firms) if rng.random() < 0.5 else None
            switch = MONTHS[int(rng.integers(1, len(MONTHS)))]
            original, value0 = inception, day("2023-01-01", 360)
            value1 = switch if rng.random() < 0.4 else value0
            moved = rng.random() < 0.05      # secures no instrument from `switch` on: its original date may change
            for month in MONTHS:
                new = month >= switch
                t["protection"].append({
                    "agent_id": agent, "protection_id": item, "period": month, "provider_id": provider,
                    "protection_type": kind1 if new else kind0, "value_date": value1 if new else value0,
                    "original_value_date": original + 40 * DAY if moved and new else original})
                if not (moved and new):
                    t["instrument_protection"].append({**key, "period": month, "protection_id": item})
    parties = [(a, "Bank", country[a]) for a in agents] + [(f, "FVC", "IT") for f in fvcs] \
        + [(h, "Company", pick(["DE", "FR", "PL"])) for h in holds] \
        + [(f, pick(["Company", "Household"]), pick(["DE", "FR", "IT", "SE", "PL"])) for f in firms]
    for party, sector, home in parties:
        parent = pick(holds) if party.startswith("FIRM") and rng.random() < 0.3 else None
        firm = party.startswith("FIRM")
        legal = MONTHS[int(rng.integers(0, len(MONTHS)))] if firm and rng.random() < 0.1 else None
        began = None if legal is None else month_end(legal) if rng.random() < 0.4 else legal + 9 * DAY
        ended = pick(["Under judicial administration", "Bankruptcy or insolvency"])
        bad = MONTHS[int(rng.integers(1, len(MONTHS)))] if firm and rng.random() < 0.15 else None
        assessed, dated = rng.random() < 0.9, rng.random() < 0.5
        for month in MONTHS:
            on = legal is not None and month >= legal
            t["counterparty"].append({
                "counterparty_id": party, "period": month, "sector": sector, "country": home,
                "ultimate_parent_id": parent, "legal_status": ended if on else "No legal actions",
                "legal_date": began if on else None})
            if firm:
                failing = bad is not None and month >= bad and assessed
                t["counterparty_default"].append({
                    "counterparty_id": party, "period": month,
                    "default_status": "Non-applicable" if not assessed else "Both" if failing else "Not in default",
                    "default_status_date": bad + 3 * DAY if failing else D("2020-01-31") if assessed and dated else None})
    return {name: frame(name, rows) for name, rows in t.items()}


# ── faults ─────────────────────────────────────────────────────────────────
class Fault:
    """Edits a copy of a clean book so that one rule is broken in a few places."""

    def __init__(self, batch: dict[str, pd.DataFrame], seed: int, count: int = 3) -> None:
        self.b = {name: table.copy() for name, table in batch.items()}
        self.rng = np.random.default_rng(seed)
        self.count = count

    def rows(self, table: str, mask: pd.Series) -> pd.Index:
        index = self.b[table].index[mask.fillna(False).astype(bool)]
        if not len(index):
            raise ValueError(f"no candidate row in {table}")
        return pd.Index(self.rng.choice(index, size=min(self.count, len(index)), replace=False))

    def set(self, table: str, index: pd.Index, **values) -> None:
        for column, value in values.items():
            self.b[table].loc[index, column] = value

    def drop(self, table: str, index: pd.Index) -> None:
        self.b[table] = self.b[table].drop(index).reset_index(drop=True)

    def beside(self, table: str, other: str) -> pd.DataFrame:
        """The rows of *table* with the columns of *other* for the same instrument and month."""
        right = self.b[other].drop_duplicates([*INSTRUMENT, "period"])
        out = self.b[table].merge(right, on=[*INSTRUMENT, "period"], how="left", suffixes=("", "_o"))
        out.index = self.b[table].index
        return out

    def previous(self, table: str, key: list[str]) -> pd.DataFrame:
        """The rows of *table* with their values of the month before (suffix _p)."""
        earlier = self.b[table].copy()
        earlier["period"] = earlier["period"] + pd.DateOffset(months=1)
        out = self.b[table].merge(earlier, on=[*key, "period"], how="left", suffixes=("", "_p"), indicator=True)
        out.index = self.b[table].index
        return out


def fault(batch: dict, rule: str, variant: str, seed: int) -> dict:
    f = Fault(batch, seed)
    b, v = f.b, variant
    ref = {name: table["period"] + pd.offsets.MonthEnd(0) for name, table in b.items()}
    if rule == "RI-51":
        i = f.rows("instrument", b["instrument"]["settlement_date"].notna())
        f.set("instrument", i, settlement_date=b["instrument"].loc[i, "inception_date"] - {"a": 40, "b": 1, "c": 2}[v] * DAY)
        if v == "c":
            f.set("instrument", i, interest_only_end=pd.NaT)
    elif rule == "RI-52":
        i = f.rows("instrument", b["instrument"]["settlement_date"].notna())
        f.set("instrument", i, interest_only_end=b["instrument"].loc[i, "settlement_date"] - {"a": 90, "b": 1, "c": 3}[v] * DAY)
    elif rule == "RI-53":
        i = f.rows("counterparty", b["counterparty"]["legal_date"].notna())
        f.set("counterparty", i, legal_date=ref["counterparty"].loc[i] + {"a": 60, "b": 1, "c": 15}[v] * DAY)
    elif rule == "RI-54":
        t = b["counterparty_default"]
        if v == "c":
            i = f.rows("counterparty_default", t["default_status"].eq("Not in default") & t["default_status_date"].isna())
            f.set("counterparty_default", i, default_status="More than 90 days past due")   # a status without its date
        else:
            i = f.rows("counterparty_default", t["default_status"].eq("Both"))
            f.set("counterparty_default", i, default_status_date=pd.NaT,
                  default_status="Unlikely to pay" if v == "b" else "Both")
    elif rule == "RI-55":
        t = b["financial"]
        i = f.rows("financial", t["securitisation_type"].eq("Traditional" if v != "c" else "Synthetic"))
        f.set("financial", i, outstanding_amount=0.0, off_balance_amount={"a": 5_000.0, "b": 0.01, "c": 10.0}[v],
              securitisation_type="Traditional" if v != "c" else None)
    elif rule == "RI-56":
        t = b["accounting"]
        i = f.rows("accounting", t["recognition"].eq("Continuing involvement" if v == "b" else "Entirely recognised"))
        f.set("accounting", i, performing_status="Non-applicable")
        if v == "c":
            f.set("accounting", i, recognition=None)
    elif rule == "RI-57":
        t = b["counterparty_instrument"]
        have, want = ("Creditor", "Debtor") if v != "b" else ("Debtor", "Creditor")
        i = f.rows("counterparty_instrument", t["role"].eq(have))
        extra = t.loc[i].assign(role=want)
        if v == "c":                                     # the party holds three roles, given in another row order
            extra = pd.concat([extra.assign(role="Servicer"), extra])
        b["counterparty_instrument"] = pd.concat([extra, t] if v == "c" else [t, extra], ignore_index=True)
    elif rule == "RI-58":
        j = f.beside("financial", "instrument")
        i = f.rows("financial", (j["legal_maturity_date"] > ref["financial"] + 200 * DAY))
        f.set("financial", i, next_rate_reset_date=j.loc[i, "legal_maturity_date"] + {"a": 400, "b": 1, "c": 30}[v] * DAY)
    elif rule == "RI-59":
        j = f.beside("financial", "accounting")
        state = "Non-performing"
        i = f.rows("financial", j["performing_status"].eq(state))
        keys = b["financial"].loc[i, [*INSTRUMENT, "period"]].apply(tuple, axis=1)
        k = b["accounting"].index[b["accounting"][[*INSTRUMENT, "period"]].apply(tuple, axis=1).isin(set(keys))]
        f.set("accounting", k, performing_status={"a": "Performing", "b": "Performing", "c": None}[v])
        if v == "b":
            f.set("financial", i, default_status="Both")
    elif rule == "RI-60":
        t = b["counterparty_instrument"]
        fvc = t[t["role"].eq("Creditor") & t["counterparty_id"].str.startswith("FVC")]
        chosen = set(fvc.loc[f.rng.choice(fvc.index, 3, replace=False), [*INSTRUMENT, "period"]].apply(tuple, axis=1))
        i = t.index[t["role"].eq("Originator") & t[[*INSTRUMENT, "period"]].apply(tuple, axis=1).isin(chosen)]
        if v == "b":                                      # the role is there, but only in another month
            other = t.loc[i].copy()
            f.drop("counterparty_instrument", i)
            other["period"] = other["period"].map(lambda m: MONTHS[0] if m != MONTHS[0] else MONTHS[1])
            b["counterparty_instrument"] = pd.concat([b["counterparty_instrument"], other], ignore_index=True)
        else:
            f.set("counterparty_instrument", i, role="Servicer") if v == "c" else f.drop("counterparty_instrument", i)
    elif rule in ("RI-61", "RI-62"):
        j = f.beside("accounting", "financial")
        on = j["recognition"].ne("Entirely derecognised")
        if rule == "RI-61":
            if v == "a":
                i = f.rows("accounting", on & j["off_balance_amount"].notna())
                f.set("accounting", i, off_balance_provisions=np.nan)
            else:
                part = j["recognition"].eq("Continuing involvement") if v == "c" else on
                i = f.rows("accounting", part & j["off_balance_amount"].isna())
                f.set("accounting", i, off_balance_provisions=0.0)
        else:
            i = f.rows("accounting", (j["off_balance_amount"] > 0) if v != "c" else
                       j["off_balance_amount"].isna() & ~on)
            base = j.loc[i, "off_balance_amount"].fillna(0.0)
            f.set("accounting", i, off_balance_provisions=(base + {"a": 700.0, "b": 0.01, "c": 5.0}[v]).round(2))
    elif rule == "RI-63":
        t = b["financial"]
        i = f.rows("financial", t["agent_id"].eq("BANK-FR" if v == "b" else "BANK-DE") & t["interest_rate"].notna())
        if v == "c":                                      # the agent moves into the euro area for one month
            t = b["counterparty"]
            k = t.index[t["counterparty_id"].eq("BANK-SE") & t["period"].eq(MONTHS[3])]
            f.set("counterparty", k, country="IT")
        else:
            f.set("financial", i, accrued_interest=np.nan)
    elif rule == "RI-64":
        t = b["financial"]
        i = f.rows("financial", t["period"].isin(QUARTER_ENDS))
        if v == "b":                                      # the row carries the number of another contract
            f.set("financial", i, contract_id="K9999")
        elif v == "c":
            extra = b["accounting"].loc[f.rows("accounting", b["accounting"]["period"].eq(MONTHS[0]))]
            b["accounting"] = pd.concat([b["accounting"], extra.assign(instrument_id="77")], ignore_index=True)
        else:
            f.drop("financial", i)
    elif rule == "RI-65":
        t = b["counterparty"]
        if v == "a":
            f.set("counterparty", f.rows("counterparty", t["ultimate_parent_id"].notna()), ultimate_parent_id="HOLD-XX")
        else:                                             # the parent is there, but not in every month
            used = t.loc[t["ultimate_parent_id"].notna(), "ultimate_parent_id"].iloc[0 if v == "b" else -1]
            f.drop("counterparty", t.index[t["counterparty_id"].eq(used) & t["period"].eq(MONTHS[4 if v == "b" else 0])])
    elif rule == "RI-66":
        t = b["protection"]
        if v == "a":
            f.set("protection", f.rows("protection", t["provider_id"].isna()), provider_id="NOBODY")
        else:
            i = f.rows("protection", t["provider_id"].notna() & t["period"].eq(MONTHS[2 if v == "b" else 6]))
            c = b["counterparty"]
            gone = set(b["protection"].loc[i, "provider_id"])
            f.drop("counterparty", c.index[c["counterparty_id"].isin(gone) & c["period"].eq(MONTHS[2 if v == "b" else 6])])
    elif rule == "RI-67":
        p = f.previous("financial", INSTRUMENT)
        changed = p["_merge"].eq("both") & p["default_status"].ne(p["default_status_p"])
        i = f.rows("financial", changed)
        keys = set(b["financial"].loc[i, INSTRUMENT].apply(tuple, axis=1))
        later = b["financial"][INSTRUMENT].apply(tuple, axis=1).isin(keys) & ~b["financial"]["default_status"].eq("Not in default")
        k = b["financial"].index[later]
        if v == "c":
            f.set("financial", k, default_status_date=pd.NaT)
        else:
            before = b["financial"].loc[i].set_index(INSTRUMENT).index
            dates = p.loc[i, "default_status_date_p"].set_axis(before)
            values = [dates[tuple(r)] - (0 if v == "b" else 30) * DAY for r in b["financial"].loc[k, INSTRUMENT].to_numpy()]
            f.set("financial", k, default_status_date=values)
    elif rule == "RI-68":
        t = b["counterparty"]
        steady = t["period"].eq(MONTHS[-1])
        if v == "a":                                      # new status, old date
            f.set("counterparty", f.rows("counterparty", steady & t["legal_date"].notna()),
                  legal_status="Bankruptcy or insolvency", legal_date=t["legal_date"])
            last = b["counterparty"]
            i = last.index[steady & last["legal_date"].notna()][:3]
            f.set("counterparty", i, legal_status="Discharged")
        elif v == "b":                                    # new date (by a day), old status
            i = f.rows("counterparty", steady & t["legal_date"].lt(MONTHS[-2]))
            f.set("counterparty", i, legal_date=t.loc[i, "legal_date"] + DAY)
        else:                                             # a date appears, the status does not change
            f.set("counterparty", f.rows("counterparty", steady & t["legal_date"].isna()), legal_date=MONTHS[-1])
    elif rule == "RI-69":
        t = b["protection"]
        i = f.rows("protection", t["period"].gt(MONTHS[0]))
        f.set("protection", i, value_date=D("2021-05-05") if v == "a" else pd.NaT if v == "c" else
              f.previous("protection", ["agent_id", "protection_id"]).loc[i, "value_date_p"] - DAY)
    elif rule in ("RI-70", "RI-71"):
        column = "project_finance_loan" if rule == "RI-70" else "repayment_rights"
        p = f.previous("instrument", INSTRUMENT)
        changed = p["_merge"].eq("both") & p[column].ne(p[f"{column}_p"])
        i = f.rows("instrument", changed & (b["instrument"]["period"].dt.month % 3 != 0 if v == "b" else True))
        a = b["accounting"]
        for row in b["instrument"].loc[i, [*INSTRUMENT, "period"]].itertuples(index=False):
            quarter = row.period + pd.DateOffset(months=(3 - row.period.month % 3) % 3)
            k = a.index[a["agent_id"].eq(row.agent_id) & a["contract_id"].eq(row.contract_id)
                        & a["instrument_id"].eq(row.instrument_id) & a["period"].eq(quarter)]
            f.set("accounting", k, forbearance_date={"a": D("2020-02-02"), "b": row.period - DAY, "c": pd.NaT}[v])
    elif rule == "RI-72":
        t = b["protection"]
        links = b["instrument_protection"]
        linked = links.groupby("protection_id")["period"].count()
        full = t["protection_id"].isin(linked.index[linked == len(MONTHS)])
        i = f.rows("protection", full & t["period"].eq(MONTHS[-1 if v != "b" else 1]))
        f.set("protection", i, original_value_date=pd.NaT if v == "c" else
              t.loc[i, "original_value_date"] + {"a": 300, "b": 1}[v] * DAY)
    elif rule == "RI-73":
        t = b["protection"]
        estate = t["protection_type"].isin(REAL_ESTATE)
        old, new = {"a": (~estate, "Residential real estate"), "b": (estate, "Securities"),
                    "c": (t["protection_type"].eq("Securities"), "Financial guarantee")}[v]
        f.set("protection", f.rows("protection", old & t["period"].eq(MONTHS[-1])), protection_type=new)
    else:
        raise KeyError(rule)
    return b


GATE_SEED = 31
CLEAN_SEEDS = (11, 12, 13, 14)
VARIANTS = ("a", "b", "c")


def main() -> int:
    from heldout import oracle

    rules = [r["id"] for r in yaml.safe_load((HERE / "spec" / "rules.yaml").read_text(encoding="utf-8"))["rules"]]
    problems = 0
    if sys.argv[1] == "examples":
        base = base_batch()
        found = oracle.violated(base)
        if found:
            print("the example book is not clean:", found)
            problems += 1
        batchio.write(base, HERE / "runs" / "examples" / "BASE", {"batch_id": "BASE", "kind": "example", "expect": {}, "violated": found})
        large = book(GATE_SEED, loans=500)
        if oracle.violated(large):
            print("the gate book is not clean:", oracle.violated(large))
            problems += 1
        batchio.write(large, HERE / "runs" / "gate" / f"gate-{GATE_SEED}", {"batch_id": f"gate-{GATE_SEED}", "kind": "clean", "violated": {}})
        cases = yaml.safe_load((HERE / "spec" / "examples.yaml").read_text(encoding="utf-8"))["examples"]
        for case in cases:
            batch = apply_example(case)
            found = oracle.violated(batch)
            if (case["rule"] in found) != case["violated"]:
                problems += 1
                print(f"{case['id']}: written verdict {case['violated']}, oracle {found} [{case['note']}]")
            batchio.write(batch, HERE / "runs" / "examples" / case["id"], {
                "batch_id": case["id"], "kind": "example", "rule": case["rule"], "note": case["note"],
                "expect": {case["rule"]: case["violated"]}, "violated": found})
        print(f"{len(cases)} examples, {problems} disagreements")
        return 1 if problems else 0
    for seed in CLEAN_SEEDS:
        batch = book(seed)
        found = oracle.violated(batch)
        if found:
            problems += 1
            print(f"clean book {seed} violates {found}")
        batchio.write(batch, HERE / "runs" / "batches" / f"clean-{seed}",
                      {"batch_id": f"clean-{seed}", "kind": "clean", "violated": found})
    base = book(21)
    if oracle.violated(base):
        print("fault base book violates", oracle.violated(base))
        problems += 1
    for n, rule in enumerate(rules):
        for k, variant in enumerate(VARIANTS):
            batch = fault(base, rule, variant, seed=1000 + 10 * n + k)
            found = oracle.violated(batch)
            name = f"{rule}-{variant}"
            if rule not in found:
                problems += 1
                print(f"{name}: the fault does not violate its rule; oracle {found}")
            batchio.write(batch, HERE / "runs" / "batches" / name, {
                "batch_id": name, "kind": "faulty", "fc": rule, "severity": variant, "violated": found})
    print(f"{len(CLEAN_SEEDS)} clean and {len(rules) * len(VARIANTS)} faulty batches, {problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
