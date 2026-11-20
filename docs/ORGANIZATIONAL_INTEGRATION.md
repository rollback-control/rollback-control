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
- Run `python -m rollback_control doctor` and offline mock scenarios (`S14`, `S24`).
- Verify understanding of how Gate 1 and Gate 2 enforce authority without credentials.

### Phase 2: Workflow Mapping
- Identify external participants: payment processors, resource ledgers, ticketing systems, communication gateways.
- Complete the **Provider Capability Manifest** for each participant (idempotency key retention horizon, status-query authority, conditional-write semantics, error models).
- Establish the **Revocation Boundary**: define the exact point beyond which an in-flight operation has left enforceable local control.

### Phase 3: Historical Replay
- Extract anonymized, sanitized historical traces from production event logs.
- Replay historical event sequences through `CoordinatorLedger` in audit mode.
- Quantify divergence against incumbent workflow decisions.

### Phase 4: Shadow Operation
- Deploy the coordinator as a passive consumer of live production events with external dispatches disabled.
- Log proposed decisions, Gate 1 rejections, Gate 2 stale suppressions, and retained obligation counts.
- Review edge cases with financial operations and billing teams.

### Phase 5: Controlled Live Pilot
- Restrict to an isolated cohort (e.g., 1–5% of refund volume or a single low-risk merchant category).
- Enforce strict exposure limits, velocity caps, and mandatory human review for all `EFFECT_UNKNOWN` states.
- Rehearse kill-switch and rollback runbooks.

### Phase 6: Broader Deployment
- Expand cohort coverage following formal review of reconciliation metrics, defect rates, and operational overhead.

---

## 2. Durable Relational Persistence (PostgreSQL 15+)

`rollback_control` relies on atomic database transactions where coordination state transitions and outbox records are committed together in a single relational transaction.

### Production DDL Summary
1. `executions`: Tenant-scoped coordinator instances, tracking monotonic revision vectors (`auth_revision`, `evidence_revision`, `trust_epoch`).
2. `obligations`: Unresolved recovery obligations (`OPEN`, `RESOLVED`, `CONFLICT_BLOCKED`).
3. `edge_satisfaction_links`: Binds alternative repair witnesses (e.g. Jira ticket) to specific graph edges without resolving original financial obligations.
4. `outbox`: Authorized actions awaiting Gate 2 claim, keyed by stable occurrence constraint `(tenant_id, execution_id, occurrence_id)`.
5. `consumed_tokens`: Enforces single-use token consumption.
6. `credit_exposure_ledger`: Conserved-capacity ledger tracking pending allocations and retained overlap exposure.

### Transaction Isolation & Fencing
- **Recommended Isolation:** `READ COMMITTED` with explicit row-level locks (`SELECT ... FOR UPDATE`) or `REPEATABLE READ`.
- **Fencing Tokens:** Every Gate 2 claim validates the stored `(auth_rev, evidence_rev, trust_epoch)` against current execution records. If an intervening transaction modified the execution state, the claim is rejected with `STALE_BLOCKED`.

---

## 3. Financial Accounting & Money Principles

1. **Integer Minor Units:** All monetary amounts must be stored as 64-bit integers representing minor units (e.g., cents in USD: `$400.00` $\rightarrow$ `40000`). Never use floating-point numbers.
2. **Explicit Currencies:** Every monetary quantity must carry an explicit ISO 4217 currency code. Different currencies must never be summed without an explicit, timestamped exchange-rate conversion policy.
3. **Conserved Capacity:** Platform allowable refund capacity is strictly conserved. Pending reservations are converted to confirmed allocations upon authoritative settlement, never double-counted.
4. **Retained Overlap Exposure:** When independent issuer chargebacks coincide with platform refunds, the physical overlap ($800 on a $400 charge) is retained in the credit exposure ledger for post-hoc dispute representment.

---

## 4. Operational Runbook: Shutdown & Software Rollbacks

### Safe Coordinator Shutdown
1. Send `SIGTERM` to worker nodes.
2. The coordinator stops accepting new Gate 1 authorizations.
3. In-flight Gate 2 dispatch claims finish their execution within the monotonic deadline horizon.
4. Durable database records remain completely intact.

### Software Downgrade / Rollback Safety Rules
- **Rule 1: Never Delete Outbox Records.** Reverting to an older software binary must never clear or truncate the `outbox` table. In-flight effects may already have reached remote payment processors.
- **Rule 2: Never Generate Fresh Identities for Uncertain Effects.** If an action timed out and entered `EFFECT_UNKNOWN`, do not generate a new `occurrence_id` to retry it. Retrying under a new identity causes duplicate remote debits.
- **Rule 3: Reconcile Open Obligations Manually.** When rolling back software versions, inspect `obligations` where `state = 'CONFLICT_BLOCKED'`. Ensure ops teams have active Jira tickets for each open record.

---

## 5. Telemetry, Metrics & Alert Thresholds

| Metric Name | Type | Warning Threshold | Critical Threshold | Action Required |
| :--- | :--- | :--- | :--- | :--- |
| `rollback_unknown_outcomes_aging_sec` | Gauge | $> 300\text{ s}$ | $> 1800\text{ s}$ | Trigger automated status query or page ops for manual processor review |
| `rollback_reconciliation_backlog_count` | Gauge | $> 50$ cases | $> 200$ cases | Check provider webhook delivery pipelines and query endpoints |
| `rollback_gate2_stale_suppression_rate` | Counter | $> 5\%$ of dispatches | $> 15\%$ of dispatches | Investigate dispatch queue latency or worker thread starvation |
| `rollback_binding_conflict_rejections` | Counter | $> 0 / \text{hour}$ | $> 5 / \text{hour}$ | Investigate upstream caller attempting different payloads with same occurrence ID |
