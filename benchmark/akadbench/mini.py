"""A tiny hand-built book for the specification examples.

Five facilities over 13 months (2023-12 .. 2024-12), small enough to read by
eye and clean under every catalogue rule:

  A  retail term facility, pays every instalment on time
  B  SME revolving line, always within its limit
  C  corporate facility of a bank counterparty (excluded from the floor),
     quarterly instalments
  D  retail facility: two missed instalments, restructured on 2024-02-26
     (reported to CCRIS, so impaired), six clean months, cured in 2024-08
  E  SME facility: one missed instalment, a moratorium-only rescheduling on
     2024-02-26 with a moratorium from 2024-03-01 to 2024-05-31, arrears paid
     in 2024-06

The ledger and the movement table are derived from the snapshot, so an
example that edits the snapshot must also say whether the ledger follows
(see apply_example).
"""
from __future__ import annotations

import copy

import pandas as pd

MONTHS = [p.to_timestamp() for p in pd.period_range("2023-12", "2024-12", freq="M")]
D = pd.Timestamp


def _facilities() -> pd.DataFrame:
    rows = [
        ("A", "retail", "tawarruq", "term", 60_000.0, 72_000.0, 60_000.0, 1, 0.06, "private"),
        ("B", "sme", "tawarruq", "revolving", 200_000.0, 200_000.0, 200_000.0, 1, 0.07, "private"),
        ("C", "corporate", "bba", "term", 5_000_000.0, 6_500_000.0, 5_000_000.0, 3, 0.05, "bank"),
        ("D", "retail", "musharakah_mutanaqisah", "term", 400_000.0, 620_000.0, 400_000.0, 1, 0.045, "private"),
        ("E", "sme", "murabahah", "term", 500_000.0, 590_000.0, 500_000.0, 1, 0.065, "private"),
    ]
    out = pd.DataFrame(rows, columns=[
        "facility_id", "segment", "contract_type", "product", "financing_amount", "selling_price",
        "approved_limit", "repay_interval_months", "profit_rate", "counterparty_class"])
    out.insert(1, "customer_id", ["C-" + f for f in out["facility_id"]])
    out["origination_date"] = D("2021-06-05")
    out["maturity_date"] = D("2031-06-05")
    out["poci_flag"] = False
    return out[[
        "facility_id", "customer_id", "segment", "contract_type", "product", "origination_date", "maturity_date",
        "financing_amount", "selling_price", "approved_limit", "repay_interval_months", "profit_rate",
        "counterparty_class", "poci_flag"]]


def _snapshot(facility: pd.DataFrame) -> pd.DataFrame:
    balance = {"A": 30_000.0, "B": 120_000.0, "C": 4_000_000.0, "D": 350_000.0, "E": 420_000.0}
    rows = []
    for _, f in facility.iterrows():
        for i, month in enumerate(MONTHS):
            fid = f["facility_id"]
            row = {
                "facility_id": fid, "period": month,
                "segment": f["segment"], "contract_type": f["contract_type"], "product": f["product"],
                "repay_interval_months": f["repay_interval_months"], "profit_rate": f["profit_rate"],
                "counterparty_class": f["counterparty_class"], "poci_flag": False,
                "outstanding_balance": balance[fid], "dpd": 0, "months_in_arrears": 0, "overlimit_days": 0,
                "weakness_flag": False, "impaired_flag": False, "stage": 1,
                "sicr_override_flag": False, "default_override_flag": False,
                "rr_flag": False, "ccris_rr_flag": False, "akpk_flag": False, "moratorium_flag": False,
                "period_paid_in_full": True, "on_revised_terms": False,
                "floor_excluded": f["counterparty_class"] in ("govt_guaranteed", "bank", "dfi"),
                "ecl_basis": "12m", "individually_assessed": fid == "C", "individual_allowance": 0.0,
                "collective_pool_id": f"POOL-{f['segment']}", "credit_grade": 3, "status": "active",
            }
            if fid == "D":
                # instalments of 2023-12-05 and 2024-01-05 missed; restructured 2024-02-26; cured 2024-08
                if i == 0:
                    row.update(dpd=26, period_paid_in_full=False)
                elif i == 1:
                    row.update(dpd=57, months_in_arrears=1, stage=2, period_paid_in_full=False)
                if i >= 2:
                    row.update(rr_flag=True, on_revised_terms=True)
                if 2 <= i <= 7:
                    row.update(impaired_flag=True, stage=3, ccris_rr_flag=True)
                if i == 2:
                    row.update(period_paid_in_full=False)        # the month of the event starts a new run
            if fid == "E":
                # instalments of 2024-01-10 and 2024-02-10 missed; moratorium 2024-03..05; paid 2024-06-13
                if i == 1:
                    row.update(dpd=21, period_paid_in_full=False)
                if 2 <= i <= 5:
                    row.update(dpd=50, months_in_arrears=1, stage=2, period_paid_in_full=False)
                if i >= 2:
                    row.update(rr_flag=True, on_revised_terms=True)
                if 3 <= i <= 5:
                    row.update(moratorium_flag=True)
            stage = row["stage"]
            rate = {1: 0.005, 2: 0.08, 3: 0.40}[stage]
            row["ecl_amount"] = round(row["outstanding_balance"] * rate, 2)
            row["ecl_basis"] = "12m" if stage == 1 else "lifetime"
            row["credit_grade"] = {1: 3, 2: 6, 3: 9}[stage]
            net = row["outstanding_balance"] - (row["ecl_amount"] if stage == 3 else 0.0)
            row["profit_income"] = int(f["profit_rate"] / 12 * net * 100) / 100     # rounded down to the cent
            rows.append(row)
    columns = [
        "facility_id", "period", "segment", "contract_type", "product", "repay_interval_months", "profit_rate",
        "counterparty_class", "poci_flag", "outstanding_balance", "dpd", "months_in_arrears", "overlimit_days",
        "weakness_flag", "impaired_flag", "stage", "sicr_override_flag", "default_override_flag", "rr_flag",
        "ccris_rr_flag", "akpk_flag", "moratorium_flag", "period_paid_in_full", "on_revised_terms",
        "floor_excluded", "ecl_amount", "ecl_basis", "individually_assessed", "individual_allowance",
        "collective_pool_id", "credit_grade", "profit_income", "status"]
    return pd.DataFrame(rows)[columns]


def _repayment() -> pd.DataFrame:
    rows = []

    def add(fid: str, no: int, due: str, amount: float, paid: str | None, revised: bool = False) -> None:
        rows.append({
            "facility_id": fid, "instalment_no": no, "due_date": D(due), "amount_due": amount,
            "amount_paid": amount if paid else 0.0, "paid_date": D(paid) if paid else pd.NaT,
            "revised_terms_flag": revised})

    for i, month in enumerate(MONTHS):
        ym = month.strftime("%Y-%m")
        add("A", i + 1, f"{ym}-05", 1_000.0, f"{ym}-05")
        add("B", i + 1, f"{ym}-15", 6_000.0, f"{ym}-15")
        if i % 3 == 0:
            add("C", i // 3 + 1, f"{ym}-20", 150_000.0, f"{ym}-20")
        # D: the first two instalments are settled by the restructuring of 2024-02-26
        paid_d = "2024-02-26" if i <= 2 else f"{ym}-05"
        add("D", i + 1, f"{ym}-05", 2_300.0, paid_d, revised=i >= 3)
        # E: nothing falls due during the moratorium; the arrears are paid on 2024-06-13
        if not 3 <= i <= 5:
            paid_e = "2024-06-13" if i in (1, 2, 6) else f"{ym}-10"
            add("E", len([r for r in rows if r["facility_id"] == "E"]) + 1, f"{ym}-10", 5_200.0, paid_e,
                revised=i >= 6)
    return pd.DataFrame(rows)


def _restructuring() -> pd.DataFrame:
    return pd.DataFrame([
        {"event_id": "EV-D1", "facility_id": "D", "event_date": D("2024-02-26"), "application_date": D("2024-02-12"),
         "kind": "restructure", "moratorium_only": False, "new_aqad_ref": "AQD-D1", "new_selling_price": 640_000.0,
         "compensation_capitalised": 0.0, "moratorium_start": pd.NaT, "moratorium_end": pd.NaT, "akpk_flag": False,
         "grade_before": 6, "grade_after": 6, "upgrade_evidence_ref": None, "retail_rate_increase_rm": 80.0},
        {"event_id": "EV-E1", "facility_id": "E", "event_date": D("2024-02-26"), "application_date": D("2024-02-20"),
         "kind": "reschedule", "moratorium_only": True, "new_aqad_ref": None, "new_selling_price": None,
         "compensation_capitalised": 0.0, "moratorium_start": D("2024-03-01"), "moratorium_end": D("2024-05-31"),
         "akpk_flag": False, "grade_before": 6, "grade_after": 6, "upgrade_evidence_ref": None,
         "retail_rate_increase_rm": 0.0},
    ])


def derive_ledger(snapshot: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """A general ledger and a movement table that agree with *snapshot*."""
    gl_rows, mov_rows = [], []
    previous: dict[int, float] | None = None
    for month in sorted(snapshot["period"].unique()):
        s = snapshot[snapshot["period"] == month]
        ecl = {k: round(float(s.loc[s["stage"] == k, "ecl_amount"].sum()), 2) for k in (1, 2, 3)}
        base = round(float(s.loc[~s["floor_excluded"].astype(bool), "outstanding_balance"].sum()), 2)
        requirement = round(0.01 * (base - ecl[3]), 2)
        accounts = {
            "GROSS_FINANCING": round(float(s["outstanding_balance"].sum()), 2),
            "FLOOR_BASE": base,
            "ECL_S1": ecl[1], "ECL_S2": ecl[2], "ECL_S3": ecl[3],
            "REG_RESERVE": round(max(0.0, requirement - ecl[1] - ecl[2]) + 100.0, 2),
            "PROFIT_INC_IMPAIRED": round(float(s.loc[s["stage"] == 3, "profit_income"].sum()), 2),
            "PROFIT_INC_OTHER": round(float(s.loc[s["stage"] != 3, "profit_income"].sum()), 2),
        }
        gl_rows += [{"period": pd.Timestamp(month), "account": a, "amount": v} for a, v in accounts.items()]
        for k in (1, 2, 3):
            opening = ecl[k] if previous is None else previous[k]
            lines = {"opening": opening, "transfer_in": 0.0, "transfer_out": 0.0, "new_originated": 0.0,
                     "derecognised": 0.0, "remeasurement": round(ecl[k] - opening, 2), "write_off": 0.0,
                     "closing": ecl[k]}
            mov_rows += [{"period": pd.Timestamp(month), "stage": k, "line": name, "amount": v}
                         for name, v in lines.items()]
        previous = ecl
    return pd.DataFrame(gl_rows), pd.DataFrame(mov_rows)


def base_batch() -> dict[str, pd.DataFrame]:
    facility = _facilities()
    snapshot = _snapshot(facility)
    gl, movement = derive_ledger(snapshot)
    return {"facility": facility, "snapshot": snapshot, "repayment": _repayment(),
            "restructuring": _restructuring(), "gl": gl, "movement": movement}


def _match(frame: pd.DataFrame, where: dict) -> pd.Series:
    mask = pd.Series(True, index=frame.index)
    for column, value in where.items():
        if isinstance(value, list):                      # a list matches any of its values
            targets = [pd.Timestamp(v) for v in value] if pd.api.types.is_datetime64_any_dtype(frame[column]) else value
            mask &= frame[column].isin(targets)
            continue
        target = pd.Timestamp(value) if pd.api.types.is_datetime64_any_dtype(frame[column]) else value
        mask &= frame[column] == target
    return mask


def _coerce(frame: pd.DataFrame, column: str, value):
    if pd.api.types.is_datetime64_any_dtype(frame[column]):
        return pd.NaT if value is None else pd.Timestamp(value)
    return value


def apply_example(case: dict) -> dict[str, pd.DataFrame]:
    """Build the batch of one specification example.

    A case edits the base book, in this order:

      set:      {table: [{where: {col: value, ...}, values: {col: value, ...}}, ...]}
      delete:   {table: [{col: value, ...}, ...]}             rows matching every pair
      add:      {table: [{like: {col: value}, values: {...}}, ...]}   copy of one matching row, changed
      rederive_ledger: true    recompute gl and movement from the edited snapshot
                               (default false: the ledger keeps its base values)

    Months are written 'YYYY-MM' for period columns and dates 'YYYY-MM-DD'.
    A value of null sets NULL.
    Two small conveniences: a `where` value may be a list (matches any of its
    values, e.g. period: ["2024-06", "2024-07"]), and a `set` value of
    {plus: x} adds x to the current numeric value (e.g. amount: {plus: 0.01}).
    """
    b = {name: frame.copy() for name, frame in base_batch().items()}
    case = copy.deepcopy(case)
    for table, edits in (case.get("set") or {}).items():
        frame = b[table]
        for edit in edits:
            mask = _match(frame, edit["where"])
            if not mask.any():
                raise ValueError(f"set {table}: no row matches {edit['where']}")
            for column, value in edit["values"].items():
                if isinstance(value, dict):              # {plus: x}: add x to the current value
                    frame.loc[mask, column] = frame.loc[mask, column] + value["plus"]
                    continue
                if value is None and frame[column].dtype == bool:
                    frame[column] = frame[column].astype(object)
                frame.loc[mask, column] = _coerce(frame, column, value)
    for table, wheres in (case.get("delete") or {}).items():
        frame = b[table]
        for where in wheres:
            mask = _match(frame, where)
            if not mask.any():
                raise ValueError(f"delete {table}: no row matches {where}")
            frame = frame[~mask]
        b[table] = frame.reset_index(drop=True)
    for table, additions in (case.get("add") or {}).items():
        frame = b[table]
        for addition in additions:
            mask = _match(frame, addition["like"])
            if not mask.any():
                raise ValueError(f"add {table}: no row matches {addition['like']}")
            row = frame[mask].iloc[[0]].copy()
            for column, value in addition["values"].items():
                row[column] = _coerce(frame, column, value)
            frame = pd.concat([frame, row], ignore_index=True)
        b[table] = frame
    if case.get("rederive_ledger"):
        b["gl"], b["movement"] = derive_ledger(b["snapshot"])
    return b
