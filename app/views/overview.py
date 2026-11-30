"""Overview - the executive dashboard (default page)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ar_reconciliation.reporting.invoices import invoice_summary

from app.ui import charts, layout, services
from app.ui import components as c
from app.ui import fmt

layout.header("Overview", "Executive summary of the current reconciliation run: cash, exceptions and controls.")
if not layout.require_run():
    st.stop()

model = services.model()
m = model.metrics
cash = m.cash_by_currency
policies = services.policies()

# --- Bank Receipt Summary (KPI cards) --------------------------------------------
st.markdown("### Bank Receipt Summary")
row1 = st.columns(4)
with row1[0]:
    c.kpi("Total Bank Receipts", fmt.count(m.total_receipts),
          " · ".join(f"{cur} {n}" for cur, n in model.statuses.groupby("Currency").size().items()))
with row1[1]:
    c.kpi("Matched Receipts", fmt.count(m.matched_receipts),
          f"{m.match_counts['Fully Matched']} fully · {m.match_counts['Partially Matched']} partially matched")
with row1[2]:
    c.kpi("Auto-Match Rate", fmt.pct(m.auto_match_rate),
          f"{m.auto_matched} of {m.in_scope_receipts} in-scope receipts matched by rules")
with row1[3]:
    c.kpi("Pending Review", fmt.count(m.pending_review), "Receipts awaiting a reviewer decision")
st.write("")
row2 = st.columns(4)
with row2[0]:
    c.kpi("AR Invoices with Cash Applied", fmt.count(m.invoices_with_cash),
          f"{m.invoice_applications} invoice applications" if m.invoice_applications is not None else "Distinct invoices")
with row2[1]:
    rates = [f"{r['Currency']} {fmt.pct(r['Cash Application Rate'])}" for _, r in cash.iterrows()]
    c.kpi("Cash Application Rate", rates, "Applied ÷ positive cash received, per currency")
with row2[2]:
    c.kpi("Outstanding AR Balance", fmt.amounts_by_currency(m.open_ar_by_currency),
          "After this run's cash and adjustments")
with row2[3]:
    c.kpi("Financial Controls", model.control_status,
          "Controls Balanced per currency (batch not closed)" if model.control_status.startswith("Passed")
          else "See Financial Controls")

# --- Business ledger: across runs (confirmed, posted, still available) ---------------
ledger_rows = services.ledger_receipts()
if not ledger_rows.empty:
    st.write("")

    def per_currency(column: str) -> list[str]:
        sums = ledger_rows.groupby("Currency")[column].sum()
        return [fmt.money(v, cur) for cur, v in sums.items() if v] or ["None"]

    row3 = st.columns(4)
    with row3[0]:
        c.kpi("Available to Allocate", per_currency("Available to Allocate"),
              "Unapplied cash still open for matching (ledger)")
    with row3[1]:
        c.kpi("Confirmed Not Posted", per_currency("Confirmed Not Posted"),
              f"{int((ledger_rows['Posting Status'] == 'Ready to Post').sum())} receipts ready to post")
    with row3[2]:
        c.kpi("Posted to ERP", per_currency("Posted"), "Mock ERP cash application")
    with row3[3]:
        failed = int((ledger_rows["Posting Status"] == "Posting Failed").sum())
        c.kpi("Posting Failed", fmt.count(failed), "Retry on the Posting page" if failed else "No failed postings")

# --- AR Invoice Summary: the same allocations, grouped by invoice -----------------------
st.write("")
st.markdown("### AR Invoice Summary")
ar_summary = invoice_summary(services.ar_invoices())
if ar_summary.empty:
    st.caption("This run has no AR invoices.")
else:
    def by_currency(column: str) -> list[str]:
        return [fmt.money(v, cur, cents=True) for cur, v in zip(ar_summary["Currency"], ar_summary[column])]

    def rates(column: str) -> list[str]:
        return [f"{cur} {fmt.pct(v)}" for cur, v in zip(ar_summary["Currency"], ar_summary[column])]

    ar_row = st.columns(4)
    with ar_row[0]:
        c.kpi("Open Invoices in Scope", fmt.count(int(ar_summary["Invoices in Scope"].sum())),
              f"{int(ar_summary['Fully Cleared'].sum())} fully · {int(ar_summary['Partially Cleared'].sum())} "
              f"partially cleared · {int(ar_summary['Uncleared'].sum())} uncleared (projected)")
    with ar_row[1]:
        c.kpi("Invoice Clearance Rate (Count)", rates("Count Clearance Rate"),
              "Fully cleared ÷ invoices in scope, per currency (projected)")
    with ar_row[2]:
        c.kpi("AR Clearance Rate (Amount)", rates("Amount Clearance Rate"),
              "(Cash applied + authorized adjustments) ÷ beginning open AR (projected)")
    with ar_row[3]:
        c.kpi("Remaining AR (Projected)", by_currency("Projected Remaining AR"),
              "Before posting; not ERP clearance")
    table = ar_summary.copy()
    money_columns = [col for col in table.columns if col not in (
        "Currency", "Invoices in Scope", "Fully Cleared", "Partially Cleared", "Uncleared", "Count Clearance Rate",
        "Amount Clearance Rate", "Previously Allocated Invoices", "Credit Balance Invoices")]
    for col in money_columns:
        table[col] = table[col] / 100
    with st.expander("AR invoice clearance by currency and lifecycle stage", expanded=False):
        st.dataframe(table, hide_index=True, use_container_width=True, column_config={
            **{col: c.money_col(col) for col in money_columns},
            "Count Clearance Rate": c.pct_col("Count Clearance Rate"),
            "Amount Clearance Rate": c.pct_col("Amount Clearance Rate"),
        })
        st.caption("Scope: invoices with a positive balance open for this run. Previously Allocated invoices (and "
                   "their earlier-run allocations) and credit balances are outside both numerator and denominator "
                   "and are shown separately. **This Run** figures are projected (before posting). **Ledger** "
                   "figures are by lifecycle stage across runs: Proposed (not reserved), Confirmed - Not Posted, "
                   "Posted (ERP); each allocation is in exactly one stage. Authorized adjustments reduce AR but are "
                   "not cash collected: the Cash Application Rate (bank side) excludes them. Amounts are never "
                   "added across currencies.")

st.write("")
left, right = st.columns([5, 7])

# --- Reconciliation progress -----------------------------------------------------
with left:
    with st.container(border=True):
        st.markdown("### Reconciliation Status")
        st.caption("Match status is mutually exclusive: each receipt is counted once.")
        donut, legend = st.columns([1, 1])
        donut.plotly_chart(charts.match_donut(m.match_counts), use_container_width=True,
                           config={"displayModeBar": False})
        with legend:
            for status, n in m.match_counts.items():
                share = n / m.total_receipts if m.total_receipts else 0
                st.markdown(f"{c.badge(status)} &nbsp;**{n}** <span class='muted'>({share:.1%})</span>",
                            unsafe_allow_html=True)
        st.markdown("**Review status** <span class='muted'>(independent of match status)</span>",
                    unsafe_allow_html=True)
        review = {k: v for k, v in m.review_counts.items() if v}
        st.markdown(" &nbsp; ".join(f"{c.badge(k)} **{v}**" for k, v in review.items()), unsafe_allow_html=True)

# --- Cash application -------------------------------------------------------------
with right:
    with st.container(border=True):
        st.markdown("### Cash Application by Currency")
        table = pd.DataFrame({
            "Currency": cash["Currency"],
            "Cash Received": cash["Gross Receipts"] / 100,
            "Applied to AR": cash["Applied to AR"] / 100,
            "Unapplied Cash": cash["Unapplied Cash"] / 100,
            "Held for Review": cash["Held for Review"] / 100,
            "Application Rate": cash["Cash Application Rate"],
        })
        st.dataframe(table, hide_index=True, use_container_width=True, column_config={
            **{k: c.money_col(k) for k in
               ["Cash Received", "Applied to AR", "Unapplied Cash", "Held for Review"]},
            "Application Rate": c.pct_col("Application Rate"),
        })
        st.caption("Positive receipts only; refunds and reversals are listed in Financial Controls. "
                   "Amounts are never added across currencies.")

st.write("")
ex_col, ctrl_col = st.columns([7, 5])

# --- Exceptions -------------------------------------------------------------------
with ex_col:
    with st.container(border=True):
        st.markdown("### Exception Overview")
        exceptions = model.exceptions
        open_items = exceptions[exceptions["Review Status"] != "Approved"] if not exceptions.empty else exceptions
        evidence = (open_items["Supporting Evidence Reference"] != "No supporting document provided").sum() if not open_items.empty else 0
        blocked = sum(1 for p in policies.values() if p.overridden_by_policy or p.final_decision == "Hold / Escalate")
        cards = st.columns(3) + st.columns(3)
        stats = [
            ("Pending Exceptions", len(open_items)),
            ("High Priority", int((open_items["Priority"] == "High").sum()) if not open_items.empty else 0),
            ("Evidence Available", int(evidence)),
            ("Evidence Missing", int(len(open_items) - evidence)),
            ("Pending Approval", m.review_counts.get("Approved - Not Yet Applied", 0)),
            ("Blocked by Policy", blocked),
        ]
        for col, (label, value) in zip(cards, stats):
            with col:
                c.kpi(label, f"{value:,}")
        if not model.exception_summary.empty:
            counts = model.exception_summary.groupby("Exception Category")["Receipt Count"].sum().sort_values(ascending=False).head(10)
            st.plotly_chart(charts.count_bars(list(counts.index), [int(v) for v in counts.values]),
                            use_container_width=True, config={"displayModeBar": False})
            st.caption("Exception category = the engine's rule-based classification of the remittance memo.")

# --- Controls -----------------------------------------------------------------------
with ctrl_col:
    with st.container(border=True):
        st.markdown("### Financial Control Summary")
        matrix = model.controls
        names = {"Cash Control": "Cash Conservation", "Bank-to-AR Applied Cash": "Bank-to-AR Reconciliation",
                 "AR Roll-forward": "AR Roll-forward", "Duplicate Transaction Check": "Duplicate Prevention",
                 "Data Quality Control": "Data Quality Checks"}
        for control, label in names.items():
            rows = matrix[matrix["Control"] == control]
            if rows.empty:
                status = "Not Evaluated"
            elif (rows["Status"] == "FAIL").any():
                status = "FAIL"
            elif (rows["Status"] == "WARNING").any():
                status = "WARNING"
            else:
                status = "PASS"
            scope = ", ".join(rows["Currency"]) if not rows.empty else ""
            st.markdown(f"{c.badge(status)} &nbsp;**{label}** <span class='muted'>{fmt.esc(scope)}</span>",
                        unsafe_allow_html=True)
        currencies = sorted(set(matrix.loc[matrix["Currency"] != "All", "Currency"]))
        failed = sorted(set(matrix.loc[(matrix["Currency"] != "All") & (matrix["Status"] == "FAIL"), "Currency"]))
        st.markdown(f"{c.badge('FAIL' if failed else 'PASS')} &nbsp;**Currency-Level Controls** "
                    f"<span class='muted'>{len(currencies)} currencies evaluated separately</span>",
                    unsafe_allow_html=True)
        st.caption("PASS means the bank and AR files supplied for this batch tie to the cent, per currency. It "
                   "does not mean every exception is resolved, that held or unapplied cash is cleared, that the AR "
                   "snapshot is current, or that anything is posted to the ERP (not integrated).")

# --- Management attention -------------------------------------------------------------
st.write("")
with st.container(border=True):
    st.markdown("### Management Attention")
    st.caption("Generated by deterministic rules from this run's data. Select an item to open its transactions "
               "in the Exception Workbench.")
    attention = model.attention
    if attention.empty:
        st.success("No items require management attention.")
    else:
        view = pd.DataFrame({
            "Priority": attention["Priority"], "Issue": attention["Issue"], "Currency": attention["Currency"],
            "Exposure": attention["Financial Exposure"].astype(float) / 100,
            "Items": attention["Items"], "Recommended Action": attention["Recommended Action"],
            "Responsible Team": attention["Suggested Responsible Team"],
        })
        event = st.dataframe(view, hide_index=True, use_container_width=True, on_select="rerun",
                             selection_mode="single-row", key="attention_table", column_config={
                                 "Exposure": c.money_col("Exposure"),
                                 "Priority": st.column_config.TextColumn(width="small"),
                                 "Currency": st.column_config.TextColumn(width="small"),
                                 "Items": c.count_col("Items", width="small"),
                                 "Issue": st.column_config.TextColumn(width="medium"),
                                 "Recommended Action": st.column_config.TextColumn(width="large"),
                             })
        rows = event.selection.rows if event and event.selection else []
        if rows:
            # The drill-down uses the item's structured fields - the complete ID
            # set, entity type, currency and batch - never the References text.
            item = attention.iloc[rows[0]]
            ids = list(item["Entity IDs"])
            target = item["Drill Target"]
            amount = fmt.money(item["Financial Exposure"] / 100, item["Currency"]) \
                if pd.notna(item["Financial Exposure"]) else ""
            st.markdown(f"Selected: **{fmt.esc(item['Issue'])}** ({fmt.esc(item['Currency'])}) — "
                        f"{len(ids)} {fmt.esc(str(item['Entity Type']).lower())}(s) · {fmt.esc(amount)} "
                        f"<span class='muted'>({fmt.esc(item['Exposure Basis'])})</span>", unsafe_allow_html=True)
            if target == "Exception Workbench" and ids:
                if st.button("Open in Exception Workbench", type="primary"):
                    st.session_state.wb_drill = services.drill_scope(item)
                    st.switch_page("views/workbench.py")
            elif target == "Invoice Detail" and ids:
                detail = services.invoice_detail(ids, item["Currency"])
                total = int(detail["_remaining_cents"].sum()) if not detail.empty else 0
                st.caption(f"{len(detail)} invoice(s), outstanding balance {fmt.money(total / 100, item['Currency'])} "
                           f"(invoice balances, not bank receipts).")
                st.dataframe(detail.drop(columns=["_remaining_cents"]), hide_index=True, use_container_width=True,
                             column_config={"Outstanding Balance": c.money_col("Outstanding Balance"),
                                            "Original Amount": c.money_col("Original Amount")})
            elif target == "Financial Controls":
                if st.button("Open Financial Controls", type="primary"):
                    st.switch_page("views/controls.py")
            else:
                st.info("This item refers to the Data Quality Checks of the run; see Reports for the extract.")
        overall = services.overall_exposure()
        if not overall.empty:
            with st.expander("Overall exposure (each receipt or invoice counted once)"):
                shown = overall.assign(Exposure=overall["Exposure"] / 100)
                st.dataframe(shown, hide_index=True, use_container_width=True,
                             column_config={"Exposure": c.money_col("Exposure")})
                st.caption("One item can trigger several rules; it is counted once here. Receipt amounts and "
                           "invoice balances are different measures and are never added together, and nothing is "
                           "added across currencies, so the rows are not additive.")
