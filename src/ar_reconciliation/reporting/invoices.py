"""
AR invoice view: invoice-level clearance from the SAME data as the bank view.

No matching, no recalculation of allocations.  Two existing sources, each
labelled with its lifecycle stage:

* **This run (projected)** - the ``Reconciled Open AR`` sheet, read through
  :func:`metrics.ar_remaining`: opening balance for this run (file Open Amount
  minus earlier-run ledger allocations), cash applied, authorized non-cash
  adjustments and the projected remaining balance.  The AR status is derived
  from these figures and is a projection, not ERP clearance.
* **Business ledger (all runs)** - the ``allocations`` table: amounts by
  lifecycle stage (Proposed, Confirmed - Not Posted, Posted to ERP), cash and
  non-cash kept apart.  Bank fees (``FEE``) never reduce an invoice.

Two scopes, never mixed:

* **Current run** - ``AR Status (Projected)``: what this run did to the balance
  still open for it.  ``Previously Allocated`` there means *outside this run's
  scope* (earlier runs already allocated the whole open amount); it is a scope
  marker, not a clearance status.
* **Overall (all runs)** - ``AR Status (Overall)``: the invoice's cumulative
  projected position, Open Amount at Import against everything allocated so
  far (earlier runs + this run).  ``Prior Allocation`` (Full / Partial) flags
  earlier-run allocations; it overlaps the statuses and is never a category of
  its own.

Allocation history (ledger stages) and Posting Status are separate dimensions:
an invoice can be Fully Cleared (projected) while its allocations are still
Confirmed - Not Posted.

All amounts are integer cents.  Nothing is added across currencies.
"""

from __future__ import annotations

import pandas as pd

from ar_reconciliation.ledger.store import UNPOSTED_RESERVING
from ar_reconciliation.reporting.metrics import ar_remaining, rate
from ar_reconciliation.reporting.statuses import cents, text

__all__ = ["AR_STATUSES", "SCOPE_STATUSES", "OVERALL_STATUSES", "POSTING_STATUSES", "invoice_status",
           "overall_status", "invoice_view", "invoice_summary", "overall_summary"]

AR_STATUSES = ("Fully Cleared", "Partially Cleared", "Uncleared", "Previously Allocated", "Credit Balance")
#: Invoices with a positive balance open for this run: the clearance-rate scope.
SCOPE_STATUSES = ("Fully Cleared", "Partially Cleared", "Uncleared")
#: Cumulative (all runs) status; "No Open Balance" = zero Open Amount at import.
OVERALL_STATUSES = ("Fully Cleared", "Partially Cleared", "Uncleared", "Credit Balance", "No Open Balance")
POSTING_STATUSES = ("Not Confirmed", "Proposed Only", "Confirmed - Not Posted", "Partially Posted", "Posted",
                    "Posting Failed")
_LEDGER_COLUMNS = ("Proposed Cash (Ledger)", "Confirmed Cash - Not Posted (Ledger)", "Posted Cash (ERP)",
                   "Confirmed Non-cash - Not Posted (Ledger)", "Posted Non-cash (ERP)")
_NONCASH = ("DISCOUNT", "DEDUCTION", "ROUNDING", "FX")
_DISPUTED = {"disputed", "on hold"}


def invoice_status(file_open: int, opening: int, remaining: int) -> str:
    """Projected AR status for this run (integer cents, exact: the amount tolerance is 0 cents)."""
    if file_open < 0:
        return "Credit Balance"
    if opening <= 0:
        return "Previously Allocated"          # nothing left open for this run
    if remaining == 0:
        return "Fully Cleared"
    if remaining < opening:
        return "Partially Cleared"
    return "Uncleared"


def overall_status(file_open: int, remaining: int) -> str:
    """
    Cumulative projected AR status (all runs): Open Amount at Import against the
    projected remaining balance after earlier-run and this-run allocations.
    Exact to the cent.  Projected: before ERP posting.
    """
    if file_open < 0:
        return "Credit Balance"
    if file_open == 0:
        return "No Open Balance"
    if remaining <= 0:
        return "Fully Cleared"
    if remaining < file_open:
        return "Partially Cleared"
    return "Uncleared"


def _prior_allocation(file_open: int, reserved: int) -> str:
    if reserved <= 0:
        return ""
    return "Full" if reserved >= file_open > 0 else "Partial"


def _posting_status(rows: pd.DataFrame) -> str:
    live = rows[rows["status"] != "CANCELLED"]
    reserving = live[live["status"] != "PROPOSED"]
    if reserving.empty:
        return "Proposed Only" if not live.empty else "Not Confirmed"
    if (reserving["status"] == "POSTING_FAILED").any():
        return "Posting Failed"
    posted = (reserving["status"] == "POSTED")
    if posted.all():
        return "Posted"
    return "Partially Posted" if posted.any() else "Confirmed - Not Posted"


def _ledger_by_invoice(allocations: pd.DataFrame | None) -> dict[str, dict]:
    if allocations is None or allocations.empty:
        return {}
    frame = allocations[(allocations["kind"] != "FEE") & (allocations["invoice_id"].astype(str) != "")]
    out: dict[str, dict] = {}
    for invoice, rows in frame.groupby(frame["invoice_id"].astype(str).str.upper()):
        def total(kinds: tuple[str, ...], statuses: tuple[str, ...]) -> int:
            mask = rows["kind"].isin(kinds) & rows["status"].isin(statuses)
            return int(rows.loc[mask, "amount_cents"].sum())

        out[invoice] = {
            "Proposed Cash (Ledger)": total(("CASH",), ("PROPOSED",)),
            "Confirmed Cash - Not Posted (Ledger)": total(("CASH",), UNPOSTED_RESERVING),
            "Posted Cash (ERP)": total(("CASH",), ("POSTED",)),
            "Confirmed Non-cash - Not Posted (Ledger)": total(_NONCASH, UNPOSTED_RESERVING),
            "Posted Non-cash (ERP)": total(_NONCASH, ("POSTED",)),
            "Posting Status": _posting_status(rows),
            "_receipts": set(rows.loc[rows["status"] != "CANCELLED", "receipt_id"].astype(str)),
        }
    return out


def invoice_view(ar: pd.DataFrame, aging_detail: pd.DataFrame | None = None,
                 allocations: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per AR invoice; amount columns in integer cents."""
    columns = ["Invoice Number", "ERP Customer ID", "Customer Name", "Invoice Date", "Due Date", "Currency",
               "Original Invoice Amount", "Open Amount at Import", "Previously Allocated (Ledger)",
               "Opening Balance (This Run)", "Cash Applied (This Run)", "Authorized Adjustments (This Run)",
               "Projected Remaining Balance", "Credit Balance", "AR Status (Projected)", "AR Status (Overall)",
               "Prior Allocation", "Disputed / On Hold",
               "Proposed Cash (Ledger)", "Confirmed Cash - Not Posted (Ledger)", "Posted Cash (ERP)",
               "Confirmed Non-cash - Not Posted (Ledger)", "Posted Non-cash (ERP)", "Posting Status",
               "Aging Bucket", "Related Receipt IDs"]
    if ar is None or ar.empty:
        return pd.DataFrame(columns=columns)
    balances = ar_remaining(ar)
    ledger = _ledger_by_invoice(allocations)
    buckets = {}
    if aging_detail is not None and not aging_detail.empty:
        buckets = {(str(r["Invoice Number"]).upper(), r["Currency"]): r["Aging Bucket"] for _, r in aging_detail.iterrows()}
    rows = []
    for index, row in ar.iterrows():
        b = balances.loc[index]
        number = text(row.get("Invoice Number"))
        currency = text(row.get("Currency")).upper()
        led = ledger.get(number.upper(), {})
        receipts = {r.strip() for r in text(row.get("Matched Bank Transaction ID")).split(",") if r.strip()}
        receipts |= led.get("_receipts", set())
        disputed = bool(text(row.get("Dispute Reason"))) or text(row.get("AR Status")).lower() in _DISPUTED or (
            text(row.get("Reconciliation Status")).lower() in _DISPUTED)
        original = row.get("Invoice Original Amount")
        rows.append({
            "Invoice Number": number,
            "ERP Customer ID": text(row.get("ERP Customer ID")),
            "Customer Name": text(row.get("Customer Name")),
            "Invoice Date": row.get("Invoice Date"),
            "Due Date": row.get("Due Date"),
            "Currency": currency,
            "Original Invoice Amount": None if original is None or pd.isna(original) else cents(original),
            "Open Amount at Import": int(b["file_open"]),
            "Previously Allocated (Ledger)": int(b["reserved"]),
            "Opening Balance (This Run)": int(b["opening"]),
            "Cash Applied (This Run)": int(b["applied"]),
            "Authorized Adjustments (This Run)": int(b["adjustment"]),
            "Projected Remaining Balance": int(b["remaining"]),
            "Credit Balance": int(b["credit"]),
            "AR Status (Projected)": invoice_status(int(b["file_open"]), int(b["opening"]), int(b["remaining"])),
            "AR Status (Overall)": overall_status(int(b["file_open"]), int(b["remaining"])),
            "Prior Allocation": _prior_allocation(int(b["file_open"]), int(b["reserved"])),
            "Disputed / On Hold": "Yes" if disputed else "",
            **{k: led.get(k, 0) for k in _LEDGER_COLUMNS},
            "Posting Status": led.get("Posting Status", "Not Confirmed"),
            "Aging Bucket": buckets.get((number.upper(), currency), ""),
            "Related Receipt IDs": ", ".join(sorted(receipts)),
        })
    return pd.DataFrame(rows, columns=columns)


def invoice_summary(view: pd.DataFrame) -> pd.DataFrame:
    """
    Per currency.  Clearance metrics cover invoices with a positive balance
    open for this run (SCOPE_STATUSES): Previously Allocated invoices and their
    prior allocations, and credit balances, are outside both numerator and
    denominator and are reported in their own columns.

    * Count Clearance Rate  = Fully Cleared / invoices in scope.
    * Amount Clearance Rate = (cash applied + authorized adjustments) / beginning open AR (this run).
    A zero denominator gives None ("Not Applicable"), never 0% or 100%.
    """
    columns = ["Currency", "Invoices in Scope", "Fully Cleared", "Partially Cleared", "Uncleared",
               "Count Clearance Rate", "Beginning Open AR (This Run)", "Cash Applied (This Run)",
               "Authorized Adjustments (This Run)", "Projected Remaining AR", "Amount Clearance Rate",
               "Previously Allocated Invoices", "Previously Allocated Amount", "Credit Balance Invoices",
               "Credit Balance Amount", "Proposed Cash (Ledger)", "Confirmed Cash - Not Posted (Ledger)",
               "Posted Cash (ERP)", "Confirmed Non-cash - Not Posted (Ledger)", "Posted Non-cash (ERP)"]
    if view is None or view.empty:
        return pd.DataFrame(columns=columns)
    out = []
    for currency, group in view.groupby("Currency", sort=True):
        scope = group[group["AR Status (Projected)"].isin(SCOPE_STATUSES)]
        prior = group[group["AR Status (Projected)"] == "Previously Allocated"]
        credit = group[group["AR Status (Projected)"] == "Credit Balance"]
        beginning = int(scope["Opening Balance (This Run)"].sum())
        cash = int(scope["Cash Applied (This Run)"].sum())
        adjustments = int(scope["Authorized Adjustments (This Run)"].sum())
        counts = scope["AR Status (Projected)"].value_counts()
        out.append({
            "Currency": currency,
            "Invoices in Scope": len(scope),
            **{s: int(counts.get(s, 0)) for s in SCOPE_STATUSES},
            "Count Clearance Rate": rate(int(counts.get("Fully Cleared", 0)), len(scope)),
            "Beginning Open AR (This Run)": beginning,
            "Cash Applied (This Run)": cash,
            "Authorized Adjustments (This Run)": adjustments,
            "Projected Remaining AR": int(scope["Projected Remaining Balance"].sum()),
            "Amount Clearance Rate": rate(cash + adjustments, beginning),
            "Previously Allocated Invoices": len(prior),
            "Previously Allocated Amount": int(prior["Previously Allocated (Ledger)"].sum()),
            "Credit Balance Invoices": len(credit),
            "Credit Balance Amount": int(credit["Credit Balance"].sum()),
            **{k: int(group[k].sum()) for k in _LEDGER_COLUMNS},
        })
    return pd.DataFrame(out, columns=columns)


def overall_summary(view: pd.DataFrame) -> pd.DataFrame:
    """
    Per currency, all runs (cumulative, projected before ERP posting).

    * Status counts use ``AR Status (Overall)`` and add up to Total Invoices.
    * ``Invoices with Prior Allocation`` overlaps the status counts (an invoice
      partly allocated by an earlier run can be Partially or Fully Cleared now);
      it is never added to them.
    * Scope for the rates: invoices with a positive Open Amount at Import.
      Count rate = Overall Fully Cleared / scope; amount rate = (prior
      allocations + this-run cash + authorized adjustments) / Open AR at import.
      A zero denominator gives None ("Not Applicable").
    * ``Tie-out Difference`` = Open AR at import - prior allocations - this-run
      cash - adjustments - remaining AR, over the scope; it must be 0 (no
      double-counted or missing balance).
    """
    columns = ["Currency", "Total Invoices", "Overall Fully Cleared", "Overall Partially Cleared",
               "Overall Uncleared", "Credit Balance Invoices", "No Open Balance Invoices",
               "Invoices with Prior Allocation", "Previously Fully Allocated", "Open AR at Import",
               "Previously Allocated Amount", "Cash Applied (This Run)", "Authorized Adjustments (This Run)",
               "Overall Remaining AR", "Overall Count Clearance Rate", "Overall Amount Clearance Rate",
               "Tie-out Difference", *_LEDGER_COLUMNS]
    if view is None or view.empty:
        return pd.DataFrame(columns=columns)
    out = []
    for currency, group in view.groupby("Currency", sort=True):
        status = group["AR Status (Overall)"]
        scope = group[group["Open Amount at Import"] > 0]
        open_ar = int(scope["Open Amount at Import"].sum())
        prior = int(scope["Previously Allocated (Ledger)"].sum())
        cash = int(scope["Cash Applied (This Run)"].sum())
        adjustments = int(scope["Authorized Adjustments (This Run)"].sum())
        remaining = int(scope["Projected Remaining Balance"].sum())
        fully = int((scope["AR Status (Overall)"] == "Fully Cleared").sum())
        out.append({
            "Currency": currency,
            "Total Invoices": len(group),
            "Overall Fully Cleared": int((status == "Fully Cleared").sum()),
            "Overall Partially Cleared": int((status == "Partially Cleared").sum()),
            "Overall Uncleared": int((status == "Uncleared").sum()),
            "Credit Balance Invoices": int((status == "Credit Balance").sum()),
            "No Open Balance Invoices": int((status == "No Open Balance").sum()),
            "Invoices with Prior Allocation": int((group["Prior Allocation"] != "").sum()),
            "Previously Fully Allocated": int((group["Prior Allocation"] == "Full").sum()),
            "Open AR at Import": open_ar,
            "Previously Allocated Amount": prior,
            "Cash Applied (This Run)": cash,
            "Authorized Adjustments (This Run)": adjustments,
            "Overall Remaining AR": remaining,
            "Overall Count Clearance Rate": rate(fully, len(scope)),
            "Overall Amount Clearance Rate": rate(prior + cash + adjustments, open_ar),
            "Tie-out Difference": open_ar - prior - cash - adjustments - remaining,
            **{k: int(group[k].sum()) for k in _LEDGER_COLUMNS},
        })
    return pd.DataFrame(out, columns=columns)
