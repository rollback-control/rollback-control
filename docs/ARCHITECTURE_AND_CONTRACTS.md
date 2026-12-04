# Architecture and Interface Contracts

This document formalizes the system architecture, mathematical models, interface contracts, capability manifests, and boundary guarantees of `rollback_control`.

---

## 1. Core Architecture & Component Decoupling

`rollback_control` is architected as a zero-dependency embeddable Python library decoupled from external queue brokers, payment providers, and web frameworks, backed by transactional SQLite persistence (`SQLiteStorageEngine`) with matching PostgreSQL 15+ DDL definitions (`storage/schema.py`).

```mermaid
flowchart TD
    subgraph CompilePlane["Compilation, Verification & Token Issuance"]
        WC["WorkflowCompiler.compile()<br/>Graph + Policy + 6 Capability Manifests<br/>-> compiled_plans & scoped obligations"]
        EV["EvidenceVerifierRegistry & verify_and_qualify_repair()<br/>HMAC-SHA256 Signed Evidence + Finite Predicate Tree<br/>-> Atomic TX: effect_evidence + edge_satisfaction_links<br/>+ retained original obligation + auth_revision++"]
        TK["issue_authorization_token()<br/>HMAC-SHA256 Digest-Bound Single-Use Token<br/>Bound to occurrence, params, recipient, 7 revisions & witness-capped expiry"]
    end

    subgraph ExecutionPlane["Execution & Boundary Control (SQLite BEGIN IMMEDIATE)"]
        G1["Gate 1: Atomic Authorization (gate1_authorize)<br/>• HMAC Token Digest, Signature & Exact Bindings<br/>• Manifest, Operation Allowlist & Validity Mode<br/>• Anti-Smuggling Templates & Deterministic Rendering<br/>• 7-Field Revision Vector & Single-Use Token Check<br/>• Policy-Designated Obligations, Links, Dispute Credit Blocks,<br/>  Credit Exposure Cap & Evidence Lots<br/>• Stable Occurrence Key: (tenant_id, execution_id, occurrence_id)"]
        OB[("Durable Relational Outbox (outbox)<br/>• PK: (tenant_id, execution_id, occurrence_id)<br/>• Immutable rendered_bytes & request_digest (trigger)<br/>• 8-Field AuthorizationGuard + Witness-Capped Deadline<br/>• 4 Orthogonal States: dispatch, remote_effect, recovery, outcome")]
        G2["Gate 2: Guarded Dispatch-Claim (gate2_claim)<br/>• Require UNCLAIMED & Monotonic Clock Deadline<br/>• Full 7-Field Revision Vector Fence<br/>• Satisfaction Link, Obligation, Exposure Cap & FINAL Lot Check<br/>• CAS UNCLAIMED -> CLAIMED or STALE_BLOCKED (releases reservations)"]
        GW["CredentialHoldingGateway (submit_claimed_outbox_record)<br/>• Holds Participant Credentials Outside Proposing Boundary<br/>• Records DISPATCHED_PENDING Before Wire Send<br/>• Transmits ONLY Committed Immutable rendered_bytes"]
    end

    subgraph Adapters["Provider Adapters (authorize_gateway_call) & Declared Manifests"]
        A1["StripeProcessorAdapter (processor_pay_v1)<br/>60s Idempotency Window & Acceptance Deadline"]
        A2["HostLedgerAdapter (service_host_ledger_v2)<br/>If-Match Conditional Write & Pre-Dispatch Inverse Plans"]
        A3["WorkItemAdapter (service_work_item_v1)<br/>Receipt-Only Accountable Handoff Tickets"]
        A4["NotificationGatewayAdapter (service_notification_v1)<br/>Non-Idempotent Constrained Templates"]
        M5["Declared Verification Manifests:<br/>issuer_posting_authority (service_issuer_posting_v1)<br/>native_fenced_inventory_service (service_native_fenced_v1)"]
    end

    WC --> EV --> TK --> G1
    G1 --> OB
    OB --> G2
    G2 -- CLAIMED --> GW
    GW --> A1 & A2 & A3 & A4
    M5 -. "Registered Verifiers & Temporal Closure" .-> EV
```

---

## 2. Mathematical Formalization & Monotonic Revision Vectors

Let execution instance $E$ be defined by the tuple:
$$E = \langle \tau, \xi, \mathbf{R}, \mathcal{O}, \mathcal{S}, \mathcal{P}, \mathcal{E}, \mathcal{B} \rangle$$
Where:
- $\tau \in \mathcal{T}$: Tenant identifier.
- $\xi \in \Xi$: Unique execution instance identifier.
- $\mathbf{R} = \langle r_{\text{auth}}, r_{\text{ev}}, r_{\text{graph}}, \epsilon_{\text{trust}}, r_{\text{ver}}, r_{\text{pol}}, r_{\text{man}} \rangle$: **7-component monotonic revision vector** ($\in \mathbb{N}_{\ge 1}$, strictly non-decreasing), split into:
  - **Per-execution revisions** (stored in `executions`, isolated per $(\tau, \xi)$): `auth_revision` ($r_{\text{auth}}$), `evidence_revision` ($r_{\text{ev}}$), `graph_revision` ($r_{\text{graph}}$), alongside `owner_epoch` for coordinator fencing.
  - **Shared registry revisions** (stored in `registry_state`): `trust_registry_epoch` ($\epsilon_{\text{trust}}$), `verifier_revision` ($r_{\text{ver}}$), `policy_revision` ($r_{\text{pol}}$), `manifest_revision` ($r_{\text{man}}$).
  - Outbox rows persist an **8-field `AuthorizationGuard`** combining $\mathbf{R}$ with `exposure_rev` from `credit_exposure_ledger`.
- $\mathcal{O}$: Set of typed obligations (`ORIGINAL_EFFECT`, `DEPENDENCY_OBLIGATION`, `DISPUTE_RECONCILIATION`, `HOST_RECOVERY`, `CUSTOMER_CREDIT`).
- $\mathcal{S}$: Set of scoped edge satisfaction links (`edge_satisfaction_links`).
- $\mathcal{P}$: Sealed immutable pre-dispatch inverse plans (`inverse_plans`).
- $\mathcal{E}$: Append-only authenticated evidence records (`effect_evidence`).
- $\mathcal{B}$: Durable relational outbox (`outbox`) with four orthogonal state axes per row: `dispatch_state`, `remote_effect_state`, `recovery_state`, and `outcome_state`.

### Workflow Compilation & Finite Predicate Verification
Before authorization, `WorkflowCompiler.compile()` compiles a workflow graph, versioned policy, and capability manifests into:
- Per-successor `DependencyObligationRecord` entries (with `accepted_alternatives`, `required_operation`, `required_template_id`, `required_status_code`, and compiler-derived logical occurrence ID `derive_logical_occurrence_id`).
- A separately stored original-effect `ObligationRecord` sharing the canonical subject-set snapshot (`compute_subject_set_digest`).
- Scoped `AlternativeRecord` definitions. Obligations lacking a manifest-supported verifier are persisted as `CONFLICT_BLOCKED`, and `PARTICIPANT_GUARDED` is rejected at compile time if the participant manifest lacks conditional-write or acceptance-deadline enforcement.

`EvidenceVerifierRegistry.verify_evidence()` selects a registered verifier strictly supported by the participant's manifest and verifies:
1. HMAC-SHA256 cryptographic signature against a manifest-registered key (`key_id`).
2. Manifest-declared `identity_and_scope_binding` (or per-verifier `verifier_identity_bindings`) fields.
3. Freshness bounds (`current_time < valid_until`, `max_age_sec`, `requires_finality`, `allowed_statuses`, `requires_exact_version`).
4. Temporal closure for original-effect / restoration predicates (rejecting local timeouts or resource absence alone; requiring participant closure such as `native_rejection_tombstone`, `if_match_version_verified`, `participant_deadline_closed`, or `bank_settlement_final`).
5. Finite predicate expression tree evaluation (`evaluate_predicate_tree`) supporting boolean `AND`/`OR` over `TYPED_EQUALITY`, `ENUMERATED_MEMBERSHIP`, and `ALL_SUBJECTS_MATCH` (rejecting empty subject sets, partial witnesses, and paginated/incomplete snapshots).

### Gate 1: Atomic Authorization Contract
An authorization request is submitted via `CredentialHoldingGateway.authorize(...)` (delegating to `CoordinatorLedger.gate1_authorize(...)`) with a signed token $T$, logical occurrence identity $\omega$, participant $P$, operation $\pi$, parameters $\Theta$, validity mode $\mu$, deadline $d$, and optional edge/obligation/recipient bindings:
$$\text{Gate1}(T, \omega, P, \pi, \Theta, \mu, d) \rightarrow \text{Success}(\beta) \mid \text{Reject}(\epsilon)$$

**Invariants Enforced by Gate 1 (`gate1_authorize` + single SQLite `BEGIN IMMEDIATE` `atomic_gate1_transaction`):**
1. **Digest-Bound HMAC Token & Expiry:** Recomputes `canonical_digest` and verifies HMAC-SHA256 `signature` (`INVALID_OR_UNSIGNED_TOKEN`, `TOKEN_DIGEST_MISMATCH`, `TOKEN_SIGNATURE_INVALID`); enforces exact match on `tenant_id`, `execution_id`, `occurrence_id`, `participant_id`, `operation`, `request_constraints`, `required_edge_id`, `blocking_obligation_id`, and `recipient`; requires $t_{\text{now}} < T.\text{expiry}$ and caps `dispatch_deadline = min(d, T.expiry)`.
2. **Manifest, Operation & Validity Mode:** Validates $P$ against `API_MANIFESTS`, verifies $\pi \in \text{supported\_operations}(P)$ and $\mu \in \text{supported\_validity\_modes}(P)$. For `PARTICIPANT_GUARDED`, binds `participant_condition` (`if_match_version` and/or `acceptance_deadline`) into the rendered request envelope.
3. **Anti-Smuggling Template Validation & Deterministic Rendering:** For notifications (`service_notification_v1`), validates $\Theta$ against `APPROVED_TEMPLATES` (`validate_template_payload`): rejects unknown templates, missing required fields, unapproved fields (`TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD`), unauthorized status codes, invalid identifiers (`SAFE_IDENTIFIER_PATTERN`), and forbidden completion phrasing inside pending-template slots (`FORBIDDEN_COMPLETION_PATTERNS`), plus compiled dependency constraints (`required_operation`, `required_template_id`, `required_status_code`). Deterministically renders immutable `rendered_bytes` and SHA-256 `request_digest`.
4. **Authoritative 7-Field Revision Check:** Inside the SQLite `BEGIN IMMEDIATE` transaction, checks every component of $T.\mathbf{R}$ against current `executions` and `registry_state` (`TRUST_REGISTRY_EPOCH_MISMATCH`, `TOKEN_AUTH_REVISION_MISMATCH`, `TOKEN_EVIDENCE_REVISION_MISMATCH`, `TOKEN_VERIFIER_REVISION_MISMATCH`, `TOKEN_GRAPH_REVISION_MISMATCH`, `TOKEN_POLICY_REVISION_MISMATCH`, `TOKEN_MANIFEST_REVISION_MISMATCH`).
5. **Single-Use Token & Stable Logical Occurrence Constraint:** Rejects replayed tokens via `consumed_tokens` (`TOKEN_ALREADY_CONSUMED`). Looks up primary key $(\tau, \xi, \omega)$ in `outbox`:
   - If an existing row matches `request_digest` and `participant_id`, consumes $T_{\text{id}}$ and returns `EXISTING_REUSED` (idempotent restart survival).
   - If the digest or participant differs, rolls back and rejects with `BINDING_CONFLICT`.
6. **Obligations, Satisfaction Links & Conserved-Capacity Credit Admission:**
   - Completion intents (`is_completion_intent`) and unlinked guarded non-notification successors fail closed (`OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED` / `BLOCKED_BY_ORIGINAL_OBLIGATION`) unless every policy-designated blocking residual obligation (`blocking_obligation_id`, supporting comma-separated IDs per `[0041]`/`[0102]`, defaulting to `HOST_RECOVERY_OBLIGATION` and remaining non-dependency/non-dispute obligations when omitted) is `RESOLVED`. Thus `DISPUTE_RECONCILIATION` (`DISPUTE_MUTUAL_EXCLUSION`) blocks additional coordinator-mediated credit actions without blocking a receipt-confirmed completion notice once `PAYMENT_REFUND_OBLIGATION` is resolved by verified `FINAL` issuer posting (FIG. 8 `831`/`840`/`860`), and independent `HOST_RECOVERY` (`850`) may remain `OPEN` unless explicitly designated.
   - Pending notifications require an unexpired `edge_satisfaction_links` row matching verified `ticket_id`, `assigned_owner`, `subject_set_digest`, and compiled constraints, with the original obligation still unresolved (`ORIGINAL_OBLIGATION_ALREADY_RESOLVED` otherwise); `dispatch_deadline` is further capped to `link.valid_until`.
   - Financial refunds (`processor_pay_v1` / `refund`) check active `DISPUTE_RECONCILIATION` blocks, validate `tenant_id` / `currency` / `destination_scope` and reserve capacity in `credit_exposure_ledger`, and allocate against `FINAL` `evidence_lots` (`lot_allocations`) atomically in the same transaction.
7. **Immutable Persistence:** Inserts the `outbox` row (protected by SQLite trigger `outbox_immutable_request`) and `consumed_tokens` record atomically, returning `NEW_CREATED`.

### Gate 2: Guarded Dispatch-Claim Contract
Before `CredentialHoldingGateway` transmits a queued outbox entry $\beta$ over the wire, Gate 2 executes a single `BEGIN IMMEDIATE` transaction (`atomic_gate2_claim`):
$$\text{Gate2}(\tau, \xi, \omega) \rightarrow \text{Claimed}(\beta) \mid \text{StaleBlocked}(\epsilon)$$

**Invariants Enforced by Gate 2:**
1. **Unclaimed Precondition:** Requires `dispatch_state == 'UNCLAIMED'` (`ROW_NOT_UNCLAIMED`).
2. **Monotonic Clock Check:** If $t_{\text{now}} \ge \beta.\text{dispatch\_deadline}$, transitions `UNCLAIMED -> STALE_BLOCKED` and rejects with `DEADLINE_EXPIRED`.
3. **7-Field Revision Vector Fence:** If any component of $\beta.\mathbf{R}$ differs from current `executions` / `registry_state`, transitions to `STALE_BLOCKED` and rejects with `REVISION_GUARD_FAILED`.
4. **Satisfaction Link Validity:** If `required_edge_id` is set and the link is missing or expired (`valid_until <= sim_time`), transitions to `STALE_BLOCKED` (`SATISFACTION_LINK_INVALIDATED`).
5. **Continuing Obligation, Exposure & Evidence-Lot Permission:**
   - Financial refunds recheck active dispute obligations, `dispute_reconciliation_open` / `shortfall_conflict`, credit cap (`refund_pending + processor_refund_confirmed + policy_counted_issuer_exposure <= max_allowable_credit`), and `RESERVED` allocation against a `FINAL` evidence lot (`EVIDENCE_LOT_ALLOCATION_INVALID`).
   - Completion intents recheck that all policy-designated blocking residual obligation(s) (`blocking_obligation_id`, or `HOST_RECOVERY_OBLIGATION` plus remaining non-dependency/non-dispute obligations when omitted) remain `RESOLVED` (`COMPLETION_INVALIDATED_BEFORE_CLAIM`).
   - Pending notifications recheck that the blocking obligation has not transitioned to `RESOLVED` (`OBLIGATION_STATE_CHANGED_STALE_BLOCKED`).
6. **Atomic Claim vs. Reservation Release:**
   - On pass: conditional CAS `UNCLAIMED -> CLAIMED`, incrementing `claim_generation` and recording `claimed_at`, `checked_at`, and `checked_revisions`.
   - On failure (`STALE_BLOCKED`): atomically releases any `RESERVED` `lot_allocations` (`state = 'RELEASED'`) and returns the blocked refund's `refund_pending` reservation in `credit_exposure_ledger` inside the same transaction.

---

## 3. Retained Obligations, Pre-Dispatch Inverse Plans & Edge Satisfaction Links

Traditional distributed systems conflate user-facing communication with substantive recovery or financial settlement. `rollback_control` separates them cleanly:

- **Immutable Pre-Dispatch Inverse Plans (`PreDispatchInversePlan`):** Created and sealed in `inverse_plans` (protected by SQLite trigger `inverse_plans_immutable`) *before* forward dispatch. Post-effect version evidence is appended separately to `effect_evidence` referencing `plan_digest_ref`.
- **Conditional Compensation & Retained Conflict:** `execute_conditional_compensation()` reads the sealed plan and forward-effect evidence from SQLite, records `recovery_state = INVERSE_PENDING`, and issues a conditional inverse (`If-Match`). On `412 Precondition Failed`, it marks `recovery_state = CONFLICT`, retains the original-effect obligation (e.g., `HOST_RECOVERY_OBLIGATION`) in `CONFLICT_BLOCKED`, and advances `auth_revision`. On timeout/5xx, it records `recovery_state = INVERSE_UNKNOWN` without erasing `EFFECT_CONFIRMED` or resolving the obligation.
- **Scoped Edge Satisfaction Links:** After `EvidenceVerifierRegistry` verifies HMAC-signed repair evidence (e.g., `ticket_001` via `VERIFIER_WORK_ITEM_HANDOFF`), `verify_and_qualify_repair()` runs `atomic_qualify_satisfaction_link` to persist `effect_evidence`, commit the `edge_satisfaction_links` row, retain the original-effect obligation as unresolved, and advance `auth_revision` and `evidence_revision` atomically.
- **Constrained Templates & Verified Resolution:** The four approved templates in `core/predicates.py` are `TPL_HOST_ADJUSTMENT_PENDING_V1`, `TPL_REASSIGNMENT_PENDING_V1`, `TPL_REFUND_INVESTIGATION_PENDING_V1`, and `TPL_COMPLETION_NOTICE_V1`. Direct unverified `RESOLVED` transitions via `register_obligation()` are rejected for `ORIGINAL_EFFECT`, `HOST_RECOVERY`, and `CUSTOMER_CREDIT` (`UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED`); resolution requires `resolve_original_obligation()` or `verify_and_resolve_customer_credit()` with manifest-selected verifier proof and temporal closure.

---

## 4. Provider Capability Manifests, Gateway Enforcement & Revocation Boundaries

`src/rollback_control/adapters/manifests.py` declares **6 provider capability manifests** (`API_MANIFESTS`):

1. `stripe_like_payment_processor` (`processor_pay_v1`) — `PARTICIPANT_GUARDED`, 60s idempotency window, acceptance deadline enforcement, verifiers `VERIFIER_PROCESSOR_REFUND_STATUS` & `VERIFIER_DISPUTE_WEBHOOK`.
2. `issuer_posting_authority` (`service_issuer_posting_v1`) — `PARTICIPANT_GUARDED`, `FINAL` bank-settlement finality, verifier `VERIFIER_ISSUER_POSTING_FINAL`.
3. `host_ledger_service` (`service_host_ledger_v2`) — `PARTICIPANT_GUARDED`, `If-Match` version fencing, verifiers `VERIFIER_VERSIONED_RESOURCE` & `VERIFIER_HOST_RECOVERY`.
4. `native_fenced_inventory_service` (`service_native_fenced_v1`) — `PARTICIPANT_GUARDED`, epoch fencing & rejection tombstones, verifiers `VERIFIER_NATIVE_FENCE_CLOSURE` & `VERIFIER_RESOURCE_REASSIGNMENT`.
5. `jira_like_work_item_service` (`service_work_item_v1`) — `SNAPSHOT_ONLY` (also supports `DISPATCH_GUARDED`), receipt-only assignment handoffs, verifier `VERIFIER_WORK_ITEM_HANDOFF`.
6. `notification_gateway` (`service_notification_v1`) — `DISPATCH_GUARDED` (also supports `SNAPSHOT_ONLY`), non-idempotent communication without authoritative lookup, verifier `VERIFIER_NOTIFICATION_RECEIPT`.

Example manifest structure from `src/rollback_control/adapters/manifests.py`:

```python
API_MANIFESTS = {
    "stripe_like_payment_processor": {
        "participant_id": "processor_pay_v1",
        "api_version": "2026-10-15",
        "operation_version": "2026-10-15.v1",
        "effect_type": "FINANCIAL_SETTLEMENT",
        "evidence_authority": "PROCESSOR_AUTHORITY_STRIPE_V1",
        "identity_and_scope_binding": ["tenant_id", "payment_id", "amount", "currency"],
        "freshness_condition": {"max_age_sec": 300, "requires_monotonic_sequence": True},
        "temporal_closure_capability": "ACCEPTANCE_DEADLINE_AND_QUERY_BOUND",
        "supported_verifiers": ["VERIFIER_PROCESSOR_REFUND_STATUS", "VERIFIER_DISPUTE_WEBHOOK"],
        "supported_operations": ["refund", "query_refund"],
        "registered_keys": ["key_processor_pay_v1"],
        "capabilities": {
            "supports_idempotency_keys": True,
            "idempotency_retention_sec": 60,
            "includes_retention_endpoint": False,
            "supports_authoritative_status_query": True,
            "supports_authoritative_query": True,
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "enforces_acceptance_deadline": True,
            "supports_conditional_write": True,
            "supports_temporal_closure": True,
        },
    },
    "host_ledger_service": {
        "participant_id": "service_host_ledger_v2",
        "api_version": "2026-09-01",
        "operation_version": "2026-09-01.v2",
        "effect_type": "VERSIONED_RESOURCE",
        "evidence_authority": "HOST_LEDGER_VERSION_AUTHORITY_V2",
        "identity_and_scope_binding": ["tenant_id", "subject_set_digest", "resource_version"],
        "freshness_condition": {"max_age_sec": 120, "requires_exact_version": True},
        "temporal_closure_capability": "IF_MATCH_VERSION_FENCE",
        "supported_verifiers": ["VERIFIER_VERSIONED_RESOURCE", "VERIFIER_HOST_RECOVERY"],
        "supported_operations": ["conditional_update", "inverse_update"],
        "registered_keys": ["key_host_ledger_v2"],
        "capabilities": {
            "supports_conditional_write": True,
            "conditional_header": "If-Match",
            "version_field": "resource_version",
            "supports_authoritative_query": True,
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "enforces_acceptance_deadline": True,
            "supports_temporal_closure": True,
        },
    },
}
```

### Credential-Holding Gateway & The Revocation Boundary
All four runtime adapter classes (`StripeProcessorAdapter`, `HostLedgerAdapter`, `WorkItemAdapter`, `NotificationGatewayAdapter`) enforce `authorize_gateway_call()` (`adapters/base.py`), requiring a valid `CredentialHoldingGateway` credential and a committed `CLAIMED` outbox row, and executing strictly from the committed immutable `rendered_bytes` rather than mutable caller parameters.

Once an external request crosses the wire boundary:
1. `CredentialHoldingGateway.submit_claimed_outbox_record()` durably records `dispatch_state = DISPATCHED_PENDING` *before* transmission. Revocation is impossible if the remote endpoint has already processed the request.
2. On transport timeout or 5xx error, `record_operation_timeout_unknown()` records `outcome_state = UNKNOWN` alongside `remote_effect_state = UNKNOWN` (or `recovery_state = INVERSE_UNKNOWN` for compensation). The gateway refuses to re-submit an `UNKNOWN` occurrence directly.
3. The coordinator never allocates a fresh `occurrence_id` to retry an `UNKNOWN` outcome. Automatic retries (`dispatch_automatic_retry`) reuse the exact stored action, immutable payload, and idempotency key only when `evaluate_retry_acceptance_interval()` proves arrival within the conservative deduplication expiry $E_{\min} = t_0 + L / (1 + \rho)$ (`PROVEN_ACCEPTANCE_BOUND`) or binds a participant-enforced acceptance deadline (`PARTICIPANT_ENFORCED_DEADLINE`), with unchanged revisions, unexpired `dispatch_deadline`, and no active `DISPUTE_RECONCILIATION` block. Otherwise retry is `WITHHELD` and reconciliation proceeds via `reconcile_uncertain_occurrence()` (authoritative query without creating a replacement effect).
