"""
Binding approvals to a batch and a proposal, and deriving "applied" from the result.

Three identifiers, all derived from data already in the workbook:

* **Batch ID** - a fingerprint of the source snapshot (the SHA-256 of the
  bank and AR input files, plus any structured inputs).  The engine writes it
  to the Summary sheet; the same input files always give the same Batch ID.
* **Proposal Fingerprint** - written by the analysis on every review row:
  batch + receipt + proposed invoices, amount, allocations and adjustments.
* **Approved Fingerprint** - the fingerprint of the row at the moment it was
  approved (stamped by ``record_decision``, or on the first apply of an
  approval typed into the sheet).  If the proposal cells or the batch change
  afterwards, the fingerprints no longer agree and the approval stops
  authorising anything: the row needs a new decision.

"Applied" is never read from a stored flag.  A receipt counts as applied
only when the current Processed Bank Receipts sheet shows the AI-approved
application (and, for an evidence-based resolution, its Resolution ID).  A
flag kept from an earlier run therefore cannot make the report claim cash
that the current result does not contain.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.core.primitives import money_to_cents, normalize_key, normalize_text
from ar_reconciliation.core.schema import (
    REVIEW_ADJUSTMENTS_COL,
    REVIEW_ALLOCATIONS_COL,
    REVIEW_APPLIED_COL,
    REVIEW_BANK_TXN_COL,
    REVIEW_PROPOSED_AMOUNT_COL,
    REVIEW_PROPOSED_INVOICES_COL,
)

__all__ = [
    "BATCH_ID_METRIC",
    "REVIEW_BATCH_COL",
    "REVIEW_FINGERPRINT_COL",
    "REVIEW_APPROVED_FP_COL",
    "batch_id",
    "read_batch_id",
    "batch_id_from_summary",
    "proposal_fingerprint",
    "row_fingerprint",
    "approval_check",
    "applied_in_result",
    "is_applied",
    "sync_applied_flags",
]

BATCH_ID_METRIC = "Batch ID"
REVIEW_BATCH_COL = "Batch ID"
REVIEW_FINGERPRINT_COL = "Proposal Fingerprint"
REVIEW_APPROVED_FP_COL = "Approved Fingerprint"


def _text(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return normalize_text(value)


def _cents(value: Any) -> int:
    try:
        return money_to_cents(value)
    except Exception:
        return 0


def batch_id(parts: list[str]) -> str:
    """A stable ID for one source snapshot (the input fingerprints, in order)."""
    canonical = "|".join(_text(p) for p in parts)
    return "BATCH-" + hashlib.sha256(canonical.encode()).hexdigest()[:12].upper()


def batch_id_from_summary(summary: pd.DataFrame | None) -> str:
    if summary is None or summary.empty or "Metric" not in summary.columns:
        return ""
    rows = summary.loc[summary["Metric"].astype(str) == BATCH_ID_METRIC, "Value"]
    return _text(rows.iloc[0]) if not rows.empty else ""


def read_batch_id(result_path: Path) -> str:
    """The Batch ID of the run that wrote the workbook ("" for a workbook written before batches)."""
    try:
        return batch_id_from_summary(pd.read_excel(result_path, sheet_name="Summary"))
    except Exception:
        return ""


def proposal_fingerprint(batch: str, txn_id: str, invoices: Any, amount: Any,
                         allocations: Any, adjustments: Any) -> str:
    """The identity of one proposal for one receipt in one batch."""
    canonical = "|".join([
        _text(batch).upper(),
        normalize_key(txn_id),
        ",".join(sorted(v.strip().upper() for v in _text(invoices).split(",") if v.strip())),
        str(_cents(amount)),
        " ".join(_text(allocations).upper().split()),
        " ".join(_text(adjustments).upper().split()),
    ])
    return "APR-" + hashlib.sha256(canonical.encode()).hexdigest()[:16].upper()


def row_fingerprint(row: pd.Series, batch: str) -> str:
    """The fingerprint of a review row's proposal cells as they stand now."""
    return proposal_fingerprint(
        batch,
        row.get(REVIEW_BANK_TXN_COL, ""),
        row.get(REVIEW_PROPOSED_INVOICES_COL, ""),
        row.get(REVIEW_PROPOSED_AMOUNT_COL, 0),
        row.get(REVIEW_ALLOCATIONS_COL, ""),
        row.get(REVIEW_ADJUSTMENTS_COL, ""),
    )


def approval_check(row: pd.Series, batch: str | None) -> tuple[bool, str]:
    """
    Whether an APPROVE decision still authorises this row.

    * With an Approved Fingerprint: it must equal the fingerprint of the row
      as it stands now in the current batch.
    * Without one (an approval typed into the sheet and not yet processed):
      the row must belong to the current batch.  Sheets written before
      batches existed carry no Batch ID and are accepted as they are.
    """
    if batch is None:
        batch = ""
    approved = _text(row.get(REVIEW_APPROVED_FP_COL, ""))
    row_batch = _text(row.get(REVIEW_BATCH_COL, ""))
    if approved:
        if approved == row_fingerprint(row, batch):
            return True, ""
        if row_batch and batch and row_batch != batch:
            return False, (f"The approval was given for batch {row_batch}; the data is now batch {batch}. "
                           "Review and approve the proposal again.")
        return False, ("The proposal (invoices, amount, allocations or adjustments) changed after it was "
                       "approved. Review and approve it again.")
    if row_batch and batch and row_batch != batch:
        return False, (f"The proposal was generated for batch {row_batch}; the data is now batch {batch}. "
                       "Re-run the analysis and approve again.")
    return True, ""


def applied_in_result(result: pd.DataFrame | None) -> dict[str, str]:
    """Receipt key -> Resolution ID(s) for every receipt the current result shows as AI-applied."""
    applied: dict[str, str] = {}
    if result is None or result.empty or "Bank Transaction ID" not in result.columns:
        return applied
    for _, row in result.iterrows():
        method = _text(row.get("Match Method", ""))
        resolution = _text(row.get("Resolution ID", ""))
        if (method == "AI Approved Resolution" and resolution) or (
                method == "AI Approved Match" and _cents(row.get("AR Applied Amount Total")) > 0):
            applied[normalize_key(row["Bank Transaction ID"])] = resolution
    return applied


def is_applied(review_row: pd.Series, applied: dict[str, str]) -> bool:
    """
    A review row is applied when the current result carries an AI-approved
    application for its receipt.  A receipt can be applied once only (the
    apply guard), so the receipt-level fact is the reliable one; the
    Resolution ID may legitimately differ when the reviewer edited the
    allocation before approving.
    """
    return normalize_key(review_row.get(REVIEW_BANK_TXN_COL, "")) in applied


def sync_applied_flags(review: pd.DataFrame, result: pd.DataFrame | None) -> pd.DataFrame:
    """Recompute "Applied To AR" from the current result; a stored "Yes" alone counts for nothing."""
    if review is None or review.empty or REVIEW_BANK_TXN_COL not in review.columns:
        return review
    review = review.copy()
    applied = applied_in_result(result)
    review[REVIEW_APPLIED_COL] = ["Yes" if is_applied(r, applied) else "No" for _, r in review.iterrows()]
    return review
