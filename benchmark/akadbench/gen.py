"""Synthetic Islamic-financing book, clean by construction.

The generator simulates every facility month by month for 2023-01..2024-12
and derives the six tables of spec/schema.yaml:

    repayments -> days past due -> triggers -> impaired flag and stage
    -> allowance (ECL) -> movement table -> general ledger

Everything random is drawn up front from one seed, so the same configuration
always gives the same book, and a run with a *mutation* (a deliberately wrong
derivation step, see inject.py) differs from the clean run only through that
step and whatever depends on it.

Money is held in integer cents inside the simulation and written as floats
rounded to 2 decimal places.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

MONTHS = pd.period_range("2023-01", "2024-12", freq="M")
NM = len(MONTHS)
MONTH_START = np.array([p.start_time.to_datetime64() for p in MONTHS], dtype="datetime64[D]")
MONTH_END = np.array([p.end_time.normalize().to_datetime64() for p in MONTHS], dtype="datetime64[D]")
DAYS_IN = (MONTH_END - MONTH_START).astype(int) + 1
NAT = np.datetime64("NaT", "D")
RETAIL_12M_FROM = int(np.where(MONTHS == pd.Period("2024-12"))[0][0])   # RI-44 in force from this month

# segment, contract_type, product, share, median amount (RM), tenor years (low, high)
PRODUCT_MIX = [
    ("retail",    "musharakah_mutanaqisah", "term",      0.30, 400_000, (15, 30)),
    ("retail",    "tawarruq",               "term",      0.30,  40_000, (3, 8)),
    ("retail",    "ijarah_aitab",           "term",      0.15,  70_000, (5, 9)),
    ("sme",       "murabahah",              "term",      0.15, 500_000, (3, 10)),
    ("sme",       "tawarruq",               "revolving", 0.08, 200_000, (5, 12)),
    ("corporate", "bba",                    "term",      0.02, 5_000_000, (5, 15)),
]


@dataclass
class GenConfig:
    n_fac: int = 10_000
    seed: int = 1
    label: str = "B1"
    near_miss: bool = False      # boundary-heavy but still clean book


@dataclass
class Mutation:
    """Wrong derivation steps, each applied to the facilities of a boolean mask
    (or, for the floor fault, to a set of months). Empty = clean run."""

    late_trigger: np.ndarray | None = None        # FC1a: wrong days-past-due threshold, e.g. 120 (0 = none)
    ignore_non_dpd: np.ndarray | None = None      # FC1b: weakness, over-limit and long-interval triggers ignored
    skip_sicr: np.ndarray | None = None           # FC1c: dpd 31-90 left in stage 1
    wrong_basis: np.ndarray | None = None         # FC1d: stage 2 gets ecl_basis '12m'
    no_floor_exclusion: np.ndarray | None = None  # FC1e: floor_excluded not set
    stage_ignores_impaired: np.ndarray | None = None  # FC1f: an impaired facility is left in stage 2
    partial_as_full: np.ndarray | None = None     # FC3: partial payment counted as full
    early_cure: np.ndarray | None = None          # FC8a: months missing from the 6-month probation (0 = none)
    lift_while_impaired: np.ndarray | None = None # FC8b: CCRIS flag lifted one month after the event
    long_moratorium: np.ndarray | None = None     # FC8c: moratorium length in months (0 = unchanged)
    early_retail_lift: np.ndarray | None = None   # FC8d: months a retail flag needs instead of 12 (0 = none)
    cure_on_event: np.ndarray | None = None       # FC8e: a rescheduling event clears the impaired flag
    floor_shortfall: float = 0.0                  # FC4: stage 1-2 ECL understated; shortfall as a share of the floor
    floor_months: tuple[int, ...] = ()            #      in these month indices

    def mask(self, name: str, n: int) -> np.ndarray:
        value = getattr(self, name)
        return np.zeros(n, dtype=bool) if value is None else np.asarray(value, dtype=bool)

    def ints(self, name: str, n: int) -> np.ndarray:
        value = getattr(self, name)
        return np.zeros(n, dtype=int) if value is None else np.asarray(value, dtype=int)


@dataclass
class Book:
    cfg: GenConfig
    facility: pd.DataFrame
    snapshot: pd.DataFrame
    restructuring: pd.DataFrame
    gl: pd.DataFrame
    movement: pd.DataFrame
    # repayment as matrices [facility, month]: the batch view depends on the as-of date
    rep: dict[str, np.ndarray] = field(default_factory=dict)
    ids: np.ndarray | None = None


def _round_cents(x: np.ndarray) -> np.ndarray:
    """Round half away from zero to whole cents (x is non-negative here)."""
    return np.floor(np.asarray(x, dtype=float) + 0.5).astype(np.int64)


def _first_true(mask: np.ndarray) -> np.ndarray:
    """Index of the first True per row, -1 if none."""
    idx = mask.argmax(axis=1)
    idx[~mask.any(axis=1)] = -1
    return idx


def generate(cfg: GenConfig, mut: Mutation | None = None) -> Book:  # noqa: C901, PLR0915
    mut = mut or Mutation()
    n = cfg.n_fac
    rng = np.random.default_rng(np.random.SeedSequence([cfg.seed, 20261204]))

    # ── facility attributes ────────────────────────────────────────────────
    mix = rng.choice(len(PRODUCT_MIX), size=n, p=[m[3] for m in PRODUCT_MIX])
    segment = np.array([m[0] for m in PRODUCT_MIX], dtype=object)[mix]
    contract_type = np.array([m[1] for m in PRODUCT_MIX], dtype=object)[mix]
    product = np.array([m[2] for m in PRODUCT_MIX], dtype=object)[mix]
    median = np.array([m[4] for m in PRODUCT_MIX], dtype=float)[mix]
    tenor_lo = np.array([m[5][0] for m in PRODUCT_MIX])[mix]
    tenor_hi = np.array([m[5][1] for m in PRODUCT_MIX])[mix]
    is_retail = segment == "retail"
    is_revolving = product == "revolving"

    financing = _round_cents(median * np.exp(rng.normal(0, 0.6, n)) * 100)
    tenor_m = (rng.integers(tenor_lo, tenor_hi + 1) * 12).astype(int)
    # origination month index relative to 2023-01 (negative = before the window)
    orig_m = rng.integers(-108, NM - 2, size=n)
    mat_m = orig_m + tenor_m
    short = mat_m < 3                      # would have matured before the window: start it later
    orig_m[short] = rng.integers(-24, 6, size=short.sum())
    mat_m = orig_m + tenor_m
    profit_rate = np.round(rng.uniform(0.03, 0.09, n), 4)
    selling_price = _round_cents(financing * (1 + profit_rate * tenor_m / 12 * 0.55))
    interval = np.ones(n, dtype=int)
    not_retail = ~is_retail & ~is_revolving
    r = rng.random(n)
    interval[not_retail & (r < 0.20)] = 3
    interval[not_retail & (r < 0.04)] = 6
    interval[not_retail & (r < 0.01)] = 12
    counterparty = np.full(n, "private", dtype=object)
    r = rng.random(n)
    counterparty[(segment == "sme") & (r < 0.05)] = "govt_guaranteed"
    counterparty[(segment == "corporate") & (r < 0.15)] = "bank"
    counterparty[(segment == "corporate") & (r >= 0.15) & (r < 0.25)] = "dfi"
    poci = rng.random(n) < 0.003
    due_day = np.ones(n, dtype=int) if cfg.near_miss else rng.integers(1, 29, size=n)
    z = rng.normal(0, 1, n)                                    # latent credit risk
    pd12 = rng.uniform(0.002, 0.02, n)
    pd_life = rng.uniform(0.05, 0.30, n)
    lgd = rng.uniform(0.25, 0.70, n)
    n_inst = np.maximum(tenor_m // interval, 1)
    principal_part = financing // n_inst
    inst_amt = _round_cents(selling_price / n_inst)
    limit = financing.copy()                                   # approved limit (revolving: the line)
    inst_amt[is_revolving] = _round_cents(limit[is_revolving] * 0.05)
    ids = np.array([f"{cfg.label}-{i:07d}" for i in range(n)], dtype=object)

    orig_date = (MONTH_START[0].astype("datetime64[M]") + orig_m).astype("datetime64[D]") + (due_day - 1)
    mat_date = (MONTH_START[0].astype("datetime64[M]") + mat_m).astype("datetime64[D]") + (due_day - 1)
    facility = pd.DataFrame({
        "facility_id": ids,
        "customer_id": [f"C-{cfg.label}-{i:07d}" for i in rng.integers(0, max(int(n * 0.6), 1), size=n)],
        "segment": segment, "contract_type": contract_type, "product": product,
        "origination_date": orig_date.astype("datetime64[ns]"), "maturity_date": mat_date.astype("datetime64[ns]"),
        "financing_amount": financing / 100, "selling_price": selling_price / 100, "approved_limit": limit / 100,
        "repay_interval_months": interval, "profit_rate": profit_rate,
        "counterparty_class": counterparty, "poci_flag": poci,
    })

    # ── mutation masks ─────────────────────────────────────────────────────
    m_late = mut.ints("late_trigger", n)
    m_nondpd = mut.mask("ignore_non_dpd", n)
    m_stage = mut.mask("stage_ignores_impaired", n)
    m_evcure = mut.mask("cure_on_event", n)
    m_nosicr = mut.mask("skip_sicr", n)
    m_basis = mut.mask("wrong_basis", n)
    m_nofloor = mut.mask("no_floor_exclusion", n)
    m_partial = mut.mask("partial_as_full", n)
    m_cure_k = mut.ints("early_cure", n)
    m_lift = mut.mask("lift_while_impaired", n)
    m_longmor = mut.ints("long_moratorium", n)
    m_retail = mut.ints("early_retail_lift", n)

    # ── everything random about behaviour, drawn up front ──────────────────
    U = rng.random((10, n, NM))                                # noqa: N806
    util = rng.beta(2, 3, n)
    stress = 4.0 if cfg.near_miss else 1.0
    p_miss = np.clip(0.012 * np.exp(0.9 * z), 0.001, 0.25) * stress
    p_partial = 0.003 * stress

    # ── state ──────────────────────────────────────────────────────────────
    cols = np.arange(NM)
    due = np.zeros((n, NM), dtype=bool)
    due_date = np.full((n, NM), NAT)
    part_date = np.full((n, NM), NAT)
    part_amt = np.zeros((n, NM), dtype=np.int64)
    full_date = np.full((n, NM), NAT)
    revised = np.zeros((n, NM), dtype=bool)

    remaining = np.clip((mat_m - np.maximum(orig_m, 0)) / tenor_m, 0.02, 1.0)
    bal = _round_cents(financing * np.where(orig_m < 0, np.clip((mat_m - 0) / tenor_m, 0.02, 1.0), 1.0))
    bal[is_revolving] = _round_cents(limit[is_revolving] * util[is_revolving])
    del remaining
    gone = np.zeros(n, dtype=bool)
    impaired = poci.copy()
    stage = np.where(poci, 3, 1)
    grade = np.where(poci, 9, np.clip(np.round(2.5 + z), 1, 4)).astype(int)
    ecl = np.zeros(n, dtype=np.int64)
    present = np.zeros(n, dtype=bool)
    rr = np.zeros(n, dtype=bool)
    ccris = np.zeros(n, dtype=bool)
    akpk = np.zeros(n, dtype=bool)
    on_revised = np.zeros(n, dtype=bool)
    weakness = np.zeros(n, dtype=bool)
    over_days = np.zeros(n, dtype=int)
    run_rev = np.zeros(n, dtype=int)        # months of "paid in full and on revised terms"
    run_paid = np.zeros(n, dtype=int)       # months of "paid in full"
    last_event = np.full(n, -99)
    n_events = np.zeros(n, dtype=int)
    has_mor = np.zeros(n, dtype=bool)
    mor_first = np.full(n, 10**6)           # first and last month index of the moratorium
    mor_last = np.full(n, -1)
    mor_start_d = np.full(n, NAT)
    mor_end_d = np.full(n, NAT)
    retail_needs_12 = np.zeros(n, dtype=bool)
    sicr_other = z > 2.0                    # a persistent qualitative indicator
    event_month_of_flag = np.full(n, -99)

    snap_parts: list[pd.DataFrame] = []
    events: list[dict] = []
    gl_rows: list[tuple] = []
    mov_rows: list[tuple] = []
    opening = np.zeros(4, dtype=np.int64)   # closing allowance of the previous month, by stage 1..3

    for m in range(NM):
        active = (orig_m <= m) & ~gone
        in_mor = active & has_mor & (mor_first <= m) & (m <= mor_last)
        month_date = MONTH_START[m]

        # 1. instalment falling due
        due_now = active & ~in_mor & (m > orig_m) & ((m - orig_m) % interval == 0) & (m <= mat_m)
        due[:, m] = due_now
        due_date[due_now, m] = month_date + (due_day[due_now] - 1)
        revised[:, m] = on_revised

        # 2. payment behaviour
        unpaid = due[:, : m + 1] & np.isnat(full_date[:, : m + 1])
        prior = unpaid[:, :m].any(axis=1) if m else np.zeros(n, dtype=bool)
        pay_day = month_date + (np.minimum(due_day + 3, 28) - 1)
        u = U[0, :, m]
        fresh = due_now & ~prior
        miss = fresh & (u < p_miss)
        partial = fresh & ~miss & (u < p_miss + p_partial)
        on_time = fresh & ~miss & ~partial
        full_date[on_time, m] = due_date[on_time, m]
        part_date[partial, m] = due_date[partial, m]
        part_amt[partial, m] = _round_cents(inst_amt[partial] * (0.1 + 0.85 * U[1, partial, m]))
        u = U[2, :, m]
        catch = active & prior & (u < 0.35)
        roll = active & prior & ~catch & (u < 0.50)
        if catch.any():
            sel = unpaid & catch[:, None]
            full_date[:, : m + 1][sel] = np.broadcast_to(pay_day[:, None], sel.shape)[sel]
        if roll.any():
            first = _first_true(unpaid)
            rows = np.where(roll & (first >= 0))[0]
            full_date[rows, first[rows]] = pay_day[rows]
        paid_now = (full_date[:, : m + 1] >= month_date) & (full_date[:, : m + 1] <= MONTH_END[m])
        n_paid = paid_now.sum(axis=1)

        # 3. rescheduling / restructuring event
        eligible = (
            active & (m >= 1) & (stage >= 2) & ~poci & ~in_mor & (m - last_event >= 12) & (n_events < 2) & (m < mat_m)
        )
        event = eligible & (U[3, :, m] < (0.10 if cfg.near_miss else 0.05))
        ev_rows = np.where(event)[0]
        event_date = np.full(n, NAT)
        if len(ev_rows):
            e = ev_rows
            is_restructure = U[4, e, m] < 0.40
            wants_mor = (U[5, e, m] < 0.30) & ~has_mor[e]
            mor_only = wants_mor & (U[6, e, m] < 0.20)
            is_akpk = is_retail[e] & (U[7, e, m] < 0.15)
            upgrade = U[8, e, m] < 0.05
            increase = np.where(is_retail[e], np.round(U[9, e, m] * 150, 2), 0.0)
            length = 1 + (U[6, e, m] * 5).astype(int)                       # 1..5 months
            six_ok = cfg.near_miss & (DAYS_IN[m] == 31)                     # exactly 6 months is still valid
            if six_ok:
                length = np.where(U[8, e, m] < 0.5, 6, length)
            length = np.where(m_longmor[e] > 0, m_longmor[e], length)       # FC8c
            ev_date = np.where(wants_mor & (length >= 6), MONTH_END[m], month_date + 25)
            app_date = np.where(wants_mor & (length >= 6), ev_date, ev_date - (U[1, e, m] * 21).astype(int))
            event_date[e] = ev_date
            qualifying = ~mor_only & ~is_akpk & ~(is_retail[e] & (increase < 50))
            settle = e[~mor_only]
            if len(settle):
                sel = np.zeros((n, m + 1), dtype=bool)
                sel[settle] = due[settle, : m + 1] & np.isnat(full_date[settle, : m + 1])
                full_date[:, : m + 1][sel] = np.broadcast_to(event_date[:, None], sel.shape)[sel]
            first_mor = m + 1
            start_d = (MONTH_START[0].astype("datetime64[M]") + first_mor).astype("datetime64[D]")
            end_d = (MONTH_START[0].astype("datetime64[M]") + (first_mor + length)).astype("datetime64[D]") - 1
            g_before = grade[e]
            g_after = np.where(upgrade, np.maximum(g_before - 1, 1), g_before)
            for i, f in enumerate(e):
                events.append({
                    "event_id": f"E-{cfg.label}-{f:07d}-{m:02d}",
                    "facility_id": ids[f],
                    "event_date": ev_date[i], "application_date": app_date[i],
                    "kind": "restructure" if is_restructure[i] else "reschedule",
                    "moratorium_only": bool(mor_only[i]),
                    "new_aqad_ref": f"AQD-{f:07d}-{m:02d}" if is_restructure[i] else None,
                    "new_selling_price": float(selling_price[f]) / 100 if is_restructure[i] else None,
                    "compensation_capitalised": 0.0,
                    "moratorium_start": start_d if wants_mor[i] else NAT,
                    "moratorium_end": end_d[i] if wants_mor[i] else NAT,
                    "akpk_flag": bool(is_akpk[i]),
                    "grade_before": int(g_before[i]), "grade_after": int(g_after[i]),
                    "upgrade_evidence_ref": f"EVD-{f:07d}-{m:02d}" if g_after[i] < g_before[i] else None,
                    "retail_rate_increase_rm": float(increase[i]),
                    "_facility": int(f), "_month": m,
                })
            w = e[wants_mor]
            has_mor[w] = True
            mor_first[w] = first_mor
            mor_last[w] = first_mor + length[wants_mor] - 1
            mor_start_d[w] = start_d
            mor_end_d[w] = end_d[wants_mor]
            rr[e] = True
            on_revised[e] = True
            akpk[e[is_akpk]] = True
            flagged = e[qualifying]
            ccris[flagged] = True
            event_month_of_flag[flagged] = m
            retail_needs_12[flagged] = is_retail[flagged] & (m + 12 >= RETAIL_12M_FROM)
            weakness[e] = False
            last_event[e] = m
            n_events[e] += 1

        # 4. days past due (FR22-S10.8): the true figure and, for FC3, the wrong one
        unpaid = due[:, : m + 1] & np.isnat(full_date[:, : m + 1])
        seen = unpaid & ~(m_partial[:, None] & ~np.isnat(part_date[:, : m + 1]))
        first = _first_true(seen)
        has_arrears = first >= 0
        d0 = np.where(has_arrears, due_date[np.arange(n), np.maximum(first, 0)], NAT)
        raw = np.where(has_arrears, (MONTH_END[m] - d0).astype(float), 0).astype(int)
        lo = np.maximum(d0 + 1, mor_start_d)
        hi = np.minimum(MONTH_END[m], mor_end_d)
        mor_days = np.where(has_arrears & has_mor, np.maximum((hi - lo).astype(float) + 1, 0), 0).astype(int)
        dpd = np.where(active, raw - mor_days, 0)
        truly_unpaid = unpaid.any(axis=1)
        mia = dpd // 30

        # 5. other triggers
        over = active & is_revolving & ((U[4, :, m] < 0.005 * stress) | ((over_days > 0) & (U[5, :, m] < 0.75)))
        over_days = np.where(over, over_days + DAYS_IN[m], 0)
        weakness |= active & ~is_retail & ~event & (U[6, :, m] < 0.002 * stress)
        non_dpd = (is_revolving & (over_days > 90)) | weakness | ((interval >= 3) & (dpd > 0))
        trigger = (
            (dpd > np.where(m_late > 0, m_late, 90)) | ((mia > 3) & (m_late == 0)) | (non_dpd & ~m_nondpd)
        )

        # 6. repayment runs (the month of an event starts a new run)
        paid_full = active & ~in_mor & ~truly_unpaid & (dpd == 0) & ~event
        run_paid = np.where(paid_full, run_paid + 1, 0)
        run_rev = np.where(paid_full & on_revised, run_rev + 1, 0)

        # 7. CCRIS flag, impairment and stage
        # Retail flags need 12 months once CR24-App1-6 is in force (RI-44); the bank applies it
        # early to events whose 12th month falls in or after 2024-12.
        twelve = retail_needs_12 | (is_retail & (m >= RETAIL_12M_FROM))
        need = np.where(twelve, np.where(m_retail > 0, m_retail, 12), 6) - m_cure_k
        lift = ccris & ~event & ~trigger & (run_rev >= need) & (run_paid >= need)
        lift |= ccris & m_lift & ~event & (m == event_month_of_flag + 1)           # FC8b
        ccris = ccris & ~lift
        cure_ok = ~event & (~rr | (run_rev >= 6 - m_cure_k))
        forced = ccris & ~akpk
        impaired = active & (poci | trigger | forced | (impaired & ~cure_ok))
        impaired = np.where(m_evcure & event, active & (poci | trigger), impaired)          # FC8e
        sicr_override = active & (dpd > 30) & (dpd <= 90) & (U[7, :, m] < 0.03) & ~impaired
        stage2 = ((dpd > 30) & ~sicr_override & ~m_nosicr) | ccris | sicr_other
        stage = np.where(impaired & ~m_stage, 3, np.where(stage2 | impaired, 2, 1))
        grade = np.where(stage == 3, 8 + (lgd > 0.45) + (lgd > 0.6),
                         np.where(stage == 2, 5 + (pd_life > 0.13) + (pd_life > 0.22), np.clip(np.round(2.5 + z), 1, 4)))
        grade = grade.astype(int)

        # 8. balance and derecognition
        bal = np.where(is_revolving, bal, np.maximum(bal - principal_part * n_paid, 100))
        if m:
            drift = np.clip(util + (U[8, :, m] - 0.5) * 0.1, 0.02, 1.0)
            util = np.where(is_revolving, drift, util)
        bal = np.where(is_revolving, _round_cents(limit * np.where(over_days > 0, 1.05, util)), bal)
        leaving = active & (
            (m >= mat_m) | (dpd > 540) | (~truly_unpaid & ~impaired & ~rr & (U[9, :, m] < 0.002))
        )
        written_off = leaving & (dpd > 540)
        bal = np.where(leaving, 0, bal)

        # 9. allowance, profit, assessment
        ecl_raw = np.where(stage == 1, bal * pd12 * lgd, np.where(stage == 2, bal * pd_life * lgd, bal * lgd))
        ecl_new = _round_cents(ecl_raw)
        floor_excl = np.isin(counterparty, ["govt_guaranteed", "bank", "dfi"]) & ~m_nofloor
        s12 = active & (stage < 3)
        ecl12 = int(ecl_new[s12].sum())
        ecl3 = int(ecl_new[active & (stage == 3)].sum())
        base = int(bal[active & ~floor_excl].sum())
        requirement = int(_round_cents(np.array(max(base - ecl3, 0) / 100.0)))
        margin = 0 if cfg.near_miss else int(requirement * 0.005 * U[0, 0, m])
        reserve = max(0, requirement - ecl12) + margin
        if mut.floor_shortfall and m in mut.floor_months and ecl12 > 0:        # FC4 (propagating form)
            target = max(int(requirement * (1 - mut.floor_shortfall)) - reserve, 0)
            ecl_new = np.where(s12, _round_cents(ecl_new * (target / ecl12)), ecl_new)
            # rounding can leave the total a few cents above the target: take them off the largest item
            excess = int(ecl_new[s12].sum()) - target
            if excess > 0:
                big = np.where(s12)[0][np.argmax(ecl_new[s12])]
                ecl_new[big] -= min(excess, int(ecl_new[big]))
        # Rounded DOWN to the cent: a rate such as 6% gives exact half-cent ties (0.005 x odd cents),
        # and a tie must not depend on how a tool's float arithmetic happens to round it (RI-23).
        profit = np.floor(profit_rate / 12 * np.maximum(bal - np.where(stage == 3, ecl_new, 0), 0)).astype(np.int64)
        individually = (segment == "corporate") | (bal > 300_000_000)
        ind_allow = np.where(individually & (stage == 3), ecl_new, 0)
        pool = np.where(individually & (ind_allow > 0), None,
                        np.char.add(np.char.add("POOL-", segment.astype(str)), np.char.add("-S", stage.astype(str))))

        # 10. movement of the allowance (cents, by stage 1..3)
        lines = {k: np.zeros(4, dtype=np.int64) for k in
                 ("transfer_in", "transfer_out", "new_originated", "derecognised", "remeasurement", "write_off")}
        new = active & ~present
        stay = active & present
        prev_stage = np.asarray(stage_prev) if m else stage
        if m:
            moved = stay & (prev_stage != stage)
            np.add.at(lines["transfer_out"], prev_stage[moved], -ecl[moved])
            np.add.at(lines["transfer_in"], stage[moved], ecl[moved])
            left = stay & leaving
            np.add.at(lines["write_off"], stage[left & written_off], -ecl[left & written_off])
            np.add.at(lines["derecognised"], stage[left & ~written_off], -ecl[left & ~written_off])
            keep = stay & ~leaving
            np.add.at(lines["remeasurement"], stage[keep], ecl_new[keep] - ecl[keep])
        np.add.at(lines["new_originated"], stage[new], ecl_new[new])
        closing = np.zeros(4, dtype=np.int64)
        np.add.at(closing, stage[active], ecl_new[active])
        for k in (1, 2, 3):
            mov_rows.append((month_date, k, "opening", opening[k]))
            for name, values in lines.items():
                mov_rows.append((month_date, k, name, values[k]))
            mov_rows.append((month_date, k, "closing", closing[k]))
        opening = closing

        # 11. general ledger
        act = active
        gl_month = {
            "GROSS_FINANCING": int(bal[act].sum()),
            "FLOOR_BASE": base,
            "ECL_S1": int(closing[1]), "ECL_S2": int(closing[2]), "ECL_S3": int(closing[3]),
            "REG_RESERVE": reserve,
            "PROFIT_INC_IMPAIRED": int(profit[act & (stage == 3)].sum()),
            "PROFIT_INC_OTHER": int(profit[act & (stage < 3)].sum()),
        }
        gl_rows.extend((month_date, account, amount) for account, amount in gl_month.items())

        # 12. snapshot rows of the month
        a = np.where(active)[0]
        snap_parts.append(pd.DataFrame({
            "facility_id": ids[a], "period": month_date, "_f": a,
            "segment": segment[a], "contract_type": contract_type[a], "product": product[a],
            "repay_interval_months": interval[a], "profit_rate": profit_rate[a],
            "counterparty_class": counterparty[a], "poci_flag": poci[a],
            "outstanding_balance": bal[a] / 100, "dpd": dpd[a], "months_in_arrears": mia[a],
            "overlimit_days": over_days[a], "weakness_flag": weakness[a], "impaired_flag": impaired[a],
            "stage": stage[a], "sicr_override_flag": sicr_override[a],
            "default_override_flag": np.zeros(len(a), dtype=bool),
            "rr_flag": rr[a], "ccris_rr_flag": ccris[a], "akpk_flag": akpk[a],
            "moratorium_flag": in_mor[a], "period_paid_in_full": paid_full[a], "on_revised_terms": on_revised[a],
            "floor_excluded": floor_excl[a], "ecl_amount": ecl_new[a] / 100,
            "ecl_basis": np.where((stage[a] == 1) | ((stage[a] == 2) & m_basis[a]), "12m", "lifetime"),
            "individually_assessed": individually[a], "individual_allowance": ind_allow[a] / 100,
            "collective_pool_id": pool[a], "credit_grade": grade[a], "profit_income": profit[a] / 100,
            "status": np.where(leaving[a], "derecognised", "active"),
        }))

        present = active & ~leaving
        gone |= leaving
        ecl = ecl_new
        stage_prev = stage.copy()

    snapshot = pd.concat(snap_parts, ignore_index=True)
    snapshot["period"] = snapshot["period"].astype("datetime64[ns]")
    restructuring = pd.DataFrame(events) if events else _empty_events()
    for c in ("event_date", "application_date", "moratorium_start", "moratorium_end"):
        restructuring[c] = pd.to_datetime(restructuring[c])
    gl = pd.DataFrame(gl_rows, columns=["period", "account", "amount"])
    movement = pd.DataFrame(mov_rows, columns=["period", "stage", "line", "amount"])
    for frame in (gl, movement):
        frame["period"] = frame["period"].astype("datetime64[ns]")
        frame["amount"] = frame["amount"].astype(np.int64) / 100

    rep = {"due": due, "due_date": due_date, "amount_due": inst_amt, "part_date": part_date,
           "part_amt": part_amt, "full_date": full_date, "revised": revised}
    return Book(cfg, facility, snapshot, restructuring, gl, movement, rep, ids)


def _empty_events() -> pd.DataFrame:
    return pd.DataFrame(columns=[
        "event_id", "facility_id", "event_date", "application_date", "kind", "moratorium_only", "new_aqad_ref",
        "new_selling_price", "compensation_capitalised", "moratorium_start", "moratorium_end", "akpk_flag",
        "grade_before", "grade_after", "upgrade_evidence_ref", "retail_rate_increase_rm", "_facility", "_month"])


def repayment_as_of(book: Book, last_month: int) -> pd.DataFrame:
    """The repayment table as it stands on the last day of month *last_month*:
    instalments due by then, each with the payment recorded by then."""
    rep = book.rep
    as_of = MONTH_END[last_month]
    f, m = np.where(rep["due"][:, : last_month + 1])
    full = rep["full_date"][f, m]
    part = rep["part_date"][f, m]
    paid_full = ~np.isnat(full) & (full <= as_of)
    paid_part = ~paid_full & ~np.isnat(part) & (part <= as_of)
    amount_due = rep["amount_due"][f]
    out = pd.DataFrame({
        "facility_id": book.ids[f],
        "instalment_no": 0,
        "due_date": rep["due_date"][f, m].astype("datetime64[ns]"),
        "amount_due": amount_due / 100,
        "amount_paid": np.where(paid_full, amount_due, np.where(paid_part, rep["part_amt"][f, m], 0)) / 100,
        "paid_date": np.where(paid_full, full, np.where(paid_part, part, NAT)).astype("datetime64[ns]"),
        "revised_terms_flag": rep["revised"][f, m],
    })
    out["instalment_no"] = out.groupby("facility_id").cumcount() + 1
    return out


def batch(book: Book, last_month: int, months: int = 13) -> dict[str, pd.DataFrame]:
    """The six tables a tool receives for the 13 months ending at *last_month*."""
    first = last_month - months + 1
    if first < 0:
        raise ValueError("the batch starts before the book")
    lo, hi = pd.Timestamp(MONTH_START[first]), pd.Timestamp(MONTH_START[last_month])
    as_of = pd.Timestamp(MONTH_END[last_month])

    def window(frame: pd.DataFrame) -> pd.DataFrame:
        return frame[(frame["period"] >= lo) & (frame["period"] <= hi)].reset_index(drop=True)

    events = book.restructuring[book.restructuring["event_date"] <= as_of]
    return {
        "facility": book.facility[book.facility["origination_date"] <= as_of].reset_index(drop=True),
        "snapshot": window(book.snapshot).drop(columns=["_f"]),
        "repayment": repayment_as_of(book, last_month),
        "restructuring": events.drop(columns=["_facility", "_month"]).reset_index(drop=True),
        "gl": window(book.gl),
        "movement": window(book.movement),
    }


def month_index(label: str) -> int:
    return int(np.where(MONTHS == pd.Period(label))[0][0])
