"""
Management Attention -> Exception Workbench, through the real pages (AppTest).

The drill-down scope shown on the workbench must be the attention item's
complete set (count and amount), the bulk actions must stay inside it, a scope
from another run is never applied, and a new reconciliation clears it.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from ar_reconciliation.reporting import build_report_model  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "app" / "review_app.py"


def _button(at: AppTest, prefix: str):
    return next(b for b in at.button if b.label.startswith(prefix))


def _run_sample(at: AppTest) -> None:
    at.switch_page("views/data_import.py").run()
    at.radio(key="data_source").set_value("Use Synthetic Sample Data").run()
    _button(at, "Run Reconciliation").click().run()
    assert not at.exception, at.exception


def _model(at: AppTest):
    result = Path(at.session_state["workspace"]) / "Reconciliation_Result.xlsx"
    excel = pd.ExcelFile(result)
    return build_report_model({name: pd.read_excel(excel, name) for name in excel.sheet_names})


def _drill(model, at: AppTest, rule: str, currency: str, marker: str | None = None) -> dict:
    item = model.attention[(model.attention["Rule Key"] == rule) & (model.attention["Currency"] == currency)].iloc[0]
    batch = dict(model.metadata).get("Batch ID", "")
    return {"rule": item["Rule Key"], "issue": item["Issue"], "entity_type": item["Entity Type"],
            "ids": list(item["Entity IDs"]), "amounts": list(item["Entity Amounts"]), "currency": currency,
            "batch": item["Batch ID"], "exposure_cents": item["Financial Exposure"], "basis": item["Exposure Basis"],
            "run_marker": marker or f"{batch}|{at.session_state['run']['ran_at']}"}


@pytest.fixture()
def app(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    at = AppTest.from_file(str(APP), default_timeout=240)
    at.run()
    _run_sample(at)
    return at


def _text(at: AppTest) -> str:
    return " ".join(m.value for m in at.markdown) + " " + " ".join(c.value for c in at.caption)


def test_workbench_shows_the_complete_drill_scope_and_limits_bulk_actions(app):
    model = _model(app)
    drill = _drill(model, app, "large_unmatched_receipt", "USD")
    app.session_state["wb_drill"] = drill
    app.switch_page("views/workbench.py").run()
    assert not app.exception, app.exception
    text = _text(app)
    total = sum(drill["amounts"]) / 100
    assert f"{len(drill['ids'])} of {len(drill['ids'])} receipts" in text
    assert f"{total:,.2f}" in text
    assert "Bulk actions apply to these rows only" in text
    pending = int(_button(app, "Analyze Pending in View").label.split("(")[1].rstrip(")"))
    assert 0 < pending <= len(drill["ids"])
    # Further filtering is shown as a subset of the drill-down scope.
    app.selectbox(key="wb_priority").set_value("Medium").run()
    assert "in the drill-down scope (further filtered)" in _text(app)


def test_invoice_alert_opens_invoice_balances_not_receipts(app):
    model = _model(app)
    item = model.attention[model.attention["Rule Key"] == "disputed_invoice"].iloc[0]
    assert item["Drill Target"] == "Invoice Detail"
    detail = model.aging_detail[model.aging_detail["Invoice Number"].isin(item["Entity IDs"])]
    assert int(detail["remaining"].sum()) == item["Financial Exposure"]


def test_scope_from_another_run_is_not_applied(app):
    model = _model(app)
    app.session_state["wb_drill"] = _drill(model, app, "duplicate_payment", "USD", marker="BATCH-OLD|2020-01-01")
    app.switch_page("views/workbench.py").run()
    assert not app.exception
    assert any("earlier reconciliation run" in i.value for i in app.info)
    assert app.session_state["wb_drill"] is None


def test_new_reconciliation_clears_the_drill_down(app):
    model = _model(app)
    app.session_state["wb_drill"] = _drill(model, app, "missing_remittance", "USD")
    app.session_state["queue_order"] = ["X"]
    _run_sample(app)
    assert "wb_drill" not in app.session_state or not app.session_state["wb_drill"]
    assert app.session_state["queue_order"] == []
