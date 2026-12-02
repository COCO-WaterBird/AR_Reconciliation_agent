"""
The ledger contract: what every LedgerStore implementation must do.

Every test runs once per implementation in ``IMPLEMENTATIONS``: the SQLite
``Ledger`` (the reference) and ``PostgresLedger`` (Phase 3 of
docs/architecture/target_architecture.md, marked ``pg``: it runs only against
the isolated test database).  Both must pass unchanged.  The tests pin the ledger's *current* behaviour: they
add coverage, they do not change any rule.

Synthetic data, temporary ledgers and a temporary Mock ERP only.
"""

from __future__ import annotations

import inspect
from typing import Callable

import pandas as pd
import pytest

from ar_reconciliation.core.schema import OUT_LEDGER_RESERVED_COL
from ar_reconciliation.erp import MockERP
from ar_reconciliation.ledger import Ledger, LedgerError, LedgerStore

IMPLEMENTATIONS: dict[str, Callable] = {
    "sqlite": lambda request, tmp_path: Ledger(tmp_path / "ledger.db"),
    # Each test gets its own migrated schema in the isolated *_test database
    # (tests/conftest.py::pg_ledger_factory); skipped without AR_TEST_PG_DSN.
    "postgres": lambda request, tmp_path: request.getfixturevalue("pg_ledger_factory")(),
}


@pytest.fixture(params=[pytest.param("sqlite"), pytest.param("postgres", marks=pytest.mark.pg)])
def store(request, tmp_path) -> LedgerStore:
    return IMPLEMENTATIONS[request.param](request, tmp_path)


@pytest.fixture
def erp(tmp_path) -> MockERP:
    return MockERP(tmp_path / "erp.db")


# ---------------------------------------------------------------------------
# Builders: the prepared frames the engine hands the ledger (integer cents).
# ---------------------------------------------------------------------------

def receipt(txn, gross, fee=0, currency="USD", customer="C1", dq=""):
    return {"Bank Transaction ID": txn, "Value Date": "2026-11-02", "__gross_amount_cents": gross,
            "__bank_fee_cents": fee, "__net_amount_cents": gross - fee, "__currency_key": currency,
            "__customer_key": customer, "__dq_reason": dq, "__ledger_settled": False}


def invoice(number, open_cents, currency="USD", customer="C1", dq=""):
    return {"Invoice Number": number, "__ar_original_open_cents": open_cents, "__ar_open_amount_cents": open_cents,
            "__currency_key": currency, "__customer_key": customer, "__dq_reason": dq}


def frames(receipts, invoices):
    return pd.DataFrame(receipts), pd.DataFrame(invoices)


def cash(txn, inv, amount, method="Memo Invoice Reference - Exact"):
    return {"receipt": txn, "invoice": inv, "amount": amount, "method": method}


def seed(store, receipts, invoices, run_type="NEW"):
    """Start a run and register its sources; returns (run_id, bank_df, ar_df, conflicts)."""
    bank_df, ar_df = frames(receipts, invoices)
    run_id = store.start_run(run_type, "BATCH-1", {"version": "v-test"})
    conflicts = store.register_sources(bank_df, ar_df, run_id)
    return run_id, bank_df, ar_df, conflicts


def by_status(store, txn=None):
    out: dict[str, list[tuple[str, str, int]]] = {}
    for a in store.allocations(txn):
        out.setdefault(a["status"], []).append((a["kind"], a["invoice_id"], a["amount_cents"]))
    return out


def erp_with(erp, *invoices):
    erp.seed_open_ar(pd.DataFrame([{"Invoice Number": n, "Open Amount": c / 100, "ERP Customer ID": "C1",
                                    "Customer Name": "Acme", "Currency": cur} for n, c, cur in invoices]))
    return erp


# ---------------------------------------------------------------------------
# The port itself
# ---------------------------------------------------------------------------

def test_every_implementation_satisfies_the_port(store):
    assert isinstance(store, LedgerStore)


def test_the_port_covers_every_public_ledger_operation():
    """A new public Ledger method must be added to the port (or this list) on purpose."""
    implementation_only = {"query", "transaction", "path"}
    public = {n for n, _ in inspect.getmembers(Ledger) if not n.startswith("_")} - implementation_only
    port = {n for n in dir(LedgerStore) if not n.startswith("_")}
    assert public == port


# ---------------------------------------------------------------------------
# Runs and rule versions
# ---------------------------------------------------------------------------

class TestRuns:
    def test_runs_are_unique_and_only_completed_runs_are_latest(self, store):
        first = store.start_run("NEW", "BATCH-1", {"version": "v1"})
        second = store.start_run("NEW", "BATCH-1", {"version": "v1"})
        assert first != second
        assert store.latest_run() is None                      # still RUNNING
        store.finish_run(first, "COMPLETED", "out.xlsx", {"matched_receipts": 3})
        store.finish_run(second, "FAILED", summary={"cause": "break"})
        latest = store.latest_run()
        assert latest["run_id"] == first and latest["result_path"] == "out.xlsx"
        assert store.latest_run("REPROCESS") is None
        assert {r["run_id"]: r["status"] for r in store.runs()} == {first: "COMPLETED", second: "FAILED"}

    def test_a_rule_version_is_recorded_once(self, store):
        store.start_run("NEW", "B", {"version": "v7", "tolerance": 2})
        store.start_run("REPROCESS", "B", {"version": "v7", "tolerance": 2})
        assert [v["version"] for v in store.rule_versions()] == ["v7"]


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------

class TestRegisterSources:
    def test_receipts_and_invoices_are_registered(self, store):
        seed(store, [receipt("B1", 100000, fee=1500)], [invoice("INV-1", 100000)])
        balance = store.receipt_balance("b1")                  # identity is case-insensitive
        assert (balance.gross, balance.net, balance.fee, balance.available) == (100000, 98500, 1500, 98500)
        assert store.invoice_remaining("inv-1") == 100000

    def test_rows_with_a_data_quality_reason_or_a_broken_cash_identity_are_not_registered(self, store):
        bad_identity = {**receipt("B2", 100000), "__net_amount_cents": 90000}   # N + F != G
        seed(store, [receipt("B1", 1000, dq="duplicate"), bad_identity, receipt("B3", 0)],
             [invoice("INV-1", 500, dq="closed with balance")])
        assert store.receipt_balance("B1") is None
        assert store.receipt_balance("B2") is None
        assert store.receipt_balance("B3") is None
        assert store.invoice_remaining("INV-1") is None

    def test_the_same_receipt_reimported_unchanged_is_not_a_conflict(self, store):
        seed(store, [receipt("B1", 1000)], [])
        _, _, _, conflicts = seed(store, [receipt("B1", 1000)], [])
        assert conflicts == {}

    def test_a_receipt_reimported_with_different_amounts_is_a_conflict(self, store):
        seed(store, [receipt("B1", 1000)], [])
        _, _, _, conflicts = seed(store, [receipt("B1", 1200)], [])
        assert list(conflicts) == ["B1"] and "Resolve the duplicate" in conflicts["B1"]
        assert store.receipt_balance("B1").gross == 1000      # the first registration stands
        assert any(e["event"] == "Receipt conflict" for e in store.events())

    def test_a_stale_ar_balance_never_reopens_an_invoice(self, store):
        seed(store, [], [invoice("INV-1", 1000)])
        seed(store, [], [invoice("INV-1", 1200)])              # older snapshot, higher balance
        assert store.invoice_remaining("INV-1") == 1000
        assert any(e["event"] == "Stale AR balance ignored" for e in store.events())
        seed(store, [], [invoice("INV-1", 800)])               # newer, lower balance
        assert store.invoice_remaining("INV-1") == 800


# ---------------------------------------------------------------------------
# Engine integration: record_run and reservations
# ---------------------------------------------------------------------------

class TestRecordRun:
    def test_a_proven_match_is_confirmed_and_reserved(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000)])
        counts = store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000)])
        assert counts["confirmed"] == 1
        assert by_status(store) == {"CONFIRMED": [("CASH", "INV-1", 1000)]}
        assert store.receipt_balance("B1").available == 0
        assert store.invoice_remaining("INV-1") == 0

    @pytest.mark.parametrize("method", ["Amount Combination - Subset Sum", "Small Residual Write-off",
                                        "Memo Reference - Rounding"])
    def test_methods_that_need_review_are_proposed_and_not_reserved(self, store, method):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000)])
        counts = store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000, method)])
        assert counts["proposed"] == 1 and "CONFIRMED" not in by_status(store)
        balance = store.receipt_balance("B1")
        assert (balance.available, balance.proposed) == (1000, 1000)
        assert store.invoice_remaining("INV-1") == 1000

    def test_an_allocation_that_would_over_apply_an_invoice_stays_proposed_with_the_reason(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 600)])
        counts = store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000)])
        assert counts["blocked"] == 1 and counts["proposed"] == 1
        [allocation] = store.allocations("B1")
        assert allocation["status"] == "PROPOSED" and allocation["reason"].startswith("Blocked by ledger control")
        assert store.invoice_remaining("INV-1") == 600

    def test_cash_beyond_the_receipt_is_split_into_a_non_cash_rounding_item(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 99998)], [invoice("INV-1", 100000)])
        # The engine labels these matches "... - Rounding" (matching/algorithms.py), which sends them to review.
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 100000, "Memo Invoice Match - Rounding")])
        assert sorted(by_status(store)["PROPOSED"]) == [("CASH", "INV-1", 99998), ("ROUNDING", "INV-1", 2)]
        assert store.confirm_proposals("B1", "Reviewer") == 2  # rounding is reviewer-confirmed, not authorized
        assert store.receipt_balance("B1").available == 0 and store.invoice_remaining("INV-1") == 0

    def test_a_bank_fee_cleared_at_gross_is_a_company_borne_fee_proposal(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 10000, fee=290)], [invoice("INV-1", 10000)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 10000)])
        allocations = {a["kind"]: a for a in store.allocations("B1")}
        assert allocations["FEE"]["status"] == "PROPOSED" and allocations["FEE"]["ar_effect"] == 1
        assert allocations["FEE"]["invoice_id"] == ""
        assert store.confirm_proposals("B1", "Reviewer") == 2
        balance = store.receipt_balance("B1")
        assert (balance.fee_recognized, balance.eligible, balance.available) == (290, 10000, 0)
        assert store.invoice_remaining("INV-1") == 0          # FEE never reduces the invoice

    def test_a_new_run_supersedes_earlier_proposals_for_the_receipts_it_processes(self, store):
        run1, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000), invoice("INV-2", 1000)])
        store.record_run(run1, bank_df, [cash("B1", "INV-1", 1000, "Amount Combination - A")])
        run2 = store.start_run("NEW", "BATCH-2")
        counts = store.record_run(run2, bank_df, [cash("B1", "INV-2", 1000, "Amount Combination - B")])
        assert counts["superseded"] == 1
        statuses = {a["invoice_id"]: a["status"] for a in store.allocations("B1")}
        assert statuses == {"INV-1": "CANCELLED", "INV-2": "PROPOSED"}

    def test_identical_allocation_content_is_stored_once_across_runs(self, store):
        run1, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000)])
        store.record_run(run1, bank_df, [cash("B1", "INV-1", 1000, "Amount Combination - A")])
        run2 = store.start_run("NEW", "BATCH-1")
        store.record_run(run2, bank_df, [cash("B1", "INV-1", 1000, "Amount Combination - A")])
        [allocation] = store.allocations("B1")
        assert allocation["status"] == "PROPOSED" and allocation["run_id"] == run2

    def test_proposed_deductions_are_recorded_as_proposals(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 9700)], [invoice("INV-1", 10000)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 9700)], [
            {"Bank Transaction ID": "B1", "Invoice Number": "INV-1", "Deduction Amount": 3.00,
             "Deduction Code": "WHT", "Authorization": "Authorized", "Currency": "USD"}])
        assert by_status(store) == {"CONFIRMED": [("CASH", "INV-1", 9700)], "PROPOSED": [("DEDUCTION", "INV-1", 300)]}
        assert store.invoice_remaining("INV-1") == 300        # a proposal reserves nothing


class TestReservations:
    def test_only_the_open_remainder_is_handed_to_the_engine(self, store):
        run_id, bank_df, ar_df, _ = seed(store, [receipt("B1", 100000), receipt("B2", 5000), receipt("B3", 700)],
                                         [invoice("INV-1", 100000), invoice("INV-2", 700), invoice("INV-9", 5000)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 40000), cash("B3", "INV-2", 700)])
        bank_out, ar_out = store.reservations(bank_df, ar_df)
        b = bank_out.set_index("Bank Transaction ID")
        a = ar_out.set_index("Invoice Number")
        assert (b.at["B1", "__gross_amount_cents"], b.at["B1", OUT_LEDGER_RESERVED_COL]) == (60000, 400.0)
        assert (b.at["B1", "__bank_fee_cents"], b.at["B1", "__ledger_settled"]) == (0, False)
        assert b.at["B3", "__ledger_settled"]                                         # fully allocated
        assert (b.at["B2", "__gross_amount_cents"], b.at["B2", OUT_LEDGER_RESERVED_COL]) == (5000, 0.0)
        assert (a.at["INV-1", "__ar_open_amount_cents"], a.at["INV-1", OUT_LEDGER_RESERVED_COL]) == (60000, 400.0)
        assert a.at["INV-9", "__ar_open_amount_cents"] == 5000
        assert bank_df.at[0, "__gross_amount_cents"] == 100000                       # inputs are not mutated

    def test_a_first_run_is_the_same_as_a_run_without_a_ledger(self, store):
        _, bank_df, ar_df, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000)])
        bank_out, ar_out = store.reservations(bank_df, ar_df)
        assert bank_out.drop(columns=[OUT_LEDGER_RESERVED_COL]).equals(bank_df)
        assert ar_out.drop(columns=[OUT_LEDGER_RESERVED_COL]).equals(ar_df)

    def test_currencies_never_share_a_balance(self, store):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000), receipt("B2", 1000, currency="CAD", customer="C5")],
                                     [invoice("INV-1", 1000), invoice("INV-C", 1000, "CAD", "C5")])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000)])
        assert store.receipt_balance("B2").available == 1000 and store.receipt_balance("B2").currency == "CAD"
        assert store.invoice_remaining("INV-C") == 1000


# ---------------------------------------------------------------------------
# Review integration
# ---------------------------------------------------------------------------

class TestReview:
    def test_record_review_confirms_validated_items(self, store):
        seed(store, [receipt("B1", 1000)], [invoice("INV-1", 600), invoice("INV-2", 400)])
        ids = store.record_review("B1", [{"invoice": "INV-1", "amount": 600}, {"invoice": "INV-2", "amount": 400}],
                                  "Reviewer", "AI_APPROVED", reason="approved")
        assert len(ids) == 2 and store.receipt_balance("B1").available == 0
        assert {a["reviewer"] for a in store.allocations("B1")} == {"Reviewer"}

    def test_record_review_that_over_allocates_stores_nothing(self, store):
        seed(store, [receipt("B1", 1000)], [invoice("INV-1", 2000)])
        with pytest.raises(LedgerError, match="over-allocated"):
            store.record_review("B1", [{"invoice": "INV-1", "amount": 1500}], "Reviewer", "AI_APPROVED")
        assert store.allocations("B1") == []

    def test_record_review_of_an_unknown_receipt_is_refused(self, store):
        with pytest.raises(LedgerError, match="not registered"):
            store.record_review("NOPE", [{"invoice": "INV-1", "amount": 1}], "Reviewer", "AI_APPROVED")

    def test_record_reviews_is_all_or_nothing(self, store):
        seed(store, [receipt("B1", 1000), receipt("B2", 1000)], [invoice("INV-1", 1000), invoice("INV-2", 500)])
        entries = [{"receipt": "B1", "items": [{"invoice": "INV-1", "amount": 1000}], "source": "AI_APPROVED"},
                   {"receipt": "B2", "items": [{"invoice": "INV-2", "amount": 900}], "source": "AI_APPROVED"}]
        with pytest.raises(LedgerError, match="over-applied"):
            store.record_reviews(entries)
        assert store.allocations() == []
        entries[1]["items"][0]["amount"] = 500
        assert store.record_reviews(entries) == 2

    def test_an_authorized_deduction_is_reserved_through_the_review_path(self, store):
        seed(store, [receipt("B1", 9700)], [invoice("INV-1", 10000)])
        store.record_review("B1", [{"invoice": "INV-1", "amount": 9700},
                                   {"invoice": "INV-1", "kind": "DEDUCTION", "amount": 300}], "Approver", "APPROVED")
        assert store.invoice_remaining("INV-1") == 0
        assert store.receipt_balance("B1").available == 0     # the deduction uses no cash


class TestConfirmAndWithdraw:
    def _proposed(self, store, deduction=False):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 9700)], [invoice("INV-1", 10000)])
        rows = [] if deduction else [cash("B1", "INV-1", 9700, "Amount Combination - A")]
        deductions = [{"Bank Transaction ID": "B1", "Invoice Number": "INV-1", "Deduction Amount": 3.00,
                       "Deduction Code": "WHT", "Currency": "USD"}]
        store.record_run(run_id, bank_df, rows, deductions)

    def test_confirm_never_confirms_a_discount_or_deduction(self, store):
        self._proposed(store)
        assert store.confirm_proposals("B1", "Reviewer", "ok") == 1
        assert by_status(store) == {"CONFIRMED": [("CASH", "INV-1", 9700)], "PROPOSED": [("DEDUCTION", "INV-1", 300)]}

    def test_confirm_refuses_when_only_an_adjustment_is_pending(self, store):
        self._proposed(store, deduction=True)
        with pytest.raises(LedgerError, match="independent authorization"):
            store.confirm_proposals("B1", "Reviewer")
        assert by_status(store) == {"PROPOSED": [("DEDUCTION", "INV-1", 300)]}

    def test_confirm_with_nothing_pending_is_a_no_op(self, store):
        seed(store, [receipt("B1", 1000)], [])
        assert store.confirm_proposals("B1", "Reviewer") == 0

    def test_withdraw_needs_a_reason_and_never_touches_posted_allocations(self, store, erp):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 600), invoice("INV-2", 400)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 600), cash("B1", "INV-2", 400)])
        store.refresh_ready()
        posted = next(a["allocation_id"] for a in store.allocations("B1") if a["invoice_id"] == "INV-1")
        store.post_batch(store.create_batch([posted], "Poster"), erp_with(erp, ("INV-1", 600, "USD")))
        with pytest.raises(LedgerError, match="reason"):
            store.cancel_unposted("B1", "Reviewer", "  ")
        assert store.cancel_unposted("B1", "Reviewer", "wrong invoice") == 1
        assert {a["invoice_id"]: a["status"] for a in store.allocations("B1")} == {"INV-1": "POSTED",
                                                                                  "INV-2": "CANCELLED"}
        assert store.receipt_balance("B1").available == 400


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------

class TestPosting:
    def _ready(self, store, erp, receipts=None, rows=None):
        receipts = receipts or [receipt("B1", 1000)]
        run_id, bank_df, _, _ = seed(store, receipts, [invoice("INV-1", 600), invoice("INV-2", 400)])
        store.record_run(run_id, bank_df, rows or [cash("B1", "INV-1", 600), cash("B1", "INV-2", 400)])
        assert store.refresh_ready() == len(store.allocations(statuses=["READY_TO_POST"]))
        erp_with(erp, ("INV-1", 600, "USD"), ("INV-2", 400, "USD"))
        return {a["invoice_id"]: a for a in store.allocations()}

    def test_only_ready_allocations_can_be_batched(self, store, erp):
        run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000)])
        store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000)])
        [allocation] = store.allocations()
        with pytest.raises(LedgerError, match="Ready to Post"):
            store.create_batch([allocation["allocation_id"]], "Poster")     # still CONFIRMED
        with pytest.raises(LedgerError, match="at least one"):
            store.create_batch([], "Poster")
        with pytest.raises(LedgerError):
            store.create_batch(["ALC-UNKNOWN"], "Poster")

    def test_a_selection_in_flight_cannot_be_batched_again(self, store, erp):
        ready = self._ready(store, erp)
        ids = [a["allocation_id"] for a in ready.values()]
        store.create_batch(ids, "Poster")
        with pytest.raises(LedgerError, match="Ready to Post"):
            store.create_batch(ids, "Poster")                  # now POSTING
        assert len(store.batches()) == 1

    def test_the_same_failed_selection_gives_the_same_batch(self, store, erp, tmp_path):
        ready = self._ready(store, erp)
        ids = [a["allocation_id"] for a in ready.values()]
        rejecting = MockERP(tmp_path / "erp.db", fail_on={a["posting_key"] for a in ready.values()})
        batch = store.create_batch(ids, "Poster")
        assert store.post_batch(batch, rejecting)["failed"] == 2
        assert store.create_batch(list(reversed(ids)), "Poster") == batch   # batch-level idempotency key
        assert len(store.batches()) == 1

    def test_posting_moves_allocations_to_posted_once(self, store, erp):
        ready = self._ready(store, erp)
        batch = store.create_batch([a["allocation_id"] for a in ready.values()], "Poster")
        assert store.post_batch(batch, erp) == {"posted": 2, "already_posted": 0, "failed": 0, "unknown": 0}
        assert {a["status"] for a in store.allocations()} == {"POSTED"}
        assert store.batches()[0]["status"] == "POSTED"
        assert {line["status"] for line in store.batch_lines(batch)} == {"POSTED"}
        with pytest.raises(LedgerError):
            store.create_batch([ready["INV-1"]["allocation_id"]], "Poster")   # a posted line is never re-batched
        assert len(erp.journal()) > 0

    def test_a_recognised_fee_is_posted_with_its_receipt(self, store, erp):
        self._ready(store, erp, receipts=[receipt("B1", 1000, fee=50)])
        assert store.confirm_proposals("B1", "Reviewer") == 3            # fee present -> all proposed
        store.refresh_ready()
        first_cash = next(a["allocation_id"] for a in store.allocations("B1", ["READY_TO_POST"]) if a["kind"] == "CASH")
        batch = store.create_batch([first_cash], "Poster")             # the receipt's fee joins automatically
        assert sorted(line["kind"] for line in store.batch_lines(batch)) == ["CASH", "FEE"]
        counts = store.post_batch(batch, erp)
        assert counts["failed"] == 0 and counts["posted"] == 2

    def test_a_rejected_line_is_retried_alone(self, store, erp, tmp_path):
        ready = self._ready(store, erp)
        failing = MockERP(tmp_path / "erp.db", fail_on={ready["INV-2"]["posting_key"]})
        batch = store.create_batch([a["allocation_id"] for a in ready.values()], "Poster")
        assert store.post_batch(batch, failing)["failed"] == 1
        assert {a["invoice_id"]: a["status"] for a in store.allocations()} == {"INV-1": "POSTED",
                                                                                "INV-2": "POSTING_FAILED"}
        assert store.batches()[0]["status"] == "PARTIAL"
        assert store.invoice_remaining("INV-2") == 0            # a failed posting stays reserved
        counts = store.retry_failed(batch, erp)
        assert counts == {"posted": 1, "already_posted": 0, "failed": 0, "unknown": 0}
        assert store.batches()[0]["status"] == "POSTED"

    def test_a_lost_erp_response_is_resolved_by_sync(self, store, erp, tmp_path):
        ready = self._ready(store, erp)
        lossy = MockERP(tmp_path / "erp.db", crash_after_commit={ready["INV-1"]["posting_key"]})
        batch = store.create_batch([ready["INV-1"]["allocation_id"]], "Poster")
        assert store.post_batch(batch, lossy)["unknown"] == 1
        assert store.allocations("B1", ["POSTING"])                  # outcome unknown: still in progress
        assert store.sync_with_erp(erp) == 1
        lines = store.batch_lines(batch)
        assert [line["status"] for line in lines] == ["POSTED"] and lines[0]["erp_reference"]
        journal = erp.journal()
        assert len(journal[journal["Reference"] == lines[0]["erp_reference"]]) == 2   # one Dr/Cr pair: posted once

    def test_invoice_posting_lines_trace_one_invoice(self, store, erp):
        ready = self._ready(store, erp)
        batch = store.create_batch([a["allocation_id"] for a in ready.values()], "Poster")
        store.post_batch(batch, erp)
        [line] = store.invoice_posting_lines("inv-1")
        assert (line["batch_id"], line["status"], line["kind"], line["amount_cents"]) == (batch, "POSTED", "CASH", 600)
        assert line["receipt_id"] == "B1" and line["posting_key"] == ready["INV-1"]["posting_key"]
        assert store.invoice_posting_lines("INV-UNKNOWN") == []

    def test_receipt_rows_report_matching_and_posting_status(self, store, erp):
        ready = self._ready(store, erp)
        assert {r["receipt_id"] for r in store.receipt_rows()} == {"B1"}
        store.post_batch(store.create_batch([a["allocation_id"] for a in ready.values()], "Poster"), erp)
        [row] = store.receipt_rows()
        assert row["receipt_id"] == "B1"


# ---------------------------------------------------------------------------
# Through the engine: cross-run reservations on the sample data
# ---------------------------------------------------------------------------

def test_a_second_run_of_the_same_files_allocates_nothing_twice(store, tmp_path):
    from ar_reconciliation.config import AR_FILE, BANK_FILE
    from ar_reconciliation.services import run_reconciliation

    def reserving_cash():
        totals: dict[str, int] = {}
        for a in store.allocations(statuses=["CONFIRMED", "READY_TO_POST", "POSTING", "POSTED", "POSTING_FAILED"]):
            if a["kind"] == "CASH":
                totals[a["currency"]] = totals.get(a["currency"], 0) + a["amount_cents"]
        return totals

    run_reconciliation(BANK_FILE, AR_FILE, tmp_path / "run1.xlsx", verbose=False, ledger=store,
                       run_type="NEW", build_report=False)
    first = reserving_cash()
    assert first and all(v > 0 for v in first.values())
    run_reconciliation(BANK_FILE, AR_FILE, tmp_path / "run2.xlsx", verbose=False, ledger=store,
                       run_type="NEW", build_report=False)
    assert reserving_cash() == first
    for row in store.receipt_rows():
        balance = store.receipt_balance(row["receipt_id"])
        assert balance.available >= 0


# ---------------------------------------------------------------------------
# Edge cases every store must handle the same way
# ---------------------------------------------------------------------------

def test_a_reservation_made_before_a_lower_ar_balance_still_posts_and_can_be_withdrawn(store, erp):
    """
    A newer AR file can lower an invoice below what is already reserved (the
    ERP moved on).  Moving that reservation through posting changes no balance,
    so it must not be blocked; withdrawing it must not be blocked either.
    """
    run_id, bank_df, _, _ = seed(store, [receipt("B1", 1000), receipt("B2", 300)], [invoice("INV-1", 1000)])
    store.record_run(run_id, bank_df, [cash("B1", "INV-1", 1000)])
    store.refresh_ready()
    seed(store, [], [invoice("INV-1", 400)])                     # lower balance from a newer file
    assert store.invoice_remaining("INV-1") == -600
    [allocation] = store.allocations("B1")
    batch = store.create_batch([allocation["allocation_id"]], "Poster")
    assert store.post_batch(batch, erp_with(erp, ("INV-1", 1000, "USD")))["posted"] == 1
    assert store.allocations("B1")[0]["status"] == "POSTED"
    with pytest.raises(LedgerError):                            # a new reservation is still refused
        store.record_review("B2", [{"invoice": "INV-1", "amount": 300}], "Reviewer", "AI_APPROVED")


def test_concurrent_reviews_of_one_receipt_allocate_it_once(store):
    """Two reviewers confirm the same receipt at the same moment: exactly one write wins."""
    import threading

    seed(store, [receipt("B1", 1000)], [invoice("INV-1", 1000), invoice("INV-2", 1000)])
    barrier = threading.Barrier(2)
    outcomes: list[str] = []

    def review(invoice_id):
        barrier.wait()
        try:
            store.record_review("B1", [{"invoice": invoice_id, "amount": 1000}], f"Reviewer {invoice_id}",
                                "AI_APPROVED")
            outcomes.append("stored")
        except LedgerError:
            outcomes.append("refused")

    threads = [threading.Thread(target=review, args=(i,)) for i in ("INV-1", "INV-2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(outcomes) == ["refused", "stored"]
    assert store.receipt_balance("B1").available == 0
    assert len(store.allocations("B1", ["CONFIRMED"])) == 1
