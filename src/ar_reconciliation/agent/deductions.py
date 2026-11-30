"""
Reviewer decisions on deductions proposed from structured remittance advice.

The engine applies the cash a remittance states and writes each deduction to
the Proposed Deductions sheet - it never applies one (decision G1).  A
reviewer then decides:

* APPROVE an **Authorized** deduction (allowed by the contract terms) - it is
  written to the invoice as a non-cash adjustment ("Approved Adjustment
  Amount"), once, and recorded in the approval records and the audit trail;
* APPROVE an **Unauthorized** deduction - refused: no contract term supports
  it, so it cannot become an adjustment (E1); the balance stays open for a
  dispute or collection;
* REJECT - nothing changes; the balance stays open.

The AR roll-forward (opening - cash - approved adjustments = remaining)
covers the result, so the controls still tie.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.core.primitives import cents_to_money, money_to_cents, normalize_key, normalize_text
from ar_reconciliation.core.schema import (
    OUT_APPROVED_ADJUSTMENT_COL,
    OUT_APPROVED_ADJUSTMENT_TYPE_COL,
)

__all__ = ["DEDUCTIONS_SHEET", "apply_deduction_decisions", "record_deduction_decision"]

DEDUCTIONS_SHEET = "Proposed Deductions"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _text(value: Any) -> str:
    return "" if value is None or (isinstance(value, float) and pd.isna(value)) else normalize_text(value)


def record_deduction_decision(result_path: Path, deduction_id: str, decision: str, reviewer: str,
                              notes: str = "", role: str = "AR Analyst") -> None:
    """
    Record one decision on a proposed deduction (append-only event + current decision).

    SUBMIT (AR Analyst) proposes it for authorization; APPROVE needs a Finance
    Approver other than the submitter, a reason, and a contract-authorized
    deduction; REJECT leaves the balance open for dispute or collection.  An
    applied deduction cannot be changed by a new decision (no silent reversal).
    """
    from ar_reconciliation.agent.authorization import (
        ROLES,
        AuthorizationError,
        check_approval,
        deduction_fingerprint,
        decision_event,
        read_events,
        read_result_version,
    )
    from ar_reconciliation.core.approvals import read_batch_id

    decision = decision.strip().upper()
    if decision not in {"SUBMIT", "APPROVE", "REJECT"}:
        raise ValueError("A deduction decision must be SUBMIT, APPROVE or REJECT.")
    if not normalize_text(reviewer):
        raise ValueError("A reviewer name is required to record a decision.")
    if role not in ROLES:
        raise ValueError(f"Role must be one of {', '.join(ROLES)}.")
    frame = pd.read_excel(result_path, sheet_name=DEDUCTIONS_SHEET).astype(object)
    mask = frame["Deduction ID"].astype(str) == deduction_id
    if mask.sum() != 1:
        raise ValueError(f"{deduction_id} is not exactly once in the {DEDUCTIONS_SHEET} sheet.")
    row = frame.loc[mask].iloc[0]
    if _text(row.get("Applied")) == "Yes":
        raise ValueError("This deduction is already applied. A new decision cannot reverse it; a correction needs a "
                         "controlled reversal, which this application does not perform.")
    if decision == "APPROVE" and _text(row.get("Authorization")) != "Authorized":
        raise ValueError("An unauthorized deduction cannot be approved as an adjustment; resolve it as a dispute.")
    path = Path(result_path)
    events = read_events(path)
    fingerprint = deduction_fingerprint(row)
    if decision == "APPROVE":
        try:
            check_approval(events, key_column="Deduction ID", key=deduction_id, fingerprint=fingerprint,
                           approver=reviewer, role=role, reason=notes)
        except AuthorizationError as exc:
            raise ValueError(str(exc)) from exc
    stamp = _now()
    frame.loc[mask, "Decision"] = decision
    frame.loc[mask, "Reviewer"] = normalize_text(reviewer)
    frame.loc[mask, "Decision Timestamp"] = stamp
    frame.loc[mask, "Reviewer Notes"] = normalize_text(notes)
    event = decision_event(
        batch=read_batch_id(path), version=read_result_version(path), txn=_text(row["Bank Transaction ID"]),
        decision=decision, reviewer=normalize_text(reviewer), role=role, reason=normalize_text(notes),
        fingerprint=fingerprint, deduction_id=deduction_id, noncash_cents=money_to_cents(row["Deduction Amount"]),
        evidence=_text(row.get("Source")),
        adjustments=f"{_text(row['Invoice Number'])}: {_text(row['Deduction Code'])} "
                    f"{money_to_cents(row['Deduction Amount']) / 100:,.2f}", timestamp=stamp)
    from ar_reconciliation.agent.workflow import _append_events, _write_sheets

    _write_sheets(path, {DEDUCTIONS_SHEET: frame, **_append_events(path, [event])})


def apply_deduction_decisions(
    ar_df: pd.DataFrame,
    bank_df: pd.DataFrame,
    deductions: pd.DataFrame,
    reviewer: str,
    records: list[dict],
    audit: list[dict],
    authorized: set[str] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list[dict]]:
    """
    ``authorized`` - Deduction IDs whose APPROVE is an independent Finance
    Approver's (maker-checker, agent/authorization.py).  ``None`` keeps the
    contract check only (callers that do not track approval events).
    """
    log: list[dict] = []
    if deductions is None or deductions.empty:
        return ar_df, bank_df, deductions, log
    ar = ar_df.copy()
    bank = bank_df.copy()
    deductions = deductions.copy().astype(object)
    for frame, columns in ((ar, [OUT_APPROVED_ADJUSTMENT_COL, OUT_APPROVED_ADJUSTMENT_TYPE_COL]),):
        for column in columns:
            if column not in frame.columns:
                frame[column] = pd.Series([""] * len(frame), index=frame.index, dtype=object)
            frame[column] = frame[column].astype(object).where(frame[column].notna(), "")
    for column in ("Residual Amount", "Suggested Recon Status", "Reconciliation Notes"):
        if column in ar.columns:
            ar[column] = ar[column].astype(object)
    if "Suggested Bank Status" in bank.columns:
        bank["Suggested Bank Status"] = bank["Suggested Bank Status"].astype(object)

    def record(row, outcome, detail):
        log.append({"Bank Transaction ID": _text(row["Bank Transaction ID"]), "Outcome": outcome, "Detail": detail})
        records.append({
            "Bank Transaction ID": _text(row["Bank Transaction ID"]), "Resolution ID": _text(row["Deduction ID"]),
            "Decision": f"{_text(row['Decision'])} (deduction)", "Reviewer": _text(row["Reviewer"]) or reviewer,
            "Decision Timestamp": _text(row["Decision Timestamp"]) or _now(),
            "Reviewer Notes": _text(row["Reviewer Notes"]),
            "Approved Allocations": "", "Approved Adjustments": f"{_text(row['Invoice Number'])}: "
            f"{_text(row['Deduction Code'])} {money_to_cents(row['Deduction Amount']) / 100:,.2f}",
            "Outcome": outcome, "Detail": detail, "Processed At": _now(),
        })

    for index, row in deductions.iterrows():
        decision = _text(row.get("Decision")).upper()
        if not decision or _text(row.get("Applied")) in {"Yes", "Rejected"}:
            # Already applied, or a rejection already processed: nothing to do
            # again, and nothing is recorded twice.
            continue
        if decision == "REJECT":
            # No financial effect; the decision itself is already an approval event.
            log.append({"Bank Transaction ID": _text(row["Bank Transaction ID"]), "Outcome": "Not applied",
                        "Detail": "Deduction rejected; the balance stays open for dispute or collection."})
            deductions.at[index, "Applied"] = "Rejected"
            continue
        if decision != "APPROVE":
            continue
        if _text(row.get("Authorization")) != "Authorized":
            record(row, "Rejected", "Unauthorized deduction: no contract term supports it, so it cannot become an "
                                    "adjustment. Resolve it as a dispute.")
            continue
        if authorized is not None and _text(row["Deduction ID"]) not in authorized:
            record(row, "Rejected", "Not independently authorized: a Finance Approver other than the submitting AR "
                                    "Analyst must approve the deduction. The balance stays open.")
            continue
        invoice = normalize_key(row["Invoice Number"])
        rows = ar.index[ar["Invoice Number"].apply(normalize_key) == invoice]
        if len(rows) != 1:
            record(row, "Rejected", "The invoice does not resolve to exactly one AR row.")
            continue
        idx = rows[0]
        amount = money_to_cents(row["Deduction Amount"])
        opening = money_to_cents(ar.at[idx, "Open Amount"])
        applied = money_to_cents(ar.at[idx, "Applied Amount"] if "Applied Amount" in ar else 0)
        adjusted = money_to_cents(ar.at[idx, OUT_APPROVED_ADJUSTMENT_COL])
        reserved = 0
        if "Ledger Reserved Amount" in ar.columns:  # earlier runs (business ledger)
            try:
                reserved = money_to_cents(ar.at[idx, "Ledger Reserved Amount"])
            except Exception:
                reserved = 0
        remaining = max(opening - reserved - applied - adjusted, 0)
        if amount <= 0 or amount > remaining:
            record(row, "Rejected", f"The deduction exceeds the invoice's open balance ({remaining / 100:,.2f}).")
            continue
        after = remaining - amount
        ar.at[idx, OUT_APPROVED_ADJUSTMENT_COL] = cents_to_money(adjusted + amount)
        types = [t for t in [_text(ar.at[idx, OUT_APPROVED_ADJUSTMENT_TYPE_COL]), "Customer Deduction"] if t]
        ar.at[idx, OUT_APPROVED_ADJUSTMENT_TYPE_COL] = ", ".join(dict.fromkeys(types))
        if "Residual Amount" in ar.columns:
            ar.at[idx, "Residual Amount"] = cents_to_money(after)
        if "Suggested Recon Status" in ar.columns:
            ar.at[idx, "Suggested Recon Status"] = "Reconciled" if after == 0 else "Pending Review"
        if "Reconciliation Notes" in ar.columns:
            ar.at[idx, "Reconciliation Notes"] = (
                f"{_text(ar.at[idx, 'Reconciliation Notes'])} Approved deduction {_text(row['Deduction ID'])} "
                f"({_text(row['Deduction Code'])}) {amount / 100:,.2f}."
            ).strip()
        deductions.at[index, "Applied"] = "Yes"
        audit.append({
            "Timestamp": _now(), "Event": "Deduction approved", "Bank Transaction ID": _text(row["Bank Transaction ID"]),
            "Resolution ID": _text(row["Deduction ID"]), "Invoice Number": _text(row["Invoice Number"]),
            "Customer ID": _text(ar.at[idx, "ERP Customer ID"]), "Open Before": cents_to_money(remaining),
            "Cash Applied": 0.0, "Adjustment Amount": cents_to_money(amount),
            "Adjustment Type": f"Customer Deduction ({_text(row['Deduction Code'])})", "Open After": cents_to_money(after),
            "Supporting Documents": _text(row.get("Source")), "Reviewer": _text(row["Reviewer"]) or reviewer,
            "Detail": _text(row.get("Authorization Rule")),
        })
        record(row, "Applied", f"Deduction applied as a non-cash adjustment of {amount / 100:,.2f}.")
        # The receipt is settled once every deduction it carried is resolved.
        txn = normalize_key(row["Bank Transaction ID"])
        own = deductions[deductions["Bank Transaction ID"].apply(normalize_key) == txn]
        if (own["Applied"].astype(str) == "Yes").all() and "Suggested Bank Status" in bank.columns:
            b = bank.index[bank["Bank Transaction ID"].apply(normalize_key) == txn]
            if len(b) == 1 and money_to_cents(bank.at[b[0], "Unapplied Amount"] if "Unapplied Amount" in bank else 0) == 0:
                bank.at[b[0], "Suggested Bank Status"] = "Reconciled"
    return ar, bank, deductions, log
