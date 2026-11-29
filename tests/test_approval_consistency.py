"""
Approval and re-run consistency, end to end on a synthetic workspace.

run -> analyse -> approve -> apply -> re-run -> check statuses and amounts,
plus a repeated apply and an approved proposal edited afterwards.  The
"Applied" status must always come from the current result, and an approval
must only authorise the proposal and batch it was given for.
"""

from __future__ import annotations

import pandas as pd

from ar_reconciliation.agent import exception_agent as agent
from ar_reconciliation.agent.workflow import apply_decisions, record_decision, run_analysis
from ar_reconciliation.core.approvals import read_batch_id
from ar_reconciliation.core.primitives import money_to_cents
from ar_reconciliation.reporting import build_report_model
from ar_reconciliation.services import run_reconciliation

from tests.test_evidence_resolution import _ar_row, _bank_row, _build_inputs, workspace  # noqa: F401

TXN = "R-MULTI"


def _review(result) -> pd.Series:
    review = pd.read_excel(result, sheet_name="AI Exception Review")
    return review.loc[review["Bank Transaction ID"] == TXN].iloc[0]


def _status(result) -> str:
    excel = pd.ExcelFile(result)
    sheets = {n: pd.read_excel(excel, n) for n in excel.sheet_names}
    statuses = build_report_model(sheets).statuses
    return statuses.loc[statuses["Bank Transaction ID"] == TXN, "Review Status"].iloc[0]


def _cents(value) -> int:
    return money_to_cents(value) if not (isinstance(value, float) and pd.isna(value)) else 0


def _approve_and_apply(result, evidence):
    run_analysis(result, evidence_dir=evidence)
    record_decision(result, TXN, "APPROVE", "A. Analyst", "checked")
    return apply_decisions(result, evidence_dir=evidence)


def _rerun(tmp_path, result):
    run_reconciliation(bank_path=tmp_path / "bank.xlsx", ar_path=tmp_path / "ar.xlsx",
                       output_path=result, verbose=False, evidence_dir=tmp_path / "evidence")


class TestRunApproveApplyRerun:
    def test_applied_status_follows_the_current_result_through_a_rerun(self, workspace, tmp_path):
        result, evidence = workspace
        batch = read_batch_id(result)
        assert batch.startswith("BATCH-")

        outcome = _approve_and_apply(result, evidence)
        assert outcome.applied_count == 1 and outcome.controls.balanced
        assert _review(result)["Applied To AR"] == "Yes"
        assert _status(result) == "Approved"
        assert _cents(_bank_row(result, TXN)["AR Applied Amount Total"]) == 130000
        assert _cents(_ar_row(result, "INV-1001")["Applied Amount"]) == 100000

        # Full engine re-run on the same files: a new result version of the same
        # batch.  The application already in force is carried forward, so the
        # balances, the status and the audit trail agree - and nothing is doubled.
        _rerun(tmp_path, result)
        assert read_batch_id(result) == batch
        summary = dict(zip(*[pd.read_excel(result, sheet_name="Summary")[c] for c in ("Metric", "Value")]))
        assert int(summary["Result Version"]) == 2 and int(summary["Applications carried forward"]) == 1
        row = _review(result)
        assert row["Approval"] == "APPROVE" and row["Applied To AR"] == "Yes"
        assert _status(result) == "Approved"
        assert _cents(_bank_row(result, TXN)["AR Applied Amount Total"]) == 130000
        assert _cents(_ar_row(result, "INV-1001")["Applied Amount"]) == 100000
        assert _cents(_ar_row(result, "INV-1002")["Applied Amount"]) == 30000

        # Applying again (or re-analysing) changes nothing.
        run_analysis(result, evidence_dir=evidence)
        outcome = apply_decisions(result, evidence_dir=evidence)
        assert outcome.applied_count == 0 and outcome.controls.balanced
        assert _cents(_ar_row(result, "INV-1001")["Applied Amount"]) == 100000

        # One application in force; the re-run is a carry-forward event of it.
        records = pd.read_excel(result, sheet_name="Approval Records")
        mine = records[records["Bank Transaction ID"] == TXN]
        assert (mine["Outcome"] == "Applied").sum() == 1
        assert (mine["Outcome"] == "Carried forward").sum() == 1
        assert mine.loc[mine["Outcome"] == "Applied", "Application ID"].iloc[0] == \
            mine.loc[mine["Outcome"] == "Carried forward", "Application ID"].iloc[0]

    def test_reanalysis_after_apply_keeps_the_applied_row(self, workspace):
        result, evidence = workspace
        _approve_and_apply(result, evidence)
        run_analysis(result, evidence_dir=evidence)
        row = _review(result)
        assert row["Approval"] == "APPROVE" and row["Applied To AR"] == "Yes"
        assert _status(result) == "Approved"

    def test_approval_from_another_batch_goes_back_to_pending(self, workspace, tmp_path):
        result, evidence = workspace
        run_analysis(result, evidence_dir=evidence)
        record_decision(result, TXN, "APPROVE", "A. Analyst", "checked")
        old_batch = read_batch_id(result)

        # New source snapshot: one more receipt in the bank file.
        bank = pd.read_excel(tmp_path / "bank.xlsx", sheet_name="Bank Receipts")
        extra = bank.iloc[[0]].copy()
        extra["Bank Transaction ID"] = "R-NEW"
        pd.concat([bank, extra]).to_excel(tmp_path / "bank.xlsx", sheet_name="Bank Receipts", index=False)
        _rerun(tmp_path, result)
        assert read_batch_id(result) != old_batch

        assert _status(result) == "Pending Review"
        outcome = apply_decisions(result, evidence_dir=evidence)
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == TXN)
        assert entry["Outcome"] == "Rejected" and "batch" in entry["Detail"]
        assert _cents(_bank_row(result, TXN)["AR Applied Amount Total"]) == 0

        # Re-analysis on the new batch does not carry the old approval over.
        run_analysis(result, evidence_dir=evidence)
        assert str(_review(result)["Approval"]).strip() in {"", "nan"}


class TestRepeatAndEdit:
    def test_repeated_apply_does_not_apply_twice(self, workspace):
        result, evidence = workspace
        _approve_and_apply(result, evidence)
        ar_before = pd.read_excel(result, sheet_name="Reconciled Open AR")
        bank_before = pd.read_excel(result, sheet_name="Processed Bank Receipts")

        outcome = apply_decisions(result, evidence_dir=evidence)
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == TXN)
        assert entry["Outcome"] == "Skipped" and outcome.applied_count == 0
        ar_after = pd.read_excel(result, sheet_name="Reconciled Open AR")
        bank_after = pd.read_excel(result, sheet_name="Processed Bank Receipts")
        for column in ("Applied Amount", "Residual Amount"):
            assert list(ar_before[column].map(_cents)) == list(ar_after[column].map(_cents))
        for column in ("AR Applied Amount Total", "Unapplied Amount"):
            assert list(bank_before[column].map(_cents)) == list(bank_after[column].map(_cents))
        assert _status(result) == "Approved"

    def test_approved_proposal_edited_afterwards_needs_reapproval(self, workspace):
        result, evidence = workspace
        run_analysis(result, evidence_dir=evidence)
        record_decision(result, TXN, "APPROVE", "A. Analyst", "checked")
        assert _status(result) == "Approved - Not Yet Applied"

        review = pd.read_excel(result, sheet_name="AI Exception Review")
        mask = review["Bank Transaction ID"] == TXN
        review.loc[mask, "Proposed Allocations"] = "INV-1001: 1,000.00; INV-1002: 250.00"
        agent.write_review_sheet(result, review, pd.read_excel(result, sheet_name="AI Exception Log"))

        assert _status(result) == "Pending Review"
        outcome = apply_decisions(result, evidence_dir=evidence)
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == TXN)
        assert entry["Outcome"] == "Rejected" and "changed after it was approved" in entry["Detail"]
        assert _cents(_ar_row(result, "INV-1001")["Applied Amount"]) == 0
        records = pd.read_excel(result, sheet_name="Approval Records")
        assert "Re-approval required" in set(records.loc[records["Bank Transaction ID"] == TXN, "Outcome"])

    def test_edited_amount_on_a_legacy_row_needs_reapproval(self, workspace):
        """The single-amount path is bound the same way as the allocation path."""
        result, evidence = workspace
        run_analysis(result, evidence_dir=evidence)
        review = pd.read_excel(result, sheet_name="AI Exception Review").astype(object)
        mask = review["Bank Transaction ID"] == TXN
        review.loc[mask, "Proposed Allocations"] = ""
        review.loc[mask, "Proposed Invoice Numbers"] = "INV-1001"
        review.loc[mask, "Proposed Applied Amount"] = 1000.0
        agent.write_review_sheet(result, review, pd.read_excel(result, sheet_name="AI Exception Log"))
        record_decision(result, TXN, "APPROVE", "A. Analyst", "single invoice")

        review = pd.read_excel(result, sheet_name="AI Exception Review").astype(object)
        review.loc[review["Bank Transaction ID"] == TXN, "Proposed Applied Amount"] = 1300.0
        agent.write_review_sheet(result, review, pd.read_excel(result, sheet_name="AI Exception Log"))
        outcome = apply_decisions(result, evidence_dir=evidence)
        entry = next(e for e in outcome.log if e["Bank Transaction ID"] == TXN)
        assert entry["Outcome"] == "Rejected" and "changed after it was approved" in entry["Detail"]
        assert _cents(_ar_row(result, "INV-1001")["Applied Amount"]) == 0
