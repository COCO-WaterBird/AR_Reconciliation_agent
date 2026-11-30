"""
The exception-resolution workflow, as three plain functions.

The CLI and the review UI drive the same three steps, so the steps live here
and neither front end contains business logic:

  1. :func:`run_analysis` analyses every receipt in Needs Review (with its
     supporting documents, when a document store is given) and writes the
     review, evidence and document sheets into the result workbook;
  2. :func:`record_decision` records one reviewer decision (APPROVE, REJECT
     or MORE_EVIDENCE) with the reviewer's name and a timestamp;
  3. :func:`apply_decisions` applies the approved resolutions exactly once,
     recalculates the controls, appends the approval records and the audit
     trail, and refreshes the Summary.  If a control breaks, the result
     workbook is left untouched and a FAILED diagnostic workbook is written
     next to it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.config import REVIEW_LOG_SHEET, REVIEW_SHEET
from ar_reconciliation.core.primitives import (
    cents_to_money,
    money_to_cents,
    normalize_key,
    normalize_text,
)
from ar_reconciliation.core.schema import (
    APPROVAL_RECORDS_SHEET,
    AUDIT_TRAIL_SHEET,
    DOCUMENTS_SHEET,
    EVIDENCE_SHEET,
    OUT_AI_APPLIED_AMOUNT_COL,
    OUT_APPROVED_ADJUSTMENT_COL,
    REVIEW_APPLIED_COL,
    REVIEW_APPROVAL_COL,
    REVIEW_BANK_TXN_COL,
    REVIEW_DECISION_TS_COL,
    REVIEW_DECISIONS,
    REVIEW_REVIEWER_COL,
    REVIEW_REVIEWER_NOTES_COL,
)

__all__ = [
    "AnalysisOutcome",
    "ApplyOutcome",
    "documents_frame",
    "run_analysis",
    "record_decision",
    "apply_decisions",
]

EVIDENCE_COLUMNS = [
    "Bank Transaction ID", "Document ID", "Field", "Value", "Invoice", "Amount",
    "Currency", "Location", "Quote", "Extracted By",
]
DOCUMENT_COLUMNS = [
    "Document ID", "File Name", "Type", "Size (bytes)", "SHA-256", "Uploaded At",
    "Uploaded By", "Linked Bank Transactions", "Parse Status", "Parse Error", "Original Intact",
]
APPROVAL_COLUMNS = [
    "Bank Transaction ID", "Resolution ID", "Decision", "Reviewer", "Decision Timestamp",
    "Reviewer Notes", "Approved Allocations", "Approved Adjustments", "Outcome", "Detail",
    "Processed At",
    # Append-only event fields (agent/authorization.py)
    "Approval Event ID", "Event Type", "Batch ID", "Result Version", "Reviewer Role", "Proposal Fingerprint",
    "Deduction ID", "Proposed Cash Amount", "Proposed Non-cash Amount", "Evidence References", "Application ID",
]
AUDIT_COLUMNS = [
    "Timestamp", "Event", "Bank Transaction ID", "Resolution ID", "Invoice Number",
    "Customer ID", "Open Before", "Cash Applied", "Adjustment Amount", "Adjustment Type",
    "Open After", "Supporting Documents", "Reviewer", "Detail", "Application ID", "Result Version",
]


@dataclass
class AnalysisOutcome:
    review_df: pd.DataFrame
    log_df: pd.DataFrame
    evidence_df: pd.DataFrame
    documents_df: pd.DataFrame
    backend: Any = None


@dataclass
class ApplyOutcome:
    applied_count: int = 0
    rejected_count: int = 0
    run_status: str = "FINAL"
    controls: Any = None
    log: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)
    audit: list[dict[str, Any]] = field(default_factory=list)
    failed_path: Path | None = None
    #: Set when the business ledger refused the applications (nothing was written).
    ledger_error: str = ""
    ledger_items: int = 0


def _store(evidence_dir: Path | None):
    if evidence_dir is None:
        return None
    from ar_reconciliation.evidence.store import DocumentStore

    return DocumentStore(Path(evidence_dir))


def documents_frame(store: Any) -> pd.DataFrame:
    """One row per stored document: identity, links and integrity."""
    if store is None:
        return pd.DataFrame(columns=DOCUMENT_COLUMNS)
    from ar_reconciliation.evidence.service import extract_document

    rows = []
    for document in store.documents():
        extracted = extract_document(store, document.doc_id)
        rows.append({
            "Document ID": document.doc_id,
            "File Name": document.filename,
            "Type": document.kind,
            "Size (bytes)": document.size_bytes,
            "SHA-256": document.sha256,
            "Uploaded At": document.uploaded_at,
            "Uploaded By": document.uploaded_by,
            "Linked Bank Transactions": ", ".join(document.linked_txns),
            "Parse Status": extracted.status,
            "Parse Error": extracted.error,
            "Original Intact": "Yes" if store.verify(document.doc_id) else "NO - hash mismatch",
        })
    return pd.DataFrame(rows, columns=DOCUMENT_COLUMNS)


def _write_sheets(result_path: Path, sheets: dict[str, pd.DataFrame]) -> None:
    """
    Replace sheets in the result workbook atomically.

    The work is done on a temporary copy in the same folder and swapped in with
    one ``os.replace``: if the process is interrupted mid-write (e.g. the UI
    cancels a run on a new click), the previous complete workbook remains -
    never a half-written file.

    The business sheets are saved immediately; the report sheets are only
    marked out of date in the same write (``io/report_state.py``) and are
    regenerated on demand (Excel download, end of a run or CLI command).
    Only the sheets written here are re-styled; formula text is neutralized
    in the whole workbook as before.
    """
    import os
    import shutil
    import tempfile

    from ar_reconciliation.io.report_state import invalidate_report
    from ar_reconciliation.io.workbook import apply_workbook_formatting

    result_path = Path(result_path)
    handle, temp_name = tempfile.mkstemp(prefix=f".{result_path.stem}.", suffix=".xlsx", dir=result_path.parent)
    os.close(handle)
    temp = Path(temp_name)
    try:
        shutil.copy2(result_path, temp)
        with pd.ExcelWriter(temp, engine="openpyxl", mode="a", if_sheet_exists="replace") as writer:
            for name, frame in sheets.items():
                frame.to_excel(writer, index=False, sheet_name=name)
            invalidate_report(writer.book)
        apply_workbook_formatting(temp, sheets=list(sheets))
        os.replace(temp, result_path)
    finally:
        if temp.exists():
            temp.unlink()


def _has_sheet(result_path: Path, name: str) -> bool:
    try:
        return name in pd.ExcelFile(result_path).sheet_names
    except Exception:
        return False


def _read_sheet(result_path: Path, name: str, columns: list[str]) -> pd.DataFrame:
    try:
        frame = pd.read_excel(result_path, sheet_name=name)
    except Exception:
        return pd.DataFrame(columns=columns)
    for column in columns:
        if column not in frame.columns:
            frame[column] = ""
    return frame


def run_analysis(
    result_path: Path,
    backend_name: str = "rules",
    evidence_dir: Path | None = None,
    llm_extract: bool = False,
    backend_override: Any | None = None,
    transaction_ids: list[str] | None = None,
    **llm_options: Any,
) -> AnalysisOutcome:
    """
    Analyse the receipts in Needs Review and write the review sheets.

    With ``transaction_ids`` only those receipts are analysed; their rows
    replace the existing ones and every other row (and its decision) is kept.
    """
    from ar_reconciliation.agent.exception_agent import analyse_exceptions

    store = _store(evidence_dir)
    evidence_rows: list[dict[str, Any]] = []
    _ar, _result, review_df, log_df, _unmatched, backend = analyse_exceptions(
        result_path=Path(result_path),
        backend_name=backend_name,
        evidence_store=store,
        llm_extract=llm_extract,
        evidence_rows=evidence_rows,
        backend_override=backend_override,
        transaction_ids=transaction_ids,
        **llm_options,
    )
    evidence_df = pd.DataFrame(evidence_rows, columns=EVIDENCE_COLUMNS)
    if transaction_ids:
        review_df, log_df, evidence_df = _merge_partial(
            Path(result_path), review_df, log_df, evidence_df, transaction_ids
        )
    docs_df = documents_frame(store)
    if not review_df.empty:
        # One atomic write for the four sheets (was two consecutive writes).
        _write_sheets(Path(result_path), {REVIEW_SHEET: review_df, REVIEW_LOG_SHEET: log_df,
                                          DOCUMENTS_SHEET: docs_df, EVIDENCE_SHEET: evidence_df})
    return AnalysisOutcome(review_df, log_df, evidence_df, docs_df, backend)


def _merge_partial(result_path: Path, review_df: pd.DataFrame, log_df: pd.DataFrame,
                   evidence_df: pd.DataFrame, transaction_ids: list[str]):
    """Replace only the analysed receipts' rows in the existing sheets."""
    from ar_reconciliation.config import REVIEW_LOG_SHEET as LOG

    keys = {normalize_key(t) for t in transaction_ids}

    def merged(sheet: str, new: pd.DataFrame, columns: list[str] | None = None) -> pd.DataFrame:
        old = _read_sheet(result_path, sheet, columns or list(new.columns))
        if old.empty or "Bank Transaction ID" not in old.columns:
            return new
        keep = old[~old["Bank Transaction ID"].apply(normalize_key).isin(keys)]
        return pd.concat([keep, new], ignore_index=True)

    review = merged(REVIEW_SHEET, review_df)
    return (
        review,
        merged(LOG, log_df, ["Bank Transaction ID", "Outcome", "Detail"]),
        merged(EVIDENCE_SHEET, evidence_df, EVIDENCE_COLUMNS),
    )


def _append_events(result_path: Path, events: list[dict[str, Any]]) -> dict[str, pd.DataFrame]:
    """The Approval Records sheet with new events appended (never rewritten or deleted)."""
    current = _read_sheet(result_path, APPROVAL_RECORDS_SHEET, APPROVAL_COLUMNS)
    for column in APPROVAL_COLUMNS:
        if column not in current.columns:
            current[column] = ""
    frame = pd.concat([current[APPROVAL_COLUMNS], pd.DataFrame(events, columns=APPROVAL_COLUMNS)], ignore_index=True)
    return {APPROVAL_RECORDS_SHEET: frame}


def _proposal_amounts(row: pd.Series) -> tuple[int, int]:
    """Proposed cash and non-cash amounts of a review row, in cents."""
    from ar_reconciliation.agent.resolution import parse_adjustments, parse_allocations

    try:
        allocations = parse_allocations(row.get("Proposed Allocations", ""))
        adjustments = parse_adjustments(row.get("Proposed Adjustments", ""))
    except ValueError:
        allocations, adjustments = [], []
    cash = sum(a.amount_cents for a in allocations)
    if not allocations:
        try:
            cash = money_to_cents(row.get("Proposed Applied Amount", 0) or 0)
        except Exception:
            cash = 0
    return cash, sum(a.amount_cents for a in adjustments)


def record_decision(
    result_path: Path,
    txn_id: str,
    decision: str,
    reviewer: str,
    notes: str = "",
    timestamp: str | None = None,
    role: str = "AR Analyst",
) -> None:
    """
    Record one reviewer decision: the current decision in the review sheet and
    an append-only event in Approval Records (immediately, before any apply).

    A non-cash adjustment needs SUBMIT by an AR Analyst and APPROVE by a
    different Finance Approver with a reason (agent/authorization.py).  A
    receipt whose resolution is already applied cannot be re-decided: that
    would silently reverse a posted result.
    """
    from ar_reconciliation.agent.authorization import (
        ROLES,
        AuthorizationError,
        check_approval,
        decision_event,
        read_events,
        read_result_version,
        requires_authorization,
    )
    from ar_reconciliation.agent.exception_agent import _decision, _now_iso
    from ar_reconciliation.core.approvals import (
        REVIEW_APPROVED_FP_COL,
        applied_in_result,
        read_batch_id,
        row_fingerprint,
    )

    canonical = _decision(decision)
    if canonical not in REVIEW_DECISIONS:
        raise ValueError(f"Decision must be one of {', '.join(REVIEW_DECISIONS)}; got {decision!r}.")
    if not normalize_text(reviewer):
        raise ValueError("A reviewer name is required to record a decision.")
    if role not in ROLES:
        raise ValueError(f"Role must be one of {', '.join(ROLES)}.")
    path = Path(result_path)
    review = pd.read_excel(path, sheet_name=REVIEW_SHEET)
    for column in (REVIEW_APPROVAL_COL, REVIEW_REVIEWER_COL, REVIEW_DECISION_TS_COL, REVIEW_REVIEWER_NOTES_COL,
                   REVIEW_APPROVED_FP_COL):
        if column not in review.columns:
            review[column] = ""
        review[column] = review[column].astype(object).where(review[column].notna(), "")
    mask = review[REVIEW_BANK_TXN_COL].apply(normalize_key) == normalize_key(txn_id)
    if mask.sum() != 1:
        raise ValueError(f"{txn_id} is not exactly once in the {REVIEW_SHEET} sheet.")
    if normalize_key(txn_id) in applied_in_result(pd.read_excel(path, sheet_name="Processed Bank Receipts")):
        raise ValueError(f"{txn_id} is already applied. A new decision cannot reverse an applied result; a "
                         "correction needs a controlled reversal, which this application does not perform.")
    row = review.loc[mask].iloc[0]
    batch = read_batch_id(path)
    fingerprint = row_fingerprint(row, batch)
    if canonical == "APPROVE" and requires_authorization(row):
        try:
            check_approval(read_events(path), key_column="Bank Transaction ID", key=txn_id, fingerprint=fingerprint,
                           approver=reviewer, role=role, reason=notes)
        except AuthorizationError as exc:
            raise ValueError(str(exc)) from exc
    stamp = timestamp or _now_iso()
    review.loc[mask, REVIEW_APPROVAL_COL] = canonical
    review.loc[mask, REVIEW_REVIEWER_COL] = normalize_text(reviewer)
    review.loc[mask, REVIEW_DECISION_TS_COL] = stamp
    review.loc[mask, REVIEW_REVIEWER_NOTES_COL] = normalize_text(notes)
    # Bind an approval to the exact proposal and batch on screen now (approvals.py).
    review.loc[mask, REVIEW_APPROVED_FP_COL] = fingerprint if canonical == "APPROVE" else ""
    cash, noncash = _proposal_amounts(row)
    event = decision_event(
        batch=batch, version=read_result_version(path), txn=normalize_text(row[REVIEW_BANK_TXN_COL]),
        decision=canonical, reviewer=normalize_text(reviewer), role=role, reason=normalize_text(notes),
        fingerprint=fingerprint, resolution_id=normalize_text(row.get("Resolution ID", "")), cash_cents=cash,
        noncash_cents=noncash, evidence=normalize_text(row.get("Supporting Documents", "")),
        allocations=normalize_text(row.get("Proposed Allocations", "")) or
        normalize_text(row.get("Proposed Invoice Numbers", "")),
        adjustments=normalize_text(row.get("Proposed Adjustments", "")), timestamp=stamp)
    _write_sheets(path, {REVIEW_SHEET: review, **_append_events(path, [event])})


#: Summary rows written by earlier versions that added amounts across currencies.
_LEGACY_ALL_CURRENCY_ROWS = {
    "Reconciled AR applied amount", "Reconciled bank applied amount", "Reconciled control difference",
    "AI-resolved cash applied (all currencies)", "Approved non-cash adjustments (all currencies)",
    "Total bank receipts (gross)", "  Applied to AR", "  Unapplied cash (overpayments on account)",
    "  Fee / rounding adjustments", "  Held for review (not applied)", "  Already reconciled in source (skipped)",
    "Cash control difference", "Open AR before this run", "  Less: applied in this run",
    "  Less: approved non-cash adjustments", "Open AR remaining", "AR roll-forward difference",
    "Receipts remaining in Needs Review",
}


def _refresh_summary(summary_df: pd.DataFrame, controls: Any, sheets: dict[str, pd.DataFrame],
                     ar_df: pd.DataFrame, result_df: pd.DataFrame, applied_count: int) -> pd.DataFrame:
    from ar_reconciliation.agent.exception_agent import refresh_summary
    from ar_reconciliation.reporting.builder import build_report_model, summary_counts

    summary = refresh_summary(summary_df, controls, applied_count)
    summary = summary[~summary["Metric"].astype(str).isin(_LEGACY_ALL_CURRENCY_ROWS)].reset_index(drop=True)
    resolutions = 0
    if "Resolution ID" in result_df.columns:
        resolutions = int(result_df["Resolution ID"].astype(object).fillna("").astype(str).str.strip().ne("").sum())
    updates: list[list[Any]] = [["AI-ASSISTED RESOLUTION", ""], ["Evidence-based resolutions applied", resolutions]]
    # Amounts per currency only (no FX rate, rate date or reporting currency).
    if OUT_AI_APPLIED_AMOUNT_COL in result_df.columns and "Currency" in result_df.columns:
        cash = result_df.assign(_c=result_df[OUT_AI_APPLIED_AMOUNT_COL].astype(object).fillna("").apply(money_to_cents))
        for currency, cents in cash.groupby(cash["Currency"].astype(str).str.upper())["_c"].sum().items():
            updates.append([f"{currency} AI-resolved cash applied", cents_to_money(int(cents))])
    if OUT_APPROVED_ADJUSTMENT_COL in ar_df.columns and "Currency" in ar_df.columns:
        adj = ar_df.assign(_c=ar_df[OUT_APPROVED_ADJUSTMENT_COL].astype(object).fillna("").apply(money_to_cents))
        for currency, cents in adj.groupby(adj["Currency"].astype(str).str.upper())["_c"].sum().items():
            updates.append([f"{currency} approved non-cash adjustments", cents_to_money(int(cents))])
    # The same counts as the Dashboard and the Workbench (report model).
    updates.extend(summary_counts(build_report_model({**sheets, "Summary": summary}), sheets.get("Proposed Deductions")))
    summary["Value"] = summary["Value"].astype(object)
    for metric, value in updates:
        mask = summary["Metric"] == metric
        if mask.any():
            summary.loc[mask, "Value"] = value
        else:
            summary = pd.concat([summary, pd.DataFrame([[metric, value]], columns=["Metric", "Value"])],
                                ignore_index=True)
    return summary


def _ledger_entries(audit: list[dict[str, Any]], review_df: pd.DataFrame) -> list[dict[str, Any]]:
    """The allocations this apply produced, per receipt, from its audit events."""
    proposals = {normalize_key(r[REVIEW_BANK_TXN_COL]): r for _, r in review_df.iterrows()} if not review_df.empty else {}
    entries: dict[str, dict[str, Any]] = {}
    for event in audit:
        kind_of = event.get("Event")
        if kind_of not in {"Resolution applied", "AI match applied", "Deduction approved"}:
            continue
        txn = normalize_text(event.get("Bank Transaction ID", ""))
        review_row = proposals.get(normalize_key(txn))
        entry = entries.setdefault(normalize_key(txn), {
            "receipt": txn, "items": [], "reviewer": normalize_text(event.get("Reviewer", "")),
            "source": "REVIEW",
            "reason": normalize_text(review_row.get(REVIEW_REVIEWER_NOTES_COL, "")) if review_row is not None else "",
            "evidence": normalize_text(event.get("Supporting Documents", "")),
            "original": (normalize_text(review_row.get("Proposed Allocations", "")) or
                         normalize_text(review_row.get("Proposed Invoice Numbers", ""))) if review_row is not None else "",
        })
        invoice = normalize_text(event.get("Invoice Number", ""))
        cash = money_to_cents(event.get("Cash Applied") or 0)
        adjustment = money_to_cents(event.get("Adjustment Amount") or 0)
        if kind_of == "Deduction approved":
            # Same source as the engine's proposal, so the proposal itself is confirmed.
            entry["items"].append({"invoice": invoice, "kind": "DEDUCTION", "amount": adjustment, "source": "STRUCTURED",
                                   "method": normalize_text(event.get("Adjustment Type", ""))})
            continue
        if cash > 0:
            entry["items"].append({"invoice": invoice, "kind": "CASH", "amount": cash, "method": kind_of})
        if adjustment > 0:
            kind = "DISCOUNT" if "discount" in normalize_text(event.get("Adjustment Type", "")).lower() else "DEDUCTION"
            entry["items"].append({"invoice": invoice, "kind": kind, "amount": adjustment,
                                   "method": normalize_text(event.get("Adjustment Type", ""))})
    return [e for e in entries.values() if e["items"]]


def _application_ids(review_df: pd.DataFrame, deductions_df: pd.DataFrame | None, batch: str) -> tuple[dict, dict]:
    """Stable application identity: receipt -> ID (resolutions), Deduction ID -> ID (deductions)."""
    from ar_reconciliation.agent.authorization import application_id, deduction_fingerprint
    from ar_reconciliation.core.approvals import REVIEW_APPROVED_FP_COL, row_fingerprint

    review_ids = {}
    if review_df is not None and not review_df.empty:
        for _, row in review_df.iterrows():
            proposal = normalize_text(row.get(REVIEW_APPROVED_FP_COL, "")) or row_fingerprint(row, batch)
            review_ids[normalize_key(row[REVIEW_BANK_TXN_COL])] = application_id(batch, row[REVIEW_BANK_TXN_COL], proposal)
    deduction_ids = {}
    if deductions_df is not None and not deductions_df.empty:
        for _, row in deductions_df.iterrows():
            deduction_ids[normalize_text(row["Deduction ID"])] = application_id(
                batch, row["Deduction ID"], deduction_fingerprint(row))
    return review_ids, deduction_ids


def approved_preview(result_path: Path) -> pd.DataFrame:
    """
    What "Apply All Approved Decisions" would apply: every approved, still valid
    and not yet applied resolution or deduction, with its cash and non-cash
    amounts in its own currency.  The batch action applies exactly these IDs.
    """
    from ar_reconciliation.agent.authorization import deduction_fingerprint, is_authorized, read_events
    from ar_reconciliation.agent.exception_agent import _decision
    from ar_reconciliation.core.approvals import applied_in_result, approval_check, read_batch_id

    path = Path(result_path)
    batch = read_batch_id(path)
    bank = pd.read_excel(path, sheet_name="Processed Bank Receipts")
    currency = dict(zip(bank["Bank Transaction ID"].apply(normalize_key), bank["Currency"].astype(str).str.upper()))
    applied = applied_in_result(bank)
    events = read_events(path)
    rows = []
    review = _read_sheet(path, REVIEW_SHEET, [REVIEW_BANK_TXN_COL, REVIEW_APPROVAL_COL])
    for _, row in review.iterrows():
        key = normalize_key(row[REVIEW_BANK_TXN_COL])
        if _decision(row.get(REVIEW_APPROVAL_COL)) != "APPROVE" or key in applied or not approval_check(row, batch)[0]:
            continue
        cash, noncash = _proposal_amounts(row)
        rows.append({"Type": "Resolution", "Bank Transaction ID": normalize_text(row[REVIEW_BANK_TXN_COL]),
                     "Item": normalize_text(row.get("Resolution ID", "")), "Currency": currency.get(key, ""),
                     "Cash Application": cash / 100, "Non-cash Adjustment": noncash / 100})
    from ar_reconciliation.agent.deductions import DEDUCTIONS_SHEET

    if _has_sheet(path, DEDUCTIONS_SHEET):
        deductions = pd.read_excel(path, sheet_name=DEDUCTIONS_SHEET)
        for _, row in deductions.iterrows():
            if normalize_text(row.get("Decision", "")).upper() != "APPROVE" or normalize_text(row.get("Applied", "")) == "Yes":
                continue
            if not is_authorized(events, key_column="Deduction ID", key=row["Deduction ID"],
                                 fingerprint=deduction_fingerprint(row)):
                continue
            rows.append({"Type": "Deduction", "Bank Transaction ID": normalize_text(row["Bank Transaction ID"]),
                         "Item": normalize_text(row["Deduction ID"]), "Currency": normalize_text(row["Currency"]).upper(),
                         "Cash Application": 0.0, "Non-cash Adjustment": money_to_cents(row["Deduction Amount"]) / 100})
    return pd.DataFrame(rows, columns=["Type", "Bank Transaction ID", "Item", "Currency", "Cash Application",
                                       "Non-cash Adjustment"])


def apply_decisions(
    result_path: Path,
    evidence_dir: Path | None = None,
    reviewer: str = "",
    scope: list[str] | None = None,
    replay_ids: set[str] | None = None,
    ledger: Any | None = None,
) -> ApplyOutcome:
    """
    Apply approved decisions and recalculate the controls.

    ``scope`` - the receipts (Bank Transaction IDs) to act on.  The detail page
    passes the one receipt on screen; the batch action passes the IDs it
    previewed.  ``None`` means every approved decision (command line).
    ``replay_ids`` - used by a re-run of the same batch: re-apply exactly these
    already-effective applications (Application IDs), recorded as carried
    forward, not as new applications.

    An application is identified by a stable Application ID (batch + case +
    exact proposal).  An ID already in force is never recorded as a second
    application.  A non-cash adjustment without independent authorization is
    not applied (the supported cash part is).  Nothing in the result workbook
    changes when a control breaks; diagnostics go to ``<result>_FAILED.xlsx``.
    """
    from ar_reconciliation.agent.authorization import (
        deduction_fingerprint,
        effective_applications,
        is_authorized,
        read_events,
        read_result_version,
        requires_authorization,
    )
    from ar_reconciliation.agent.exception_agent import _decision, apply_approved_recommendations
    from ar_reconciliation.core.approvals import (
        REVIEW_APPROVED_FP_COL,
        approval_check,
        read_batch_id,
        row_fingerprint,
        sync_applied_flags,
    )
    from ar_reconciliation.services.controls import compute_output_controls, control_break_rows

    result_path = Path(result_path)
    store = _store(evidence_dir)
    ar_df = pd.read_excel(result_path, sheet_name="Reconciled Open AR")
    result_df = pd.read_excel(result_path, sheet_name="Processed Bank Receipts")
    review_df = _read_sheet(result_path, REVIEW_SHEET, [REVIEW_BANK_TXN_COL, REVIEW_APPROVAL_COL, REVIEW_APPLIED_COL])
    log_df = _read_sheet(result_path, REVIEW_LOG_SHEET, ["Bank Transaction ID", "Outcome", "Detail"])
    from ar_reconciliation.agent.deductions import DEDUCTIONS_SHEET, apply_deduction_decisions

    deductions_df = _read_sheet(result_path, DEDUCTIONS_SHEET, []) if _has_sheet(result_path, DEDUCTIONS_SHEET) else None
    batch = read_batch_id(result_path)
    version = read_result_version(result_path)
    events = read_events(result_path)
    in_force = effective_applications(events, batch)

    # An approval typed into the sheet is bound on its first apply: from then
    # on, an edit to the proposal or a change of batch voids it.
    if REVIEW_APPROVED_FP_COL not in review_df.columns:
        review_df[REVIEW_APPROVED_FP_COL] = ""
    review_df[REVIEW_APPROVED_FP_COL] = review_df[REVIEW_APPROVED_FP_COL].astype(object).where(
        review_df[REVIEW_APPROVED_FP_COL].notna(), "")
    for index, row in review_df.iterrows():
        if (_decision(row.get(REVIEW_APPROVAL_COL)) == "APPROVE" and not normalize_text(row[REVIEW_APPROVED_FP_COL])
                and approval_check(row, batch)[0]):
            review_df.at[index, REVIEW_APPROVED_FP_COL] = row_fingerprint(row, batch)
    review_ids, deduction_ids = _application_ids(review_df, deductions_df, batch)

    # --- Explicit execution scope --------------------------------------------------
    wanted = {normalize_key(t) for t in scope} if scope is not None else None
    review_keys = review_df[REVIEW_BANK_TXN_COL].apply(normalize_key) if not review_df.empty else pd.Series(dtype=str)
    in_scope = review_keys.isin(wanted) if wanted is not None else pd.Series(True, index=review_df.index)
    if replay_ids is not None:
        in_scope &= review_keys.map(review_ids).isin(replay_ids)
    acting = review_df[in_scope]
    # Maker-checker: a non-cash adjustment needs an independent Finance Approver.
    cash_only = {
        normalize_key(r[REVIEW_BANK_TXN_COL]) for _, r in acting.iterrows()
        if _decision(r.get(REVIEW_APPROVAL_COL)) == "APPROVE" and requires_authorization(r)
        and not is_authorized(events, key_column="Bank Transaction ID", key=r[REVIEW_BANK_TXN_COL],
                              fingerprint=normalize_text(r[REVIEW_APPROVED_FP_COL]) or row_fingerprint(r, batch))
    }

    outcome = ApplyOutcome()
    ar_updated, result_updated, outcome.log = apply_approved_recommendations(
        result_df=result_df, ar_df=ar_df, review_df=acting, evidence_store=store, reviewer=reviewer,
        records=outcome.records, audit=outcome.audit, batch=batch, cash_only=cash_only,
    )
    if deductions_df is not None and not deductions_df.empty:
        deduction_keys = deductions_df["Bank Transaction ID"].apply(normalize_key)
        acting_deductions = deductions_df.index[deduction_keys.isin(wanted)] if wanted is not None else deductions_df.index
        if replay_ids is not None:
            acting_deductions = [i for i in acting_deductions
                                 if deduction_ids.get(normalize_text(deductions_df.at[i, "Deduction ID"])) in replay_ids]
        authorized = {
            normalize_text(r["Deduction ID"]) for _, r in deductions_df.iterrows()
            if is_authorized(events, key_column="Deduction ID", key=r["Deduction ID"], fingerprint=deduction_fingerprint(r))
        }
        subset = deductions_df.loc[list(acting_deductions)]
        ar_updated, result_updated, subset, deduction_log = apply_deduction_decisions(
            ar_updated, result_updated, subset, reviewer, outcome.records, outcome.audit, authorized=authorized)
        deductions_df = deductions_df.astype(object)
        for column in subset.columns:
            deductions_df.loc[subset.index, column] = subset[column]
        outcome.log.extend(deduction_log)
    controls = compute_output_controls(ar_updated, result_updated)
    outcome.controls = controls
    outcome.run_status = controls.run_status
    applied_txns = {
        normalize_key(e["Bank Transaction ID"]) for e in outcome.log if e["Outcome"] in {"Applied", "Adjusted"}
    }
    outcome.applied_count = len(applied_txns)
    outcome.rejected_count = sum(1 for e in outcome.log if e["Outcome"] == "Rejected")

    if not controls.balanced:
        failed = result_path.with_name(f"{result_path.stem}_FAILED.xlsx")
        summary = pd.DataFrame(
            [["Run Status", "FAILED"], ["Cause", controls.describe_breaks()]],
            columns=["Metric", "Value"],
        )
        with pd.ExcelWriter(failed, engine="openpyxl") as writer:
            summary.to_excel(writer, index=False, sheet_name="Summary")
            control_break_rows(controls).to_excel(writer, index=False, sheet_name="Control Breaks")
            ar_updated.to_excel(writer, index=False, sheet_name="Reconciled Open AR")
            result_updated.to_excel(writer, index=False, sheet_name="Processed Bank Receipts")
            pd.DataFrame(outcome.log).to_excel(writer, index=False, sheet_name="AI Exception Log")
        from ar_reconciliation.io.workbook import apply_workbook_formatting

        apply_workbook_formatting(failed)  # also neutralizes formula text
        outcome.failed_path = failed
        return outcome

    # "Applied To AR" states what the result now contains, nothing else.
    review_df = sync_applied_flags(review_df, result_updated)

    # --- Application events: stable IDs; an ID in force is never applied twice --
    for record in outcome.records:
        key = normalize_key(record.get("Bank Transaction ID", ""))
        ident = normalize_text(record.get("Resolution ID", ""))
        is_deduction = ident.upper().startswith("DED-")
        app_id = deduction_ids.get(ident) if is_deduction else review_ids.get(key, "")
        record.update({"Event Type": "Application", "Batch ID": batch, "Result Version": version,
                       "Application ID": app_id or "", "Deduction ID": ident if is_deduction else "",
                       "Reviewer Role": "Application Engine"})
        if replay_ids is not None:
            record.update({"Event Type": "Carry Forward",
                           "Outcome": "Carried forward" if record.get("Outcome") == "Applied" else record.get("Outcome"),
                           "Detail": f"Re-applied in result version {version} (same batch, same approved proposal). "
                                     + normalize_text(record.get("Detail", ""))})
        elif record.get("Outcome") == "Applied" and app_id in in_force:
            record.update({"Outcome": "Already applied",
                           "Detail": f"Application {app_id} is already in force; not recorded as a second application."})
    for entry in outcome.audit:
        key = normalize_key(entry.get("Bank Transaction ID", ""))
        ident = normalize_text(entry.get("Resolution ID", ""))
        entry["Application ID"] = deduction_ids.get(ident) if ident.upper().startswith("DED-") else review_ids.get(key, "")
        entry["Result Version"] = version
        if replay_ids is not None:
            entry["Event"] = f"{entry.get('Event', '')} - carried forward"
    if ledger is not None and replay_ids is None:
        # A carry-forward replay never reaches the ledger (the ledger already
        # holds that allocation), and neither does an application already in
        # force: the ledger records each application once.
        # The ledger is recorded first, in one transaction: if it refuses (an
        # allocation would exceed what is still available), nothing is written.
        from ar_reconciliation.ledger import LedgerError

        summary_frame = pd.read_excel(result_path, sheet_name="Summary")
        run_rows = summary_frame.loc[summary_frame["Metric"].astype(str) == "Ledger Run ID", "Value"]
        entries = _ledger_entries([e for e in outcome.audit if e.get("Application ID", "") not in in_force], review_df)
        try:
            outcome.ledger_items = ledger.record_reviews(entries, run_id=str(run_rows.iloc[0]) if not run_rows.empty else "")
        except LedgerError as exc:
            outcome.ledger_error = str(exc)
            return outcome

    if outcome.log:
        log_df = pd.concat([log_df, pd.DataFrame(outcome.log)], ignore_index=True)
    records_df = _append_events(result_path, outcome.records)[APPROVAL_RECORDS_SHEET]
    audit_df = _read_sheet(result_path, AUDIT_TRAIL_SHEET, AUDIT_COLUMNS)
    for column in AUDIT_COLUMNS:
        if column not in audit_df.columns:
            audit_df[column] = ""
    audit_df = pd.concat([audit_df[AUDIT_COLUMNS], pd.DataFrame(outcome.audit, columns=AUDIT_COLUMNS)],
                         ignore_index=True)[AUDIT_COLUMNS]
    # The count on the Summary is cumulative: every receipt the AI path has
    # applied so far, not only the ones applied by this run.
    total_applied = int(
        result_updated["Match Method"].astype(object).fillna("").astype(str)
        .isin({"AI Approved Match", "AI Approved Resolution"}).sum()
    )
    sheets = {
        "Reconciled Open AR": ar_updated,
        "Processed Bank Receipts": result_updated,
        REVIEW_SHEET: review_df,
        REVIEW_LOG_SHEET: log_df,
        APPROVAL_RECORDS_SHEET: records_df,
        AUDIT_TRAIL_SHEET: audit_df,
    }
    if deductions_df is not None:
        sheets[DEDUCTIONS_SHEET] = deductions_df
    model_sheets = {name: pd.read_excel(result_path, sheet_name=name)
                    for name in ("Unmatched Bank Receipts", "Data Quality Checks") if _has_sheet(result_path, name)}
    sheets["Summary"] = _refresh_summary(
        pd.read_excel(result_path, sheet_name="Summary"), controls, {**model_sheets, **sheets},
        ar_updated, result_updated, total_applied,
    )
    if store is not None:
        sheets[DOCUMENTS_SHEET] = documents_frame(store)
    _write_sheets(result_path, sheets)
    return outcome


def replay_effective_applications(result_path: Path, evidence_dir: Path | None = None) -> dict[str, int]:
    """
    After a re-run of the same batch, re-apply the applications already in force.

    The engine recomputes every allocation from the source files, so without
    this the new result would show the invoices open again while the audit
    trail says they were applied.  Each application in force (same batch,
    same approved proposal, Application ID) is re-applied once and recorded
    as *carried forward*; one that no longer matches the current proposal is
    not re-applied and is listed as not carried forward, for re-review.
    """
    from ar_reconciliation.agent.authorization import effective_applications, read_events
    from ar_reconciliation.core.approvals import read_batch_id

    path = Path(result_path)
    batch = read_batch_id(path)
    in_force = effective_applications(read_events(path), batch)
    if not in_force:
        return {"carried": 0, "not_carried": 0}
    review_df = _read_sheet(path, REVIEW_SHEET, [REVIEW_BANK_TXN_COL, REVIEW_APPROVAL_COL])
    from ar_reconciliation.agent.deductions import DEDUCTIONS_SHEET

    deductions_df = _read_sheet(path, DEDUCTIONS_SHEET, []) if _has_sheet(path, DEDUCTIONS_SHEET) else None
    review_ids, deduction_ids = _application_ids(review_df, deductions_df, batch)
    replayable = set(in_force) & (set(review_ids.values()) | set(deduction_ids.values()))
    outcome = apply_decisions(path, evidence_dir=evidence_dir, replay_ids=replayable) if replayable else None
    not_carried = [app for app in in_force if app not in replayable]
    if not_carried:
        from ar_reconciliation.agent.authorization import read_result_version

        version = read_result_version(path)
        events = [{
            "Event Type": "Carry Forward", "Batch ID": batch, "Result Version": version, "Application ID": app,
            "Bank Transaction ID": in_force[app]["Bank Transaction ID"], "Resolution ID": in_force[app]["Resolution ID"],
            "Decision": "", "Outcome": "Not carried forward",
            "Detail": "The current proposal differs from the applied one; re-review before it can be applied again.",
            "Processed At": pd.Timestamp.utcnow().isoformat(),
        } for app in not_carried]
        _write_sheets(path, _append_events(path, events))
    carried = 0 if outcome is None else sum(1 for r in outcome.records if r.get("Outcome") == "Carried forward")
    return {"carried": carried, "not_carried": len(not_carried)}
