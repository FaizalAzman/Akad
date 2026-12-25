"""The worked examples of the held-out rules: python heldout/examples.py writes spec/examples.yaml.

Each case edits the example book of heldout/data.py and states, by hand, whether its rule is violated.
data.py then compares every verdict with the oracle, which was written separately.
"""
from __future__ import annotations

from pathlib import Path

import yaml

K11 = {"agent_id": "BANK-DE", "contract_id": "K1", "instrument_id": "1"}
K12 = {"agent_id": "BANK-DE", "contract_id": "K1", "instrument_id": "2"}
K21 = {"agent_id": "BANK-SE", "contract_id": "K2", "instrument_id": "1"}
K31 = {"agent_id": "BANK-DE", "contract_id": "K3", "instrument_id": "1"}
K41 = {"agent_id": "BANK-DE", "contract_id": "K4", "instrument_id": "1"}
P1, P2 = {"protection_id": "P1"}, {"protection_id": "P2"}
FIRM1, FIRM2 = {"counterparty_id": "FIRM-1"}, {"counterparty_id": "FIRM-2"}
CASES: list[dict] = []


def at(who: dict, *months: str) -> dict:
    return {**who, "period": [f"2024-{m}" for m in months]} if months else dict(who)


def put(table: str, where: dict, **values) -> dict:
    return {"set": {table: [{"where": where, "values": values}]}}


def both(*edits: dict) -> dict:
    out: dict = {}
    for edit in edits:
        for kind, tables in edit.items():
            for table, items in tables.items():
                out.setdefault(kind, {}).setdefault(table, []).extend(items)
    return out


def drop(table: str, *wheres: dict) -> dict:
    return {"delete": {table: list(wheres)}}


def add(table: str, like: dict, **values) -> dict:
    return {"add": {table: [{"like": like, "values": values}]}}


def case(rule: str, violated: bool, note: str, edits: dict | None = None) -> None:
    number = sum(c["rule"] == f"RI-{rule}" for c in CASES) + 1
    CASES.append({"id": f"EX-RI{rule}-{number}", "rule": f"RI-{rule}", "note": note, **(edits or {}), "violated": violated})


# ── one row ────────────────────────────────────────────────────────────────
case("51", True, "settled the day before inception", put("instrument", at(K11, "06"), settlement_date="2022-04-14"))
case("51", False, "settled on the day of inception", put("instrument", at(K11, "06"), settlement_date="2022-04-15"))
case("51", False, "not settled yet: settlement_date is NULL", put("instrument", at(K11, "06"), settlement_date=None))
case("51", True, "inception_date is NULL while a settlement date is given", put("instrument", at(K11, "06"), inception_date=None))
case("52", True, "the interest-only period ends one day before settlement", put("instrument", at(K11, "05"), interest_only_end="2022-04-19"))
case("52", False, "the interest-only period ends on the settlement date", put("instrument", at(K11, "05"), interest_only_end="2022-04-20"))
case("52", False, "no settlement date: not checked", put("instrument", at(K11, "05"), interest_only_end="2022-01-01", settlement_date=None))
case("53", True, "proceedings start on the first day of the next month", put("counterparty", at(FIRM2, "06"), legal_date="2024-07-01"))
case("53", False, "proceedings start on the last day of the month", put("counterparty", at(FIRM2, "06"), legal_date="2024-06-30"))
case("53", True, "the last day of September is the 30th, so 1 October is in the future", put("counterparty", at(FIRM2, "09"), legal_date="2024-10-01"))
case("54", True, "in default without a date", put("counterparty_default", at(FIRM2, "07"), default_status_date=None))
case("54", False, "not in default without a date", put("counterparty_default", at(FIRM1, "07"), default_status_date=None))
case("54", False, "status non-applicable without a date", put("counterparty_default", at(FIRM1, "07"), default_status="Non-applicable"))
case("54", False, "status NULL without a date: the guard is NULL, not checked", put("counterparty_default", at(FIRM1, "07"), default_status=None))
case("55", True, "fully off balance and traditionally securitised", put("financial", at(K31, "06"), outstanding_amount=0.0, off_balance_amount=0.01))
case("55", False, "off-balance amount is exactly 0", put("financial", at(K31, "06"), outstanding_amount=0.0, off_balance_amount=0.0))
case("55", False, "part of the amount is outstanding", put("financial", at(K31, "06"), outstanding_amount=0.01, off_balance_amount=500.0))
case("55", True, "securitisation_type is NULL: the assertion is NULL", put("financial", at(K11, "06"), outstanding_amount=0.0, securitisation_type=None))
case("56", True, "performing status non-applicable on a recognised instrument", put("accounting", at(K11, "06"), performing_status="Non-applicable"))
case("56", False, "performing status non-applicable on a derecognised instrument", put("accounting", at(K11, "06"), performing_status="Non-applicable", recognition="Entirely derecognised"))
case("56", True, "recognition is NULL: the assertion is NULL", put("accounting", at(K31, "06"), recognition=None))
# ── a group of rows ────────────────────────────────────────────────────────
case("57", True, "the debtor is also a creditor of the same instrument in the same month",
     add("counterparty_instrument", {**at(K11, "06"), "role": "Debtor"}, role="Creditor"))
case("57", False, "the debtor of one instrument is the creditor of another",
     put("counterparty_instrument", {**at(K12, "06"), "role": "Creditor"}, counterparty_id="FIRM-1"))
case("57", False, "creditor in June, debtor in July: different months",
     both(put("counterparty_instrument", {**at(K11, "06"), "role": "Creditor"}, counterparty_id="FIRM-9"),
          put("counterparty_instrument", {**at(K11, "07"), "role": "Debtor"}, counterparty_id="FIRM-9")))
case("57", False, "a counterparty that is only a servicer",
     add("counterparty_instrument", {**at(K11, "06"), "role": "Servicer"}, counterparty_id="FIRM-9"))
# ── two or more tables ─────────────────────────────────────────────────────
case("58", True, "the rate resets one day after maturity", put("financial", at(K11, "06"), next_rate_reset_date="2030-04-16"))
case("58", False, "the rate resets on the day of maturity", put("financial", at(K11, "06"), next_rate_reset_date="2030-04-15"))
case("58", False, "already matured on the reference date: not checked", put("instrument", at(K11, "06"), legal_maturity_date="2024-06-30"))
case("58", True, "matures one day after the reference date", put("instrument", at(K11, "06"), legal_maturity_date="2024-07-01"))
case("58", False, "no maturity date", put("instrument", at(K11, "06"), legal_maturity_date=None))
case("59", True, "in default but performing in the quarter's accounts", put("accounting", at(K12, "06"), performing_status="Performing"))
case("59", False, "in default in August, which has no accounting row", put("financial", at(K11, "08"), default_status="Both"))
case("59", True, "performing_status is NULL while in default", put("accounting", at(K12, "09"), performing_status=None))
case("59", False, "default status non-applicable, performing", put("financial", at(K11, "06"), default_status="Non-applicable"))
case("59", True, "in default at instrument 1 of bank BANK-DE only: the row of the same instrument counts",
     put("financial", at(K41, "06"), default_status="More than 90 days past due"))
case("60", True, "securitised with an FVC creditor and no originator", drop("counterparty_instrument", {**at(K31, "06"), "role": "Originator"}))
case("60", False, "no originator, but the creditor is a bank",
     both(drop("counterparty_instrument", {**at(K31, "06"), "role": "Originator"}),
          put("counterparty_instrument", {**at(K31, "06"), "role": "Creditor"}, counterparty_id="BANK-DE")))
case("60", False, "no originator, but the securitisation is synthetic",
     both(drop("counterparty_instrument", {**at(K31, "06"), "role": "Originator"}),
          put("financial", at(K31, "06"), securitisation_type="Synthetic")))
case("60", True, "originators exist in the other months only",
     both(drop("counterparty_instrument", {**at(K31, "09"), "role": "Originator"})))
case("60", True, "two creditors, one of them an FVC",
     both(drop("counterparty_instrument", {**at(K31, "06"), "role": "Originator"}),
          add("counterparty_instrument", {**at(K31, "06"), "role": "Creditor"}, counterparty_id="BANK-SE")))
case("61", True, "recognised, off-balance amount given, provisions missing", put("accounting", at(K11, "06"), off_balance_provisions=None))
case("61", True, "recognised, provisions given, off-balance amount missing",
     put("accounting", at(K21, "06"), off_balance_provisions=0.0))
case("61", False, "entirely derecognised: not checked", put("accounting", at(K31, "06"), off_balance_provisions=3.0))
case("61", False, "both are zero, which is a value", put("accounting", at(K12, "06"), off_balance_provisions=0.0))
case("61", True, "continuing involvement counts as recognised",
     put("accounting", at(K41, "09"), recognition="Continuing involvement", off_balance_provisions=None))
case("62", True, "provisions one cent above the off-balance amount", put("accounting", at(K11, "06"), off_balance_provisions=500.01))
case("62", False, "provisions equal to the off-balance amount", put("accounting", at(K11, "06"), off_balance_provisions=500.0))
case("62", True, "provisions given, off-balance amount NULL", put("financial", at(K11, "06"), off_balance_amount=None))
case("62", False, "no provisions", put("accounting", at(K41, "06"), off_balance_provisions=None))
case("63", True, "a bank in the euro area leaves out accrued interest", put("financial", at(K11, "06"), accrued_interest=None))
case("63", False, "no interest rate, no accrued interest", put("financial", at(K11, "06"), accrued_interest=None, interest_rate=None))
case("63", False, "a bank outside the euro area leaves out accrued interest", put("financial", at(K21, "06"), interest_rate=0.02))
case("63", True, "the bank's country is in the euro area in this month only",
     put("counterparty", at({"counterparty_id": "BANK-SE"}, "08"), country="FR"))
case("64", True, "an accounting row without a financial row", drop("financial", at(K11, "06")))
case("64", False, "a financial row without an accounting row", drop("accounting", at(K11, "06")))
case("64", True, "a financial row exists for the instrument number, but at another bank",
     put("accounting", at(K11, "06"), agent_id="BANK-SE"))
case("65", True, "the ultimate parent is not in the table", put("counterparty", at(FIRM2, "06"), ultimate_parent_id="HOLD-9"))
case("65", True, "the ultimate parent is missing in one month", drop("counterparty", at({"counterparty_id": "HOLD-1"}, "05")))
case("65", False, "a counterparty is its own ultimate parent", put("counterparty", at(FIRM2, "06"), ultimate_parent_id="FIRM-2"))
case("66", True, "the provider is not in the counterparty table", put("protection", at(P1, "06"), provider_id="NOBODY"))
case("66", True, "the provider is missing in one month", drop("counterparty", at({"counterparty_id": "GUAR-1"}, "09")))
case("66", False, "no provider", put("protection", at(P2, "06"), provider_id=None))
# ── two months ─────────────────────────────────────────────────────────────
case("67", True, "the status changes, the date stays", put("financial", at(K12, "05", "06", "07", "08", "09"), default_status_date="2022-04-15"))
case("67", False, "the status changes, the date moves by one day", put("financial", at(K12, "05", "06", "07", "08", "09"), default_status_date="2022-04-16"))
case("67", True, "the status changes, the new date is NULL", put("financial", at(K12, "05", "06", "07", "08", "09"), default_status_date=None))
case("67", False, "the date changes, the status does not", put("financial", at(K11, "07", "08", "09"), default_status_date="2022-01-01"))
case("67", False, "the month before is missing: not checked",
     both(put("financial", at(K12, "05", "06", "07", "08", "09"), default_status_date="2022-04-15"),
          drop("financial", at(K12, "04"))))
case("68", True, "the date moves, the status stays", put("counterparty", at(FIRM2, "09"), legal_date="2024-06-13"))
case("68", True, "the status changes, the date stays", put("counterparty", at(FIRM2, "09"), legal_status="Bankruptcy or insolvency"))
case("68", False, "both change", put("counterparty", at(FIRM2, "09"), legal_status="Bankruptcy or insolvency", legal_date="2024-09-02"))
case("68", True, "a date appears without a new status", put("counterparty", at(FIRM1, "08", "09"), legal_date="2024-08-05"))
case("68", True, "the status changes back, the date is kept", put("counterparty", at(FIRM2, "09"), legal_status="No legal actions"))
case("69", True, "the value date moves back by one day", put("protection", at(P2, "09"), value_date="2024-06-19"))
case("69", False, "the value date stays", put("protection", at(P2, "09"), value_date="2024-06-20"))
case("69", True, "the value date becomes NULL", put("protection", at(P2, "09"), value_date=None))
case("70", True, "the mark changes in May, the renegotiation is dated 30 April (the reference date of April)",
     put("accounting", at(K41, "06"), forbearance_date="2024-04-30"))
case("70", False, "the mark changes in May, the renegotiation is dated 1 May", put("accounting", at(K41, "06"), forbearance_date="2024-05-01"))
case("70", True, "the forbearance date is NULL", put("accounting", at(K41, "06"), forbearance_date=None))
case("70", False, "no accounting row for the quarter: not checked", drop("accounting", at(K41, "06")))
case("70", True, "the mark changes in July; only the September row counts, not the June row",
     put("instrument", at(K11, "07", "08", "09"), project_finance_loan="Project finance loan"))
case("71", True, "the repayment rights change without a renegotiation",
     put("instrument", at(K11, "08", "09"), repayment_rights="On demand or short notice"))
case("71", False, "the repayment rights change in the month after the renegotiation date's month end",
     both(put("instrument", at(K11, "08", "09"), repayment_rights="On demand or short notice"),
          put("accounting", at(K11, "09"), forbearance_date="2024-08-01")))
case("71", True, "the renegotiation is dated on the reference date of the month before",
     both(put("instrument", at(K11, "08", "09"), repayment_rights="On demand or short notice"),
          put("accounting", at(K11, "09"), forbearance_date="2024-07-31")))
case("71", False, "the change is in September, itself the last month of the quarter",
     both(put("instrument", at(K11, "09"), repayment_rights="On demand or short notice"),
          put("accounting", at(K11, "09"), forbearance_date="2024-09-01")))
case("72", True, "the original value date changes while the item secures the same instrument",
     put("protection", at(P1, "08", "09"), original_value_date="2022-04-16"))
case("72", False, "the item secures another instrument from that month on",
     both(put("protection", at(P1, "08", "09"), original_value_date="2024-08-01"),
          put("instrument_protection", at(P1, "08", "09"), instrument_id="1")))
case("72", True, "two instruments, one of them secured in both months",
     both(put("protection", at(P1, "08", "09"), original_value_date="2024-08-01"),
          add("instrument_protection", at(P1, "08"), instrument_id="1")))
case("72", True, "the original value date becomes NULL", put("protection", at(P1, "09"), original_value_date=None))
# ── a state ────────────────────────────────────────────────────────────────
case("73", True, "a guarantee becomes real estate", put("protection", at(P2, "09"), protection_type="Residential real estate"))
case("73", True, "real estate becomes securities", put("protection", at(P1, "09"), protection_type="Securities"))
case("73", False, "one kind of real estate becomes another", put("protection", at(P1, "09"), protection_type="Offices and commercial premises"))
case("73", True, "a guarantee becomes currency and deposits", put("protection", at(P2, "09"), protection_type="Currency and deposits"))


class Flow(yaml.SafeDumper):
    pass


def main() -> int:
    path = Path(__file__).resolve().parent / "spec" / "examples.yaml"
    head = ("# Worked examples of the held-out rules (written by heldout/examples.py). Each edits the example book\n"
            "# (heldout/data.py) and states whether its rule is violated.\n")
    path.write_text(head + yaml.safe_dump({"examples": CASES}, sort_keys=False, width=110, allow_unicode=True), encoding="utf-8")
    print(len(CASES), "examples;", sum(c["violated"] for c in CASES), "violated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
