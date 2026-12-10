# `rollback_control` User Manual

This manual is the primary reference for external users, evaluators, researchers, and platform engineers adopting or testing `rollback_control`. It covers the system architecture, formal contracts, all four handled recovery scenarios, programmatic configuration and extension points, production adoption guidelines, and research verification.

> **Operational CLI & JSON Config Reference:** For copy-paste installation commands, CLI flags, `src/rollback_control/defaults/configs/*.json` field schemas, output folder structure, and quick experiment recipes, see [Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md).

---

## 1. Overview & Failure Modes Addressed

`rollback_control` is a zero-dependency Python 3.12+ library (`v0.1.0a1`) that coordinates distributed recovery, accountable repair handoffs, and conditional compensation across multi-participant refund, chargeback, resource reassignment, and rollback workflows.

Conventional Saga orchestrators and standard Transactional Outboxes break down under four recurring distributed failure modes:

| Failure Mode | Conventional Saga / Outbox Defect | How `rollback_control` Prevents It |
| :--- | :--- | :--- |
| **Worker Crash & Token Refresh** | Outbox rows keyed by ephemeral worker tokens cause a restarted worker to dispatch a duplicate external effect (e.g., a second $400 refund). | Keys outbox rows by stable logical occurrence `(tenant_id, execution_id, occurrence_id)` (`NEW_CREATED` / `EXISTING_REUSED` / `BINDING_CONFLICT`) inside a single atomic transaction. |
| **Intervening Concurrent Updates** | Blind snapshot rollback overwrites legitimate concurrent writes (e.g., clobbering a -$50 cleaning fee). | Seals an immutable `PreDispatchInversePlan` before forward execution and runs conditional compensation (`If-Match`). On `412 Precondition Failed`, retains the recovery obligation in `CONFLICT_BLOCKED`. |
| **Stale / Ghost Wire Notifications** | A delayed worker dispatches a queued "Pending" notice after an operator has already resolved the incident. | Gate 2 atomically re-checks the monotonic clock deadline, 7-field revision vector, satisfaction link, and obligation state before wire claim, transitioning stale rows to `STALE_BLOCKED`. |
| **Dispute Overlap & Premature Completion** | Concurrent refunds + issuer disputes exceed credit caps, or receipt-only tickets / processor statuses trigger premature completion notices. | Conserved-capacity credit exposure ledger + `FINAL` evidence lots, manifest-selected cryptographic verification, anti-smuggling templates, and strict separation between original-effect obligations and scoped repair alternatives. |

---

## 2. System Architecture & Module Map

`rollback_control` is structured as a modular, embeddable control plane decoupled from external brokers, web frameworks, and cloud SDKs. It uses a pluggable `StorageBackend` protocol (`storage/protocol.py`) backed by a modular `SQLiteStorageEngine` by default (17 tables, 2 immutability triggers, 7 secondary indexes) with matching 17-table PostgreSQL 15+ DDL (`storage/schema.py`).

### End-to-End Two-Gate Architecture

```mermaid
flowchart TD
    subgraph PreGate["1. Pre-Gate: Compilation, Verification & Token Issuance"]
        WC["WorkflowCompiler (core/compiler.py)<br/>3-color DFS DAG cycle check + policy + 6 manifests<br/>-> atomic_persist_compiled_workflow() -> compiled_plans & scoped obligations"]
        EV["EvidenceVerifierRegistry (core/compiler.py) + EvidenceSigner (core/security.py)<br/>Pluggable signer (HMACKeyProvider), fail-closed manifest freshness (default on),<br/>finite predicate trees, durable verifier_watermarks & trust_keys revocation<br/>-> verify_and_qualify_repair() (core/ledger.py)"]
        TK["issue_authorization_token() (core/ledger.py)<br/>Thread-safe HMAC-SHA256 digest-bound single-use token<br/>bound to occurrence, params, recipient, 7 revisions & expiry"]
    end

    subgraph ControlPlane["2. Gate 1, Storage & Gate 2 (CoordinatorLedger + ClockAuthority + TelemetrySink)"]
        G1["Gate 1: Atomic Authorization (CredentialHoldingGateway.authorize -> gate1_authorize)<br/>• Fail-closed ClockAuthority check (core/clock.py) + HMAC & exact bindings<br/>• Capability manifest, allowed op & validity mode enforcement<br/>• Anti-smuggling template validation & deterministic rendered_bytes<br/>• Single BEGIN IMMEDIATE TX: 7-field revision check, composite (issuer, token_id)<br/>  consumption, stable PK (tenant, exec, occ), obligations, credit cap & lot reservation"]
        DB[("StorageBackend -> SQLiteStorageEngine / PostgreSQL 15+ (storage/)<br/>sqlite_base.py + sqlite_exposure.py + sqlite_gates.py<br/>17 tables + 2 immutability triggers + 7 indexes<br/>BoundedLRUCache, AuthoritativeOutboxView & BoundedEventLog (core/cache.py)")]
        G2["Gate 2: Guarded Dispatch-Claim (gate2_claim -> BEGIN IMMEDIATE TX)<br/>• Require UNCLAIMED & ClockAuthority deadline (now < dispatch_deadline)<br/>• Recheck full 7-field revision vector, satisfaction link, obligations,<br/>  credit exposure cap & FINAL evidence-lot allocation<br/>• CAS UNCLAIMED -> CLAIMED or STALE_BLOCKED (atomically releases reservations)"]
        COLLAB["Cohesive Collaborators:<br/>• CompensationController (core/compensation.py): sealed inverse plans & If-Match 412<br/>• RetryController (core/retry_controller.py): acceptance-interval guard & reconciliation<br/>• CreditExposureManager (reconciliation/exposure_ledger.py): conserved cap, idempotent refund receipts & lots"]
    end

    subgraph Boundary["3. Credential-Holding Gateway, AdapterRegistry & Participants"]
        GW["CredentialHoldingGateway (core/gateway.py)<br/>Holds credentials outside proposing boundary;<br/>records DISPATCHED_PENDING before wire send;<br/>transmits committed immutable rendered_bytes only;<br/>normalizes 2xx / 4xx / uncertain outcomes via atomic_mark_dispatched<br/>+ SafeTelemetrySink & redacted JSON logs (core/observability.py)"]
        REG["AdapterRegistry & TransportPolicy (adapters/registry.py)<br/>TLS, bounded timeouts, no implicit retries/redirects on single-attempt endpoints"]
        A1["PaymentProcessorAdapter (processor_pay_v1)<br/>60s idempotency window & acceptance deadline"]
        A2["HostLedgerAdapter (service_host_ledger_v2)<br/>If-Match conditional write & inverse updates"]
        A3["WorkItemAdapter (service_work_item_v1)<br/>Receipt-only accountable handoff tickets"]
        A4["NotificationGatewayAdapter (service_notification_v1)<br/>Non-idempotent constrained templates"]
        M5["Verification-Only Declared Manifests (adapters/manifests.py):<br/>issuer_posting_authority (service_issuer_posting_v1)<br/>native_fenced_inventory_service (service_native_fenced_v1)"]
    end

    WC --> EV --> TK --> G1
    G1 --> DB --> G2
    COLLAB --- G1
    COLLAB --- DB
    G2 -- "CLAIMED" --> GW
    G2 -- "STALE_BLOCKED (releases cap & lot)" --> DB
    GW --> REG --> A1 & A2 & A3 & A4
    A1 & A2 & A3 & A4 -. "2xx -> DISPATCHED (ACCEPTED) / 4xx Reject -> VERIFIED_NO_EFFECT (release reservations) / 408·429·5xx·Timeout -> UNKNOWN" .-> DB
    M5 -. "Signed evidence & temporal closure" .-> EV
```

### Core Formal Contracts

#### A. Monotonic 7-Field Revision Vector & 8-Field Guard
Every execution instance $(\tau, \xi)$ is fenced by a strictly non-decreasing **7-field revision vector**:
$$\mathbf{R} = \langle r_{\text{auth}}, r_{\text{ev}}, r_{\text{graph}}, \epsilon_{\text{trust}}, r_{\text{ver}}, r_{\text{pol}}, r_{\text{man}} \rangle$$
- **Per-execution revisions** (`executions` table, isolated per tenant and execution): `auth_revision` ($r_{\text{auth}}$), `evidence_revision` ($r_{\text{ev}}$), `graph_revision` ($r_{\text{graph}}$), plus `owner_epoch` for coordinator fencing.
- **Shared registry revisions** (`registry_state` table): `trust_registry_epoch` ($\epsilon_{\text{trust}}$), `verifier_revision` ($r_{\text{ver}}$), `policy_revision` ($r_{\text{pol}}$), `manifest_revision` ($r_{\text{man}}$).
- Outbox rows store an **8-field `AuthorizationGuard`** combining $\mathbf{R}$ with `exposure_rev` from `credit_exposure_ledger`, alongside four orthogonal state axes: `dispatch_state`, `remote_effect_state`, `recovery_state`, and `outcome_state`.

#### B. Workflow Compilation & Finite Predicate Verification
- **DAG Cycle Detection (`core/compiler.py`):** `WorkflowCompiler.compile()` runs 3-color DFS (`detect_workflow_graph_cycle`) over explicit `edges` and implicit `predecessor`/`successors`/`depends_on`/`next` links. It rejects unbounded cycles (`INVALID_GRAPH_UNBOUNDED_CYCLE`) while permitting diamond DAGs and explicitly bounded loops (`bounded=True` with positive integer `max_iterations`).
- **Separated Obligations & Atomic Persistence:** Compilation emits per-successor `DependencyObligationRecord` entries (binding `accepted_alternatives`, `required_operation`, `required_template_id`, `required_status_code`, and deterministic `derive_logical_occurrence_id`) alongside a separately stored original-effect `ObligationRecord` sharing the canonical subject-set digest (`compute_subject_set_digest`). `CoordinatorLedger.compile_workflow()` persists the compiled plan, execution revisions, original-effect obligation, and all dependency obligations together inside one atomic `BEGIN IMMEDIATE` transaction (`atomic_persist_compiled_workflow`), preventing partial compile state on crash. Obligations lacking a manifest-supported verifier are stored as `CONFLICT_BLOCKED`.
- **Evidence Verification (`EvidenceVerifierRegistry` in `core/compiler.py`):** Verifies signatures via the pluggable `EvidenceSigner` (`HMACKeyProvider` by default), checks `trust_keys` for durable key revocation (`SIGNING_KEY_REVOKED`), enforces manifest identity/scope bindings, fail-closed manifest freshness (`strict_manifest_freshness=True` by default, enforcing `valid_until`, `max_age_sec`, `requires_finality`, `allowed_statuses`, and `requires_exact_version`), durable monotonic watermarks (`verifier_watermarks`), transaction-allocated unique `observation_sequence` values in `effect_evidence`, temporal closure (`native_rejection_tombstone`, `if_match_version_verified`, `participant_deadline_closed`, or `bank_settlement_final`), and finite predicate expression trees (`AND`/`OR` over `TYPED_EQUALITY`, `ENUMERATED_MEMBERSHIP`, and `ALL_SUBJECTS_MATCH` rejecting empty subject sets, partial witnesses, and paginated/incomplete snapshots).

#### C. Gate 1 & Gate 2 Atomic Invariants
1. **Gate 1 (`CredentialHoldingGateway.authorize` $\rightarrow$ `CoordinatorLedger.gate1_authorize`):**
   - Verifies fail-closed `ClockAuthority.check_instant()`, token HMAC-SHA256 signature, canonical digest, exact parameter/edge/obligation/recipient bindings, and `now < token.expiry` (capping `dispatch_deadline = min(deadline, token.expiry)`).
   - Enforces capability manifest, operation allowlist, validity mode (`PARTICIPANT_GUARDED`, `DISPATCH_GUARDED`, `SNAPSHOT_ONLY`), and binds `participant_condition` (`if_match_version` / `acceptance_deadline`) when `PARTICIPANT_GUARDED`.
   - For notifications, validates anti-smuggling template rules (`validate_template_payload` in `core/predicates.py`) and deterministically renders immutable `rendered_bytes` + SHA-256 `request_digest`.
   - Inside one SQLite `BEGIN IMMEDIATE` transaction (with transient `SQLITE_BUSY` retry): verifies the full 7-field revision vector; consumes composite `(issuer, token_id)` in `consumed_tokens`; checks stable primary key `(tenant_id, execution_id, occurrence_id)` (`NEW_CREATED` vs. idempotent `EXISTING_REUSED` vs. `BINDING_CONFLICT`); enforces blocking obligations (supporting comma-separated `blocking_obligation_id` lists), unexpired satisfaction links (further capping `dispatch_deadline` to `link.valid_until`), active `DISPUTE_RECONCILIATION` blocks, atomic credit-exposure reservation, and `FINAL` evidence-lot allocation.
2. **Gate 2 (`CoordinatorLedger.gate2_claim` $\rightarrow$ `atomic_gate2_claim`):**
   - Runs inside one `BEGIN IMMEDIATE` transaction immediately before wire send.
   - Requires `dispatch_state == 'UNCLAIMED'` and trustworthy `ClockAuthority` with `now < dispatch_deadline`.
   - Re-checks the full 7-field revision vector, satisfaction link expiration, continuing obligation state (e.g., pending notices fail if the blocking obligation became `RESOLVED`; completion notices fail if a designated blocking obligation reopened), credit exposure caps/shortfalls, and `FINAL` evidence-lot reservation.
   - On pass: CAS `UNCLAIMED -> CLAIMED` (`claim_generation++`, records `claimed_at`, `checked_at`, `checked_revisions`).
   - On failure: transitions `UNCLAIMED -> STALE_BLOCKED` and atomically releases any `RESERVED` `lot_allocations` and `refund_pending` credit capacity in the same transaction.

#### D. Constrained Anti-Smuggling Templates (`core/predicates.py`)
All notification payloads must match one of four approved schemas in `APPROVED_TEMPLATES`. Unapproved fields (`TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD`), invalid identifiers (`SAFE_IDENTIFIER_PATTERN`), and completion wording smuggled inside pending-template slots (`FORBIDDEN_COMPLETION_PATTERNS`) are strictly rejected at Gate 1:

| Template ID | Completion Template? | Required Fields | Allowed Status Values |
| :--- | :---: | :--- | :--- |
| `TPL_REFUND_INVESTIGATION_PENDING_V1` | No | `payment_id`, `status`, `dispute_id` | `INVESTIGATION_PENDING` |
| `TPL_HOST_ADJUSTMENT_PENDING_V1` | No | `template_id`, `status_code`, `ticket_id`, `assigned_owner` | `RECOVERY_INVESTIGATION_PENDING`, `REASSIGNMENT_PENDING` |
| `TPL_REASSIGNMENT_PENDING_V1` | No | `template_id`, `status_code`, `ticket_id`, `assigned_owner` | `REASSIGNMENT_PENDING` |
| `TPL_COMPLETION_NOTICE_V1` | Yes | `case_id`, `status` | `COMPLETED`, `RESOLVED` |

#### E. Revocation Boundary & Deduplication Acceptance-Interval Contract
Once `CredentialHoldingGateway.submit_claimed_outbox_record()` records `DISPATCHED_PENDING` and transmits committed `rendered_bytes`:
- **Adapter Enforcement:** `PaymentProcessorAdapter`, `HostLedgerAdapter`, and `WorkItemAdapter` call `authorize_gateway_call()` (`adapters/base.py`) to verify the gateway credential and read immutable parameters from the committed `CLAIMED` outbox row. `NotificationGatewayAdapter` (`adapters/work_item.py`) enforces direct gateway credential verification, `get_claimed_outbox_row_authoritative(..., allow_unknown_retry=False)`, and a committed stored `recipient`.
- **Normalized Dispatch Outcomes (`_finalize_dispatch_response` & `atomic_mark_dispatched`):**
  - **Accepted (`2xx`):** Atomically transitions `CLAIMED`/`DISPATCHED_PENDING` $\rightarrow$ `DISPATCHED` (`outcome_state = ACCEPTED`, and `remote_effect_state = EFFECT_CONFIRMED` for forward host/work-item operations) and consumes any `RESERVED` `lot_allocations` (`RESERVED -> CONSUMED`) inside one `BEGIN IMMEDIATE` transaction.
  - **Uncertain (`408`, `429`, `5xx`, transport `TimeoutError`/`ConnectionError`, or missing/invalid `status_code`):** Records `remote_effect_state = UNKNOWN` and `outcome_state = UNKNOWN` (or `recovery_state = INVERSE_UNKNOWN` during compensation) while keeping `dispatch_state = DISPATCHED_PENDING`. Direct resubmission is refused and no fresh `occurrence_id` is ever allocated.
  - **Definitive Rejection (other non-`2xx`, e.g., `404 PAYMENT_NOT_FOUND`, `412 PRECONDITION_FAILED`):** Atomically records that the request was sent (`dispatch_state = DISPATCHED`, `remote_effect_state = VERIFIED_NO_EFFECT` for non-compensation, `outcome_state = REJECTED`), releases reserved `lot_allocations` (`RESERVED -> RELEASED`) and `credit_exposure_ledger.refund_pending` in the same transaction so follow-up operations are not starved, and returns `success = False` with the participant's `error` and `status_code`.
- **Automatic Retry Gate (`RetryController` in `core/retry_controller.py`):** Reuses the exact stored action, immutable bytes, and idempotency key only when `ClockAuthority` is trustworthy, revisions and `dispatch_deadline` still hold, no `DISPUTE_RECONCILIATION` block is active, and `evaluate_retry_acceptance_interval()` proves arrival within the conservative participant retention horizon:
  $$E_{\min} = t_0 + \frac{L}{1 + \rho}$$
  where $t_0$ is initial dispatch time, $L$ is `idempotency_retention_sec`, and $\rho$ is bounded clock drift (`PROVEN_ACCEPTANCE_BOUND`), or binds a participant-enforced acceptance deadline (`PARTICIPANT_ENFORCED_DEADLINE`). Otherwise automatic retry is `WITHHELD` and reconciliation proceeds via `reconcile_uncertain_occurrence()` (authoritative status query without creating a replacement effect).

---

## 3. Handled Scenarios Walkthrough

The codebase ships four executable, config-driven scenarios covering payment disputes, multi-resource reassignment, conditional compensation, and stale queued notification invalidation. Every scenario binds `SimulatorGroundTruth` to `CredentialHoldingGateway` (`sim.bind_gateway(coord.gateway)`), so all participant effects require verified gateway credentials.

| Scenario | Module & Config | Primary Mechanism Demonstrated |
| :--- | :--- | :--- |
| **S01** | `scenarios/dispute_overlap.py`<br/>`src/rollback_control/defaults/configs/s01_dispute_overlap.json`<br/>`src/rollback_control/defaults/configs/s01_with_issuer_posting.json` | Refund timeout (`UNKNOWN`), bank dispute overlap ($800 retained), worker restart occurrence reuse, retry withholding, processor ARN vs. optional `FINAL` issuer-posting resolution |
| **S02** | `scenarios/s02_reassignment.py`<br/>`src/rollback_control/defaults/configs/s02_reassignment.json` | Multi-resource `ALL_SUBJECTS_MATCH` partial-witness rejection, receipt-only work-item handoff, blocked premature completion, optional native-fence tombstone completion |
| **S14** | `scenarios/s14_compensation.py`<br/>`src/rollback_control/defaults/configs/s14_compensation.json` | Immutable `PreDispatchInversePlan`, `If-Match` `412 Precondition Failed` preserving concurrent fee, retained `CONFLICT_BLOCKED` obligation, scoped pending notice |
| **S24** | `scenarios/s24_stale_invalidation.py`<br/>`src/rollback_control/defaults/configs/s24_stale_invalidation.json` | Verified manual recovery bumping `auth_revision` while a pending notice sits in `outbox`, causing Gate 2 to transition the stale row to `STALE_BLOCKED` (0 delivered) |

---

### Scenario S01: Marketplace Refund Timeout, Bank Dispute Overlap & Final Issuer Posting

**Problem Handled:** A platform dispatches a refund (default `$400 USD`) and the processor response times out (`UNKNOWN`). Before confirmation arrives, the cardholder files a bank chargeback (`$400 USD`), and the worker crashes and restarts with a fresh token. Conventional outboxes either duplicate the refund or credit `$1,200` on a `$400` charge (300% exposure), or treat processor `SUCCEEDED` + ARN as final customer credit receipt.

```mermaid
sequenceDiagram
    autonumber
    participant Coord as CoordinatorLedger
    participant GW as Gate 1/2 & Gateway
    participant Proc as Payment Processor
    participant Bank as Issuer / Bank Authority
    participant User as Cardholder (Email)

    Note over Coord: t=0s: Compile workflow (PAYMENT_REFUND_OBLIGATION=OPEN); init cap=$400
    Coord->>GW: t=1s: Authorize & claim refund occ_refund_901 (PARTICIPANT_GUARDED)
    GW->>Proc: Dispatch $400 refund (idemp_ref_101)
    Note over Coord: t=10s: Timeout -> remote_effect_state=UNKNOWN, outcome_state=UNKNOWN
    Bank-->>Coord: t=50s: Signed bank dispute ($400) -> $800 overlap retained; DISPUTE_MUTUAL_EXCLUSION=ACTIVE
    Coord->>GW: t=55s: Restarted worker sends fresh token for occ_refund_901
    GW-->>Coord: EXISTING_REUSED (dispatch_state=DISPATCHED; 0 duplicate refunds)
    Coord->>Coord: t=58s: dispatch_automatic_retry() -> WITHHELD (RETENTION_BOUNDARY_EXCEEDED, DISPUTE_RECONCILIATION_BLOCK, REVISION_GUARD_CHANGED)
    Coord->>GW: t=58s: Negative tests -> completion blocked (BLOCKED_BY_ORIGINAL_OBLIGATION); smuggled field blocked
    GW->>User: t=58s: Verified ticket_001 qualifies TPL_REFUND_INVESTIGATION_PENDING_V1 (delivery #1)
    Coord->>Proc: t=65s: reconcile_uncertain_occurrence() -> SUCCEEDED + ARN (PAYMENT_REFUND_OBLIGATION stays OPEN)
    alt include_final_issuer_posting = false (default $400 USD) or PROVISIONAL
        Coord->>GW: Attempt post-posting completion -> BLOCKED_BY_ORIGINAL_OBLIGATION (total deliveries: 1)
    else include_final_issuer_posting = true & FINAL (EUR 750 variant)
        Bank-->>Coord: t=75s: Signed FINAL issuer posting -> PAYMENT_REFUND_OBLIGATION=RESOLVED
        GW->>User: Post-posting TPL_COMPLETION_NOTICE_V1 DELIVERED (total deliveries: 2; DISPUTE_MUTUAL_EXCLUSION stays ACTIVE)
    end
```

**Step-by-Step Verification:**
1. **Compile & Initialize Cap (`t=0s`):** Compiles `PAYMENT_REFUND_OBLIGATION` (`CUSTOMER_CREDIT`), `INVESTIGATION_STATUS_OBLIGATION`, and `COMPLETION_STATUS_OBLIGATION`; initializes `credit_exposure_ledger` with `max_allowable_credit = 400` (`require_initialized_exposure=True`).
2. **Refund Dispatch & Timeout (`t=1s`, `t=10s`):** Authorizes, claims, and submits `occ_refund_901` under `PARTICIPANT_GUARDED`. Timeout records `remote_effect_state = UNKNOWN` and `outcome_state = UNKNOWN`.
3. **Authenticated Dispute Overlap (`t=50s`):** Signed `VERIFIER_DISPUTE_WEBHOOK` evidence records a `$400` dispute in `dispute_exposure_estimates`, retains `$800` overlap exposure, and activates `DISPUTE_MUTUAL_EXCLUSION`.
4. **Worker Restart & Retry Withholding (`t=55s`, `t=58s`):** Fresh signed token `T_FRESH_*` for `occ_refund_901` returns `EXISTING_REUSED` without creating a duplicate row. `dispatch_automatic_retry()` withholds retry with reasons `['RETENTION_BOUNDARY_EXCEEDED', 'DISPUTE_RECONCILIATION_BLOCK', 'REVISION_GUARD_CHANGED']`.
5. **Gate 1 Negative Tests & Scoped Status Notice (`t=58s`):** Premature `send_completion_notification` fails (`BLOCKED_BY_ORIGINAL_OBLIGATION`), and an unapproved `agent_freeform_body` field fails (`TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD`). After creating and verifying investigation work item `ticket_001`, `TPL_REFUND_INVESTIGATION_PENDING_V1` is delivered (delivery #1).
6. **Processor Reconciliation vs. Optional `FINAL` Issuer Posting (`t=65s`, `t=75s`):** `reconcile_uncertain_occurrence()` confirms processor `SUCCEEDED` with ARN without creating a replacement effect, yet `PAYMENT_REFUND_OBLIGATION` remains `OPEN`.
   - With `src/rollback_control/defaults/configs/s01_dispute_overlap.json` (`include_final_issuer_posting: false`) or `PROVISIONAL` finality: post-posting completion is **BLOCKED** (`mock_recipient_delivery_count = 1`).
   - With `src/rollback_control/defaults/configs/s01_with_issuer_posting.json` (`EUR 750`, `FINAL` posting): `VERIFIER_ISSUER_POSTING_FINAL` resolves `PAYMENT_REFUND_OBLIGATION`, unlocking `TPL_COMPLETION_NOTICE_V1` (`mock_recipient_delivery_count = 2`), while `DISPUTE_MUTUAL_EXCLUSION` stays `ACTIVE` blocking any additional credit actions.

---

### Scenario S02: Accountable Multi-Resource Reassignment Handoff

**Problem Handled:** During employee offboarding, a set of resources (e.g., `["res_db_03", "res_srv_01", "res_srv_02"]` in `src/rollback_control/defaults/configs/s02_reassignment.json`) must be reassigned to a new owner. A partial observation covering only 1 of 3 resources, or a receipt-only ops ticket confirming manual handoff, must **never** trigger a completion notice.

```mermaid
sequenceDiagram
    autonumber
    participant Coord as Coordinator & Compiler
    participant Ops as Work Item Service
    participant Gate1 as Gate 1 / Gate 2
    participant Fence as Native Fenced Inventory
    participant Lead as Ops Lead (Email)

    Note over Coord: t=0s: Compile ALL_SUBJECTS_MATCH over N resources -> REASSIGNMENT_ORIGINAL_OBLIGATION=OPEN
    Coord->>Coord: Test partial witness (1/N resources) -> REJECTED (PARTIAL_WITNESS_MISSING_SUBJECT)
    Gate1->>Ops: t=10s: Create work item ticket_001 (owner=q7_owner) via Gateway
    Note over Coord: VERIFIER_WORK_ITEM_HANDOFF qualifies edge_handoff_status; original obligation stays OPEN
    Coord->>Gate1: Negative test: send_completion_notification -> REJECTED (BLOCKED_BY_ORIGINAL_OBLIGATION)
    Gate1->>Lead: t=15s: Dispatch TPL_REASSIGNMENT_PENDING_V1 (deadline capped to min(token_expiry, witness_valid_until))
    opt include_reassignment_resolution = true
        Fence-->>Coord: t=30s: Signed full-set evidence + native_rejection_tombstone=True
        Note over Coord: VERIFIER_RESOURCE_REASSIGNMENT -> REASSIGNMENT_ORIGINAL_OBLIGATION=RESOLVED
        Gate1->>Lead: Authorize, claim & deliver TPL_COMPLETION_NOTICE_V1
    end
```

**Step-by-Step Verification:**
1. **Compile (`t=0s`):** Computes canonical `subject_set_digest` across all configured `resources` and creates `REASSIGNMENT_ORIGINAL_OBLIGATION` (`ALL_SUBJECTS_MATCH` on `owner == destination_owner`), `FIRST_DEP_OBLIGATION_STATUS`, and `SECOND_DEP_OBLIGATION_COMPLETE`.
2. **Partial-Witness Rejection:** Evaluating a witness containing only `sorted_subjs[0]` fails closed (`PARTIAL_WITNESS_MISSING_SUBJECT`).
3. **Accountable Handoff Qualification (`t=10s`):** Creates `ticket_001` through `CredentialHoldingGateway`, verifies it via `VERIFIER_WORK_ITEM_HANDOFF` (`assigned_owner == accountable_owner` AND `status IN ["OPEN", "ACCEPTED"]`), and atomically commits `edge_handoff_status` while keeping `REASSIGNMENT_ORIGINAL_OBLIGATION = OPEN`.
4. **Completion Blocked & Pending Notice Dispatched (`t=15s`):** Premature completion is rejected at Gate 1 (`BLOCKED_BY_ORIGINAL_OBLIGATION`). Constrained `TPL_REASSIGNMENT_PENDING_V1` (`REASSIGNMENT_PENDING`) is authorized, claimed, and delivered with `dispatch_deadline` capped to `min(token_expiry, witness_valid_until)`.
5. **Optional Verified Closure (`t=30s`):** When `include_reassignment_resolution = true`, signed evidence proving all resources belong to `destination_owner` with `closure_data: {"native_rejection_tombstone": True}` passes `VERIFIER_RESOURCE_REASSIGNMENT`, resolves `REASSIGNMENT_ORIGINAL_OBLIGATION`, and unlocks `TPL_COMPLETION_NOTICE_V1`.

---

### Scenario S14: Conditional Compensation (`If-Match` 412) & Retained Recovery Obligation

**Problem Handled:** A platform credits a host account `+$150` (`v7 -> v8`, `$1,000 -> $1,150`). Before rollback executes, an independent `-$50` cleaning fee advances the account (`v8 -> v9`, `$1,100`). A conventional blind restore overwrites the account back to `$1,000`, silently losing the `$50` fee.

```mermaid
sequenceDiagram
    autonumber
    actor Host as Host Account (v7, $1000)
    participant Coord as Coordinator & CompensationController
    participant Ops as Work Item Service
    participant Gate1 as Gate 1 / Gate 2 & Gateway
    participant Owner as Host Owner (Email)

    Note over Coord: t=0s: Compile graph -> HOST_RECOVERY_OBLIGATION=OPEN (auth_rev=1)
    Note over Coord: t=1s: Seal immutable PreDispatchInversePlan (prestate v7, inverse delta=-$150)
    Gate1->>Host: Forward conditional_update (If-Match=7, +$150) -> 200 OK (v8, $1150)
    Note over Host: t=20s: Intervening -$50 cleaning fee (v8 -> v9, $1100)
    Coord->>Host: t=30s: execute_conditional_compensation() sends If-Match=8, delta=-$150
    Host-->>Coord: 412 Precondition Failed (observed v9, $1100 preserved)
    Note over Coord: recovery_state=CONFLICT; HOST_RECOVERY_OBLIGATION=CONFLICT_BLOCKED (auth_rev: 1->2)
    Gate1->>Ops: t=35s: Create ticket_001 (owner=billing_ops_q7) -> VERIFIER_WORK_ITEM_HANDOFF qualifies edge_status (auth_rev: 2->3)
    Coord->>Gate1: Negative test: send_completion_notification -> REJECTED (BLOCKED_BY_ORIGINAL_OBLIGATION)
    Gate1->>Owner: t=40s: Authorize, claim & deliver TPL_HOST_ADJUSTMENT_PENDING_V1 from immutable outbox bytes
```

**Step-by-Step Verification:**
1. **Compile & Seal Pre-Dispatch Plan (`t=0s`, `t=1s`):** Compiles 2 dependency obligations + `HOST_RECOVERY_OBLIGATION`. Seals `PreDispatchInversePlan` (`plan_op_host_adjustment_<exec_id>`) in `inverse_plans` (protected by `inverse_plans_immutable` trigger) *before* dispatching the forward `+$150` update (`v7 -> v8`, `$1,150`), and appends forward evidence referencing `plan_digest` to `effect_evidence`.
2. **Intervening Update & `412` Conflict (`t=20s`, `t=30s`):** External cleaning fee `-$50` moves the account to `v9` (`$1,100`). `execute_conditional_compensation()` sends `If-Match: 8` from the sealed plan; the host ledger returns `412 Precondition Failed`. The coordinator leaves `$1,100` untouched, marks `recovery_state = CONFLICT`, transitions `HOST_RECOVERY_OBLIGATION` to `CONFLICT_BLOCKED`, and bumps `auth_revision` (`1 -> 2`).
3. **Repair Verification & Negative Test (`t=35s`):** Ops ticket `ticket_001` (`billing_ops_q7`) is verified via `VERIFIER_WORK_ITEM_HANDOFF` (`AND` tree on `assigned_owner` and `status`), atomically linking `edge_status` (`auth_revision: 2 -> 3`) while retaining `HOST_RECOVERY_OBLIGATION = CONFLICT_BLOCKED`. Gate 1 rejects premature `send_completion_notification` (`BLOCKED_BY_ORIGINAL_OBLIGATION`).
4. **Scoped Status Delivery (`t=40s`):** `TPL_HOST_ADJUSTMENT_PENDING_V1` (`RECOVERY_INVESTIGATION_PENDING`) passes Gate 1, Gate 2, and `CredentialHoldingGateway` to deliver committed immutable bytes to `host_owner@example.com`.

---

### Scenario S24: Invalidation of Stale Queued Message Before Gate 2 Dispatch

**Problem Handled:** A pending status notice is authorized and queued in `outbox` while a conflict is open (`auth_rev=3`, `t=40s`). Before a delayed queue worker claims the row (`t=50s`), an operator completes manual recovery (`-$150`, `v9 -> v10`, `$950`, `t=45s`). A conventional worker would emit the stale "Adjustment Pending" message anyway.

```mermaid
sequenceDiagram
    autonumber
    participant Coord as CoordinatorLedger
    participant Gate1 as Gate 1 & Outbox
    participant Ops as Billing Operator
    participant Ver as VERIFIER_HOST_RECOVERY
    participant Gate2 as Gate 2 (gate2_claim)
    participant Owner as Host Owner (Email)

    Note over Coord: t=35s: Conflict at v9 ($1100); ticket_001 verified & edge_status_s24 qualified (auth_rev=3)
    Coord->>Gate1: t=40s: Authorize TPL_HOST_ADJUSTMENT_PENDING_V1 -> outbox UNCLAIMED (guard auth_rev=3, deadline=100s)
    Ops->>Ver: t=45s: Manual -$150 recovery (v9 -> v10, $950) + signed evidence (if_match_version_verified=True)
    Ver-->>Coord: resolve_original_obligation() -> HOST_RECOVERY_OBLIGATION=RESOLVED; auth_rev: 3->4
    Note over Gate2: t=50s: Delayed worker calls gate2_claim(tenant, exec, occ_host_pending_s24)
    Gate2->>Gate1: Atomic BEGIN IMMEDIATE recheck: stored auth_rev=3 != current auth_rev=4 (and obligation RESOLVED)
    Gate2->>Gate1: Transition UNCLAIMED -> STALE_BLOCKED (REVISION_GUARD_FAILED)
    Gate2--xOwner: Wire dispatch permanently suppressed (0 ghost notices delivered)
```

**Step-by-Step Verification:**
1. **Queue Pending Notice (`t=35s`, `t=40s`):** Starting from conflicted `v9` (`$1,100`), `ticket_001` qualifies `edge_status_s24` (`auth_rev=3`, `evidence_rev=2`). Gate 1 queues `occ_host_pending_s24` as `UNCLAIMED` with stored guard `auth_rev = 3` and `dispatch_deadline = 100`.
2. **Intervening Verified Recovery (`t=45s`):** Operator applies `-$150` (`If-Match: 9`, advancing to `v10`, `$950`). `resolve_original_obligation()` verifies signed `VERIFIER_HOST_RECOVERY` evidence (`ALL_SUBJECTS_MATCH` + `if_match_version_verified: True`), marks `HOST_RECOVERY_OBLIGATION = RESOLVED`, and bumps `auth_revision` (`3 -> 4`).
3. **Gate 2 Suppression (`t=50s`):** The delayed worker invokes `gate2_claim()`. Although the clock is unexpired (`50 < 100`), Gate 2 detects `stored auth_rev=3 != current auth_rev=4` (`REVISION_GUARD_FAILED`; obligation state `RESOLVED` also acts as an independent defense), transitions the outbox row to `STALE_BLOCKED`, and delivers **0** notifications.

---

## 4. Configuring & Extending `rollback_control`

External users can evaluate the codebase immediately offline via CLI ([Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md)) or embed `CoordinatorLedger` directly in Python services.

### 4.1 Programmatic Configuration (`CoordinatorLedger`)

```python
from rollback_control.adapters.registry import AdapterRegistry
from rollback_control.core.clock import MonotonicClockAuthority
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.observability import InMemoryTelemetrySink
from rollback_control.core.security import HMACKeyProvider
from rollback_control.storage.protocol import create_storage_engine

storage = create_storage_engine("runs/prod_eval.db")  # or ":memory:" / custom registered URI
telemetry = InMemoryTelemetrySink()
clock = MonotonicClockAuthority(max_wall_drift_sec=5.0)
signer = HMACKeyProvider({"key_processor_pay_v1": b"32-byte-external-kms-derived-key"})
registry = AdapterRegistry()

coord = CoordinatorLedger(
    storage_engine=storage,
    clock=clock,
    evidence_signer=signer,
    adapter_registry=registry,
    telemetry=telemetry,
    signing_secret=b"explicit-shared-token-secret-across-workers",
    gateway_credentials={"processor_pay_v1": "vault-managed-participant-cred"},
    require_initialized_exposure=True,   # Fail closed unless credit cap initialized (default)
    strict_manifest_freshness=True,      # Fail closed on manifest max_age_sec (default)
    max_cache_entries=1024,              # BoundedLRUCache cap (prevents OOM)
    max_event_log_entries=2048,          # BoundedEventLog ring-buffer cap
)
```

> **Multi-Worker / Restart Secret Parity:** By default, `CoordinatorLedger`, `CredentialHoldingGateway`, and `HMACKeyProvider` generate unpredictable 256-bit per-process CSPRNG secrets (`secrets.token_bytes(32)`). Any multi-worker deployment or restartable process **must** inject explicit `signing_secret`, `gateway_credentials`, and `evidence_signer` (or `verifier_key_secrets`) from external secret management so replacement coordinators verify prior tokens and evidence consistently.

### 4.2 Pluggable Storage (`StorageBackend`) & 17-Table Schema

`storage/protocol.py` defines the runtime-checkable `StorageBackend` protocol and factory (`register_storage_backend`, `unregister_storage_backend`, `create_storage_engine`).
- **Built-in SQLite (`SQLiteStorageEngine`):** Composed across `sqlite_base.py`, `sqlite_exposure.py`, and `sqlite_gates.py`. Uses `BEGIN IMMEDIATE` write transactions with transient `SQLITE_BUSY` retry to serialize workflow compilation (`atomic_persist_compiled_workflow`), evidence observation sequencing, Gate 1, atomic qualification, Gate 2, and dispatch finalization (`atomic_mark_dispatched`) without TOCTOU races.
- **PostgreSQL 15+ Production Target:** `storage/schema.py` exports `POSTGRES_DDL` with full **17-table, 2-trigger, and 7-index parity** matching `SQLITE_DDL`. Register a PostgreSQL adapter via `register_storage_backend("postgresql", factory)` using `SERIALIZABLE` or `READ COMMITTED` + `SELECT ... FOR UPDATE` row-level fencing.
- **Long-Running Service Safety (`core/cache.py`):** In-memory coordinator maps use thread-safe `BoundedLRUCache` and `BoundedEventLog` ring buffers (and `CreditExposureManager` caps per-account `allocation_history` at `max_history_per_account=256`), while `AuthoritativeOutboxView` reads fresh outbox rows directly from `StorageBackend` so cross-worker updates are immediately visible. Token ID sequencing in `issue_authorization_token()` is protected by a mutex for multi-threaded safety.

**Authoritative 17-Table Schema (`src/rollback_control/storage/schema.py`):**

| # | Table | Purpose |
| :---: | :--- | :--- |
| 1 | `registry_state` | Shared monotonic registry revisions (`trust_registry_epoch`, `verifier_revision`, `policy_revision`, `manifest_revision`) |
| 2 | `executions` | Per-tenant, per-execution monotonic revisions (`auth_revision`, `evidence_revision`, `graph_revision`, `owner_epoch`) |
| 3 | `obligations` | Typed obligations (`ORIGINAL_EFFECT`, `DEPENDENCY_OBLIGATION`, `DISPUTE_RECONCILIATION`, `HOST_RECOVERY`, `CUSTOMER_CREDIT`) |
| 4 | `compiled_plans` | Durable compiled workflow plans (`compilation_digest`, dependency constraints, serialized predicate trees) |
| 5 | `edge_satisfaction_links` | Scoped repair-qualification links (`ticket_id`, `assigned_owner`, `evidence_ids`, `valid_until`) |
| 6 | `inverse_plans` | Sealed pre-dispatch inverse plans (**protected by `inverse_plans_immutable` trigger**) |
| 7 | `effect_evidence` | Append-only authenticated evidence records (`key_id`, `signature`, `closure_data`, `plan_digest_ref`, scoped `UNIQUE(tenant_id, execution_id, observation_sequence)`) |
| 8 | `outbox` | Stable PK `(tenant_id, execution_id, occurrence_id)`, immutable `rendered_bytes`/`request_digest` (**`outbox_immutable_request` trigger**), 8-field guard, 4 orthogonal states |
| 9 | `consumed_tokens` | Single-use authorization tokens with composite PK `(issuer, token_id)` |
| 10 | `credit_exposure_ledger` | Conserved-capacity accounting (`max_allowable_credit`, `refund_pending`, `processor_refund_confirmed`, `policy_counted_issuer_exposure`, `retained_overlap_exposure`, `shortfall_conflict`) |
| 11 | `processor_refund_confirmations` | Idempotent per-refund receipt tracking keyed by `(tenant_id, processor_refund_id)` so repeated confirmations never double-count |
| 12 | `dispute_exposure_estimates` | Separately typed provisional dispute estimates (never satisfies `FINAL` credit posting predicates) |
| 13 | `evidence_lots` | Consumable credit lots (`PROVISIONAL`, `FINAL`, `REVERSED`) with monotonic `source_sequence` |
| 14 | `lot_allocations` | Per-occurrence reservations (`RESERVED`, `CONSUMED`, `RELEASED` atomically on `STALE_BLOCKED` or definitive no-effect rejection) |
| 15 | `event_log` | Append-only coordination audit trail |
| 16 | `verifier_watermarks` | Durable monotonic `observation_sequence` and `owner_epoch` per `(participant_id, subject_key)` |
| 17 | `trust_keys` | Signing key status (`ACTIVE`, `REVOKED`), revocation timestamp, and reason |

*Secondary indexes (7):* `idx_edge_links_lookup`, `idx_lot_alloc_lot_state`, `idx_lot_alloc_occ`, `idx_outbox_part_state`, `idx_evidence_exec`, `idx_exposure_resource`, `idx_proc_refund_conf_resource`.

### 4.3 Provider Capability Manifests & `AdapterRegistry`

`src/rollback_control/adapters/manifests.py` declares **6 provider capability manifests** (`API_MANIFESTS`):

| Manifest Key | `participant_id` | Default Validity Mode | Supported Operations | Registered Verifiers | Key Capabilities / Limits |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `payment_processor_service` | `processor_pay_v1` | `PARTICIPANT_GUARDED` | `refund`, `query_refund` | `VERIFIER_PROCESSOR_REFUND_STATUS`, `VERIFIER_DISPUTE_WEBHOOK` | 60s idempotency window, acceptance deadline; processor status/ARN $\ne$ final issuer credit |
| `issuer_posting_authority` | `service_issuer_posting_v1` | `PARTICIPANT_GUARDED` | `verify_posting` | `VERIFIER_ISSUER_POSTING_FINAL` | Bank settlement finality (`FINAL` required; rejects `PROVISIONAL`/`REVERSED`) |
| `host_ledger_service` | `service_host_ledger_v2` | `PARTICIPANT_GUARDED` | `conditional_update`, `inverse_update` | `VERIFIER_VERSIONED_RESOURCE`, `VERIFIER_HOST_RECOVERY` | `If-Match` version fencing (`412` on concurrent write; no blind overwrite) |
| `native_fenced_inventory_service` | `service_native_fenced_v1` | `PARTICIPANT_GUARDED` | `reserve`, `commit`, `cancel`, `reassign` | `VERIFIER_NATIVE_FENCE_CLOSURE`, `VERIFIER_RESOURCE_REASSIGNMENT` | Epoch fencing & rejection tombstones; 3600s idempotency retention |
| `work_item_tracking_service` | `service_work_item_v1` | `SNAPSHOT_ONLY` | `create_ticket` | `VERIFIER_WORK_ITEM_HANDOFF` | Receipt-only assignment verification; no temporal closure; never resolves original obligation |
| `notification_gateway` | `service_notification_v1` | `DISPATCH_GUARDED` | `notify`, `send_notification`, `send_completion_notification`, `completion_notice` | `VERIFIER_NOTIFICATION_RECEIPT` | Non-idempotent, no status lookup; forbids `PARTICIPANT_GUARDED`; requires Gate 2 recheck |

`AdapterRegistry` (`adapters/registry.py`) registers `BaseAdapter` instances with a `TransportPolicy` (`timeout_sec=10.0`, `require_tls=True`, `allow_implicit_retries=False`, `allow_redirects=False`) validated against each manifest — rejecting implicit transport retries or redirects on non-idempotent/single-attempt endpoints.

### 4.4 Security, Key Revocation & Clock Authority
- **Pluggable Signing (`core/security.py`):** Implement `EvidenceSigner` (`algorithm`, `has_key`, `sign`, `verify`) to plug in AWS KMS, GCP KMS, HSMs, or Ed25519/ECDSA without modifying core logic.
- **Durable Key Revocation:** Calling `coord.revoke_signing_key(participant_id, key_id, reason)` marks `(participant_id, key_id)` as `REVOKED` in `trust_keys` and atomically bumps `trust_registry_epoch`, invalidating both future evidence signed by that key and any unclaimed outbox rows carrying the old epoch.
- **Fail-Closed Clocks (`core/clock.py`):** `SimulationClock` drives deterministic tests and offline scenarios; `MonotonicClockAuthority` anchors deadlines in `time.monotonic()` and fails closed (`CLOCK_UNCERTAINTY_FAIL_CLOSED`) on monotonic regression, wall-clock rollback, or drift exceeding `max_wall_drift_sec`.

### 4.5 Observability & Structured Logging (`core/observability.py`)
Wire any metrics backend (Prometheus, OpenTelemetry, StatsD, Datadog) by implementing the `TelemetrySink` protocol (`increment`, `observe`, `gauge`, `emit_event`). `CoordinatorLedger` wraps every sink in `SafeTelemetrySink` so exporter exceptions never abort transactional control-plane paths.

- **Built-in Sinks:** `NoOpTelemetrySink` (default zero-overhead), `InMemoryTelemetrySink` (bounded, thread-safe diagnostics/testing), `SafeTelemetrySink` (fail-safe decorator).
- **Redacted JSON Logging:** `emit_structured_log()` emits single-line JSON and automatically redacts keys matching `secret`, `credential`, `password`, `signature`, `authorization`, `api_key`, or `private_key` via `sanitize_log_fields()`.
- **Standardized Metric Identifiers (14):**
  - Gate 1 & Gate 2: `rollback_control.gate1.decisions`, `rollback_control.gate1.latency_ms`, `rollback_control.gate2.decisions`, `rollback_control.gate2.latency_ms`, `rollback_control.gate2.stale_blocked`
  - Dispatch & Retries: `rollback_control.dispatch.outcomes`, `rollback_control.retry.decisions`
  - Verification, Exposure & Trust: `rollback_control.verifier.checks`, `rollback_control.exposure.events`, `rollback_control.trust.key_revocations`
  - Obligation Aging (`coord.observe_open_obligations(tenant_id, exec_id)`): `rollback_control.obligations.open_count`, `rollback_control.obligations.max_open_age`, `rollback_control.obligations.open_age`
  - Storage Contention: `rollback_control.storage.busy_retries`

---

## 5. Enterprise Adoption, Financial Rules & Operational Runbook

### 5.1 Six-Phase Adoption Roadmap

| Phase | Goal | Key Activities |
| :---: | :--- | :--- |
| **1. Local Evaluation** | Validate invariants offline (~15 min) | Run `rollback-control doctor`, scenarios `S01`/`S02`/`S14`/`S24` with custom JSON configs and `--db`, and `verify --suite all`. |
| **2. Workflow Mapping** | Capture real API limits | Author capability manifests in `adapters/manifests.py` (retention windows, query authority, `If-Match`, validity modes) and define the revocation boundary. |
| **3. Historical Replay** | Zero-risk divergence audit | Replay sanitized production traces through `CoordinatorLedger` offline to quantify duplicate refunds, lost updates, and ghost notices prevented. |
| **4. Shadow Operation** | Live observation, no writes | Consume live events passively with external dispatches disabled; inspect Gate 1 rejections, `STALE_BLOCKED` rates, and withheld retries with finance/ops. |
| **5. Controlled Pilot** | Scoped live rollout (1–5%) | Wire PostgreSQL `StorageBackend`, KMS `EvidenceSigner`, `MonotonicClockAuthority`, explicit `gateway_credentials`, `TelemetrySink`, and ops runbooks for `UNKNOWN` / `CONFLICT_BLOCKED`. |
| **6. Broader Deployment** | Full SLA operation | Expand cohort coverage once reconciliation latency, stale-suppression rates, and obligation-age alerts meet targets. |

### 5.2 Financial Accounting Principles
1. **Integer Minor Units:** Store monetary values as 64-bit integers (e.g., `$400.00` $\rightarrow$ `40000` cents; `CreditExposureManager` and `config.py` strictly reject booleans and floats). *(Offline mock configs use readable integer currency units such as `400` or `750`.)*
2. **Explicit Scope Isolation:** Every exposure ledger row and evidence lot enforces `(tenant_id, resource_id, currency, destination_scope)`; currencies are never mixed implicitly.
3. **Conserved Capacity, Idempotent Confirmations & Reversal Safety:** `refund_pending + processor_refund_confirmed + policy_counted_issuer_exposure <= max_allowable_credit`. Pending reservations convert to confirmed allocations via idempotent `(tenant_id, processor_refund_id)` receipt tracking in `processor_refund_confirmations` (so repeated confirmations across retries or restarts never double-count), definitive non-2xx rejections atomically release `refund_pending` and reserved `lot_allocations`, and post-hoc capacity reductions (`record_reversal_or_shortfall`) or `REVERSED` lots set `shortfall_conflict` / bump revisions to block further claims.
4. **Finality Separation:** Processor `SUCCEEDED` + ARN confirms processor submission only; resolving `CUSTOMER_CREDIT` requires verified `FINAL` issuer-posting evidence (`VERIFIER_ISSUER_POSTING_FINAL`).

### 5.3 Safe Shutdown & Software Rollback Rules
- **Graceful Shutdown:** Send `SIGTERM` $\rightarrow$ stop issuing tokens and accepting Gate 1 calls $\rightarrow$ let in-flight `CLAIMED`/`DISPATCHED_PENDING` dispatches settle or record `UNKNOWN` $\rightarrow$ close `StorageBackend` cleanly.
- **Never Truncate Coordination State:** Downgrading binaries must never delete rows from `outbox`, `consumed_tokens`, `inverse_plans`, `effect_evidence`, `credit_exposure_ledger`, `processor_refund_confirmations`, `evidence_lots`, `lot_allocations`, `verifier_watermarks`, or `trust_keys`.
- **Never Mint New Occurrences for `UNKNOWN` Effects:** Retry only via `RetryController.dispatch_automatic_retry()` with the exact stored `occurrence_id` and idempotency key inside $E_{\min}$, or reconcile via `reconcile_uncertain_occurrence()`.
- **Audit Open Obligations Before Resuming:** Query `obligations WHERE state IN ('CONFLICT_BLOCKED', 'OPEN', 'ACTIVE')` and verify accountable ops tickets exist before re-enabling automated workers.

---

## 6. Verification, Ablations & Research Reproduction

All scenarios, benchmarks, ablations, and automated tests execute deterministically using only the Python standard library (zero RNG in package suites; legacy root simulation scripts `synthetic_simulation.py`, `deep_rollback_scenarios.py`, and `generate_mathematical_model_dataset.py` use fixed `SEED = 20261028`).

### Evaluator Oracle Isolation
Rigorous verification requires strict isolation between the **decision controller** (`CoordinatorLedger`) and the **physical participant oracle** (`SimulatorGroundTruth` in `simulation/ground_truth.py`). The controller has zero read access to hidden simulator dictionaries (`payments`, `host_accounts`, `processor_idempotency_cache`, `work_items`, `delivered_notifications`) and decides strictly from durable storage and authenticated inputs. Invariants are asserted against `SimulatorGroundTruth` only *after* controller decisions complete.

### Automated Verification Suites & Empirical Results

Run the full verification and test suites (see [Running Scenarios & Dynamic Inputs](RUNNING_SCENARIOS.md#7-running-verification-suites-examples-tests--static-checks) for PowerShell/wheel commands):

```bash
rollback-control verify --suite all   # Acceptance (5/5 + 3 governance gates) + 5 ablations + 5 baseline comparisons
python tests/run_tests.py             # 121 automated tests across 17 modules (stdlib unittest)
```

**5-Factor Dynamic Ablation & Baseline Matrix (`benchmarks/ablations.py`, `benchmarks/comparison.py`):**

| Ablation ID | Control Mechanism Tested | Disabled / Conventional Condition | Fault Injected | `rollback_control` Result | Conventional Failure |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **ABL-01** | Stable Logical Occurrence Key | `key_by_token=True` | Worker crashes after dispatch; restarts with fresh token | Reuses occurrence row (`EXISTING_REUSED`); 1 refund ($400) | Duplicate row; 2 refunds ($800 debited) |
| **ABL-02** | Gate 2 Revision & Obligation Guards | `disable_gate2_guards=True` | Manual recovery resolves obligation during queue delay | `STALE_BLOCKED`; 0 ghost notices sent | Bypassed recheck; 1 stale notice sent |
| **ABL-03** | Deduplication Acceptance-Interval Contract | Blind retry past retention window | 5s latency pushes arrival to $t=63\text{s}$ (cache expired at $t=61\text{s}$) | Retry withheld; 1 refund ($400) | Blind retry executed; duplicate debit ($800) |
| **ABL-04** | Conserved-Capacity Credit Exposure Ledger | Scalar receipt matching without dispute block | Bank dispute arrives while platform refund is `UNKNOWN` | Gate 1 blocks retry; $800 overlap retained | Platform retry runs; $1,200 credited on $400 charge (300%) |
| **ABL-05** | Conditional Write (`If-Match`) & Inverse Plan | `host_ledger_blind_restore(...)` | Intervening -$50 cleaning fee (`v8 -> v9`) | `412` preserves fee; $950 after manual recovery | Blind restore overwrites to $1,000 ($50 lost update) |

*(Baseline comparison summary in `runs/baseline_comparison.json`: 5/5 invariants preserved — 0 duplicate remote effects, 0 stale dispatches, 0 lost updates vs. 5/5 defects in the conventional baseline.)*
