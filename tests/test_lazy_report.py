"""
On-demand Excel report generation (perf/lazy-excel-report-generation).

The business sheets are saved by every operation at once; the nine report
sheets are a derived view, marked out of date by a business write and
regenerated only when a report is needed (end of a run, end of a CLI command,
the UI's Excel download).  These tests use real workbooks: nothing about the
financial controls or the report content is mocked.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import load_workbook

from ar_reconciliation.agent.deductions import record_deduction_decision
from ar_reconciliation.agent.workflow import apply_decisions, record_decision, run_analysis
from ar_reconciliation.config import AR_FILE, BANK_FILE, SAMPLE_DIR
from ar_reconciliation.core.primitives import money_to_cents
from ar_reconciliation.enrichment import load_inputs
from ar_reconciliation.enrichment.comparison import run_with_comparison
from ar_reconciliation.io import report_views
from ar_reconciliation.io.report_state import (
    REPORT_STATUS_SHEET,
    ReportConflictError,
    ensure_report,
    report_is_current,
)
from ar_reconciliation.reporting import build_report_model
from ar_reconciliation.reporting.excel_exporter import CASH, QUEUE, REPORT_SHEETS
from ar_reconciliation.services import run_reconciliation

DEMO = SAMPLE_DIR / "enriched"
WHT = "DED-BTRX-000158-INV-900175"
HEADER = 3  # header row of the report detail sheets (see test_enterprise_reporting)
DATA_SHEETS = ["Processed Bank Receipts", "Reconciled Open AR", "Unmatched Bank Receipts", "AI Exception Review",
               "AI Exception Log", "Approval Records", "Audit Trail", "Data Quality Checks", "Summary",
               "Supporting Documents", "Extracted Evidence", "Proposed Deductions", "Data Sources & Enrichment",
               "Enrichment Comparison"]


def _cents(value) -> int:
    return 0 if value is None or (isinstance(value, float) and pd.isna(value)) or value == "" else money_to_cents(value)


def _inputs():
    return load_inputs(DEMO / "customer_master.csv", DEMO / "contract_schedule.csv", DEMO / "remittance_advice.csv")


@pytest.fixture(scope="module")
def demo_run(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("lazy") / "result.xlsx"
    run_with_comparison(BANK_FILE, AR_FILE, out, _inputs(), DEMO / "expected_matches.csv")
    return out


@pytest.fixture(scope="module")
def analysed(demo_run) -> Path:
    """The demo run plus the AI analysis (rules backend), with a current report."""
    out = demo_run.with_name("analysed.xlsx")
    shutil.copy2(demo_run, out)
    run_analysis(out, backend_name="rules")
    ensure_report(out)
    return out


@pytest.fixture()
def result(analysed, tmp_path) -> Path:
    out = tmp_path / "result.xlsx"
    shutil.copy2(analysed, out)
    return out


def _review_ids(path: Path) -> list[str]:
    return pd.read_excel(path, sheet_name="AI Exception Review")["Bank Transaction ID"].astype(str).tolist()


@pytest.fixture()
def generations(monkeypatch) -> list[Path]:
    """Counts full report generations (the real generator still runs)."""
    calls: list[Path] = []
    real = report_views.write_enterprise_report

    def counting(path, *args, **kwargs):
        calls.append(Path(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(report_views, "write_enterprise_report", counting)
    return calls


def _sheets(path: Path) -> list[str]:
    return load_workbook(path, read_only=True).sheetnames


def _authorize_and_apply(out: Path) -> None:
    record_deduction_decision(out, WHT, "SUBMIT", "A. Analyst", "WHT 3% allowed by SC-2026-015")
    record_deduction_decision(out, WHT, "APPROVE", "F. Approver", "Within contract limit", role="Finance Approver")
    apply_decisions(out, reviewer="F. Approver", scope=["BTRX-000158"])


# ---------------------------------------------------------------------------
# When the report is generated
# ---------------------------------------------------------------------------

def test_a_run_ends_with_a_current_report(demo_run):
    assert report_is_current(demo_run)
    names = _sheets(demo_run)
    assert set(REPORT_SHEETS) <= set(names) and REPORT_STATUS_SHEET not in names
    assert names[0] == "Executive Dashboard"


def test_generations_per_run(tmp_path, generations):
    run_reconciliation(BANK_FILE, AR_FILE, tmp_path / "plain.xlsx", verbose=False)
    assert len(generations) == 1  # was 1 (engine) + 0
    generations.clear()
    run_with_comparison(BANK_FILE, AR_FILE, tmp_path / "enriched.xlsx", _inputs(), DEMO / "expected_matches.csv")
    assert len(generations) == 1  # was 3 (baseline, enriched, comparison)


def test_analysis_does_not_generate_the_report(demo_run, tmp_path, generations):
    out = tmp_path / "r.xlsx"
    shutil.copy2(demo_run, out)
    run_analysis(out, backend_name="rules")
    assert generations == [] and not report_is_current(out)  # was 2 generations
    assert len(_review_ids(out)) > 0


def test_business_writes_save_data_at_once_and_do_not_generate_the_report(result, generations):
    record_decision(result, _review_ids(result)[0], "MORE_EVIDENCE", "A. Analyst", "need remittance")
    _authorize_and_apply(result)
    assert generations == []  # was one full generation per write (4 here)
    # The data is saved immediately ...
    records = pd.read_excel(result, sheet_name="Approval Records")
    assert {"MORE_EVIDENCE", "SUBMIT", "APPROVE"} <= set(records["Decision"].astype(str))
    ar = pd.read_excel(result, sheet_name="Reconciled Open AR").set_index("Invoice Number")
    assert _cents(ar.loc["INV-900175", "Approved Adjustment Amount"]) == 25125
    # ... and the outdated report sheets are gone, replaced by a visible marker.
    names = _sheets(result)
    assert not report_is_current(result)
    assert names[0] == REPORT_STATUS_SHEET and not set(REPORT_SHEETS) & set(names)
    status = pd.read_excel(result, sheet_name=REPORT_STATUS_SHEET, header=None)
    assert "OUT OF DATE" in str(status.iloc[0, 1])


def test_export_reflects_the_latest_data_and_is_reused(result, generations):
    _authorize_and_apply(result)
    assert ensure_report(result) is True
    assert len(generations) == 1 and report_is_current(result)
    assert set(REPORT_SHEETS) <= set(_sheets(result)) and REPORT_STATUS_SHEET not in _sheets(result)

    # The exported report shows the applied deduction and agrees with the
    # report model built from the business sheets (what the UI shows).
    data = {n: pd.read_excel(result, sheet_name=n) for n in DATA_SHEETS if n in _sheets(result)}
    model = build_report_model(data)
    cash = pd.read_excel(result, sheet_name=CASH, header=HEADER).dropna(subset=["Bank Receipt ID"])
    assert len(cash) == len(model.cash_results)
    for column in ["Gross Receipt Amount", "Applied to AR", "Unapplied Cash", "Held for Review"]:
        assert sum(_cents(v) for v in cash[column]) == sum(_cents(v) for v in model.cash_results[column]), column
    queue = pd.read_excel(result, sheet_name=QUEUE, header=HEADER).dropna(subset=["Bank Receipt ID"])
    assert set(queue["Bank Receipt ID"].astype(str)) == set(model.queue["Bank Receipt ID"].astype(str))
    assert "BTRX-000158" not in set(queue["Bank Receipt ID"].astype(str))

    # A second download with no data change reuses the report.
    stamp = result.stat().st_mtime_ns
    assert ensure_report(result) is False
    assert len(generations) == 1 and result.stat().st_mtime_ns == stamp


def test_deferred_report_equals_an_immediate_rebuild(result):
    """Generating later gives the same nine sheets as rebuilding at once."""
    _authorize_and_apply(result)
    immediate = result.with_name("immediate.xlsx")
    shutil.copy2(result, immediate)
    report_views.refresh_report_views(immediate)  # the old refresh-on-write step
    ensure_report(result)
    a, b = load_workbook(result), load_workbook(immediate)
    for name in REPORT_SHEETS:
        rows_a = [[c for c in row] for row in a[name].iter_rows(values_only=True)]
        rows_b = [[c for c in row] for row in b[name].iter_rows(values_only=True)]
        assert len(rows_a) == len(rows_b), name
        differing = [i for i, (x, y) in enumerate(zip(rows_a, rows_b)) if x != y]
        # Only the generation timestamp may differ.
        assert all("Generated" in " ".join(str(v) for v in rows_a[i] if v is not None)
                   or "Generated" in " ".join(str(v) for v in rows_b[i] if v is not None) for i in differing), \
            (name, [rows_a[i] for i in differing][:3])
    assert [n for n in a.sheetnames] == [n for n in b.sheetnames]


# ---------------------------------------------------------------------------
# Safety
# ---------------------------------------------------------------------------

def test_failed_generation_leaves_the_data_untouched(result, monkeypatch):
    record_decision(result, _review_ids(result)[0], "MORE_EVIDENCE", "A. Analyst", "need remittance")
    before = result.read_bytes()

    def broken(path):
        raise RuntimeError("disk full")

    monkeypatch.setattr("ar_reconciliation.io.report_views.refresh_report_views", broken)
    with pytest.raises(RuntimeError):
        ensure_report(result)
    assert result.read_bytes() == before and not report_is_current(result)
    assert not list(result.parent.glob(".result.report.*"))  # no temp file left behind


def test_a_write_during_generation_is_never_overwritten(result, monkeypatch):
    first, second = _review_ids(result)[:2]
    record_decision(result, first, "MORE_EVIDENCE", "A. Analyst", "first")
    real = report_views.refresh_report_views

    def with_concurrent_write(path):
        real(path)
        # Another user records a decision while the report is being built.
        record_decision(result, second, "MORE_EVIDENCE", "B. Analyst", "concurrent")

    monkeypatch.setattr("ar_reconciliation.io.report_views.refresh_report_views", with_concurrent_write)
    with pytest.raises(ReportConflictError):
        ensure_report(result)
    records = pd.read_excel(result, sheet_name="Approval Records")
    assert "concurrent" in set(records["Reviewer Notes"].astype(str))  # the write survived
    assert not report_is_current(result)  # and no report is labeled current for it
    monkeypatch.setattr("ar_reconciliation.io.report_views.refresh_report_views", real)
    assert ensure_report(result) is True and report_is_current(result)


def test_formula_text_is_still_neutralized_on_every_write(result):
    record_decision(result, _review_ids(result)[0], "MORE_EVIDENCE", "A. Analyst", "=HYPERLINK(\"http://x\",\"y\")")
    workbook = load_workbook(result)
    for name in ("Approval Records", "AI Exception Review"):
        assert not [c for row in workbook[name].iter_rows() for c in row if c.data_type == "f"], name


def test_controls_and_audit_trail_are_unchanged_by_deferral(result):
    """Same operations, report built at once vs later: identical business sheets."""
    eager = result.with_name("eager.xlsx")
    shutil.copy2(result, eager)
    for out in (result, eager):
        _authorize_and_apply(out)
    report_views.refresh_report_views(eager)
    ensure_report(result)
    # Amounts, balances, decisions and audit events must match; only the wall
    # clock (timestamps, event IDs derived from it) differs between the copies.
    for name in ["Reconciled Open AR", "Processed Bank Receipts", "Proposed Deductions", "Summary",
                 "Approval Records", "Audit Trail"]:
        a, b = pd.read_excel(result, sheet_name=name), pd.read_excel(eager, sheet_name=name)
        clock = {"Processed At", "Approval Event ID"}  # wall-clock values; Application ID is a hash and compared
        stable = [c for c in a.columns if "Timestamp" not in c and c not in clock]
        pd.testing.assert_frame_equal(a[stable], b[stable], check_dtype=False, obj=name)


def test_cli_decide_leaves_a_current_report(result, tmp_path):
    from ar_reconciliation.cli import evidence_main

    assert evidence_main(["--store", str(tmp_path / "store"), "decide", _review_ids(result)[0], "MORE_EVIDENCE",
                          "--reviewer", "A. Analyst", "--result", str(result)]) == 0
    assert report_is_current(result)
