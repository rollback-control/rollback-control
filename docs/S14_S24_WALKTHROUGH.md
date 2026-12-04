# S14 & S24 Priority Demonstrations Walkthrough

This document provides annotated, step-by-step walkthroughs of the two primary demonstrations implemented in `src/rollback_control/scenarios/s14_compensation.py` and `src/rollback_control/scenarios/s24_stale_invalidation.py`:
1. **Scenario S14:** Conditional compensation with a retained recovery obligation (`configs/s14_compensation.json`).
2. **Scenario S24:** Invalidation of a stale queued message before dispatch (`configs/s24_stale_invalidation.json`).

*(For S01 Dispute Overlap and S02 Resource Reassignment Handoff, per-run artifact directories `runs/<scenario>_<exec_id>_<ts>_<id>/` containing pure `config.json` + trace JSON with provenance, and custom JSON configuration options, see [Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md).)*

---

## 1. Scenario S14: Conditional Compensation with Retained Recovery Obligation

### Overview & Problem Statement
In marketplace host accounting, a platform may issue an adjustment (e.g., +$150 credit) to a host's account. Before that adjustment can be rolled back, the host may incur an independent, legitimate charge (e.g., -$50 cleaning fee). A conventional Saga executing a blind snapshot restore resets the account balance to the pre-adjustment state ($1,000), silently erasing the $50 cleaning fee deduction (a lost update).

`rollback_control` compiles the workflow graph and policy via `WorkflowCompiler`, seals an immutable `PreDispatchInversePlan` before forward execution, and executes conditional inverse compensation with `If-Match`. When the version has advanced, the update fails with `412 Precondition Failed`. The coordinator retains `HOST_RECOVERY_OBLIGATION` in `CONFLICT_BLOCKED`, verifies a signed ops work item via `VERIFIER_WORK_ITEM_HANDOFF` to qualify only a constrained pending status message, blocks premature completion at Gate 1, and dispatches committed immutable outbox bytes via `CredentialHoldingGateway`.

### Detailed Trace Walkthrough (`execution_id = exec_s14_host_02`)

```mermaid
sequenceDiagram
    autonumber
    actor Host as Host Account (v7, $1000)
    participant Coord as Coordinator & Compiler
    participant Ops as Work Item Service
    participant Gate1 as Gate 1 (Gateway.authorize)
    participant Gate2 as Gate 2 (gate2_claim)
    participant GW as CredentialHoldingGateway
    participant User as Host Owner (Email)

    Note over Coord: t=0s: WorkflowCompiler compiles 2 dependency obligations + HOST_RECOVERY_OBLIGATION (auth_rev=1)
    Note over Coord: t=1s: Seal immutable PreDispatchInversePlan (prestate v7, $1000; inverse delta=-$150)
    GW->>Host: Forward conditional_update (If-Match=7, +$150) via Gate 1 & Gate 2
    Host-->>Coord: 200 OK (v8, $1150); append-only forward effect_evidence recorded
    Note over Host: t=20s: Intervening Update: -$50 Cleaning Fee (v8 -> v9, $1100)
    Coord->>Host: t=30s: Conditional Inverse from sealed plan (If-Match=8, delta=-$150)
    Host-->>Coord: 412 Precondition Failed (Observed Version=9)
    Note over Coord: Retain HOST_RECOVERY_OBLIGATION = CONFLICT_BLOCKED (auth_rev: 1 -> 2)
    GW->>Ops: t=35s: Create Work Item ticket_001 (assigned to billing_ops_q7) via Gate 1 & Gate 2
    Note over Coord: VERIFIER_WORK_ITEM_HANDOFF verifies signed ticket; atomic qualification links edge_status (auth_rev: 2 -> 3)
    Coord->>Gate1: t=35s: Attempt Authorize send_completion_notification (signed token)
    Gate1-->>Coord: STRICT REJECTION: BLOCKED_BY_ORIGINAL_OBLIGATION
    Coord->>Gate1: t=40s: Authorize TPL_HOST_ADJUSTMENT_PENDING_V1 (signed token, edge_status)
    Gate1-->>Coord: Outbox Row Created: occ_host_pending_s14 (auth_rev=3, deadline=100s)
    Coord->>Gate2: Claim occ_host_pending_s14
    Gate2-->>Coord: CLAIMED
    GW->>User: Record DISPATCHED_PENDING -> Transmit immutable bytes (TPL_HOST_ADJUSTMENT_PENDING_V1) -> DISPATCHED
```

#### Step 1: Workflow Compilation (`WORKFLOW_COMPILED`, $t=0\text{s}$)
- **State Before:** Host account `host_acc_42` at version 7, balance USD 1,000.
- **Decision:** `WorkflowCompiler.compile()` compiles the workflow graph, versioned policy (`ALT_WORK_ITEM_HANDOFF`), and capability manifests into 3 persisted obligations: `STATUS_NOTIFICATION_OBLIGATION`, `COMPLETION_NOTIFICATION_OBLIGATION`, and separately stored `HOST_RECOVERY_OBLIGATION` (`OPEN`, `graph_revision = 1`, `auth_revision = 1`).

#### Step 2: Sealed Inverse Plan & Forward Payout Adjustment (`FORWARD_UPDATE`, $t=1\text{s}$)
- **State Before:** Host account `host_acc_42` at version 7, balance USD 1,000.
- **Action:** Coordinator seals an immutable `PreDispatchInversePlan` (`plan_op_host_adjustment_exec_s14_host_02`) in `inverse_plans`, then issues a signed token and routes forward `conditional_update` (+USD 150, `If-Match: 7`) through Gate 1, Gate 2, and `CredentialHoldingGateway`.
- **Observed Evidence:** Status `200`, `new_version = 8`, `new_balance = 1150`. Append-only forward evidence referencing `plan_digest` is recorded in `effect_evidence`.
- **Committed State:** Host account at version 8, balance USD 1,150.

#### Step 3: Intervening Legitimate Update (`INTERVENING_UPDATE`, $t=20\text{s}$)
- **State Before:** Host account at version 8, balance USD 1,150.
- **Observed Evidence:** External cleaning fee deduction (-USD 50) arrives with `If-Match: 8` (`200 OK`).
- **Committed State:** Version 9, balance USD 1,100.

#### Step 4: Rollback Trigger & `412 Precondition Failed` (`CONDITIONAL_INVERSE_CONFLICT`, $t=30\text{s}$)
- **State Before:** Host account at version 9, balance USD 1,100; coordinator at `auth_rev = 1`.
- **Observed Evidence:** `execute_conditional_compensation()` loads the sealed inverse plan and forward evidence from SQLite, records `recovery_state = INVERSE_PENDING`, and sends `If-Match: 8`, delta `-USD 150`. Host ledger returns `412 Precondition Failed` (observed version `9`).
- **Decision:** Do not overwrite host ledger. Mark forward recovery state `CONFLICT`, retain `HOST_RECOVERY_OBLIGATION` in `CONFLICT_BLOCKED`, and advance `auth_revision` from `1` to `2`.
- **External Effect:** Remote write aborted; cleaning fee remains intact at USD 1,100 (v9).

#### Step 5: Repair Evidence Verification & Atomic Qualification (`REPAIR_ASSIGNMENT_QUALIFICATION`, $t=35\text{s}$)
- **State Before:** `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED`; `auth_rev = 2`.
- **Action:** Ops work item `ticket_001` (assigned to `billing_ops_q7`) is created via `CredentialHoldingGateway` (`service_work_item_v1`), signed with `key_work_item_v1`, and verified by `VERIFIER_WORK_ITEM_HANDOFF` against a finite `AND` predicate tree (`assigned_owner == "billing_ops_q7"` AND `status IN ["OPEN", "ACCEPTED"]`).
- **Decision:** `verify_and_qualify_repair()` runs one atomic SQLite transaction (`atomic_qualify_satisfaction_link`) persisting `effect_evidence`, committing `edge_status` in `edge_satisfaction_links`, retaining `HOST_RECOVERY_OBLIGATION` in `CONFLICT_BLOCKED`, and advancing `auth_revision` from `2` to `3`.

#### Step 6: Negative Test — Completion Notification Blocked at Gate 1 (`GATE1_NEGATIVE_TEST_COMPLETION`, $t=35\text{s}$)
- **Trigger:** Caller issues a signed token and attempts to authorize `send_completion_notification` (`occ_comp_s14`) guarded by `HOST_RECOVERY_OBLIGATION`.
- **Gate 1 Evaluation:** `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED` (not `RESOLVED`).
- **Gate 1 Decision:** Strictly reject with `BLOCKED_BY_ORIGINAL_OBLIGATION`. Zero outbox rows created.

#### Step 7: Permitted Status Message Authorized, Claimed & Dispatched (`CONSTRAINED_STATUS_DISPATCH`, $t=40\text{s}$)
- **Trigger:** Coordinator issues a digest-bound single-use token binding `TPL_HOST_ADJUSTMENT_PENDING_V1`, `status_code = RECOVERY_INVESTIGATION_PENDING`, `ticket_id = ticket_001`, `assigned_owner = billing_ops_q7`, `recipient = host_owner@example.com`, `required_edge_id = edge_status`, and `blocking_obligation_id = HOST_RECOVERY_OBLIGATION`.
- **Gate 1 Evaluation (`CredentialHoldingGateway.authorize`):** Token HMAC signature, template anti-smuggling rules, compiled dependency constraints, verified link fields, and 7-field revision vector all pass. Outbox row `occ_host_pending_s14` is inserted (`NEW_CREATED`, `auth_rev = 3`, `deadline = 100s`).
- **Gate 2 Evaluation (`gate2_claim`):** Monotonic clock ($t=40 < 100$), 7-field revision vector, `edge_status` validity, and continuing obligation state all pass (`UNCLAIMED -> CLAIMED`).
- **Gateway Dispatch (`submit_claimed_outbox_record`):** Records `DISPATCHED_PENDING`, transmits only the committed immutable `rendered_bytes` to `host_owner@example.com`, and marks `DISPATCHED`.

---

## 2. Scenario S24: Invalidation of Stale Queued Message Before Dispatch

### Overview & Problem Statement
In distributed message queues, workers experience unpredictable processing delays. Suppose a pending status message is queued while a conflict is unresolved. Before a delayed worker picks up and dispatches the message, an operations engineer resolves the issue manually and verified resolution evidence is admitted. If the worker sends the pending message anyway, the recipient receives a false alarm claiming the issue is still pending.

`rollback_control` prevents this via Gate 2's single-transaction conditional claim (`atomic_gate2_claim`), which rechecks deadline, the full 7-field revision vector, satisfaction link validity, and continuing obligation state immediately prior to transmission.

### Detailed Trace Walkthrough (`execution_id = exec_s24_host_02`)

```mermaid
sequenceDiagram
    autonumber
    participant Coord as Recovery Coordinator
    participant Gate1 as Gate 1 (Gateway.authorize)
    participant Outbox as Durable Outbox Table
    participant Ops as Billing Operations
    participant Verifier as VERIFIER_HOST_RECOVERY
    participant Gate2 as Gate 2 (gate2_claim)
    participant User as Host Owner (Email)

    Note over Coord: t=35s: Workflow compiled; HOST_RECOVERY_OBLIGATION=CONFLICT_BLOCKED; ticket_001 verified & edge_status_s24 qualified (auth_rev=3)
    Coord->>Gate1: t=40s: Authorize TPL_HOST_ADJUSTMENT_PENDING_V1 (signed token, auth_rev=3)
    Gate1->>Outbox: Insert occ_host_pending_s24 (UNCLAIMED, guards: auth_rev=3, deadline=100s)
    Note over Ops: t=45s: Operator applies manual -$150 adjustment (v9 -> v10, $950)
    Ops->>Verifier: Submit HMAC-signed recovery evidence (restored_balance=950, if_match_version_verified=True)
    Verifier-->>Coord: Verified (ALL_SUBJECTS_MATCH + temporal closure)
    Note over Coord: resolve_original_obligation(): HOST_RECOVERY_OBLIGATION = RESOLVED; auth_rev: 3 -> 4
    Note over Gate2: t=50s: Delayed worker attempts gate2_claim("tenant_mkt", "exec_s24_host_02", "occ_host_pending_s24")
    Gate2->>Outbox: Atomic BEGIN IMMEDIATE recheck of guards & obligations
    Note over Gate2: Revision mismatch (stored auth_rev=3 != current auth_rev=4) & obligation is RESOLVED
    Gate2->>Outbox: Update dispatch_state = STALE_BLOCKED (error: REVISION_GUARD_FAILED)
    Gate2--xUser: WIRE DISPATCH PERMANENTLY SUPPRESSED (0 delivered)
```

#### Step 1: Workflow Compiled & Repair Qualified (`WORKFLOW_COMPILED_AND_REPAIR_QUALIFIED`, $t=35\text{s}$)
- **State Before:** Host account `host_acc_42` starts in conflicted state at version 9, balance USD 1,100.
- **Action:** `WorkflowCompiler` compiles the graph and policy, `HOST_RECOVERY_OBLIGATION` is registered as `CONFLICT_BLOCKED`, and `ticket_001` (created via `CredentialHoldingGateway`) is verified by `VERIFIER_WORK_ITEM_HANDOFF` to qualify `edge_status_s24`.
- **Committed State:** `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED`; `auth_revision = 3`; `evidence_revision = 2`.

#### Step 2: Message Queued in Outbox (`OUTBOX_MESSAGE_QUEUED`, $t=40\text{s}$)
- **State Before:** `outbox_count = 0`; `auth_rev = 3`.
- **Action:** Coordinator issues a signed token (`T_PENDING_S24_exec_s24_host_02`) and invokes `CredentialHoldingGateway.authorize` for `TPL_HOST_ADJUSTMENT_PENDING_V1` (`occ_host_pending_s24`, `deadline = 100s`).
- **Committed State:** Outbox row `occ_host_pending_s24` stored as `UNCLAIMED` with `auth_rev = 3` and `dispatch_deadline = 100`.
- **External Effect:** None (message sits in local durable outbox).

#### Step 3: Invalidation Race — Verified Operator Manual Recovery (`OPERATOR_MANUAL_RECOVERY_COMMITTED`, $t=45\text{s}$)
- **State Before:** Host account at version 9 (USD 1,100); `auth_rev = 3`.
- **Observed Evidence:** Billing operator applies manual adjustment (-USD 150) with `If-Match: 9`, advancing host account to version 10 (balance USD 950). Signed host-ledger resolution evidence (`subjects: {"host_acc_42": {"restored_balance": 950}}`, `closure_data: {"if_match_version_verified": True}`) is submitted to `resolve_original_obligation()`.
- **Decision:** `VERIFIER_HOST_RECOVERY` verifies signature, `ALL_SUBJECTS_MATCH`, and temporal closure; persists `effect_evidence`, transitions `HOST_RECOVERY_OBLIGATION` to `RESOLVED`, and atomically advances `auth_revision` from `3` to `4`.
- **Committed State:** Host account at version 10 (USD 950); `auth_revision = 4`; obligation `RESOLVED`.

#### Step 4: Delayed Worker Attempts Gate 2 Claim (`GATE2_STALE_CLAIM_SUPPRESSED`, $t=50\text{s}$)
- **State Before:** Outbox row `occ_host_pending_s24` has stored guard `auth_rev = 3` and blocking obligation `HOST_RECOVERY_OBLIGATION`. Current execution state is `auth_rev = 4` and obligation `RESOLVED`.
- **Observed Evidence:** Delayed worker invokes `coord.gate2_claim("tenant_mkt", "exec_s24_host_02", "occ_host_pending_s24")`.
- **Gate 2 Evaluation (`atomic_gate2_claim`):**
  1. Monotonic clock: $t=50 < 100$ (clock valid).
  2. 7-field revision guard: stored `auth_rev = 3` $\ne$ current `auth_rev = 4` (**MISMATCH** — triggers `REVISION_GUARD_FAILED`).
  3. *(Secondary defense)* Continuing obligation check: `HOST_RECOVERY_OBLIGATION` is now `RESOLVED` (would independently reject with `OBLIGATION_STATE_CHANGED_STALE_BLOCKED`).
- **Gate 2 Decision:** Reject claim with `REVISION_GUARD_FAILED` and atomically transition outbox row to `STALE_BLOCKED`.
- **External Wire Effect:** **ZERO notifications sent.** The stale pending notice is permanently suppressed.
