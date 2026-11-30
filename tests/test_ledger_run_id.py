"""Ledger run IDs are unique, even for runs of the same batch in the same second (temporary ledger only)."""

from __future__ import annotations

import re

from ar_reconciliation.ledger import Ledger
from ar_reconciliation.ledger import store


def test_same_batch_same_second_gets_distinct_run_ids(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    ids = [ledger.start_run("NEW", "BATCH-SAME") for _ in range(20)]          # well within one second
    assert len(set(ids)) == 20
    assert all(re.fullmatch(r"RUN-\d{14}-[0-9A-F]{6}", i) for i in ids)       # format unchanged


def test_a_taken_suffix_is_redrawn(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.db")
    draws = iter(["abc123", "abc123", "def456"])
    monkeypatch.setattr(store.secrets, "token_hex", lambda n: next(draws))
    first = ledger.start_run("NEW", "BATCH-SAME")
    second = ledger.start_run("NEW", "BATCH-SAME")
    assert first.endswith("-ABC123")
    if first[:18] == second[:18]:                                             # same second: suffix redrawn
        assert second.endswith("-DEF456")
    assert first != second
