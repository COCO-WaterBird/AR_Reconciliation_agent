"""
The business ledger's port: the operations callers may rely on.

``Ledger`` (store.py, SQLite) is the reference implementation.  A second
implementation (PostgreSQL, docs/architecture/target_architecture.md Phase 3)
must pass the same contract suite, ``tests/test_ledger_contract.py``, so the
engine, the review workflow, the posting cycle and the UI can use either one
unchanged.

The contract, in short (integer cents, one currency per receipt):

* ``N + F = G`` per receipt; ``A = E - C - P >= 0``; per invoice
  ``remaining = known open - posted since recorded - reserving unposted >= 0``.
* A write that would break an invariant stores nothing (``record_review``,
  ``record_reviews``, ``confirm_proposals`` raise :class:`LedgerError`) or keeps
  the allocations as PROPOSED with the reason (``record_run``).
* Identical allocation content is stored once (fingerprint); each allocation
  has a stable posting key; one live posting line per allocation; a posted
  allocation never changes.
* Discount and deduction proposals reach CONFIRMED only through the
  authorized apply path (``record_review`` / ``record_reviews``), never through
  ``confirm_proposals``.

Raw SQL (``query``, ``transaction``) is deliberately not part of the port: it
is an implementation detail of each store.
"""

from __future__ import annotations

from typing import Any, Iterable, Protocol, runtime_checkable

__all__ = ["LedgerStore"]


@runtime_checkable
class LedgerStore(Protocol):
    # -- runs and rule versions ------------------------------------------------------
    def start_run(self, run_type: str, batch_id: str, rules: dict[str, Any] | None = None,
                  bank_file: str = "", ar_file: str = "") -> str: ...

    def finish_run(self, run_id: str, status: str, result_path: str = "", summary: dict | None = None) -> None: ...

    def runs(self) -> list[dict[str, Any]]: ...

    def latest_run(self, run_type: str | None = None) -> dict[str, Any] | None: ...

    def rule_versions(self) -> list[dict[str, Any]]: ...

    # -- sources and balances ------------------------------------------------------
    def register_sources(self, bank_df, ar_df, run_id: str) -> dict[str, str]: ...

    def receipt_balance(self, receipt_id: str): ...

    def invoice_remaining(self, invoice: str) -> int | None: ...

    # -- engine integration ---------------------------------------------------------
    def reservations(self, bank_df, ar_df): ...

    def record_run(self, run_id: str, bank_df, allocation_rows: list[dict[str, Any]],
                   deduction_rows: list[dict[str, Any]] | None = None) -> dict[str, int]: ...

    # -- review integration ---------------------------------------------------------
    def record_review(self, receipt_id: str, items: list[dict[str, Any]], reviewer: str, source: str,
                      reason: str = "", evidence: str = "", original: str = "", run_id: str = "") -> list[str]: ...

    def record_reviews(self, entries: list[dict[str, Any]], run_id: str = "") -> int: ...

    def confirm_proposals(self, receipt_id: str, reviewer: str, reason: str = "") -> int: ...

    def cancel_unposted(self, receipt_id: str, reviewer: str, reason: str) -> int: ...

    # -- read models ---------------------------------------------------------------
    def allocations(self, receipt_id: str | None = None, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]: ...

    def receipt_rows(self) -> list[dict[str, Any]]: ...

    def events(self, limit: int = 200) -> list[dict[str, Any]]: ...

    def batches(self) -> list[dict[str, Any]]: ...

    def batch_lines(self, batch_id: str) -> list[dict[str, Any]]: ...

    def invoice_posting_lines(self, invoice: str) -> list[dict[str, Any]]: ...

    # -- posting --------------------------------------------------------------------
    def refresh_ready(self) -> int: ...

    def create_batch(self, allocation_ids: Iterable[str], created_by: str) -> str: ...

    def post_batch(self, batch_id: str, erp) -> dict[str, int]: ...

    def retry_failed(self, batch_id: str, erp) -> dict[str, int]: ...

    def sync_with_erp(self, erp) -> int: ...
