"""
Headless smoke tests of the multipage review UI (app/review_app.py).

Streamlit is an optional extra (decision E4), so the tests are skipped when it
is not installed.  They drive the real pages through Streamlit's AppTest:

* Data Import offers exactly two sources (Upload My Files, Use Demo Data);
  Use Demo Data runs once on the complete demo pack (bank, AR and every
  structured input), then every page renders without an exception;
* there is no Enrichment Impact page and no baseline / comparison output;
* on the demo data, approve and apply the authorized deduction (G1) and
  confirm the unauthorized one cannot be approved.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "app" / "review_app.py"
PAGES = ["overview", "data_import", "reconciliation", "workbench", "investigation", "evidence",
         "controls", "reports", "audit", "settings"]


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def start(monkeypatch, source: str) -> AppTest:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    at = AppTest.from_file(str(APP), default_timeout=240)
    at.run()
    assert not at.exception
    at.session_state["reviewer"] = "A. Analyst"
    at.switch_page("views/data_import.py").run()
    at.radio(key="data_source").set_value(source).run()
    assert not at.exception
    button(at, "Run Reconciliation").click().run()
    assert not at.exception, at.exception
    return at


def test_data_source_offers_upload_and_demo_only(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    at = AppTest.from_file(str(APP), default_timeout=240)
    at.run()
    at.switch_page("views/data_import.py").run()
    assert not at.exception
    assert list(at.radio(key="data_source").options) == ["Upload My Files", "Use Demo Data"]
    assert at.radio(key="data_source").value == "Use Demo Data"
    page = " ".join(m.value for m in at.markdown)
    assert "sources ready" not in page and "All sources validated" not in page and "imp-ready" not in page


def test_no_enrichment_impact_page_or_route():
    source = APP.read_text()
    assert "Enrichment Impact" not in source and "enrichment.py" not in source
    assert not (APP.parent / "views" / "enrichment.py").exists()
    for view in (APP.parent / "views").glob("*.py"):
        assert "views/enrichment.py" not in view.read_text(), view.name


def test_demo_data_runs_once_on_all_inputs_and_renders_every_page(monkeypatch):
    at = start(monkeypatch, "Use Demo Data")
    workspace = Path(at.session_state["workspace"])
    workbooks = list(workspace.glob("*.xlsx"))
    assert [p.name for p in workbooks] == ["Reconciliation_Result.xlsx"]  # no baseline run
    excel = pd.ExcelFile(workbooks[0])
    assert "Enrichment Comparison" not in excel.sheet_names
    sources = pd.read_excel(excel, "Data Sources & Enrichment")
    used = sources.to_string()
    for kind in ("Customer Master", "Contract Schedule", "Remittance Advice"):
        assert kind in used, kind
    assert "Proposed Deductions" in excel.sheet_names
    assert at.session_state["run"]["source"] == "Demo Data"
    assert "customer_master.csv" in at.session_state["run"]["structured"]
    # The demo mailbox is part of the pack; its emails are evidence only (G2).
    assert not at.session_state["mail_records"].empty
    for page in PAGES:
        at.switch_page(f"views/{page}.py").run()
        assert not at.exception, (page, at.exception)


def test_demo_data_deduction_review(monkeypatch):
    at = start(monkeypatch, "Use Demo Data")

    def key(prefix, deduction):
        return next(b for b in at.button if b.key == f"{prefix}_{deduction}")

    wht, promo = "DED-BTRX-000158-INV-900175", "DED-BTRX-000194-INV-900194"
    # AR Analyst submits both deductions; an Analyst has no Approve button.
    for txn, deduction in (("BTRX-000158", wht), ("BTRX-000194", promo)):
        at.session_state["selected_txn"] = txn
        at.switch_page("views/investigation.py").run()
        assert not any(b.key == f"ded_ok_{deduction}" for b in at.button)
        key("ded_submit", deduction).click().run()
        assert not at.exception

    # A different Finance Approver authorizes: PROMO stays blocked by the contract.
    at.session_state["reviewer"] = "F. Approver"
    at.session_state["role"] = "Finance Approver"
    at.session_state["selected_txn"] = "BTRX-000194"
    at.switch_page("views/investigation.py").run()
    assert key("ded_ok", promo).disabled  # contract-unauthorized
    at.session_state["selected_txn"] = "BTRX-000158"
    at.switch_page("views/investigation.py").run()
    at.text_input(key=f"ded_reason_{wht}").set_value("Within contract limit").run()
    key("ded_ok", wht).click().run()
    assert not at.exception
    key("ded_apply", wht).click().run()
    assert not at.exception

    result = Path(at.session_state["workspace"]) / "Reconciliation_Result.xlsx"
    deductions = pd.read_excel(result, sheet_name="Proposed Deductions")
    row = deductions.set_index("Deduction ID").loc["DED-BTRX-000158-INV-900175"]
    assert row["Decision"] == "APPROVE" and row["Applied"] == "Yes"
    ar = pd.read_excel(result, sheet_name="Reconciled Open AR").set_index("Invoice Number")
    assert ar.loc["INV-900175", "Approved Adjustment Amount"] == pytest.approx(251.25)
    controls = pd.read_excel(result, sheet_name="Summary")
    assert "FAILED" not in controls.astype(str).to_string()


def test_reconciliation_has_bank_and_ar_tabs_from_the_same_data(monkeypatch):
    """The AR Invoices tab and the Overview AR summary reuse the run's AR sheet and ledger (no second run)."""
    from ar_reconciliation.ledger import Ledger
    from ar_reconciliation.reporting import build_report_model
    from ar_reconciliation.reporting.invoices import invoice_summary, invoice_view

    at = start(monkeypatch, "Use Demo Data")
    workspace = Path(at.session_state["workspace"])
    at.switch_page("views/reconciliation.py").run()
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == ["Bank Receipts", "AR Invoices"]
    frames = [df.value for df in at.dataframe]
    sheets = pd.read_excel(workspace / "Reconciliation_Result.xlsx", sheet_name=None)
    ar = sheets["Reconciled Open AR"]
    bank = sheets["Processed Bank Receipts"]
    assert any(len(f) == len(bank) and "Bank Receipt ID" in f for f in frames)       # bank view unchanged
    ar_frame = next(f for f in frames if "AR Status (Projected)" in f)
    assert len(ar_frame) == len(ar)

    expected = invoice_summary(invoice_view(ar, build_report_model(sheets).aging_detail,
                                            pd.DataFrame(Ledger(workspace / "ledger.db").allocations())))
    at.switch_page("views/overview.py").run()
    assert not at.exception, at.exception
    page = " ".join(m.value for m in at.markdown)
    assert "Bank Receipt Summary" in page and "AR Invoice Summary" in page
    shown = next(df.value for df in at.dataframe if "Count Clearance Rate" in df.value)
    assert list(shown["Currency"]) == list(expected["Currency"])
    assert (shown["Cash Applied (This Run)"] * 100).round().astype(int).tolist() == \
        expected["Cash Applied (This Run)"].tolist()
    # Bank and AR sides apply the same cash in every currency.
    applied = bank.assign(c=bank["AR Applied Amount Total"].fillna(0).apply(lambda v: round(float(v) * 100))) \
        .groupby("Currency")["c"].sum()
    for _, row in expected.iterrows():
        assert int(applied.get(row["Currency"], 0)) == int(row["Cash Applied (This Run)"]), row["Currency"]


def test_overview_and_reconciliation_ar_scopes_agree_after_a_repeated_run(monkeypatch):
    """Second run of the same data: Overview's overall and current-run AR figures match the AR Invoices tab."""
    from ar_reconciliation.reporting.invoices import invoice_summary, overall_summary

    at = start(monkeypatch, "Use Demo Data")
    at.switch_page("views/data_import.py").run()
    button(at, "Run Reconciliation").click().run()                        # repeated run, same workspace
    assert not at.exception, at.exception
    at.switch_page("views/reconciliation.py").run()
    assert not at.exception, at.exception
    view = next(df.value for df in at.dataframe if "AR Status (Overall)" in df.value)
    assert at.radio(key="ar_basis").value == "Overall (all runs)"
    at.switch_page("views/overview.py").run()
    assert not at.exception, at.exception
    tables = [df.value for df in at.dataframe]
    overall = next(t for t in tables if "Overall Remaining AR" in t)
    current = next(t for t in tables if "Count Clearance Rate" in t and "Invoices in Scope" in t)
    assert int(overall["Total Invoices"].sum()) == len(view)
    for status in ("Fully Cleared", "Partially Cleared", "Uncleared"):
        assert int(overall[f"Overall {status}"].sum()) == int((view["AR Status (Overall)"] == status).sum())
        assert int(current[status].sum()) == int((view["AR Status (Projected)"] == status).sum())
    assert int(overall["Invoices with Prior Allocation"].sum()) == int((view["Prior Allocation"] != "").sum())
    assert (overall["Tie-out Difference"] == 0).all()
    assert int((view["Prior Allocation"] != "").sum()) > 0                 # the second run sees run 1's allocations
    assert list(overall["Currency"]) == list(current["Currency"])
