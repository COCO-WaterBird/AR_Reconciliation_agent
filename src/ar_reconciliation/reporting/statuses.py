"""
Receipt-level statuses, kept as three independent dimensions.

The engine's own counts overlap: a receipt can be matched *and* pending
review (for example a bank-fee match that a reviewer must confirm).  The
report therefore classifies every receipt three times, independently:

* **Match Status** - what happened to the cash.  Mutually exclusive; every
  receipt has exactly one, so the counts add up to all receipts:

    - ``Fully Matched``         cash applied to AR, nothing left unapplied;
    - ``Partially Matched``     cash applied to AR, a remainder held on account;
    - ``Unmatched``             no cash applied (held for review);
    - ``Refund / Reversal``     a negative receipt, never applied to AR;
    - ``Previously Reconciled`` reconciled in the source before this run.

* **Review Status** - whether a person still has to act:
  ``Pending Review``, ``Approved``, ``Approved - Not Yet Applied``,
  ``Rejected``, ``More Evidence Requested`` or ``Not Required``.  Only
  decisions recorded in the AI Exception Review sheet count; nothing is
  inferred.  ``Approved`` means the current Processed Bank Receipts sheet
  carries the AI-approved application - a stored "Applied To AR" flag alone
  never counts.  An approval that no longer matches its proposal or the
  current batch (core/approvals.py) is ``Pending Review`` again.

* **Posting Status** - not recorded in the result workbook.  Posting is
  tracked per allocation in the business ledger (Posting page), so every
  receipt here reads ``Tracked in Business Ledger (Posting page)``.

Amounts are integer cents throughout.
"""

from __future__ import annotations

import pandas as pd

from ar_reconciliation.core.approvals import REVIEW_BATCH_COL, applied_in_result, approval_check, is_applied
from ar_reconciliation.core.primitives import money_to_cents, normalize_key, normalize_text

__all__ = [
    "MATCH_STATUSES",
    "REVIEW_STATUSES",
    "POSTING_STATUS",
    "cents",
    "text",
    "receipt_statuses",
    "RECEIPT_VIEWS",
    "receipt_view_masks",
]

MATCH_STATUSES = (
    "Fully Matched",
    "Partially Matched",
    "Unmatched",
    "Refund / Reversal",
    "Previously Reconciled",
)
REVIEW_STATUSES = (
    "Pending Review",
    "Approved",
    "Approved - Not Yet Applied",
    "Rejected",
    "More Evidence Requested",
    "Submitted - Pending Authorization",
    "Deduction Rejected - Dispute / Collection",
    "Deferred - Kept Unapplied",
    "Not Required",
)
#: The workbook is a reconciliation snapshot: it records no posting.  Posting to
#: the (mock) ERP is tracked per allocation in the business ledger and shown on
#: the Posting page, so the report points there instead of guessing a state.
POSTING_STATUS = "Tracked in Business Ledger (Posting page)"

# The receipt views shown on the Reconciliation page and counted on the
# Overview.  One definition for both pages: every match-status view is an
# exact Match Status value (mutually exclusive, so the views add up to all
# receipts), and "Pending Review" is exactly the Review Status the Overview
# KPI counts.
RECEIPT_VIEWS = (*MATCH_STATUSES, "Pending Review")

_SOURCE_RECONCILED = {"reconciled", "matched", "closed"}
_REVIEW_BANK_STATUSES = {"pending review", "exception"}


def cents(value: object) -> int:
    """Money to integer cents; blank or unreadable is 0 (the controls report unreadable amounts)."""
    try:
        return money_to_cents(value)
    except Exception:
        return 0


def text(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return normalize_text(value)


def _decision(value: object) -> str:
    raw = "_".join(text(value).upper().replace("-", " ").split())
    return "MORE_EVIDENCE" if raw in {"REQUEST_MORE_EVIDENCE", "MORE_EVIDENCE"} else raw


def _gross(row: pd.Series) -> int:
    """Gross receipt; a fee recognised from a Payment Settlement is part of it."""
    return cents(row.get("Gross Receipt Amount")) + cents(row.get("Recognized Settlement Fee"))


def _match_status(row: pd.Series) -> str:
    gross = _gross(row)
    applied = cents(row.get("AR Applied Amount Total"))
    unapplied = cents(row.get("Unapplied Amount"))
    reserved = cents(row.get("Ledger Reserved Amount"))
    if text(row.get("Status")).lower() in _SOURCE_RECONCILED and applied <= 0:
        return "Previously Reconciled"
    if reserved > 0 and applied <= 0 and reserved >= gross:
        # Fully allocated in earlier runs (business ledger).
        return "Previously Reconciled"
    if gross < 0:
        return "Refund / Reversal"
    if applied > 0 and unapplied > 0:
        return "Partially Matched"
    if applied > 0:
        return "Fully Matched"
    return "Unmatched"


def _deduction_state(deductions: pd.DataFrame | None) -> dict[str, str]:
    """Receipt key -> the review state its deductions require (open work only)."""
    states: dict[str, str] = {}
    if deductions is None or deductions.empty or "Bank Transaction ID" not in deductions.columns:
        return states
    for _, row in deductions.iterrows():
        key = normalize_key(row.get("Bank Transaction ID"))
        decision = text(row.get("Decision")).upper()
        applied = text(row.get("Applied"))
        if applied == "Yes":
            continue
        if decision == "REJECT" or applied == "Rejected":
            state = "Deduction Rejected - Dispute / Collection"
        elif decision == "APPROVE":
            state = "Approved - Not Yet Applied"
        elif decision == "SUBMIT":
            state = "Submitted - Pending Authorization"
        else:
            state = "Pending Review"
        # An undecided deduction outranks a later stage of another one.
        rank = {"Pending Review": 0, "Submitted - Pending Authorization": 1, "Approved - Not Yet Applied": 2,
                "Deduction Rejected - Dispute / Collection": 3}
        if key not in states or rank[state] < rank[states[key]]:
            states[key] = state
    return states


def receipt_statuses(bank: pd.DataFrame, review: pd.DataFrame | None = None,
                     batch: str | None = None, deductions: pd.DataFrame | None = None) -> pd.DataFrame:
    """
    One row per bank receipt with its amounts (cents) and three statuses.

    The frame is the basis of every receipt metric, so a metric can never
    count a receipt twice.  ``batch`` is the current Batch ID (Summary sheet).
    """
    applied_now = applied_in_result(bank)
    deduction_state = _deduction_state(deductions)
    reviews: dict[str, pd.Series] = {}
    if review is not None and not review.empty and "Bank Transaction ID" in review.columns:
        reviews = {normalize_key(r["Bank Transaction ID"]): r for _, r in review.iterrows()}

    rows = []
    for _, row in bank.iterrows():
        key = normalize_key(row.get("Bank Transaction ID"))
        match = _match_status(row)
        review_row = reviews.get(key)
        decision = _decision(review_row.get("Approval")) if review_row is not None else ""
        bank_status = text(row.get("Suggested Bank Status")).lower()
        if decision == "APPROVE":
            still_valid, _ = approval_check(
                review_row, batch if batch is not None else text(review_row.get(REVIEW_BATCH_COL))
            )
            if is_applied(review_row, applied_now):
                review_status = "Approved"
            elif still_valid:
                review_status = "Approved - Not Yet Applied"
            else:
                review_status = "Pending Review"
        elif decision == "REJECT":
            review_status = "Rejected"
        elif decision == "MORE_EVIDENCE":
            review_status = "More Evidence Requested"
        elif decision == "SUBMIT":
            review_status = "Submitted - Pending Authorization"
        elif decision == "DEFER":
            review_status = "Deferred - Kept Unapplied"
        elif key in deduction_state:
            # The cash may be fully applied while a deduction is still open: the
            # invoice balance is not resolved, so the receipt is not "Not Required".
            review_status = deduction_state[key]
        elif match == "Previously Reconciled":
            review_status = "Not Required"
        elif bank_status in _REVIEW_BANK_STATUSES or match in {"Unmatched", "Refund / Reversal"}:
            review_status = "Pending Review"
        else:
            review_status = "Not Required"

        ai_applied = cents(row.get("AI-Resolved Applied Amount")) > 0 or text(row.get("Match Method")).startswith("AI Approved")
        if match in {"Fully Matched", "Partially Matched"}:
            settled_by = "AI resolution approved by reviewer" if ai_applied else "Deterministic rules"
        elif match == "Previously Reconciled":
            settled_by = "Source system"
        else:
            settled_by = ""

        gross = _gross(row)
        reserved = cents(row.get("Ledger Reserved Amount"))
        rows.append({
            "key": key,
            "Bank Transaction ID": text(row.get("Bank Transaction ID")),
            "Value Date": row.get("Value Date"),
            "Customer Name": text(row.get("Customer Name")),
            "ERP Customer ID": text(row.get("ERP Customer ID")),
            "Currency": text(row.get("Currency")).upper(),
            "gross": gross,
            "fees": cents(row.get("Bank Fees")) + cents(row.get("Recognized Settlement Fee")),
            "applied": cents(row.get("AR Applied Amount Total")),
            "unapplied": cents(row.get("Unapplied Amount")),
            "adjustment": cents(row.get("Fee / Rounding Adjustment")),
            "held": cents(row.get("Held For Review Amount")),
            # Reconciled in the source, or reserved by earlier runs in the ledger.
            "skipped": gross if match == "Previously Reconciled" else reserved,
            "Match Status": match,
            "Review Status": review_status,
            "Posting Status": POSTING_STATUS,
            "Settled By": settled_by,
            "Auto Matched": match in {"Fully Matched", "Partially Matched"} and not ai_applied,
            "Match Method": text(row.get("Match Method")),
            "Engine Status": text(row.get("Suggested Bank Status")),
            "Memo": text(row.get("Memo / Remittance Detail")),
            "Memo Scenario": text(row.get("Memo Scenario")),
            "Memo Invoices": text(row.get("Extracted Invoice Numbers")),
            "Processing Notes": text(row.get("Processing Notes")),
            "Resolution ID": text(row.get("Resolution ID")),
            "Evidence Source": text(row.get("Evidence Source")) or ("Engine (bank + AR)" if match in {
                "Fully Matched", "Partially Matched"} else ""),
        })
    columns = [
        "key", "Bank Transaction ID", "Value Date", "Customer Name", "ERP Customer ID", "Currency",
        "gross", "fees", "applied", "unapplied", "adjustment", "held", "skipped",
        "Match Status", "Review Status", "Posting Status", "Settled By", "Auto Matched",
        "Match Method", "Engine Status", "Memo", "Memo Scenario", "Memo Invoices",
        "Processing Notes", "Resolution ID", "Evidence Source",
    ]
    return pd.DataFrame(rows, columns=columns)


def receipt_view_masks(frame: pd.DataFrame) -> dict[str, pd.Series]:
    """Boolean row mask per :data:`RECEIPT_VIEWS` entry for a frame with Match/Review Status columns."""
    masks = {status: frame["Match Status"] == status for status in MATCH_STATUSES}
    masks["Pending Review"] = frame["Review Status"] == "Pending Review"
    return masks
