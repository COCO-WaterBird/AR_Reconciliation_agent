"""
UI-level checks for the stabilization fixes (Streamlit AppTest).

* P2-04: payment emails synced *before* the reconciliation are linked to the
  receipts by the run itself - no second sync.
* P1-04: the detail page applies the receipt on screen only; the batch action
  shows its scope before applying.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "app" / "review_app.py"


def _button(at: AppTest, prefix: str):
    return next(b for b in at.button if b.label.startswith(prefix))


@pytest.fixture()
def app(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    at = AppTest.from_file(str(APP), default_timeout=300)
    at.run()
    return at


def test_emails_synced_before_the_run_are_linked_without_a_second_sync(app):
    app.switch_page("views/evidence.py").run()
    _button(app, "Sync Demo Mailbox").click().run()
    assert not app.exception, app.exception
    app.switch_page("views/data_import.py").run()
    app.radio(key="data_source").set_value("Use Synthetic Enriched Demo").run()
    _button(app, "Run Reconciliation").click().run()
    assert not app.exception, app.exception
    records = app.session_state["mail_records"]
    linked = dict(zip(records["From"], records["Linked Receipt"].astype(str)))
    assert linked["ap@horizon-telecom.example"] == "BTRX-000155"
    assert linked["finance@cascade-west.example"] == "BTRX-000191"
    # The run reports the association counts (no second sync was clicked).
    text = " ".join(s.value for s in app.success)
    assert "Payment emails:" in text and "no second sync needed" in text


def test_batch_apply_shows_its_scope_and_detail_apply_is_single(app):
    app.session_state["reviewer"] = "A. Analyst"
    app.switch_page("views/data_import.py").run()
    app.radio(key="data_source").set_value("Use Synthetic Enriched Demo").run()
    _button(app, "Run Reconciliation").click().run()
    result = Path(app.session_state["workspace"]) / "Reconciliation_Result.xlsx"
    from ar_reconciliation.agent.deductions import record_deduction_decision

    record_deduction_decision(result, "DED-BTRX-000158-INV-900175", "SUBMIT", "A. Analyst", "WHT")
    record_deduction_decision(result, "DED-BTRX-000158-INV-900175", "APPROVE", "F. Approver", "within limit",
                              role="Finance Approver")
    app.switch_page("views/workbench.py").run()
    assert not app.exception, app.exception
    assert any(e.label.startswith("Apply All Approved Decisions (1 eligible)") for e in app.expander)
    _button(app, "Apply These 1 Item(s)").click().run()
    assert not app.exception
    ar = pd.read_excel(result, sheet_name="Reconciled Open AR").set_index("Invoice Number")
    assert float(ar.loc["INV-900175", "Approved Adjustment Amount"]) == 251.25
    assert pd.isna(ar.loc["INV-900194", "Approved Adjustment Amount"]) or float(ar.loc["INV-900194", "Approved Adjustment Amount"]) == 0


def test_reports_page_generates_the_excel_package_on_demand_only(app, monkeypatch):
    """Navigation never rebuilds the report; the download offers only a current one."""
    from ar_reconciliation.io import report_views
    from ar_reconciliation.io.report_state import report_is_current

    app.session_state["reviewer"] = "A. Analyst"
    app.switch_page("views/data_import.py").run()
    app.radio(key="data_source").set_value("Use Synthetic Enriched Demo").run()
    _button(app, "Run Reconciliation").click().run()
    result = Path(app.session_state["workspace"]) / "Reconciliation_Result.xlsx"
    assert report_is_current(result)
    from ar_reconciliation.agent.deductions import record_deduction_decision

    record_deduction_decision(result, "DED-BTRX-000158-INV-900175", "SUBMIT", "A. Analyst", "WHT")
    assert not report_is_current(result)

    calls = []
    real = report_views.write_enterprise_report
    monkeypatch.setattr(report_views, "write_enterprise_report", lambda p, *a, **k: calls.append(p) or real(p, *a, **k))
    for page in ("views/overview.py", "views/workbench.py", "views/audit.py", "views/reports.py"):
        app.switch_page(page).run()
        assert not app.exception, (page, app.exception)
    assert calls == []  # page navigation does not regenerate the workbook
    # The stale package is not offered for download; it is generated on request.
    assert not [b for b in app.get("download_button") if b.label == "Download Excel Package"]
    assert _button(app, "Generate Excel Package")
    _button(app, "Generate Excel Package").click().run()
    assert not app.exception, app.exception
    assert len(calls) == 1 and report_is_current(result)
    assert not [b for b in app.button if b.label.startswith("Generate Excel Package")]
    app.switch_page("views/reports.py").run()
    assert len(calls) == 1  # a current report is reused
