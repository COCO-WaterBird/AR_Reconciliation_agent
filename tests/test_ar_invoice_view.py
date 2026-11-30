"""
AR Invoice View: invoice-level clearance built from the same AR result and
business ledger as the bank view (no second matching run).

Synthetic data, temporary workbooks and a temporary ledger only.
"""

from __future__ import annotations

import pandas as pd
import pytest

from ar_reconciliation.core.primitives import money_to_cents
from ar_reconciliation.erp import MockERP
from ar_reconciliation.ledger import Ledger, LedgerError
from ar_reconciliation.reporting.invoices import invoice_status, invoice_summary, invoice_view
from ar_reconciliation.reporting.metrics import ar_remaining
from ar_reconciliation.reporting.statuses import receipt_statuses
from ar_reconciliation.services import run_reconciliation
from ar_reconciliation.services.lifecycle import new_run, post

from tests.test_enrichment import bank, inv


def _files(tmp_path, name, bank_rows, ar_rows):
    bank_path, ar_path = tmp_path / f"{name}_bank.xlsx", tmp_path / f"{name}_ar.xlsx"
    pd.DataFrame(bank_rows).to_excel(bank_path, sheet_name="Bank Receipts", index=False)
    pd.DataFrame(ar_rows).to_excel(ar_path, sheet_name="Open AR", index=False)
    return bank_path, ar_path


def _ledger_runs(tmp_path):
    """Run 1 confirms a partial payment; run 2 (same AR snapshot, ERP not yet posted) pays the rest."""
    ledger = Ledger(tmp_path / "ledger.db")
    ar_rows = [inv("INV-1", 1000), inv("INV-2", 500)]
    b1 = bank("B1", 400, memo="Partial payment for INV-1")
    out1 = tmp_path / "run1.xlsx"
    run_reconciliation(*_files(tmp_path, "r1", [b1], ar_rows), out1, verbose=False, ledger=ledger, run_type="NEW")
    out2 = tmp_path / "run2.xlsx"
    unrelated = bank("B9", 75, memo="No reference", customer_id="C9", name="Other Co")
    run_reconciliation(*_files(tmp_path, "r2", [b1, unrelated], ar_rows), out2, verbose=False, ledger=ledger,
                       run_type="NEW")
    return ledger, out1, out2


class TestRisk2LedgerReservedBalance:
    """Earlier-run allocations (Ledger Reserved Amount) must reduce the reported remaining AR."""

    def test_reproduce(self, tmp_path):
        ledger, out1, out2 = _ledger_runs(tmp_path)
        assert ledger.invoice_remaining("INV-1") == 60000           # the ledger knows 600.00 is left
        ar = pd.read_excel(out2, sheet_name="Reconciled Open AR").set_index("Invoice Number")
        assert money_to_cents(ar.loc["INV-1", "Ledger Reserved Amount"]) == 40000
        remaining = ar_remaining(ar.reset_index()).set_index(ar.index)
        assert int(remaining.loc["INV-1", "remaining"]) == 60000


# ---------------------------------------------------------------------------
# Scenario pack: one engine run, then the invoice view of its output
# ---------------------------------------------------------------------------

BANK = [
    bank("B1", 8000, memo="Partial payment for INV-1"),                                   # partial payment
    bank("B2", 1500, memo="Payment for INV-2 and INV-3", customer_id="C2", name="Beta"),   # one receipt, 2 invoices
    bank("B3", 500, memo="installment INV-4", customer_id="C3", name="Gamma"),             # 2 receipts, 1 invoice
    bank("B4", 500, memo="installment INV-4", customer_id="C3", name="Gamma", date="2026-07-01"),
    bank("B5", 1050, memo="overpayment INV-5", customer_id="C4", name="Delta"),            # overpayment
    bank("B6", 300, memo="Payment INV-7", customer_id="C6", name="Zeta", currency="CAD"),  # second currency
    bank("B7", 999, memo="no reference", customer_id="C9", name="Nobody"),                 # unmatched receipt
]
AR = [
    inv("INV-1", 10000), inv("INV-2", 1000, "C2", "Beta"), inv("INV-3", 500, "C2", "Beta"),
    inv("INV-4", 1000, "C3", "Gamma"), inv("INV-5", 1000, "C4", "Delta"),
    inv("INV-6", 700, "C5", "Eps"),                                                         # unpaid invoice
    inv("INV-7", 300, "C6", "Zeta", currency="CAD"), inv("CM-1", -50, "C5", "Eps"),         # credit balance
]


@pytest.fixture
def pack(tmp_path):
    out = tmp_path / "result.xlsx"
    run_reconciliation(*_files(tmp_path, "pack", BANK, AR), out, verbose=False)
    bank_df = pd.read_excel(out, sheet_name="Processed Bank Receipts")
    ar = pd.read_excel(out, sheet_name="Reconciled Open AR")
    return bank_df, ar, invoice_view(ar).set_index("Invoice Number")


class TestInvoiceStatus:
    def test_bank_and_ar_status_are_independent(self, pack):
        bank_df, _, view = pack
        status = receipt_statuses(bank_df).set_index("Bank Transaction ID")
        assert status.loc["B1", "Match Status"] == "Fully Matched"          # all 8,000 applied
        assert view.loc["INV-1", "AR Status (Projected)"] == "Partially Cleared"
        assert view.loc["INV-1", "Projected Remaining Balance"] == 200000    # 2,000.00 still open

    def test_one_receipt_many_invoices_and_many_receipts_one_invoice(self, pack):
        _, _, view = pack
        assert view.loc[["INV-2", "INV-3"], "AR Status (Projected)"].tolist() == ["Fully Cleared"] * 2
        assert view.loc["INV-4", "AR Status (Projected)"] == "Fully Cleared"
        assert view.loc["INV-4", "Related Receipt IDs"] == "B3, B4"
        assert view.loc["INV-4", "Cash Applied (This Run)"] == 100000

    def test_overpayment_unpaid_and_credit(self, pack):
        bank_df, _, view = pack
        assert view.loc["INV-5", "AR Status (Projected)"] == "Fully Cleared"
        b5 = bank_df.set_index("Bank Transaction ID").loc["B5"]
        assert money_to_cents(b5["Unapplied Amount"]) == 5000                 # excess stays unapplied cash
        assert view.loc["INV-6", "AR Status (Projected)"] == "Uncleared"
        assert view.loc["CM-1", "AR Status (Projected)"] == "Credit Balance"
        assert view.loc["CM-1", "Credit Balance"] == -5000

    def test_status_rule_is_exact_to_the_cent(self):
        assert invoice_status(100000, 100000, 1) == "Partially Cleared"       # one cent left is not cleared
        assert invoice_status(100000, 100000, 0) == "Fully Cleared"
        assert invoice_status(100000, 100000, 100000) == "Uncleared"
        assert invoice_status(100000, 0, 0) == "Previously Allocated"
        assert invoice_status(-500, -500, 0) == "Credit Balance"


class TestSummary:
    def test_per_currency_never_mixed(self, pack):
        _, _, view = pack
        summary = invoice_summary(view.reset_index()).set_index("Currency")
        assert list(summary.index) == ["CAD", "USD"]
        assert summary.loc["CAD", "Beginning Open AR (This Run)"] == 30000
        assert summary.loc["USD", "Beginning Open AR (This Run)"] == 1420000   # credit memo excluded

    def test_rates_scope_and_credit_balances(self, pack):
        _, _, view = pack
        usd = invoice_summary(view.reset_index()).set_index("Currency").loc["USD"]
        assert usd["Invoices in Scope"] == 6 and usd["Fully Cleared"] == 4
        assert usd["Count Clearance Rate"] == pytest.approx(4 / 6)
        assert usd["Amount Clearance Rate"] == pytest.approx(1150000 / 1420000)   # 8,000 + 1,500 + 1,000 + 1,000
        assert usd["Credit Balance Invoices"] == 1 and usd["Credit Balance Amount"] == -5000

    def test_bank_and_ar_cash_totals_agree_per_currency(self, pack):
        bank_df, _, view = pack
        summary = invoice_summary(view.reset_index()).set_index("Currency")
        bank_applied = bank_df.assign(c=bank_df["AR Applied Amount Total"].fillna(0).apply(money_to_cents)) \
            .groupby("Currency")["c"].sum()
        for currency in summary.index:
            assert int(bank_applied[currency]) == int(summary.loc[currency, "Cash Applied (This Run)"])

    def test_zero_denominator_is_not_applicable(self):
        view = invoice_view(pd.DataFrame([inv("CM-9", -10)]))
        row = invoice_summary(view).iloc[0]
        assert row["Invoices in Scope"] == 0
        assert row["Count Clearance Rate"] is None and row["Amount Clearance Rate"] is None


class TestPreviouslyAllocatedScope:
    def test_prior_allocations_leave_both_numerator_and_denominator(self, tmp_path):
        _, _, out2 = _ledger_runs(tmp_path)
        view = invoice_view(pd.read_excel(out2, sheet_name="Reconciled Open AR")).set_index("Invoice Number")
        row = view.loc["INV-1"]
        assert row["Previously Allocated (Ledger)"] == 40000
        assert row["Opening Balance (This Run)"] == 60000 and row["Cash Applied (This Run)"] == 0
        assert row["AR Status (Projected)"] == "Uncleared"
        usd = invoice_summary(view.reset_index()).iloc[0]
        assert usd["Beginning Open AR (This Run)"] == 60000 + 50000          # INV-1 net of prior + INV-2


# ---------------------------------------------------------------------------
# Lifecycle stages from the business ledger
# ---------------------------------------------------------------------------

def _alloc(receipt, invoice, kind, amount, status):
    return {"receipt_id": receipt, "invoice_id": invoice, "kind": kind, "amount_cents": amount, "status": status,
            "currency": "USD"}


class TestLedgerStages:
    def _view(self, allocations):
        return invoice_view(pd.DataFrame([inv("INV-1", 1000)]), allocations=pd.DataFrame(allocations)).iloc[0]

    def test_each_allocation_counts_in_exactly_one_stage(self):
        row = self._view([_alloc("B1", "INV-1", "CASH", 30000, "PROPOSED"),
                          _alloc("B2", "INV-1", "CASH", 20000, "READY_TO_POST"),
                          _alloc("B3", "INV-1", "CASH", 10000, "POSTED"),
                          _alloc("B4", "INV-1", "CASH", 99999, "CANCELLED"),
                          _alloc("B2", "", "FEE", 500, "POSTED"),                    # fee never reduces AR
                          _alloc("B3", "INV-1", "DEDUCTION", 4000, "CONFIRMED")])
        assert row["Proposed Cash (Ledger)"] == 30000
        assert row["Confirmed Cash - Not Posted (Ledger)"] == 20000
        assert row["Posted Cash (ERP)"] == 10000
        assert row["Confirmed Non-cash - Not Posted (Ledger)"] == 4000           # not counted as cash
        assert row["Posting Status"] == "Partially Posted"
        assert row["Related Receipt IDs"] == "B1, B2, B3"                         # cancelled B4 is not related

    @pytest.mark.parametrize("statuses, expected", [
        ([], "Not Confirmed"), (["PROPOSED"], "Proposed Only"), (["CONFIRMED"], "Confirmed - Not Posted"),
        (["POSTED", "POSTED"], "Posted"), (["POSTED", "POSTING_FAILED"], "Posting Failed"),
    ])
    def test_posting_status(self, statuses, expected):
        row = self._view([_alloc(f"B{i}", "INV-1", "CASH", 100, s) for i, s in enumerate(statuses)])
        assert row["Posting Status"] == expected


def test_partial_posting_across_batches_and_no_double_posting(tmp_path):
    """Instalments on one invoice posted in two batches; a re-post is refused; stages never overlap."""
    ledger, erp = Ledger(tmp_path / "ledger.db"), MockERP(tmp_path / "erp.db")
    bank_path, ar_path = _files(tmp_path, "lc", BANK[2:4], [inv("INV-4", 1000, "C3", "Gamma")])
    out = tmp_path / "lc.xlsx"
    new_run(bank_path, ar_path, out, ledger, erp)
    ledger.refresh_ready()
    ids = {a["receipt_id"]: a["allocation_id"] for a in ledger.allocations() if a["invoice_id"] == "INV-4"}
    ar = pd.read_excel(out, sheet_name="Reconciled Open AR")

    def row():
        return invoice_view(ar, allocations=pd.DataFrame(ledger.allocations())).iloc[0]

    assert row()["Confirmed Cash - Not Posted (Ledger)"] == 100000 and row()["Posted Cash (ERP)"] == 0
    post(ledger, erp, [ids["B3"]], "tester")
    first = row()
    assert first["Posting Status"] == "Partially Posted"
    assert (first["Posted Cash (ERP)"], first["Confirmed Cash - Not Posted (Ledger)"]) == (50000, 50000)
    post(ledger, erp, [ids["B4"]], "tester")
    assert row()["Posting Status"] == "Posted" and row()["Posted Cash (ERP)"] == 100000
    with pytest.raises(LedgerError):
        post(ledger, erp, [ids["B3"]], "tester")                                 # already posted
    final = row()
    staged = final["Proposed Cash (Ledger)"] + final["Confirmed Cash - Not Posted (Ledger)"] + final["Posted Cash (ERP)"]
    assert staged == final["Cash Applied (This Run)"] == 100000                  # same allocations, no double count
