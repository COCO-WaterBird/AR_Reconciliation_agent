"""
Independent financial authorization (maker-checker) and the approval event history.

Three separate questions, three separate controls:

1. **Contract eligibility** - may this adjustment exist at all?  (contract
   terms, financial policy FP-01..FP-10, deduction authorization)
2. **Financial authorization** - has the company authorised it?  A non-cash
   adjustment (discount, customer deduction) needs an *AR Analyst* to submit
   it and a different *Finance Approver* to approve it, with a reason.
3. **Application** - the engine applies only what passed 1 and 2.  The cash
   part of a resolution may be applied on its own; an unauthorised non-cash
   part is never applied and the balance stays open.

Roles are a **simulated demo control**: the reviewer name and role are
self-declared in Settings.  This is not authentication, IAM or SOX
compliance - it shows where the checks sit, and they are enforced in the
service layer, not only in the UI.

Every decision is an **append-only event** in the existing Approval Records
sheet (``Event Type`` = Decision), written the moment it is recorded; the
review sheet only holds the *current* decision.  Applications are events too
(``Event Type`` = Application) with a stable ``Application ID``, which is
what makes an application idempotent across re-runs.  The history is in the
result workbook: nothing in the application edits or deletes it, but the
workbook itself is a file, not a tamper-proof store.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.core.primitives import money_to_cents, normalize_key, normalize_text

__all__ = [
    "ANALYST", "APPROVER", "ROLES", "APPROVAL_EVENT_COLUMNS", "AuthorizationError",
    "requires_authorization", "deduction_fingerprint", "application_id", "decision_event",
    "read_events", "check_approval", "is_authorized", "effective_applications", "read_result_version",
]

ANALYST = "AR Analyst"
APPROVER = "Finance Approver"
ROLES = (ANALYST, APPROVER)

#: Columns added to the Approval Records sheet (the original ones are kept first).
APPROVAL_EVENT_COLUMNS = [
    "Approval Event ID", "Event Type", "Batch ID", "Result Version", "Reviewer Role", "Proposal Fingerprint",
    "Deduction ID", "Proposed Cash Amount", "Proposed Non-cash Amount", "Evidence References", "Application ID",
]


class AuthorizationError(ValueError):
    """A decision the financial authorization rules do not allow."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _text(value: Any) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    return normalize_text(value)


def _cents(value: Any) -> int:
    try:
        return money_to_cents(value)
    except Exception:
        return 0


def _sha(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16].upper()


def requires_authorization(review_row: pd.Series) -> bool:
    """A resolution needs independent authorization when it carries a non-cash adjustment."""
    return bool(_text(review_row.get("Proposed Adjustments", "")))


def deduction_fingerprint(row: pd.Series) -> str:
    return "DFP-" + _sha(_text(row.get("Deduction ID")), _cents(row.get("Deduction Amount")),
                         _text(row.get("Deduction Code")).upper(), _text(row.get("Invoice Number")).upper())


def application_id(batch: str, key: str, proposal: str) -> str:
    """The stable business identity of one application (batch + case + exact proposal)."""
    return "APP-" + _sha(batch, normalize_key(key), proposal)


def read_result_version(result_path: Path) -> int:
    try:
        summary = pd.read_excel(result_path, sheet_name="Summary")
        rows = summary.loc[summary["Metric"].astype(str) == "Result Version", "Value"]
        return int(rows.iloc[0]) if not rows.empty else 1
    except Exception:
        return 1


def read_events(result_path: Path) -> pd.DataFrame:
    try:
        frame = pd.read_excel(result_path, sheet_name="Approval Records")
    except Exception:
        return pd.DataFrame()
    for column in ("Event Type", "Proposal Fingerprint", "Reviewer Role", "Deduction ID", "Application ID", "Batch ID"):
        if column not in frame.columns:
            frame[column] = ""
        frame[column] = frame[column].astype(object).where(frame[column].notna(), "").astype(str)
    return frame


def decision_event(*, batch: str, version: int, txn: str, decision: str, reviewer: str, role: str, reason: str,
                   fingerprint: str, resolution_id: str = "", deduction_id: str = "", cash_cents: int = 0,
                   noncash_cents: int = 0, evidence: str = "", allocations: str = "", adjustments: str = "",
                   timestamp: str | None = None) -> dict[str, Any]:
    stamp = timestamp or _now()
    return {
        "Approval Event ID": "AEV-" + _sha(txn, deduction_id, decision, reviewer, stamp, fingerprint),
        "Event Type": "Decision", "Batch ID": batch, "Result Version": version,
        "Bank Transaction ID": txn, "Resolution ID": resolution_id, "Deduction ID": deduction_id,
        "Proposal Fingerprint": fingerprint, "Decision": decision, "Reviewer": reviewer, "Reviewer Role": role,
        "Decision Timestamp": stamp, "Reviewer Notes": reason,
        "Proposed Cash Amount": cash_cents / 100, "Proposed Non-cash Amount": noncash_cents / 100,
        "Evidence References": evidence, "Approved Allocations": allocations, "Approved Adjustments": adjustments,
        "Outcome": "Decision recorded", "Detail": "", "Processed At": stamp, "Application ID": "",
    }


def _decisions_for(events: pd.DataFrame, key_column: str, key: str, fingerprint: str) -> pd.DataFrame:
    if events.empty or key_column not in events.columns:
        return pd.DataFrame()
    mask = (events["Event Type"] == "Decision") & (events[key_column].astype(str).apply(normalize_key) == normalize_key(key))
    mask &= events["Proposal Fingerprint"] == fingerprint
    return events[mask]


def check_approval(events: pd.DataFrame, *, key_column: str, key: str, fingerprint: str, approver: str, role: str,
                   reason: str) -> None:
    """Maker-checker for an APPROVE of a non-cash adjustment; raises AuthorizationError."""
    if role != APPROVER:
        raise AuthorizationError("Only a Finance Approver can authorize a non-cash adjustment; an AR Analyst submits it.")
    if not normalize_text(reason):
        raise AuthorizationError("An authorization reason is required.")
    decisions = _decisions_for(events, key_column, key, fingerprint)
    submitters = {normalize_key(r) for r in decisions.loc[decisions["Decision"] == "SUBMIT", "Reviewer"]} \
        if not decisions.empty else set()
    if not submitters:
        raise AuthorizationError("The adjustment must first be submitted by an AR Analyst (decision SUBMIT) for this "
                                 "exact proposal.")
    if normalize_key(approver) in submitters:
        raise AuthorizationError("You submitted this adjustment. An independent Finance Approver must authorize it "
                                 "(maker-checker).")


def is_authorized(events: pd.DataFrame, *, key_column: str, key: str, fingerprint: str) -> bool:
    """At application time: the latest decision on this exact proposal is an independent approver's APPROVE."""
    decisions = _decisions_for(events, key_column, key, fingerprint)
    if decisions.empty:
        return False
    decisions = decisions.sort_values("Decision Timestamp", kind="stable")
    latest = decisions.iloc[-1]
    if latest["Decision"] != "APPROVE" or latest["Reviewer Role"] != APPROVER:
        return False
    submitters = {normalize_key(r) for r in decisions.loc[decisions["Decision"] == "SUBMIT", "Reviewer"]}
    return bool(submitters) and normalize_key(latest["Reviewer"]) not in submitters


def effective_applications(events: pd.DataFrame, batch: str) -> dict[str, pd.Series]:
    """Application ID -> its application event, for applications already in force in this batch."""
    if events.empty:
        return {}
    applied = events[(events["Event Type"] == "Application") & (events["Outcome"].astype(str) == "Applied")
                     & (events["Batch ID"] == batch) & (events["Application ID"] != "")]
    return {r["Application ID"]: r for _, r in applied.iterrows()}
