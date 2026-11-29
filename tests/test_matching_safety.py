"""
Matching safety: an explicit invoice reference is never replaced by an
amount guess, and a capped combination search never claims uniqueness.
"""

from __future__ import annotations

import pandas as pd

from ar_reconciliation.matching import find_amount_combination_match
from ar_reconciliation.matching.models import IncompleteSearch, MatchResult
from ar_reconciliation.rules.policies import MAX_CANDIDATES_PER_BANK_RECEIPT
from ar_reconciliation.services.reconciliation import ReconciliationService

from tests.test_engine_edge_cases import ar_row, bank_row, cents, invoice, receipt, run, unmatched_ids


def reason(outcome: dict, txn: str) -> str:
    return next(str(r["Reason"]) for r in outcome["unmatched_bank_rows"] if r["Bank Transaction ID"] == txn)


# ---------------------------------------------------------------------------
# 2. Explicit reference that cannot be applied -> review, never an amount match
# ---------------------------------------------------------------------------

OTHER = {"ERP Customer ID": "C2", "Customer Name": "Other Co"}


class TestUnusableReferenceIsNotReplacedByAmount:
    """Each case has another open invoice of the same customer, currency and amount."""

    def test_reference_to_another_customers_invoice(self):
        outcome = run([receipt("B1", 1000, "Payment INV-9")],
                      [invoice("INV-9", 1000, **OTHER), invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "INV-9 belongs to another customer" in reason(outcome, "B1")
        assert "Not matched by amount" in reason(outcome, "B1")
        assert bank_row(outcome, "B1")["Extracted Invoice Numbers"] == "INV-9"

    def test_reference_in_another_currency(self):
        outcome = run([receipt("B1", 1000, "Payment INV-1")],
                      [invoice("INV-1", 1000, Currency="CAD"), invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "INV-1 is in CAD" in reason(outcome, "B1")

    def test_reference_to_an_ineligible_invoice(self):
        outcome = run([receipt("B1", 1000, "Payment INV-1")],
                      [invoice("INV-1", 1000, **{"AR Status": "Closed"}), invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "INV-1 is not open for matching" in reason(outcome, "B1")

    def test_reference_that_is_not_in_the_ar(self):
        outcome = run([receipt("B1", 1000, "Payment INV-7")], [invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "INV-7 is not in the open AR" in reason(outcome, "B1")

    def test_multi_invoice_reference_only_partly_valid(self):
        # INV-1 is valid and equals the receipt; INV-9 is someone else's.  The
        # valid half is not applied on its own, and INV-2 is not used either.
        outcome = run([receipt("B1", 1000, "Remit INV-1 INV-9")],
                      [invoice("INV-1", 1000), invoice("INV-9", 500, **OTHER), invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-1")["Applied Amount"]) == 0
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "INV-9 belongs to another customer" in reason(outcome, "B1")

    def test_reference_already_settled_earlier_in_the_run(self):
        outcome = run([receipt("B1", 1000, "Payment INV-1", **{"Value Date": "2026-06-01"}),
                       receipt("B2", 1000, "Again for INV-1 thanks", **{"Value Date": "2026-06-05",
                                                                       "Gross Receipt Amount": 1000})],
                      [invoice("INV-1", 1000), invoice("INV-2", 1000)])
        assert bank_row(outcome, "B1")["Suggested Bank Status"] == "Reconciled"
        assert "B2" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0

    def test_valid_reference_that_does_not_reconcile_is_not_replaced(self):
        # Memo names INV-1 (open 600); the receipt is 1,000 with no partial
        # scenario.  INV-2 equals the receipt but was not named.
        outcome = run([receipt("B1", 1000, "Payment INV-1")],
                      [invoice("INV-1", 600), invoice("INV-2", 1000)])
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "does not reconcile" in reason(outcome, "B1")


class TestNormalPathsStillWork:
    def test_clear_reference_still_matches(self):
        outcome = run([receipt("B1", 1000, "Payment INV-1")], [invoice("INV-1", 1000), invoice("INV-2", 1000)])
        assert bank_row(outcome, "B1")["Suggested Bank Status"] == "Reconciled"
        assert cents(ar_row(outcome, "INV-1")["Applied Amount"]) == 100000
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0

    def test_legitimate_partial_payment_still_applies(self):
        outcome = run([receipt("B1", 400, "Partial payment INV-1")], [invoice("INV-1", 1000)])
        assert cents(ar_row(outcome, "INV-1")["Applied Amount"]) == 40000
        assert "B1" not in unmatched_ids(outcome)

    def test_no_reference_still_matches_a_unique_amount(self):
        outcome = run([receipt("B1", 1000, "Monthly payment")], [invoice("INV-1", 1000), invoice("INV-2", 300)])
        assert bank_row(outcome, "B1")["Suggested Bank Status"] == "Reconciled"
        assert cents(ar_row(outcome, "INV-1")["Applied Amount"]) == 100000


class TestStructuredEvidenceAndMemo:
    def _run(self, memo: str, remittance_invoice: str):
        from ar_reconciliation.enrichment import build_enrichment, load_inputs

        bank_df = pd.DataFrame([{**_bank(), **receipt("B1", 1000, memo)}])
        ar_df = pd.DataFrame([{**_ar(), **invoice("INV-1", 1000)}, {**_ar(), **invoice("INV-2", 1000)}])
        bank_df, ar_df = ReconciliationService.prepare_frames(bank_df, ar_df)
        remittance = pd.DataFrame([{"remittance_id": "RA-1", "bank_transaction_id": "B1",
                                    "invoice_number": remittance_invoice, "amount_paid": "1000.00"}])
        enrichment = build_enrichment(bank_df, ar_df, load_inputs(remittances=remittance))
        return ReconciliationService().reconcile(ar_df=ar_df, bank_df=bank_df, enrichment=enrichment)

    def test_memo_and_remittance_naming_different_invoices_is_a_conflict(self):
        outcome = self._run("Payment INV-1", "INV-2")
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-1")["Applied Amount"]) == 0
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 0
        assert "Evidence conflict" in reason(outcome, "B1")

    def test_remittance_agreeing_with_the_memo_still_applies(self):
        outcome = self._run("Payment INV-2", "INV-2")
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 100000
        assert bank_row(outcome, "B1")["Match Method"].startswith("Remittance Advice Allocation")

    def test_remittance_without_memo_reference_still_applies(self):
        outcome = self._run("Payment thank you", "INV-2")
        assert cents(ar_row(outcome, "INV-2")["Applied Amount"]) == 100000


def _bank():
    from tests.test_engine_edge_cases import _BANK_DEFAULTS
    return dict(_BANK_DEFAULTS)


def _ar():
    from tests.test_engine_edge_cases import _AR_DEFAULTS
    return dict(_AR_DEFAULTS)


# ---------------------------------------------------------------------------
# 3. A capped combination search cannot prove a unique solution
# ---------------------------------------------------------------------------

def _candidates(amounts: list[int]) -> pd.DataFrame:
    rows = [{
        "Invoice Number": f"INV-{i:04d}", "Due Date": f"2026-05-{1 + i // 40:02d}", "Invoice Date": "2026-04-01",
        "__ar_open_amount_cents": cents_value,
    } for i, cents_value in enumerate(amounts)]
    return pd.DataFrame(rows, index=range(len(rows)))


class TestCappedSearch:
    def test_second_solution_outside_the_cap_is_not_auto_allocated(self):
        cap = MAX_CANDIDATES_PER_BANK_RECEIPT
        # Invoice 0 equals the receipt (inside the cap); an equal invoice sits
        # after the cap.  Fillers are distinct and cannot reach the target.
        amounts = [100000] + [7 + i * 1000 for i in range(1, cap + 5)] + [100000]
        result = find_amount_combination_match(_candidates(amounts), 100000)
        assert isinstance(result, IncompleteSearch)
        assert result.searched == cap and result.eligible > cap

    def test_engine_routes_the_capped_case_to_review(self):
        cap = MAX_CANDIDATES_PER_BANK_RECEIPT
        # Fillers of 7 + 1,000 * i can never sum to 100,000 (7k would have to be
        # a multiple of 1,000), so INV-A and INV-Z are the only two solutions.
        ar_rows = [invoice(f"INV-{i:04d}", 7 + i * 1000, **{"Due Date": "2026-05-01"}) for i in range(1, cap + 5)]
        ar_rows.insert(0, invoice("INV-A", 100000, **{"Due Date": "2026-04-01"}))
        ar_rows.append(invoice("INV-Z", 100000, **{"Due Date": "2026-06-30"}))
        outcome = run([receipt("B1", 100000, "Monthly payment")], ar_rows)
        assert "B1" in unmatched_ids(outcome)
        assert cents(ar_row(outcome, "INV-A")["Applied Amount"]) == 0
        assert cents(ar_row(outcome, "INV-Z")["Applied Amount"]) == 0
        assert f"only {cap} of" in reason(outcome, "B1")

    def test_unique_solution_in_a_complete_search_still_matches(self):
        amounts = [100000] + [7 + i * 1000 for i in range(1, 30)]
        result = find_amount_combination_match(_candidates(amounts), 100000)
        assert isinstance(result, MatchResult) and result.ar_indexes == [0]

    def test_invoices_above_the_receipt_do_not_count_towards_the_cap(self):
        cap = MAX_CANDIDATES_PER_BANK_RECEIPT
        # Many invoices larger than the receipt plus one exact one: the search
        # over what can actually combine is complete, so the match is proven.
        amounts = [9_000_000 + i for i in range(cap + 20)] + [100000]
        result = find_amount_combination_match(_candidates(amounts), 100000)
        assert isinstance(result, MatchResult)
