"""
Relational Database Schemas for PostgreSQL 15+ and SQLite.
Satisfies R3 [0105]–[0109], Claims 1(f)–(g), 15, and 19.
"""

SQLITE_DDL = """
-- Executions Table
CREATE TABLE IF NOT EXISTS executions (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    graph_revision INTEGER NOT NULL DEFAULT 1,
    auth_revision INTEGER NOT NULL DEFAULT 1,
    evidence_revision INTEGER NOT NULL DEFAULT 1,
    trust_epoch INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id)
);

-- Obligations Table
CREATE TABLE IF NOT EXISTS obligations (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    obligation_id TEXT NOT NULL,
    obligation_type TEXT NOT NULL,
    subject_scope TEXT NOT NULL, -- JSON
    predicate_name TEXT NOT NULL,
    state TEXT NOT NULL, -- OPEN, RESOLVED, CONFLICT_BLOCKED
    resolution_verifier TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id, obligation_id)
);

-- Edge Satisfaction Links Table
CREATE TABLE IF NOT EXISTS edge_satisfaction_links (
    tenant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    successor_occurrence_id TEXT NOT NULL,
    edge_id TEXT NOT NULL,
    alternative_id TEXT NOT NULL,
    original_obligation_id TEXT NOT NULL,
    subject_digest TEXT NOT NULL,
    evidence_ids TEXT NOT NULL, -- JSON
    verification_revision INTEGER NOT NULL,
    valid_until INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, execution_id, successor_occurrence_id, edge_id)
);

-- Authorized Outbox Table (Stable occurrence key constraint)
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
    validity_mode TEXT NOT NULL,
    dispatch_deadline INTEGER NOT NULL,
    dispatch_state TEXT NOT NULL, -- UNCLAIMED, CLAIMED, DISPATCHED, STALE_BLOCKED
    required_edge_id TEXT,
    blocking_obligation_id TEXT,
    auth_rev INTEGER NOT NULL,
    evidence_rev INTEGER NOT NULL,
    trust_epoch INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    claimed_at INTEGER,
    dispatched_at INTEGER,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id)
);

-- Consumed Tokens Table (Single-use token enforcement)
CREATE TABLE IF NOT EXISTS consumed_tokens (
    token_id TEXT PRIMARY KEY,
    occurrence_id TEXT NOT NULL,
    consumed_at INTEGER NOT NULL
);

-- Credit Exposure Ledger Table (Conserved capacity)
CREATE TABLE IF NOT EXISTS credit_exposure_ledger (
    resource_id TEXT PRIMARY KEY,
    currency TEXT NOT NULL,
    max_allowable_credit INTEGER NOT NULL,
    refund_pending INTEGER NOT NULL DEFAULT 0,
    processor_refund_confirmed INTEGER NOT NULL DEFAULT 0,
    retained_overlap_exposure INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

-- Event Log Table
CREATE TABLE IF NOT EXISTS event_log (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    sim_time INTEGER NOT NULL,
    source TEXT NOT NULL,
    event TEXT NOT NULL,
    details TEXT NOT NULL
);
"""

POSTGRES_DDL = """
-- 1. Executions Table
CREATE TABLE IF NOT EXISTS executions (
    tenant_id VARCHAR(64) NOT NULL,
    execution_id VARCHAR(64) NOT NULL,
    policy_version VARCHAR(32) NOT NULL,
    graph_revision INT NOT NULL DEFAULT 1,
    auth_revision INT NOT NULL DEFAULT 1,
    evidence_revision INT NOT NULL DEFAULT 1,
    trust_epoch INT NOT NULL DEFAULT 1,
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
    predicate_name VARCHAR(64) NOT NULL,
    state VARCHAR(32) NOT NULL,
    resolution_verifier VARCHAR(64) NOT NULL,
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
    validity_mode VARCHAR(32) NOT NULL,
    dispatch_deadline TIMESTAMPTZ NOT NULL,
    dispatch_state VARCHAR(32) NOT NULL DEFAULT 'UNCLAIMED',
    required_edge_id VARCHAR(64),
    blocking_obligation_id VARCHAR(64),
    auth_rev INT NOT NULL,
    evidence_rev INT NOT NULL,
    trust_epoch INT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_at TIMESTAMPTZ,
    dispatched_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, execution_id, occurrence_id),
    FOREIGN KEY (tenant_id, execution_id) REFERENCES executions(tenant_id, execution_id) ON DELETE CASCADE
);
"""
