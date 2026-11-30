"""
The ledger's reviewer-confirm entry point must not bypass maker-checker.

A discount or deduction proposal (E1/G1) is confirmed only through the
authorized apply path (AR Analyst submits, a different Finance Approver
approves, then Apply Approved Decisions).  A plain "confirm" on the Posting
page must leave it PROPOSED.  Synthetic demo data, temporary ledger only.
"""

from __future__ import annotations

import pytest

from ar_reconciliation.agent.deductions import record_deduction_decision
from ar_reconciliation.agent.workflow import apply_decisions
from ar_reconciliation.config import AR_FILE, BANK_FILE, SAMPLE_DIR
from ar_reconciliation.enrichment import load_inputs
from ar_reconciliation.ledger import Ledger, LedgerError
from ar_reconciliation.services import run_reconciliation

DEMO = SAMPLE_DIR / "enriched"
TXN = "BTRX-000158"
WHT = "DED-BTRX-000158-INV-900175"


@pytest.fixture
def run(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    out = tmp_path / "result.xlsx"
    inputs = load_inputs(DEMO / "customer_master.csv", DEMO / "contract_schedule.csv", DEMO / "remittance_advice.csv")
    run_reconciliation(bank_path=BANK_FILE, ar_path=AR_FILE, output_path=out, verbose=False,
                       enrichment_inputs=inputs, ledger=ledger, run_type="NEW")
    return out, ledger


def _deductions(ledger: Ledger) -> list[dict]:
    return [a for a in ledger.allocations(TXN) if a["kind"] == "DEDUCTION"]


def test_reviewer_confirm_does_not_confirm_an_unauthorized_deduction(run):
    _, ledger = run
    assert [d["status"] for d in _deductions(ledger)] == ["PROPOSED"]
    # The receipt's cash was confirmed by the engine; only the deduction is pending.
    with pytest.raises(LedgerError, match="independent authorization"):
        ledger.confirm_proposals(TXN, "A. Analyst", "looks fine")
    assert [d["status"] for d in _deductions(ledger)] == ["PROPOSED"]   # not reserved, not postable
    ledger.refresh_ready()
    assert all(a["kind"] != "DEDUCTION" for a in ledger.allocations(TXN, ["READY_TO_POST", "POSTED"]))


def test_authorized_deduction_is_confirmed_by_the_apply_path(run):
    out, ledger = run
    record_deduction_decision(out, WHT, "SUBMIT", "A. Analyst", "WHT 3% allowed by SC-2026-015")
    record_deduction_decision(out, WHT, "APPROVE", "F. Approver", "Within contract limit", role="Finance Approver")
    apply_decisions(out, scope=[TXN], ledger=ledger)
    statuses = [d["status"] for d in _deductions(ledger)]
    assert statuses == ["CONFIRMED"], statuses                      # once, via authorization
