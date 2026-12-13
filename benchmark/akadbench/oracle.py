"""The oracle: every catalogue rule in plain pandas.

It reads a batch (six DataFrames) and returns, per rule, the violating keys
named in spec/rules.yaml. It follows spec/semantics.md and nothing else: it
imports neither DuckDB nor Akad, so it shares no code and no engine with the
tool under test.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

FLOOR_EXCLUDED_CLASSES = ["govt_guaranteed", "bank", "dfi"]
RI44_EFFECTIVE = pd.Timestamp("2024-12-05")


def r2(x):
    """Round to 2 decimal places, half away from zero (S7)."""
    x = np.asarray(x, dtype=float)
    return np.sign(x) * np.floor(np.abs(x) * 100 + 0.5) / 100


def true(x) -> pd.Series:
    """A condition as a boolean Series; NULL counts as not true (S4)."""
    return pd.Series(x).astype(object).where(pd.notna(x), False).astype(bool)


def month_end(period: pd.Series | pd.Timestamp):
    return period + pd.offsets.MonthEnd(0)


def _keys(frame: pd.DataFrame, mask, cols: list[str]) -> pd.DataFrame:
    return frame.loc[np.asarray(mask, dtype=bool), cols].drop_duplicates().sort_values(cols).reset_index(drop=True)


class _Months:
    """Snapshot columns as facility x month matrices, for look-back rules."""

    def __init__(self, s: pd.DataFrame, periods: list[pd.Timestamp]):
        self.periods = periods
        self.fac, self.ids = pd.factorize(s["facility_id"])
        self.col = s["period"].map({p: i for i, p in enumerate(periods)}).to_numpy()
        self.shape = (len(self.ids), len(periods))
        self.present = self.matrix(np.ones(len(s), dtype=bool))

    def matrix(self, values, fill=False):
        out = np.full(self.shape, fill, dtype=np.asarray(values).dtype)
        out[self.fac, self.col] = np.asarray(values)
        return out

    def run(self, cond) -> np.ndarray:
        """RUN(cond) at each month: consecutive months ending there (S9)."""
        c = self.matrix(np.asarray(cond, dtype=bool)) & self.present
        run = np.zeros(self.shape, dtype=int)
        for j in range(self.shape[1]):
            run[:, j] = np.where(c[:, j], (run[:, j - 1] if j else 0) + 1, 0)
        return run

    def keys(self, mask: np.ndarray) -> pd.DataFrame:
        f, j = np.where(mask)
        out = pd.DataFrame({"facility_id": self.ids[f], "period": [self.periods[k] for k in j]})
        return out.sort_values(["facility_id", "period"]).reset_index(drop=True)


def check(b: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:  # noqa: C901, PLR0915
    """All 46 rules. Returns {rule id: DataFrame of violating keys}."""
    s, f, p, r, g, mv = (b[k] for k in ("snapshot", "facility", "repayment", "restructuring", "gl", "movement"))
    periods = sorted(pd.concat([s["period"], g["period"], mv["period"]]).dropna().unique())
    periods = [pd.Timestamp(x) for x in periods]
    first = periods[0]
    sk = ["facility_id", "period"]
    out: dict[str, pd.DataFrame] = {}

    # ── C0 / C1 on snapshot ────────────────────────────────────────────────
    imp, stage, dpd = true(s["impaired_flag"]), s["stage"], s["dpd"]
    out["RI-01"] = _keys(s, ~stage.isin([1, 2, 3]), sk)
    out["RI-02"] = _keys(s, ~(r2(s["ecl_amount"]) >= 0), sk)       # money: compared after rounding (S7)
    out["RI-03"] = _keys(s, ~(dpd >= 0), sk)
    out["RI-04"] = _keys(s, s["rr_flag"].isna(), sk)
    out["RI-05"] = _keys(s, (dpd > 90) & ~imp, sk)
    out["RI-06"] = _keys(s, (s["months_in_arrears"] > 3) & ~imp, sk)
    out["RI-07"] = _keys(s, (s["product"] == "revolving") & (s["overlimit_days"] > 90) & ~imp, sk)
    out["RI-08"] = _keys(s, true(s["weakness_flag"]) & ~imp, sk)
    out["RI-09"] = _keys(s, (s["repay_interval_months"] >= 3) & (dpd > 0) & ~imp, sk)
    out["RI-10"] = _keys(s, s["poci_flag"].notna() & ~true(s["poci_flag"]) & (imp != (stage == 3)), sk)
    out["RI-11"] = _keys(s, (dpd > 30) & ~true(s["sicr_override_flag"]) & ~(stage >= 2), sk)
    out["RI-12"] = _keys(s, (dpd > 90) & ~true(s["default_override_flag"]) & ~(stage == 3), sk)
    out["RI-13"] = _keys(s, true(s["ccris_rr_flag"]) & s["akpk_flag"].notna() & ~true(s["akpk_flag"]) & ~imp, sk)
    basis = s["ecl_basis"]
    out["RI-14"] = _keys(s, ((stage == 1) & ~(basis == "12m")) | (stage.isin([2, 3]) & ~(basis == "lifetime")), sk)
    out["RI-15"] = _keys(
        s, true(s["individually_assessed"]) & (r2(s["individual_allowance"]) == 0) & s["collective_pool_id"].isna(), sk)
    out["RI-21"] = _keys(
        s, true(s["floor_excluded"]) != s["counterparty_class"].isin(FLOOR_EXCLUDED_CLASSES).to_numpy(), sk)
    limit = r2(s["profit_rate"] / 12 * (s["outstanding_balance"] - s["ecl_amount"]))
    out["RI-23"] = _keys(s, (stage == 3) & ~(r2(s["profit_income"]) <= limit), sk)

    # ── C1 on restructuring and facility ───────────────────────────────────
    ek = ["event_id"]
    restructure = r["kind"] == "restructure"
    out["RI-16"] = _keys(r, restructure & r["new_aqad_ref"].isna(), ek)
    out["RI-17"] = _keys(r, restructure & r["new_selling_price"].isna(), ek)
    out["RI-18"] = _keys(r, restructure & ~(r2(r["compensation_capitalised"]) == 0), ek)
    latest = r["application_date"] + pd.DateOffset(months=6)
    out["RI-19"] = _keys(r, r["moratorium_end"].notna() & ~(r["moratorium_end"] <= latest), ek)
    out["RI-20"] = _keys(r, (r["grade_after"] < r["grade_before"]) & r["upgrade_evidence_ref"].isna(), ek)
    out["RI-22"] = _keys(
        f, (f["contract_type"] == "murabahah") & ~(r2(f["selling_price"]) >= r2(f["financing_amount"])),
        ["facility_id"])

    # ── C2 aggregate ───────────────────────────────────────────────────────
    out["RI-24"] = _keys(s, s.duplicated(sk, keep=False), sk)
    lines = mv.pivot_table(index=["period", "stage"], columns="line", values="amount", aggfunc="sum", fill_value=0.0)
    for name in ("opening", "transfer_in", "transfer_out", "new_originated", "derecognised", "remeasurement",
                 "write_off", "closing"):
        if name not in lines:
            lines[name] = 0.0
    flows = lines[["opening", "transfer_in", "transfer_out", "new_originated", "derecognised", "remeasurement",
                   "write_off"]].sum(axis=1)
    lr = lines.reset_index()
    out["RI-25"] = _keys(lr, r2(flows) != r2(lines["closing"]), ["period", "stage"])
    transfers = (lines["transfer_in"] + lines["transfer_out"]).groupby(level="period").sum()
    out["RI-26"] = _keys(transfers.reset_index(), r2(transfers) != 0, ["period"])
    acc = g.pivot_table(index="period", columns="account", values="amount", aggfunc="sum", fill_value=0.0)
    acc = acc.reindex(periods, fill_value=0.0)
    for name in ("GROSS_FINANCING", "FLOOR_BASE", "ECL_S1", "ECL_S2", "ECL_S3", "REG_RESERVE",
                 "PROFIT_INC_IMPAIRED", "PROFIT_INC_OTHER"):
        if name not in acc:
            acc[name] = 0.0
    acc.index.name = "period"
    ar = acc.reset_index()
    held = r2(acc["ECL_S1"] + acc["ECL_S2"] + acc["REG_RESERVE"])
    out["RI-27"] = _keys(ar, ~(held >= r2(0.01 * (acc["FLOOR_BASE"] - acc["ECL_S3"]))), ["period"])

    # ── C3 cross-table ─────────────────────────────────────────────────────
    def per_period(values: pd.Series, mask=None) -> pd.Series:
        v = values if mask is None else values.where(np.asarray(mask, dtype=bool), 0.0)
        return v.groupby(s["period"]).sum().reindex(periods, fill_value=0.0)

    out["RI-28"] = _keys(ar, r2(per_period(s["outstanding_balance"])) != r2(acc["GROSS_FINANCING"]), ["period"])
    ecl12 = per_period(s["ecl_amount"], stage.isin([1, 2]))
    base = per_period(s["outstanding_balance"], ~true(s["floor_excluded"]))
    ecl3 = per_period(s["ecl_amount"], stage == 3)
    out["RI-29"] = _keys(
        ar, ~(r2(ecl12.to_numpy() + acc["REG_RESERVE"].to_numpy()) >= r2(0.01 * (base - ecl3))), ["period"])
    by_stage = s.groupby(["period", "stage"])["ecl_amount"].sum().rename("snap")
    closing = mv[mv["line"] == "closing"].groupby(["period", "stage"])["amount"].sum().rename("mov")
    both = pd.concat([by_stage, closing], axis=1).fillna(0.0).reset_index()
    out["RI-30"] = _keys(both, r2(both["snap"]) != r2(both["mov"]), ["period", "stage"])
    wrong = np.zeros(len(periods), dtype=bool)
    for k in (1, 2, 3):
        wrong |= r2(per_period(s["ecl_amount"], stage == k)) != r2(acc[f"ECL_S{k}"])
    out["RI-31"] = _keys(ar, wrong, ["period"])
    out["RI-32"] = _keys(
        ar, r2(per_period(s["profit_income"], stage == 3)) != r2(acc["PROFIT_INC_IMPAIRED"]), ["period"])
    first_event = r.groupby("facility_id")["event_date"].min()
    seen = s["facility_id"].map(first_event)
    out["RI-33"] = _keys(s, true(s["rr_flag"]) & ~(seen <= month_end(s["period"])), sk)
    ev = r[~true(r["moratorium_only"]) & ~true(r["akpk_flag"])].copy()
    ev["period"] = ev["event_date"].dt.to_period("M").dt.to_timestamp()
    hit = s.merge(ev[["facility_id", "period", "retail_rate_increase_rm"]], on=sk, how="inner")
    small_retail = (hit["segment"] == "retail") & (hit["retail_rate_increase_rm"] < 50)
    out["RI-34"] = _keys(hit, (hit["stage"] >= 2) & ~small_retail & ~true(hit["ccris_rr_flag"]), sk)
    out["RI-35"] = _keys(s, ~s["facility_id"].isin(f["facility_id"]), sk)

    # RI-36 / RI-37: days past due recomputed from the instalments
    mor = r[r["moratorium_start"].notna()]
    with_mor = s["facility_id"].isin(mor["facility_id"])
    expected = pd.Series(0, index=s.index, dtype=float)
    mor_days = pd.Series(0, index=s.index, dtype=float)
    for t in periods:
        end = month_end(t)
        rows = s.index[s["period"] == t]
        due = p[p["due_date"] <= end]
        unpaid = due["paid_date"].isna() | (due["paid_date"] > end) | (r2(due["amount_paid"]) < r2(due["amount_due"]))
        oldest = due[unpaid].groupby("facility_id")["due_date"].min()
        # reindex, not map: a month with no unpaid instalment gives an empty series
        d0 = pd.Series(oldest.reindex(s.loc[rows, "facility_id"]).to_numpy(), index=rows, dtype="datetime64[ns]")
        expected.loc[rows] = (end - d0).dt.days.fillna(0)
        if len(mor):
            d0_by_fac = pd.Series(d0.to_numpy(), index=s.loc[rows, "facility_id"].to_numpy())
            d0_by_fac = d0_by_fac[~d0_by_fac.index.duplicated()]
            m = mor[["facility_id", "moratorium_start", "moratorium_end"]].copy()
            m["d0"] = m["facility_id"].map(d0_by_fac)
            lo = np.maximum(m["d0"] + pd.Timedelta(days=1), m["moratorium_start"])
            hi = np.minimum(m["moratorium_end"], end)
            m["days"] = ((hi - lo).dt.days + 1).clip(lower=0).fillna(0)
            mor_days.loc[rows] = s.loc[rows, "facility_id"].map(m.groupby("facility_id")["days"].sum()).fillna(0)
    out["RI-36"] = _keys(s, ~with_mor & ~(dpd == expected), sk)
    out["RI-37"] = _keys(s, with_mor & ~(dpd == expected - mor_days), sk)

    # ── C4 / C5: look-back rules on facility x month matrices ──────────────
    mm = _Months(s, periods)
    n_months = len(periods)
    consecutive = np.array([False] + [
        periods[j] == periods[j - 1] + pd.DateOffset(months=1) for j in range(1, n_months)])
    has_prev = np.zeros(mm.shape, dtype=bool)
    has_prev[:, 1:] = mm.present[:, 1:] & mm.present[:, :-1] & consecutive[1:]

    def prev(matrix: np.ndarray) -> np.ndarray:
        shifted = np.zeros_like(matrix)
        shifted[:, 1:] = matrix[:, :-1]
        return shifted

    live = mm.matrix(((s["outstanding_balance"] > 0) & (s["status"] == "active")).to_numpy())
    gap = np.zeros(mm.shape, dtype=bool)
    gap[:, 1:] = live[:, :-1] & ~mm.present[:, 1:] & consecutive[1:]
    out["RI-38"] = mm.keys(gap)

    op = mv[mv["line"] == "opening"].groupby(["stage", "period"])["amount"].sum()
    cl = mv[mv["line"] == "closing"].groupby(["stage", "period"])["amount"].sum()
    rows39 = []
    for (k, t), amount in op.items():
        before = (k, t - pd.DateOffset(months=1))
        if before in cl.index and r2(amount) != r2(cl[before]):
            rows39.append((k, t))
    out["RI-39"] = pd.DataFrame(rows39, columns=["stage", "period"]).sort_values(["stage", "period"]).reset_index(
        drop=True)

    dpd_m = mm.matrix(dpd.to_numpy().astype(float), fill=np.nan)
    days = np.array([month_end(t).day for t in periods])
    out["RI-40"] = mm.keys(has_prev & ~(dpd_m <= prev(dpd_m) + days[None, :]))
    out["RI-45"] = mm.keys(mm.run(true(s["moratorium_flag"]).to_numpy()) > 6)
    poci_m = mm.matrix(true(s["poci_flag"]).to_numpy())
    out["RI-46"] = mm.keys(has_prev & (poci_m != prev(poci_m)))

    imp_m = mm.matrix(imp.to_numpy())
    ccris_m = mm.matrix(true(s["ccris_rr_flag"]).to_numpy())
    rr_m = mm.matrix(true(s["rr_flag"]).to_numpy())
    paid = true(s["period_paid_in_full"]).to_numpy()
    run_rev = mm.run(paid & true(s["on_revised_terms"]).to_numpy())
    run_paid = mm.run(paid)
    month_no = np.arange(n_months)[None, :]          # 0 = first month of the batch (S10)
    any_event = r.assign(period=r["event_date"].dt.to_period("M").dt.to_timestamp())[sk].drop_duplicates()
    flagged = s[sk].merge(any_event, on=sk, how="left", indicator=True)["_merge"].eq("both").to_numpy()
    event_m = mm.matrix(flagged)

    out["RI-41"] = mm.keys(has_prev & prev(imp_m) & event_m & ~imp_m)
    cured = has_prev & prev(imp_m) & ~imp_m
    out["RI-42"] = mm.keys(cured & rr_m & (month_no >= 5) & (run_rev < 6))
    lifted = has_prev & prev(ccris_m) & ~ccris_m
    out["RI-43"] = mm.keys(lifted & (imp_m | ((month_no >= 5) & (run_paid < 6))))
    retail_m = mm.matrix((s["segment"] == "retail").to_numpy())
    in_force = np.array([month_end(t) >= RI44_EFFECTIVE for t in periods])[None, :]
    out["RI-44"] = mm.keys(lifted & retail_m & in_force & (month_no >= 11) & (run_paid < 12))

    assert first == periods[0]
    return dict(sorted(out.items()))


def violated(b: dict[str, pd.DataFrame]) -> dict[str, int]:
    """{rule id: number of violating keys} for the rules with at least one."""
    return {rule: len(keys) for rule, keys in check(b).items() if len(keys)}
