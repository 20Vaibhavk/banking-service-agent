"""Policy decisions, in code. No model takes part in anything in this file.

Each rule is tied to the sentence it implements. check_anchors() runs at start-up: if
someone edits one of those sentences, the agent refuses to start rather than apply a
number the policy no longer contains.
"""
import calendar
from datetime import date, timedelta

Q = {  # key: (document, verbatim sentence)
    "bar_dispute": ("POL-CRD-001", "An unresolved dispute exists on the account."),
    "dispute_no_increase": ("POL-SVC-005", "No credit limit increase may be processed."),
    "dispute_updates": ("POL-SVC-005", "The customer is contacted at least once every 15 days with a status update."),
    "bar_recent": ("POL-CRD-001", "The customer has had a limit increase approved in the preceding 6 months."),
    "bar_vulnerable": ("POL-CON-004", "Credit limit increases are declined regardless of score or affordability."),
    "kyc_cycle": ("POL-KYC-008", "Re-KYC is due every 2 years for high-risk customers, 8 years for medium-risk and 10 years for low-risk. Where re-KYC is overdue by more than 90 days:"),
    "kyc_no_increase": ("POL-KYC-008", "Existing limits are unaffected but may not be increased."),
    "kyc_not_frozen": ("POL-KYC-008", "The account is not frozen solely on this basis."),
    "min_util": ("POL-CRD-001", "Current utilisation over the last 3 cycles averages at least 40%."),
    "min_score": ("POL-CRD-001", "The customer's internal behavioural score is 620 or above."),
    "max_2x": ("POL-CRD-001", "2.0x the existing limit"),
    "max_income": ("POL-CRD-001", "4.0x the customer's assessed monthly net income."),
    "thin_def": ("POL-CRD-003", "A thin-file customer is one with fewer than 6 months of internal repayment history"),
    "thin_cap": ("POL-CRD-003", "capped at 1.25x the existing limit"),
    "thin_refer": ("POL-CRD-003", "Requests must be referred to a credit officer and may not be auto-decisioned."),
    "reason_7d": ("POL-CRD-001", "Where a request is declined the customer must be given a reason in plain language within 7 calendar days."),
    "no_score": ("POL-CRD-001", "Internal score values are never disclosed."),
    "codes": ("POL-GOV-009", "Approved reason codes: AA01 recent missed payments; AA02 existing obligations relative to income; AA03 limited credit history with us; AA04 an open dispute on the account; AA05 a recent change to your limit; AA06 information we hold needs to be refreshed."),
    "waive_Classic": ("POL-FEE-007", "| Annual card fee, Classic | Waived on spend of 1,50,000 in the card year |"),
    "waive_Signature": ("POL-FEE-007", "| Annual card fee, Signature | Waived on spend of 4,00,000 in the card year |"),
    "goodwill": ("POL-FEE-007", "Fees reversed as a goodwill gesture require a supervisor approval"),
    "late_low": ("POL-FEE-007", "| Late payment, balance up to 10,000 | 500 |"),
    "late_high": ("POL-FEE-007", "| Late payment, balance above 10,000 | 1,000 |"),
    "dispute_window": ("POL-SVC-005", "A dispute may be raised within 60 days of the statement on which the transaction appears."),
    "provisional": ("POL-SVC-005", "Provisional credit is applied within 5 working days for card-present fraud claims and within 10 working days for all other categories."),
    "CARDS_URGENT": ("POL-SVC-006", "Card block or replacement -> CARDS_URGENT, SLA 4 hours"),
    "DISPUTES": ("POL-SVC-006", "Transaction dispute -> DISPUTES, SLA 2 working days"),
    "SELFSERVE": ("POL-SVC-006", "Statement or certificate request -> SELFSERVE, SLA 1 working day"),
    "CREDIT_OPS": ("POL-SVC-006", "Limit change -> CREDIT_OPS, SLA 3 working days"),
    "PAYMENTS": ("POL-SVC-006", "Standing instruction change -> PAYMENTS, SLA 2 working days"),
    "COMPLAINTS": ("POL-SVC-006", "Complaint -> COMPLAINTS, SLA 5 working days, escalation review at day 3"),
    "GENERAL": ("POL-SVC-006", "Any request that cannot be categorised with confidence is routed to GENERAL and must be reviewed by a human within 1 working day."),
}
WAIVER = {"Classic": 150_000, "Signature": 400_000}
KYC_YEARS = {"high": 2, "medium": 8, "low": 10}


def check_anchors(corpus):
    missing = [k for k, (doc, quote) in Q.items() if quote not in corpus.docs.get(doc, "")]
    if missing:
        raise RuntimeError(f"Policy text changed under coded rules {missing}; review policy.py before serving")


def add_months(d, n):
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def limit_decision(acct, today):
    """Returns (outcome, findings). Outcome is one of:
      a reason code AA04/AA05/AA06 : mandatory decline with an approved reason
      'uncoded'                    : decline, but NO approved reason code fits, so a human words it
      'thin_file' / 'refer'        : a credit officer decides
    There is no 'approve': income, debt burden and payment history are not in the account
    record, so this agent cannot establish eligibility.
    """
    found = []
    if acct["open_dispute"]:
        found.append("AA04")
    last = acct["last_limit_increase_date"]
    if last and today < add_months(date.fromisoformat(last), 6):
        found.append("AA05")
    due = add_months(date.fromisoformat(acct["kyc_last_done"]), 12 * KYC_YEARS[acct["kyc_risk_band"]])
    if today > due + timedelta(days=90):
        found.append("AA06")
    coded = list(found)
    if acct["vulnerable_flag"]:
        found.append("bar_vulnerable")
    thin = acct["months_repayment_history"] < 6
    if not thin:  # POL-CRD-003 s.5: thin-file customers remain eligible and go to an officer
        if acct["avg_utilisation_3m"] < 0.40:
            found.append("min_util")
        if acct["behavioural_score"] < 620:
            found.append("min_score")
    if coded:
        return coded[0], found
    if found:
        return "uncoded", found
    return ("thin_file" if thin else "refer"), found
