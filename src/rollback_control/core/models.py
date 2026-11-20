"""
Typed domain models and schemas for rollback_control.
Zero external dependencies (uses standard library dataclasses and typing).
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Any, List, Optional, Set

class ObligationState(str, Enum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"
    CONFLICT_BLOCKED = "CONFLICT_BLOCKED"
    CANCELLED = "CANCELLED"

class DispatchState(str, Enum):
    UNCLAIMED = "UNCLAIMED"
    CLAIMED = "CLAIMED"
    DISPATCHED = "DISPATCHED"
    STALE_BLOCKED = "STALE_BLOCKED"
    DEADLINE_EXPIRED = "DEADLINE_EXPIRED"
    FAILED = "FAILED"

class ValidityMode(str, Enum):
    PARTICIPANT_GUARDED = "PARTICIPANT_GUARDED"
    DISPATCH_GUARDED = "DISPATCH_GUARDED"
    SNAPSHOT_ONLY = "SNAPSHOT_ONLY"

@dataclass
class AuthorizationGuard:
    auth_rev: int
    evidence_rev: int
    trust_epoch: int

@dataclass
class ExecutionRecord:
    tenant_id: str
    execution_id: str
    policy_version: str = "2026-10-28"
    graph_revision: int = 1
    auth_revision: int = 1
    evidence_revision: int = 1
    trust_epoch: int = 1
    created_at: int = 0
    updated_at: int = 0

@dataclass
class ObligationRecord:
    tenant_id: str
    execution_id: str
    obligation_id: str
    obligation_type: str  # 'ORIGINAL_EFFECT', 'DEPENDENCY', 'RECONCILIATION', 'HOST_RECOVERY'
    predicate_name: str
    state: ObligationState = ObligationState.OPEN
    subject_scope: Dict[str, Any] = field(default_factory=dict)
    resolution_verifier: str = "DEFAULT_VERIFIER"
    owner_id: str = "system"
    version: int = 1
    metadata: Dict[str, Any] = field(default_factory=dict)

@dataclass
class EdgeSatisfactionLink:
    tenant_id: str
    execution_id: str
    successor_occurrence_id: str
    edge_id: str
    alternative_id: str
    original_obligation_id: str
    subject_digest: str
    evidence_ids: List[str] = field(default_factory=list)
    verification_revision: int = 1
    valid_until: int = 0

@dataclass
class OutboxRecord:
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
    required_edge_id: Optional[str] = None
    blocking_obligation_id: Optional[str] = None
    created_at: int = 0
    claimed_at: Optional[int] = None
    dispatched_at: Optional[int] = None
    guards: AuthorizationGuard = field(default_factory=lambda: AuthorizationGuard(1, 1, 1))

@dataclass
class EvidenceRecord:
    evidence_id: str
    source: str
    subject_scope: Dict[str, Any]
    predicate_name: str
    observed_time: int
    validity_conditions: Dict[str, Any]
    applicable_revision: int

@dataclass
class CreditExposureRecord:
    resource_id: str  # e.g. payment_id
    max_allowable_credit: int
    currency: str = "USD"
    allocations: Dict[str, int] = field(default_factory=lambda: {
        "refund_pending": 0,
        "processor_refund_confirmed": 0
    })
    retained_overlap_exposure: int = 0
