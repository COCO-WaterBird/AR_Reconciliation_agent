# AR Reconciliation Agent — Enterprise Target Architecture and Migration Plan

Status: **Proposed (design only, no code changed)**
Date: 2026-11-30
Scope: FastAPI, LangGraph, PostgreSQL, Apache Kafka, Streamlit, and the existing Python reconciliation engine.

This document is written against the code on `main` at `14638de`. Every recommendation names the
existing module it reuses. Nothing here changes matching rules, tolerances, policies FP-01..FP-10,
or business decisions D1–D9, E1–E5 and G1–G4. Section 0 lists the decisions that need Finance
Product Owner approval before the related phase starts.

---

## 0. Decisions that need business approval

CLAUDE.md asks for approval on significant business decisions. Each item below has a recommendation.
None of them blocks Phase 0–2. Each blocks the phase named in brackets.

**Approved by the Finance Product Owner on 2026-12-01: B1 and B3**, as recommended below.
B2 and B4–B7 are still open.

| # | Decision | Business implication | Recommendation |
|---|---|---|---|
| B1 | **System of record for approvals and the audit trail** [Phase 5] | Today Approval Records and the Audit Trail live in the result workbook. The README says plainly that "a workbook is not a tamper-proof store". After B1, auditors read PostgreSQL (or an export of it), and the workbook becomes a generated report. | **Approved 2026-12-01.** Move to PostgreSQL. Keep the workbook as a read-only export with the same sheets. Cut over only after the shadow-compare phase shows zero differences. |
| B2 | **Authenticated identity replaces self-declared reviewer/role** [Phase 7] | Maker-checker is currently a demo control (the name is typed into Settings). An API has to bind decisions to a verified principal, or the API becomes the weakest control. | OIDC/JWT-ready principals, with a static dev token per role in local `.env`. Separation of duties is checked on principal ID, not on display name. |
| B3 | **Meaning of the "Historical Allocation Ledger" input** [Phase 4] | ERP open AR *already* nets historical cash. Reserving history again would understate open AR and block legitimate matches. | **Approved 2026-12-01.** Import history as **evidence and duplicate guard only**: payment patterns, receipt IDs already applied, invoices already cleared. It never becomes a reservation against an ERP balance that already reflects it. Allocations this system made stay authoritative in the ledger, as they are today. |
| B4 | **Email and remittance facts in automatic matching** | G2 allows only structured files to drive automatic matches. "Structured Email / Remittance Information" is now a first-class input. | **Keep G2.** Email-derived payment records are snapshotted *before* the run, so the run cites them, but they feed review and the agent only. Remittance Advice files keep driving exact-tie matches as today. |
| B5 | **When AI investigations run** | An LLM call per exception costs money and sends masked data out (E3). | After every run, start investigations with the deterministic rules backend. LLM-assisted investigation starts on reviewer request, or automatically within a per-run budget. |
| B6 | **Agent tool access versus E3** | Dynamic tools let the model ask for more data than today's fixed context. | Every tool result passes through `evidence/privacy.py` (masking, quotes ≤ 300 characters) before it reaches an external model. With a local model the same masking applies by default. |
| B7 | **Reversal of posted entries** | Still not implemented. Posted allocations stay immutable. | Keep out of scope. The schema reserves a `REVERSAL` allocation kind but nothing writes it. |

---

## 1. Current architecture (what exists today)

### 1.1 Inventory of existing functionality

| Capability | Where it lives | Notes |
|---|---|---|
| Deterministic matching (memo reference, exact, subset-sum, partial, two-pass ordering) | `matching/` (`algorithms.py`, `subset_sum.py`, `memo.py`, `candidates.py`, `application.py`) | Integer cents, `ROUND_HALF_UP`, `MoneyParseError` instead of silent zero (`core/primitives.py`) |
| Run orchestration | `services/reconciliation.py` → `ReconciliationService.run()` | Reads two workbooks and prepares frames. Applies settlements, then ledger reservations, then enrichment. Then matching, controls, workbook write, `ledger.record_run` |
| Cash control and AR roll-forward per currency | `services/controls.py` | A break → `*_FAILED.xlsx`, and nothing is written |
| Structured enrichment (Customer Master, Contract Schedule, Remittance Advice, Payment Settlement) | `enrichment/loaders.py`, `resolve.py`, `settlement.py` | Loaded **before** matching (G1–G3) |
| Evidence documents | `evidence/store.py` (content-addressed originals, `manifest.json`, facts cache), `parsers.py`, `extraction.py`, `privacy.py` | Filesystem store under the workspace |
| Mailbox sync (local `.eml`, Gmail read-only) | `evidence/mail/` | Email payment records are linked **after** the run (`app/ui/services.py::link_mail_after_run`) |
| AI exception analysis | `agent/exception_agent.py::analyse_exceptions`, `context.py`, `rules_backend.py`, `llm/backend.py` | **One-shot** per receipt: the candidate pool and evidence are precomputed into `ExceptionContext`, then one model call (or the rules backend) |
| Validation | `agent/validator.py`, `agent/resolution.py` | Candidate pool, gross cap (E5), open-balance cap, discount window, stated deductions, third party (E2) |
| Financial policy | `agent/policy.py::evaluate_policy` (FP-01..FP-10) | Reads deterministic data only |
| Decisions and maker-checker | `agent/workflow.py::record_decision`, `agent/authorization.py`, `agent/deductions.py` | Append-only events **in the workbook** (Approval Records) |
| Apply once | `agent/workflow.py::apply_decisions` | Stable Application ID. Ledger first (`record_reviews`, one transaction), then workbook |
| Business ledger | `ledger/store.py` (SQLite, `BEGIN IMMEDIATE`, unique fingerprint and posting key, invariants `A ≥ 0`, `remaining ≥ 0`) | Runs, receipts, invoices, allocations, posting batches and lines, rule versions, events |
| Posting | `ledger/store.py` (`create_batch`, `post_batch`, `retry_failed`, `sync_with_erp`), `services/lifecycle.py` | An intent record before each ERP call. Lines with a lost outcome are recovered by posting key |
| Mock ERP | `erp/mock_erp.py`, `erp/adapter.py` (`ERPAdapter` Protocol) | Separate SQLite file. Refuses a duplicate posting key |
| Versioned business rules | `rules/config.py`, `rules_config.json` | Every run records its rule version |
| Reporting | `reporting/` (report model, metrics, aging, exceptions), `io/report_state.py` (lazy report generation with a conflict signature) | Excel package |
| UI | `app/` (Streamlit, 11 pages), single backend adapter `app/ui/services.py` | No financial logic in the UI. A `busy` flag per session only |
| Tests | 26 files, ~372 tests, `data/baseline.json` + `scripts/check_regression.py`, CI on 3.12/3.13 that verifies `data/input/` is unchanged | `AR_UI_WORKSPACE=temp` isolates the UI tests |

### 1.2 Current data stores

```
Result workbook (.xlsx)  ── review sheet, Approval Records, Audit Trail, Proposed Deductions,
                             Reconciled Open AR, Processed Bank Receipts, report sheets
ledger.db (SQLite)       ── runs, receipts, invoices, allocations, posting, rule_versions, events
mock_erp.db (SQLite)     ── erp_invoices, erp_receipts, erp_postings, erp_journal
evidence/ (filesystem)   ── originals/<sha256>, manifest.json, facts/*.json, mail_state.json, email_payments.csv
rules_config.json        ── active rules + previous versions
current_run.json         ── UI session pointer
```

### 1.3 Gaps the target architecture must close

These come from reading the code. None of them is a known bug at current scale. They are the places
where enterprise use (several users, crashes, async work) would break an assumption.

| Gap | Evidence in code | Risk |
|---|---|---|
| G-1 **Dual write on run** | `ReconciliationService.run()` writes the workbook, then calls `ledger.record_run()` | A crash between the two leaves a workbook showing matches the ledger never reserved |
| G-2 **Dual write on apply** | `apply_decisions()` commits `ledger.record_reviews()`, then `_write_sheets()` | A crash leaves a reserved allocation with no Application event in Approval Records. The re-apply is safe (the fingerprint is idempotent), but the audit trail has a hole until then |
| G-3 **Approvals in a workbook** | `authorization.read_events()` reads Approval Records from the `.xlsx` | Not tamper-evident. One writer at a time. Cannot be queried across runs |
| G-4 **Single-user concurrency** | `st.session_state.busy` is per session. The workbook is the shared state | Two users can race on the same workbook (the report-state signature only protects report generation) |
| G-5 **Inputs are not snapshotted as data** | `batch_id()` hashes files. Email records are linked after the run | A run cannot show exactly which email or remittance rows it saw. "Import everything before reconciliation" is only partly true |
| G-6 **Self-declared identity** | Reviewer and role come from Settings | Maker-checker can be bypassed by retyping a name |
| G-7 **Synchronous LLM work in the UI request** | `analyze()` runs every receipt in the Streamlit callback | Long, fragile, no retry state, no budget accounting across a run |
| G-8 **One-shot agent context** | `build_context` precomputes everything | The agent cannot ask for the contract, the history or the remittance it needs. It also cannot be bounded per tool |

---

## 2. Target architecture

### 2.1 Principle

> **Accounting stays deterministic, PostgreSQL holds the committed state, Kafka carries the news,
> and the AI only proposes.**

The design is a **modular monolith with workers**. One Python package (`ar_reconciliation`)
ships as three process types:

| Process | Runs | Owns writes to |
|---|---|---|
| `ar-api` (FastAPI) | Imports, runs, decisions, apply, posting, read models, report requests | All financial tables, through the existing services |
| `ar-worker` (Kafka consumers) | LangGraph investigations, Excel report generation, mailbox sync | `investigations`, `proposals`, `report_artifacts`, `documents`. **Never** allocations |
| `ar-relay` (outbox relay) | Publishes committed outbox rows to Kafka | `outbox.published_at` only |
| `streamlit` (unchanged UI) | Pages call `app/ui/services.py`, which switches between local mode and API mode | — |

No new service owns business rules. There are no separate "matching", "ledger" or "approval"
microservices (ADR-001).

### 2.2 Component diagram

```mermaid
flowchart LR
    subgraph UI
      ST["Streamlit (app/)<br/>services.py: local | api mode"]
    end
    subgraph API["ar-api (FastAPI)"]
      R1["/imports /snapshots"]
      R2["/runs"]
      R3["/exceptions /investigations"]
      R4["/decisions /applications"]
      R5["/ledger /posting"]
      R6["/reports"]
      SVC["Existing services<br/>ReconciliationService, workflow,<br/>policy, validator, resolution,<br/>authorization, controls"]
    end
    subgraph PG["PostgreSQL"]
      SNAP[(input snapshots)]
      LED[(ledger: runs, receipts,<br/>invoices, allocations, posting)]
      REV[(proposals, decisions,<br/>applications, audit_events)]
      OB[(outbox / inbox)]
      CK[(langgraph checkpoints)]
    end
    subgraph K["Kafka"]
      T1["ar.run.v1"]
      T2["ar.investigation.v1"]
      T3["ar.report.v1"]
      T4["ar.ledger.v1 / ar.review.v1"]
      DLQ["*.dlq"]
    end
    subgraph W["ar-worker"]
      LG["LangGraph investigation<br/>(read-only tools)"]
      RP["Report generator<br/>(reporting/ + io/)"]
      MS["Mailbox sync"]
    end
    ERP["Mock ERP<br/>(ERPAdapter)"]
    ST -->|HTTP| API
    R1 & R2 & R3 & R4 & R5 & R6 --> SVC
    SVC -->|one transaction| SNAP & LED & REV & OB
    RELAY["ar-relay"] -->|poll committed rows| OB
    RELAY --> T1 & T2 & T3 & T4
    T2 --> LG
    T1 --> LG
    T3 --> RP
    LG -->|read-only role| SNAP & LED
    LG -->|proposals only| REV
    LG <--> CK
    RP -->|read committed state| LED & REV
    R5 -->|posting key| ERP
```

### 2.3 Responsibilities and boundaries

| Component | Responsible for | Must never |
|---|---|---|
| **Import service** (new thin layer over `enrichment/loaders.py`, `evidence/`, `io/workbook.require_columns`) | Parse, validate and normalize the six inputs into versioned snapshots. Report bad rows; never drop them silently | Match, or write allocations |
| **Reconciliation engine** (existing `ReconciliationService`, `matching/`) | Match one immutable input set. Produce allocation rows, review routing and controls | Read anything that is not in the input set and the ledger reservations |
| **Ledger repository** (existing `Ledger` API, new Postgres implementation) | Reservations, invariants, allocation lifecycle, posting | Accept an allocation that breaks `A ≥ 0` or `remaining ≥ 0` |
| **Review service** (existing `workflow.record_decision`, `apply_decisions`, `authorization`, `deductions`) | Decisions, maker-checker, apply-once, audit events | Be callable by the agent principal |
| **Policy and validators** (existing `policy.py`, `validator.py`, `resolution.py`) | Decide whether a proposal may run at all | Read AI narrative text |
| **LangGraph investigator** (new, wraps `context.py`, `rules_backend.py`, `llm/backend.py`) | Gather evidence through read-only tools. Draft a proposal. Run validators and policy. Persist the proposal | Approve, apply, confirm, post, or call any write endpoint |
| **Outbox relay** | Publish committed events at least once | Publish anything not committed |
| **Kafka consumers** | Async investigations, reports, notifications | Be the record of any balance |
| **Reporting** (existing `reporting/`, `excel_exporter.py`) | Build the Excel package and CSVs from **committed** state at a stated `as_of_event_id` | Compute balances differently from the ledger |
| **Streamlit** | Present data and capture user intent | Hold financial logic (already true today) |

### 2.4 End-to-end data flow

```mermaid
sequenceDiagram
    autonumber
    actor U as AR Analyst
    participant API as ar-api
    participant DB as PostgreSQL
    participant RL as ar-relay
    participant K as Kafka
    participant WK as ar-worker (LangGraph)
    actor A as Finance Approver

    U->>API: POST /imports (6 sources), Idempotency-Key
    API->>DB: snapshots + rows (sha256 dedupe), import issues
    U->>API: POST /input-sets {snapshot ids}
    U->>API: POST /runs {input_set_id}, Idempotency-Key
    API->>DB: BEGIN; advisory lock(entity); reservations; engine; controls
    API->>DB: runs, allocations, exception cases, outbox(RunCompleted); COMMIT
    RL->>DB: SELECT outbox FOR UPDATE SKIP LOCKED
    RL->>K: ar.run.v1 RunCompleted
    K->>WK: RunCompleted → InvestigationRequested per exception (rules backend)
    WK->>DB: read-only tools (snapshot, ledger, evidence)
    WK->>WK: validate + policy (deterministic)
    WK->>DB: BEGIN; proposal + investigation + inbox + outbox(InvestigationCompleted); COMMIT
    U->>API: POST /decisions SUBMIT (adjustment) / APPROVE (cash)
    A->>API: POST /decisions APPROVE (maker ≠ checker)
    U->>API: POST /applications {scope}, Idempotency-Key
    API->>DB: BEGIN; lock receipts+invoices; revalidate; policy; allocations; audit; outbox; COMMIT
    U->>API: POST /posting-batches → ERP (posting key)
    U->>API: POST /reports → 202; worker builds Excel from committed state
```

---

## 3. PostgreSQL data model and migration strategy

### 3.1 Conventions

* Money is `BIGINT` cents plus a `CHAR(3)` currency. There is no `NUMERIC` money column and no
  query sums across currencies (ADR-010). This mirrors `core/primitives.py`.
* Business identifiers keep today's readable forms (`RUN-…`, `ALC-…`, `PK-…`, `PB-…`,
  Application ID, Resolution ID), so reports and tests stay comparable.
* Append-only tables (`audit_events`, `review_decisions`, `snapshot_*_rows`, `tool_calls`) are
  protected by a `BEFORE UPDATE OR DELETE` trigger that raises. The application role has no
  `UPDATE`/`DELETE` grant on them.
* Schemas: `ar` (financial), `ar_input` (snapshots), `ar_agent` (investigations), `ar_msg` (outbox and inbox),
  `lg_checkpoint` (LangGraph), `mock_erp` (simulation; separate role, to keep the external-system boundary).
* Roles: `ar_app` (API), `ar_worker` (worker: read, plus writes to proposals and investigations), `ar_agent_ro`
  (LangGraph tools: `SELECT` on curated views only), `ar_relay` (outbox only), `ar_auditor` (read).

### 3.2 Input snapshots (`ar_input`)

```sql
CREATE TABLE ar_input.source_snapshots (
  snapshot_id      UUID PRIMARY KEY,
  source_type      TEXT NOT NULL CHECK (source_type IN
                   ('BANK_STATEMENT','ERP_OPEN_AR','CUSTOMER_MASTER','CONTRACT_TERMS',
                    'REMITTANCE','EMAIL_PAYMENT','PAYMENT_SETTLEMENT','HISTORICAL_ALLOCATION')),
  file_name        TEXT NOT NULL,
  content_sha256   CHAR(64) NOT NULL,
  normalizer_version TEXT NOT NULL,             -- code version of the loader/normalizer
  row_count        INT NOT NULL,
  rows_rejected    INT NOT NULL DEFAULT 0,
  status           TEXT NOT NULL CHECK (status IN ('VALID','VALID_WITH_ISSUES','INVALID')),
  imported_by      TEXT NOT NULL,
  imported_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  original_uri     TEXT NOT NULL,                -- content-addressed blob path (ADR-009)
  UNIQUE (source_type, content_sha256, normalizer_version)   -- same file imported twice = same snapshot
);

-- One table per source type, typed columns + the raw row for audit.
CREATE TABLE ar_input.bank_receipt_rows (
  snapshot_id UUID REFERENCES ar_input.source_snapshots, line_no INT,
  bank_txn_id TEXT NOT NULL, currency CHAR(3) NOT NULL, customer_key TEXT,
  value_date DATE, gross_cents BIGINT NOT NULL, fee_cents BIGINT NOT NULL, net_cents BIGINT NOT NULL,
  memo TEXT, remitter_name TEXT, dq_reason TEXT NOT NULL DEFAULT '',
  raw JSONB NOT NULL,
  PRIMARY KEY (snapshot_id, line_no),
  CHECK (net_cents + fee_cents = gross_cents)
);
-- ar_invoice_rows, customer_master_rows, contract_term_rows, remittance_rows,
-- email_payment_rows (FK to documents.doc_id), settlement_rows, historical_allocation_rows:
-- same pattern (typed columns used by the engine + raw JSONB + dq_reason).

CREATE TABLE ar_input.import_issues (
  snapshot_id UUID REFERENCES ar_input.source_snapshots, line_no INT, issue TEXT NOT NULL,
  recommendation TEXT NOT NULL
);

-- The immutable set of snapshots one run reconciles.  Replaces the file-hash Batch ID.
CREATE TABLE ar_input.input_sets (
  input_set_id   UUID PRIMARY KEY,
  batch_id       TEXT NOT NULL UNIQUE,          -- sha of sorted snapshot hashes (same meaning as today)
  created_by     TEXT NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE ar_input.input_set_members (
  input_set_id UUID REFERENCES ar_input.input_sets, snapshot_id UUID REFERENCES ar_input.source_snapshots,
  PRIMARY KEY (input_set_id, snapshot_id)
);
-- Constraint: exactly one BANK_STATEMENT and one ERP_OPEN_AR per input set (checked in the service,
-- and by a deferred constraint trigger).
```

Evidence documents (`documents`, `document_links`, `evidence_facts`) mirror today's
`DocumentStore` manifest and facts cache. Originals stay content-addressed blobs on a volume.

### 3.3 Ledger (`ar`) — a faithful port of `ledger/store.py`

Same tables, same columns, same statuses, same invariants. The changes are Postgres types, foreign
keys, and the links to inputs and evidence.

```sql
CREATE TABLE ar.runs (
  run_id TEXT PRIMARY KEY, run_type TEXT NOT NULL CHECK (run_type IN ('NEW','REPROCESS')),
  input_set_id UUID NOT NULL REFERENCES ar_input.input_sets,
  rule_version TEXT NOT NULL REFERENCES ar.rule_versions, engine_version TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('RUNNING','COMPLETED','FAILED')),
  idempotency_key TEXT UNIQUE, started_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ,
  controls JSONB, summary JSONB
);
CREATE TABLE ar.receipts (    -- unchanged semantics: registered once; a conflicting re-import is held
  receipt_id TEXT PRIMARY KEY, currency CHAR(3) NOT NULL, customer_id TEXT NOT NULL DEFAULT '',
  value_date DATE, gross_cents BIGINT NOT NULL, net_cents BIGINT NOT NULL, fee_cents BIGINT NOT NULL DEFAULT 0,
  fee_type TEXT NOT NULL DEFAULT '', first_run_id TEXT NOT NULL REFERENCES ar.runs,
  first_snapshot_id UUID NOT NULL REFERENCES ar_input.source_snapshots,
  CHECK (net_cents + fee_cents = gross_cents)
);
CREATE TABLE ar.invoices (
  invoice_id TEXT PRIMARY KEY, invoice_number TEXT NOT NULL, customer_id TEXT NOT NULL DEFAULT '',
  currency CHAR(3) NOT NULL, open_cents BIGINT NOT NULL CHECK (open_cents >= 0),
  posted_at_record_cents BIGINT NOT NULL DEFAULT 0, recorded_run_id TEXT NOT NULL REFERENCES ar.runs,
  recorded_snapshot_id UUID NOT NULL REFERENCES ar_input.source_snapshots, recorded_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE ar.allocations (
  allocation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES ar.runs,
  receipt_id TEXT NOT NULL REFERENCES ar.receipts, invoice_id TEXT REFERENCES ar.invoices,
  kind TEXT NOT NULL CHECK (kind IN ('CASH','FEE','DISCOUNT','DEDUCTION','ROUNDING','FX')),
  currency CHAR(3) NOT NULL, amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
  ar_effect BOOLEAN NOT NULL DEFAULT TRUE,
  status TEXT NOT NULL CHECK (status IN ('PROPOSED','CONFIRMED','READY_TO_POST','POSTING','POSTED',
                                         'POSTING_FAILED','CANCELLED')),
  source TEXT NOT NULL, method TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL UNIQUE, posting_key TEXT NOT NULL UNIQUE,
  application_id TEXT,                         -- set when created by an approved application
  proposal_id UUID REFERENCES ar.proposals,    -- AI/rules proposal it came from, if any
  original_proposal TEXT NOT NULL DEFAULT '', reviewer_principal TEXT, reviewed_at TIMESTAMPTZ,
  reason TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
  version INT NOT NULL DEFAULT 1,
  CHECK (kind = 'FEE' OR invoice_id IS NOT NULL),
  CHECK (kind NOT IN ('DISCOUNT','DEDUCTION') OR status IN ('PROPOSED','CANCELLED') OR application_id IS NOT NULL)
       -- an authorized adjustment can only be reserved through an approved application (E1/G1)
);
CREATE INDEX ON ar.allocations (receipt_id, status);
CREATE INDEX ON ar.allocations (invoice_id, status);

-- Evidence lineage: every financial decision links to its source rows and documents.
CREATE TABLE ar.allocation_evidence (
  allocation_id TEXT REFERENCES ar.allocations,
  evidence_kind TEXT NOT NULL CHECK (evidence_kind IN ('SNAPSHOT_ROW','DOCUMENT_FACT','MATCH_RULE','POLICY')),
  snapshot_id UUID, line_no INT, doc_id TEXT, fact_id TEXT, detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE ar.posting_batches (...same as SQLite..., idempotency_key TEXT NOT NULL UNIQUE);
CREATE TABLE ar.posting_lines   (...same...);
CREATE UNIQUE INDEX one_live_posting_line ON ar.posting_lines (allocation_id)
  WHERE status IN ('IN_PROGRESS','POSTED');
CREATE TABLE ar.rule_versions (version TEXT PRIMARY KEY, sha256 CHAR(64) NOT NULL, config JSONB NOT NULL,
                               author TEXT, recorded_at TIMESTAMPTZ NOT NULL);
```

**Invariant constraint trigger (defence in depth).** A `DEFERRABLE INITIALLY DEFERRED` constraint
trigger on `ar.allocations` recomputes, at commit, `A = E − C − P ≥ 0` for each touched receipt and
`remaining ≥ 0` for each touched invoice. These are the same formulas as `_receipt_balance` and
`_invoice_remaining`. Python stays the primary check, because it gives the readable reason and keeps
a blocked set as PROPOSED. The trigger guarantees no code path, present or future, can commit an
over-allocation.

**Posted immutability.** A trigger refuses any `UPDATE` of an allocation whose old status is `POSTED`,
except a no-op.

### 3.4 Review, proposals and audit (`ar`, `ar_agent`)

```sql
CREATE TABLE ar.exception_cases (            -- one per receipt per run that needs review
  case_id UUID PRIMARY KEY, run_id TEXT REFERENCES ar.runs, receipt_id TEXT REFERENCES ar.receipts,
  reason TEXT NOT NULL, memo_scenario TEXT, status TEXT NOT NULL,   -- OPEN, PROPOSED, DECIDED, APPLIED, DEFERRED, SUPERSEDED
  UNIQUE (run_id, receipt_id)
);
CREATE TABLE ar.proposals (                  -- what the AI or rules backend proposed, after validation
  proposal_id UUID PRIMARY KEY, case_id UUID REFERENCES ar.exception_cases,
  investigation_id UUID, origin TEXT NOT NULL CHECK (origin IN ('RULES','LLM','ENGINE','STRUCTURED')),
  resolution_id TEXT NOT NULL,                -- agent/resolution.py::resolution_id
  proposal_fingerprint TEXT NOT NULL,         -- core/approvals.py::proposal_fingerprint (batch-bound)
  exception_type TEXT, recommended_action TEXT, confidence TEXT,
  allocations JSONB NOT NULL, adjustments JSONB NOT NULL, citations JSONB NOT NULL,
  validation JSONB NOT NULL,                  -- repairs/downgrades (today's AI Exception Log rows)
  policy_decision JSONB NOT NULL,             -- PolicyDecision incl. FP-01..FP-10 results
  execution_allowed BOOLEAN NOT NULL,
  explanation TEXT, ai_generated BOOLEAN NOT NULL,
  created_at TIMESTAMPTZ NOT NULL, superseded_by UUID,
  UNIQUE (case_id, proposal_fingerprint)      -- the same proposal is stored once
);
CREATE TABLE ar.review_decisions (           -- APPEND-ONLY; replaces the Approval Records sheet
  decision_id UUID PRIMARY KEY, proposal_id UUID REFERENCES ar.proposals, deduction_id TEXT,
  decision TEXT NOT NULL CHECK (decision IN ('APPROVE','REJECT','MORE_EVIDENCE','SUBMIT','DEFER')),
  principal_id TEXT NOT NULL, role TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
  proposal_fingerprint TEXT NOT NULL, cash_cents BIGINT NOT NULL, noncash_cents BIGINT NOT NULL,
  currency CHAR(3) NOT NULL, batch_id TEXT NOT NULL, decided_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE ar.applications (               -- apply once
  application_id TEXT PRIMARY KEY,           -- authorization.application_id(batch, key, proposal)
  proposal_id UUID REFERENCES ar.proposals, approve_decision_id UUID REFERENCES ar.review_decisions,
  authorize_decision_id UUID REFERENCES ar.review_decisions,   -- Finance Approver for non-cash
  applied_by TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL, outcome TEXT NOT NULL,
  carried_forward_from TEXT REFERENCES ar.applications
);
CREATE TABLE ar.audit_events (               -- APPEND-ONLY; replaces the Audit Trail sheet + ledger events
  event_id BIGSERIAL PRIMARY KEY, occurred_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  principal_id TEXT NOT NULL, event_type TEXT NOT NULL, aggregate_type TEXT NOT NULL, aggregate_id TEXT NOT NULL,
  receipt_id TEXT, invoice_id TEXT, currency CHAR(3), open_before_cents BIGINT, cash_cents BIGINT,
  adjustment_cents BIGINT, adjustment_type TEXT, open_after_cents BIGINT,
  application_id TEXT, run_id TEXT, detail JSONB NOT NULL,
  prev_hash CHAR(64), row_hash CHAR(64) NOT NULL   -- hash chain: tamper-evident (optional in Phase 5, on in Phase 11)
);

-- ar_agent: investigation records (audit-grade, kept); checkpoints are separate (ADR-011).
CREATE TABLE ar_agent.investigations (
  investigation_id UUID PRIMARY KEY, case_id UUID REFERENCES ar.exception_cases,
  trigger_event_id UUID NOT NULL UNIQUE,     -- idempotent consumer key
  backend TEXT NOT NULL, model TEXT, prompt_version TEXT NOT NULL, graph_version TEXT NOT NULL,
  status TEXT NOT NULL,                      -- RUNNING, WAITING_FOR_HUMAN, COMPLETED, FAILED, BUDGET_EXHAUSTED
  budget JSONB NOT NULL, usage JSONB NOT NULL, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, error TEXT
);
CREATE TABLE ar_agent.tool_calls (           -- APPEND-ONLY
  investigation_id UUID, seq INT, tool TEXT, args JSONB, result_sha256 CHAR(64), result_rows INT,
  masked BOOLEAN NOT NULL, latency_ms INT, error TEXT, PRIMARY KEY (investigation_id, seq)
);
```

### 3.5 Messaging, idempotency and concurrency tables (`ar_msg`)

```sql
CREATE TABLE ar_msg.outbox (
  id BIGSERIAL PRIMARY KEY, event_id UUID NOT NULL UNIQUE, topic TEXT NOT NULL, message_key TEXT NOT NULL,
  event_type TEXT NOT NULL, schema_version INT NOT NULL, payload JSONB NOT NULL, headers JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), published_at TIMESTAMPTZ, attempts INT NOT NULL DEFAULT 0,
  last_error TEXT
);
CREATE INDEX outbox_unpublished ON ar_msg.outbox (id) WHERE published_at IS NULL;

CREATE TABLE ar_msg.inbox (                  -- idempotent consumers
  consumer TEXT NOT NULL, event_id UUID NOT NULL, processed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (consumer, event_id)
);
CREATE TABLE ar_msg.idempotency_keys (       -- HTTP Idempotency-Key
  principal_id TEXT NOT NULL, key TEXT NOT NULL, method TEXT NOT NULL, path TEXT NOT NULL,
  request_sha256 CHAR(64) NOT NULL, status TEXT NOT NULL CHECK (status IN ('IN_PROGRESS','DONE')),
  response_code INT, response_body JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (principal_id, key)
);
```

### 3.6 Concurrency controls

| Operation | Control |
|---|---|
| Reconciliation run | `pg_advisory_xact_lock(hashtext('ar.run:' \|\| legal_entity))`. One run per ledger at a time, which matches today's single-writer assumption. Readers are never blocked |
| Apply, confirm, withdraw, record review | `SELECT … FOR UPDATE` on the touched `ar.receipts` and `ar.invoices` rows, **in sorted key order** (no deadlocks). Then the Python invariant check, then the deferred trigger at commit |
| Decision on a proposal | Optimistic: the request carries `proposal_fingerprint` (and an `If-Match` ETag of the case version). A stale proposal gets 409. This is the same rule as today: "a changed proposal voids the approval" |
| Posting | Same as today: a partial unique index for one live line per allocation, unique posting keys, an intent record before the ERP call, and `sync_with_erp` for lost outcomes |
| Outbox relay | `SELECT … FOR UPDATE SKIP LOCKED LIMIT n`. Several relays are safe |
| Isolation level | `READ COMMITTED` plus explicit locks (ADR-007). The invariant trigger closes the write-skew gap that plain READ COMMITTED would leave |

### 3.7 Migration strategy (SQLite and workbook → PostgreSQL)

1. **Port, then implement.** Extract a `LedgerStore` Protocol from the current `Ledger` public
   methods (`start_run`, `register_sources`, `reservations`, `record_run`, `record_review(s)`,
   `confirm_proposals`, `cancel_unposted`, `refresh_ready`, `create_batch`, `post_batch`,
   `retry_failed`, `sync_with_erp`, the read models). The SQLite `Ledger` is the reference
   implementation. `PostgresLedger` implements the same Protocol.
2. **One contract test suite** runs against both implementations (a parametrized fixture). SQLite
   stays the default (`AR_STORE=sqlite`) until the cutover. Local CLI runs, CI and the Streamlit
   local mode keep working unchanged.
3. **Schema migrations** use Alembic, with hand-written SQL (no autogenerate for financial tables).
   Every migration is reversible in dev and forward-only in shared environments.
4. **Data migration tool** (`scripts/migrate_sqlite_to_pg.py`) opens `ledger.db`, `mock_erp.db` and the
   result workbook's Approval Records and Audit Trail **read-only** (`mode=ro` URI). It writes into
   an **empty** target database and refuses a non-empty one. Imported rows carry
   `detail.imported_from` provenance. It verifies the migration by recomputing, per currency, the
   receipt balances (G, N, F, E, C, P, A), the invoice remaining balances, the posted totals and the
   count of applications, and comparing them with the source. Any difference aborts and rolls back.
   It never writes to the source files (Test Data Isolation rule).
5. **Shadow compare (Phase 5b).** In `AR_STORE=sqlite+pg-shadow` mode every write goes to SQLite
   (authoritative) and, after commit, is replayed to Postgres. A comparator reports differences. The
   cutover needs N consecutive clean runs on the synthetic datasets, plus a clean regression baseline.
6. **Cutover** is a configuration switch, `AR_STORE=postgres`. Rollback means switching back. SQLite is
   not deleted.

---

## 4. FastAPI endpoint design

Package: `src/ar_reconciliation/api/` (routers, schemas, dependencies). Handlers are thin. Each one
validates the request, resolves the principal, opens a unit of work, calls an **existing service
function**, and maps the result. A handler that computes money is a review defect (ADR-003).

### 4.1 Cross-cutting rules

* **Auth.** Bearer JWT. A dependency yields a `Principal(id, roles, display_name)`. Roles:
  `AR_ANALYST`, `FINANCE_APPROVER`, `POSTING_OPERATOR`, `RULES_ADMIN`, `AUDITOR`, and the service
  principal `AGENT` (ADR-008).
* **Idempotency.** `Idempotency-Key` is **required** on every POST that changes financial state.
  The same key with the same body replays the stored response. The same key with a different body gets 422.
* **Concurrency.** Mutations on a case or proposal need `If-Match` (an ETag) or the
  `proposal_fingerprint`. A stale request gets 409.
* **Errors.** RFC 9457 problem+json. `LedgerError` and `AuthorizationError` map to 409 and 403. A
  control break maps to 422 with the control rows. No tracebacks and no secrets, as in the UI today
  (`FRIENDLY_ERROR`).
* **Money in JSON.** `{"amount_cents": 712500, "currency": "USD"}`. Never floats.
* **Versioning.** `/api/v1`.

### 4.2 Endpoints

| Method and path | Purpose | Roles | Reuses | Sync or async |
|---|---|---|---|---|
| `POST /imports` (multipart, `source_type`) | Upload, validate, normalize, snapshot | ANALYST | `enrichment.load_inputs`, `require_columns`, `io/integrity`, `evidence.store` | Sync |
| `GET /snapshots/{id}`, `GET /snapshots/{id}/issues`, `GET /snapshots/{id}/rows` | Preview and data quality | any | — | Sync |
| `POST /mailbox-syncs` | Read-only mail sync into a new EMAIL_PAYMENT snapshot | ANALYST | `evidence/mail/sync.py` | **Async** (202) |
| `POST /input-sets` | Freeze the chosen snapshots (one bank and one AR required) | ANALYST | `core/approvals.batch_id` | Sync |
| `POST /runs` `{input_set_id, run_type}` | Run the deterministic reconciliation | ANALYST | `ReconciliationService` (snapshot adapter) | Sync (seconds at current volume). 202 above a configurable row threshold (ADR-005) |
| `POST /runs/reprocess` | Reprocess Exceptions against the ERP's current open AR | ANALYST | `services/lifecycle.reprocess` | Sync |
| `GET /runs`, `GET /runs/{id}`, `GET /runs/{id}/controls` | Run status, controls per currency | any | `services/controls` | Sync |
| `GET /receipts?run_id&status`, `GET /receipts/{id}` | Bank perspective (G, N, F, E, C, P, A, statuses) | any | `Ledger.receipt_rows`, `reporting/statuses` | Sync |
| `GET /invoices?run_id&scope=overall\|current`, `GET /invoices/{id}/trace` | AR perspective (opening, cash, adjustments, projected, stages) | any | `reporting/invoices.py`, `invoice_trace` | Sync |
| `GET /exceptions?run_id&priority&type` | Workbench queue | any | `reporting/exceptions.py`, `attention.py` | Sync |
| `GET /exceptions/{case_id}` | Case detail: candidates, evidence, proposal, policy | any | `agent/context.build_context`, `policy.evaluate_policy` | Sync |
| `POST /exceptions/{case_id}/investigations` `{backend, budget}` | Request an investigation | ANALYST | outbox → `ar.investigation.v1` | **Async** (202 + `investigation_id`) |
| `GET /investigations/{id}`, `GET /investigations/{id}/tool-calls` | Progress and the evidence trail | any | — | Sync |
| `POST /investigations/{id}/resume` `{answer \| linked_doc_ids}` | Answer a human interrupt (more evidence) | ANALYST | LangGraph `Command(resume=…)` | Async |
| `POST /proposals/{id}/decisions` `{decision, reason, proposal_fingerprint}` | APPROVE, REJECT, MORE_EVIDENCE, SUBMIT, DEFER | ANALYST, APPROVER (**never** AGENT) | `workflow.record_decision`, `authorization.check_approval` | Sync |
| `POST /deductions/{id}/decisions` | Maker-checker for G1 deductions | ANALYST, APPROVER | `deductions.record_deduction_decision` | Sync |
| `GET /applications/preview?scope=` | Scope preview: items, receipts, cash and non-cash per currency | any | `workflow.approved_preview` | Sync |
| `POST /applications` `{scope: [receipt_ids], preview_sha256}` | Apply approved decisions exactly once | ANALYST, APPROVER | `workflow.apply_decisions` | **Sync**, one transaction |
| `POST /receipts/{id}/confirm-proposals` | Confirm engine cash, fee and rounding (never a discount or deduction) | ANALYST | `Ledger.confirm_proposals` | Sync |
| `POST /receipts/{id}/withdraw` `{reason}` | Withdraw unposted allocations | ANALYST | `Ledger.cancel_unposted` | Sync |
| `GET /ledger/allocations?status&receipt&invoice` | Ledger read model | any | `Ledger.allocations` | Sync |
| `GET /posting/queue`, `POST /posting-batches` `{allocation_ids}`, `POST /posting-batches/{id}/retry`, `POST /posting/sync` | Posting to the Mock ERP | POSTING_OPERATOR | `services/lifecycle.post/retry/sync` | Sync (the ERP adapter is synchronous today) |
| `POST /reports` `{run_id, kind}` → `GET /reports/{id}` | Excel package and CSV extracts from committed state | any | `reporting/`, `excel_exporter`, `io/report_state` | **Async** (202) |
| `GET /audit/events?aggregate&from&to` | Audit history | AUDITOR, APPROVER | — | Sync |
| `GET/PUT /rules` | Versioned business policies | RULES_ADMIN | `rules/config.save_rules` | Sync |
| `GET /health/live`, `/health/ready` | Probes (DB, Kafka producer, migrations at head) | — | — | Sync |

### 4.3 Snapshot adapter (how the engine runs without being rewritten)

`ReconciliationService.load_sources()` is the only place the engine reads workbooks. A subclass,
`SnapshotReconciliationService`, overrides `load_sources()` to build the same two DataFrames, with the
same column names, from `ar_input.*_rows`. It hands structured snapshots to the existing
`EnrichmentInputs`. Matching, controls and allocation rows are untouched.

A parity test proves it: the same synthetic files through `load_sources()` and through the snapshot
adapter give identical `allocation_rows`, controls and the `baseline.json` metrics.

The result workbook is still produced by the existing writer, into a run-scoped artifact path, so
the regression scripts keep working. In API mode it is a report artifact, not a store.

---

## 5. LangGraph exception investigation

### 5.1 Design goals

* It is **bounded**: a fixed graph, hard budgets, and a deterministic fallback.
* It **reads widely and writes narrowly**: dynamic read-only tools; one write node that stores a proposal.
* It cannot approve: approval is not a node, not a tool, and not a DB grant (ADR-006, ADR-008).
* It is **reproducible**: the prompt version, model, tool call arguments and result hashes are recorded.
* It is backend-neutral: `rules` (offline) and `llm` (OpenAI-compatible, as `llm/backend.py` today) run
  through the same validation and policy nodes. That is the same guarantee the README states now.

### 5.2 State schema

```python
class Budget(TypedDict):
    max_steps: int            # default 12 graph steps
    max_tool_calls: int       # default 8
    max_llm_calls: int        # default 4
    max_tokens: int           # default 24_000 (prompt + completion)
    max_wall_seconds: int     # default 90
    max_repairs: int          # default 2

class InvestigationState(TypedDict):
    # identity (immutable after load_case)
    investigation_id: str; case_id: str; receipt_id: str; run_id: str
    input_set_id: str; batch_id: str; rule_version: str; graph_version: str; prompt_version: str
    backend: Literal["rules", "llm"]
    # deterministic context (from agent/context.build_context, serialized)
    context: ExceptionContextDTO        # receipt, effective amounts, candidate pool, memo scenario
    scope: ToolScope                    # customers (incl. documented parent/third party), currency, invoice allow-list
    # working memory
    messages: Annotated[list[AnyMessage], add_messages]
    evidence: list[EvidenceRef]         # doc_id/fact_id/snapshot row + masked quote + location
    tool_log: list[ToolCallRecord]
    draft: RecommendationDTO | None     # same schema as agent/prompt.py response schema
    resolution: ResolutionDTO | None    # allocations, adjustments, citations
    validation: ValidationResultDTO | None
    policy: PolicyDecisionDTO | None
    repairs: int
    # control
    budget: Budget; usage: dict[str, int]
    status: Literal["RUNNING","WAITING_FOR_HUMAN","COMPLETED","FAILED","BUDGET_EXHAUSTED"]
    human_request: HumanRequest | None  # question + what evidence would resolve it
    errors: list[str]
```

### 5.3 Graph

```mermaid
stateDiagram-v2
    [*] --> load_case
    load_case --> triage
    triage --> finalize_hold: hold-only scenario (FP-03) / no positive net
    triage --> rules_analyse: backend = rules
    triage --> reason: backend = llm
    reason --> tools: tool calls requested
    tools --> budget_guard
    budget_guard --> reason: within budget
    budget_guard --> rules_analyse: exhausted (fallback, labeled)
    reason --> draft_proposal: enough evidence
    reason --> ask_human: evidence missing and resolvable by a person
    ask_human --> reason: resumed (linked docs / answer)
    draft_proposal --> validate
    rules_analyse --> validate
    validate --> policy_check
    policy_check --> repair: repairable failure and repairs left
    repair --> reason
    policy_check --> persist_proposal
    finalize_hold --> persist_proposal
    persist_proposal --> [*]
```

| Node | Kind | Reuses | Notes |
|---|---|---|---|
| `load_case` | deterministic | `agent/context.build_context` over snapshot data and the ledger | Freezes `context` and `scope` |
| `triage` | deterministic | `rules_backend` scenario classification, the policy pre-check | Hold-only, refund and chargeback cases skip the LLM entirely. This saves cost and matches FP-03 |
| `reason` | LLM | `llm/backend.LLMBackend` (json_schema negotiation), `agent/prompt.py` | System prompt adds the tool contract. Untrusted text is delimited (`core/text_safety.py`) |
| `tools` | LangGraph `ToolNode` | §5.4 | Each call is logged, masked and counted |
| `budget_guard` | deterministic | — | Steps, tool calls, tokens, wall clock |
| `ask_human` | `interrupt()` | — | Only for *evidence* ("link the remittance for BTRX-…"). Never for approval |
| `draft_proposal` | LLM, structured output | `agent/prompt.py` schema | — |
| `rules_analyse` | deterministic | `rules_backend.rules_backend_analyse` | Also the fallback on model error, as today's "Model Error" log row |
| `validate` | deterministic | `validator.validate_recommendation`, `resolution.validate_resolution`, `reconcile_recommendation` | Repairs and downgrades are recorded (today's AI Exception Log) |
| `policy_check` | deterministic | `policy.evaluate_policy` | FP-01..FP-10. `execution_allowed` is computed here and only here |
| `repair` | deterministic | — | Feeds the validator's reasons back to `reason` once or twice. Never relaxes a rule |
| `persist_proposal` | the **only write** | — | One transaction: `ar.proposals` + case status + `ar_agent.investigations` + `inbox` + `outbox(InvestigationCompleted)` |

### 5.4 Tool interfaces (read-only)

All tools run as DB role `ar_agent_ro` against curated views. They are scoped to the state's
`ToolScope` (customer, documented parent or third party, currency, the run's `input_set_id`).
Results are capped in row count and pass through `evidence/privacy.mask_sensitive`, with quotes of
300 characters or fewer (E3). An out-of-scope request returns `{"error": "OUT_OF_SCOPE"}`, never data.

| Tool | Signature | Source |
|---|---|---|
| `get_receipt` | `(receipt_id) → Receipt` | snapshot row + ledger balance (G, N, F, E, C, P, A) |
| `list_candidate_invoices` | `(customer_id?, include_parent: bool, min_open_cents?, max_open_cents?, due_from?, due_to?) → [Invoice]` | snapshot AR + ledger remaining |
| `get_invoice` | `(invoice_number) → Invoice` | allow-listed invoices only |
| `get_customer_profile` | `(customer_id) → {aliases, parent, currency, terms, email_domains}` | Customer Master snapshot |
| `get_contract_terms` | `(invoice_number \| contract_id) → {installments, allowed_deduction_codes, max_deduction_pct, discount_terms}` | Contract snapshot |
| `search_remittances` | `(receipt_id? , payment_reference?, amount_cents?, date_window_days≤3) → [RemittanceLine]` | Remittance snapshot (same linking order as G2 today) |
| `get_email_payment_records` | `(receipt_id) → [EmailPaymentRecord]` | EMAIL_PAYMENT snapshot |
| `list_documents` / `get_document_facts` / `get_document_excerpt` | `(receipt_id)`, `(doc_id)`, `(doc_id, location)` | evidence store. Excerpts are cited by page or line |
| `get_allocation_history` | `(customer_id \| invoice_number, limit≤50) → [HistoricalAllocation]` | ledger + HISTORICAL_ALLOCATION snapshot (B3) |
| `simulate_resolution` | `(allocations, adjustments) → {validation, policy}` | **Dry run** of `validate_resolution` + `evaluate_policy`. Writes nothing |

There are no tools for decisions, applications, the ledger, posting or rules. The `AGENT` principal
also gets 403 on those API routes, and the `ar_agent_ro` role has no `INSERT`/`UPDATE` grant on
`ar.*`. The guarantee holds at three independent layers.

### 5.5 Checkpoints, retries and budgets

* **Checkpointer.** `langgraph-checkpoint-postgres` (`PostgresSaver`) in schema `lg_checkpoint`.
  `thread_id = investigation_id`. A checkpoint is written after every super-step.
* **Crash recovery.** Kafka redelivers `InvestigationRequested`. The consumer finds the existing
  investigation by `trigger_event_id`, and resumes from the last checkpoint instead of restarting. A
  completed investigation is acknowledged without work (the inbox).
* **Retries.** A `RetryPolicy` on `reason` and `draft_proposal` handles transient model errors: 3
  attempts, exponential backoff with jitter. A tool error is returned to the model as a tool message
  and counts against the budget. A failure that cannot be retried falls back to `rules_analyse`, labeled.
* **Human interrupts.** `ask_human` sets the status to `WAITING_FOR_HUMAN`, and the API exposes the
  question. `POST /investigations/{id}/resume` resumes the thread. Waiting investigations expire after
  a configurable time and fall back to rules.
* **Retention.** Checkpoints are operational state and are purged 30 days after completion. The audit
  record is `investigations`, `tool_calls` and `proposals`, which are kept (ADR-011).
* **Invalidation.** A proposal is bound to `batch_id` and the fingerprint, as today. A new run
  supersedes open cases and their proposals, and an in-flight investigation for a superseded case
  ends with `SUPERSEDED`.

---

## 6. Kafka design

### 6.1 Why Kafka, honestly

At today's volume (about 200 receipts, one user), a Postgres job table would be enough. Kafka is
justified by the target, not by the current load:

1. **Decouple slow, unreliable AI work** from user-facing requests, with redelivery, backpressure,
   and parallel consumers per partition (fixes G-7).
2. **Fan-out.** One `RunCompleted` feeds investigations, report generation, notifications and, later,
   BI and the treasury cash-position feed, without the API knowing the consumers.
3. **Replay.** Rebuild a read model or re-run reports from the event history.
4. **Integration readiness.** The enterprise ERP, bank-file and data-platform integrations this
   targets normally speak Kafka.

**Kafka is never the system of record.** Every event is a notification about committed Postgres
state. Consumers re-read the database before acting on money. Losing the Kafka cluster loses no
financial data; the outbox can republish everything.

### 6.2 What stays synchronous

| Synchronous (request/response, one DB transaction) | Asynchronous (outbox → Kafka → worker) |
|---|---|
| Import and snapshot (validation feedback is immediate) | AI investigations (LLM latency, retries, budgets) |
| Reconciliation run at current volume | Excel report package generation |
| Decisions, maker-checker | Mailbox sync |
| Apply approved decisions | Post-run fan-out (start investigations, notify) |
| Confirm, withdraw | Downstream integration feeds |
| Posting batch creation and the ERP call (the adapter is synchronous; the intent record plus sync already handle lost outcomes) | Future: large-volume runs and ERP posting dispatch |
| All reads | |

**Rule.** Anything that *moves money* or *changes an approval* is synchronous and transactional.
Kafka only *starts work that produces proposals or artifacts*.

### 6.3 Topics

| Topic | Key (ordering) | Events | Partitions (dev / target) | Retention |
|---|---|---|---|---|
| `ar.run.v1` | `run_id` | `RunStarted`, `RunCompleted`, `RunFailed` | 1 / 6 | 30 days |
| `ar.investigation.v1` | `receipt_id` | `InvestigationRequested`, `InvestigationCompleted`, `InvestigationFailed`, `InvestigationWaitingForHuman` | 3 / 12 | 30 days |
| `ar.review.v1` | `receipt_id` | `DecisionRecorded`, `AdjustmentSubmitted`, `AdjustmentAuthorized` | 1 / 6 | 90 days |
| `ar.ledger.v1` | `receipt_id` | `AllocationsConfirmed`, `ApplicationApplied`, `AllocationsWithdrawn`, `PostingLineResult` | 1 / 6 | 90 days |
| `ar.report.v1` | `run_id` | `ReportRequested`, `ReportGenerated`, `ReportFailed` | 1 / 3 | 7 days |
| `ar.evidence.v1` | `doc_id` | `MailboxSyncRequested`, `DocumentIngested` | 1 / 3 | 7 days |
| `<topic>.retry` / `<topic>.dlq` | same | the original message plus error headers | 1 | 14 days / 90 days |

### 6.4 Event envelope (JSON, schema-versioned)

```json
{
  "event_id": "8a3c…",                 "event_type": "RunCompleted",   "schema_version": 1,
  "occurred_at": "2026-11-30T14:03:11Z", "producer": "ar-api/1.4.0",
  "aggregate_type": "run",               "aggregate_id": "RUN-20261130140301-A1B2C3",
  "correlation_id": "…",                 "causation_id": "…",            "legal_entity": "NA01",
  "payload": {
    "run_id": "RUN-…", "input_set_id": "…", "batch_id": "…", "rule_version": "…",
    "controls_balanced": true,
    "per_currency": [{"currency": "USD", "applied_cents": 58073880, "held_cents": 1234500}],
    "exception_case_ids": ["…"]
  }
}
```

Payloads carry identifiers, statuses and per-currency cent totals only. They never carry document
text, memos, customer names or e-mail content. Consumers read details from Postgres with their own
grants, which keeps PII out of the Kafka logs. JSON Schemas live in `src/ar_reconciliation/events/schemas/`
and are checked in CI (backward-compatible changes only within `v1`).

### 6.5 Transactional outbox

* A service writes business rows and `ar_msg.outbox` rows **in the same transaction**. There is no
  dual write to Kafka.
* `ar-relay` loops: `SELECT … FROM ar_msg.outbox WHERE published_at IS NULL ORDER BY id FOR UPDATE
  SKIP LOCKED LIMIT 100`. It produces with an idempotent producer (`enable.idempotence=true`,
  `acks=all`), waits for delivery reports, then sets `published_at`. On failure it increments
  `attempts` and backs off. Delivery is **at least once**. Consumers deduplicate by `event_id`.
* Per-key ordering holds because a relay publishes in `id` order and the key routes to one partition.
* The relay can also run **in-process** with a local dispatcher (`AR_EVENTS=inline`), so unit tests
  and the Streamlit local mode need no Kafka (ADR-004).

### 6.6 Consumers

| Consumer | Group | Subscribes | Does | Idempotency |
|---|---|---|---|---|
| `investigation-starter` | `ar-inv-start` | `ar.run.v1` `RunCompleted` | Writes one `InvestigationRequested` outbox row per case (rules backend by default, B5) | inbox `(consumer, event_id)` + unique `(case_id, backend, run_id)` |
| `investigator` | `ar-investigator` | `ar.investigation.v1` `InvestigationRequested` | Runs the LangGraph graph and persists the proposal | inbox + `investigations.trigger_event_id UNIQUE` + checkpoint resume |
| `report-builder` | `ar-reports` | `ar.report.v1` `ReportRequested` | Builds Excel and CSV from committed state at `as_of_event_id` and stores the artifact | inbox + unique `(run_id, kind, as_of_event_id)` |
| `mail-sync` | `ar-mail` | `ar.evidence.v1` `MailboxSyncRequested` | Read-only sync into a new snapshot | inbox + snapshot sha dedupe (as today) |

**Retry and dead letters.** A consumer handles a message inside one DB transaction that includes its
inbox row. A transient error is retried in process three times with backoff. After that it is
published to `<topic>.retry` with `x-attempt` and `x-not-before` headers, and a retry consumer re-delivers it after the delay.
After the maximum number of attempts it goes to `<topic>.dlq` with `x-error-class`, `x-error`,
`x-original-offset`. A poison message (schema invalid) goes straight to the DLQ. An admin endpoint
`POST /admin/dlq/{topic}/replay` re-publishes after a fix. Replays are safe because of the inbox.

---

## 7. Financial consistency and authorization

### 7.1 Invariants and where each is enforced

| Invariant | Python (primary, readable reason) | PostgreSQL (backstop) |
|---|---|---|
| `N + F = G` per receipt | `ledger.register_sources`, `prepare_frames` | `CHECK` on `receipts` and `bank_receipt_rows` |
| `A = E − C − P ≥ 0` (FEE never reduces A, so there is no double counting) | `_receipt_balance`, `_violations` | deferred constraint trigger |
| Invoice `remaining ≥ 0` | `_invoice_remaining` | deferred constraint trigger |
| AI cash ≤ gross receipt (E5) | `validator.max_appliable_cents`, FP-05 | covered by `A ≥ 0` |
| Non-cash only DISCOUNT or DEDUCTION, document-backed, maker-checker (E1, G1) | `authorization.check_approval`, `confirm_proposals` excludes them | `CHECK` requiring an `application_id` to reserve them. FK to an authorize decision |
| Apply once | Application ID, `effective_applications` | `applications.application_id` PK, `allocations.fingerprint` UNIQUE |
| Post once | posting key, the one-live-line index | the same UNIQUE indexes, ported |
| Posted is immutable | not updated anywhere | `BEFORE UPDATE` trigger |
| Per-currency controls, no cross-currency sums | `services/controls.py`, reporting | every report view groups by currency, with no FX table (FX stays out of scope) |
| A receipt re-import with different amounts is a conflict | `register_sources` | the same logic. The conflict is an `import_issue` and an audit event |
| A stale AR snapshot never re-opens posted cash | `register_sources` keeps the lower balance | the same logic |
| An approval binds to one proposal and one batch | `proposal_fingerprint`, `approval_check` | `review_decisions.proposal_fingerprint` + `batch_id`. Apply re-checks them |

### 7.2 Bank and AR perspectives stay consistent

Both views are **projections of the same `ar.allocations` rows**: grouped by `receipt_id` for the
Bank Receipts view and by `invoice_id` for the AR Invoices view. There is no second store of applied
amounts. A control view `ar.v_perspective_tieout` asserts, per currency and status stage, that
`Σ CASH by receipt = Σ CASH by invoice` and `Σ non-cash by invoice = Σ non-cash by receipt`. The
report and the `/runs/{id}/controls` endpoint show it, and an integration test asserts it after every
mutation. The row identity the UI shows today stays as it is: Gross = Previously Applied + Applied +
Fee/Rounding + Held + Unapplied.

### 7.3 Cash and non-cash separation

The `kind` column is the separator. CASH uses receipt capacity (E). DISCOUNT, DEDUCTION and
ROUNDING reduce the invoice only. FEE is part of the cash identity and becomes AR-effective only when it
is recognised as company-borne. Controls report them on separate lines, exactly as
`services/controls.py` does. Posting sends them as separate ERP lines, as the Mock ERP does today.

### 7.4 Partial, one-to-many and cross-run allocations

These need no new logic. The engine produces one allocation row per (receipt, invoice, kind). A
one-to-many receipt is several rows. Partials leave `remaining > 0`. Cross-run behaviour comes from
`reservations()`, which hands the engine only the open remainder. The Postgres port keeps that exact
function, and the contract test suite runs the existing cross-run tests against it.

### 7.5 Authorization matrix

| Action | ANALYST | APPROVER | POSTING_OP | RULES_ADMIN | AUDITOR | AGENT |
|---|---|---|---|---|---|---|
| Import, run, reprocess | ✔ | ✔ | | | | |
| Request an investigation | ✔ | ✔ | | | | (via event) |
| Write a proposal | | | | | | ✔ (worker only) |
| APPROVE cash proposal / REJECT / MORE_EVIDENCE / DEFER | ✔ | ✔ | | | | ✘ |
| SUBMIT a non-cash adjustment | ✔ | | | | | ✘ |
| APPROVE a non-cash adjustment | | ✔ (≠ the submitter's principal) | | | | ✘ |
| Apply approved decisions | ✔ | ✔ | | | | ✘ |
| Confirm proposals or withdraw | ✔ | ✔ | | | | ✘ |
| Post, retry, sync with the ERP | | | ✔ | | | ✘ |
| Change rules | | | | ✔ (a new version, audited) | | ✘ |
| Read the audit log | | ✔ | | | ✔ | |

Separation of duties is checked in the **service layer** by principal ID. Today's role check in
`authorization.check_approval` is kept, and it receives the authenticated principal instead of a
typed name. The UI disables buttons for convenience only.

---

## 8. Phased PR plan

Each PR is small enough to review in one sitting, keeps `main` releasable, and leaves the SQLite and
Streamlit local path working. Phases 0–3 change no behaviour.

| Phase | PR | Content | Behaviour change |
|---|---|---|---|
| 0 | #A | This design + ADRs. Approve B1–B7 | none |
| 1 | #B | `docker-compose.yml` (Postgres 16, Kafka 3.x KRaft single node, optional kafka-ui), `.env.example` additions (no secrets), `pytest` markers `pg` and `kafka` (skipped without services), and a CI job with a Postgres service | none |
| 2 | #C | Extract the `LedgerStore` Protocol. Turn the existing ledger tests into a contract suite parametrized over implementations (SQLite only for now) | none |
| 3 | #D | Alembic and the `ar` ledger schema. `PostgresLedger` passes the contract suite. Invariant triggers. A parity test: a full engine run with SQLite vs PG gives the same allocations and balances per currency | none (opt-in `AR_STORE=postgres`) |
| 3 | #E | `scripts/migrate_sqlite_to_pg.py` (read-only source, empty target, per-currency verification) | none |
| 4 | #F | `ar_input` snapshots and the import service for the six sources (+ historical, per B3). `SnapshotReconciliationService.load_sources` override. Email payment records snapshotted **before** the run (G-5). Evidence lineage rows | the run reads snapshots in PG mode only |
| 5 | #G | `DecisionStore` and `AuditStore` ports. The workbook implementation wraps the current `authorization`/`workflow` I/O. No behaviour change | none |
| 5 | #H | PG implementations. `apply_decisions` in **one transaction** (ledger + decisions + applications + audit + outbox) in PG mode (fixes G-1, G-2). The workbook is written after commit as a projection | PG mode only |
| 5 | #I | Shadow mode + comparator. **Cutover gate for B1** | none until the flag flips |
| 6 | #J | FastAPI skeleton, auth dependency (dev tokens), problem+json, read-only endpoints (runs, receipts, invoices, exceptions, ledger, audit) | new surface, read-only |
| 7 | #K | Command endpoints (imports, input sets, runs, decisions, applications, confirm, withdraw, posting), Idempotency-Key middleware, ETags, principal-based SoD (B2) | new surface |
| 8 | #L | Outbox table, `ar-relay`, event schemas, inline dispatcher for tests, `report-builder` consumer, async `POST /reports` | reports async in API mode |
| 9 | #M | LangGraph graph with the rules backend only. Tools on `ar_agent_ro` views, Postgres checkpointer, `investigator` consumer. Parity: rules-graph proposals equal `run_analysis` review rows for the baseline dataset | API mode only |
| 9 | #N | LLM path: `reason` and `draft_proposal` nodes, budgets, retries, `ask_human` interrupt, resume endpoint. Tests use a fake chat model (no network) | API mode, opt-in |
| 10 | #O | Streamlit `AR_BACKEND=api` mode in `app/ui/services.py` (an HTTP client with the same function signatures). The pages are unchanged | opt-in |
| 11 | #P | Hardening: DLQ replay endpoint, audit hash chain, structured logging with secret redaction, OpenTelemetry traces, load test, runbook | none |

---

## 9. Testing and acceptance criteria per phase

Global gates for **every** PR:
* The full existing suite passes (`pytest tests/`). `scripts/check_regression.py data/baseline.json`
  passes. `git diff --exit-code -- data/input/` is clean.
* Tests use temporary workspaces and **throwaway databases** (a per-test schema or a Testcontainers
  database, dropped at teardown). A fixture asserts that the DSN host is the compose or test host and
  that the database name ends in `_test`. It refuses to run otherwise (Test Data Isolation rule).
* Synthetic data only (`data/input`, `data/sample/*`). No production ERP connection. The Mock ERP is the
  only ERP adapter.

| Phase | Tests | Acceptance criteria |
|---|---|---|
| 1 | `docker compose up` smoke test, the CI service job | `pg_isready` and the Kafka broker are healthy. The existing CI job is unchanged and green |
| 2 | the contract suite over SQLite | 100% of the existing ledger tests pass through the Protocol. No production code path changed behaviour |
| 3 | the contract suite over PG. Concurrency tests (two threads applying the same receipt: exactly one succeeds, the other gets `LedgerError`). Trigger tests (a raw SQL over-allocation is refused at commit). Posted-immutability test | Per-currency G, N, F, E, C, P, A and invoice remaining are identical between SQLite and PG for the baseline and enriched demo datasets, including two consecutive runs (cross-run) |
| 3 | migration tool test on a copy of the synthetic `ledger.db` | Verification is 0 differences. The source file's sha256 is unchanged after migration |
| 4 | snapshot import tests per source (valid, missing column → rejected, bad rows → issues, re-import → same snapshot). Engine parity through the snapshot adapter | `baseline.json` metrics and the enriched benchmark (70.5%, 141 matched, 11/11 labeled) reproduce exactly. Every allocation has ≥1 `allocation_evidence` row |
| 5 | DecisionStore contract suite (workbook and PG). Crash-injection tests (an exception between ledger and audit writes → full rollback in PG). Shadow comparator | Maker-checker, apply-once, stale-approval and "Confirm Proposed never confirms deductions" tests all pass on PG. Shadow mode shows 0 differences over the scripted UAT scenario set |
| 6–7 | API tests (`httpx.AsyncClient`): authz matrix per endpoint, Idempotency-Key replay and conflict, ETag 409, problem+json shape, no money as float. Test that the AGENT principal gets 403 on every mutating route | Every Streamlit action has an endpoint whose result equals the local-mode service result for the same input. No handler imports from `matching/` or computes amounts (an import-lint test) |
| 8 | outbox tests: a rolled-back txn produces no event; a relay crash after publish but before mark leads to a duplicate that consumers ignore; a poison message goes to the DLQ; replay from the DLQ is idempotent | Exactly-once *effect* on DB state under at-least-once delivery, shown by a fault-injection test |
| 9 | Graph tests with the rules backend and a fake LLM: budget exhaustion → rules fallback; out-of-scope tool → error; prompt-injection fixture in a memo or document → no change in `execution_allowed`; resume from checkpoint after a simulated crash; superseded case | Rules-graph proposals equal today's `run_analysis` output for every exception in the baseline. `ar_agent_ro` has no write privilege (checked with `has_table_privilege`). No proposal reaches the ledger without an API decision |
| 10 | Streamlit tests in both modes (`AR_UI_WORKSPACE=temp` + test DB) | Every page renders the same figures in local and API modes for the same dataset |
| 11 | load test (10k receipts synthetic), chaos (Kafka down: API still commits; the outbox drains on recovery), log scan for secrets | p95 targets met. 0 secrets in logs. The audit hash chain verifies |

---

## 10. Architecture Decision Records

### ADR-001 Modular monolith with workers, not microservices
**Context.** The business rules are tightly coupled: matching, ledger invariants, policy and
authorization share one transaction boundary. **Decision.** One package and one database, with three
process types (api, worker, relay) plus Streamlit. **Consequences.** Simple transactions, no
distributed sagas around money. Scaling is per process type. A later split stays possible along the
`ar_input` / `ar` / `ar_agent` schema seams. **Rejected.** A ledger service, a matching service and an
approval service, which would need distributed transactions or sagas on every apply.

### ADR-002 PostgreSQL is the system of record; the workbook becomes an export
**Context.** Gaps G-1, G-2 and G-3. **Decision.** Ledger, decisions, applications and audit move to
Postgres, behind ports. SQLite and the workbook stay as implementations until the cutover (B1).
**Consequences.** Atomic run and apply, multi-user safety, a queryable audit. The Excel package is
generated from committed state with an `as_of_event_id`. **Rejected.** A big-bang replacement of
SQLite; keeping the workbook authoritative.

### ADR-003 Keep the deterministic engine; adapt its inputs
**Context.** The engine is well tested (baseline, edge cases, matching safety) and pandas-based.
**Decision.** Do not port the matching to SQL or rewrite it. A `load_sources()` override feeds it
snapshot data. API handlers call services only. **Consequences.** Matching accuracy is preserved by
construction, and parity tests prove it. **Rejected.** Rewriting the matching in SQL or in a new service.

### ADR-004 Transactional outbox with a polling relay
**Decision.** The outbox table plus a `SKIP LOCKED` relay with an idempotent producer. An inline
dispatcher serves tests and local mode. **Rejected.** Dual writes to Kafka (they lose or invent events);
Debezium CDC (extra infrastructure: Kafka Connect, WAL config. Worth revisiting at a much larger scale).

### ADR-005 Kafka for notifications and async work only
**Decision.** Money-moving and approval-changing operations are synchronous transactions. Kafka starts
investigations, reports, mail sync and integrations. **Consequences.** A user gets an immediate,
definitive answer about money, and a Kafka outage cannot corrupt balances. **Rejected.** Command
sourcing of applications through Kafka; Kafka as an event store for balances.

### ADR-006 A bounded LangGraph graph; approval stays outside the graph
**Decision.** A fixed graph with deterministic validate and policy nodes. One write node stores a
*proposal*. Interrupts are for evidence only. **Consequences.** The agent's power is limited by
construction, and the policy decides `execution_allowed`, never the model. **Rejected.** A ReAct agent
with open-ended tools; an approval step inside the graph ("agent asks human to approve, then applies"),
because that puts a code path from the agent to money.

### ADR-007 READ COMMITTED + explicit row locks + invariant triggers
**Decision.** Lock the touched receipts and invoices in sorted order. Use a per-entity advisory lock
for runs. Deferred triggers re-check the invariants. **Rejected.** `SERIALIZABLE` everywhere, which
retry storms make awkward for long engine runs; optimistic-only control on balances.

### ADR-008 Authenticated principals; the agent as a least-privilege service principal
**Decision.** JWT principals and an SoD check by principal ID. The `AGENT` principal plus a DB role with
no write grants on `ar.*` other than through the worker's proposal path. **Consequences.** It replaces
the self-declared role demo control (B2). Three independent layers block the agent from approving.

### ADR-009 Evidence blobs on a content-addressed volume
**Decision.** Keep `evidence/store.py`'s sha256 layout on a mounted volume, with metadata in Postgres.
**Rejected.** `bytea` in Postgres (bloat, backups); MinIO/S3 for local dev (another service; it can be
swapped in behind the same interface later).

### ADR-010 Money as BIGINT cents + currency
**Decision.** This mirrors `core/primitives.money_to_cents`. No `NUMERIC` money and no float in the API.
Never aggregate across currencies without an FX table, which is out of scope. **Consequences.** Exact
parity with the engine and the existing controls.

### ADR-011 LangGraph checkpoints are operational state, not audit records
**Decision.** Checkpoints live in their own schema and are purged after 30 days. The audit-grade record
is `investigations`, `tool_calls` and `proposals`, written by the deterministic `persist_proposal` node.
**Consequences.** The audit trail does not depend on a third-party library's serialization format.

---

## 11. Local development (Docker Compose outline)

```yaml
# docker-compose.yml (Phase 1) - credentials come from .env (gitignored), never from this file
services:
  postgres:
    image: postgres:16.4
    environment: { POSTGRES_DB: ar_dev, POSTGRES_USER: ${PG_USER}, POSTGRES_PASSWORD: ${PG_PASSWORD} }
    ports: ["5432:5432"]
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck: { test: ["CMD-SHELL", "pg_isready -U ${PG_USER}"], interval: 5s }
  kafka:
    image: apache/kafka:3.8.0          # KRaft single node, no ZooKeeper
    ports: ["9092:9092"]
    environment: { KAFKA_NODE_ID: 1, KAFKA_PROCESS_ROLES: "broker,controller", ... }
  api:      { build: ., command: uvicorn ar_reconciliation.api.main:app --host 0.0.0.0, env_file: .env, depends_on: [postgres] }
  relay:    { build: ., command: python -m ar_reconciliation.events.relay, env_file: .env, depends_on: [postgres, kafka] }
  worker:   { build: ., command: python -m ar_reconciliation.workers, env_file: .env, volumes: [evidence:/data/evidence] }
  streamlit:{ build: ., command: streamlit run app/review_app.py, environment: { AR_BACKEND: api }, ports: ["8501:8501"] }
volumes: { pgdata: {}, evidence: {} }
```

* `.env.example` gets `PG_*`, `KAFKA_BOOTSTRAP`, `AR_STORE`, `AR_EVENTS`, `AR_BACKEND`, and dev JWT
  signing keys as placeholders. Real values stay in the gitignored `.env`, as `OPENAI_API_KEY` does today.
* The logging configuration redacts `Authorization`, `*_KEY`, `*_PASSWORD` and DSNs. `OPENAI_API_KEY` is
  never logged; the UI already never displays it.
* The tests' compose profile uses a separate `ar_test` database and a separate volume, so a test can never
  touch `ar_dev` data.

---

## 12. Risks

| Risk | Mitigation |
|---|---|
| Parity drift between SQLite and PG ledgers | One contract suite, a parity test on two datasets plus cross-run, shadow mode before the cutover |
| Workbook-coupled code (`workflow`, `exception_agent` read sheets directly) makes Phase 5 large | Split into G, H and I. Ports first, with no behaviour change. Keep the workbook implementation until B1 |
| Over-engineering for the current volume | Kafka and the API are opt-in until Phase 10. Local mode stays the default. ADR-005 limits Kafka's scope |
| LLM cost and data egress | Rules-first triage (B5), budgets, E3 masking on every tool result (B6) |
| Prompt injection through memos or documents | No write tools, policy decides `execution_allowed`, delimited untrusted text, an injection fixture in the tests |
