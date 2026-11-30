"""
The ERP boundary.

The reconciliation system never writes ERP tables; it talks to an ERP only
through this interface.  ``MockERP`` (mock_erp.py) implements it over its own
SQLite file.  A real connector (SAP, Oracle, NetSuite, Dynamics) would
implement the same five calls; none is included.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import pandas as pd

__all__ = ["PostingResult", "ERPAdapter"]


@dataclass
class PostingResult:
    ok: bool
    reference: str = ""
    error: str = ""
    #: The ERP already held this posting key: the stored reference is returned
    #: and nothing is posted again.
    duplicate: bool = False


class ERPAdapter(Protocol):
    def register_receipt(self, receipt_id: str, currency: str, net_cents: int) -> str:
        """Cash Receipt Posting (Dr Cash / Cr Payment Clearing at net), once per receipt."""

    def post(self, line: dict[str, Any]) -> PostingResult:
        """Cash Application / fee / adjustment posting for one allocation, idempotent by posting_key."""

    def lookup(self, posting_key: str) -> dict[str, Any] | None:
        """The ERP's record of a posting key, if it was posted."""

    def open_ar(self) -> pd.DataFrame:
        """Current open AR (invoice, customer, currency, open amount)."""

    def receipts(self) -> pd.DataFrame:
        """Registered receipts with their unapplied (clearing) balance."""
