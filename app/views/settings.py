"""Settings and Diagnostics - reviewer, AI provider status, policy configuration (read-only)."""

from __future__ import annotations

import json
import platform
from pathlib import Path

import pandas as pd
import streamlit as st

from ar_reconciliation.reporting.config import load_config

from app.ui import components as c
from app.ui import layout, services, state

layout.header("Settings", "Reviewer identity, investigation mode, reporting configuration and diagnostics.",
              show_status=False)

with st.container(border=True):
    st.markdown("### Reviewer (Demo User and Simulated Role)")
    r1, r2 = st.columns([2, 1])
    r1.text_input("Reviewer name", key="reviewer", placeholder="First and last name",
                  help="Recorded with each review decision. Self-declared: there is no enterprise sign-in.")
    r2.selectbox("Role", ["AR Analyst", "Finance Approver"], key="role",
                 help="AR Analyst investigates and submits; a different Finance Approver authorizes non-cash "
                      "adjustments (maker-checker). Enforced in the service layer.")
    st.caption("Simulated roles for the demo: the name and role are self-declared and not authenticated. This shows "
               "where segregation of duties is enforced; it is not SSO, IAM or SOX compliance.")

with st.container(border=True):
    st.markdown("### AI-Assisted Investigation")
    ok, status = services.llm_status()
    c.kv([("AI Provider", "OpenAI-compatible endpoint"), ("API Key", "Configured (hidden)" if ok else "Not Configured"),
          ("Model", __import__("os").environ.get("AR_AGENT_MODEL", "gpt-4o") if ok else "Not Applicable")])
    st.toggle("Use AI-Assisted Investigation (LLM)", key="use_llm", disabled=not ok,
              help="When off, or when no key is configured, investigations use the deterministic analysis. "
                   "Only extracted facts and masked short quotes are sent to the model (decision E3).")
    if not ok:
        st.caption("Set OPENAI_API_KEY in the environment or the .env file to enable it. The key is never displayed.")

with st.container(border=True):
    st.markdown("### Reporting and Financial Policy Configuration")
    config = load_config()
    c.kv([("Reporting Currency", config.reporting_currency or "None - amounts shown in original currency"),
          ("FX Rates", config.fx_status),
          ("As-of Date", str(config.as_of_date) if config.as_of_date else "Latest bank posting date (default)")])
    st.caption("Read-only. Thresholds and policies are changed in reporting_config.json and the policy module by "
               "an administrator, not from this page; the UI cannot relax financial controls.")
    with st.expander("View reporting configuration"):
        st.code(json.dumps({k: v for k, v in config.raw.items() if not k.startswith("_")}, indent=2), language="json")

with st.container(border=True):
    st.markdown("### Matching and Fee Policies (Versioned)")
    rules = services.rules_config()
    st.caption(f"Active version {rules.get('version', '')} (from {Path(rules.get('_source', '')).name}). Hard financial "
               "controls - customer and currency identity, open balances, the cash cap, holds, approvals and the "
               "controls - are code and cannot be changed here. The AI never sets these values.")
    matching = dict(rules["matching"])
    with st.form("rules_form"):
        m1, m2, m3 = st.columns(3)
        matching["amount_tolerance_cents"] = m1.number_input("Amount tolerance (cents)", 0, 100,
                                                             int(matching["amount_tolerance_cents"]))
        matching["rounding_tolerance_cents"] = m2.number_input("Rounding tolerance (cents)", 0, 100,
                                                               int(matching["rounding_tolerance_cents"]))
        matching["small_residual_write_off_cents"] = m3.number_input(
            "Small residual write-off review (cents)", 0, 10_000, int(matching["small_residual_write_off_cents"]))
        m4, m5, m6 = st.columns(3)
        matching["max_partial_residual_ratio"] = m4.number_input(
            "Max partial residual ratio", 0.0, 0.5, float(matching["max_partial_residual_ratio"]), step=0.01)
        matching["min_partial_residual_cents"] = m5.number_input("Min partial residual (cents)", 0, 10_000,
                                                                 int(matching["min_partial_residual_cents"]))
        matching["max_candidates_per_bank_receipt"] = m6.number_input(
            "Candidate search cap", 10, 200, int(matching["max_candidates_per_bank_receipt"]))
        strategies = dict(rules.get("strategies", {}))
        s1, s2 = st.columns(2)
        strategies["amount_combination"] = s1.checkbox("Amount-combination matching (no memo reference)",
                                                       bool(strategies.get("amount_combination", True)))
        strategies["partial_combination"] = s2.checkbox("Partial-amount fallback (single plausible invoice)",
                                                        bool(strategies.get("partial_combination", True)))
        fees = json.loads(json.dumps(rules.get("fees", {})))
        fees["evidence_required"] = st.checkbox("Settlement fees require an evidence reference",
                                                bool(fees.get("evidence_required", True)))
        channel_rows = pd.DataFrame([
            {"Channel": k, "Fee Type": v.get("fee_type", ""), "Max %": float(v.get("max_pct", 0)),
             **{f"Max {cur}": float(v.get("max_amount", {}).get(cur, 0)) for cur in ("USD", "CAD", "EUR")}}
            for k, v in fees.get("channels", {}).items()])
        edited = st.data_editor(channel_rows, hide_index=True, use_container_width=True, disabled=["Channel", "Fee Type"],
                                key="rules_fee_table")
        saved = st.form_submit_button("Save as New Version", type="primary", disabled=not st.session_state.reviewer)
    if saved:
        for _, row in edited.iterrows():
            channel = fees["channels"][row["Channel"]]
            channel["max_pct"] = float(row["Max %"])
            channel["max_amount"] = {cur: float(row[f"Max {cur}"]) for cur in ("USD", "CAD", "EUR")}
        new_rules = {**{k: v for k, v in rules.items() if k != "_source"}, "matching": matching,
                     "strategies": strategies, "fees": fees}
        ok, message = services.save_rules_config(new_rules)
        state.flash(message, "success" if ok else "error")
        st.rerun()
    versions = services.ledger().rule_versions()
    if versions:
        st.markdown("**Versions used by runs**")
        st.dataframe(pd.DataFrame(versions).rename(columns={"version": "Version", "sha256": "SHA-256",
                                                            "recorded_at": "First Used", "author": "Saved By"}),
                     hide_index=True, use_container_width=True)

with st.expander("Diagnostics"):
    c.kv([("Session workspace", str(state.workspace())), ("Result workbook", str(state.result_path())),
          ("Document store", str(state.evidence_dir())), ("Python", platform.python_version()),
          ("Streamlit", st.__version__)])
    st.divider()
    st.markdown("**Reset Workspace**")
    st.caption("Deletes the workspace: results, uploaded documents, review decisions, the business ledger and the "
               "mock ERP. This cannot be undone.")
    confirm = st.checkbox("I understand that all results and decisions in this session will be discarded.")
    if st.button("Reset Workspace", disabled=not confirm):
        state.reset_workspace()
        st.rerun()
