"""
Financial controls & stabilization (UAT findings P1-01..P1-05, P2-01..P2-03).

Every test uses synthetic data and temporary workbooks: the enriched demo pack
(BTRX-000158 WHT deduction, BTRX-000194 PROMO deduction) and the evidence
workspace of test_evidence_resolution (R-MULTI, R-DISC, ...).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pandas as pd
import pytest

from ar_reconciliation.agent.deductions import record_deduction_decision
from ar_reconciliation.agent.workflow import apply_decisions, approved_preview, record_decision, run_analysis
from ar_reconciliation.config import AR_FILE, BANK_FILE, SAMPLE_DIR
from ar_reconciliation.core.primitives import money_to_cents
from ar_reconciliation.enrichment import load_inputs
from ar_reconciliation.enrichment.comparison import measure_accuracy
from ar_reconciliation.reporting import build_report_model
from ar_reconciliation.services import run_reconciliation

from tests.test_evidence_resolution import _ar_row, _bank_row, workspace  # noqa: F401

DEMO = SAMPLE_DIR / "enriched"
WHT = "DED-BTRX-000158-INV-900175"
PROMO = "DED-BTRX-000194-INV-900194"
APPROVER = {"role": "Finance Approver"}


def _cents(value) -> int:
    return 0 if value is None or (isinstance(value, float) and pd.isna(value)) or value == "" else money_to_cents(value)


def _run_demo(out: Path) -> None:
    inputs = load_inputs(DEMO / "customer_master.csv", DEMO / "contract_schedule.csv", DEMO / "remittance_advice.csv")
    run_reconciliation(BANK_FILE, AR_FILE, out, verbose=False, enrichment_inputs=inputs)


def _open_cents(out: Path, invoice: str) -> int:
    row = pd.read_excel(out, sheet_name="Reconciled Open AR").set_index("Invoice Number").loc[invoice]
    return _cents(row["Open Amount"]) - _cents(row["Applied Amount"]) - _cents(row.get("Approved Adjustment Amount"))


def _authorize_wht(out: Path) -> None:
    record_deduction_decision(out, WHT, "SUBMIT", "A. Analyst", "WHT 3% allowed by SC-2026-015")
    record_deduction_decision(out, WHT, "APPROVE", "F. Approver", "Within contract limit; certificate on file", **APPROVER)


def _records(out: Path) -> pd.DataFrame:
    return pd.read_excel(out, sheet_name="Approval Records")


def _summary(out: Path) -> dict:
    frame = pd.read_excel(out, sheet_name="Summary")
    return dict(zip(frame["Metric"].astype(str), frame["Value"]))


@pytest.fixture()
def demo(tmp_path) -> Path:
    out = tmp_path / "result.xlsx"
    _run_demo(out)
    return out


# ---------------------------------------------------------------------------
# P1-02  Independent financial authorization (maker-checker)
# ---------------------------------------------------------------------------

class TestAuthorization:
    def test_analyst_cannot_approve_a_non_cash_adjustment(self, demo):
        with pytest.raises(ValueError, match="Only a Finance Approver"):
            record_deduction_decision(demo, WHT, "APPROVE", "A. Analyst", "looks fine")

    def test_analyst_cannot_approve_their_own_submission(self, demo):
        record_deduction_decision(demo, WHT, "SUBMIT", "A. Analyst", "WHT")
        with pytest.raises(ValueError, match="maker-checker"):
            record_deduction_decision(demo, WHT, "APPROVE", "A. Analyst", "self", **APPROVER)

    def test_approval_needs_a_reason_and_a_prior_submission(self, demo):
        with pytest.raises(ValueError, match="submitted by an AR Analyst"):
            record_deduction_decision(demo, WHT, "APPROVE", "F. Approver", "no submission", **APPROVER)
        record_deduction_decision(demo, WHT, "SUBMIT", "A. Analyst", "WHT")
        with pytest.raises(ValueError, match="reason is required"):
            record_deduction_decision(demo, WHT, "APPROVE", "F. Approver", "", **APPROVER)

    def test_independent_approver_can_authorize_a_contract_allowed_deduction(self, demo):
        _authorize_wht(demo)
        apply_decisions(demo, scope=["BTRX-000158"])
        assert _open_cents(demo, "INV-900175") == 0

    def test_contract_forbidden_deduction_cannot_be_approved_by_any_approver(self, demo):
        record_deduction_decision(demo, PROMO, "SUBMIT", "A. Analyst", "customer claims PROMO")
        with pytest.raises(ValueError, match="unauthorized"):
            record_deduction_decision(demo, PROMO, "APPROVE", "F. Approver", "approve anyway", **APPROVER)

    def test_unauthorized_deduction_typed_into_the_sheet_does_not_close_ar(self, demo):
        from ar_reconciliation.agent.workflow import _write_sheets

        frame = pd.read_excel(demo, sheet_name="Proposed Deductions").astype(object)
        frame.loc[frame["Deduction ID"] == WHT, "Decision"] = "APPROVE"  # edited in Excel, no events
        _write_sheets(demo, {"Proposed Deductions": frame})
        outcome = apply_decisions(demo, scope=["BTRX-000158"])
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == "BTRX-000158")
        assert entry["Outcome"] == "Rejected" and "independently authorized" in entry["Detail"]
        assert _open_cents(demo, "INV-900175") == 25125

    def test_unauthorized_discount_applies_cash_only(self, workspace):
        result, evidence = workspace
        run_analysis(result, evidence_dir=evidence)
        review = pd.read_excel(result, sheet_name="AI Exception Review").astype(object)
        review.loc[review["Bank Transaction ID"] == "R-DISC", "Approval"] = "APPROVE"  # Excel, no authorization
        from ar_reconciliation.agent import exception_agent as agent

        agent.write_review_sheet(result, review, pd.read_excel(result, sheet_name="AI Exception Log"))
        outcome = apply_decisions(result, evidence_dir=evidence, scope=["R-DISC"])
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == "R-DISC")
        assert entry["Outcome"] == "Applied" and "not independently authorized" in entry["Detail"]
        invoice = _ar_row(result, "INV-2001")
        assert _cents(invoice.get("Approved Adjustment Amount")) == 0          # discount not applied
        assert _cents(invoice["Applied Amount"]) == 196000                       # cash applied
        assert outcome.controls.balanced


# ---------------------------------------------------------------------------
# P1-03  Append-only approval history
# ---------------------------------------------------------------------------

def test_every_decision_is_an_event_and_the_current_one_wins(workspace):
    result, evidence = workspace
    run_analysis(result, evidence_dir=evidence)
    record_decision(result, "R-DISC", "MORE_EVIDENCE", "A. Analyst", "need the contract")
    record_decision(result, "R-DISC", "REJECT", "B. Analyst", "wrong invoice")
    record_decision(result, "R-DISC", "SUBMIT", "A. Analyst", "contract found")
    record_decision(result, "R-DISC", "APPROVE", "F. Approver", "discount within terms", role="Finance Approver")
    records = _records(result)
    decisions = records[(records["Bank Transaction ID"] == "R-DISC") & (records["Event Type"] == "Decision")]
    assert list(decisions["Decision"]) == ["MORE_EVIDENCE", "REJECT", "SUBMIT", "APPROVE"]  # before any apply
    assert list(decisions["Reviewer Role"]) == ["AR Analyst", "AR Analyst", "AR Analyst", "Finance Approver"]
    assert decisions["Approval Event ID"].is_unique and decisions["Proposal Fingerprint"].nunique() == 1
    current = pd.read_excel(result, sheet_name="AI Exception Review").set_index("Bank Transaction ID")
    assert current.loc["R-DISC", "Approval"] == "APPROVE"
    apply_decisions(result, evidence_dir=evidence, scope=["R-DISC"])
    records = _records(result)
    mine = records[records["Bank Transaction ID"] == "R-DISC"]
    assert list(mine["Decision"])[:4] == ["MORE_EVIDENCE", "REJECT", "SUBMIT", "APPROVE"]   # history kept
    assert (mine["Event Type"] == "Application").sum() == 1
    # An applied result cannot be re-decided (no silent reversal).
    with pytest.raises(ValueError, match="already applied"):
        record_decision(result, "R-DISC", "REJECT", "B. Analyst", "changed my mind")


def test_an_approval_does_not_carry_to_a_changed_proposal(workspace):
    from ar_reconciliation.agent import exception_agent as agent

    result, evidence = workspace
    run_analysis(result, evidence_dir=evidence)
    record_decision(result, "R-DISC", "SUBMIT", "A. Analyst", "documented")
    record_decision(result, "R-DISC", "APPROVE", "F. Approver", "ok", role="Finance Approver")
    review = pd.read_excel(result, sheet_name="AI Exception Review").astype(object)
    mask = review["Bank Transaction ID"] == "R-DISC"
    review.loc[mask, "Proposed Adjustments"] = str(review.loc[mask, "Proposed Adjustments"].iloc[0]).replace("40.00", "45.00")
    agent.write_review_sheet(result, review, pd.read_excel(result, sheet_name="AI Exception Log"))
    outcome = apply_decisions(result, evidence_dir=evidence, scope=["R-DISC"])
    entry = next(e for e in outcome.log if e["Bank Transaction ID"] == "R-DISC")
    assert entry["Outcome"] == "Rejected" and "changed after it was approved" in entry["Detail"]


# ---------------------------------------------------------------------------
# P1-01  Re-run consistency (BTRX-000158)
# ---------------------------------------------------------------------------

def test_rerun_carries_the_applied_deduction_forward_once(demo):
    _authorize_wht(demo)
    apply_decisions(demo, scope=["BTRX-000158"])
    assert _open_cents(demo, "INV-900175") == 0
    batch = _summary(demo)["Batch ID"]

    _run_demo(demo)  # same inputs
    summary = _summary(demo)
    assert summary["Batch ID"] == batch and int(summary["Result Version"]) == 2
    assert int(summary["Applications carried forward"]) == 1
    assert _open_cents(demo, "INV-900175") == 0                      # balance agrees with the audit
    assert (demo.parent / "versions" / "result.v1.xlsx").exists()     # previous version kept

    with pytest.raises(ValueError, match="already applied"):
        record_deduction_decision(demo, WHT, "APPROVE", "F. Approver", "again", **APPROVER)
    apply_decisions(demo)
    audit = pd.read_excel(demo, sheet_name="Audit Trail")
    assert (audit["Event"] == "Deduction approved").sum() == 1
    assert (audit["Event"] == "Deduction approved - carried forward").sum() == 1
    records = _records(demo)
    wht = records[records["Deduction ID"] == WHT]
    assert (wht["Outcome"] == "Applied").sum() == 1 and (wht["Outcome"] == "Carried forward").sum() == 1
    assert wht["Application ID"].replace("", pd.NA).dropna().nunique() == 1
    assert set(wht.loc[wht["Event Type"] == "Decision", "Result Version"]) == {1}


# ---------------------------------------------------------------------------
# P1-04  Explicit execution scope
# ---------------------------------------------------------------------------

def test_single_apply_and_reject_do_not_touch_other_receipts(demo):
    _authorize_wht(demo)
    record_deduction_decision(demo, PROMO, "REJECT", "F. Approver", "PROMO not in contract", **APPROVER)
    events_before = len(_records(demo))
    outcome = apply_decisions(demo, scope=["BTRX-000194"])
    assert {e["Bank Transaction ID"] for e in outcome.log} == {"BTRX-000194"}
    assert _open_cents(demo, "INV-900175") == 25125                  # 158 untouched
    assert _open_cents(demo, "INV-900194") == 157500                 # rejection: no adjustment
    assert len(_records(demo)) == events_before                       # a rejection adds no business event
    again = apply_decisions(demo, scope=["BTRX-000194"])
    assert again.log == [] and len(_records(demo)) == events_before  # repeated: nothing recorded twice


def test_batch_apply_previews_and_applies_exactly_its_scope(demo):
    _authorize_wht(demo)
    record_deduction_decision(demo, PROMO, "REJECT", "F. Approver", "PROMO not in contract", **APPROVER)
    preview = approved_preview(demo)
    assert list(preview["Item"]) == [WHT]
    assert preview.loc[0, "Currency"] == "USD" and preview.loc[0, "Non-cash Adjustment"] == 251.25
    outcome = apply_decisions(demo, scope=list(preview["Bank Transaction ID"]))
    assert {e["Bank Transaction ID"] for e in outcome.log} == {"BTRX-000158"}
    assert approved_preview(demo).empty
    second = apply_decisions(demo, scope=["BTRX-000158"])
    assert second.applied_count == 0 and _open_cents(demo, "INV-900175") == 0


# ---------------------------------------------------------------------------
# P1-05  No cross-currency amount totals
# ---------------------------------------------------------------------------

def test_summary_never_adds_amounts_across_currencies(workspace):
    result, evidence = workspace
    run_analysis(result, evidence_dir=evidence)
    for txn in ("R-MULTI", "R-INST"):  # USD 1,300.00 and CAD 1,000.00 (cash only)
        record_decision(result, txn, "APPROVE", "A. Analyst", "checked")
    outcome = apply_decisions(result, evidence_dir=evidence)
    summary = _summary(result)
    assert not [k for k in summary if "all currencies" in k or k.startswith("Reconciled ") or k == "Total bank receipts (gross)"]
    bank = pd.read_excel(result, sheet_name="Processed Bank Receipts")
    per_currency = bank.assign(c=bank["AI-Resolved Applied Amount"].map(_cents)).groupby("Currency")["c"].sum()
    assert per_currency.to_dict() == {"CAD": 100000, "USD": 130000}      # two currencies applied
    for currency, cents in per_currency.items():
        assert _cents(summary[f"{currency} AI-resolved cash applied"]) == cents
    total = int(per_currency.sum())
    assert all(_cents(v) != total for k, v in summary.items() if "AI-resolved" in k)
    for currency, sub in outcome.controls.by_currency.items():
        assert _cents(summary[f"{currency} cash control difference"]) == 0 == sub.cash_difference_cents


# ---------------------------------------------------------------------------
# P2-01 / P2-02  Status and count consistency
# ---------------------------------------------------------------------------

def _model(out: Path):
    excel = pd.ExcelFile(out)
    return build_report_model({n: pd.read_excel(excel, n) for n in excel.sheet_names})


def test_excel_summary_counts_match_dashboard_and_workbench(demo):
    model = _model(demo)
    summary = _summary(demo)
    open_ids = set(model.exceptions.loc[model.exceptions["Review Status"] != "Approved", "Bank Receipt ID"])
    assert int(summary["Open exceptions (Workbench / Action & Review Queue)"]) == len(model.queue) == len(open_ids)
    assert set(model.queue["Bank Receipt ID"]) == open_ids
    assert int(summary["Receipts pending review"]) == model.metrics.pending_review
    assert int(summary["Total receipts"]) == model.metrics.total_receipts
    # Still consistent after an application refreshes the Summary.
    _authorize_wht(demo)
    apply_decisions(demo, scope=["BTRX-000158"])
    model, summary = _model(demo), _summary(demo)
    assert int(summary["Open exceptions (Workbench / Action & Review Queue)"]) == len(model.queue)
    assert int(summary["Receipts pending review"]) == model.metrics.pending_review


def test_open_and_rejected_deductions_are_not_reported_as_no_action(demo):
    statuses = _model(demo).statuses.set_index("Bank Transaction ID")
    assert statuses.loc["BTRX-000194", "Review Status"] == "Pending Review"        # deduction undecided
    record_deduction_decision(demo, PROMO, "REJECT", "F. Approver", "PROMO not in contract", **APPROVER)
    apply_decisions(demo, scope=["BTRX-000194"])
    model = _model(demo)
    status = model.statuses.set_index("Bank Transaction ID").loc["BTRX-000194", "Review Status"]
    assert status == "Deduction Rejected - Dispute / Collection"
    queue = model.queue.set_index("Bank Receipt ID")
    assert "BTRX-000194" in queue.index and "collection" in queue.loc["BTRX-000194", "Recommended Action"].lower()
    assert _open_cents(demo, "INV-900194") == 157500                                 # still open AR


# ---------------------------------------------------------------------------
# P2-03  Matching accuracy checks every allocation line
# ---------------------------------------------------------------------------

def test_wrong_split_with_the_same_invoices_and_total_is_incorrect(demo, tmp_path):
    expected = pd.read_csv(DEMO / "expected_matches.csv", keep_default_na=False)
    correct = measure_accuracy(demo, expected)
    assert correct["auto_correct"] == correct["auto"] == 6

    wrong = tmp_path / "wrong.xlsx"
    shutil.copy(demo, wrong)
    from ar_reconciliation.agent.workflow import _write_sheets

    ar = pd.read_excel(wrong, sheet_name="Reconciled Open AR")
    ar.loc[ar["Invoice Number"] == "INV-900137", "Applied Amount"] = 4900.00   # was 5,000.00
    ar.loc[ar["Invoice Number"] == "INV-900138", "Applied Amount"] = 3750.00   # was 3,650.00
    _write_sheets(wrong, {"Reconciled Open AR": ar})
    scored = measure_accuracy(wrong, expected)
    assert scored["auto"] == 6 and scored["auto_correct"] == 5          # BTRX-000165 is now wrong
    assert scored["agree"] == correct["agree"] - 1
