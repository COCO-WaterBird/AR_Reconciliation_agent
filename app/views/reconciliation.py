"""Reconciliation - every receipt with its result; select one for detail."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ar_reconciliation.core.text_safety import csv_safe
from ar_reconciliation.reporting.statuses import RECEIPT_VIEWS, receipt_view_masks

from app.ui import components as c
from app.ui import fmt, layout, services

layout.header("Reconciliation", "Results of the deterministic matching engine, by bank receipt and by AR invoice.", show_status=False)
if not layout.require_run():
    st.stop()

# Two views of the same allocations: by bank receipt (unchanged) and by AR invoice.
bank_tab, ar_tab = st.tabs(["Bank Receipts", "AR Invoices"])
with ar_tab:
    from app.ui import ar_invoices

    ar_invoices.render(services.model().run_id)

with bank_tab:
    model = services.model()
    results = model.cash_results.copy()
    # Held for Review and Unapplied Cash are both still open; together they are the
    # Remaining Amount.  Cash settled before this run is shown separately (Previously
    # Applied), so every row ties: Gross = Previously Applied + Applied + Fee /
    # Rounding Adjustment + Held for Review + Unapplied Cash = ... + Remaining.
    results["Remaining Amount"] = results["Unapplied Cash"] + results["Held for Review"]

    # The views and their counts use the same definitions as the Overview
    # (reporting.statuses.RECEIPT_VIEWS), so both pages show the same numbers.
    masks = receipt_view_masks(results)
    VIEWS = {"All Transactions": pd.Series(True, index=results.index)}
    VIEWS.update({name: masks[name] for name in RECEIPT_VIEWS
                  if name in ("Fully Matched", "Partially Matched", "Unmatched", "Pending Review") or masks[name].any()})
    counts = {name: int(mask.sum()) for name, mask in VIEWS.items()}
    view = st.segmented_control("View", [f"{k} ({v})" for k, v in counts.items()], default=f"All Transactions ({counts['All Transactions']})",
                                key="recon_view", label_visibility="collapsed")
    view_name = (view or "All Transactions").rsplit(" (", 1)[0]
    if view_name not in VIEWS:
        view_name = "All Transactions"
    if counts.get("Previously Reconciled"):
        st.caption(f"{counts['Previously Reconciled']:,} receipts were settled before this run (in the source system or "
                   "by an earlier run in the business ledger); they count as Previously Reconciled on every page.")

    filters = st.columns([3, 1.2, 1.4])
    search = filters[0].text_input("Search", placeholder="Search by transaction ID, customer or invoice number",
                                   label_visibility="collapsed", key="recon_search")
    currency = filters[1].selectbox("Currency", ["All Currencies"] + sorted(results["Currency"].unique()),
                                    label_visibility="collapsed", key="recon_currency")
    method = filters[2].selectbox("Match Method", ["All Match Methods"] + sorted(m for m in results["Match Method"].unique() if m),
                                  label_visibility="collapsed", key="recon_method")

    frame = results[VIEWS[view_name]]
    if search:
        needle = search.strip().lower()
        frame = frame[frame.apply(lambda r: needle in " ".join(str(r[k]) for k in
                                                               ["Bank Receipt ID", "Customer Name", "Invoices Applied"]).lower(), axis=1)]
    if currency != "All Currencies":
        frame = frame[frame["Currency"] == currency]
    if method != "All Match Methods":
        frame = frame[frame["Match Method"] == method]

    display = frame[["Bank Receipt ID", "Customer Name", "Receipt Date", "Currency", "Gross Receipt Amount",
                     "Previously Applied", "Applied to AR", "Fee / Rounding Adjustment", "Held for Review", "Unapplied Cash",
                     "Remaining Amount", "Invoices Applied", "Match Method", "Evidence Source", "Match Status",
                     "Review Status"]].copy()
    display["Receipt Date"] = pd.to_datetime(display["Receipt Date"], errors="coerce")
    display["Invoices Applied"] = display["Invoices Applied"].replace("", "None")
    # Across runs, from the business ledger: confirmed, posted and still available.
    ledger_view = services.ledger_receipts()
    if not ledger_view.empty:
        ledger_view = ledger_view[["Bank Receipt ID", "Confirmed Not Posted", "Posted", "Available to Allocate", "Posting Status"]]
        ledger_view = ledger_view.assign(**{"Bank Receipt ID": ledger_view["Bank Receipt ID"].astype(str).str.upper()})
        display = display.assign(_key=display["Bank Receipt ID"].astype(str).str.upper()).merge(
            ledger_view.rename(columns={"Bank Receipt ID": "_key"}), on="_key", how="left").drop(columns="_key")
        display["Posting Status"] = display["Posting Status"].fillna("Not Ready")

    st.caption(f"{len(display):,} of {len(results):,} receipts. Select a row to see its detail.")
    event = st.dataframe(display, hide_index=True, use_container_width=True, height=420, on_select="rerun",
                         selection_mode="single-row", key="recon_table", column_config={
                             # Fixed pixel widths: the frame scrolls horizontally with the receipt ID pinned,
                             # so trailing text columns (Match Method, statuses) are never squeezed or clipped.
                             "Bank Receipt ID": st.column_config.TextColumn("Bank Receipt ID", width=120, pinned=True),
                             "Customer Name": st.column_config.TextColumn("Customer Name", width=190),
                             "Receipt Date": c.date_col("Receipt Date", width=105),
                             "Currency": st.column_config.TextColumn("Currency", width=75),
                             "Gross Receipt Amount": c.money_col("Gross Amount", width=115),
                             "Previously Applied": c.money_col("Previously Applied", width=125,
                                                               help="Settled before this run: in the source system or "
                                                                    "by an earlier run (business ledger)."),
                             "Applied to AR": c.money_col("Applied Amount", width=115, help="Applied to AR in this run."),
                             "Fee / Rounding Adjustment": c.money_col("Fee / Rounding Adj.", width=125),
                             "Held for Review": c.money_col("Held for Review", width=120,
                                                            help="Not applied; waiting for a reviewer decision."),
                             "Unapplied Cash": c.money_col("Unapplied Cash", width=120,
                                                           help="Not applied; on account (e.g. an overpayment remainder)."),
                             "Remaining Amount": c.money_col("Remaining Amount", width=130,
                                                             help="Held for Review + Unapplied Cash."),
                             "Invoices Applied": st.column_config.TextColumn("Matched Invoice(s)", width=200),
                             "Match Method": st.column_config.TextColumn("Match Method", width=260),
                             "Evidence Source": st.column_config.TextColumn("Evidence Source", width=170),
                             "Match Status": st.column_config.TextColumn("Match Status", width=140),
                             "Review Status": st.column_config.TextColumn("Review Status", width=150),
                             "Confirmed Not Posted": c.money_col("Confirmed Not Posted", width=145),
                             "Posted": c.money_col("Posted", width=110),
                             "Available to Allocate": c.money_col("Available", width=110),
                             "Posting Status": st.column_config.TextColumn("Posting Status", width=130),
                         })
    st.download_button("Download Filtered Results (CSV)", csv_safe(display).to_csv(index=False).encode(),
                       file_name=f"reconciliation_{view_name.lower().replace(' ', '_')}_{model.run_id}.csv",
                       mime="text/csv")

    rows = event.selection.rows if event and event.selection else []
    if rows:
        txn = display.iloc[rows[0]]["Bank Receipt ID"]
        detail = services.detail(txn)
        bank = detail.bank
        cur = fmt.text(bank.get("Currency"))
        st.write("")
        with st.container(border=True):
            top = st.columns([4, 1])
            top[0].markdown(f"### {fmt.esc(txn)} — {fmt.esc(bank.get('Customer Name'))}", unsafe_allow_html=True)
            sr = detail.status_row
            # Matching, review and posting are independent statuses: shown side by side, never merged.
            top[0].markdown(" &nbsp; ".join(
                f"<span class='muted'>{label}</span> {c.badge(value)}" for label, value in (
                    ("Match", sr["Match Status"] if sr is not None else "Not Available"),
                    ("Review", sr["Review Status"] if sr is not None else "Not Available"),
                    ("Posting", fmt.text(display.iloc[rows[0]].get("Posting Status"), "Not Ready")))),
                unsafe_allow_html=True)
            if detail.status_row is not None and detail.status_row["Match Status"] in {"Unmatched", "Partially Matched", "Refund / Reversal"} \
                    or (detail.status_row is not None and detail.status_row["Review Status"] != "Not Required"):
                if top[1].button("Open Investigation", type="primary", use_container_width=True):
                    st.session_state.selected_txn = txn
                    st.switch_page("views/investigation.py")
            a, b, d = st.columns(3)
            with a:
                st.markdown("**Original Bank Receipt**")
                c.kv([
                    ("Receipt Date", fmt.day(bank.get("Value Date"))),
                    ("Customer ID", fmt.text(bank.get("ERP Customer ID"))),
                    ("Gross Amount", fmt.money(bank.get("Gross Receipt Amount"), cur)),
                    ("Bank Fees", fmt.money(bank.get("Bank Fees"), cur)),
                    ("Net Amount", fmt.money(bank.get("Net Amount"), cur)),
                    ("Remittance", fmt.text(bank.get("Memo / Remittance Detail"))),
                ])
            with b:
                st.markdown("**Matching Logic**")
                s = detail.status_row
                c.kv([
                    ("Match Method", fmt.text(bank.get("Match Method"), "Not Matched")),
                    ("Match Status", s["Match Status"] if s is not None else "Not Available"),
                    ("Review Status", s["Review Status"] if s is not None else "Not Available"),
                    ("Previously Applied", fmt.money(display.iloc[rows[0]]["Previously Applied"], cur, missing=f"{cur} 0.00")),
                    ("Applied Amount (This Run)", fmt.money(bank.get("AR Applied Amount Total"), cur, missing=f"{cur} 0.00")),
                    ("Fee / Rounding Adj.", fmt.money(bank.get("Fee / Rounding Adjustment"), cur, missing=f"{cur} 0.00")),
                    ("Unapplied Cash", fmt.money(bank.get("Unapplied Amount"), cur, missing=f"{cur} 0.00")),
                    ("Held for Review", fmt.money(bank.get("Held For Review Amount"), cur, missing=f"{cur} 0.00")),
                    ("Posting Status", fmt.text(display.iloc[rows[0]].get("Posting Status"), "Not Ready")),
                ])
            with d:
                st.markdown("**Engine Notes**")
                st.markdown(f"<div class='muted'>{fmt.esc(fmt.text(bank.get('Processing Notes')))}</div>", unsafe_allow_html=True)
                if fmt.text(bank.get("Structured Evidence"), ""):
                    st.markdown("**Structured Evidence**")
                    st.markdown(f"<div class='muted'>{fmt.esc(fmt.text(bank.get('Evidence Source')))}: "
                                f"{fmt.esc(bank.get('Structured Evidence'))}</div>", unsafe_allow_html=True)
            st.markdown("**Related AR Invoices (cash applied)**")
            inv = detail.applied_invoices
            if inv.empty:
                st.caption("No invoice received cash from this receipt.")
            else:
                st.dataframe(pd.DataFrame({
                    "Invoice Number": inv["Invoice Number"], "Due Date": pd.to_datetime(inv["Due Date"], errors="coerce"),
                    "Currency": inv["Currency"], "Open Amount": inv["Open Amount"], "Applied Amount": inv["Applied Amount"],
                    "Remaining Balance": inv["Residual Amount"], "Status": inv["Suggested Recon Status"],
                }), hide_index=True, use_container_width=True, column_config={
                    "Due Date": c.date_col("Due Date"), "Open Amount": c.money_col("Open Amount"),
                    "Applied Amount": c.money_col("Applied Amount"), "Remaining Balance": c.money_col("Remaining Balance"),
                })
