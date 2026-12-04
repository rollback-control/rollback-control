"""
Typed domain models and schemas for rollback_control.
Zero external dependencies (uses standard library dataclasses and typing).
Defines orthogonal dispatch/effect/recovery states, revision guards, compiled
obligations, satisfaction links, inverse plans, evidence, tokens, and credit ledgers.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Any, List, Optional

class ObligationState(str, Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    CONFLICT_BLOCKED = "CONFLICT_BLOCKED"
    SUPERSEDED = "SUPERSEDED"
    CANCELLED = "CANCELLED"

class DispatchState(str, Enum):
    READY = "READY"
    UNCLAIMED = "UNCLAIMED"
    CLAIMED = "CLAIMED"
    DISPATCHED_PENDING = "DISPATCHED_PENDING"
    DISPATCHED = "DISPATCHED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    UNKNOWN = "UNKNOWN"
    STALE_BLOCKED = "STALE_BLOCKED"
    DEADLINE_EXPIRED = "DEADLINE_EXPIRED"
    FAILED = "FAILED"

class RemoteEffectState(str, Enum):
    UNEXECUTED = "UNEXECUTED"
    RESERVED = "RESERVED"
    EFFECT_CONFIRMED = "EFFECT_CONFIRMED"
    EFFECT_RETAINED = "EFFECT_RETAINED"
    UNKNOWN = "UNKNOWN"
    VERIFIED_NO_EFFECT = "VERIFIED_NO_EFFECT"
    CANCELLED = "CANCELLED"

class RecoveryState(str, Enum):
    NONE = "NONE"
    FENCE_PENDING = "FENCE_PENDING"
    INVERSE_PENDING = "INVERSE_PENDING"
    INVERSE_UNKNOWN = "INVERSE_UNKNOWN"
    REPAIR_PENDING = "REPAIR_PENDING"
    REPAIR_UNKNOWN = "REPAIR_UNKNOWN"
    VERIFIED_TERMINAL = "VERIFIED_TERMINAL"
    OPEN_RESIDUAL = "OPEN_RESIDUAL"
    CONFLICT = "CONFLICT"

class ValidityMode(str, Enum):
    PARTICIPANT_GUARDED = "PARTICIPANT_GUARDED"
    DISPATCH_GUARDED = "DISPATCH_GUARDED"
    SNAPSHOT_ONLY = "SNAPSHOT_ONLY"

@dataclass
class AuthorizationGuard:
    auth_rev: int
    evidence_rev: int
    trust_epoch: int
    verifier_rev: int = 1
    policy_rev: int = 1
    manifest_rev: int = 1
    graph_rev: int = 1
    exposure_rev: int = 1

@dataclass
class ExecutionRecord:
    tenant_id: str
    execution_id: str
    policy_version: str = "2026-11-14"
    graph_revision: int = 1
    policy_revision: int = 1
    manifest_revision: int = 1
    verifier_revision: int = 1
    auth_revision: int = 1
    evidence_revision: int = 1
    trust_epoch: int = 1
    owner_epoch: int = 1
    decision: str = "UNSET"  # UNSET, COMMIT, ABORT
    confirmation_status: str = "UNCONFIRMED"  # UNCONFIRMED, COMMIT_RECORDED, COMMITTED_CONFIRMED
    created_at: int = 0
    updated_at: int = 0

@dataclass
class DependencyObligationRecord:
    """Compiled dependency obligation for a gated successor (Claim 1(a), [0029])."""
    tenant_id: str
    execution_id: str
    obligation_id: str
    predecessor_id: str
    successor_id: str
    predicate_id: str
    subject_scope: Dict[str, Any]
    subject_set_digest: str
    accepted_witness_forms: List[str]
    verifier_id: str
    freshness_rule: Dict[str, Any]
    closure_rule: Dict[str, Any]
    policy_revision: int = 1
    accepted_alternatives: List[str] = field(default_factory=list)
    original_obligation_id: Optional[str] = None
    required_operation: Optional[str] = None
    required_template_id: Optional[str] = None
    required_status_code: Optional[str] = None

@dataclass
class AlternativeRecord:
    """Policy-authorized alternative repair route for a specific dependency obligation (Claim 1(a), [0031])."""
    alternative_id: str
    obligation_id: str
    repair_route: str
    alternative_predicate_id: str
    subject_scope: Dict[str, Any]
    action_scope: Dict[str, Any]
    verifier_id: str
    residual_obligation_rule: str = "RETAIN_OPEN"  # RETAIN_OPEN, RESOLVE_EQUIVALENT, SUPERSEDE
    repair_participant_id: str = ""

@dataclass
class ObligationRecord:
    """Separately stored original-effect or business obligation (Claim 1(a), [0037])."""
    tenant_id: str
    execution_id: str
    obligation_id: str
    obligation_type: str  # 'ORIGINAL_EFFECT', 'DEPENDENCY', 'RECONCILIATION', 'HOST_RECOVERY', 'CUSTOMER_CREDIT', 'DISPUTE_RECONCILIATION'
    predicate_name: str
    state: ObligationState = ObligationState.OPEN
    subject_scope: Dict[str, Any] = field(default_factory=dict)
    subject_set_digest: str = ""
    predecessor_id: str = ""
    resolution_verifier: str = "DEFAULT_VERIFIER"
    permitted_resolution_verifiers: List[str] = field(default_factory=list)
    owner_id: str = "system"
    version: int = 1
    metadata: Dict[str, Any] = field(default_factory=dict)

@dataclass
class EdgeSatisfactionLink:
    """Scoped alternative-satisfaction link (Claim 1(c), [0033], [0037], [0101])."""
    tenant_id: str
    execution_id: str
    successor_occurrence_id: str
    edge_id: str
    alternative_id: str
    original_obligation_id: str
    subject_digest: str
    subject_scope: Dict[str, Any] = field(default_factory=dict)
    repair_operation_id: str = ""
    evidence_ids: List[str] = field(default_factory=list)
    verification_revision: int = 1
    valid_until: int = 100

@dataclass
class PreDispatchInversePlan:
    """Immutable pre-dispatch inverse plan stored separately from forward-effect evidence (Claim 12, [0058])."""
    plan_id: str
    tenant_id: str
    execution_id: str
    stable_operation_id: str
    participant_id: str
    resource_id: str
    prestate_version: int
    prestate_values: Dict[str, Any]
    operation_semantics: str
    forward_request_digest: str
    inverse_template: Dict[str, Any]
    plan_digest: str
    created_at: int = 0

@dataclass
class OutboxRecord:
    """Durable outbox record keyed by (tenant_id, execution_id, occurrence_id) (Claim 1(f)-(g), 17, [0102])."""
    tenant_id: str
    execution_id: str
    occurrence_id: str
    token_id: str
    operation: str
    request_digest: str
    rendered_bytes: str
    participant_id: str
    action_key: str
    validity_mode: ValidityMode
    dispatch_deadline: int
    dispatch_state: DispatchState = DispatchState.UNCLAIMED
    remote_effect_state: RemoteEffectState = RemoteEffectState.UNEXECUTED
    recovery_state: RecoveryState = RecoveryState.NONE
    outcome_state: str = "UNCLAIMED"
    required_edge_id: Optional[str] = None
    blocking_obligation_id: Optional[str] = None
    stable_operation_id: str = ""
    owner_epoch: int = 1
    claim_generation: int = 0
    created_at: int = 0
    claimed_at: Optional[int] = None
    dispatched_at: Optional[int] = None
    guards: AuthorizationGuard = field(default_factory=lambda: AuthorizationGuard(1, 1, 1))

@dataclass
class EvidenceRecord:
    """Authenticated evidence envelope ([0046])."""
    evidence_id: str
    source_id: str
    tenant_id: str
    execution_id: str
    stable_operation_id: str
    request_digest: str
    effect_or_outcome: str
    resource_scope: Dict[str, Any]
    subject_set_digest: str
    resource_version: int
    observation_sequence: int
    contract_revision: int
    closure_data: Dict[str, Any]
    key_id: str
    signature: str
    observed_time: int
    valid_until: int
    payload: Dict[str, Any] = field(default_factory=dict)
    admitted: bool = True

@dataclass
class AuthorizationToken:
    """Bound single-use authorization issued for a permitted continuation action (Claim 1(e), [0067])."""
    token_id: str
    issuer: str
    audience: str
    tenant_id: str
    execution_id: str
    occurrence_id: str
    participant_id: str
    operation: str
    request_constraints: Dict[str, Any]
    required_edge_id: Optional[str]
    blocking_obligation_id: Optional[str]
    auth_revision: int
    evidence_revision: int
    trust_epoch: int
    verifier_revision: int
    graph_revision: int
    policy_revision: int
    manifest_revision: int
    expiry: int
    canonical_digest: str
    signature: str

@dataclass
class CreditExposureRecord:
    resource_id: str  # e.g. payment_id
    max_allowable_credit: int
    currency: str = "USD"
    tenant_id: str = "tenant_mkt"
    destination_scope: str = "default_customer_dest"
    allocations: Dict[str, int] = field(default_factory=lambda: {
        "refund_pending": 0,
        "processor_refund_confirmed": 0
    })
    policy_counted_issuer_exposure: int = 0
    retained_overlap_exposure: int = 0
    exposure_revision: int = 1
