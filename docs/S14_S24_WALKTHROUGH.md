# S14 & S24 Priority Demonstrations Walkthrough

This document provides annotated, step-by-step walkthroughs of the two primary demonstrations prioritized by Dr. Biplab Pal in Section 5 of the Release Plan:
1. **Scenario S14:** Conditional compensation with a retained recovery obligation.
2. **Scenario S24:** Invalidation of a stale queued message before dispatch.

---

## 1. Scenario S14: Conditional Compensation with Retained Recovery Obligation

### Overview & Problem Statement
In marketplace host accounting, a platform may issue an adjustment (e.g. +$150 credit) to a host's account. Before that adjustment can be rolled back, the host may incur an independent, legitimate charge (e.g. -$50 cleaning fee). A conventional Saga executing a blind snapshot restore would restore the account balance to the pre-adjustment state ($1,000), silently erasing the $50 cleaning fee deduction (a lost update).

`rollback_control` executes conditional inverse updates with `If-Match`. When the version has advanced, the update is rejected with `412 Precondition Failed`. The coordinator retains the recovery obligation in `CONFLICT_BLOCKED`, links an ops ticket to authorize only a status message, and strictly blocks premature completion.

### Detailed Trace Walkthrough

```mermaid
sequenceDiagram
    autonumber
    actor Host as Host Account (v7, $1000)
    participant Coord as Recovery Coordinator
    participant Ops as Billing Ops Queue
    participant Gate1 as Gate 1 Authorization
    participant Gate2 as Gate 2 Dispatch Claim
    participant User as Host Owner (Email)

    Note over Host: Forward Adjustment: +$150 (v7 -> v8, $1150)
    Note over Host: Intervening Update: -$50 Cleaning Fee (v8 -> v9, $1100)
    Coord->>Host: Conditional Inverse: If-Match=8, Delta=-$150
    Host-->>Coord: 412 Precondition Failed (Current Version=9)
    Note over Coord: Transition obligation to CONFLICT_BLOCKED (auth_rev=2)
    Coord->>Ops: Create Work Item ticket_001 (assigned to billing_ops_q7)
    Note over Coord: Atomic Qualification: link ticket_001 to edge_status (auth_rev=3)
    Coord->>Gate1: Attempt Authorize send_completion_notification
    Gate1-->>Coord: STRICT REJECTION: BLOCKED_BY_ORIGINAL_OBLIGATION
    Coord->>Gate1: Authorize TPL_HOST_ADJUSTMENT_PENDING_V1
    Gate1-->>Coord: Outbox Row Registered (auth_rev=3, deadline=100s)
    Coord->>Gate2: Claim occ_host_pending_s14
    Gate2-->>Coord: CLAIMED
    Coord->>User: Deliver "Adjustment Pending Investigation" notice
```

#### Step 1: Forward Payout Adjustment ($t=1\text{s}$)
- **State Before:** Host account `host_acc_42` at version 7, balance USD 1,000.
- **Observed Evidence:** Payout adjustment (+USD 150) executed with `If-Match: 7`.
- **Decision:** Commit forward update.
- **Committed State:** Version 8, balance USD 1,150.
- **External Effect:** Balance increased by USD 150.

#### Step 2: Intervening Legitimate Update ($t=20\text{s}$)
- **State Before:** Host account at version 8, balance USD 1,150.
- **Observed Evidence:** External cleaning fee deduction (-USD 50) arrives with `If-Match: 8`.
- **Decision:** Commit intervening transaction.
- **Committed State:** Version 9, balance USD 1,100.
- **External Effect:** Host balance reduced by USD 50.

#### Step 3: Rollback Trigger & 412 Precondition Failed ($t=30\text{s}$)
- **State Before:** Host account at version 9, balance USD 1,100; coordinator at `auth_rev=1`.
- **Observed Evidence:** Coordinator issues conditional inverse: `If-Match: 8`, delta: -USD 150. Host ledger service returns `412 Precondition Failed` (observed remote version is 9).
- **Decision:** DO NOT overwrite host ledger. Retain `HOST_RECOVERY_OBLIGATION` in `CONFLICT_BLOCKED`. Advance `auth_rev` to 2.
- **Committed State:** Obligation `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED`; `auth_rev=2`.
- **External Effect:** Remote write aborted; cleaning fee remains intact.

#### Step 4: Repair Evidence & Atomic Qualification ($t=35\text{s}$)
- **State Before:** Obligation `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED`.
- **Observed Evidence:** Ops ticket `ticket_001` created, assigned to `billing_ops_q7`.
- **Decision:** Qualify `edge_status` via `ticket_001`. Advance `auth_rev` to 3. Original obligation remains strictly `CONFLICT_BLOCKED`.
- **Committed State:** `edge_status` marked satisfied; `auth_rev=3`.

#### Step 5: Negative Test — Completion Notification Blocked at Gate 1 ($t=35\text{s}$)
- **Trigger:** Worker attempts to authorize `send_completion_notification`.
- **Gate 1 Evaluation:** Obligation `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED` (not `RESOLVED`).
- **Gate 1 Decision:** Strictly reject with `BLOCKED_BY_ORIGINAL_OBLIGATION`. Zero outbox rows created.
- **External Effect:** Premature completion notice is completely prevented.

#### Step 6: Permitted Status Message Authorized & Dispatched ($t=40\text{s}$)
- **Trigger:** Coordinator authorizes constrained notification under `TPL_HOST_ADJUSTMENT_PENDING_V1`.
- **Gate 1 Evaluation:** Template fields match approved schema; status code `RECOVERY_INVESTIGATION_PENDING` is permitted; `edge_status` is satisfied. Outbox row registered with `auth_rev=3`.
- **Gate 2 Evaluation:** Monotonic deadline ($t=40 < 100$) valid; `auth_rev=3` matches current execution revision. Row claimed and dispatched.
- **External Effect:** Host owner receives notice that adjustment rollback is under investigation with reference `ticket_001`.

---

## 2. Scenario S24: Invalidation of Stale Queued Message Before Dispatch

### Overview & Problem Statement
In distributed message queues, workers experience unpredictable processing delays. Suppose a pending status message is queued while a conflict is unresolved. Before a delayed worker can pick up the message and send it, an operations engineer resolves the issue manually. If the worker sends the pending message anyway, the customer receives an alarming, out-of-date notice claiming their issue is still pending when it was already fixed.

`rollback_control` resolves this via Gate 2 claim-time authority re-checking. Gate 2 checks monotonic revision guards and continuing obligation permissions immediately before transmission, suppressing stale messages.

### Detailed Trace Walkthrough

```mermaid
sequenceDiagram
    autonumber
    participant Coord as Recovery Coordinator
    participant Gate1 as Gate 1 Authorization
    participant Outbox as Durable Outbox Table
    participant Ops as Billing Operations
    participant Gate2 as Gate 2 Dispatch Claim
    participant User as Host Owner (Email)

    Note over Coord: Conflict exists (v9, $1100). auth_rev=3.
    Coord->>Gate1: Authorize TPL_HOST_ADJUSTMENT_PENDING_V1 at t=40
    Gate1->>Outbox: Insert Row occ_host_pending_s24 (guards: auth_rev=3, deadline=100s)
    Note over Ops: Operator resolves conflict at t=45: applies -$150 (v9 -> v10, $950)
    Ops->>Coord: Mark HOST_RECOVERY_OBLIGATION = RESOLVED; bump auth_rev = 4
    Note over Gate2: Delayed worker attempts claim at t=50
    Gate2->>Outbox: Inspect occ_host_pending_s24 guards
    Note over Gate2: Guard mismatch (stored=3, current=4) & obligation is RESOLVED!
    Gate2->>Outbox: Update dispatch_state = STALE_BLOCKED
    Gate2--xUser: WIRE DISPATCH PERMANENTLY SUPPRESSED (0 delivered)
```

#### Step 1: Message Queued in Outbox ($t=40\text{s}$)
- **State Before:** Host account at version 9 ($1,100); `HOST_RECOVERY_OBLIGATION` is `CONFLICT_BLOCKED`; `auth_rev=3`.
- **Observed Evidence:** Gate 1 authorizes status message with deadline $t=100\text{s}$ and guards `auth_rev=3`.
- **Decision:** Insert outbox row `occ_host_pending_s24` in `UNCLAIMED` state.
- **Committed State:** Outbox row stored; awaiting worker pickup.
- **External Effect:** None (message is in local durable outbox).

#### Step 2: Invalidation Race — Operator Manual Recovery ($t=45\text{s}$)
- **State Before:** Host account at version 9 ($1,100); `auth_rev=3`.
- **Observed Evidence:** Billing operator inspects ledger and applies manual adjustment (-USD 150) with `If-Match: 9`. Host ledger succeeds, advancing version to 10 (balance USD 950).
- **Decision:** Obligation `HOST_RECOVERY_OBLIGATION` transitions to `RESOLVED`. Monotonic revision vector advances: `auth_rev = 4`.
- **Committed State:** Host account at version 10 (balance USD 950); `auth_rev = 4`; obligation `RESOLVED`.
- **External Effect:** Ledger balance correctly restored.

#### Step 3: Delayed Worker Attempts Gate 2 Claim ($t=50\text{s}$)
- **State Before:** Outbox row `occ_host_pending_s24` has stored guard `auth_rev=3` and blocking obligation `HOST_RECOVERY_OBLIGATION`. Current execution state is `auth_rev=4` and obligation `RESOLVED`.
- **Observed Evidence:** Delayed worker invokes `gate2_claim("tenant_mkt", "exec_s24", "occ_host_pending_s24")`.
- **Gate 2 Evaluation:**
  1. Monotonic clock: $t=50 < 100$ (clock is valid).
  2. Revision guard: Stored `auth_rev=3` $\ne$ Current `auth_rev=4` (MISMATCH).
  3. Continuing permission: Blocking obligation has transitioned to `RESOLVED` (INVALIDATED).
- **Gate 2 Decision:** Strictly reject claim with `REVISION_GUARD_FAILED` / `OBLIGATION_STATE_CHANGED_STALE_BLOCKED`. Update outbox row state to `STALE_BLOCKED`.
- **Committed State:** Outbox row marked `STALE_BLOCKED`.
- **External Wire Effect:** **ZERO notifications sent.** The stale message is suppressed completely. Host owner receives no false alarms.
