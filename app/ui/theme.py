"""
Visual design system: tokens, semantic status tones and the application CSS.

One source for every page.  Principles (enterprise financial SaaS):

* A restrained neutral palette; one accent colour for primary actions and links.
* Colour carries meaning only through five semantic tones - success, warning,
  danger, info, neutral - and every status is also written out as text.
* Subtle 1px borders instead of shadows; small radii; no gradients.
* Tabular numerals everywhere and right-aligned monetary amounts.
* A 4px spacing scale.
"""

from __future__ import annotations

import streamlit as st

# --- Tokens -------------------------------------------------------------------------
# Neutrals (slate scale)
INK = "#101828"          # headings, primary figures
TEXT = "#1D2939"         # body text
SECONDARY = "#475467"    # secondary text, labels
MUTED = "#667085"        # captions, hints
NEUTRAL = "#98A2B3"      # disabled, placeholder, neutral chart series
BORDER = "#E4E7EC"
BORDER_STRONG = "#D0D5DD"
SUBTLE = "#F9FAFB"       # table headers, inset panels
BACKGROUND = "#F7F8FA"   # page
CARD = "#FFFFFF"

# Accent (primary actions, links, focus)
ACCENT = "#3E4FCB"
ACCENT_HOVER = "#3240AE"
ACCENT_SOFT = "#EEF0FB"

# Semantic tones: (solid, soft background, text on soft)
SUCCESS = ("#12805C", "#ECFDF3", "#067647")
WARNING = ("#C4790A", "#FFFAEB", "#93500B")
DANGER = ("#C4320A", "#FEF3F2", "#B42318")
INFO = ("#3E4FCB", "#EEF0FB", "#3240AE")
NEUTRAL_TONE = ("#667085", "#F2F4F7", "#344054")

# Backwards-compatible names (charts and older call sites)
NAVY = INK
TEAL = ACCENT
GREEN = SUCCESS[0]
AMBER = WARNING[0]
RED = DANGER[0]

FONT = 'Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif'

# --- Status vocabulary -> semantic tone ---------------------------------------------
_TONE_WORDS = {
    "success": (
        "PASS", "PASSED", "COMPLETED", "FULLY MATCHED", "APPROVED", "VERIFIED", "ELIGIBLE FOR APPROVAL",
        "PARSED", "AUTHORIZED", "VALID", "ALLOCATIONS STATED", "POSTED", "AUTO-MATCHED", "MANUALLY CONFIRMED",
        "RECOGNISED", "FULLY CLEARED", "AVAILABLE", "YES",
    ),
    "warning": (
        "WARNING", "PASSED WITH WARNINGS", "PENDING", "PENDING REVIEW", "PARTIALLY MATCHED", "MEDIUM",
        "MORE EVIDENCE REQUESTED", "APPROVED - NOT YET APPLIED", "IN PROGRESS", "VALID WITH ISSUES",
        "ROUTED TO REVIEW", "POSTING IN PROGRESS", "PROPOSED", "POSTING", "PARTIAL", "REVIEW",
        "PARTIALLY CLEARED", "PARTIALLY POSTED", "PROPOSED ONLY",
    ),
    "danger": (
        "FAIL", "FAILED", "HIGH", "NO", "UNMATCHED", "REJECTED", "BLOCKED BY FINANCIAL POLICY", "HOLD / ESCALATE",
        "UNREADABLE", "UNAUTHORIZED", "INVALID", "POSTING FAILED", "POSTING_FAILED", "MISSING",
    ),
    "info": (
        "READY TO POST", "READY_TO_POST", "CONFIRMED", "CONFIRMED - NOT POSTED",
    ),
}
_TONES = {"success": SUCCESS, "warning": WARNING, "danger": DANGER, "info": INFO, "neutral": NEUTRAL_TONE}
STATUS_TONE = {word: tone for tone, words in _TONE_WORDS.items() for word in words}

#: Status word -> (background, text) for badges.  Unlisted words are neutral.
STATUS_COLORS = {word: (_TONES[tone][1], _TONES[tone][2]) for word, tone in STATUS_TONE.items()}
NEUTRAL_BADGE = (NEUTRAL_TONE[1], NEUTRAL_TONE[2])
TONE_DOT = {word: _TONES[tone][0] for word, tone in STATUS_TONE.items()}

CSS = f"""
<style>
:root {{
  --ink:{INK}; --text:{TEXT}; --secondary:{SECONDARY}; --muted:{MUTED}; --border:{BORDER};
  --subtle:{SUBTLE}; --card:{CARD}; --accent:{ACCENT};
  --space-1:4px; --space-2:8px; --space-3:12px; --space-4:16px; --space-6:24px;
  --radius:8px;
}}
html, body, [class*="css"], .stApp {{ font-family:{FONT}; -webkit-font-smoothing:antialiased; }}
.stApp {{ background:{BACKGROUND}; color:{TEXT}; }}
.block-container {{ padding-top:1.5rem; padding-bottom:3rem; max-width:1440px; }}
header[data-testid="stHeader"] {{ background:transparent; height:0; }}
div[data-testid="stToolbar"] {{ display:none; }}
h1, h2, h3, h4 {{ color:{INK}; letter-spacing:-0.012em; }}
h3 {{ font-size:0.98rem !important; font-weight:600 !important; margin:0.25rem 0 0.5rem 0 !important; }}
p, li {{ font-size:0.875rem; }}
[data-testid="stCaptionContainer"], .stCaption {{ color:{MUTED} !important; font-size:0.78rem !important; }}
code {{ font-size:0.8rem; }}
hr {{ border-color:{BORDER} !important; margin:1rem 0 !important; }}

/* Sidebar: light, quiet navigation */
section[data-testid="stSidebar"] {{ width:248px !important; min-width:248px !important;
  background:{CARD}; border-right:1px solid {BORDER}; }}
div[data-testid="stSidebarHeader"] img {{ height:36px !important; max-width:210px; }}
[data-testid="stSidebarNav"] a {{ border-radius:6px; padding:4px 10px; margin:1px 0; }}
[data-testid="stSidebarNav"] a span {{ font-size:0.86rem; color:{SECONDARY}; font-weight:500; }}
[data-testid="stSidebarNav"] a:hover {{ background:{SUBTLE}; }}
[data-testid="stSidebarNav"] a[aria-current="page"] {{ background:{ACCENT_SOFT}; }}
[data-testid="stSidebarNav"] a[aria-current="page"] span {{ color:{ACCENT}; font-weight:600; }}
[data-testid="stNavSectionHeader"], [data-testid="stSidebarNav"] header {{ font-size:0.68rem !important;
  text-transform:uppercase; letter-spacing:0.06em; color:{MUTED} !important; font-weight:600; }}
section[data-testid="stSidebar"] .side-meta {{ font-size:0.75rem; color:{MUTED}; line-height:1.5;
  border-top:1px solid {BORDER}; padding-top:0.75rem; margin-top:0.5rem; }}
section[data-testid="stSidebar"] .side-meta b {{ color:{SECONDARY}; font-weight:600; font-size:0.68rem;
  text-transform:uppercase; letter-spacing:0.05em; }}

/* Page header */
.page-header {{ display:flex; justify-content:space-between; align-items:flex-end; gap:24px;
  padding-bottom:var(--space-4); margin-bottom:var(--space-4); border-bottom:1px solid {BORDER}; }}
.page-header .title {{ font-size:1.5rem; font-weight:650; color:{INK}; line-height:1.2; letter-spacing:-0.02em; }}
.page-header .desc {{ color:{MUTED}; font-size:0.875rem; margin-top:4px; }}
.page-header .meta {{ display:grid; grid-template-columns:auto auto; column-gap:12px; row-gap:2px;
  color:{MUTED}; font-size:0.75rem; white-space:nowrap; text-align:left; }}
.page-header .meta b {{ color:{TEXT}; font-weight:500; font-variant-numeric:tabular-nums; }}

/* Workflow status strip: one compact row */
.status-strip {{ display:grid; grid-template-columns:repeat(7, minmax(0, 1fr)); background:{CARD};
  border:1px solid {BORDER}; border-radius:var(--radius); margin:0 0 var(--space-6) 0; }}
@media (max-width: 1100px) {{ .status-strip {{ grid-template-columns:repeat(4, minmax(0, 1fr)); }} }}
.status-cell {{ padding:10px 12px; border-right:1px solid {BORDER}; min-width:0; }}
.status-cell:last-child {{ border-right:none; }}
.status-cell .label {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; font-size:0.68rem;
  color:{MUTED}; font-weight:500; }}
.status-cell .value {{ margin-top:4px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}

/* Badges: soft tone + text (never colour alone) */
.badge {{ display:inline-flex; align-items:center; gap:5px; padding:1px 8px; border-radius:999px;
  font-size:0.72rem; font-weight:550; line-height:1.5; white-space:nowrap; }}
.badge::before {{ content:""; width:6px; height:6px; border-radius:50%; background:var(--dot); flex:none; }}

/* Section titles */
.section-title {{ display:flex; justify-content:space-between; align-items:baseline; gap:12px;
  margin:var(--space-6) 0 var(--space-3) 0; }}
.section-title .t {{ font-size:0.98rem; font-weight:600; color:{INK}; }}
.section-title .s {{ font-size:0.78rem; color:{MUTED}; }}

/* KPI cards */
.kpi {{ background:{CARD}; border:1px solid {BORDER}; border-radius:var(--radius); padding:14px 16px;
  min-height:100px; height:100%; }}
.kpi .label {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; font-size:0.75rem; color:{SECONDARY};
  font-weight:500; }}
.kpi .value {{ font-size:1.5rem; font-weight:600; color:{INK}; margin-top:6px; line-height:1.2;
  font-variant-numeric:tabular-nums; letter-spacing:-0.015em; }}
.kpi .value.small {{ font-size:0.92rem; font-weight:550; line-height:1.5; letter-spacing:0; }}
.kpi .note {{ font-size:0.75rem; color:{MUTED}; margin-top:6px; line-height:1.4; }}
.kpi.primary .value {{ font-size:1.75rem; }}

/* Compact stat row (counts that do not need a full card) */
.stat-row {{ display:flex; flex-wrap:wrap; background:{CARD}; border:1px solid {BORDER};
  border-radius:var(--radius); margin:0 0 var(--space-4) 0; }}
.stat-row .stat {{ flex:1 1 0; min-width:120px; padding:10px 16px; border-right:1px solid {BORDER}; }}
.stat-row .stat:last-child {{ border-right:none; }}
.stat-row .l {{ font-size:0.72rem; color:{SECONDARY}; font-weight:500; white-space:nowrap; }}
.stat-row .v {{ font-size:1.2rem; font-weight:600; color:{INK}; font-variant-numeric:tabular-nums; margin-top:2px; }}
.stat-row .v.danger {{ color:{DANGER[2]}; }} .stat-row .v.warning {{ color:{WARNING[2]}; }}

/* Panels and key-value lists */
.kv {{ display:grid; grid-template-columns:42% 58%; row-gap:6px; font-size:0.84rem; }}
.kv .k {{ color:{MUTED}; }}
.kv .v {{ color:{TEXT}; font-weight:500; text-align:right; font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }}
.callout {{ border:1px solid {INFO[1]}; border-left:3px solid {INFO[0]}; background:{INFO[1]}; padding:10px 12px;
  border-radius:6px; font-size:0.84rem; color:{TEXT}; }}
.callout.warn {{ border-color:#FEDF89; border-left-color:{WARNING[0]}; background:{WARNING[1]}; }}
.callout.block {{ border-color:#FECDCA; border-left-color:{DANGER[0]}; background:{DANGER[1]}; }}
.callout.ok {{ border-color:#ABEFC6; border-left-color:{SUCCESS[0]}; background:{SUCCESS[1]}; }}
.muted {{ color:{MUTED}; font-size:0.78rem; }}
.ai-label, .fact-label {{ display:inline-block; font-size:0.64rem; font-weight:600; border-radius:4px;
  padding:1px 6px; margin-left:6px; letter-spacing:0.04em; vertical-align:1px; }}
.ai-label {{ color:#5925DC; background:#F4F3FF; border:1px solid #D9D6FE; }}
.fact-label {{ color:{SECONDARY}; background:{SUBTLE}; border:1px solid {BORDER_STRONG}; }}

/* Compact HTML tables */
table.ui-table {{ width:100%; border-collapse:separate; border-spacing:0; font-size:0.82rem; background:{CARD};
  border:1px solid {BORDER}; border-radius:var(--radius); overflow:hidden; }}
table.ui-table th {{ background:{SUBTLE}; color:{SECONDARY}; font-weight:500; text-align:left; padding:8px 12px;
  border-bottom:1px solid {BORDER}; font-size:0.74rem; }}
table.ui-table td {{ padding:8px 12px; border-bottom:1px solid {BORDER}; vertical-align:top; color:{TEXT};
  font-variant-numeric:tabular-nums; }}
table.ui-table tr:last-child td {{ border-bottom:none; }}

/* Buttons */
div.stButton > button, div.stDownloadButton > button, div.stFormSubmitButton > button {{
  border-radius:6px; font-weight:550; font-size:0.84rem; box-shadow:none; min-height:36px; }}
div.stButton > button[kind="primary"], div.stFormSubmitButton > button[kind="primary"] {{
  background:{ACCENT}; border-color:{ACCENT}; color:#fff; }}
div.stButton > button[kind="primary"]:hover, div.stFormSubmitButton > button[kind="primary"]:hover {{
  background:{ACCENT_HOVER}; border-color:{ACCENT_HOVER}; }}
div.stButton > button[kind="secondary"], div.stDownloadButton > button {{ background:{CARD}; border-color:{BORDER_STRONG};
  color:{TEXT}; }}
div.stButton > button[kind="secondary"]:hover, div.stDownloadButton > button:hover {{ background:{SUBTLE};
  border-color:{BORDER_STRONG}; color:{INK}; }}

/* Inputs and filters */
div[data-baseweb="input"], div[data-baseweb="select"] > div, div[data-baseweb="textarea"] {{ border-radius:6px !important; }}
div[data-testid="stWidgetLabel"] p {{ font-size:0.75rem; color:{SECONDARY}; font-weight:500; }}

/* Containers, tabs, expanders, data tables */
div[data-testid="stVerticalBlockBorderWrapper"] {{ background:{CARD}; border-color:{BORDER} !important;
  border-radius:var(--radius) !important; }}
div[data-testid="stDataFrame"] {{ border:1px solid {BORDER}; border-radius:var(--radius); }}
div[data-testid="stTabs"] [data-baseweb="tab-list"] {{ gap:20px; border-bottom:1px solid {BORDER}; }}
div[data-testid="stTabs"] button[data-baseweb="tab"] {{ padding:8px 0; }}
div[data-testid="stTabs"] button p {{ font-weight:550; font-size:0.875rem; }}
div[data-testid="stExpander"] details {{ border-color:{BORDER}; border-radius:var(--radius); background:{CARD}; }}
div[data-testid="stExpander"] summary p {{ font-size:0.84rem; font-weight:550; color:{TEXT}; }}
div[data-testid="stAlert"] {{ border-radius:var(--radius); }}
div[data-testid="stMetricValue"] {{ font-variant-numeric:tabular-nums; }}

/* Detail headers (investigation, posting) */
.eyebrow {{ font-size:0.7rem; color:{MUTED}; font-weight:500; text-transform:uppercase; letter-spacing:0.05em; }}
.fig-lg {{ font-size:1.3rem; font-weight:650; color:{INK}; font-variant-numeric:tabular-nums; letter-spacing:-0.01em; }}
.fig-md {{ font-size:1.15rem; font-weight:600; color:{INK}; font-variant-numeric:tabular-nums; }}
.fig-sm {{ font-size:0.9rem; font-weight:550; color:{TEXT}; margin-top:2px; }}
.decision-bar {{ display:flex; flex-wrap:wrap; gap:24px; align-items:center; margin-top:12px; padding-top:12px;
  border-top:1px solid {BORDER}; font-size:0.84rem; color:{TEXT}; }}
.decision-bar .eyebrow {{ margin-right:6px; }}
.decision-bar .grow {{ flex:1 1 280px; }}

/* Data Import */
.imp-scope {{ display:grid; grid-template-columns:repeat(5, minmax(0,1fr)); gap:16px; background:{CARD};
  border:1px solid {BORDER}; border-radius:var(--radius); padding:14px 16px; margin:0.5rem 0 1rem 0; }}
@media (max-width: 900px) {{ .imp-scope {{ grid-template-columns:repeat(2, minmax(0,1fr)); }} }}
.imp-scope .lbl {{ font-size:0.72rem; color:{SECONDARY}; font-weight:500; }}
.imp-scope .fld {{ border:1px solid {BORDER}; border-radius:6px; padding:7px 10px; margin-top:6px; font-size:0.86rem;
  color:{TEXT}; background:{SUBTLE}; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.imp-scope .hint {{ font-size:0.72rem; color:{MUTED}; margin-top:4px; min-height:1em; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }}
.pill {{ display:inline-block; padding:1px 8px; border-radius:999px; font-size:0.72rem; font-weight:550; white-space:nowrap; }}
.pill.ok {{ background:{SUCCESS[1]}; color:{SUCCESS[2]}; }}
.pill.warn {{ background:{WARNING[1]}; color:{WARNING[2]}; }}
.pill.bad {{ background:{DANGER[1]}; color:{DANGER[2]}; }}
.pill.off {{ background:{NEUTRAL_TONE[1]}; color:{NEUTRAL_TONE[2]}; }}
.imp-card-head {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; margin-bottom:8px; }}
.imp-card-head b {{ font-size:0.95rem; color:{INK}; font-weight:600; }}
.imp-file {{ display:flex; gap:12px; align-items:center; background:{SUBTLE}; border:1px solid {BORDER};
  border-radius:6px; padding:10px 12px; }}
.imp-file .ico {{ color:{MUTED}; font-size:1.05rem; }}
.imp-file b {{ font-size:0.86rem; color:{TEXT}; font-weight:550; }}
section[data-testid="stFileUploaderDropzone"] {{ border:1px dashed {BORDER_STRONG}; background:{SUBTLE}; border-radius:6px; }}
.imp-note {{ font-size:0.78rem; color:{WARNING[2]}; margin-top:6px; }}
.imp-sys-title {{ display:flex; justify-content:space-between; align-items:baseline; gap:12px; margin-top:0.75rem; }}
.imp-sys-head {{ display:grid; grid-template-columns:3fr 1fr 1.6fr 2fr 2.2fr; gap:1rem; font-size:0.72rem; color:{SECONDARY};
  font-weight:500; padding-bottom:8px; border-bottom:1px solid {BORDER}; }}
.imp-sys-head .r, .imp-num {{ text-align:right; font-variant-numeric:tabular-nums; }}
.imp-src b {{ font-size:0.86rem; color:{TEXT}; font-weight:550; }}
.imp-runmsg {{ display:flex; gap:10px; align-items:center; font-size:0.86rem; color:{TEXT}; }}
.imp-runmsg span {{ font-weight:700; }}
.imp-runmsg.ok span {{ color:{SUCCESS[2]}; }} .imp-runmsg.warn span {{ color:{WARNING[2]}; }} .imp-runmsg.bad span {{ color:{DANGER[2]}; }}
</style>
"""


def apply_theme() -> None:
    st.markdown(CSS, unsafe_allow_html=True)
