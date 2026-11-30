"""
Offline benchmark - before / after: what the structured inputs change.

Engineering validation only (tests and ``run_reconciliation.py --compare``);
the review app runs a single reconciliation on all available data and does
not show or store this comparison.

``run_with_comparison`` runs the same bank and AR files twice - the baseline
(the two required workbooks only) and the enriched run (plus the structured
inputs) - and measures both with the same definitions:

* **Automation rate** - receipts whose cash the engine applied without a
  reviewer, divided by in-scope receipts (report metric "Auto-Match Rate");
* **Review workload** - receipts with Review Status "Pending Review";
* **Receipts requiring investigation** - receipts the engine could not
  settle (each one LLM call when AI-assisted investigation is on);
* **Labeled scenario accuracy** - against a labeled ground-truth file
  (``expected_matches.csv``) only, never the whole batch: an automatic match
  is correct only when every allocation line (bank transaction, invoice,
  currency, amount in cents) agrees.

Amounts are reported per currency; nothing is added across currencies.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd

from ar_reconciliation.core.primitives import money_to_cents, normalize_key, normalize_text

__all__ = ["measure", "measure_accuracy", "comparison_frame", "run_with_comparison"]


def _cents(value: Any) -> int:
    try:
        return money_to_cents(value)
    except Exception:
        return 0


def _expected_lines(text: str) -> dict[str, int]:
    """'INV-1:5000.00;INV-2:3650.00' -> {INV1: 500000, INV2: 365000} (integer cents)."""
    lines: dict[str, int] = {}
    for part in str(text or "").split(";"):
        if ":" in part:
            invoice, amount = part.split(":", 1)
            key = normalize_key(invoice)
            lines[key] = lines.get(key, 0) + money_to_cents(amount)
    return lines


def _actual_lines(ar: pd.DataFrame, txn: str, receipt_applied: int | None = None
                  ) -> tuple[dict[str, int], set[str], bool]:
    """
    The receipt's applied lines from the result: invoice -> cents, the invoice
    currencies, and whether every line can be attributed to this receipt.

    A receipt applied to one invoice: the line is the receipt's own applied
    total (exact, even when other receipts also paid that invoice).  A receipt
    applied to several invoices: each line is the invoice's applied amount,
    which is attributable only when no other receipt paid that invoice;
    otherwise the split cannot be verified and the match does not count as
    correct.
    """
    lines: dict[str, int] = {}
    currencies: set[str] = set()
    attributable = True
    for _, row in ar.iterrows():
        matched = [t.strip().upper() for t in str(row.get("Matched Bank Transaction ID", "") or "").split(",") if t.strip()]
        if txn.upper() not in matched:
            continue
        cents = _cents(row.get("Applied Amount")) - (_cents(row.get("Approved Adjustment Amount"))
                                                     if "Approved Adjustment Amount" in row else 0)
        if len(matched) > 1:
            attributable = False
        lines[normalize_key(row["Invoice Number"])] = cents
        currencies.add(normalize_text(row.get("Currency", "")).upper())
    if len(lines) == 1 and receipt_applied is not None:
        return {next(iter(lines)): receipt_applied}, currencies, True
    return lines, currencies, attributable


def measure_accuracy(result_path: Path, expected: pd.DataFrame | None) -> dict[str, Any]:
    """
    Labeled scenario accuracy: an automatic match is correct only when every
    allocation line agrees - bank transaction, invoice, currency and the
    individual amount in cents.  The same invoices and the same total with a
    different split is wrong.  Covers only the labeled receipts.
    """
    if expected is None or expected.empty:
        return {"labeled": 0}
    bank = pd.read_excel(result_path, sheet_name="Processed Bank Receipts")
    ar = pd.read_excel(result_path, sheet_name="Reconciled Open AR")
    bank_by = {normalize_key(r["Bank Transaction ID"]): r for _, r in bank.iterrows()}
    agree = auto = auto_correct = 0
    for _, row in expected.iterrows():
        txn = normalize_text(row["bank_transaction_id"])
        receipt = bank_by.get(normalize_key(txn))
        if receipt is None:
            continue
        applied = _cents(receipt.get("AR Applied Amount Total"))
        actual = "Auto" if applied > 0 else "Review"
        correct = actual == row["expected_outcome"]
        if actual == "Auto":
            auto += 1
            wanted = _expected_lines(row.get("expected_allocations", ""))
            got, currencies, attributable = _actual_lines(ar, txn, applied)
            receipt_currency = normalize_text(receipt.get("Currency", "")).upper()
            correct = (correct and attributable and got == wanted and sum(wanted.values()) == applied
                       and currencies <= {receipt_currency})
            auto_correct += int(correct)
        agree += int(correct)
    return {"labeled": len(expected), "agree": agree, "auto": auto, "auto_correct": auto_correct}


def measure(result_path: Path, expected: pd.DataFrame | None = None) -> dict[str, Any]:
    from ar_reconciliation.reporting import build_report_model

    excel = pd.ExcelFile(result_path)
    sheets = {n: pd.read_excel(excel, n) for n in excel.sheet_names
              if n in {"Processed Bank Receipts", "Reconciled Open AR", "Unmatched Bank Receipts",
                       "AI Exception Review", "Approval Records", "Data Quality Checks", "Summary",
                       "Proposed Deductions"}}
    model = build_report_model(sheets)
    review = sheets.get("AI Exception Review", pd.DataFrame())
    llm_calls = int(review["Analysed By"].astype(object).fillna("").astype(str).str.startswith("LLM").sum()) \
        if "Analysed By" in review.columns else 0
    deductions = sheets.get("Proposed Deductions", pd.DataFrame())
    cash = model.metrics.cash_by_currency
    return {
        "receipts": model.metrics.total_receipts,
        "auto_matched": model.metrics.auto_matched,
        "automation_rate": model.metrics.auto_match_rate,
        "pending_review": model.metrics.pending_review,
        "needs_ai": len(sheets.get("Unmatched Bank Receipts", pd.DataFrame())),
        "llm_calls": llm_calls,
        "applied": dict(zip(cash["Currency"], cash["Applied to AR"])) if not cash.empty else {},
        "deductions_authorized": int((deductions.get("Authorization", pd.Series(dtype=str)) == "Authorized").sum()),
        "deductions_unauthorized": int((deductions.get("Authorization", pd.Series(dtype=str)) == "Unauthorized").sum()),
        "controls": model.control_status,
        "accuracy": measure_accuracy(result_path, expected),
    }


def _pct(value) -> str:
    return "N/A" if value is None else f"{value:.1%}"


def comparison_frame(before: dict, after: dict) -> pd.DataFrame:
    def ratio(acc: dict, num: str, den: str) -> float | None:
        return (acc[num] / acc[den]) if acc.get(den) else None

    def count(value: Any) -> int:
        return int(value or 0)

    reduction = count(before["pending_review"]) - count(after["pending_review"])
    rows = [
        ("Automatic match rate", _pct(before["automation_rate"]), _pct(after["automation_rate"]),
         "Receipts the engine applied without a reviewer / in-scope receipts (all receipts of the batch)."),
        ("Receipts matched automatically", before["auto_matched"], after["auto_matched"],
         "Deterministic engine (bank + AR, plus structured inputs in the enriched run)."),
        ("Manual review count (Pending Review)", before["pending_review"], after["pending_review"],
         "Receipts awaiting a reviewer decision."),
        ("Manual review reduction", "", reduction, "Baseline manual review count minus the enriched count."),
        ("Receipts requiring investigation", before["needs_ai"], after["needs_ai"],
         "Receipts the engine could not settle (Unmatched Bank Receipts)."),
    ]
    b_acc, a_acc = before["accuracy"], after["accuracy"]
    if a_acc.get("labeled"):
        n = a_acc["labeled"]
        rows.append((f"Labeled scenario accuracy ({n} labeled receipts)",
                     f"{_pct(ratio(b_acc, 'agree', 'labeled'))} ({b_acc.get('agree', 0)}/{b_acc.get('labeled', 0)})",
                     f"{_pct(ratio(a_acc, 'agree', 'labeled'))} ({a_acc.get('agree', 0)}/{n})",
                     f"Only the {n} receipts labeled in expected_matches.csv; not an accuracy for the whole batch. "
                     "Correct = expected outcome and, for an automatic match, every invoice, currency and allocation "
                     "amount."))
        rows.append(("Labeled automatic matches with exact allocations",
                     f"{b_acc.get('auto_correct', 0)}/{b_acc.get('auto', 0)}",
                     f"{a_acc.get('auto_correct', 0)}/{a_acc.get('auto', 0)}",
                     "Automatic matches among the labeled receipts whose per-invoice amounts all agree."))
    for currency in sorted(set(before["applied"]) | set(after["applied"])):
        rows.append((f"Cash applied to AR ({currency})", f"{before['applied'].get(currency, 0) / 100:,.2f}",
                     f"{after['applied'].get(currency, 0) / 100:,.2f}", "Per currency; never combined."))
    rows.append(("Deductions proposed (Authorized / Unauthorized)",
                 f"{before['deductions_authorized']} / {before['deductions_unauthorized']}",
                 f"{after['deductions_authorized']} / {after['deductions_unauthorized']}",
                 "Never applied automatically; a reviewer decides (G1)."))
    rows.append(("Financial controls", before["controls"], after["controls"], "Every currency."))
    return pd.DataFrame(rows, columns=["Metric", "Baseline (Bank + AR)", "Enriched", "Definition"])


def run_with_comparison(bank_path: Path | None, ar_path: Path | None, output_path: Path, inputs,
                        expected: Path | pd.DataFrame | None = None, verbose: bool = False,
                        evidence_dir: Path | None = None, ledger=None, erp=None):
    """
    Offline benchmark: the enriched run plus a throw-away baseline run.

    The enriched run is the normal reconciliation and writes ``output_path``
    unchanged.  The baseline (bank + AR only) is written to a temporary file,
    measured and deleted; nothing is added to the result workbook.  Returns
    the enriched result and the comparison frame.

    With a business ledger the enriched run goes through the ledger, while the
    comparison is measured on a ledger-free enriched run, so the before/after
    figures stay comparable however many runs the ledger has seen.
    """
    import tempfile

    from ar_reconciliation.services import run_reconciliation

    output_path = Path(output_path)
    if isinstance(expected, (str, Path)):
        expected = pd.read_csv(expected, keep_default_na=False)
    with tempfile.TemporaryDirectory(prefix="ar_benchmark_") as tmp:
        baseline_path = Path(tmp) / "baseline.xlsx"
        # The baseline workbook is only measured, never reported on.
        run_reconciliation(bank_path=bank_path, ar_path=ar_path, output_path=baseline_path, verbose=False,
                           build_report=False)
        if ledger is not None:
            from ar_reconciliation.services.lifecycle import new_run

            measured_path = Path(tmp) / "enriched_only.xlsx"
            run_reconciliation(bank_path=bank_path, ar_path=ar_path, output_path=measured_path, verbose=False,
                               enrichment_inputs=inputs, build_report=False)
            result = new_run(bank_path, ar_path, output_path, ledger, erp, inputs, verbose=verbose)
        else:
            measured_path = output_path
            result = run_reconciliation(bank_path=bank_path, ar_path=ar_path, output_path=output_path,
                                        verbose=verbose, enrichment_inputs=inputs, evidence_dir=evidence_dir)
        frame = comparison_frame(measure(baseline_path, expected), measure(measured_path, expected))
    return result, frame
