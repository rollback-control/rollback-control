# Organizational Integration Guide

This guide provides platform engineers, payment architects, and site reliability engineers with a production deployment runbook for embedding `rollback_control` into enterprise architectures.

---

## 1. Staged Adoption Procedure (6-Phase Framework)

To minimize operational risk, enterprise adoption follows a disciplined six-stage pipeline:

```mermaid
flowchart LR
    P1["1. Local Evaluation<br/>(15 mins)"] --> P2["2. Workflow Mapping<br/>(Manifests & Limits)"]
    P2 --> P3["3. Historical Replay<br/>(Zero-Risk Audit)"]
    P3 --> P4["4. Shadow Operation<br/>(Live Read / No Write)"]
    P4 --> P5["5. Controlled Pilot<br/>(Sandbox & Scoped Live)"]
    P5 --> P6["6. Broader Deployment<br/>(Maintained SLA)"]
```

### Phase 1: Local Evaluation (Target: 15 Minutes)
- Run `python -m rollback_control doctor`, the four offline mock scenarios (`S01`, `S02`, `S14`, `S24`) with custom JSON configs (`--config configs/*.json`) and optional SQLite persistence (`--db runs/eval.db`), and `python -m rollback_control verify --suite all`. Installed commands work from any working directory, and each scenario run writes to its own `runs/<scenario>_<exec_id>_<ts>_<id>/` folder (pure `config.json` + trace JSON with build-commit provenance).
- Verify understanding of how `WorkflowCompiler`, `EvidenceVerifierRegistry`, Gate 1, Gate 2, and `CredentialHoldingGateway` enforce authority without external credentials. See [Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md).

### Phase 2: Workflow Mapping
- Identify external participants: payment processors, issuer-posting authorities, versioned resource ledgers, native-fenced inventories, ticketing systems, and communication gateways.
- Complete a **Provider Capability Manifest** (`src/rollback_control/adapters/manifests.py`) for each participant (supported operations, registered verification keys, identity/scope bindings, freshness & temporal closure capabilities, idempotency retention horizon, status-query authority, conditional-write semantics, and supported validity modes).
- Establish the **Revocation Boundary**: define the exact point beyond which an in-flight operation has left enforceable local control and requires `DISPATCHED_PENDING` / `UNKNOWN` outcome tracking and bounded retry or authoritative query reconciliation.

### Phase 3: Historical Replay
- Extract anonymized, sanitized historical traces from production event logs.
- Replay historical event sequences through `CoordinatorLedger` in offline evaluation mode.
- Quantify divergence against incumbent workflow decisions (duplicate refunds, lost updates, stale dispatches, premature completions).

### Phase 4: Shadow Operation
- Deploy the coordinator as a passive consumer of live production events with external dispatches disabled.
- Log proposed decisions, Gate 1 rejections, Gate 2 `STALE_BLOCKED` suppressions, retained `CONFLICT_BLOCKED` obligations, and withheld retries.
- Review edge cases with financial operations and billing teams.

### Phase 5: Controlled Live Pilot
- Restrict to an isolated cohort (e.g., 1–5% of refund volume or a single low-risk merchant category).
- Pass explicit, durable participant credentials to `CredentialHoldingGateway` (stored outside the proposing agent's boundary) so replacement coordinators retain consistent gateway credentials across restarts.
- Enforce strict credit exposure limits, velocity caps, and mandatory reconciliation workflows for all `remote_effect_state = UNKNOWN` / `outcome_state = UNKNOWN` (and compensation `recovery_state = INVERSE_UNKNOWN`) records.
- Rehearse kill-switch and rollback runbooks.

### Phase 6: Broader Deployment
- Expand cohort coverage following formal review of reconciliation metrics, defect rates, and operational overhead.

---

## 2. Durable Relational Persistence (SQLite & PostgreSQL 15+)

`rollback_control` relies on atomic database transactions where coordination state transitions, token consumption, exposure/lot reservations, and outbox records are committed together in a single relational transaction (`BEGIN IMMEDIATE` in `SQLiteStorageEngine`).

### Relational Schema Summary (`src/rollback_control/storage/schema.py`)
The reference SQLite engine initializes **13 tables and 2 immutability triggers** (and `POSTGRES_DDL` provides PostgreSQL 15+ starter definitions for the 4 core coordination tables; production PostgreSQL deployments should mirror all 13 tables and immutability rules):

1. `registry_state`: Shared monotonic registry revisions (`trust_registry_epoch`, `verifier_revision`, `policy_revision`, `manifest_revision`).
2. `executions`: Tenant-scoped coordinator instances tracking per-execution monotonic revisions (`auth_revision`, `evidence_revision`, `graph_revision`, `owner_epoch`) and decision/confirmation status.
3. `compiled_plans`: Durable compiled workflow plans (`compilation_digest`, serialized dependency obligations, alternatives, and predicate trees) keyed by `(tenant_id, execution_id, graph_revision)`.
4. `obligations`: Typed obligations (`ORIGINAL_EFFECT`, `DEPENDENCY_OBLIGATION`, `DISPUTE_RECONCILIATION`, `HOST_RECOVERY`, `CUSTOMER_CREDIT`) with states `OPEN`, `RESOLVED`, `CONFLICT_BLOCKED`, `SUPERSEDED`, `CANCELLED`.
5. `edge_satisfaction_links`: Scoped alternative-satisfaction links binding verified repair evidence (`ticket_id`, `assigned_owner`, `evidence_ids`, `valid_until`) to specific graph edges without resolving original-effect obligations.
6. `inverse_plans`: Sealed pre-dispatch inverse plans protected by the `inverse_plans_immutable` `BEFORE UPDATE` trigger.
7. `effect_evidence`: Append-only authenticated evidence records with cryptographic `key_id`, `signature`, `closure_data`, and optional `plan_digest_ref`.
8. `outbox`: Authorized actions keyed by stable logical occurrence `(tenant_id, execution_id, occurrence_id)`, storing immutable `rendered_bytes` & `request_digest` (protected by the `outbox_immutable_request` `BEFORE UPDATE` trigger), the 8-field `AuthorizationGuard`, witness-capped `dispatch_deadline`, and 4 orthogonal states (`dispatch_state`, `remote_effect_state`, `recovery_state`, `outcome_state`).
9. `consumed_tokens`: Enforces single-use consumption of HMAC-signed authorization tokens.
10. `credit_exposure_ledger`: Conserved-capacity ledger tracking `max_allowable_credit`, `refund_pending`, `processor_refund_confirmed`, `policy_counted_issuer_exposure`, `retained_overlap_exposure`, `dispute_reconciliation_open`, `shortfall_conflict`, `processor_status`, `trace_reference`, and `exposure_revision`.
11. `evidence_lots`: Consumable evidence lots keyed by `(tenant_id, source_authority, source_effect_id, currency)` enforcing monotonic `source_sequence` updates and `FINAL`/`PROVISIONAL`/`REVERSED` lot states.
12. `lot_allocations`: Per-occurrence reservations (`RESERVED`, `CONSUMED`, `RELEASED`) against `evidence_lots`; `STALE_BLOCKED` at Gate 2 atomically transitions `RESERVED -> RELEASED`.
13. `event_log`: Append-only coordination audit trail.

### Transaction Isolation & Fencing
- **SQLite Reference Engine:** Uses `BEGIN IMMEDIATE` write transactions so Gate 1 authorization, atomic qualification, and Gate 2 dispatch-claim serialize without TOCTOU races.
- **PostgreSQL Production Target:** Use `READ COMMITTED` with explicit row-level locks (`SELECT ... FOR UPDATE`) or `SERIALIZABLE` / `REPEATABLE READ` for single-transaction Gate 1 and Gate 2 fencing.
- **Fencing Revisions:** Every Gate 2 claim validates the stored **7-field revision vector** (per-execution `auth_rev`, `evidence_rev`, `graph_rev` + shared `trust_epoch`, `verifier_rev`, `policy_rev`, `manifest_rev`) alongside deadline, satisfaction-link validity, continuing obligations, credit-exposure caps, and `FINAL` evidence-lot allocations. Any mismatch transitions `UNCLAIMED -> STALE_BLOCKED` and releases held reservations atomically.

---

## 3. Financial Accounting & Money Principles

1. **Integer Minor Units:** Store all production monetary amounts as 64-bit integers representing minor units (e.g., cents in USD: `$400.00` $\rightarrow$ `40000`; see `amount_minor_units` in `evidence_lots`). Reject booleans and floating-point numbers (`CreditExposureManager` and `config.py` strictly enforce integer amounts). *(Reference offline mock scenarios use integer dollar/euro values such as `400` or `750` for readability.)*
2. **Explicit Currencies & Destination Scope:** Every monetary account and evidence lot carries explicit `tenant_id`, ISO 4217 `currency`, and `destination_scope`, all checked at Gate 1 and during issuer-posting verification. Different currencies must never be summed without an explicit, timestamped conversion policy.
3. **Conserved Capacity & Consumable Evidence Lots:** Platform allowable refund capacity is strictly conserved across `refund_pending + processor_refund_confirmed + policy_counted_issuer_exposure <= max_allowable_credit`. Pending reservations convert to confirmed allocations upon processor confirmation (never double-counted), and `evidence_lots` prevent over-allocating a verified credit source across multiple executions. If a later evidence correction reduces capacity below allocated amounts (`record_reversal_or_shortfall`) or reverses a lot (`REVERSED`), `shortfall_conflict` / `auth_revision` bumps block further claims.
4. **Retained Overlap Exposure & Finality Separation:** When independent issuer chargebacks coincide with platform refunds, the physical overlap ($800 on a $400 charge) is retained in `credit_exposure_ledger` and `DISPUTE_MUTUAL_EXCLUSION` blocks additional coordinator-mediated refund/credit actions. Processor `SUCCEEDED` status and trace references (ARNs) do not resolve `CUSTOMER_CREDIT` obligations (`PAYMENT_REFUND_OBLIGATION`); final resolution requires authenticated `FINAL` issuer-posting evidence passing `VERIFIER_ISSUER_POSTING_FINAL`, which unlocks receipt-confirmed completion notifications while keeping `DISPUTE_MUTUAL_EXCLUSION` active against additional credit actions (Claim 14; FIG. 8 `831`/`840`/`860`).

---

## 4. Operational Runbook: Shutdown & Software Rollbacks

### Safe Coordinator Shutdown
1. Send `SIGTERM` to worker nodes.
2. Stop issuing new authorization tokens and stop accepting new Gate 1 authorizations.
3. Allow in-flight `CredentialHoldingGateway` dispatches that have already passed Gate 2 (`CLAIMED` / `DISPATCHED_PENDING`) to complete within their monotonic deadline horizon, or let timeouts settle durably to `UNKNOWN`.
4. Close `SQLiteStorageEngine` cleanly; durable database records remain completely intact.

### Software Downgrade / Rollback Safety Rules
- **Rule 1: Never Delete Outbox or Inverse Plan Records.** Reverting to an older software binary must never clear or truncate `outbox`, `consumed_tokens`, `inverse_plans`, or `effect_evidence`. In-flight effects may already have reached remote payment processors.
- **Rule 2: Never Generate Fresh Identities for Uncertain Effects.** If an action timed out and entered `remote_effect_state = UNKNOWN` / `outcome_state = UNKNOWN` (or `recovery_state = INVERSE_UNKNOWN`), do not allocate a new `occurrence_id` to retry it. Automatic retries (`dispatch_automatic_retry`) must reuse the exact stored `occurrence_id`, `action_key`, immutable payload, and idempotency key only within the participant's conservative deduplication acceptance interval ($E_{\min} = t_0 + L/(1+\rho)$) or via a participant-enforced acceptance deadline; otherwise reconcile via `reconcile_uncertain_occurrence()`.
- **Rule 3: Reconcile Open Obligations Manually.** When rolling back software versions, inspect `obligations` where `state IN ('CONFLICT_BLOCKED', 'OPEN', 'ACTIVE')` across `ORIGINAL_EFFECT`, `HOST_RECOVERY`, `DISPUTE_RECONCILIATION`, and `CUSTOMER_CREDIT`. Ensure operations teams hold active accountable work items before resuming automated processing.

---

## 5. Recommended Production Telemetry, Metrics & Alert Thresholds

Because `rollback_control` is a zero-dependency standard-library package, it emits structured audit records to `event_log` rather than bundling a telemetry SDK. Production deployments wrapping `CoordinatorLedger` should export the following recommended metrics:

| Metric Name | Type | Warning Threshold | Critical Threshold | Action Required |
| :--- | :--- | :--- | :--- | :--- |
| `rollback_unknown_outcomes_aging_sec` | Gauge | $> 300\text{ s}$ | $> 1800\text{ s}$ | Trigger `reconcile_uncertain_occurrence()` or page ops for manual processor review |
| `rollback_reconciliation_backlog_count` | Gauge | $> 50$ cases | $> 200$ cases | Check provider webhook delivery pipelines and query endpoints |
| `rollback_gate2_stale_suppression_rate` | Counter | $> 5\%$ of dispatches | $> 15\%$ of dispatches | Investigate dispatch queue latency or worker thread starvation |
| `rollback_binding_conflict_rejections` | Counter | $> 0 / \text{hour}$ | $> 5 / \text{hour}$ | Investigate upstream caller attempting different payloads with same `occurrence_id` |
