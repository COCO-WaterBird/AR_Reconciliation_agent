"""
Batch scope (period, AR as-of, warnings) and spreadsheet text safety.
"""

from __future__ import annotations

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from ar_reconciliation.core.text_safety import csv_safe, safe_text
from ar_reconciliation.io.workbook import apply_workbook_formatting
from ar_reconciliation.reporting.scope import NOT_VERIFIED, batch_scope


def _bank(*dates):
    return pd.DataFrame({"Value Date": list(dates)})


class TestBatchScope:
    def test_ar_as_of_is_not_verified_without_a_snapshot_column(self):
        scope = batch_scope(_bank("2026-06-01", "2026-06-30"), pd.DataFrame({"Invoice Date": ["2026-05-01"]}))
        assert scope.period_text == "2026-06-01 to 2026-06-30"
        assert scope.ar_as_of is None and scope.ar_as_of_text == NOT_VERIFIED
        assert NOT_VERIFIED in scope.ar_as_of_basis
        assert scope.warnings == []

    def test_snapshot_column_is_used_and_an_old_snapshot_is_flagged(self):
        ar = pd.DataFrame({"Invoice Date": ["2026-05-01"], "AR Snapshot Date": ["2026-06-15"]})
        scope = batch_scope(_bank("2026-06-01", "2026-06-30"), ar)
        assert str(scope.ar_as_of) == "2026-06-15"
        assert any("older than the last receipt" in w for w in scope.warnings)

    def test_invoices_after_the_period_are_flagged(self):
        ar = pd.DataFrame({"Invoice Date": ["2026-05-01", "2026-08-01"]})
        scope = batch_scope(_bank("2026-06-01", "2026-06-30"), ar)
        assert any("dated after the receipt period" in w for w in scope.warnings)

    def test_mixed_snapshot_dates_are_not_verified(self):
        ar = pd.DataFrame({"Invoice Date": ["2026-05-01"] * 2, "Snapshot Date": ["2026-06-30", "2026-07-31"]})
        scope = batch_scope(_bank("2026-06-01"), ar)
        assert scope.ar_as_of is None and scope.warnings

    def test_report_metadata_states_batch_and_unverified_ar_as_of(self, result_path):
        from ar_reconciliation.reporting import build_report_model

        excel = pd.ExcelFile(result_path)
        model = build_report_model({n: pd.read_excel(excel, n) for n in excel.sheet_names})
        meta = dict(model.metadata)
        assert meta["Batch Period (bank value dates)"] == "2026-06-01 to 2026-07-16"
        assert meta["AR As-of (ERP snapshot)"] == NOT_VERIFIED
        assert meta["Batch ID"].startswith("BATCH-")
        assert "not the ERP AR snapshot date" in meta["As-of Date Basis"]


class TestCsvSafety:
    @pytest.mark.parametrize("text", ["=HYPERLINK(\"http://x\")", "+cmd|' /C calc'!A0", "-2+3", "@SUM(A1)",
                                      "\t=1", "\r=1"])
    def test_formula_text_is_prefixed(self, text):
        assert safe_text(text) == "'" + text

    @pytest.mark.parametrize("text", ["-1,234.56", "-250", "+12.5", "Acme Corp", "INV-1001", "", "12%"])
    def test_plain_values_are_kept(self, text):
        assert safe_text(text) == text

    def test_numeric_columns_and_negative_amounts_keep_their_type(self):
        frame = pd.DataFrame({"Memo": ["=1+1", "ok"], "Amount": [-125.5, 10.0], "Text Amount": ["-125.50", "=2"]})
        out = csv_safe(frame)
        assert out["Amount"].dtype == frame["Amount"].dtype and list(out["Amount"]) == [-125.5, 10.0]
        assert list(out["Memo"]) == ["'=1+1", "ok"]
        assert list(out["Text Amount"]) == ["-125.50", "'=2"]
        assert frame.loc[0, "Memo"] == "=1+1"  # the input is not modified


class TestWorkbookNeutralization:
    def test_formula_text_written_by_pandas_is_neutralized(self, tmp_path):
        path = tmp_path / "diag_FAILED.xlsx"
        pd.DataFrame({"Memo": ["=HYPERLINK(\"http://evil\",\"x\")", "normal"], "Amount": [-5.0, 3.0]}).to_excel(
            path, index=False, sheet_name="Processed Bank Receipts")
        assert load_workbook(path)["Processed Bank Receipts"]["A2"].data_type == "f"  # what pandas writes
        apply_workbook_formatting(path)
        ws = load_workbook(path)["Processed Bank Receipts"]
        assert ws["A2"].data_type == "s" and ws["A2"].value.startswith("=HYPERLINK")
        assert ws["B2"].value == -5.0 and ws["B2"].data_type == "n"

    def test_engine_failed_diagnostics_are_neutralized(self, tmp_path, monkeypatch):
        from ar_reconciliation.services import reconciliation as module
        from ar_reconciliation.services.reconciliation import ReconciliationService

        bank = pd.DataFrame([{
            "Bank Transaction ID": "B1", "Value Date": "2026-06-01", "Posting Date": "2026-06-01",
            "Customer Name": "=cmd()", "Remitter Name": "x", "ERP Customer ID": "C1", "Currency": "USD",
            "Gross Receipt Amount": 100, "Bank Fees": 0, "Net Amount": 100, "Status": "Unreconciled",
            "Memo / Remittance Detail": "=HYPERLINK(\"http://evil\")"}])
        ar = pd.DataFrame([{
            "ERP Customer ID": "C1", "Parent Customer ID": "", "Customer Name": "Acme", "Invoice Number": "INV-1",
            "Invoice Date": "2026-05-01", "Due Date": "2026-05-31", "Currency": "USD", "Open Amount": 100,
            "AR Status": "Open", "Reconciliation Status": "Open", "Dispute Reason": ""}])
        bank.to_excel(tmp_path / "bank.xlsx", sheet_name="Bank Receipts", index=False)
        ar.to_excel(tmp_path / "ar.xlsx", sheet_name="Open AR", index=False)

        class Broken:
            balanced = False

            def describe_breaks(self):
                return "forced break"

        monkeypatch.setattr(module, "compute_controls", lambda *a, **k: Broken())
        monkeypatch.setattr(module, "summary_rows", lambda controls: [["Run Status", "FAILED"]])
        monkeypatch.setattr(module, "control_break_rows", lambda controls: pd.DataFrame({"Break": ["forced"]}))
        service = ReconciliationService(tmp_path / "bank.xlsx", tmp_path / "ar.xlsx", tmp_path / "result.xlsx")
        with pytest.raises(ValueError):
            service.run(verbose=False)
        failed = load_workbook(tmp_path / "result_FAILED.xlsx")
        formulas = [c.coordinate for ws in failed.worksheets for row in ws.iter_rows() for c in row if c.data_type == "f"]
        assert formulas == []


def test_ui_csv_exports_use_csv_safe():
    from pathlib import Path

    views = Path(__file__).resolve().parents[1] / "app" / "views"
    for name in ("reconciliation.py", "workbench.py", "reports.py"):
        source = (views / name).read_text()
        assert ".to_csv(" in source and "csv_safe(" in source, name
        assert all("csv_safe(" in line for line in source.splitlines() if ".to_csv(" in line), name


def test_workbook_from_scratch_has_no_formula(tmp_path):
    wb = Workbook()
    wb.active["A1"] = "=1+1"
    path = tmp_path / "x.xlsx"
    wb.save(path)
    apply_workbook_formatting(path)
    assert load_workbook(path).active["A1"].data_type == "s"
