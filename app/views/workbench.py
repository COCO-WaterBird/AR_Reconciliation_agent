"""Exception Workbench - the queue of receipts that need attention."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from ar_reconciliation.core.text_safety import csv_safe

from app.ui import components as c
from app.ui import fmt, layout, services, state
from app.ui.drilldown import bulk_scope, drill_is_current, invoice_tokens, scope_rows

layout.header("Exception Workbench", "Investigate, review and resolve the receipts that were not fully settled.",
              show_status=False)
if not layout.require_run():
    st.stop()

model = services.model()
exceptions = model.exceptions
if exceptions.empty:
    st.success("There are no exceptions in this run.")
    st.stop()

policies = services.policies()
review = services.sheets().get("AI Exception Review", pd.DataFrame())
log = services.sheets().get("AI Exception Log", pd.DataFrame())
analysed = {}
if not review.empty:
    analysed = dict(zip(review["Bank Transaction ID"].astype(object).fillna("").astype(str), review["Analysed By"].astype(object).fillna("").astype(str)))
model_errors = set(log.loc[log["Outcome"] == "Model Error", "Bank Transaction ID"].astype(object).fillna("").astype(str)) if not log.empty else set()
bank_sheet = services.sheets()["Processed Bank Receipts"]
evidence_source = dict(zip(bank_sheet["Bank Transaction ID"].astype(str),
                           bank_sheet.get("Evidence Source", pd.Series([""] * len(bank_sheet))).astype(object).fillna("")))


engine_matched = set(exceptions.loc[exceptions["Match Status"].isin(["Fully Matched", "Partially Matched"]),
                                    "Bank Receipt ID"])


def ai_status(txn: str) -> str:
    if txn in engine_matched and txn not in analysed:
        return "Not Applicable (Engine Match)"
    if txn in model_errors:
        return "Deterministic Fallback"
    return services.ai_source(analysed.get(txn, "")).replace(" (LLM Unavailable)", "")


def validation_status(txn: str) -> str:
    policy = policies.get(txn)
    if policy is None or policy.ai_recommendation == "Not analyzed":
        return "Not Evaluated"
    if policy.execution_allowed:
        return "Eligible for Approval"
    if policy.final_decision == "Hold / Escalate":
        return "Hold / Escalate"
    if policy.blocking_reasons:
        return "Blocked by Financial Policy"
    return "No Executable Proposal"


queue = pd.DataFrame({
    "Priority": exceptions["Priority"],
    "Transaction ID": exceptions["Bank Receipt ID"],
    "Customer": exceptions["Customer Name"],
    "Currency": exceptions["Currency"],
    "Unresolved Amount": exceptions["unresolved_cents"] / 100,
    "Exception Category": exceptions["Exception Category"],
    "AI Investigation": [ai_status(t) for t in exceptions["Bank Receipt ID"]],
    "Evidence": ["Available" if r != "No supporting document provided" or evidence_source.get(t) else "Missing"
                 for t, r in zip(exceptions["Bank Receipt ID"], exceptions["Supporting Evidence Reference"])],
    "Evidence Source": [evidence_source.get(t) or "None" for t in exceptions["Bank Receipt ID"]],
    "Financial Validation": [validation_status(t) for t in exceptions["Bank Receipt ID"]],
    "Review Status": exceptions["Review Status"],
    "Required Action": [policies[t].required_action if t in policies else a
                        for t, a in zip(exceptions["Bank Receipt ID"], exceptions["Recommended Action"])],
    "Receipt Date": pd.to_datetime(exceptions["Receipt Date"], errors="coerce"),
    # Exception aging: days from the receipt to the run's aging date (latest bank date).
    "Days Open": (pd.Timestamp(model.as_of) - pd.to_datetime(exceptions["Receipt Date"], errors="coerce")).dt.days
    if model.as_of else None,
    "Receipt Amount": exceptions["receipt_cents"] / 100,
    # Invoices named in the receipt's memo (structured, extracted) - not an applied allocation.
    "Memo Invoices": exceptions["Related Invoice ID"].astype(object).fillna("").astype(str).replace("None referenced", ""),
    # The AI's proposal is a candidate only until a reviewer approves it.
    "AI Candidate Invoices (Unconfirmed)": exceptions["AI Proposed Allocation"].astype(object).fillna("").astype(str),
})


# --- Summary cards -------------------------------------------------------------------
open_q = queue[queue["Review Status"] != "Approved"]
c.stat_row([
    ("Open Exceptions", len(open_q)),
    ("Pending Investigation", int((open_q["AI Investigation"] == "Not Analyzed").sum()), "warning"),
    ("Pending Review", int((open_q["Review Status"] == "Pending Review").sum()), "warning"),
    ("Pending Application", int((open_q["Review Status"] == "Approved - Not Yet Applied").sum()), "warning"),
    ("High Priority", int((open_q["Priority"] == "High").sum()), "danger"),
    ("Resolved by Approval", int((queue["Review Status"] == "Approved").sum())),
])

# --- Drill-down scope (from Management Attention) -----------------------------------
drill = st.session_state.get("wb_drill")
if drill and not drill_is_current(drill, services.current_run_marker()):
    # Belongs to another batch or run: never applied to this one.
    st.session_state.wb_drill = None
    drill = None
    st.info("The previous drill-down belonged to an earlier reconciliation run and was cleared.")
in_scope = queue
if drill:
    wanted = set(drill["ids"])
    in_scope = scope_rows(queue, drill)
    scope_cents = int(exceptions.loc[in_scope.index, "unresolved_cents"].sum())
    expected = int(sum(drill["amounts"]))
    with st.container(border=True):
        info, clear = st.columns([5, 1])
        info.markdown(
            f"**Drill-down scope:** {fmt.esc(drill['issue'])} ({fmt.esc(drill['currency'])}) — "
            f"{len(in_scope)} of {len(wanted)} receipts, {fmt.esc(fmt.money(scope_cents / 100, drill['currency']))} "
            f"<span class='muted'>({fmt.esc(drill['basis'])}; batch {fmt.esc(drill['batch'] or 'n/a')})</span>",
            unsafe_allow_html=True)
        if len(in_scope) != len(wanted) or scope_cents != expected:
            info.warning("The workbench queue does not hold every receipt of this item "
                         f"({len(in_scope)} of {len(wanted)}; {scope_cents / 100:,.2f} of {expected / 100:,.2f}).")
        if clear.button("Clear Drill-down", use_container_width=True):
            st.session_state.wb_drill = None
            st.rerun()

# --- Filters -----------------------------------------------------------------------
with st.container(border=True):
    f1 = st.columns([2.6, 1, 1.6, 1, 1.2])
    search = f1[0].text_input("Search", placeholder="Customer, transaction ID or invoice number", key="wb_search")
    currency = f1[1].selectbox("Currency", ["All"] + sorted(queue["Currency"].unique()), key="wb_currency")
    category = f1[2].selectbox("Exception Category", ["All"] + sorted(queue["Exception Category"].unique()), key="wb_category")
    priority = f1[3].selectbox("Priority", ["All", "High", "Medium", "Low"], key="wb_priority")
    sort = f1[4].selectbox("Sort By", ["Priority", "Unresolved Amount", "Receipt Date"], key="wb_sort")
    more = st.expander("More filters: evidence, review, validation, AI investigation", expanded=False)
    f2 = more.columns([1.2, 1.4, 1.6, 1.4, 1.4])
    evidence = f2[0].selectbox("Evidence", ["All", "Available", "Missing"], key="wb_evidence")
    review_f = f2[1].selectbox("Review Status", ["All"] + sorted(queue["Review Status"].unique()), key="wb_review")
    validation_f = f2[2].selectbox("Financial Validation", ["All"] + sorted(queue["Financial Validation"].unique()),
                                   key="wb_validation")
    ai_f = f2[3].selectbox("AI Investigation", ["All"] + sorted(queue["AI Investigation"].unique()), key="wb_ai")
    show_resolved = f2[4].toggle("Include resolved", value=False, key="wb_resolved")

# A drill-down shows its whole scope (resolved items included, so the count and
# amount match the attention item); otherwise the open queue.
frame = in_scope if drill else (queue if show_resolved else open_q)
if search:
    needle = search.strip().lower()
    token = search.strip().upper()
    frame = frame[(frame["Transaction ID"].str.lower().str.contains(needle, regex=False))
                  | (frame["Customer"].str.lower().str.contains(needle, regex=False))
                  | frame["Memo Invoices"].apply(lambda v: token in invoice_tokens(v))]
for column, value in (("Currency", currency), ("Exception Category", category), ("Priority", priority),
                      ("Evidence", evidence), ("Review Status", review_f), ("Financial Validation", validation_f),
                      ("AI Investigation", ai_f)):
    if value != "All":
        frame = frame[frame[column] == value]

if sort == "Priority":
    order = {"High": 0, "Medium": 1, "Low": 2}
    frame = frame.assign(_p=frame["Priority"].map(order)).sort_values(["_p", "Currency", "Unresolved Amount"],
                                                                     ascending=[True, True, False]).drop(columns="_p")
elif sort == "Unresolved Amount":
    # Amounts in different currencies are not comparable: rank within each currency.
    frame = frame.sort_values(["Currency", "Unresolved Amount"], ascending=[True, False])
else:
    frame = frame.sort_values("Receipt Date", ascending=False)
if sort == "Unresolved Amount" and currency == "All" and frame["Currency"].nunique() > 1:
    st.caption("Amounts are ranked within each currency; select a currency to rank a single currency.")

st.session_state.queue_order = list(frame["Transaction ID"])

# What the bulk actions act on: exactly the rows shown below.
visible_cents = exceptions.loc[frame.index].groupby("Currency")["unresolved_cents"].sum()
filtered = drill is not None and len(frame) != len(in_scope)
st.caption(
    (f"Showing {len(frame)} of {len(in_scope)} receipts in the drill-down scope (further filtered). " if filtered else
     f"Showing {len(frame)} receipts{' (drill-down scope)' if drill else ''}. ")
    + "Unresolved: " + (" · ".join(fmt.money(v / 100, cur) for cur, v in visible_cents.items()) or "none")
    + ". Bulk actions apply to these rows only.")

# --- Queue -------------------------------------------------------------------------
display = frame
event = st.dataframe(display, hide_index=True, use_container_width=True, height=440, on_select="rerun",
                     selection_mode="multi-row", key="wb_table", column_config={
                         "Transaction ID": c.text_col("Transaction ID", pinned=True),
                         "Receipt Date": c.date_col("Receipt Date"),
                         "Receipt Amount": c.money_col("Receipt Amount"),
                         "Priority": c.text_col("Priority", width="small"),
                         "Currency": c.text_col("Currency", width="small"),
                         "Unresolved Amount": c.money_col("Unresolved Amount"),
                         "Customer": c.text_col("Customer"),
                         "Exception Category": c.text_col("Exception Category"),
                         "AI Investigation": c.text_col("AI Investigation"),
                         "Financial Validation": c.text_col("Financial Validation"),
                         "Review Status": c.text_col("Review Status"),
                         "Required Action": c.text_col("Required Action", width="large"),
                         "AI Candidate Invoices (Unconfirmed)": c.text_col("AI Candidate Invoices (Unconfirmed)",
                                                                           width="large"),
                     })
selected = [display.iloc[i]["Transaction ID"] for i in (event.selection.rows if event and event.selection else [])]
st.caption(f"{len(selected)} selected. Select one row to open its investigation, or several to analyze them."
           if selected else "Select a row to open its investigation, or several rows to analyze them.")

actions = st.columns([1.3, 1.6, 1.6, 1.6, 1.4])
open_clicked = actions[0].button("Open Investigation", type="primary", disabled=len(selected) != 1,
                                 use_container_width=True, help="Select exactly one row.")
analyze_selected = actions[1].button(f"Analyze Selected ({len(selected)})", disabled=not selected or st.session_state.busy,
                                     use_container_width=True)
pending, failed = bulk_scope(frame, model_errors)
analyzable = set(services.sheets().get("Unmatched Bank Receipts", pd.DataFrame()).get("Bank Transaction ID", pd.Series(dtype=str)).astype(object).fillna("").astype(str))
analyze_all = actions[2].button(f"Analyze Pending in View ({len(pending)})", disabled=not pending or st.session_state.busy,
                                use_container_width=True, help="Not-yet-analyzed receipts among the rows shown.")
rerun_failed = actions[3].button(f"Re-run Failed in View ({len(failed)})", disabled=not failed or st.session_state.busy,
                                 use_container_width=True,
                                 help="Receipts where the LLM was unavailable and the deterministic fallback was used.")
actions[4].download_button("Export Queue (CSV)", csv_safe(display).to_csv(index=False).encode(),
                           file_name=f"exception_queue_{model.run_id}.csv", mime="text/csv", use_container_width=True)
st.caption("Investigation proposes resolutions only. Nothing is approved or applied until a reviewer acts on each "
           "receipt, and the financial policy can block an approval.")
reprocess_cols = st.columns([1.8, 5])
reprocess_clicked = reprocess_cols[0].button(
    "Reprocess Exceptions", disabled=st.session_state.busy, use_container_width=True,
    help="Re-match only what is still unresolved, on each receipt's remaining amount, against the ERP's current "
         "open AR. Confirmed and posted allocations are kept and never re-matched.")
reprocess_cols[1].caption("Use after new evidence, a corrected structured file, a withdrawn allocation or an ERP "
                          "posting. A new period's files go through Data Import (New Reconciliation Run).")
if reprocess_clicked:
    with st.spinner("Reprocessing unresolved receipts..."):
        ok, message = services.reprocess_run()
    state.flash(message, "success" if ok else "error")
    st.rerun()

# --- Batch application (explicit, previewed scope) -----------------------------------
preview = services.apply_preview()
with st.expander(f"Apply All Approved Decisions ({len(preview)} eligible)", expanded=False):
    if preview.empty:
        st.caption("No approved, still valid and not yet applied resolution or deduction in this run.")
    else:
        totals = preview.groupby("Currency")[["Cash Application", "Non-cash Adjustment"]].sum()
        st.markdown(
            f"**{len(preview)} eligible item(s)** across **{preview['Bank Transaction ID'].nunique()} receipt(s)**. "
            + " · ".join(f"{cur}: cash {fmt.money(r['Cash Application'], cur)}, non-cash "
                         f"{fmt.money(r['Non-cash Adjustment'], cur)}" for cur, r in totals.iterrows()))
        st.dataframe(preview, hide_index=True, use_container_width=True,
                     column_config={"Cash Application": c.money_col("Cash Application"),
                                    "Non-cash Adjustment": c.money_col("Non-cash Adjustment")})
        scope = sorted(preview["Bank Transaction ID"].unique())
        if st.button(f"Apply These {len(preview)} Item(s)", type="primary", disabled=st.session_state.busy,
                     help="Applies exactly the receipts listed above, each once."):
            ok, message, _ = services.apply_approved(scope)
            state.flash(message, "success" if ok else "error")
            st.rerun()

if open_clicked:
    st.session_state.selected_txn = selected[0]
    st.switch_page("views/investigation.py")
for clicked, ids in ((analyze_selected, selected), (analyze_all, pending), (rerun_failed, failed)):
    if clicked:
        skipped = [t for t in ids if t not in analyzable]
        ids = [t for t in ids if t in analyzable]
        if not ids:
            state.flash("The selected receipts were matched by the engine; they need confirmation, not an AI "
                        "investigation.", "info")
            st.rerun()
        with st.spinner(f"Investigating {len(ids)} exceptions..."):
            ok, message = services.analyze(ids)
        state.flash(message, "success" if ok else "error")
        st.rerun()
