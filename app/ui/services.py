"""
Backend adapter: the only place the UI talks to the reconciliation services.

No financial logic lives here.  Every figure, status and rule result comes
from the existing backend: the engine (`run_reconciliation`), the report
model (`reporting.build_report_model`), the agent context and policy
decision (`agent.context.build_context`, `agent.policy.evaluate_policy`), the
exception workflow (`agent.workflow`) and the document store.

Caching: the report model and per-transaction details are cached by the
workbook's modification time.  Any action that changes the workbook (a run,
an analysis, a decision, an application) changes that time, so a cached
balance or approval status can never outlive the data it came from.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from ar_reconciliation.agent.context import build_context
from ar_reconciliation.agent.policy import PolicyDecision, evaluate_policy
from ar_reconciliation.agent.workflow import apply_decisions, record_decision, run_analysis
from ar_reconciliation.config import AR_FILE, BANK_FILE, BANK_SHEET, AR_SHEET, load_env
from ar_reconciliation.core.primitives import normalize_key, normalize_text
from ar_reconciliation.evidence import DocumentRejected, DocumentStore, evidence_for_receipt, extract_document
from ar_reconciliation.reporting import build_report_model, load_config
from ar_reconciliation.services import run_reconciliation
from ar_reconciliation.services.reconciliation import AR_REQUIRED_COLUMNS, BANK_REQUIRED_COLUMNS

from app.ui import state

FRIENDLY_ERROR = "The operation could not be completed. Check the input files and try again."


# ---------------------------------------------------------------------------
# Data import
# ---------------------------------------------------------------------------

@dataclass
class FileCheck:
    role: str
    name: str
    size: int
    records: int = 0
    status: str = "Not Validated"
    missing: list[str] = field(default_factory=list)
    duplicates: int = 0
    issues: list[str] = field(default_factory=list)
    currencies: dict[str, int] = field(default_factory=dict)
    customers: int = 0
    preview: pd.DataFrame = field(default_factory=pd.DataFrame)

    @property
    def ok(self) -> bool:
        return self.status == "Valid"


def check_source(role: str, name: str, data: bytes) -> FileCheck:
    """Validate a bank or AR workbook against the engine's required columns."""
    check = FileCheck(role=role, name=name, size=len(data))
    sheet = BANK_SHEET if role == "Bank Statement" else AR_SHEET
    required = BANK_REQUIRED_COLUMNS if role == "Bank Statement" else AR_REQUIRED_COLUMNS
    try:
        frame = pd.read_excel(io.BytesIO(data), sheet_name=sheet)
    except ValueError:
        check.status = "Invalid"
        check.issues.append(f"The workbook has no sheet named '{sheet}'.")
        return check
    except Exception:
        check.status = "Invalid"
        check.issues.append("The file could not be read as an Excel workbook (.xlsx).")
        return check
    check.records = len(frame)
    check.missing = [c for c in required if c not in frame.columns]
    key = "Bank Transaction ID" if role == "Bank Statement" else "Invoice Number"
    if key in frame.columns:
        keys = frame[key].astype(object).fillna("").astype(str).str.strip()
        check.duplicates = int(keys[keys != ""].duplicated(keep=False).sum())
        if check.duplicates:
            check.issues.append(f"{check.duplicates} rows share a {key}; they will be held out of matching.")
        blank = int((keys == "").sum() + frame[key].isna().sum())
        if blank:
            check.issues.append(f"{blank} rows have no {key}.")
    if "Currency" in frame.columns:
        check.currencies = {str(k): int(v) for k, v in frame["Currency"].astype(object).fillna("").astype(str).value_counts().items()}
    if "ERP Customer ID" in frame.columns:
        check.customers = int(frame["ERP Customer ID"].nunique())
        missing_ids = int(frame["ERP Customer ID"].isna().sum())
        if missing_ids:
            check.issues.append(f"{missing_ids} rows have no ERP Customer ID.")
    check.preview = frame.head(50)
    check.status = "Invalid" if check.missing else ("Valid with Warnings" if check.issues else "Valid")
    if check.status == "Valid with Warnings":
        check.status = "Valid"  # warnings do not block a run; they are listed
    return check


#: The two data sources offered in Data Import.
UPLOAD_SOURCE, DEMO_SOURCE = "Upload My Files", "Use Demo Data"
DATA_SOURCES = (UPLOAD_SOURCE, DEMO_SOURCE)
STRUCTURED_KINDS = ("Customer Master", "Contract Schedule", "Remittance Advice", "Payment Settlement")
_STRUCTURED_KEYWORD = {"Customer Master": "customer_master", "Contract Schedule": "contracts",
                       "Remittance Advice": "remittances", "Payment Settlement": "settlements"}


def enriched_demo_files() -> dict[str, tuple[str, bytes]]:
    from ar_reconciliation.config import SAMPLE_DIR

    demo = SAMPLE_DIR / "enriched"
    names = {"Customer Master": "customer_master.csv", "Contract Schedule": "contract_schedule.csv",
             "Remittance Advice": "remittance_advice.csv"}
    return {k: (v, (demo / v).read_bytes()) for k, v in names.items()}


def check_structured(kind: str, name: str, data: bytes):
    """Validate one structured input with the engine's own loader."""
    from ar_reconciliation.enrichment import load_inputs

    keyword = _STRUCTURED_KEYWORD[kind]
    inputs = load_inputs(**{keyword: data}, labels={kind: name})
    return inputs.sources[0] if inputs.sources else {}, inputs.issues


@dataclass
class StructuredCheck:
    kind: str
    name: str
    rows: int = 0
    used: int = 0
    status: str = "Invalid"
    issues: list[dict] = field(default_factory=list)
    frame: pd.DataFrame = field(default_factory=pd.DataFrame)


@st.cache_data(show_spinner=False, max_entries=16)
def structured_detail(kind: str, name: str, data: bytes) -> StructuredCheck:
    """Validate one structured input with the engine's loader and keep the rows it will use."""
    from ar_reconciliation.enrichment import load_inputs

    keyword = _STRUCTURED_KEYWORD[kind]
    inputs = load_inputs(**{keyword: data}, labels={kind: name})
    source = inputs.sources[0] if inputs.sources else {}
    frame = {"customer_master": inputs.customers, "contracts": inputs.contracts,
             "remittances": inputs.remittances, "settlements": inputs.settlements}[keyword]
    frame = frame.drop(columns=[c for c in frame.columns if str(c).endswith("_cents")]) if frame is not None else pd.DataFrame()
    return StructuredCheck(kind, name, int(source.get("Rows", 0)), int(source.get("Rows Used", 0)),
                           source.get("Status", "Invalid"), list(inputs.issues), frame)


@st.cache_data(show_spinner=False, max_entries=8)
def import_scope(bank: bytes | None, ar: bytes | None) -> dict[str, Any]:
    """What the files cover: receipt period, bank accounts, business units, currencies (read-only facts)."""
    from ar_reconciliation.reporting.scope import batch_scope

    scope: dict[str, Any] = {"period": None, "accounts": [], "units": [], "currencies": {},
                             "ar_as_of": None, "ar_as_of_basis": "", "warnings": []}
    bank_frame = ar_frame = None
    if bank:
        try:
            frame = bank_frame = pd.read_excel(io.BytesIO(bank), sheet_name=BANK_SHEET)
            if "Value Date" in frame.columns:
                dates = pd.to_datetime(frame["Value Date"], errors="coerce").dropna()
                if not dates.empty:
                    scope["period"] = (dates.min().date(), dates.max().date())
            if "Bank Account" in frame.columns:
                scope["accounts"] = sorted(frame["Bank Account"].dropna().astype(str).unique())
            if "Currency" in frame.columns:
                scope["currencies"] = {str(k): int(v) for k, v in frame["Currency"].dropna().astype(str).value_counts().items()}
        except Exception:  # noqa: BLE001 - the file check reports unreadable files
            pass
    if ar:
        try:
            frame = ar_frame = pd.read_excel(io.BytesIO(ar), sheet_name=AR_SHEET)
            if "Business Unit" in frame.columns:
                scope["units"] = sorted(frame["Business Unit"].dropna().astype(str).unique())
        except Exception:  # noqa: BLE001
            pass
    if bank_frame is not None or ar_frame is not None:
        checked = batch_scope(bank_frame, ar_frame)
        scope.update(ar_as_of=checked.ar_as_of, ar_as_of_basis=checked.ar_as_of_basis, warnings=checked.warnings)
    return scope


def mailbox_summary() -> tuple[int, str]:
    """Emails in the session's document store and the last sync time (UTC, ISO), if any."""
    import json

    doc_store = store()
    emails = sum(1 for d in doc_store.documents() if d.kind == "email")
    state_file = doc_store.root / "mail_state.json"
    last = ""
    if state_file.exists():
        try:
            last = json.loads(state_file.read_text(encoding="utf-8")).get("last_sync", "")
        except ValueError:
            last = ""
    return emails, last


def run(bank: tuple[str, bytes] | None, ar: tuple[str, bytes] | None, source: str,
        structured: dict[str, tuple[str, bytes]] | None = None) -> tuple[bool, str]:
    """Run the deterministic engine once into the session workspace."""
    if st.session_state.get("busy"):
        return False, "A reconciliation is already running."
    st.session_state.busy = True
    try:
        demo = source == DEMO_SOURCE
        if demo:
            bank_path, ar_path = BANK_FILE, AR_FILE
            structured = enriched_demo_files()
        else:
            bank_path = state.workspace() / "bank_upload.xlsx"
            ar_path = state.workspace() / "ar_upload.xlsx"
            bank_path.write_bytes(bank[1])
            ar_path.write_bytes(ar[1])
        inputs = None
        if structured:
            from ar_reconciliation.enrichment import load_inputs

            inputs = load_inputs(**{_STRUCTURED_KEYWORD[k]: v[1] for k, v in structured.items()},
                                 labels={k: v[0] for k, v in structured.items()})
        # One run on every validated input: the structured data is applied
        # before matching; there is no separate bank + AR-only run.  The run
        # goes through the business ledger, so what earlier runs allocated is
        # reserved and only the remainder is matched.
        from ar_reconciliation.services.lifecycle import new_run

        result = new_run(bank_path, ar_path, state.result_path(), ledger(), erp(), inputs)
        info = {
            "source": "Demo Data" if demo else
                      "Uploaded Files" + (" + structured inputs" if structured else ""),
            "bank_file": BANK_FILE.name if demo else bank[0],
            "ar_file": AR_FILE.name if demo else ar[0],
            "structured": ", ".join(f"{k}: {v[0]}" for k, v in (structured or {}).items()) or "None",
            "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "controls_balanced": result.controls.balanced if result.controls else None,
        }
        latest = ledger().latest_run() or {}
        info["ledger_run_id"] = latest.get("run_id", "")
        info["run_type"] = latest.get("run_type", "NEW")
        _archive_run(info["ledger_run_id"])
        st.session_state.run = info
        clear_run_scoped_state()
        st.session_state.selected_txn = None
        st.session_state.run_history = st.session_state.run_history + [info]
        state.save_run(info)
        if demo:  # the demo pack includes a synthetic mailbox; syncing is incremental and idempotent
            sync_mail("local")
        mail = link_mail_after_run(structured)
        return True, "Reconciliation completed." + (f" {mail}" if mail else "")
    except ValueError as exc:
        message = str(exc)
        if "missing required columns" in message:
            return False, message.split("\n")[0]
        if "do not balance" in message:
            return False, "Financial controls did not balance. The results were not finalized; review the diagnostic file."
        return False, FRIENDLY_ERROR
    except Exception:
        return False, FRIENDLY_ERROR
    finally:
        st.session_state.busy = False


# ---------------------------------------------------------------------------
# Report model and details (cached on the workbook's modification time)
# ---------------------------------------------------------------------------

def _mtime() -> float:
    path = state.result_path()
    return path.stat().st_mtime if path.exists() else 0.0


@st.cache_data(show_spinner=False, max_entries=8)
def _sheets(path: str, mtime: float) -> dict[str, pd.DataFrame]:
    excel = pd.ExcelFile(path)
    names = ["Processed Bank Receipts", "Reconciled Open AR", "Unmatched Bank Receipts", "AI Exception Review",
             "AI Exception Log", "Approval Records", "Audit Trail", "Data Quality Checks", "Summary",
             "Supporting Documents", "Extracted Evidence", "Proposed Deductions", "Data Sources & Enrichment"]
    return {n: pd.read_excel(excel, n) for n in names if n in excel.sheet_names}


def sheets() -> dict[str, pd.DataFrame]:
    return _sheets(str(state.result_path()), _mtime())


@st.cache_resource(show_spinner=False, max_entries=8)
def _model(path: str, mtime: float):
    return build_report_model(_sheets(path, mtime), load_config())


def model():
    """The backend report model: every KPI, status and control comes from it."""
    return _model(str(state.result_path()), _mtime())


def run_label() -> str:
    """
    The current run's identity for display.

    ``model().run_id`` is a fingerprint of the input receipts, so every rerun
    on the same files has the same one; the business-ledger run ID is unique
    per run.  Both are shown so two runs of the same data cannot be confused.
    """
    run = st.session_state.get("run") or {}
    ledger_run = str(run.get("ledger_run_id") or "")
    fingerprint = model().run_id
    return f"{ledger_run} (data {fingerprint})" if ledger_run else fingerprint


# ---------------------------------------------------------------------------
# Excel package: report sheets are generated on demand, not on every write
# ---------------------------------------------------------------------------

@st.cache_data(show_spinner=False, max_entries=8)
def _report_current(path: str, mtime: float) -> bool:
    from ar_reconciliation.io.report_state import report_is_current

    return report_is_current(Path(path))


def report_current() -> bool:
    """True when the workbook's report sheets were generated after its last data change."""
    path = state.result_path()
    return path.exists() and _report_current(str(path), _mtime())


def prepare_report() -> tuple[bool, str]:
    """Generate the report sheets from the current data (atomic; the data is never touched)."""
    if st.session_state.get("busy"):
        return False, "Another operation is running. Try again when it finishes."
    from ar_reconciliation.io.report_state import ReportConflictError, ensure_report

    st.session_state.busy = True
    try:
        ensure_report(state.result_path())
        return True, "Excel package generated from the latest data."
    except ReportConflictError as exc:
        return False, str(exc)
    except Exception as exc:  # the workbook is left as it was, still marked out of date
        return False, f"The Excel package could not be generated ({type(exc).__name__}); the data is unchanged."
    finally:
        st.session_state.busy = False


def store() -> DocumentStore:
    return DocumentStore(state.evidence_dir())


@dataclass
class TransactionDetail:
    txn: str
    bank: pd.Series
    unmatched: pd.Series | None
    review: pd.Series | None
    context: Any
    policy: PolicyDecision
    evidence: Any
    applied_invoices: pd.DataFrame
    customer_open_ar: pd.DataFrame
    log: pd.DataFrame
    status_row: pd.Series | None


@st.cache_resource(show_spinner=False, max_entries=256)
def _detail(path: str, mtime: float, evidence_mtime: float, txn: str) -> TransactionDetail:
    data = _sheets(path, mtime)
    bank = data["Processed Bank Receipts"]
    ar = data["Reconciled Open AR"]
    key = normalize_key(txn)
    bank_row = bank.loc[bank["Bank Transaction ID"].apply(normalize_key) == key].iloc[0]
    unmatched = data.get("Unmatched Bank Receipts", pd.DataFrame())
    u_rows = unmatched.loc[unmatched["Bank Transaction ID"].apply(normalize_key) == key] if not unmatched.empty else unmatched
    review = data.get("AI Exception Review", pd.DataFrame())
    r_rows = review.loc[review["Bank Transaction ID"].apply(normalize_key) == key] if not review.empty else review
    review_row = r_rows.iloc[0] if len(r_rows) else None
    unmatched_row = u_rows.iloc[0] if len(u_rows) else bank_row

    doc_store = DocumentStore(state.evidence_dir())
    evidence = evidence_for_receipt(doc_store, txn, normalize_text(bank_row.get("Currency", "")))
    context = build_context(bank_row, unmatched_row, ar, set(),
                            evidence=evidence if evidence.has_documents else None)
    applied_cents = 0
    try:
        from ar_reconciliation.core.primitives import money_to_cents
        applied_cents = money_to_cents(bank_row.get("AR Applied Amount Total", 0))
    except Exception:
        pass
    policy = evaluate_policy(
        context, review_row,
        resolution_status=normalize_text(review_row.get("Validation Result")) if review_row is not None else "",
        evidence_sufficiency=normalize_text(review_row.get("Evidence Sufficiency")) if review_row is not None else "",
        already_applied=applied_cents > 0,
        approval_recorded=review_row is not None and normalize_text(review_row.get("Approval")).upper() == "APPROVE",
    )
    matched = ar["Matched Bank Transaction ID"].astype(object).fillna("").astype(str).str.upper().str.contains(key, regex=False, na=False)
    customer_key = normalize_key(bank_row.get("ERP Customer ID", ""))
    customer_ar = ar.loc[ar["ERP Customer ID"].apply(normalize_key) == customer_key] if customer_key else ar.iloc[0:0]
    log = data.get("AI Exception Log", pd.DataFrame())
    log = log.loc[log["Bank Transaction ID"].apply(normalize_key) == key] if not log.empty else log
    statuses = _model(path, mtime).statuses
    s_rows = statuses.loc[statuses["key"] == key]
    return TransactionDetail(txn, bank_row, u_rows.iloc[0] if len(u_rows) else None, review_row, context, policy,
                             evidence, ar.loc[matched], customer_ar, log, s_rows.iloc[0] if len(s_rows) else None)


def _evidence_mtime() -> float:
    manifest = state.evidence_dir() / "manifest.json"
    return manifest.stat().st_mtime if manifest.exists() else 0.0


def detail(txn: str) -> TransactionDetail:
    return _detail(str(state.result_path()), _mtime(), _evidence_mtime(), txn)


@st.cache_resource(show_spinner=False, max_entries=8)
def _policies(path: str, mtime: float, evidence_mtime: float) -> dict[str, PolicyDecision]:
    """The policy decision for every receipt that needs attention."""
    exceptions = _model(path, mtime).exceptions
    result = {}
    if exceptions.empty:
        return result
    for txn in exceptions["Bank Receipt ID"].astype(object).fillna("").astype(str):
        try:
            result[txn] = _detail(path, mtime, evidence_mtime, txn).policy
        except Exception:
            continue
    return result


def policies() -> dict[str, PolicyDecision]:
    return _policies(str(state.result_path()), _mtime(), _evidence_mtime())


def ai_source(analysed_by: str) -> str:
    """Name the analysis that actually produced a recommendation."""
    text = normalize_text(analysed_by)
    if not text:
        return "Not Analyzed"
    if "fallback" in text.lower():
        return "Deterministic Fallback (LLM Unavailable)"
    if text.startswith("LLM"):
        return "LLM Investigation"
    return "Deterministic Analysis"


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def llm_status() -> tuple[bool, str]:
    load_env()
    if os.environ.get("OPENAI_API_KEY"):
        return True, "Configured"
    return False, "Not Configured"


def analyze(transaction_ids: list[str] | None = None) -> tuple[bool, str]:
    if st.session_state.get("busy"):
        return False, "Another operation is running."
    st.session_state.busy = True
    try:
        backend = "llm" if st.session_state.get("use_llm") and llm_status()[0] else "rules"
        options = {"model": os.environ.get("AR_AGENT_MODEL", "gpt-4o")} if backend == "llm" else {}
        outcome = run_analysis(state.result_path(), backend_name=backend, evidence_dir=state.evidence_dir(),
                               transaction_ids=transaction_ids or None, **options)
        errors = 0
        if not outcome.log_df.empty:
            errors = int((outcome.log_df["Outcome"] == "Model Error").sum())
        analysed = len(outcome.review_df) if transaction_ids else len(outcome.review_df)
        if transaction_ids:
            keys = {normalize_key(t) for t in transaction_ids}
            analysed = int(outcome.review_df["Bank Transaction ID"].apply(normalize_key).isin(keys).sum())
        message = f"Investigation completed for {analysed} receipt(s)."
        if errors:
            message += f" {errors} fell back to deterministic analysis because the LLM was unavailable."
        return True, message
    except Exception:
        return False, "The investigation could not be completed."
    finally:
        st.session_state.busy = False


def decide(txn: str, decision: str, notes: str) -> tuple[bool, str]:
    reviewer = normalize_text(st.session_state.get("reviewer"))
    if not reviewer:
        return False, "Enter your name and role in Settings before recording a decision."
    if decision == "APPROVE" and not detail(txn).policy.execution_allowed:
        return False, "Approval is not available: the financial policy does not allow this proposal."
    try:
        # The role is checked again in the service layer (maker-checker).
        record_decision(state.result_path(), txn, decision, reviewer, notes, role=st.session_state.get("role", "AR Analyst"))
        return True, "Decision saved and added to the approval history."
    except ValueError as exc:
        return False, str(exc)


def apply_approved(scope: list[str] | None = None) -> tuple[bool, str, Any]:
    """
    Apply approved decisions for exactly ``scope`` (Bank Transaction IDs).

    The detail page passes the one receipt on screen; the batch action passes
    the IDs it previewed.  ``None`` is not used by the UI.
    """
    if st.session_state.get("busy"):
        return False, "Another operation is running.", None
    if scope is not None and not scope:
        return False, "Nothing in scope to apply.", None
    st.session_state.busy = True
    try:
        outcome = apply_decisions(state.result_path(), evidence_dir=state.evidence_dir(),
                                  reviewer=st.session_state.get("reviewer", ""), scope=scope,
                                  ledger=ledger())
        if outcome.failed_path is not None:
            return False, "A financial control did not balance. Nothing was applied.", outcome
        if outcome.ledger_error:
            return False, f"The business ledger refused the application; nothing was written. {outcome.ledger_error}", outcome
        return True, (f"{outcome.applied_count} receipt(s) applied in scope ({len(scope or [])} targeted); "
                      f"{outcome.rejected_count} rejected by validation; "
                      f"{outcome.ledger_items} allocation(s) confirmed in the ledger."), outcome
    except Exception:
        return False, "The approved resolutions could not be applied.", None
    finally:
        st.session_state.busy = False


def apply_preview() -> pd.DataFrame:
    from ar_reconciliation.agent.workflow import approved_preview

    return approved_preview(state.result_path())


def add_documents(files: list[tuple[str, bytes]], txns: list[str]) -> list[tuple[str, str, str]]:
    """Store uploads; returns (file, outcome, detail) per file."""
    results = []
    doc_store = store()
    for name, data in files:
        try:
            document, created = doc_store.add_bytes(data, name, txns, uploaded_by=st.session_state.get("reviewer", ""))
            extracted = extract_document(doc_store, document.doc_id)
            results.append((name, "Stored" if created else "Already stored - links updated",
                            f"{document.doc_id}; parsing: {extracted.status}"))
        except DocumentRejected as exc:
            results.append((name, "Rejected", str(exc)))
    return results


def document_rows() -> pd.DataFrame:
    """Every stored document with its lifecycle stages."""
    doc_store = store()
    review = sheets().get("AI Exception Review", pd.DataFrame()) if state.has_run() else pd.DataFrame()
    cited = " ".join(review["Evidence Citations"].astype(object).fillna("").astype(str)) if "Evidence Citations" in review.columns else ""
    used = " ".join(review["Supporting Documents"].astype(object).fillna("").astype(str)) if "Supporting Documents" in review.columns else ""
    rows = []
    for d in doc_store.documents():
        extracted = extract_document(doc_store, d.doc_id)
        if d.doc_id in cited:
            stage = "Used in Investigation"
        elif d.doc_id in used:
            stage = "Retrieved for Investigation"
        elif d.linked_txns:
            stage = "Linked"
        elif extracted.status == "Parsed":
            stage = "Parsed"
        else:
            stage = "Uploaded"
        rows.append({
            "Document ID": d.doc_id, "Document Name": d.filename, "Document Type": {"pdf": "PDF", "email": "Email", "text": "Text", "spreadsheet": "Spreadsheet"}.get(d.kind, d.kind),
            "File Size (KB)": round(d.size_bytes / 1024, 1), "Uploaded At": d.uploaded_at[:19].replace("T", " "),
            "Linked Transactions": ", ".join(d.linked_txns) or "Not Linked",
            "Parsing Status": extracted.status, "Facts Extracted": len(extracted.facts),
            "Evidence Status": stage, "Integrity": "Verified" if doc_store.verify(d.doc_id) else "Hash Mismatch",
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Deductions and mailbox
# ---------------------------------------------------------------------------

def decide_deduction(deduction_id: str, decision: str, notes: str = "") -> tuple[bool, str]:
    from ar_reconciliation.agent.deductions import record_deduction_decision

    reviewer = normalize_text(st.session_state.get("reviewer"))
    if not reviewer:
        return False, "Enter your name and role in Settings before recording a decision."
    try:
        record_deduction_decision(state.result_path(), deduction_id, decision, reviewer, notes,
                                  role=st.session_state.get("role", "AR Analyst"))
        return True, "Decision saved and added to the approval history."
    except ValueError as exc:
        return False, str(exc)


def gmail_status() -> tuple[bool, str]:
    """Gmail is usable only with the optional libraries and a client secret file."""
    try:
        import googleapiclient  # noqa: F401
        import google_auth_oauthlib  # noqa: F401
    except ImportError:
        return False, "Not Configured (optional Google client libraries are not installed)"
    secret = os.environ.get("AR_GMAIL_CLIENT_SECRET", "client_secret.json")
    if not Path(secret).exists():
        return False, "Not Configured (no OAuth client secret file)"
    return True, "Ready (read-only, gmail.readonly)"


def sync_mail(source_kind: str) -> tuple[bool, str, pd.DataFrame]:
    from ar_reconciliation.config import SAMPLE_DIR
    from ar_reconciliation.enrichment import load_inputs
    from ar_reconciliation.evidence.mail import (
        GmailSource,
        LocalMailboxSource,
        email_payment_records,
        link_email_records,
        sync_mailbox,
    )

    doc_store = store()
    try:
        source = (LocalMailboxSource(SAMPLE_DIR / "enriched" / "mailbox") if source_kind == "local"
                  else GmailSource(token_path=state.evidence_dir() / "gmail_token.json"))
        outcome = sync_mailbox(source, doc_store)
    except Exception as exc:  # noqa: BLE001 - shown as a plain message
        return False, f"Mailbox sync failed: {type(exc).__name__}.", pd.DataFrame()
    customers = load_inputs(customer_master=SAMPLE_DIR / "enriched" / "customer_master.csv").customers \
        if source_kind == "local" else None
    records = email_payment_records(doc_store, customers)
    if state.has_run() and not records.empty:
        records = link_email_records(doc_store, records, sheets()["Processed Bank Receipts"])
    message = (f"{outcome.source}: {outcome.fetched} fetched, {outcome.new_documents} new, "
               f"{outcome.duplicates} duplicate(s) skipped. Email facts are evidence for review and AI only.")
    st.session_state.mail_records = records
    return True, message, records


# ---------------------------------------------------------------------------
# Management Attention drill-down (structured scope, never parsed from text)
# ---------------------------------------------------------------------------

#: Session keys that belong to one run: drill-down scope, table selections and
#: the workbench filters.  Cleared when a new run is loaded.
RUN_SCOPED_KEYS = ("wb_drill", "wb_filters", "queue_order", "attention_table", "wb_table", "wb_search",
                   "wb_currency", "wb_category", "wb_priority", "wb_evidence", "wb_review", "wb_validation", "wb_ai",
                   "wb_resolved")


def clear_run_scoped_state() -> None:
    for key in RUN_SCOPED_KEYS:
        if key in st.session_state:
            del st.session_state[key]
    st.session_state.wb_filters = {}
    st.session_state.queue_order = []


def current_run_marker() -> str:
    """Identifies the loaded run: the batch ID plus the run time (a re-run of the same files is a new run)."""
    model_ = model()
    run = st.session_state.get("run") or {}
    return f"{model_.metadata and dict(model_.metadata).get('Batch ID', '')}|{run.get('ran_at', '')}"


def drill_scope(item: pd.Series) -> dict[str, Any]:
    """The complete, structured scope of one attention item for the workbench."""
    return {
        "rule": item["Rule Key"], "issue": item["Issue"], "entity_type": item["Entity Type"],
        "ids": list(item["Entity IDs"]), "amounts": list(item["Entity Amounts"]),
        "currency": item["Currency"], "batch": item["Batch ID"], "exposure_cents": item["Financial Exposure"],
        "basis": item["Exposure Basis"], "run_marker": current_run_marker(),
    }


def invoice_detail(invoice_ids: list[str], currency: str) -> pd.DataFrame:
    """Invoices of an invoice-based attention item: exact invoice numbers, the item's currency, outstanding balances."""
    detail = model().aging_detail
    wanted = {str(i) for i in invoice_ids}
    if detail.empty:
        return pd.DataFrame(columns=["_remaining_cents"])
    rows = detail[detail["Invoice Number"].astype(str).isin(wanted) & (detail["Currency"] == currency)].copy()
    rows["_remaining_cents"] = rows["remaining"].astype("int64")
    rows["Outstanding Balance"] = rows["remaining"] / 100
    return rows[["Invoice Number", "Customer Name", "ERP Customer ID", "Currency", "Due Date", "Days Past Due",
                 "Aging Bucket", "Outstanding Balance", "Disputed / On Hold", "_remaining_cents"]] \
        .sort_values("_remaining_cents", ascending=False)


def overall_exposure() -> pd.DataFrame:
    from ar_reconciliation.reporting.attention import overall_exposure as _overall

    return _overall(model().attention)


# ---------------------------------------------------------------------------
# Business ledger, mock ERP and rules (continuous reconciliation)
# ---------------------------------------------------------------------------

def ledger():
    """The workspace's business ledger (SQLite); opened per call, nothing cached."""
    from ar_reconciliation.ledger import Ledger

    return Ledger(state.workspace() / "ledger.db")


def erp():
    """The workspace's mock ERP (SQLite, its own file)."""
    from ar_reconciliation.erp import MockERP

    return MockERP(state.workspace() / "mock_erp.db")


def _archive_run(run_id: str) -> None:
    """Keep a copy of every run's workbook (Run History); the current one stays in place."""
    import shutil

    if run_id and state.result_path().exists():
        target = state.workspace() / "runs" / f"{run_id}.xlsx"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(state.result_path(), target)


def reprocess_run() -> tuple[bool, str]:
    """Reprocess Exceptions: unresolved remainder against the ERP's current open AR."""
    from ar_reconciliation.services.lifecycle import reprocess

    if st.session_state.get("busy"):
        return False, "Another operation is running."
    st.session_state.busy = True
    try:
        result = reprocess(state.result_path(), ledger(), erp(), state.workspace())
        latest = ledger().latest_run() or {}
        _archive_run(latest.get("run_id", ""))
        info = dict(st.session_state.run or {})
        info.update({"ledger_run_id": latest.get("run_id", ""), "run_type": "REPROCESS",
                     "ran_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                     "controls_balanced": result.controls.balanced if result.controls else None})
        info.setdefault("source", "Reprocess")
        st.session_state.run = info
        clear_run_scoped_state()  # a reprocess is a new run: drop the old drill-down and selections
        state.save_run(info)
        return True, (f"Reprocessed: {result.matched_receipt_count} receipts matched on their remaining balance; "
                      f"{result.unmatched_count} still need review.")
    except ValueError as exc:
        return False, str(exc).split("\n")[0]
    except Exception:
        return False, FRIENDLY_ERROR
    finally:
        st.session_state.busy = False


def ledger_receipts() -> pd.DataFrame:
    led = ledger()
    led.refresh_ready()
    rows = led.receipt_rows()
    columns = {"receipt_id": "Bank Receipt ID", "currency": "Currency", "gross": "Gross Payment", "net": "Net Settlement",
               "fee": "Fee Stated", "fee_recognized": "Fee Recognised", "eligible": "Eligible for AR",
               "confirmed": "Confirmed Not Posted", "posted": "Posted", "available": "Available to Allocate",
               "unexplained": "Unexplained Difference", "proposed": "Proposed (Not Reserved)",
               "matching_status": "Ledger Matching Status", "posting_status": "Posting Status"}
    frame = pd.DataFrame(rows)
    if frame.empty:
        return pd.DataFrame(columns=list(columns.values()))
    frame = frame.rename(columns=columns)[list(columns.values())]
    for column in ("Gross Payment", "Net Settlement", "Fee Stated", "Fee Recognised", "Eligible for AR",
                   "Confirmed Not Posted", "Posted", "Available to Allocate", "Unexplained Difference",
                   "Proposed (Not Reserved)"):
        frame[column] = frame[column] / 100
    return frame


def ledger_allocations(txn: str | None = None, statuses: list[str] | None = None) -> pd.DataFrame:
    frame = pd.DataFrame(ledger().allocations(txn, statuses))
    if frame.empty:
        return frame
    frame["Amount"] = frame["amount_cents"] / 100
    return frame.rename(columns={"allocation_id": "Allocation ID", "receipt_id": "Receipt", "invoice_id": "Invoice",
                                 "kind": "Kind", "currency": "Currency", "status": "Status", "source": "Source",
                                 "method": "Method", "reviewer": "Reviewer", "reviewed_at": "Reviewed At",
                                 "reason": "Reason", "original_proposal": "Original Proposal", "run_id": "Run",
                                 "posting_key": "Posting Key"})


def ar_invoices() -> pd.DataFrame:
    """
    The AR Invoice View: the Reconciled Open AR sheet (this run, projected)
    joined with the business ledger's allocations by invoice (all runs, by
    lifecycle stage).  No matching or recalculation - the same data as the
    bank view, grouped by invoice.  Amount columns are integer cents.
    """
    from ar_reconciliation.reporting.invoices import invoice_view

    ar = sheets().get("Reconciled Open AR", pd.DataFrame())
    allocations = pd.DataFrame(ledger().allocations())
    return invoice_view(ar, model().aging_detail, allocations)


_POSTING_LINE_COLUMNS = {
    "batch_id": "Batch", "status": "Line Status", "erp_reference": "ERP Reference", "attempts": "Attempts",
    "receipt_id": "Receipt", "kind": "Kind", "currency": "Currency", "amount_cents": "Amount",
    "posting_key": "Posting Key", "updated_at": "Updated At",
}


def invoice_trace(invoice: str, receipts: list[str]) -> dict[str, pd.DataFrame]:
    """Audit trail of one invoice: ledger allocations, ERP posting lines and the receipts' approval records."""
    key = normalize_text(invoice).upper()  # the ledger's identity format (ledger.store._key)
    allocations = ledger_allocations()
    if not allocations.empty:
        allocations = allocations[(allocations["Invoice"].astype(str).str.upper() == key)
                                  & (allocations["Kind"] != "FEE")]
    postings = pd.DataFrame(ledger().invoice_posting_lines(key), columns=list(_POSTING_LINE_COLUMNS))
    postings["amount_cents"] = postings["amount_cents"] / 100.0
    postings = postings.rename(columns=_POSTING_LINE_COLUMNS)
    records = sheets().get("Approval Records", pd.DataFrame())
    wanted = {normalize_key(r) for r in receipts}
    if not records.empty and "Bank Transaction ID" in records:
        records = records[records["Bank Transaction ID"].apply(normalize_key).isin(wanted)]
    return {"allocations": allocations, "postings": postings, "approvals": records}


def confirm_receipt(txn: str, reason: str) -> tuple[bool, str]:
    from ar_reconciliation.ledger import LedgerError

    reviewer = normalize_text(st.session_state.get("reviewer"))
    if not reviewer:
        return False, "Enter your name as reviewer in Settings first."
    try:
        from ar_reconciliation.ledger import AUTHORIZED_KINDS

        led = ledger()
        count = led.confirm_proposals(txn, reviewer, reason)
        held = [a for a in led.allocations(txn, ["PROPOSED"]) if a["kind"] in AUTHORIZED_KINDS]
        note = (f" {len(held)} discount/deduction proposal(s) stay pending: they need independent authorization "
                "and are applied through Apply Approved Decisions.") if held else ""
        return True, f"{count} proposed allocation(s) confirmed; they move to the posting queue once ready.{note}"
    except LedgerError as exc:
        return False, str(exc)


def withdraw_receipt(txn: str, reason: str) -> tuple[bool, str]:
    from ar_reconciliation.ledger import LedgerError

    reviewer = normalize_text(st.session_state.get("reviewer"))
    if not reviewer:
        return False, "Enter your name as reviewer in Settings first."
    try:
        count = ledger().cancel_unposted(txn, reviewer, reason)
        return True, f"{count} unposted allocation(s) withdrawn; the amount is available again. Posted ones are unchanged."
    except LedgerError as exc:
        return False, str(exc)


def posting_queue() -> pd.DataFrame:
    led = ledger()
    led.refresh_ready()
    return ledger_allocations(statuses=["READY_TO_POST", "POSTING_FAILED"])


def post_selected(allocation_ids: list[str]) -> tuple[bool, str]:
    from ar_reconciliation.ledger import LedgerError
    from ar_reconciliation.services.lifecycle import post

    user = normalize_text(st.session_state.get("reviewer"))
    if not user:
        return False, "Enter your name as reviewer in Settings before posting."
    if st.session_state.get("busy"):
        return False, "Another operation is running."
    st.session_state.busy = True
    try:
        batch_id, counts = post(ledger(), erp(), allocation_ids, user)
        return counts["failed"] == 0 and counts["unknown"] == 0, (
            f"Batch {batch_id}: {counts['posted']} posted, {counts['already_posted']} already posted (not repeated), "
            f"{counts['failed']} failed, {counts['unknown']} outcome unknown (use Sync with ERP).")
    except LedgerError as exc:
        return False, str(exc)
    finally:
        st.session_state.busy = False


def retry_batch(batch_id: str) -> tuple[bool, str]:
    from ar_reconciliation.services.lifecycle import retry

    counts = retry(ledger(), erp(), batch_id)
    return counts["failed"] == 0, f"Retry of {batch_id}: {counts['posted']} posted, {counts['failed']} still failed."


def sync_erp() -> tuple[bool, str]:
    from ar_reconciliation.services.lifecycle import sync

    fixed = sync(ledger(), erp())
    return True, f"{fixed} interrupted posting line(s) resolved from the ERP's records."


def rules_config() -> dict[str, Any]:
    from ar_reconciliation.rules.config import load_rules

    return load_rules()


def save_rules_config(rules: dict[str, Any]) -> tuple[bool, str]:
    from ar_reconciliation.rules.config import activate, save_rules

    author = normalize_text(st.session_state.get("reviewer"))
    if not author:
        return False, "Enter your name as reviewer in Settings before changing a policy."
    try:
        saved = save_rules(rules, author)
        activate(saved)
        return True, f"Saved as version {saved['version']}. New runs use it; past runs keep the version they used."
    except ValueError as exc:
        return False, str(exc)


def link_mail_after_run(structured: dict[str, tuple[str, bytes]] | None = None) -> str:
    """
    Associate payment emails already synced (possibly before this run) with the
    new run's receipts - no second sync.  Uses the existing, idempotent linking
    (exact payment reference, or a unique customer + amount + date).
    """
    from ar_reconciliation.evidence.mail import email_payment_records, link_email_records

    doc_store = store()
    emails = [d for d in doc_store.documents() if d.kind == "email"]
    if not emails:
        return ""
    customers = None
    try:
        from ar_reconciliation.config import SAMPLE_DIR
        from ar_reconciliation.enrichment import load_inputs

        if structured and "Customer Master" in structured:
            customers = load_inputs(customer_master=structured["Customer Master"][1]).customers
        elif (SAMPLE_DIR / "enriched" / "customer_master.csv").exists() and \
                st.session_state.get("data_source") == DEMO_SOURCE:
            customers = load_inputs(customer_master=SAMPLE_DIR / "enriched" / "customer_master.csv").customers
        records = email_payment_records(doc_store, customers)
        records = link_email_records(doc_store, records, sheets()["Processed Bank Receipts"])
    except Exception:
        return "Payment emails could not be linked automatically; see the Evidence Center."
    st.session_state.mail_records = records
    linked = int((records["Linked Receipt"].astype(str).str.strip() != "").sum()) if not records.empty else 0
    failed = sum(1 for d in emails if extract_document(doc_store, d.doc_id).status not in {"Parsed", "parsed"})
    return (f"Payment emails: {linked} linked, {len(records) - linked} not linked, {failed} parsing failure(s) "
            "(no second sync needed).")
