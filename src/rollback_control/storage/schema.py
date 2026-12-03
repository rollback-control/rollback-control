"""
Relational Database Schemas for PostgreSQL 15+ and SQLite.
Satisfies Patent R7 [0045], [0058], [0101]–[0109], Claims 1(a)–(g), 6, 10, 12, 14, 15, 17, 18, 19, 20.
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
    observed_time INTEGER NOT NULL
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

-- Consumed Tokens Table (Single-use token enforcement, Claim 1(f), [0102])
CREATE TABLE IF NOT EXISTS consumed_tokens (
    token_id TEXT PRIMARY KEY,
    occurrence_id TEXT NOT NULL,
    request_digest TEXT NOT NULL DEFAULT '',
    consumed_at INTEGER NOT NULL
);

-- Credit Exposure Ledger Table (Conserved capacity, Claim 14, [0106]–[0109])
CREATE TABLE IF NOT EXISTS credit_exposure_ledger (
    resource_id TEXT PRIMARY KEY,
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
    updated_at INTEGER NOT NULL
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
"""

POSTGRES_DDL = """
-- 1. Executions Table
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
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, execution_id)
);

-- 2. Obligations Table
CREATE TABLE IF NOT EXISTS obligations (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    obligation_id VARCHAR(64) NOT NULL,
    obligation_type VARCHAR(32) NOT NULL,
    subject_scope JSONB NOT NULL,
    subject_set_digest VARCHAR(64) NOT NULL DEFAULT '',
    predecessor_id VARCHAR(64) NOT NULL DEFAULT '',
    successor_id VARCHAR(64) NOT NULL DEFAULT '',
    predicate_name VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL,
    resolution_verifier VARCHAR(64) NOT NULL,
    accepted_alternatives JSONB NOT NULL DEFAULT '[]',
    original_obligation_id VARCHAR(64) NOT NULL DEFAULT '',
    owner_id VARCHAR(64) NOT NULL,
    version INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, execution_id, obligation_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);

-- 3. Edge Satisfaction Links Table
CREATE TABLE IF NOT EXISTS edge_satisfaction_links (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    successor_occurrence_id VARCHAR(64) NOT NULL,
    edge_id VARCHAR(64) NOT NULL,
    alternative_id VARCHAR(64) NOT NULL,
    original_obligation_id VARCHAR(64) NOT NULL,
    subject_digest VARCHAR(64) NOT NULL,
    subject_scope JSONB NOT NULL DEFAULT '{}',
    repair_operation_id VARCHAR(64) NOT NULL DEFAULT '',
    evidence_ids JSONB NOT NULL,
    verification_revision INT NOT NULL,
    valid_until TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, execution_id, successor_occurrence_id, edge_id),
    FOREIGN KEY (tenant_id, execution_id, original_obligation_id)
        REFERENCES obligations(tenant_id, execution_id, obligation_id) ON DELETE RESTRICT
);

-- 4. Authorized Outbox Table
CREATE TABLE IF NOT EXISTS outbox (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    occurrence_id VARCHAR(64) NOT NULL,
    token_id VARCHAR(64) NOT NULL,
    operation VARCHAR(64) NOT NULL,
    request_digest VARCHAR(64) NOT NULL,
    rendered_bytes BYTEA NOT NULL,
    participant_id VARCHAR(64) NOT NULL,
    action_key VARCHAR(64) NOT NULL,
    stable_operation_id VARCHAR(64) NOT NULL DEFAULT '',
    owner_epoch INT NOT NULL DEFAULT 1,
    validity_mode VARCHAR(32) NOT NULL,
    dispatch_deadline TIMESTAMPTZ NOT NULL,
    dispatch_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    remote_effect_state VARCHAR(32) NOT NULL DEFAULT 'UNEXECUTED',
    recovery_state VARCHAR(32) NOT NULL DEFAULT 'NONE',
    outcome_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    required_edge_id VARCHAR(64),
    blocking_obligation_id VARCHAR(64),
    auth_rev INT NOT NULL,
    evidence_rev INT NOT NULL,
    trust_epoch INT NOT NULL,
    verifier_rev INT NOT NULL DEFAULT 1,
    claim_generation INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_at TIMESTAMPTZ,
    dispatched_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);
"""
