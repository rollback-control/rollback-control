"""
Relational Database Schemas for SQLite, PostgreSQL 15+, and MySQL 8.0+ (InnoDB).
Satisfies Patent R7 [0045], [0058], [0101]–[0109], Claims 1(a)–(g), 6, 10, 12, 14, 15, 17, 18, 19, 20,
plus durable scenario/playbook audit trace persistence (`run_traces`).
"""

SQLITE_DDL = """
-- Shared Authoritative Registry State Table (Claim 6, 18, [0045])
CREATE TABLE IF NOT EXISTS registry_state (
    registry_key TEXT PRIMARY KEY,
    auth_revision INTEGER NOT NULL DEFAULT 1,
    evidence_revision INTEGER NOT NULL DEFAULT 1,
    trust_registry_epoch INTEGER NOT NULL DEFAULT 1,
    verifier_revision INTEGER NOT NULL DEFAULT 1,
    policy_revision INTEGER NOT NULL DEFAULT 1,
    manifest_revision INTEGER NOT NULL DEFAULT 1,
    graph_revision INTEGER NOT NULL DEFAULT 1,
    owner_epoch INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL DEFAULT 0
);

-- Executions Table (Claim 1, [0022], [0101])
CREATE TABLE IF NOT EXISTS executions (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    graph_revision INTEGER NOT NULL DEFAULT 1,
    policy_revision INTEGER NOT NULL DEFAULT 1,
    manifest_revision INTEGER NOT NULL DEFAULT 1,
    verifier_revision INTEGER NOT NULL DEFAULT 1,
    auth_revision INTEGER NOT NULL DEFAULT 1,
    evidence_revision INTEGER NOT NULL DEFAULT 1,
    trust_epoch INTEGER NOT NULL DEFAULT 1,
    owner_epoch INTEGER NOT NULL DEFAULT 1,
    decision TEXT NOT NULL DEFAULT 'UNSET',
    confirmation_status TEXT NOT NULL DEFAULT 'UNCONFIRMED',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id)
);

-- Obligations Table (Original-effect, dependency, reconciliation, customer-credit obligations)
CREATE TABLE IF NOT EXISTS obligations (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    obligation_type TEXT NOT NULL,
    subject_scope TEXT NOT NULL, -- JSON
    subject_set_digest TEXT NOT NULL DEFAULT '',
    predecessor_id TEXT NOT NULL DEFAULT '',
    successor_id TEXT NOT NULL DEFAULT '',
    predicate_name TEXT NOT NULL,
    state TEXT NOT NULL, -- OPEN, RESOLVED, CONFLICT_BLOCKED, SUPERSEDED
    resolution_verifier TEXT NOT NULL,
    accepted_alternatives TEXT NOT NULL DEFAULT '[]', -- JSON
    original_obligation_id TEXT NOT NULL DEFAULT '', -- compiled original-effect obligation a dependency obligation is tied to
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id, obligation_id)
);

-- Compiled Plans Table (Claim 1(a), [0039])
CREATE TABLE IF NOT EXISTS compiled_plans (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    graph_revision INTEGER NOT NULL,
    policy_revision INTEGER NOT NULL,
    manifest_revision INTEGER NOT NULL,
    compilation_digest TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id, graph_revision)
);

-- Edge Satisfaction Links Table (Claim 1(c), [0037], [0101])
CREATE TABLE IF NOT EXISTS edge_satisfaction_links (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    successor_occurrence_id TEXT NOT NULL,
    edge_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL DEFAULT '',
    alternative_id TEXT NOT NULL,
    original_obligation_id TEXT NOT NULL,
    subject_digest TEXT NOT NULL,
    subject_scope TEXT NOT NULL DEFAULT '{}', -- JSON
    repair_operation_id TEXT NOT NULL DEFAULT '',
    evidence_ids TEXT NOT NULL, -- JSON
    ticket_id TEXT NOT NULL DEFAULT '',
    assigned_owner TEXT NOT NULL DEFAULT '',
    verification_revision INTEGER NOT NULL,
    valid_until INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id, successor_occurrence_id, edge_id)
);

-- Immutable Pre-Dispatch Inverse Plans Table (Claim 12, [0058])
CREATE TABLE IF NOT EXISTS inverse_plans (
    plan_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    stable_operation_id TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    prestate_version INTEGER NOT NULL,
    prestate_values TEXT NOT NULL, -- JSON
    operation_semantics TEXT NOT NULL,
    forward_request_digest TEXT NOT NULL,
    inverse_template TEXT NOT NULL, -- JSON
    plan_digest TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

-- Append-Only Effect Evidence Table (Claim 1(b), 12, [0046], [0058])
CREATE TABLE IF NOT EXISTS effect_evidence (
    evidence_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    stable_operation_id TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    effect_or_outcome TEXT NOT NULL,
    resource_scope TEXT NOT NULL, -- JSON
    subject_set_digest TEXT NOT NULL,
    resource_version INTEGER NOT NULL,
    observation_sequence INTEGER NOT NULL,
    contract_revision INTEGER NOT NULL,
    closure_data TEXT NOT NULL, -- JSON
    key_id TEXT NOT NULL,
    signature TEXT NOT NULL,
    admitted INTEGER NOT NULL DEFAULT 1,
    valid_until INTEGER NOT NULL DEFAULT 100,
    plan_digest_ref TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}', -- JSON
    observed_time INTEGER NOT NULL,
    UNIQUE (tenant_id, execution_id, observation_sequence)
);

-- Authorized Outbox Table (Stable occurrence key constraint, Claim 1(f)-(g), 17, [0102])
CREATE TABLE IF NOT EXISTS outbox (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    occurrence_id TEXT NOT NULL,
    token_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    rendered_bytes TEXT NOT NULL,
    participant_id TEXT NOT NULL,
    action_key TEXT NOT NULL,
    stable_operation_id TEXT NOT NULL DEFAULT '',
    owner_epoch INTEGER NOT NULL DEFAULT 1,
    validity_mode TEXT NOT NULL,
    dispatch_deadline INTEGER NOT NULL,
    dispatch_state TEXT NOT NULL, -- READY, UNCLAIMED, CLAIMED, DISPATCHED_PENDING, DISPATCHED, STALE_BLOCKED, UNKNOWN
    remote_effect_state TEXT NOT NULL DEFAULT 'UNEXECUTED', -- UNEXECUTED, RESERVED, EFFECT_CONFIRMED, EFFECT_RETAINED, UNKNOWN, VERIFIED_NO_EFFECT
    recovery_state TEXT NOT NULL DEFAULT 'NONE', -- NONE, FENCE_PENDING, INVERSE_PENDING, INVERSE_UNKNOWN, REPAIR_PENDING, REPAIR_UNKNOWN, VERIFIED_TERMINAL, OPEN_RESIDUAL
    outcome_state TEXT NOT NULL DEFAULT 'UNCLAIMED',
    required_edge_id TEXT,
    blocking_obligation_id TEXT,
    auth_rev INTEGER NOT NULL,
    evidence_rev INTEGER NOT NULL,
    trust_epoch INTEGER NOT NULL,
    verifier_rev INTEGER NOT NULL DEFAULT 1,
    graph_rev INTEGER NOT NULL DEFAULT 1,
    policy_rev INTEGER NOT NULL DEFAULT 1,
    manifest_rev INTEGER NOT NULL DEFAULT 1,
    exposure_rev INTEGER NOT NULL DEFAULT 1,
    claim_generation INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    checked_at INTEGER,
    checked_revisions TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    claimed_at INTEGER,
    dispatched_at INTEGER,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id)
);

-- Consumed Tokens Table (Single-use issuer+token enforcement, Claim 1(f), [0102])
CREATE TABLE IF NOT EXISTS consumed_tokens (
    issuer TEXT NOT NULL DEFAULT 'COORDINATOR_AUTHORITY',
    token_id TEXT NOT NULL,
    occurrence_id TEXT NOT NULL,
    request_digest TEXT NOT NULL DEFAULT '',
    consumed_at INTEGER NOT NULL,
    PRIMARY KEY (issuer, token_id)
);

-- Credit Exposure Ledger Table (Conserved capacity, Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS credit_exposure_ledger (
    resource_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'tenant_mkt',
    currency TEXT NOT NULL,
    destination_scope TEXT NOT NULL DEFAULT 'default_customer_dest',
    max_allowable_credit INTEGER NOT NULL,
    refund_pending INTEGER NOT NULL DEFAULT 0,
    processor_refund_confirmed INTEGER NOT NULL DEFAULT 0,
    policy_counted_issuer_exposure INTEGER NOT NULL DEFAULT 0,
    retained_overlap_exposure INTEGER NOT NULL DEFAULT 0,
    dispute_reconciliation_open INTEGER NOT NULL DEFAULT 0,
    shortfall_conflict INTEGER NOT NULL DEFAULT 0,
    processor_status TEXT NOT NULL DEFAULT 'NONE',
    trace_reference TEXT NOT NULL DEFAULT '',
    customer_credit_obligation_state TEXT NOT NULL DEFAULT 'OPEN',
    exposure_revision INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, resource_id, currency, destination_scope)
);

-- Processor Refund Confirmation Receipts Table (Idempotent first-confirmed transition, Claim 14, [0108], [0119])
CREATE TABLE IF NOT EXISTS processor_refund_confirmations (
    tenant_id TEXT NOT NULL,
    processor_refund_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    destination_scope TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    provider_status TEXT NOT NULL,
    confirmed INTEGER NOT NULL DEFAULT 0,
    trace_reference TEXT NOT NULL DEFAULT '',
    confirmed_at INTEGER,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, processor_refund_id)
);

-- Card-network trace references (e.g. the ARN) of processor refunds, each linked to one refund obligation.
-- Recorded only from signed processor evidence that matches the stored refund instruction. The primary key lets
-- one reference name only one refund; the unique key gives one processor refund only one reference of a type.
CREATE TABLE IF NOT EXISTS refund_trace_references (
    tenant_id TEXT NOT NULL,
    reference_type TEXT NOT NULL,
    reference_value TEXT NOT NULL,
    processor_refund_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    occurrence_id TEXT NOT NULL,
    source_evidence TEXT NOT NULL DEFAULT '{}',
    recorded_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, reference_type, reference_value),
    UNIQUE (tenant_id, processor_refund_id, reference_type),
    FOREIGN KEY (tenant_id, processor_refund_id)
        REFERENCES processor_refund_confirmations(tenant_id, processor_refund_id) ON DELETE RESTRICT
);

-- Held-credit review queue: one row per refund obligation whose bank credit was held or refused (short, excess,
-- ambiguous, unknown trace reference) or opened by a person when no posting arrives. `postings` keeps the
-- authenticated signed postings; a refund closes from here only by a signed reviewer decision. `follow_up`
-- keeps genuine credits that arrived after the refund was closed, until a reviewer acknowledges them.
CREATE TABLE IF NOT EXISTS held_credit_reviews (
    tenant_id TEXT NOT NULL,
    review_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    expected_amount INTEGER NOT NULL CHECK (expected_amount > 0),
    state TEXT NOT NULL DEFAULT 'OPEN', -- OPEN, APPROVED, REJECTED, CLOSED_BY_POSTING
    postings TEXT NOT NULL DEFAULT '[]',
    decision TEXT NOT NULL DEFAULT '{}',
    follow_up TEXT NOT NULL DEFAULT '[]', -- genuine credits that arrived after the refund was closed
    follow_up_state TEXT NOT NULL DEFAULT 'NONE', -- NONE, OPEN, DONE
    follow_up_decisions TEXT NOT NULL DEFAULT '[]',
    opened_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    decided_at INTEGER,
    PRIMARY KEY (tenant_id, review_id),
    UNIQUE (tenant_id, execution_id, obligation_id)
);

-- Separately Typed Dispute Exposure Estimates Table (Claim 14, [0107])
-- Stored separately from verified credit-effect lots; never satisfies a posting predicate.
CREATE TABLE IF NOT EXISTS dispute_exposure_estimates (
    tenant_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    dispute_id TEXT NOT NULL,
    amount_minor_units INTEGER NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source_authority TEXT NOT NULL DEFAULT 'PROCESSOR_DISPUTE_WEBHOOK',
    evidence_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'PROVISIONAL_EXPOSURE_ESTIMATE',
    is_verified_credit_lot INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, payment_id, dispute_id)
);

-- Consumable Evidence Lots & Allocations Tables (Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS evidence_lots (
    lot_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    source_authority TEXT NOT NULL,
    source_effect_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    subject_scope TEXT NOT NULL DEFAULT '{}',
    amount_minor_units INTEGER NOT NULL,
    source_sequence INTEGER NOT NULL DEFAULT 1,
    evidence_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'FINAL', -- PROVISIONAL, FINAL, REVERSED
    verification_revision INTEGER NOT NULL DEFAULT 1,
    lot_revision INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL,
    UNIQUE(tenant_id, source_authority, source_effect_id, currency)
);

CREATE TABLE IF NOT EXISTS lot_allocations (
    allocation_id TEXT PRIMARY KEY,
    lot_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    successor_occurrence_id TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'RESERVED', -- RESERVED, CONSUMED, RELEASED
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Event Log Table (Append-only audit trail)
CREATE TABLE IF NOT EXISTS event_log (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_time INTEGER NOT NULL,
    source TEXT NOT NULL,
    event TEXT NOT NULL,
    details TEXT NOT NULL
);

-- Durable Verifier Monotonic Watermarks Table (Claim 5, [0047])
CREATE TABLE IF NOT EXISTS verifier_watermarks (
    participant_id TEXT NOT NULL,
    subject_key TEXT NOT NULL,
    max_observation_seq INTEGER NOT NULL DEFAULT 0,
    max_owner_epoch INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, subject_key)
);

-- Trust Registry Signing Key Status & Revocation Table (Claims 6, 18, [0045])
CREATE TABLE IF NOT EXISTS trust_keys (
    participant_id TEXT NOT NULL,
    key_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE', -- ACTIVE, REVOKED
    revoked_at INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, key_id)
);

-- Durable Scenario & Playbook Run Traces Table (Audit Traceability)
CREATE TABLE IF NOT EXISTS run_traces (
    run_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    scenario_slug TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'mock',
    status TEXT NOT NULL,
    config_sha256 TEXT NOT NULL DEFAULT '',
    runtime_config_digest TEXT NOT NULL DEFAULT '',
    config_snapshot TEXT NOT NULL DEFAULT '{}', -- JSON
    provenance TEXT NOT NULL DEFAULT '{}', -- JSON
    trace_payload TEXT NOT NULL DEFAULT '{}', -- JSON
    event_log_count INTEGER NOT NULL DEFAULT 0,
    created_at_utc TEXT NOT NULL
);

-- Immutable request bytes (Claim 1(f)): the stored request, its digest and its identity can never be rewritten.
CREATE TRIGGER IF NOT EXISTS outbox_immutable_request
BEFORE UPDATE OF tenant_id, execution_id, occurrence_id, operation, participant_id, rendered_bytes, request_digest,
                 action_key, stable_operation_id, required_edge_id, blocking_obligation_id ON outbox
WHEN NEW.tenant_id IS NOT OLD.tenant_id OR NEW.execution_id IS NOT OLD.execution_id OR NEW.occurrence_id IS NOT OLD.occurrence_id
  OR NEW.operation IS NOT OLD.operation OR NEW.participant_id IS NOT OLD.participant_id
  OR NEW.rendered_bytes IS NOT OLD.rendered_bytes OR NEW.request_digest IS NOT OLD.request_digest
  OR NEW.action_key IS NOT OLD.action_key OR NEW.stable_operation_id IS NOT OLD.stable_operation_id
  OR NEW.required_edge_id IS NOT OLD.required_edge_id OR NEW.blocking_obligation_id IS NOT OLD.blocking_obligation_id
BEGIN
    SELECT RAISE(ABORT, 'OUTBOX_REQUEST_IMMUTABLE');
END;

-- Immutable pre-dispatch inverse plans (Claim 12, [0058]): sealed plans can never be rewritten from later evidence.
CREATE TRIGGER IF NOT EXISTS inverse_plans_immutable
BEFORE UPDATE ON inverse_plans
BEGIN
    SELECT RAISE(ABORT, 'INVERSE_PLAN_IMMUTABLE');
END;

-- Secondary Indexes for Hot Lookup Paths
CREATE INDEX IF NOT EXISTS idx_edge_links_lookup
    ON edge_satisfaction_links (tenant_id, execution_id, edge_id, successor_occurrence_id);
CREATE INDEX IF NOT EXISTS idx_lot_alloc_lot_state
    ON lot_allocations (lot_id, state);
CREATE INDEX IF NOT EXISTS idx_lot_alloc_occ
    ON lot_allocations (tenant_id, execution_id, successor_occurrence_id);
CREATE INDEX IF NOT EXISTS idx_outbox_part_state
    ON outbox (participant_id, dispatch_state);
CREATE INDEX IF NOT EXISTS idx_evidence_exec
    ON effect_evidence (tenant_id, execution_id);
CREATE INDEX IF NOT EXISTS idx_exposure_resource
    ON credit_exposure_ledger (resource_id, tenant_id);
CREATE INDEX IF NOT EXISTS idx_proc_refund_conf_resource
    ON processor_refund_confirmations (tenant_id, resource_id, currency, destination_scope);
CREATE INDEX IF NOT EXISTS idx_run_traces_exec
    ON run_traces (tenant_id, execution_id);
CREATE INDEX IF NOT EXISTS idx_run_traces_scenario_time
    ON run_traces (scenario_slug, created_at_utc DESC);
"""

POSTGRES_DDL = """
-- 1. Shared Authoritative Registry State Table (Claim 6, 18, [0045])
CREATE TABLE IF NOT EXISTS registry_state (
    registry_key VARCHAR(64) PRIMARY KEY,
    auth_revision INT NOT NULL DEFAULT 1,
    evidence_revision INT NOT NULL DEFAULT 1,
    trust_registry_epoch INT NOT NULL DEFAULT 1,
    verifier_revision INT NOT NULL DEFAULT 1,
    policy_revision INT NOT NULL DEFAULT 1,
    manifest_revision INT NOT NULL DEFAULT 1,
    graph_revision INT NOT NULL DEFAULT 1,
    owner_epoch INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0
);

-- 2. Executions Table (Claim 1, [0022], [0101])
CREATE TABLE IF NOT EXISTS executions (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    policy_version VARCHAR(32) NOT NULL,
    graph_revision INT NOT NULL DEFAULT 1,
    policy_revision INT NOT NULL DEFAULT 1,
    manifest_revision INT NOT NULL DEFAULT 1,
    verifier_revision INT NOT NULL DEFAULT 1,
    auth_revision INT NOT NULL DEFAULT 1,
    evidence_revision INT NOT NULL DEFAULT 1,
    trust_epoch INT NOT NULL DEFAULT 1,
    owner_epoch INT NOT NULL DEFAULT 1,
    decision VARCHAR(32) NOT NULL DEFAULT 'UNSET',
    confirmation_status VARCHAR(32) NOT NULL DEFAULT 'UNCONFIRMED',
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id)
);

-- 3. Obligations Table (Original-effect, dependency, reconciliation, customer-credit obligations)
CREATE TABLE IF NOT EXISTS obligations (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    obligation_type VARCHAR(64) NOT NULL,
    subject_scope JSONB NOT NULL,
    subject_set_digest VARCHAR(64) NOT NULL DEFAULT '',
    predecessor_id VARCHAR(128) NOT NULL DEFAULT '',
    successor_id VARCHAR(128) NOT NULL DEFAULT '',
    predicate_name VARCHAR(128) NOT NULL,
    state VARCHAR(32) NOT NULL,
    resolution_verifier VARCHAR(128) NOT NULL,
    accepted_alternatives JSONB NOT NULL DEFAULT '[]'::jsonb,
    original_obligation_id VARCHAR(128) NOT NULL DEFAULT '',
    owner_id VARCHAR(128) NOT NULL,
    version INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, obligation_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);

-- 4. Compiled Plans Table (Claim 1(a), [0039])
CREATE TABLE IF NOT EXISTS compiled_plans (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    graph_revision INT NOT NULL,
    policy_revision INT NOT NULL,
    manifest_revision INT NOT NULL,
    compilation_digest VARCHAR(64) NOT NULL,
    plan_json JSONB NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, graph_revision),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);

-- 5. Edge Satisfaction Links Table (Claim 1(c), [0037], [0101])
CREATE TABLE IF NOT EXISTS edge_satisfaction_links (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    successor_occurrence_id VARCHAR(128) NOT NULL,
    edge_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL DEFAULT '',
    alternative_id VARCHAR(128) NOT NULL,
    original_obligation_id VARCHAR(128) NOT NULL,
    subject_digest VARCHAR(64) NOT NULL,
    subject_scope JSONB NOT NULL DEFAULT '{}'::jsonb,
    repair_operation_id VARCHAR(128) NOT NULL DEFAULT '',
    evidence_ids JSONB NOT NULL,
    ticket_id VARCHAR(128) NOT NULL DEFAULT '',
    assigned_owner VARCHAR(128) NOT NULL DEFAULT '',
    verification_revision INT NOT NULL,
    valid_until BIGINT NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, successor_occurrence_id, edge_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);

-- 6. Immutable Pre-Dispatch Inverse Plans Table (Claim 12, [0058])
CREATE TABLE IF NOT EXISTS inverse_plans (
    plan_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL,
    participant_id VARCHAR(128) NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    prestate_version INT NOT NULL,
    prestate_values JSONB NOT NULL,
    operation_semantics VARCHAR(64) NOT NULL,
    forward_request_digest VARCHAR(64) NOT NULL,
    inverse_template JSONB NOT NULL,
    plan_digest VARCHAR(64) NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0
);

-- 7. Append-Only Effect Evidence Table (Claim 1(b), 12, [0046], [0058])
CREATE TABLE IF NOT EXISTS effect_evidence (
    evidence_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    source_id VARCHAR(128) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL,
    request_digest VARCHAR(64) NOT NULL,
    effect_or_outcome VARCHAR(64) NOT NULL,
    resource_scope JSONB NOT NULL,
    subject_set_digest VARCHAR(64) NOT NULL,
    resource_version INT NOT NULL,
    observation_sequence INT NOT NULL,
    contract_revision INT NOT NULL,
    closure_data JSONB NOT NULL,
    key_id VARCHAR(128) NOT NULL,
    signature VARCHAR(128) NOT NULL,
    admitted BOOLEAN NOT NULL DEFAULT TRUE,
    valid_until BIGINT NOT NULL DEFAULT 100,
    plan_digest_ref VARCHAR(64) NOT NULL DEFAULT '',
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    observed_time BIGINT NOT NULL DEFAULT 0,
    UNIQUE (tenant_id, execution_id, observation_sequence)
);

-- 8. Authorized Outbox Table (Stable occurrence key constraint, Claim 1(f)-(g), 17, [0102])
CREATE TABLE IF NOT EXISTS outbox (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    token_id VARCHAR(128) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    request_digest VARCHAR(64) NOT NULL,
    rendered_bytes TEXT NOT NULL,
    participant_id VARCHAR(128) NOT NULL,
    action_key VARCHAR(128) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL DEFAULT '',
    owner_epoch INT NOT NULL DEFAULT 1,
    validity_mode VARCHAR(32) NOT NULL,
    dispatch_deadline BIGINT NOT NULL,
    dispatch_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    remote_effect_state VARCHAR(32) NOT NULL DEFAULT 'UNEXECUTED',
    recovery_state VARCHAR(32) NOT NULL DEFAULT 'NONE',
    outcome_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    required_edge_id VARCHAR(128),
    blocking_obligation_id VARCHAR(256),
    auth_rev INT NOT NULL,
    evidence_rev INT NOT NULL,
    trust_epoch INT NOT NULL,
    verifier_rev INT NOT NULL DEFAULT 1,
    graph_rev INT NOT NULL DEFAULT 1,
    policy_rev INT NOT NULL DEFAULT 1,
    manifest_rev INT NOT NULL DEFAULT 1,
    exposure_rev INT NOT NULL DEFAULT 1,
    claim_generation INT NOT NULL DEFAULT 0,
    retry_count INT NOT NULL DEFAULT 0,
    checked_at BIGINT,
    checked_revisions JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at BIGINT NOT NULL DEFAULT 0,
    claimed_at BIGINT,
    dispatched_at BIGINT,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);

-- 9. Consumed Tokens Table (Single-use issuer+token enforcement, Claim 1(f), [0102])
CREATE TABLE IF NOT EXISTS consumed_tokens (
    issuer VARCHAR(128) NOT NULL DEFAULT 'COORDINATOR_AUTHORITY',
    token_id VARCHAR(128) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    request_digest VARCHAR(64) NOT NULL DEFAULT '',
    consumed_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (issuer, token_id)
);

-- 10. Credit Exposure Ledger Table (Conserved capacity, Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS credit_exposure_ledger (
    resource_id VARCHAR(128) NOT NULL,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_mkt',
    currency VARCHAR(16) NOT NULL,
    destination_scope VARCHAR(128) NOT NULL DEFAULT 'default_customer_dest',
    max_allowable_credit BIGINT NOT NULL,
    refund_pending BIGINT NOT NULL DEFAULT 0,
    processor_refund_confirmed BIGINT NOT NULL DEFAULT 0,
    policy_counted_issuer_exposure BIGINT NOT NULL DEFAULT 0,
    retained_overlap_exposure BIGINT NOT NULL DEFAULT 0,
    dispute_reconciliation_open BOOLEAN NOT NULL DEFAULT FALSE,
    shortfall_conflict BOOLEAN NOT NULL DEFAULT FALSE,
    processor_status VARCHAR(64) NOT NULL DEFAULT 'NONE',
    trace_reference JSONB,
    customer_credit_obligation_state VARCHAR(32) NOT NULL DEFAULT 'OPEN',
    exposure_revision INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, resource_id, currency, destination_scope)
);

-- 10b. Processor Refund Confirmation Receipts Table (Idempotent first-confirmed transition, Claim 14, [0108], [0119])
CREATE TABLE IF NOT EXISTS processor_refund_confirmations (
    tenant_id VARCHAR(64) NOT NULL,
    processor_refund_id VARCHAR(128) NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    destination_scope VARCHAR(128) NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    provider_status VARCHAR(64) NOT NULL,
    confirmed BOOLEAN NOT NULL DEFAULT FALSE,
    trace_reference JSONB,
    confirmed_at BIGINT,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, processor_refund_id),
    FOREIGN KEY (tenant_id, resource_id, currency, destination_scope)
        REFERENCES credit_exposure_ledger(tenant_id, resource_id, currency, destination_scope) ON DELETE RESTRICT
);

-- 10c. Card-network trace references (e.g. the ARN) of processor refunds, each linked to one refund obligation.
-- Recorded only from signed processor evidence that matches the stored refund instruction. The primary key lets
-- one reference name only one refund; the unique key gives one processor refund only one reference of a type.
CREATE TABLE IF NOT EXISTS refund_trace_references (
    tenant_id VARCHAR(64) NOT NULL,
    reference_type VARCHAR(32) NOT NULL,
    reference_value VARCHAR(128) NOT NULL,
    processor_refund_id VARCHAR(128) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    execution_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    source_evidence JSONB NOT NULL,
    recorded_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, reference_type, reference_value),
    UNIQUE (tenant_id, processor_refund_id, reference_type),
    FOREIGN KEY (tenant_id, processor_refund_id)
        REFERENCES processor_refund_confirmations(tenant_id, processor_refund_id) ON DELETE RESTRICT
);

-- 10d. Held-credit review queue: one row per refund obligation whose bank credit was held or refused (short, excess,
-- ambiguous, unknown trace reference) or opened by a person when no posting arrives. `postings` keeps the
-- authenticated signed postings; a refund closes from here only by a signed reviewer decision. `follow_up`
-- keeps genuine credits that arrived after the refund was closed, until a reviewer acknowledges them.
CREATE TABLE IF NOT EXISTS held_credit_reviews (
    tenant_id VARCHAR(64) NOT NULL,
    review_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    expected_amount BIGINT NOT NULL CHECK (expected_amount > 0),
    state VARCHAR(24) NOT NULL DEFAULT 'OPEN', -- OPEN, APPROVED, REJECTED, CLOSED_BY_POSTING
    postings JSONB NOT NULL,
    decision JSONB NOT NULL,
    follow_up JSONB NOT NULL,
    follow_up_state VARCHAR(16) NOT NULL DEFAULT 'NONE',
    follow_up_decisions JSONB NOT NULL,
    opened_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    decided_at BIGINT,
    PRIMARY KEY (tenant_id, review_id),
    UNIQUE (tenant_id, execution_id, obligation_id)
);

-- 11. Separately Typed Dispute Exposure Estimates Table (Claim 14, [0107])
CREATE TABLE IF NOT EXISTS dispute_exposure_estimates (
    tenant_id VARCHAR(64) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    dispute_id VARCHAR(128) NOT NULL,
    amount_minor_units BIGINT NOT NULL,
    currency VARCHAR(16) NOT NULL DEFAULT 'USD',
    source_authority VARCHAR(128) NOT NULL DEFAULT 'PROCESSOR_DISPUTE_WEBHOOK',
    evidence_id VARCHAR(128) NOT NULL DEFAULT '',
    state VARCHAR(64) NOT NULL DEFAULT 'PROVISIONAL_EXPOSURE_ESTIMATE',
    is_verified_credit_lot BOOLEAN NOT NULL DEFAULT FALSE,
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, payment_id, dispute_id)
);

-- 12. Consumable Evidence Lots Table (Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS evidence_lots (
    lot_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    source_authority VARCHAR(128) NOT NULL,
    source_effect_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    subject_scope JSONB NOT NULL DEFAULT '{}'::jsonb,
    amount_minor_units BIGINT NOT NULL,
    source_sequence INT NOT NULL DEFAULT 1,
    evidence_id VARCHAR(128) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'FINAL',
    verification_revision INT NOT NULL DEFAULT 1,
    lot_revision INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    UNIQUE (tenant_id, source_authority, source_effect_id, currency)
);

-- 13. Consumable Evidence Lot Allocations Table (Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS lot_allocations (
    allocation_id VARCHAR(256) PRIMARY KEY,
    lot_id VARCHAR(128) NOT NULL REFERENCES evidence_lots(lot_id) ON DELETE RESTRICT,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    successor_occurrence_id VARCHAR(128) NOT NULL,
    quantity BIGINT NOT NULL CHECK (quantity > 0),
    state VARCHAR(32) NOT NULL DEFAULT 'RESERVED',
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0
);

-- 14. Append-Only Event Log Table
CREATE TABLE IF NOT EXISTS event_log (
    event_id BIGSERIAL PRIMARY KEY,
    sim_time BIGINT NOT NULL,
    source VARCHAR(64) NOT NULL,
    event VARCHAR(128) NOT NULL,
    details JSONB NOT NULL
);

-- 15. Durable Verifier Monotonic Watermarks Table (Claim 5, [0047])
CREATE TABLE IF NOT EXISTS verifier_watermarks (
    participant_id VARCHAR(128) NOT NULL,
    subject_key VARCHAR(128) NOT NULL,
    max_observation_seq INT NOT NULL DEFAULT 0,
    max_owner_epoch INT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, subject_key)
);

-- 16. Trust Registry Signing Key Status & Revocation Table (Claims 6, 18, [0045])
CREATE TABLE IF NOT EXISTS trust_keys (
    participant_id VARCHAR(128) NOT NULL,
    key_id VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    revoked_at BIGINT,
    reason TEXT NOT NULL DEFAULT '',
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, key_id)
);

-- 17. Durable Scenario & Playbook Run Traces Table (Audit Traceability)
CREATE TABLE IF NOT EXISTS run_traces (
    run_id VARCHAR(192) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    scenario_slug VARCHAR(64) NOT NULL,
    mode VARCHAR(32) NOT NULL DEFAULT 'mock',
    status VARCHAR(32) NOT NULL,
    config_sha256 VARCHAR(64) NOT NULL DEFAULT '',
    runtime_config_digest VARCHAR(64) NOT NULL DEFAULT '',
    config_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    provenance JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    event_log_count INT NOT NULL DEFAULT 0,
    created_at_utc TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Immutability Triggers (Claims 1(f), 12)
CREATE OR REPLACE FUNCTION enforce_outbox_request_immutable() RETURNS TRIGGER AS $$
BEGIN
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
       OR NEW.execution_id IS DISTINCT FROM OLD.execution_id
       OR NEW.occurrence_id IS DISTINCT FROM OLD.occurrence_id
       OR NEW.operation IS DISTINCT FROM OLD.operation
       OR NEW.participant_id IS DISTINCT FROM OLD.participant_id
       OR NEW.rendered_bytes IS DISTINCT FROM OLD.rendered_bytes
       OR NEW.request_digest IS DISTINCT FROM OLD.request_digest
       OR NEW.action_key IS DISTINCT FROM OLD.action_key
       OR NEW.stable_operation_id IS DISTINCT FROM OLD.stable_operation_id
       OR NEW.required_edge_id IS DISTINCT FROM OLD.required_edge_id
       OR NEW.blocking_obligation_id IS DISTINCT FROM OLD.blocking_obligation_id THEN
        RAISE EXCEPTION 'OUTBOX_REQUEST_IMMUTABLE';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS outbox_immutable_request ON outbox;
CREATE TRIGGER outbox_immutable_request
BEFORE UPDATE ON outbox
FOR EACH ROW EXECUTE FUNCTION enforce_outbox_request_immutable();

CREATE OR REPLACE FUNCTION enforce_inverse_plan_immutable() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'INVERSE_PLAN_IMMUTABLE';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS inverse_plans_immutable ON inverse_plans;
CREATE TRIGGER inverse_plans_immutable
BEFORE UPDATE ON inverse_plans
FOR EACH ROW EXECUTE FUNCTION enforce_inverse_plan_immutable();

-- Secondary Indexes
CREATE INDEX IF NOT EXISTS idx_edge_links_lookup
    ON edge_satisfaction_links (tenant_id, execution_id, edge_id, successor_occurrence_id);
CREATE INDEX IF NOT EXISTS idx_lot_alloc_lot_state
    ON lot_allocations (lot_id, state);
CREATE INDEX IF NOT EXISTS idx_lot_alloc_occ
    ON lot_allocations (tenant_id, execution_id, successor_occurrence_id);
CREATE INDEX IF NOT EXISTS idx_outbox_part_state
    ON outbox (participant_id, dispatch_state);
CREATE INDEX IF NOT EXISTS idx_evidence_exec
    ON effect_evidence (tenant_id, execution_id);
CREATE INDEX IF NOT EXISTS idx_exposure_resource
    ON credit_exposure_ledger (resource_id, tenant_id);
CREATE INDEX IF NOT EXISTS idx_proc_refund_conf_resource
    ON processor_refund_confirmations (tenant_id, resource_id, currency, destination_scope);
CREATE INDEX IF NOT EXISTS idx_run_traces_exec
    ON run_traces (tenant_id, execution_id);
CREATE INDEX IF NOT EXISTS idx_run_traces_scenario_time
    ON run_traces (scenario_slug, created_at_utc DESC);
"""

MYSQL_DDL = """
-- 1. Shared Authoritative Registry State Table (Claim 6, 18, [0045])
CREATE TABLE IF NOT EXISTS registry_state (
    registry_key VARCHAR(64) PRIMARY KEY,
    auth_revision INT NOT NULL DEFAULT 1,
    evidence_revision INT NOT NULL DEFAULT 1,
    trust_registry_epoch INT NOT NULL DEFAULT 1,
    verifier_revision INT NOT NULL DEFAULT 1,
    policy_revision INT NOT NULL DEFAULT 1,
    manifest_revision INT NOT NULL DEFAULT 1,
    graph_revision INT NOT NULL DEFAULT 1,
    owner_epoch INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 2. Executions Table (Claim 1, [0022], [0101])
CREATE TABLE IF NOT EXISTS executions (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    policy_version VARCHAR(32) NOT NULL,
    graph_revision INT NOT NULL DEFAULT 1,
    policy_revision INT NOT NULL DEFAULT 1,
    manifest_revision INT NOT NULL DEFAULT 1,
    verifier_revision INT NOT NULL DEFAULT 1,
    auth_revision INT NOT NULL DEFAULT 1,
    evidence_revision INT NOT NULL DEFAULT 1,
    trust_epoch INT NOT NULL DEFAULT 1,
    owner_epoch INT NOT NULL DEFAULT 1,
    decision VARCHAR(32) NOT NULL DEFAULT 'UNSET',
    confirmation_status VARCHAR(32) NOT NULL DEFAULT 'UNCONFIRMED',
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 3. Obligations Table
CREATE TABLE IF NOT EXISTS obligations (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    obligation_type VARCHAR(64) NOT NULL,
    subject_scope JSON NOT NULL,
    subject_set_digest VARCHAR(64) NOT NULL DEFAULT '',
    predecessor_id VARCHAR(128) NOT NULL DEFAULT '',
    successor_id VARCHAR(128) NOT NULL DEFAULT '',
    predicate_name VARCHAR(128) NOT NULL,
    state VARCHAR(32) NOT NULL,
    resolution_verifier VARCHAR(128) NOT NULL,
    accepted_alternatives JSON NOT NULL,
    original_obligation_id VARCHAR(128) NOT NULL DEFAULT '',
    owner_id VARCHAR(128) NOT NULL,
    version INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, obligation_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 4. Compiled Plans Table (Claim 1(a), [0039])
CREATE TABLE IF NOT EXISTS compiled_plans (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    graph_revision INT NOT NULL,
    policy_revision INT NOT NULL,
    manifest_revision INT NOT NULL,
    compilation_digest VARCHAR(64) NOT NULL,
    plan_json JSON NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, graph_revision),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 5. Edge Satisfaction Links Table (Claim 1(c), [0037], [0101])
CREATE TABLE IF NOT EXISTS edge_satisfaction_links (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    successor_occurrence_id VARCHAR(128) NOT NULL,
    edge_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL DEFAULT '',
    alternative_id VARCHAR(128) NOT NULL,
    original_obligation_id VARCHAR(128) NOT NULL,
    subject_digest VARCHAR(64) NOT NULL,
    subject_scope JSON NOT NULL,
    repair_operation_id VARCHAR(128) NOT NULL DEFAULT '',
    evidence_ids JSON NOT NULL,
    ticket_id VARCHAR(128) NOT NULL DEFAULT '',
    assigned_owner VARCHAR(128) NOT NULL DEFAULT '',
    verification_revision INT NOT NULL,
    valid_until BIGINT NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, execution_id, successor_occurrence_id, edge_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 6. Immutable Pre-Dispatch Inverse Plans Table (Claim 12, [0058])
CREATE TABLE IF NOT EXISTS inverse_plans (
    plan_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL,
    participant_id VARCHAR(128) NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    prestate_version INT NOT NULL,
    prestate_values JSON NOT NULL,
    operation_semantics VARCHAR(64) NOT NULL,
    forward_request_digest VARCHAR(64) NOT NULL,
    inverse_template JSON NOT NULL,
    plan_digest VARCHAR(64) NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 7. Append-Only Effect Evidence Table (Claim 1(b), 12, [0046], [0058])
CREATE TABLE IF NOT EXISTS effect_evidence (
    evidence_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    source_id VARCHAR(128) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL,
    request_digest VARCHAR(64) NOT NULL,
    effect_or_outcome VARCHAR(64) NOT NULL,
    resource_scope JSON NOT NULL,
    subject_set_digest VARCHAR(64) NOT NULL,
    resource_version INT NOT NULL,
    observation_sequence INT NOT NULL,
    contract_revision INT NOT NULL,
    closure_data JSON NOT NULL,
    key_id VARCHAR(128) NOT NULL,
    signature VARCHAR(128) NOT NULL,
    admitted TINYINT(1) NOT NULL DEFAULT 1,
    valid_until BIGINT NOT NULL DEFAULT 100,
    plan_digest_ref VARCHAR(64) NOT NULL DEFAULT '',
    payload JSON NOT NULL,
    observed_time BIGINT NOT NULL DEFAULT 0,
    UNIQUE KEY uq_effect_evidence_tenant_exec_seq (tenant_id, execution_id, observation_sequence)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 8. Authorized Outbox Table (Stable occurrence key constraint, Claim 1(f)-(g), 17, [0102])
CREATE TABLE IF NOT EXISTS outbox (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    token_id VARCHAR(128) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    request_digest VARCHAR(64) NOT NULL,
    rendered_bytes LONGTEXT NOT NULL,
    participant_id VARCHAR(128) NOT NULL,
    action_key VARCHAR(128) NOT NULL,
    stable_operation_id VARCHAR(128) NOT NULL DEFAULT '',
    owner_epoch INT NOT NULL DEFAULT 1,
    validity_mode VARCHAR(32) NOT NULL,
    dispatch_deadline BIGINT NOT NULL,
    dispatch_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    remote_effect_state VARCHAR(32) NOT NULL DEFAULT 'UNEXECUTED',
    recovery_state VARCHAR(32) NOT NULL DEFAULT 'NONE',
    outcome_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    required_edge_id VARCHAR(128),
    blocking_obligation_id VARCHAR(256),
    auth_rev INT NOT NULL,
    evidence_rev INT NOT NULL,
    trust_epoch INT NOT NULL,
    verifier_rev INT NOT NULL DEFAULT 1,
    graph_rev INT NOT NULL DEFAULT 1,
    policy_rev INT NOT NULL DEFAULT 1,
    manifest_rev INT NOT NULL DEFAULT 1,
    exposure_rev INT NOT NULL DEFAULT 1,
    claim_generation INT NOT NULL DEFAULT 0,
    retry_count INT NOT NULL DEFAULT 0,
    checked_at BIGINT,
    checked_revisions JSON NOT NULL,
    created_at BIGINT NOT NULL DEFAULT 0,
    claimed_at BIGINT,
    dispatched_at BIGINT,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 9. Consumed Tokens Table (Single-use issuer+token enforcement, Claim 1(f), [0102])
CREATE TABLE IF NOT EXISTS consumed_tokens (
    issuer VARCHAR(128) NOT NULL DEFAULT 'COORDINATOR_AUTHORITY',
    token_id VARCHAR(128) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    request_digest VARCHAR(64) NOT NULL DEFAULT '',
    consumed_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (issuer, token_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 10. Credit Exposure Ledger Table (Conserved capacity, Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS credit_exposure_ledger (
    resource_id VARCHAR(128) NOT NULL,
    tenant_id VARCHAR(64) NOT NULL DEFAULT 'tenant_mkt',
    currency VARCHAR(16) NOT NULL,
    destination_scope VARCHAR(128) NOT NULL DEFAULT 'default_customer_dest',
    max_allowable_credit BIGINT NOT NULL,
    refund_pending BIGINT NOT NULL DEFAULT 0,
    processor_refund_confirmed BIGINT NOT NULL DEFAULT 0,
    policy_counted_issuer_exposure BIGINT NOT NULL DEFAULT 0,
    retained_overlap_exposure BIGINT NOT NULL DEFAULT 0,
    dispute_reconciliation_open TINYINT(1) NOT NULL DEFAULT 0,
    shortfall_conflict TINYINT(1) NOT NULL DEFAULT 0,
    processor_status VARCHAR(64) NOT NULL DEFAULT 'NONE',
    trace_reference JSON,
    customer_credit_obligation_state VARCHAR(32) NOT NULL DEFAULT 'OPEN',
    exposure_revision INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, resource_id, currency, destination_scope)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 10b. Processor Refund Confirmation Receipts Table (Idempotent first-confirmed transition, Claim 14, [0108], [0119])
CREATE TABLE IF NOT EXISTS processor_refund_confirmations (
    tenant_id VARCHAR(64) NOT NULL,
    processor_refund_id VARCHAR(128) NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    destination_scope VARCHAR(128) NOT NULL,
    amount BIGINT NOT NULL CHECK (amount > 0),
    provider_status VARCHAR(64) NOT NULL,
    confirmed TINYINT(1) NOT NULL DEFAULT 0,
    trace_reference JSON,
    confirmed_at BIGINT,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, processor_refund_id),
    FOREIGN KEY (tenant_id, resource_id, currency, destination_scope)
        REFERENCES credit_exposure_ledger(tenant_id, resource_id, currency, destination_scope) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 10c. Card-network trace references (e.g. the ARN) of processor refunds, each linked to one refund obligation.
-- Recorded only from signed processor evidence that matches the stored refund instruction. The primary key lets
-- one reference name only one refund; the unique key gives one processor refund only one reference of a type.
CREATE TABLE IF NOT EXISTS refund_trace_references (
    tenant_id VARCHAR(64) NOT NULL,
    reference_type VARCHAR(32) NOT NULL,
    reference_value VARCHAR(128) NOT NULL,
    processor_refund_id VARCHAR(128) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    execution_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    occurrence_id VARCHAR(128) NOT NULL,
    source_evidence JSON NOT NULL,
    recorded_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, reference_type, reference_value),
    UNIQUE (tenant_id, processor_refund_id, reference_type),
    FOREIGN KEY (tenant_id, processor_refund_id)
        REFERENCES processor_refund_confirmations(tenant_id, processor_refund_id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 10d. Held-credit review queue: one row per refund obligation whose bank credit was held or refused (short, excess,
-- ambiguous, unknown trace reference) or opened by a person when no posting arrives. `postings` keeps the
-- authenticated signed postings; a refund closes from here only by a signed reviewer decision. `follow_up`
-- keeps genuine credits that arrived after the refund was closed, until a reviewer acknowledges them.
CREATE TABLE IF NOT EXISTS held_credit_reviews (
    tenant_id VARCHAR(64) NOT NULL,
    review_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(128) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    expected_amount BIGINT NOT NULL CHECK (expected_amount > 0),
    state VARCHAR(24) NOT NULL DEFAULT 'OPEN', -- OPEN, APPROVED, REJECTED, CLOSED_BY_POSTING
    postings JSON NOT NULL,
    decision JSON NOT NULL,
    follow_up JSON NOT NULL,
    follow_up_state VARCHAR(16) NOT NULL DEFAULT 'NONE',
    follow_up_decisions JSON NOT NULL,
    opened_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    decided_at BIGINT,
    PRIMARY KEY (tenant_id, review_id),
    UNIQUE (tenant_id, execution_id, obligation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 11. Separately Typed Dispute Exposure Estimates Table (Claim 14, [0107])
CREATE TABLE IF NOT EXISTS dispute_exposure_estimates (
    tenant_id VARCHAR(64) NOT NULL,
    payment_id VARCHAR(128) NOT NULL,
    dispute_id VARCHAR(128) NOT NULL,
    amount_minor_units BIGINT NOT NULL,
    currency VARCHAR(16) NOT NULL DEFAULT 'USD',
    source_authority VARCHAR(128) NOT NULL DEFAULT 'PROCESSOR_DISPUTE_WEBHOOK',
    evidence_id VARCHAR(128) NOT NULL DEFAULT '',
    state VARCHAR(64) NOT NULL DEFAULT 'PROVISIONAL_EXPOSURE_ESTIMATE',
    is_verified_credit_lot TINYINT(1) NOT NULL DEFAULT 0,
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant_id, payment_id, dispute_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 12. Consumable Evidence Lots Table (Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS evidence_lots (
    lot_id VARCHAR(128) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    source_authority VARCHAR(128) NOT NULL,
    source_effect_id VARCHAR(128) NOT NULL,
    currency VARCHAR(16) NOT NULL,
    subject_scope JSON NOT NULL,
    amount_minor_units BIGINT NOT NULL,
    source_sequence INT NOT NULL DEFAULT 1,
    evidence_id VARCHAR(128) NOT NULL,
    state VARCHAR(32) NOT NULL DEFAULT 'FINAL',
    verification_revision INT NOT NULL DEFAULT 1,
    lot_revision INT NOT NULL DEFAULT 1,
    updated_at BIGINT NOT NULL DEFAULT 0,
    UNIQUE KEY uq_evidence_lots_source (tenant_id, source_authority, source_effect_id, currency)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 13. Consumable Evidence Lot Allocations Table (Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS lot_allocations (
    allocation_id VARCHAR(256) PRIMARY KEY,
    lot_id VARCHAR(128) NOT NULL,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    obligation_id VARCHAR(128) NOT NULL,
    successor_occurrence_id VARCHAR(128) NOT NULL,
    quantity BIGINT NOT NULL CHECK (quantity > 0),
    state VARCHAR(32) NOT NULL DEFAULT 'RESERVED',
    created_at BIGINT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    FOREIGN KEY (lot_id) REFERENCES evidence_lots(lot_id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 14. Append-Only Event Log Table
CREATE TABLE IF NOT EXISTS event_log (
    event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    sim_time BIGINT NOT NULL,
    source VARCHAR(64) NOT NULL,
    event VARCHAR(128) NOT NULL,
    details JSON NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 15. Durable Verifier Monotonic Watermarks Table (Claim 5, [0047])
CREATE TABLE IF NOT EXISTS verifier_watermarks (
    participant_id VARCHAR(128) NOT NULL,
    subject_key VARCHAR(128) NOT NULL,
    max_observation_seq INT NOT NULL DEFAULT 0,
    max_owner_epoch INT NOT NULL DEFAULT 0,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, subject_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 16. Trust Registry Signing Key Status & Revocation Table (Claims 6, 18, [0045])
CREATE TABLE IF NOT EXISTS trust_keys (
    participant_id VARCHAR(128) NOT NULL,
    key_id VARCHAR(128) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    revoked_at BIGINT,
    reason TEXT NOT NULL,
    updated_at BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (participant_id, key_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- 17. Durable Scenario & Playbook Run Traces Table (Audit Traceability)
CREATE TABLE IF NOT EXISTS run_traces (
    run_id VARCHAR(192) PRIMARY KEY,
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    scenario_slug VARCHAR(64) NOT NULL,
    mode VARCHAR(32) NOT NULL DEFAULT 'mock',
    status VARCHAR(32) NOT NULL,
    config_sha256 VARCHAR(64) NOT NULL DEFAULT '',
    runtime_config_digest VARCHAR(64) NOT NULL DEFAULT '',
    config_snapshot JSON NOT NULL,
    provenance JSON NOT NULL,
    trace_payload JSON NOT NULL,
    event_log_count INT NOT NULL DEFAULT 0,
    created_at_utc VARCHAR(64) NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Immutability Triggers (Claims 1(f), 12)
CREATE TRIGGER outbox_immutable_request
BEFORE UPDATE ON outbox
FOR EACH ROW
BEGIN
    IF NOT (NEW.tenant_id <=> OLD.tenant_id)
       OR NOT (NEW.execution_id <=> OLD.execution_id)
       OR NOT (NEW.occurrence_id <=> OLD.occurrence_id)
       OR NOT (NEW.operation <=> OLD.operation)
       OR NOT (NEW.participant_id <=> OLD.participant_id)
       OR NOT (NEW.rendered_bytes <=> OLD.rendered_bytes)
       OR NOT (NEW.request_digest <=> OLD.request_digest)
       OR NOT (NEW.action_key <=> OLD.action_key)
       OR NOT (NEW.stable_operation_id <=> OLD.stable_operation_id)
       OR NOT (NEW.required_edge_id <=> OLD.required_edge_id)
       OR NOT (NEW.blocking_obligation_id <=> OLD.blocking_obligation_id) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'OUTBOX_REQUEST_IMMUTABLE';
    END IF;
END;

CREATE TRIGGER inverse_plans_immutable
BEFORE UPDATE ON inverse_plans
FOR EACH ROW
BEGIN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'INVERSE_PLAN_IMMUTABLE';
END;

-- Secondary Indexes
CREATE INDEX idx_edge_links_lookup
    ON edge_satisfaction_links (tenant_id, execution_id, edge_id, successor_occurrence_id);
CREATE INDEX idx_lot_alloc_lot_state
    ON lot_allocations (lot_id, state);
CREATE INDEX idx_lot_alloc_occ
    ON lot_allocations (tenant_id, execution_id, successor_occurrence_id);
CREATE INDEX idx_outbox_part_state
    ON outbox (participant_id, dispatch_state);
CREATE INDEX idx_evidence_exec
    ON effect_evidence (tenant_id, execution_id);
CREATE INDEX idx_exposure_resource
    ON credit_exposure_ledger (resource_id, tenant_id);
CREATE INDEX idx_proc_refund_conf_resource
    ON processor_refund_confirmations (tenant_id, resource_id, currency, destination_scope);
CREATE INDEX idx_run_traces_exec
    ON run_traces (tenant_id, execution_id);
CREATE INDEX idx_run_traces_scenario_time
    ON run_traces (scenario_slug, created_at_utc);
"""


def split_sql_statements(ddl: str) -> list[str]:
    """
    Splits a multi-statement DDL script into executable statements while preserving
    PostgreSQL `$$ ... $$` dollar-quoted bodies and MySQL `BEGIN ... END;` trigger bodies.
    """
    statements: list[str] = []
    buf: list[str] = []
    in_dollar_quote = False
    in_begin_block = False

    for raw_line in ddl.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(raw_line)

        if "$$" in stripped and stripped.count("$$") % 2 == 1:
            in_dollar_quote = not in_dollar_quote

        upper = stripped.upper()
        if not in_dollar_quote and upper == "BEGIN":
            in_begin_block = True
            continue
        if in_begin_block:
            if upper == "END;":
                in_begin_block = False
                stmt = "\n".join(buf).strip()
                if stmt:
                    statements.append(stmt)
                buf = []
            continue

        if not in_dollar_quote and stripped.endswith(";"):
            stmt = "\n".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []

    leftover = "\n".join(buf).strip()
    if leftover:
        statements.append(leftover)
    return statements
