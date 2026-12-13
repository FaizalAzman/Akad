"""Fault injection: nine fault classes (FC0-FC8) over the synthetic book.

A *mutant* is one faulty batch. Two modes:

  point      one table of the clean batch is edited; nothing else follows
  propagate  a derivation step of the generator is made wrong for sampled
             facilities (gen.Mutation) and the book is derived again, so
             every downstream table is consistent with the fault

Every mutant applies all sub-operators of its class to separate samples, so
each target rule of the class has a chance to be violated. The oracle then
computes the violated set; a mutant that violates nothing is *equivalent* and
is drawn again (new attempt, at most 20).

Seeds: master -> dataset -> book -> end month -> class -> severity ->
replicate -> attempt, hashed with SHA-256 (never Python's hash()).
"""
from __future__ import annotations

import hashlib
from functools import lru_cache

import numpy as np
import pandas as pd

from akadbench import gen, oracle
from akadbench.gen import GenConfig, Mutation

BOOKS = {"B1": 101, "B2": 102, "B3": 103}             # standard clean books
NEAR_MISS_BOOKS = {"N1": 201, "N2": 202, "N3": 203}   # boundary-heavy clean books
GATE_BOOKS = {"G1": 901, "G2": 902}                   # conformance gate only, excluded from every metric
END_MONTHS = ("2024-12", "2024-09", "2024-06", "2024-03")
SEVERITIES = ("low", "med", "high")
FAULT_CLASSES = ("FC0", "FC1", "FC2", "FC3", "FC4", "FC5", "FC6", "FC7", "FC8")
REPLICATES = 5
MAX_ATTEMPTS = 20
N_FAC = 10_000
EXCLUDED = ("govt_guaranteed", "bank", "dfi")


def rng_for(*path: object) -> np.random.Generator:
    digest = hashlib.sha256("/".join(str(p) for p in path).encode()).digest()
    return np.random.default_rng(np.random.SeedSequence(int.from_bytes(digest[:16], "big")))


@lru_cache(maxsize=16)
def clean_book(label: str, n_fac: int = N_FAC) -> gen.Book:
    seeds = {**BOOKS, **NEAR_MISS_BOOKS, **GATE_BOOKS}
    return gen.generate(GenConfig(n_fac=n_fac, seed=seeds[label], label=label, near_miss=label in NEAR_MISS_BOOKS))


def _count(severity: str, pool: int, *, med: int = 10, share: float = 0.10, floor: int = 20) -> int:
    """How many items a sub-operator hits: 1 / med / a share of the pool."""
    wanted = {"low": 1, "med": med, "high": max(floor, int(round(share * pool)))}[severity]
    return min(wanted, pool)


class _Picker:
    """Draws disjoint samples of facility indices."""

    def __init__(self, rng: np.random.Generator):
        self.rng = rng
        self.used: set[int] = set()

    def take(self, pool, n: int) -> np.ndarray:
        pool = np.array(sorted(set(int(x) for x in pool) - self.used), dtype=int)
        n = min(n, len(pool))
        chosen = self.rng.choice(pool, size=n, replace=False) if n else np.array([], dtype=int)
        self.used.update(int(x) for x in chosen)
        return chosen


def _mask(n: int, idx) -> np.ndarray:
    out = np.zeros(n, dtype=bool)
    out[np.asarray(idx, dtype=int)] = True
    return out


def _ints(n: int, idx, value) -> np.ndarray:
    out = np.zeros(n, dtype=int)
    out[np.asarray(idx, dtype=int)] = value
    return out


def _window(book: gen.Book, last: int) -> pd.DataFrame:
    lo, hi = pd.Timestamp(gen.MONTH_START[last - 12]), pd.Timestamp(gen.MONTH_START[last])
    s = book.snapshot
    return s[(s["period"] >= lo) & (s["period"] <= hi)]


# ── FC0 DOMAIN (control, point) ────────────────────────────────────────────
def fc0(book, last, severity, rep, rng):
    b = gen.batch(book, last)
    s = b["snapshot"]
    n = _count(severity, len(s), share=0.01)
    rows = rng.choice(len(s), size=4 * n, replace=False).reshape(4, n)
    s.loc[rows[0], "stage"] = 4
    s.loc[rows[1], "ecl_amount"] = -(s.loc[rows[1], "ecl_amount"].abs() + 1.0)
    s.loc[rows[2], "dpd"] = -1
    s["rr_flag"] = s["rr_flag"].astype("boolean")
    s.loc[rows[3], "rr_flag"] = pd.NA
    return b, [{"op": name, "mode": "point", "n": n} for name in ("stage_4", "ecl_negative", "dpd_negative", "rr_null")]


# ── FC1 MISSTAGE (propagate) ───────────────────────────────────────────────
def fc1(book, last, severity, rep, rng):
    n = book.cfg.n_fac
    w = _window(book, last)
    w = w[~w["poci_flag"]]
    pick = _Picker(rng)
    threshold = {"low": 120, "med": 150, "high": 180}[severity]
    pools = {
        "late_trigger": w.loc[(w["dpd"] > 90) & (w["repay_interval_months"] < 3), "_f"],
        "weakness": w.loc[w["weakness_flag"], "_f"],
        "overlimit": w.loc[(w["product"] == "revolving") & (w["overlimit_days"] > 90), "_f"],
        "long_interval": w.loc[(w["repay_interval_months"] >= 3) & (w["dpd"] > 0), "_f"],
        "skip_sicr": w.loc[(w["dpd"] > 30) & (w["dpd"] <= 90) & (w["stage"] == 2) & ~w["ccris_rr_flag"], "_f"],
        "wrong_basis": w.loc[w["stage"] == 2, "_f"],
        "no_floor_exclusion": w.loc[w["counterparty_class"].isin(EXCLUDED), "_f"],
        "stage_ignores_impaired": w.loc[w["impaired_flag"], "_f"],
    }
    chosen = {name: pick.take(pool.unique(), _count(severity, pool.nunique())) for name, pool in pools.items()}
    non_dpd = np.concatenate([chosen["weakness"], chosen["overlimit"], chosen["long_interval"]])
    mut = Mutation(
        late_trigger=_ints(n, chosen["late_trigger"], threshold),
        ignore_non_dpd=_mask(n, non_dpd),
        skip_sicr=_mask(n, chosen["skip_sicr"]),
        wrong_basis=_mask(n, chosen["wrong_basis"]),
        no_floor_exclusion=_mask(n, chosen["no_floor_exclusion"]),
        stage_ignores_impaired=_mask(n, chosen["stage_ignores_impaired"]),
    )
    log = [{"op": name, "mode": "propagate", "n": len(idx), "pool": int(pools[name].nunique())}
           for name, idx in chosen.items()]
    log[0]["threshold"] = threshold
    return gen.batch(gen.generate(book.cfg, mut), last), log


# ── FC2 RESTRUCT_DEFECT (point) ────────────────────────────────────────────
def fc2(book, last, severity, rep, rng):
    b = gen.batch(book, last)
    r, s = b["restructuring"], b["snapshot"]
    log = []
    used: set[int] = set()

    def take(mask, name) -> np.ndarray:
        pool = np.array(sorted(set(np.where(np.asarray(mask))[0]) - used), dtype=int)
        k = _count(severity, len(pool), med=5, floor=6)
        rows = rng.choice(pool, size=k, replace=False) if k else np.array([], dtype=int)
        used.update(int(x) for x in rows)
        log.append({"op": name, "mode": "point", "n": int(k), "pool": int(len(pool))})
        return rows

    restructure = r["kind"] == "restructure"
    r.loc[take(restructure, "null_aqad_ref"), "new_aqad_ref"] = None
    r.loc[take(restructure, "null_selling_price"), "new_selling_price"] = np.nan
    r.loc[take(restructure, "compensation_capitalised"), "compensation_capitalised"] = 500.0
    delta = {"low": pd.DateOffset(days=1), "med": pd.DateOffset(months=1), "high": pd.DateOffset(months=6)}[severity]
    rows = take(r["moratorium_start"].notna(), "long_moratorium_end")
    r.loc[rows, "moratorium_end"] = (r.loc[rows, "application_date"] + pd.DateOffset(months=6) + delta).to_numpy()
    rows = take(r["grade_before"] > 1, "upgrade_without_evidence")
    r.loc[rows, "grade_after"] = r.loc[rows, "grade_before"] - 1
    r.loc[rows, "upgrade_evidence_ref"] = None

    # ccris_rr_flag not set in the month of a qualifying event
    first = pd.Timestamp(gen.MONTH_START[last - 12])
    month = r["event_date"].dt.to_period("M").dt.to_timestamp()
    event_row = r.assign(period=month).merge(
        s.reset_index()[["index", "facility_id", "period", "stage", "ccris_rr_flag"]], on=["facility_id", "period"])
    hits = event_row[(event_row["period"] >= first) & (event_row["stage"] >= 2) & event_row["ccris_rr_flag"]]
    k = _count(severity, len(hits), med=5, floor=6)
    rows = rng.choice(hits["index"].to_numpy(), size=k, replace=False) if k else np.array([], dtype=int)
    s.loc[rows, "ccris_rr_flag"] = False
    log.append({"op": "ccris_flag_not_set", "mode": "point", "n": int(k), "pool": int(len(hits))})

    # all events of an rr-flagged facility deleted (done last: it changes the row positions)
    flagged = s.loc[oracle.true(s["rr_flag"]), "facility_id"].unique()
    untouched = r.loc[~r.index.isin(used), "facility_id"]
    pool = np.array(sorted(set(flagged) & set(untouched) - set(r.loc[list(used), "facility_id"])), dtype=object)
    k = _count(severity, len(pool), med=5, floor=6)
    gone = rng.choice(pool, size=k, replace=False) if k else np.array([], dtype=object)
    b["restructuring"] = r[~r["facility_id"].isin(gone)].reset_index(drop=True)
    log.append({"op": "event_deleted", "mode": "point", "n": int(k), "pool": int(len(pool))})
    return b, log


# ── FC3 ARREARS_UNDERCOUNT (propagate) ─────────────────────────────────────
def fc3(book, last, severity, rep, rng):
    n = book.cfg.n_fac
    first = last - 12
    part, full = book.rep["part_date"], book.rep["full_date"]
    pool = set()
    for f, m in zip(*np.where(~np.isnat(part[:, : last + 1])), strict=True):
        open_at = gen.MONTH_END[max(m, first)]
        if np.isnat(full[f, m]) or full[f, m] > open_at:
            pool.add(int(f))
    chosen = _Picker(rng).take(pool, _count(severity, len(pool)))
    mut = Mutation(partial_as_full=_mask(n, chosen))
    log = [{"op": "partial_as_full", "mode": "propagate", "n": len(chosen), "pool": len(pool)}]
    return gen.batch(gen.generate(book.cfg, mut), last), log


# ── FC4 FLOOR_BREACH (propagate on even replicates, point on odd) ──────────
def fc4(book, last, severity, rep, rng):
    shortfall = {"low": 0.0001, "med": 0.01, "high": 0.10}[severity]
    n_months = {"low": 1, "med": 3, "high": 13}[severity]
    months = sorted(int(m) for m in rng.choice(np.arange(last - 12, last + 1), size=n_months, replace=False))
    if rep % 2 == 0:
        mut = Mutation(floor_shortfall=shortfall, floor_months=tuple(months))
        log = [{"op": "ecl_understated", "mode": "propagate", "n": n_months, "shortfall": shortfall}]
        return gen.batch(gen.generate(book.cfg, mut), last), log
    b = gen.batch(book, last)
    g = b["gl"]
    done = 0
    for m in months:
        month = pd.Timestamp(gen.MONTH_START[m])
        acc = g[g["period"] == month].set_index("account")["amount"]
        requirement = oracle.r2(0.01 * (acc["FLOOR_BASE"] - acc["ECL_S3"]))
        reserve = round(float(requirement * (1 - shortfall) - acc["ECL_S1"] - acc["ECL_S2"]), 2)
        if reserve >= 0:
            g.loc[(g["period"] == month) & (g["account"] == "REG_RESERVE"), "amount"] = reserve
            done += 1
    return b, [{"op": "reserve_cut", "mode": "point", "n": done, "shortfall": shortfall}]


# ── FC5 LEDGER_MISMATCH (point) ────────────────────────────────────────────
def fc5(book, last, severity, rep, rng):
    b = gen.batch(book, last)
    s, g = b["snapshot"], b["gl"]
    months = [pd.Timestamp(gen.MONTH_START[m]) for m in rng.choice(np.arange(last - 12, last + 1), 4, replace=False)]
    log = []

    def bump(month, account, share):
        row = (g["period"] == month) & (g["account"] == account)
        amount = float(g.loc[row, "amount"].iloc[0])
        eps = 0.01 if share is None else max(0.01, round(abs(amount) * share, 2))
        g.loc[row, "amount"] = round(amount + eps, 2)
        return eps

    # (a) k facilities missing from the extract of one month
    in_month = np.where(s["period"] == months[0])[0]
    k = _count(severity, len(in_month), share=0.01)
    drop = rng.choice(in_month, size=k, replace=False)
    b["snapshot"] = s.drop(index=drop).reset_index(drop=True)
    log.append({"op": "facilities_dropped", "mode": "point", "n": int(k)})
    # (b) one ledger account off by epsilon (gross financing in one month, an allowance account in another)
    share = {"low": None, "med": 0.0001, "high": 0.01}[severity]
    log.append({"op": "gl_gross_bumped", "mode": "point", "eps": bump(months[1], "GROSS_FINANCING", share)})
    account = f"ECL_S{1 + rep % 3}"
    log.append({"op": "gl_ecl_bumped", "mode": "point", "account": account, "eps": bump(months[2], account, share)})
    # (c) part of the impaired profit income booked as ordinary income
    q = {"low": 0.01, "med": 0.10, "high": 1.0}[severity]
    imp = (g["period"] == months[3]) & (g["account"] == "PROFIT_INC_IMPAIRED")
    oth = (g["period"] == months[3]) & (g["account"] == "PROFIT_INC_OTHER")
    moved = max(0.01, round(float(g.loc[imp, "amount"].iloc[0]) * q, 2))
    g.loc[imp, "amount"] = round(float(g.loc[imp, "amount"].iloc[0]) - moved, 2)
    g.loc[oth, "amount"] = round(float(g.loc[oth, "amount"].iloc[0]) + moved, 2)
    log.append({"op": "profit_reclassified", "mode": "point", "amount": moved})
    return b, log


# ── FC6 MOVEMENT_BREAK (point) ─────────────────────────────────────────────
def fc6(book, last, severity, rep, rng):
    b = gen.batch(book, last)
    mv = b["movement"]
    periods = {"low": 1, "med": 1, "high": 3}[severity]
    share = {"low": None, "med": 0.001, "high": 0.10}[severity]
    months = rng.choice(np.arange(last - 11, last + 1), size=3 * periods, replace=False).reshape(3, periods)
    log = []

    def cell(month, stage, line):
        return (mv["period"] == pd.Timestamp(gen.MONTH_START[month])) & (mv["stage"] == stage) & (mv["line"] == line)

    def add(month, stage, line, amount):
        row = cell(month, stage, line)
        mv.loc[row, "amount"] = round(float(mv.loc[row, "amount"].iloc[0]) + amount, 2)

    def eps_for(month, stage):
        closing = abs(float(mv.loc[cell(month, stage, "closing"), "amount"].iloc[0]))
        return 0.01 if share is None else max(0.01, round(closing * share, 2))

    for name, group in zip(("opening_not_previous_closing", "flow_line_perturbed", "unmatched_transfer"), months,
                           strict=True):
        for month in group:
            stage = int(rng.integers(1, 4))
            eps = eps_for(int(month), stage)
            if name == "opening_not_previous_closing":      # RI-39 only: the month still adds up
                add(int(month), stage, "opening", eps)
                add(int(month), stage, "remeasurement", -eps)
            elif name == "flow_line_perturbed":             # RI-25
                add(int(month), stage, "remeasurement", eps)
            else:                                           # RI-26 only: the stage still adds up
                add(int(month), stage, "transfer_out", -eps)
                add(int(month), stage, "remeasurement", eps)
            log.append({"op": name, "mode": "point", "month": int(month), "stage": stage, "eps": eps})
    return b, log


# ── FC7 PERIOD_GAP_DUP (point) ─────────────────────────────────────────────
def fc7(book, last, severity, rep, rng):
    b = gen.batch(book, last)
    s = b["snapshot"]
    first = last - 12
    gap = {"low": 1, "med": 1, "high": 3}[severity]
    log = []
    # (a) rows of n live facilities missing for `gap` months
    start = int(rng.integers(first + 1, last - gap + 2))
    span = [pd.Timestamp(gen.MONTH_START[m]) for m in range(start, start + gap)]
    before = s[(s["period"] == pd.Timestamp(gen.MONTH_START[start - 1])) & (s["status"] == "active")
               & (s["outstanding_balance"] > 0)]
    k = _count(severity, len(before), share=0.01)
    victims = rng.choice(before["facility_id"].to_numpy(), size=k, replace=False)
    drop = s["facility_id"].isin(victims) & s["period"].isin(span)
    log.append({"op": "rows_missing", "mode": "point", "n": int(k), "months": gap})
    # (b) n duplicated rows
    keep = np.where(~drop)[0]
    dup = rng.choice(keep, size=_count(severity, len(keep), share=0.01), replace=False)
    log.append({"op": "rows_duplicated", "mode": "point", "n": int(len(dup))})
    # (c) one segment's partition of one month missing (high severity only)
    if severity == "high":
        month = pd.Timestamp(gen.MONTH_START[int(rng.integers(first + 1, last + 1))])
        segment = str(rng.choice(["retail", "sme", "corporate"]))
        drop |= (s["period"] == month) & (s["segment"] == segment)
        log.append({"op": "partition_missing", "mode": "point", "segment": segment, "month": str(month.date())})
    b["snapshot"] = pd.concat([s[~drop], s.loc[dup]], ignore_index=True)
    return b, log


# ── FC8 PREMATURE_CURE (propagate) ─────────────────────────────────────────
def fc8(book, last, severity, rep, rng):
    n = book.cfg.n_fac
    first = last - 12
    ev = book.restructuring
    ev = ev[ev["_month"] <= last]
    snap = book.snapshot.set_index(["_f", "period"])

    def at(facilities, months, column):
        keys = list(zip(facilities, [pd.Timestamp(gen.MONTH_START[m]) for m in months], strict=True))
        return snap[column].reindex(keys).fillna(False).to_numpy(dtype=bool)

    f, m = ev["_facility"].to_numpy(), ev["_month"].to_numpy()
    flagged = at(f, m, "ccris_rr_flag")
    impaired_before = at(f, np.maximum(m - 1, 0), "impaired_flag")
    retail = (ev["retail_rate_increase_rm"] > 0).to_numpy() | np.isin(
        f, np.where(book.facility["segment"].to_numpy() == "retail")[0])
    has_mor = ev["moratorium_start"].notna().to_numpy()
    pools = {
        "early_cure": f[(m >= first - 6) & (m <= last - 2)],
        "lift_while_impaired": f[flagged & (m + 1 >= first + 1) & (m + 1 <= last)],
        "long_moratorium": f[has_mor & (m + 7 >= first) & (m + 7 <= last)],
        "cure_on_event": f[impaired_before & (m >= first + 1)],
        "early_retail_lift": f[flagged & retail & (m >= 12) & (m <= 17)] if last == gen.RETAIL_12M_FROM else f[:0],
    }
    pick = _Picker(rng)
    chosen = {name: pick.take(pool, _count(severity, len(set(pool)), med=5, floor=6)) for name, pool in pools.items()}
    month_of = dict(zip(f, m, strict=True))        # a facility's last event up to the end month
    need = _ints(n, [], 0)
    for fac in chosen["early_retail_lift"]:
        need[fac] = gen.RETAIL_12M_FROM - month_of[fac]
    mut = Mutation(
        early_cure=_ints(n, chosen["early_cure"], {"low": 1, "med": 3, "high": 5}[severity]),
        lift_while_impaired=_mask(n, chosen["lift_while_impaired"]),
        long_moratorium=_ints(n, chosen["long_moratorium"], {"low": 7, "med": 9, "high": 12}[severity]),
        cure_on_event=_mask(n, chosen["cure_on_event"]),
        early_retail_lift=need,
    )
    log = [{"op": name, "mode": "propagate", "n": len(idx), "pool": len(set(pools[name]))}
           for name, idx in chosen.items()]
    return gen.batch(gen.generate(book.cfg, mut), last), log


OPERATORS = {"FC0": fc0, "FC1": fc1, "FC2": fc2, "FC3": fc3, "FC4": fc4, "FC5": fc5, "FC6": fc6, "FC7": fc7,
             "FC8": fc8}
TARGETS = {
    "FC0": ["RI-01", "RI-02", "RI-03", "RI-04"],
    "FC1": [f"RI-{i:02d}" for i in (5, 6, 7, 8, 9, 10, 11, 12, 14, 21)],
    "FC2": ["RI-16", "RI-17", "RI-18", "RI-19", "RI-20", "RI-33", "RI-34"],
    "FC3": ["RI-36", "RI-37"],
    "FC4": ["RI-27", "RI-29"],
    "FC5": ["RI-28", "RI-30", "RI-31", "RI-32"],
    "FC6": ["RI-25", "RI-26", "RI-39"],
    "FC7": ["RI-24", "RI-38"],
    "FC8": ["RI-41", "RI-42", "RI-43", "RI-44", "RI-45"],
}


def plan_for(replicate: int) -> tuple[str, str]:
    """Replicate i uses book i mod 3 and end month i mod 4."""
    return list(BOOKS)[replicate % len(BOOKS)], END_MONTHS[replicate % len(END_MONTHS)]


def mutant(fc: str, severity: str, replicate: int, n_fac: int = N_FAC):
    """Build one non-equivalent mutant. Returns (batch, meta); meta['violated']
    is the oracle's violated set {rule: number of violating keys}."""
    label, end = plan_for(replicate)
    book = clean_book(label, n_fac)
    last = gen.month_index(end)
    discarded = 0
    for attempt in range(MAX_ATTEMPTS):
        rng = rng_for("akad-bench", "synthetic", label, end, fc, severity, replicate, attempt)
        b, log = OPERATORS[fc](book, last, severity, replicate, rng)
        violated = oracle.violated(b)
        if violated:
            return b, {
                "kind": "faulty", "fc": fc, "severity": severity, "replicate": replicate, "book": label,
                "end_month": end, "attempt": attempt, "equivalent_discarded": discarded, "operators": log,
                "targets": TARGETS[fc], "violated": violated, "n_fac": n_fac}
        discarded += 1
    raise RuntimeError(f"{fc}/{severity}/{replicate}: no non-equivalent mutant in {MAX_ATTEMPTS} attempts")


def clean(label: str, end: str, n_fac: int = N_FAC):
    """A clean (or near-miss, or gate) batch with its oracle result (expected empty)."""
    book = clean_book(label, n_fac)
    b = gen.batch(book, gen.month_index(end))
    kind = "near_miss" if label in NEAR_MISS_BOOKS else "gate" if label in GATE_BOOKS else "clean"
    return b, {"kind": kind, "book": label, "end_month": end, "violated": oracle.violated(b), "n_fac": n_fac}
