"""
A mock ERP sub-ledger for cash application (SQLite, its own file).

It is the system of record for balances, separate from the reconciliation
ledger:

* ``erp_invoices`` - open AR per invoice (seeded from an AR file once);
* ``erp_receipts`` - registered receipts and their Payment Clearing balance;
* ``erp_postings`` - one row per posting key (UNIQUE): a resend returns the
  stored reference and posts nothing;
* ``erp_journal`` - the double-entry lines of every posting.

Accounting (simplified sub-ledger, not a general ledger):

=====================  ==================================================
Cash Receipt Posting   Dr Cash (net) / Cr Payment Clearing (net), once
FEE (company-borne)    Dr Payment Processing Fees / Cr Payment Clearing
FEE (not AR-related)   Dr Bank Fees / Cr Fee Recovery (clearing untouched)
CASH application       Dr Payment Clearing / Cr Accounts Receivable
DISCOUNT / DEDUCTION / Dr Discounts & Allowances / Cr Accounts Receivable
ROUNDING
=====================  ==================================================

Every posting is validated against the ERP's *current* balances (invoice
open, clearing balance, currency) and rejected if it would over-apply, so a
stale local balance cannot over-apply AR.  Each line commits on its own;
``fail_on`` and ``crash_after_commit`` simulate failures for tests and demos.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.erp.adapter import PostingResult

__all__ = ["MockERP", "default_erp_path"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS erp_invoices (
    invoice_id TEXT PRIMARY KEY,
    invoice_number TEXT NOT NULL,
    customer_id TEXT NOT NULL DEFAULT '',
    customer_name TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL,
    original_cents INTEGER NOT NULL,
    open_cents INTEGER NOT NULL CHECK (open_cents >= 0),
    source_row TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS erp_receipts (
    receipt_id TEXT PRIMARY KEY,
    currency TEXT NOT NULL,
    net_cents INTEGER NOT NULL,
    clearing_cents INTEGER NOT NULL CHECK (clearing_cents >= 0),
    reference TEXT NOT NULL,
    registered_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS erp_postings (
    posting_key TEXT PRIMARY KEY,
    reference TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    invoice_id TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    posted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS erp_journal (
    line_id INTEGER PRIMARY KEY AUTOINCREMENT,
    reference TEXT NOT NULL,
    account TEXT NOT NULL,
    debit_cents INTEGER NOT NULL DEFAULT 0,
    credit_cents INTEGER NOT NULL DEFAULT 0,
    currency TEXT NOT NULL,
    memo TEXT NOT NULL DEFAULT ''
);
"""


def default_erp_path() -> Path:
    import os

    from ar_reconciliation.config import PROJECT_ROOT

    return Path(os.environ.get("AR_MOCK_ERP_PATH") or PROJECT_ROOT / "data" / "mock_erp" / "mock_erp.db")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _key(value: Any) -> str:
    """Ledger identity: trimmed, single-spaced, upper case; readable IDs (BTRX-000001, USD) are kept."""
    from ar_reconciliation.core.primitives import normalize_text

    return normalize_text(value).upper()


class MockERP:
    def __init__(self, path: Path | str | None = None, fail_on: set[str] | None = None,
                 crash_after_commit: set[str] | None = None) -> None:
        self.path = Path(path) if path else default_erp_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        #: posting keys that fail (simulated ERP rejection)
        self.fail_on = set(fail_on or ())
        #: posting keys whose response is "lost" after the ERP committed
        self.crash_after_commit = set(crash_after_commit or ())
        with self._connect() as con:
            con.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        con.row_factory = sqlite3.Row
        return con

    def _reference(self, con: sqlite3.Connection, prefix: str) -> str:
        count = con.execute("SELECT COUNT(*) FROM erp_postings").fetchone()[0] + con.execute(
            "SELECT COUNT(*) FROM erp_receipts").fetchone()[0]
        return f"{prefix}-{count + 1:07d}"

    # -- master data -----------------------------------------------------------------

    def seed_open_ar(self, ar_df: pd.DataFrame) -> int:
        """Load invoices the ERP does not know yet (existing balances are never overwritten)."""
        from ar_reconciliation.core.primitives import money_to_cents

        added = 0
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            for _, row in ar_df.iterrows():
                number = str(row.get("Invoice Number", "") or "").strip()
                if not number:
                    continue
                try:
                    cents = money_to_cents(row.get("Open Amount", 0))
                except Exception:
                    continue
                cur = con.execute(
                    "INSERT OR IGNORE INTO erp_invoices (invoice_id, invoice_number, customer_id, customer_name, currency, "
                    "original_cents, open_cents, source_row) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (_key(number), number, str(row.get("ERP Customer ID", "") or ""), str(row.get("Customer Name", "") or ""),
                     _key(row.get("Currency", "")), cents, max(cents, 0),
                     row.to_json(date_format="iso", default_handler=str)))
                added += cur.rowcount
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        return added

    def register_receipt(self, receipt_id: str, currency: str, net_cents: int) -> str:
        """Cash Receipt Posting, once per receipt; a second call returns the same reference."""
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT reference FROM erp_receipts WHERE receipt_id = ?", (_key(receipt_id),)).fetchone()
            if row is not None:
                con.execute("COMMIT")
                return row["reference"]
            reference = self._reference(con, "RCPT")
            con.execute("INSERT INTO erp_receipts (receipt_id, currency, net_cents, clearing_cents, reference, registered_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (_key(receipt_id), _key(currency), net_cents, net_cents, reference, _now()))
            self._journal(con, reference, currency, [("Cash", net_cents, 0), ("Payment Clearing", 0, net_cents)],
                          f"Cash receipt {receipt_id}")
            con.execute("COMMIT")
            return reference
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    @staticmethod
    def _journal(con, reference: str, currency: str, lines: list[tuple[str, int, int]], memo: str) -> None:
        for account, debit, credit in lines:
            con.execute("INSERT INTO erp_journal (reference, account, debit_cents, credit_cents, currency, memo) "
                        "VALUES (?, ?, ?, ?, ?, ?)", (reference, account, debit, credit, _key(currency), memo))

    # -- posting ------------------------------------------------------------------------

    def lookup(self, posting_key: str) -> dict[str, Any] | None:
        con = self._connect()
        try:
            row = con.execute("SELECT * FROM erp_postings WHERE posting_key = ?", (posting_key,)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def post(self, line: dict[str, Any]) -> PostingResult:
        key = line["posting_key"]
        existing = self.lookup(key)
        if existing is not None:
            return PostingResult(True, existing["reference"], duplicate=True)
        if key in self.fail_on:
            return PostingResult(False, error="Simulated ERP rejection (period closed / service unavailable).")
        kind, amount = line["kind"], int(line["amount_cents"])
        receipt_id, invoice_id, currency = _key(line["receipt_id"]), _key(line.get("invoice_id", "")), _key(line["currency"])
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            receipt = con.execute("SELECT * FROM erp_receipts WHERE receipt_id = ?", (receipt_id,)).fetchone()
            if receipt is None:
                raise _Reject(f"Receipt {receipt_id} is not registered in the ERP.")
            if receipt["currency"] != currency:
                raise _Reject(f"Currency {currency} does not match the receipt ({receipt['currency']}).")
            invoice = None
            if kind != "FEE":
                invoice = con.execute("SELECT * FROM erp_invoices WHERE invoice_id = ?", (invoice_id,)).fetchone()
                if invoice is None:
                    raise _Reject(f"Invoice {invoice_id} is not open AR in the ERP.")
                if invoice["currency"] != currency:
                    raise _Reject(f"Invoice {invoice_id} is in {invoice['currency']}, not {currency}.")
                if amount > invoice["open_cents"]:
                    raise _Reject(f"Invoice {invoice_id} has {invoice['open_cents'] / 100:,.2f} open in the ERP; "
                                  f"{amount / 100:,.2f} would over-apply it.")
            if kind == "CASH" and amount > receipt["clearing_cents"]:
                raise _Reject(f"Receipt {receipt_id} has {receipt['clearing_cents'] / 100:,.2f} unapplied in the ERP; "
                              f"{amount / 100:,.2f} would over-apply it.")
            reference = self._reference(con, "ERP-AP")
            memo = f"{kind} {receipt_id} {invoice_id}".strip()
            if kind == "FEE":
                if int(line.get("ar_effect", 1)):
                    con.execute("UPDATE erp_receipts SET clearing_cents = clearing_cents + ? WHERE receipt_id = ?", (amount, receipt_id))
                    lines = [("Payment Processing Fees", amount, 0), ("Payment Clearing", 0, amount)]
                else:
                    lines = [("Bank Fees", amount, 0), ("Fee Recovery", 0, amount)]
            elif kind == "CASH":
                con.execute("UPDATE erp_receipts SET clearing_cents = clearing_cents - ? WHERE receipt_id = ?", (amount, receipt_id))
                con.execute("UPDATE erp_invoices SET open_cents = open_cents - ? WHERE invoice_id = ?", (amount, invoice_id))
                lines = [("Payment Clearing", amount, 0), ("Accounts Receivable", 0, amount)]
            else:
                con.execute("UPDATE erp_invoices SET open_cents = open_cents - ? WHERE invoice_id = ?", (amount, invoice_id))
                lines = [("Discounts & Allowances" if kind != "ROUNDING" else "Rounding Differences", amount, 0),
                         ("Accounts Receivable", 0, amount)]
            con.execute("INSERT INTO erp_postings (posting_key, reference, kind, receipt_id, invoice_id, currency, amount_cents, "
                        "posted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (key, reference, kind, receipt_id, invoice_id, currency, amount, _now()))
            self._journal(con, reference, currency, lines, memo)
            con.execute("COMMIT")
        except _Reject as exc:
            con.execute("ROLLBACK")
            return PostingResult(False, error=str(exc))
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()
        if key in self.crash_after_commit:
            raise ConnectionError("Simulated lost response after the ERP committed the posting.")
        return PostingResult(True, reference)

    # -- read models ------------------------------------------------------------------

    def open_ar(self) -> pd.DataFrame:
        con = self._connect()
        try:
            return pd.read_sql_query("SELECT invoice_number AS 'Invoice Number', customer_id AS 'ERP Customer ID', "
                                     "currency AS Currency, original_cents / 100.0 AS 'Original Open', open_cents / 100.0 "
                                     "AS 'ERP Open Amount' FROM erp_invoices ORDER BY invoice_number", con)
        finally:
            con.close()

    def receipts(self) -> pd.DataFrame:
        con = self._connect()
        try:
            return pd.read_sql_query("SELECT receipt_id AS 'Receipt ID', currency AS Currency, net_cents / 100.0 AS 'Net Cash', "
                                     "clearing_cents / 100.0 AS 'ERP Unapplied (Clearing)', reference AS 'Receipt Reference' "
                                     "FROM erp_receipts ORDER BY receipt_id", con)
        finally:
            con.close()

    def journal(self) -> pd.DataFrame:
        con = self._connect()
        try:
            return pd.read_sql_query("SELECT reference AS Reference, account AS Account, debit_cents / 100.0 AS Debit, "
                                     "credit_cents / 100.0 AS Credit, currency AS Currency, memo AS Memo FROM erp_journal "
                                     "ORDER BY line_id", con)
        finally:
            con.close()

    def export_open_ar(self, target: Path) -> Path:
        """
        Write the ERP's current open AR as an 'Open AR' workbook for the next run
        (ERP balance synchronisation).  The source columns of each invoice are
        kept; only Open Amount is the ERP's current balance.  Settled invoices
        are left out, as an ERP open-AR extract would.
        """
        import json

        con = self._connect()
        try:
            rows = con.execute("SELECT * FROM erp_invoices WHERE open_cents > 0 ORDER BY invoice_number").fetchall()
        finally:
            con.close()
        records = []
        for row in rows:
            record = json.loads(row["source_row"]) if row["source_row"] else {}
            record.update({"Invoice Number": row["invoice_number"], "Open Amount": row["open_cents"] / 100})
            records.append(record)
        frame = pd.DataFrame(records)
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        frame.to_excel(target, sheet_name="Open AR", index=False)
        return target


class _Reject(Exception):
    pass
