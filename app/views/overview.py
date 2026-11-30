"""Overview - the executive dashboard (default page)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ar_reconciliation.reporting.invoices import invoice_summary, overall_summary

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
# Two scopes, never mixed: Overall (all runs, cumulative) and Current Run.  Both
# come from services.ar_invoices(), the same frame as the Reconciliation page's
# AR Invoices tab, so every figure traces to invoice-level rows there.
st.write("")
st.markdown("### AR Invoice Summary")
ar_view = services.ar_invoices()
overall = overall_summary(ar_view)
current = invoice_summary(ar_view)
if overall.empty:
    st.caption("This run has no AR invoices.")
else:
    def money(frame: pd.DataFrame, column: str) -> list[str]:
        return [fmt.money(v, cur, cents=True) for cur, v in zip(frame["Currency"], frame[column])]

    def rates(frame: pd.DataFrame, column: str) -> list[str]:
        return [f"{cur} {fmt.pct(v)}" for cur, v in zip(frame["Currency"], frame[column])]

    def counts(frame: pd.DataFrame, column: str) -> list[str]:
        return [f"{cur} {int(v):,}" for cur, v in zip(frame["Currency"], frame[column])]

    total = lambda frame, column: int(frame[column].sum())

    st.markdown("**Overall (all runs, projected before ERP posting)**")
    o1 = st.columns(4)
    with o1[0]:
        c.kpi("Total Invoices", fmt.count(total(overall, "Total Invoices")),
              f"{total(overall, 'Overall Fully Cleared')} fully · {total(overall, 'Overall Partially Cleared')} "
              f"partially cleared · {total(overall, 'Overall Uncleared')} uncleared")
    with o1[1]:
        c.kpi("Previously Allocated", fmt.count(total(overall, "Invoices with Prior Allocation")),
              f"{total(overall, 'Previously Fully Allocated')} in full by earlier runs; overlaps the statuses, "
              "not a separate category")
    with o1[2]:
        c.kpi("Overall Clearance Rate", rates(overall, "Overall Amount Clearance Rate"),
              "(Earlier-run + this-run allocations) ÷ open AR at import, per currency")
    with o1[3]:
        c.kpi("Overall Remaining AR", money(overall, "Overall Remaining AR"), "Projected; not ERP clearance")

    st.markdown("**Current Run**")
    r1 = st.columns(4)
    with r1[0]:
        c.kpi("Invoices in Current Run Scope", counts(current, "Invoices in Scope"),
              f"{total(current, 'Fully Cleared')} fully · {total(current, 'Partially Cleared')} partially cleared · "
              f"{total(current, 'Uncleared')} uncleared this run")
    with r1[1]:
        c.kpi("Current Run Clearance Rate",
              [f"{cur} {fmt.pct(n)} by count · {fmt.pct(a)} by amount" for cur, n, a in
               zip(current["Currency"], current["Count Clearance Rate"], current["Amount Clearance Rate"])],
              "Fully cleared ÷ scope; (cash + authorized adjustments) ÷ beginning open AR")
    with r1[2]:
        c.kpi("Beginning Open AR This Run", money(current, "Beginning Open AR (This Run)"),
              "Open at import minus earlier-run allocations")
    with r1[3]:
        c.kpi("Projected Remaining AR This Run", money(current, "Projected Remaining AR"),
              "After this run's cash and authorized adjustments")
    r2 = st.columns(4)
    with r2[0]:
        c.kpi("Cash Applied This Run", money(current, "Cash Applied (This Run)"), "To invoices in this run's scope")
    with r2[1]:
        c.kpi("Authorized Adjustments This Run", money(current, "Authorized Adjustments (This Run)"),
              "Non-cash; reduce AR, not cash collected")
    with r2[2]:
        c.kpi("Confirmed Not Posted (Ledger)", money(overall, "Confirmed Cash - Not Posted (Ledger)"),
              "Allocation history: reserved, awaiting posting")
    with r2[3]:
        c.kpi("Posted to ERP (Ledger)", money(overall, "Posted Cash (ERP)"), "Posting status is independent")

    def amounts(frame: pd.DataFrame, keep: tuple[str, ...]) -> tuple[pd.DataFrame, list[str]]:
        table = frame.copy()
        money_columns = [col for col in table.columns if col != "Currency" and col not in keep]
        for col in money_columns:
            table[col] = table[col] / 100
        return table, money_columns

    with st.expander("AR invoice clearance by currency: overall and current run", expanded=False):
        table, money_columns = amounts(overall, (
            "Total Invoices", "Overall Fully Cleared", "Overall Partially Cleared", "Overall Uncleared",
            "Credit Balance Invoices", "No Open Balance Invoices", "Invoices with Prior Allocation",
            "Previously Fully Allocated", "Overall Count Clearance Rate", "Overall Amount Clearance Rate"))
        st.markdown("**Overall (all runs)**")
        st.dataframe(table, hide_index=True, use_container_width=True, column_config={
            **{col: c.money_col(col) for col in money_columns},
            "Overall Count Clearance Rate": c.pct_col("Overall Count Clearance Rate"),
            "Overall Amount Clearance Rate": c.pct_col("Overall Amount Clearance Rate"),
        })
        table, money_columns = amounts(current, (
            "Invoices in Scope", "Fully Cleared", "Partially Cleared", "Uncleared", "Count Clearance Rate",
            "Amount Clearance Rate", "Previously Allocated Invoices", "Credit Balance Invoices"))
        st.markdown("**Current run**")
        st.dataframe(table, hide_index=True, use_container_width=True, column_config={
            **{col: c.money_col(col) for col in money_columns},
            "Count Clearance Rate": c.pct_col("Count Clearance Rate"),
            "Amount Clearance Rate": c.pct_col("Amount Clearance Rate"),
        })
        st.caption("**Overall** compares each invoice's open amount at import with everything allocated so far "
                   "(earlier runs and this run); its statuses add up to Total Invoices, and Tie-out Difference "
                   "(open AR - earlier allocations - this-run cash - adjustments - remaining) must be 0. "
                   "**Current run** covers only the balance still open for this run: invoices that earlier runs "
                   "allocated in full are outside its scope (Previously Allocated). Previously Allocated is "
                   "allocation history, not a clearance status, and overlaps the overall statuses. All figures "
                   "are projected before ERP posting; posting status is shown separately. Amounts are never "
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
