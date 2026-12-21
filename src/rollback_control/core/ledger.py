"""
Core Recovery Coordinator, Workflow Compiler Integration, Atomic Qualification,
Digest-Bound Authorization Token Issuer, Credential-Holding Gateway (Gate 1),
Guarded Dispatch-Claim (Gate 2), Verified Resolution, and Retry Controller.
Implements the full two-gate authorization, retained-obligation, conditional
compensation, and conserved-capacity recovery control specification.
"""

import copy
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
import uuid
import weakref
from typing import Any

from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.adapters.registry import AdapterRegistry
from rollback_control.core.cache import AuthoritativeOutboxView, BoundedEventLog, BoundedLRUCache
from rollback_control.core.clock import ClockAuthority, SimulationClock
from rollback_control.core.compensation import CompensationController
from rollback_control.core.compiler import (
    CompiledPlanResult,
    EvidenceVerifierRegistry,
    WorkflowCompiler,
    derive_logical_occurrence_id,
)
from rollback_control.core.gateway import (
    DEFAULT_NOTIFICATION_RECIPIENT,
    CredentialHoldingGateway,
)
from rollback_control.core.models import (
    AlternativeRecord,
    DependencyObligationRecord,
    DispatchState,
    ExecutionRecord,
    ObligationState,
    PreDispatchInversePlan,
    RecoveryState,
    RemoteEffectState,
    ValidityMode,
)
from rollback_control.core.observability import (
    METRIC_DISPATCH_OUTCOMES,
    METRIC_GATE1_DECISIONS,
    METRIC_GATE1_LATENCY_MS,
    METRIC_GATE2_DECISIONS,
    METRIC_GATE2_LATENCY_MS,
    METRIC_GATE2_STALE_BLOCKED,
    METRIC_OBLIGATIONS_MAX_OPEN_AGE,
    METRIC_OBLIGATIONS_OPEN_AGE,
    METRIC_OBLIGATIONS_OPEN_COUNT,
    SafeTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    normalize_reason_code,
    wrap_telemetry,
)
from rollback_control.core.predicates import (
    APPROVED_TEMPLATES,
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
    is_completion_intent,
    predicate_node_to_dict,
    render_template_deterministic,
    validate_template_payload,
)
from rollback_control.core.retry_controller import RetryController
from rollback_control.core.security import EvidenceSigner
from rollback_control.reconciliation.exposure_ledger import CreditExposureManager, normalized_trace_reference
from rollback_control.storage.errors import DisputeNoticeRefused
from rollback_control.storage.protocol import StorageBackend, create_storage_engine
from rollback_control.storage.sqlite_base import (
    HELD_CREDIT_REASONS,
    MANUAL_REVIEW_VERIFIER,
    PROOF_FREE_OBLIGATION_TYPES,
    UNVERIFIED_RESOLUTION_ERROR,
    held_credit_review_id,
)

_LEDGER_LOGGER = logging.getLogger("rollback_control.ledger")

# Storage refusals of a bank credit that are kept in the event log for review, like refused posting evidence.
_HELD_OR_MISMATCHED_CREDIT = frozenset({
    "AMBIGUOUS_CREDIT_HELD", "TRACE_REFERENCE_UNKNOWN", "TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND",
    "REFUND_ALREADY_RESOLVED",
})
# Refusals of an authenticated posting that a person must follow up: while the refund is open they join its review,
# after it was closed (REFUND_ALREADY_RESOLVED, or a short or excess credit) they become follow-up credits.
_QUEUED_CREDIT_REASONS = HELD_CREDIT_REASONS | {"REFUND_ALREADY_RESOLVED"}
CREDIT_REVIEW_PARTICIPANT = "credit_review_v1"
# The decision terms every reviewer signs (as `decision_digest`), so that two approvals agree on one decision.
_CREDIT_REVIEW_TERMS = (
    "tenant_id", "review_id", "execution_id", "obligation_id", "payment_id", "decision", "reason_code",
    "cited_credit_effect_ids", "credited_total", "external_reference", "difference_handling", "note",
)


def credit_review_decision_digest(terms: dict[str, Any]) -> str:
    """SHA-256 of a review decision's terms, which each reviewer's signed approval must carry."""
    canonical = {k: terms.get(k) for k in _CREDIT_REVIEW_TERMS}
    canonical["cited_credit_effect_ids"] = sorted(canonical.get("cited_credit_effect_ids") or [])
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")).hexdigest()


class CoordinatorLedger:
    """
    Authoritative transactional workflow recovery coordinator backed by SQLiteStorageEngine.
    """
    def __init__(
        self,
        key_by_token: bool = False,
        disable_gate2_guards: bool = False,
        storage_engine: StorageBackend | None = None,
        manifests: dict[str, dict[str, Any]] | None = None,
        templates: dict[str, dict[str, Any]] | None = None,
        gateway_credentials: dict[str, str] | None = None,
        signing_secret: bytes | None = None,
        verifier_key_secrets: dict[str, bytes] | None = None,
        require_initialized_exposure: bool = True,
        require_registered_refund_obligation: bool = False,
        strict_manifest_freshness: bool = True,
        max_cache_entries: int = 1024,
        max_event_log_entries: int = 2048,
        clock: ClockAuthority | None = None,
        evidence_signer: EvidenceSigner | None = None,
        adapter_registry: AdapterRegistry | None = None,
        telemetry: TelemetrySink | None = None
    ):
        self.clock: ClockAuthority = clock if clock is not None else SimulationClock(0)
        self.telemetry: SafeTelemetrySink = wrap_telemetry(telemetry)
        self._token_seq = 0
        self._token_seq_lock = threading.Lock()
        # Security fix: unpredictable per-instance cryptographic secret by default (no hardcoded constant);
        # deployments pass `signing_secret` explicitly across replicas/restarts.
        self._signing_secret: bytes = bytes(signing_secret) if signing_secret is not None else secrets.token_bytes(32)
        self.require_initialized_exposure = bool(require_initialized_exposure)
        # Strict mode for real refund flows: Gate 1 refuses a processor refund until an open CUSTOMER_CREDIT
        # obligation for its payment is registered in the execution (REFUND_OBLIGATION_NOT_REGISTERED / _NOT_OPEN).
        # Off by default because the demonstration scenarios dispatch refunds that track no customer credit.
        self.require_registered_refund_obligation = bool(require_registered_refund_obligation)

        self.manifests: dict[str, dict[str, Any]] = copy.deepcopy(manifests or API_MANIFESTS)
        self.templates: dict[str, dict[str, Any]] = copy.deepcopy(templates or APPROVED_TEMPLATES)
        self.participant_manifest_index: dict[str, dict[str, Any]] = {
            m["participant_id"]: m for m in self.manifests.values()
        }

        self._owns_storage = storage_engine is None
        self.storage_engine: StorageBackend = storage_engine or create_storage_engine(":memory:", telemetry=self.telemetry)
        if self._owns_storage:
            weakref.finalize(self, self.storage_engine.close)

        self.verifier_registry = EvidenceVerifierRegistry(
            manifests=self.manifests,
            key_secrets=verifier_key_secrets,
            storage_engine=self.storage_engine,
            strict_manifest_freshness=strict_manifest_freshness,
            max_cache_entries=max_cache_entries,
            signer=evidence_signer,
            telemetry=self.telemetry
        )
        self.compiler = WorkflowCompiler(self.verifier_registry)
        self.gateway = CredentialHoldingGateway(
            self,
            credentials=gateway_credentials,
            adapter_registry=adapter_registry
        )
        self.exposure_manager = CreditExposureManager(
            storage_engine=self.storage_engine,
            verifier_registry=self.verifier_registry,
            max_cache_entries=max_cache_entries,
            telemetry=self.telemetry
        )
        self.compensation_controller = CompensationController(self)
        self.retry_controller = RetryController(self)

        # Bounded LRU caches + storage-authoritative outbox view & bounded ring buffer
        # prevent unbounded memory growth and stale cross-worker reads in long-running services.
        self.executions: BoundedLRUCache[tuple[str, str], ExecutionRecord] = BoundedLRUCache(max_size=max_cache_entries)
        self.compiled_plans: BoundedLRUCache[tuple[str, str], CompiledPlanResult] = BoundedLRUCache(max_size=max_cache_entries)
        self.dependency_obligations: BoundedLRUCache[str, DependencyObligationRecord] = BoundedLRUCache(max_size=max_cache_entries)
        self.alternatives: BoundedLRUCache[str, AlternativeRecord] = BoundedLRUCache(max_size=max_cache_entries)
        self.obligations: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.retained_obligations: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.satisfaction_links: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.inverse_plans: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.effect_evidence: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.issued_tokens: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.outbox: AuthoritativeOutboxView = AuthoritativeOutboxView(self.storage_engine, max_size=max_cache_entries)
        self.consumed_tokens: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.credit_exposure_ledger: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.evidence_lots: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(max_size=max_cache_entries)
        self.event_log: BoundedEventLog = BoundedEventLog(max_size=max_event_log_entries)
        # Thread-local execution context avoids cross-thread races on revision property lookups
        self._thread_local = threading.local()

        # Ablation / feature switches for research comparisons
        self.key_by_token = key_by_token
        self.disable_gate2_guards = disable_gate2_guards

    @property
    def sim_time(self) -> int:
        return self.clock.now()

    @sim_time.setter
    def sim_time(self, value: int) -> None:
        if isinstance(self.clock, SimulationClock):
            self.clock.current_time = int(value)
        else:
            raise TypeError(f"Cannot manually set sim_time on production ClockAuthority '{self.clock.authority_id}'")

    def revoke_signing_key(self, participant_id: str, key_id: str, reason: str = "") -> int:
        """
        Atomically revokes a participant signing key in the trust registry AND increments
        `trust_registry_epoch` so stale authorizations and unclaimed outbox items fail closed ([0045]).
        """
        new_epoch = self.verifier_registry.revoke_key(
            participant_id, key_id, reason=reason, sim_time=self.sim_time
        )
        self.log_event("TRUST_REGISTRY", "SIGNING_KEY_REVOKED", {
            "participant_id": participant_id,
            "key_id": key_id,
            "reason": reason,
            "new_trust_registry_epoch": new_epoch
        })
        return new_epoch

    @property
    def _last_execution_key(self) -> tuple[str, str] | None:
        return getattr(self._thread_local, "last_execution_key", None)

    @_last_execution_key.setter
    def _last_execution_key(self, val: tuple[str, str] | None) -> None:
        self._thread_local.last_execution_key = val

    def close(self):
        if self._owns_storage:
            self.storage_engine.close()

    # =========================================================================
    # AUTHORITATIVE REGISTRY & PER-EXECUTION REVISION PROPERTIES (Claims 6, 18, [0045]; P7 fix)
    # =========================================================================
    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> dict[str, int]:
        return self.storage_engine.get_execution_revisions(tenant_id, exec_id)

    @property
    def auth_revision(self) -> int:
        if self._last_execution_key:
            return self.storage_engine.get_execution_revisions(*self._last_execution_key)["auth_revision"]
        return self.storage_engine.get_registry_state()["auth_revision"]

    @auth_revision.setter
    def auth_revision(self, val: int):
        if self._last_execution_key:
            self.storage_engine.update_execution_revisions(*self._last_execution_key, sim_time=self.sim_time, auth_revision=int(val))
        else:
            self.storage_engine.update_registry_state(auth_revision=int(val), updated_at=self.sim_time)

    @property
    def evidence_revision(self) -> int:
        if self._last_execution_key:
            return self.storage_engine.get_execution_revisions(*self._last_execution_key)["evidence_revision"]
        return self.storage_engine.get_registry_state()["evidence_revision"]

    @evidence_revision.setter
    def evidence_revision(self, val: int):
        if self._last_execution_key:
            self.storage_engine.update_execution_revisions(*self._last_execution_key, sim_time=self.sim_time, evidence_revision=int(val))
        else:
            self.storage_engine.update_registry_state(evidence_revision=int(val), updated_at=self.sim_time)

    @property
    def trust_registry_epoch(self) -> int:
        return self.storage_engine.get_registry_state()["trust_registry_epoch"]

    @trust_registry_epoch.setter
    def trust_registry_epoch(self, val: int):
        self.storage_engine.update_registry_state(trust_registry_epoch=int(val), updated_at=self.sim_time)

    @property
    def verifier_revision(self) -> int:
        return self.storage_engine.get_registry_state()["verifier_revision"]

    @verifier_revision.setter
    def verifier_revision(self, val: int):
        self.storage_engine.update_registry_state(verifier_revision=int(val), updated_at=self.sim_time)

    @property
    def graph_revision(self) -> int:
        if self._last_execution_key:
            return self.storage_engine.get_execution_revisions(*self._last_execution_key)["graph_revision"]
        return self.storage_engine.get_registry_state()["graph_revision"]

    @graph_revision.setter
    def graph_revision(self, val: int):
        if self._last_execution_key:
            self.storage_engine.update_execution_revisions(*self._last_execution_key, sim_time=self.sim_time, graph_revision=int(val))
        else:
            self.storage_engine.update_registry_state(graph_revision=int(val), updated_at=self.sim_time)

    @property
    def policy_revision(self) -> int:
        return self.storage_engine.get_registry_state()["policy_revision"]

    @policy_revision.setter
    def policy_revision(self, val: int):
        self.storage_engine.update_registry_state(policy_revision=int(val), updated_at=self.sim_time)

    @property
    def manifest_revision(self) -> int:
        return self.storage_engine.get_registry_state()["manifest_revision"]

    @manifest_revision.setter
    def manifest_revision(self, val: int):
        self.storage_engine.update_registry_state(manifest_revision=int(val), updated_at=self.sim_time)

    @property
    def owner_epoch(self) -> int:
        if self._last_execution_key:
            return self.storage_engine.get_execution_revisions(*self._last_execution_key)["owner_epoch"]
        return self.storage_engine.get_registry_state()["owner_epoch"]

    def advance_owner_epoch(self, tenant_id: str, exec_id: str) -> tuple[bool, int]:
        """Advances per-execution owner epoch via conditional ledger update ([0024], Claim 7)."""
        self._last_execution_key = (tenant_id, exec_id)
        cur_epoch = self.storage_engine.get_execution_revisions(tenant_id, exec_id)["owner_epoch"]
        return self.storage_engine.advance_owner_epoch(tenant_id, exec_id, cur_epoch, self.sim_time)

    # =========================================================================
    # LOGGING & EXECUTION RECORDS
    # =========================================================================
    def log_event(self, source: str, event: str, details: dict[str, Any]):
        entry = {
            "step": self.event_log.next_step(),
            "sim_time": self.sim_time,
            "source": source,
            "event": event,
            "details": details
        }
        self.event_log.append(entry)
        self.storage_engine.append_event_log(self.sim_time, source, event, details)
        is_warn = any(tok in event for tok in ("REJECTED", "REVOKED", "TIMEOUT", "STALE", "BLOCKED", "UNTRUSTWORTHY"))
        emit_structured_log(
            _LEDGER_LOGGER,
            logging.WARNING if is_warn else logging.INFO,
            f"{source}.{event}",
            step=entry["step"],
            sim_time=entry["sim_time"],
            source=source,
            event_name=event,
            details=details,
        )
        self.telemetry.emit_event(
            f"{source}.{event}",
            {"step": entry["step"], "sim_time": entry["sim_time"], "source": source, "details": details},
        )

    def observe_open_obligations(self, tenant_id: str, exec_id: str) -> dict[str, Any]:
        """
        Inspects authoritative open/blocked obligations for `(tenant_id, exec_id)` and emits
        open-count and open-age observability gauges/histograms for SLO alerting.
        """
        now = self.sim_time
        all_obs = self.storage_engine.get_all_obligations(tenant_id, exec_id)
        open_items: list[dict[str, Any]] = []
        max_age = 0
        for ob_id, ob in all_obs.items():
            state = str(ob.get("state", ""))
            if state in (ObligationState.RESOLVED.value, ObligationState.SUPERSEDED.value):
                continue
            updated_at = int(ob.get("updated_at", now))
            age = max(0, now - updated_at)
            if age > max_age:
                max_age = age
            ob_type = str(ob.get("obligation_type") or ob.get("type") or "UNKNOWN")
            self.telemetry.observe(
                METRIC_OBLIGATIONS_OPEN_AGE,
                float(age),
                tags={"tenant_id": tenant_id, "obligation_type": ob_type, "state": state},
            )
            open_items.append({
                "obligation_id": ob_id,
                "obligation_type": ob_type,
                "state": state,
                "updated_at": updated_at,
                "age": age,
            })

        scope_tags = {"tenant_id": tenant_id, "execution_id": exec_id}
        self.telemetry.gauge(METRIC_OBLIGATIONS_OPEN_COUNT, float(len(open_items)), tags=scope_tags)
        self.telemetry.gauge(METRIC_OBLIGATIONS_MAX_OPEN_AGE, float(max_age), tags=scope_tags)
        emit_structured_log(
            _LEDGER_LOGGER,
            logging.INFO,
            "OBLIGATIONS_OPEN_AGE_OBSERVED",
            tenant_id=tenant_id,
            execution_id=exec_id,
            open_count=len(open_items),
            max_age=max_age,
            sim_time=now,
        )
        return {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "sim_time": now,
            "open_count": len(open_items),
            "max_age": max_age,
            "obligations": open_items,
        }

    def get_or_create_execution(self, tenant_id: str, exec_id: str) -> ExecutionRecord:
        self._last_execution_key = (tenant_id, exec_id)
        revs = self.storage_engine.get_execution_revisions(tenant_id, exec_id)
        key = (tenant_id, exec_id)
        if key not in self.executions:
            self.executions[key] = ExecutionRecord(
                tenant_id=tenant_id,
                execution_id=exec_id,
                graph_revision=revs["graph_revision"],
                policy_revision=revs["policy_revision"],
                manifest_revision=revs["manifest_revision"],
                verifier_revision=revs["verifier_revision"],
                auth_revision=revs["auth_revision"],
                evidence_revision=revs["evidence_revision"],
                trust_epoch=revs["trust_registry_epoch"],
                owner_epoch=revs["owner_epoch"],
                created_at=self.sim_time,
                updated_at=self.sim_time
            )
        else:
            rec = self.executions[key]
            rec.graph_revision = revs["graph_revision"]
            rec.policy_revision = revs["policy_revision"]
            rec.manifest_revision = revs["manifest_revision"]
            rec.verifier_revision = revs["verifier_revision"]
            rec.auth_revision = revs["auth_revision"]
            rec.evidence_revision = revs["evidence_revision"]
            rec.trust_epoch = revs["trust_registry_epoch"]
            rec.owner_epoch = revs["owner_epoch"]
            rec.updated_at = self.sim_time

        self.storage_engine.persist_execution(
            tenant_id=tenant_id,
            exec_id=exec_id,
            policy_ver=self.executions[key].policy_version,
            auth_rev=revs["auth_revision"],
            evidence_rev=revs["evidence_revision"],
            trust_epoch=revs["trust_registry_epoch"],
            sim_time=self.sim_time,
            graph_rev=revs["graph_revision"],
            policy_rev=revs["policy_revision"],
            manifest_rev=revs["manifest_revision"],
            verifier_rev=revs["verifier_revision"],
            owner_epoch=revs["owner_epoch"]
        )
        return self.executions[key]

    # =========================================================================
    # STEP 1(a): WORKFLOW GRAPH COMPILATION & RECOMPILATION (Claims 1(a), 5, 7, 9, 20)
    # =========================================================================
    def compile_workflow(
        self,
        tenant_id: str,
        exec_id: str,
        graph_spec: dict[str, Any],
        policy_spec: dict[str, Any],
        preserve_existing_obligations: bool = False
    ) -> CompiledPlanResult:
        """
        Compiles workflow graph, versioned policy, and capability manifests into:
        - First dependency obligation for first successor (accepting alternative repair predicate)
        - Second dependency obligation for second successor (requiring original effect predicate)
        - Separately stored original-effect obligation sharing the subject scope (Claim 1(a)).
        Persists obligations lacking a manifest-supported verifier as CONFLICT_BLOCKED (Claim 5, fixes I-07).
        """
        res = self.compiler.compile(tenant_id, exec_id, graph_spec, policy_spec)
        if not res.success:
            self.log_event("COMPILER", "COMPILATION_REJECTED", {"error": res.rejection_error})
            return res

        self.compiled_plans[(tenant_id, exec_id)] = res
        self._last_execution_key = (tenant_id, exec_id)

        # Persist compiled plan metadata (including repair_participant_id and serialized predicate_trees for restart durability!)
        plan_payload = {
            "compilation_digest": res.compilation_digest,
            "original_obligation_id": res.original_obligation.obligation_id if res.original_obligation else None,
            "original_predicate_id": res.original_obligation.predicate_name if res.original_obligation else None,
            "blocked_obligations": res.blocked_obligations,
            "dependency_obligations": {
                k: {
                    "obligation_id": v.obligation_id,
                    "predecessor_id": v.predecessor_id,
                    "successor_id": v.successor_id,
                    "predicate_id": v.predicate_id,
                    "subject_set_digest": v.subject_set_digest,
                    "accepted_alternatives": v.accepted_alternatives,
                    "required_operation": v.required_operation,
                    "required_template_id": v.required_template_id,
                    "required_status_code": v.required_status_code,
                    "original_obligation_id": v.original_obligation_id,
                    "logical_occurrence_id": derive_logical_occurrence_id(tenant_id, exec_id, v.successor_id),
                }
                for k, v in res.dependency_obligations.items()
            },
            "alternatives": {
                k: {
                    "alternative_id": v.alternative_id,
                    "obligation_id": v.obligation_id,
                    "repair_route": v.repair_route,
                    "repair_participant_id": v.repair_participant_id,
                    "alternative_predicate_id": v.alternative_predicate_id,
                    "action_scope": v.action_scope,
                    "verifier_id": v.verifier_id,
                    "residual_obligation_rule": v.residual_obligation_rule,
                }
                for k, v in res.alternatives.items()
            },
            "predicate_trees": {
                k: predicate_node_to_dict(v)
                for k, v in res.predicate_trees.items()
            }
        }
        # Persist compiled plan, execution revisions, original-effect obligation, and all dependency
        # obligations together in ONE atomic BEGIN IMMEDIATE transaction (prevents partial compile state on crash).
        obligations_to_persist: list[dict[str, Any]] = []
        if res.original_obligation:
            orig = res.original_obligation
            orig_state = (
                ObligationState.CONFLICT_BLOCKED.value
                if orig.obligation_id in res.blocked_obligations
                else orig.state.value
            )
            obligations_to_persist.append({
                "obligation_id": orig.obligation_id,
                "ob_type": orig.obligation_type,
                "subject_scope": orig.subject_scope,
                "predicate_name": orig.predicate_name,
                "state": orig_state,
                "resolution_verifier": orig.resolution_verifier,
                "owner_id": orig.owner_id,
                "version": orig.version,
                "subject_set_digest": orig.subject_set_digest,
                "predecessor_id": orig.predecessor_id,
            })

        for dep_id, dep in res.dependency_obligations.items():
            dep_state = (
                ObligationState.CONFLICT_BLOCKED.value
                if dep_id in res.blocked_obligations
                else ObligationState.OPEN.value
            )
            obligations_to_persist.append({
                "obligation_id": dep.obligation_id,
                "ob_type": "DEPENDENCY_OBLIGATION",
                "subject_scope": dep.subject_scope,
                "predicate_name": dep.predicate_id,
                "state": dep_state,
                "resolution_verifier": dep.verifier_id,
                "owner_id": "COMPILER",
                "version": 1,
                "subject_set_digest": dep.subject_set_digest,
                "predecessor_id": dep.predecessor_id,
                "successor_id": dep.successor_id,
                "accepted_alternatives": dep.accepted_alternatives,
                "original_obligation_id": dep.original_obligation_id or "",
            })

        persisted = self.storage_engine.atomic_persist_compiled_workflow(
            tenant_id=tenant_id,
            exec_id=exec_id,
            graph_revision=res.graph_revision,
            policy_revision=res.policy_revision,
            manifest_revision=res.manifest_revision,
            compilation_digest=res.compilation_digest,
            plan_payload=plan_payload,
            obligations=obligations_to_persist,
            sim_time=self.sim_time,
            preserve_existing_state=preserve_existing_obligations,
        )

        # Synchronize in-memory caches from the single committed transaction without issuing extra commits.
        revs = persisted["revisions"]
        exec_key = (tenant_id, exec_id)
        if exec_key not in self.executions:
            self.executions[exec_key] = ExecutionRecord(
                tenant_id=tenant_id,
                execution_id=exec_id,
                graph_revision=revs["graph_revision"],
                policy_revision=revs["policy_revision"],
                manifest_revision=revs["manifest_revision"],
                verifier_revision=revs["verifier_revision"],
                auth_revision=revs["auth_revision"],
                evidence_revision=revs["evidence_revision"],
                trust_epoch=revs["trust_registry_epoch"],
                owner_epoch=revs["owner_epoch"],
                created_at=self.sim_time,
                updated_at=self.sim_time,
            )
        else:
            rec = self.executions[exec_key]
            rec.graph_revision = revs["graph_revision"]
            rec.policy_revision = revs["policy_revision"]
            rec.manifest_revision = revs["manifest_revision"]
            rec.verifier_revision = revs["verifier_revision"]
            rec.auth_revision = revs["auth_revision"]
            rec.evidence_revision = revs["evidence_revision"]
            rec.trust_epoch = revs["trust_registry_epoch"]
            rec.owner_epoch = revs["owner_epoch"]
            rec.updated_at = self.sim_time

        persisted_obs = persisted["obligations"]
        if res.original_obligation:
            persisted_orig = persisted_obs.get(res.original_obligation.obligation_id)
            if persisted_orig:
                self.retained_obligations[res.original_obligation.obligation_id] = persisted_orig
                self.obligations[res.original_obligation.obligation_id] = persisted_orig

        for dep_id, dep in res.dependency_obligations.items():
            self.dependency_obligations[dep_id] = dep

        for alt_id, alt in res.alternatives.items():
            self.alternatives[alt_id] = alt

        self.log_event("COMPILER", "WORKFLOW_PLAN_COMPILED", {
            "compilation_digest": res.compilation_digest,
            "original_obligation": res.original_obligation.obligation_id if res.original_obligation else None,
            "dependency_obligations": list(res.dependency_obligations.keys()),
            "alternatives": list(res.alternatives.keys()),
            "blocked_obligations": res.blocked_obligations
        })
        return res

    def occurrence_id_for(self, tenant_id: str, exec_id: str, successor_id: str, logical_action: str = "primary") -> str:
        """Compiler-derived logical occurrence id, stable across token refresh, replacement and recompilation (Claim 7)."""
        return derive_logical_occurrence_id(tenant_id, exec_id, successor_id, logical_action)

    def recompile_workflow_preserving_occurrences(
        self,
        tenant_id: str,
        exec_id: str,
        new_graph_spec: dict[str, Any],
        new_policy_spec: dict[str, Any]
    ) -> CompiledPlanResult:
        """
        Recompiles a changed graph or policy under a new graph revision while importing
        existing durable occurrence mappings AND preserving existing obligation states
        (e.g., CONFLICT_BLOCKED / RESOLVED) without allocating a second occurrence
        (Claims 7, 20, [0071]; Fixes Probe I-08).
        """
        res = self.compile_workflow(
            tenant_id, exec_id, new_graph_spec, new_policy_spec,
            preserve_existing_obligations=True
        )
        durable_occs = [
            row["occurrence_id"]
            for row in self.storage_engine.list_outbox_occurrences(tenant_id, exec_id)
        ]
        self.log_event("COMPILER", "GRAPH_RECOMPILED_OCCURRENCES_IMPORTED", {
            "new_graph_revision": self.graph_revision,
            "preserved_occurrences": durable_occs
        })
        return res

    # =========================================================================
    # STEP 1(b)–(c): EVIDENCE VERIFICATION & ATOMIC QUALIFICATION TRANSACTION
    # =========================================================================
    def verify_and_qualify_repair(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        first_dependency_obligation_id: str,
        original_obligation_id: str,
        alternative_id: str,
        repair_participant_id: str,
        verifier_id: str,
        predicate_tree: PredicateNode,
        repair_evidence: dict[str, Any],
        subject_scope: dict[str, Any],
        successor_occurrence_id: str = "*",
        valid_until: int = 100
    ) -> dict[str, Any]:
        """
        Claim 1(b)–(c), 15, 18, 19; [0043]:
        1. Confirms that alternative_id is explicitly authorized in the compiled policy/dependency
           obligation for first_dependency_obligation_id (Fixes Probe I-03).
        2. Verifies authenticated repair evidence using the manifest-selected registered verifier,
           without treating repair evidence as proof of the original effect predicate (Fixes Probe I-02).
        3. In ONE atomic SQLite transaction, persists evidence (append-only), stores the scoped
           satisfaction link (including obligation_id, ticket_id, assigned_owner), retains the
           original-effect obligation as unresolved, and advances auth_revision (and evidence_revision).
        """
        # 1. Verify alternative authorization against compiled dependency obligation (Fixes Probe I-03, P2)
        self._last_execution_key = (tenant_id, exec_id)
        dep_ob = self.storage_engine.get_obligation(tenant_id, exec_id, first_dependency_obligation_id)
        if not dep_ob or dep_ob.get("obligation_type") != "DEPENDENCY_OBLIGATION":
            self.log_event("QUALIFICATION", "UNCOMPILED_DEPENDENCY_OBLIGATION_REJECTED", {
                "first_dependency_obligation_id": first_dependency_obligation_id,
                "alternative_id": alternative_id
            })
            return {
                "success": False,
                "error": "DEPENDENCY_OBLIGATION_NOT_COMPILED",
                "obligation_id": first_dependency_obligation_id
            }
        # M3 fix: the satisfaction link must name the original-effect obligation this dependency
        # obligation was compiled against, never a caller-chosen one.
        compiled_orig = dep_ob.get("original_obligation_id") or (
            self.dependency_obligations[first_dependency_obligation_id].original_obligation_id
            if first_dependency_obligation_id in self.dependency_obligations else ""
        )
        if compiled_orig and compiled_orig != original_obligation_id:
            self.log_event("QUALIFICATION", "ORIGINAL_OBLIGATION_MISMATCH_REJECTED", {
                "first_dependency_obligation_id": first_dependency_obligation_id,
                "compiled_original_obligation_id": compiled_orig,
                "supplied_original_obligation_id": original_obligation_id
            })
            return {
                "success": False,
                "error": "ORIGINAL_OBLIGATION_MISMATCH",
                "compiled_original_obligation_id": compiled_orig
            }
        accepted_alts = dep_ob.get("accepted_alternatives", [])
        if alternative_id not in accepted_alts:
            self.log_event("QUALIFICATION", "UNAUTHORIZED_ALTERNATIVE_REJECTED", {
                "first_dependency_obligation_id": first_dependency_obligation_id,
                "alternative_id": alternative_id,
                "accepted_alternatives": accepted_alts
            })
            return {
                "success": False,
                "error": "ALTERNATIVE_NOT_AUTHORIZED_FOR_OBLIGATION",
                "alternative_id": alternative_id
            }

        # P2 fix: enforce the compiled AlternativeRecord's verifier_id, repair_participant_id, and predicate_tree
        # read durably from compiled_plans (survives coordinator restart; prevents caller verifier/predicate substitution).
        latest_plan = self.storage_engine.get_latest_compiled_plan(tenant_id, exec_id)
        plan_json = latest_plan["plan_json"] if latest_plan else {}
        compiled_alt = plan_json.get("alternatives", {}).get(alternative_id)
        if compiled_alt:
            if compiled_alt.get("verifier_id") and verifier_id != compiled_alt["verifier_id"]:
                return {
                    "success": False,
                    "error": "ALTERNATIVE_VERIFIER_MISMATCH",
                    "expected_verifier": compiled_alt["verifier_id"]
                }
            if compiled_alt.get("repair_participant_id") and repair_participant_id != compiled_alt["repair_participant_id"]:
                return {
                    "success": False,
                    "error": "ALTERNATIVE_PARTICIPANT_MISMATCH",
                    "expected_participant": compiled_alt["repair_participant_id"]
                }
            alt_pred_id = compiled_alt.get("alternative_predicate_id")
            compiled_trees = plan_json.get("predicate_trees", {})
            if alt_pred_id and alt_pred_id in compiled_trees and predicate_node_to_dict(predicate_tree) != compiled_trees[alt_pred_id]:
                return {
                    "success": False,
                    "error": "ALTERNATIVE_PREDICATE_MISMATCH",
                    "expected_predicate_id": alt_pred_id
                }

        # 2. Verify repair evidence via manifest-selected registered verifier (Claim 1(b), 4, 5)
        ok, verify_reason = self.verifier_registry.verify_evidence(
            participant_id=repair_participant_id,
            verifier_id=verifier_id,
            predicate_tree=predicate_tree,
            evidence=repair_evidence,
            current_time=self.sim_time,
            require_temporal_closure=False
        )
        if not ok:
            self.log_event("VERIFIER", "REPAIR_EVIDENCE_REJECTED", {
                "edge_id": edge_id,
                "verifier_id": verifier_id,
                "reason": verify_reason
            })
            return {"success": False, "error": "REPAIR_EVIDENCE_VERIFICATION_FAILED", "details": verify_reason}

        ev_id = repair_evidence.get("evidence_id") or repair_evidence.get("ticket_id") or f"ev_{len(self.effect_evidence)+1}"
        subj_digest = (
            repair_evidence.get("subject_set_digest")
            or repair_evidence.get("subject_digest")
            or subject_scope.get("subject_set_digest", "")
        )
        if dep_ob.get("subject_set_digest") and subj_digest != dep_ob["subject_set_digest"]:
            return {"success": False, "error": "SUBJECT_SCOPE_DIGEST_MISMATCH"}

        ev_rec = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": repair_participant_id,
            "stable_operation_id": repair_evidence.get("stable_operation_id", f"op_repair_{ev_id}"),
            "request_digest": repair_evidence.get("request_digest", ""),
            "effect_or_outcome": repair_evidence.get("status", "OPEN"),
            "resource_scope": subject_scope,
            "subject_set_digest": subj_digest,
            "resource_version": repair_evidence.get("resource_version", 1),
            "observation_sequence": None,
            "contract_revision": 1,
            "closure_data": repair_evidence.get("closure_data", {}),
            "key_id": repair_evidence["key_id"],
            "signature": repair_evidence["signature"],
            "admitted": True,
            "valid_until": repair_evidence.get("valid_until", valid_until),
            "payload": copy.deepcopy(repair_evidence),
            "observed_time": self.sim_time
        }

        # Ensure original-effect obligation remains unresolved (OPEN or CONFLICT_BLOCKED).
        # Probe 3 / [0043] fix: if the original-effect obligation is ALREADY verified RESOLVED,
        # reject late repair qualification rather than downgrading RESOLVED back to CONFLICT_BLOCKED!
        orig_ob = self._get_obligation(tenant_id, exec_id, original_obligation_id)
        if not orig_ob:
            orig_ob = {
                "obligation_id": original_obligation_id,
                "type": "ORIGINAL_EFFECT",
                "state": ObligationState.CONFLICT_BLOCKED.value,
                "subject_scope": subject_scope,
                "subject_set_digest": subj_digest,
                "predicate_name": original_obligation_id,
                "resolution_verifier": "VERIFIER_HOST_RECOVERY",
                "owner_id": repair_evidence.get("assigned_owner", "COORDINATOR"),
                "version": 1
            }
        else:
            orig_ob = copy.deepcopy(orig_ob)
            if orig_ob.get("state") == ObligationState.RESOLVED.value:
                self.log_event("QUALIFICATION", "LATE_REPAIR_ON_RESOLVED_OBLIGATION_REJECTED", {
                    "edge_id": edge_id,
                    "original_obligation_id": original_obligation_id
                })
                return {
                    "success": False,
                    "error": "ORIGINAL_OBLIGATION_ALREADY_RESOLVED",
                    "obligation_id": original_obligation_id
                }
            if "assigned_owner" in repair_evidence:
                orig_ob["owner_id"] = repair_evidence["assigned_owner"]

        link_record = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "successor_occurrence_id": successor_occurrence_id,
            "edge_id": edge_id,
            "obligation_id": first_dependency_obligation_id,
            "first_dependency_obligation_id": first_dependency_obligation_id,
            "alternative_id": alternative_id,
            "original_obligation_id": original_obligation_id,
            "subject_digest": subj_digest,
            "subject_scope": copy.deepcopy(subject_scope),
            "repair_operation_id": ev_rec["stable_operation_id"],
            "evidence_ids": [ev_id],
            "ticket_id": repair_evidence.get("ticket_id", ev_id),
            "assigned_owner": repair_evidence.get("assigned_owner", ""),
            "verification_revision": self.verifier_revision,
            "valid_until": ev_rec["valid_until"]
        }

        # 3. Single atomic SQLite transaction: evidence + link + retained obligation + auth_revision++ (Claim 1(c), 18)
        try:
            new_auth_rev, new_ev_rev = self.storage_engine.atomic_qualify_satisfaction_link(
                link=link_record,
                retained_obligation=orig_ob,
                evidence_record=ev_rec,
                sim_time=self.sim_time
            )
        except ValueError as exc:
            if str(exc) == "ORIGINAL_OBLIGATION_ALREADY_RESOLVED":
                return {
                    "success": False,
                    "error": "ORIGINAL_OBLIGATION_ALREADY_RESOLVED",
                    "obligation_id": original_obligation_id
                }
            raise

        self.effect_evidence[ev_id] = ev_rec
        self.satisfaction_links[edge_id] = link_record
        self.retained_obligations[original_obligation_id] = orig_ob
        self.obligations[original_obligation_id] = orig_ob
        self.get_or_create_execution(tenant_id, exec_id)

        self.log_event("QUALIFICATION", "ATOMIC_SATISFACTION_LINK_COMMITTED", {
            "edge_id": edge_id,
            "first_dependency_obligation_id": first_dependency_obligation_id,
            "original_obligation_id": original_obligation_id,
            "original_obligation_state": orig_ob["state"],
            "evidence_ids": [ev_id],
            "new_auth_revision": new_auth_rev,
            "new_evidence_revision": new_ev_rev
        })
        return {
            "success": True,
            "satisfaction_link": copy.deepcopy(link_record),
            "retained_obligation": copy.deepcopy(orig_ob),
            "auth_revision": new_auth_rev,
            "evidence_revision": new_ev_rev
        }

    # =========================================================================
    # VERIFIED ORIGINAL-OBLIGATION RESOLUTION (Claims 13, 18)
    # =========================================================================
    def resolve_original_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        participant_id: str,
        verifier_id: str,
        predicate_tree: PredicateNode,
        resolution_evidence: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Resolves an original-effect or restoration obligation ONLY after:
        1. Checking that the obligation exists and enforcing its compiled resolution_verifier,
           subject_set_digest, and compiled predicate tree (P1 fix, Claims 1(b), 13, 14).
        2. Running the manifest-selected registered verifier with require_proves_original_effect=True
           and require_temporal_closure=True (so repair or processor-status verifiers can NEVER
           resolve an original-effect or customer-credit obligation).

        CUSTOMER_CREDIT obligations are refused here: they need the credit identity, amount and destination
        checks that only verify_and_resolve_customer_credit() performs.
        """
        self._last_execution_key = (tenant_id, exec_id)
        existing = self._get_obligation(tenant_id, exec_id, obligation_id)
        if not existing:
            return {"success": False, "error": "OBLIGATION_NOT_FOUND", "obligation_id": obligation_id}

        compiled_verifier = existing.get("resolution_verifier", "")
        if compiled_verifier and compiled_verifier not in ("VERIFIER_DEFAULT", "DEFAULT_VERIFIER") and verifier_id != compiled_verifier:
            self.log_event("VERIFIER", "ORIGINAL_OBLIGATION_VERIFIER_MISMATCH", {
                "obligation_id": obligation_id,
                "expected_verifier": compiled_verifier,
                "supplied_verifier": verifier_id
            })
            return {
                "success": False,
                "error": "RESOLUTION_VERIFIER_MISMATCH",
                "expected_verifier": compiled_verifier
            }

        compiled_subj_digest = existing.get("subject_set_digest", "")
        if compiled_subj_digest and resolution_evidence.get("subject_set_digest") != compiled_subj_digest:
            return {
                "success": False,
                "error": "RESOLUTION_SUBJECT_SCOPE_MISMATCH",
                "expected_subject_set_digest": compiled_subj_digest
            }

        latest_plan = self.storage_engine.get_latest_compiled_plan(tenant_id, exec_id)
        if latest_plan:
            plan_json = latest_plan["plan_json"]
            pred_name = existing.get("predicate_name", "")
            compiled_trees = plan_json.get("predicate_trees", {})
            if pred_name and pred_name in compiled_trees and predicate_node_to_dict(predicate_tree) != compiled_trees[pred_name]:
                return {
                    "success": False,
                    "error": "RESOLUTION_PREDICATE_MISMATCH",
                    "expected_predicate_id": pred_name
                }

        ok, reason = self.verifier_registry.verify_evidence(
            participant_id=participant_id,
            verifier_id=verifier_id,
            predicate_tree=predicate_tree,
            evidence=resolution_evidence,
            current_time=self.sim_time,
            require_temporal_closure=True,
            require_proves_original_effect=True
        )
        if not ok:
            self.log_event("VERIFIER", "ORIGINAL_OBLIGATION_RESOLUTION_REJECTED", {
                "obligation_id": obligation_id,
                "verifier_id": verifier_id,
                "reason": reason
            })
            return {"success": False, "error": "RESOLUTION_VERIFICATION_FAILED", "details": reason}

        if existing.get("obligation_type") == "CUSTOMER_CREDIT":
            self.log_event("VERIFIER", "ORIGINAL_OBLIGATION_RESOLUTION_REJECTED", {
                "obligation_id": obligation_id,
                "verifier_id": verifier_id,
                "reason": "CUSTOMER_CREDIT_REQUIRES_ISSUER_POSTING_VERIFICATION"
            })
            return {
                "success": False,
                "error": "CUSTOMER_CREDIT_REQUIRES_ISSUER_POSTING_VERIFICATION",
                "obligation_id": obligation_id
            }

        ev_id = resolution_evidence.get("evidence_id") or f"ev_res_{obligation_id}_{self.sim_time}"
        ev_rec = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": participant_id,
            "stable_operation_id": resolution_evidence.get("stable_operation_id", f"op_resolve_{obligation_id}"),
            "request_digest": resolution_evidence.get("request_digest", ""),
            "effect_or_outcome": "RESOLVED",
            "resource_scope": resolution_evidence.get("resource_scope", {}),
            "subject_set_digest": resolution_evidence.get("subject_set_digest", ""),
            "resource_version": resolution_evidence.get("resource_version", 1),
            "observation_sequence": None,
            "contract_revision": 1,
            "closure_data": resolution_evidence.get("closure_data", {}),
            "key_id": resolution_evidence["key_id"],
            "signature": resolution_evidence["signature"],
            "admitted": True,
            "valid_until": resolution_evidence.get("valid_until", self.sim_time + 300),
            "payload": copy.deepcopy(resolution_evidence),
            "observed_time": self.sim_time
        }
        # Single atomic SQLite transaction: evidence + RESOLVED transition + evidence_rev++ + auth_rev++
        res_ok, res_err, new_auth_rev, new_ev_rev = self.storage_engine.atomic_resolve_original_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id=obligation_id,
            verifier_id=verifier_id,
            evidence_record=ev_rec,
            sim_time=self.sim_time
        )
        if not res_ok:
            return {"success": False, "error": res_err or "OBLIGATION_NOT_FOUND", "obligation_id": obligation_id}
        self.effect_evidence[ev_id] = ev_rec
        updated = self.storage_engine.get_obligation(tenant_id, exec_id, obligation_id)
        if updated:
            self.obligations[obligation_id] = updated
            if obligation_id in self.retained_obligations or updated.get("obligation_type") in ("ORIGINAL_EFFECT", "HOST_RECOVERY"):
                self.retained_obligations[obligation_id] = updated
        self.get_or_create_execution(tenant_id, exec_id)

        self.log_event("OBLIGATION", "ORIGINAL_OBLIGATION_VERIFIED_RESOLVED", {
            "obligation_id": obligation_id,
            "evidence_id": ev_id,
            "new_auth_revision": new_auth_rev,
            "new_evidence_revision": new_ev_rev
        })
        return {
            "success": True,
            "obligation_id": obligation_id,
            "state": ObligationState.RESOLVED.value,
            "evidence_id": ev_id,
            "auth_revision": new_auth_rev,
            "evidence_revision": new_ev_rev
        }

    # =========================================================================
    # STEP 1(d): PERMISSION EVALUATOR (Claim 1(d), [0041]–[0042], [0044])
    # =========================================================================
    def evaluate_continuation_permissions(
        self,
        tenant_id: str,
        exec_id: str,
        first_edge_id: str,
        original_obligation_id: str
    ) -> dict[str, Any]:
        link = self._get_satisfaction_link(tenant_id, exec_id, first_edge_id)
        orig = self._get_obligation(tenant_id, exec_id, original_obligation_id)
        orig_state = orig.get("state") if orig else "OPEN"
        orig_resolved = (orig_state == ObligationState.RESOLVED.value)

        link_valid = bool(
            link
            and link.get("original_obligation_id") == original_obligation_id
            and link.get("valid_until", 0) > self.sim_time
            and not orig_resolved
        )

        first_constraints: dict[str, Any] = {}
        if link and link.get("obligation_id"):
            dep = self.dependency_obligations.get(link["obligation_id"])
            if dep:
                first_constraints = {
                    "required_operation": dep.required_operation,
                    "required_template_id": dep.required_template_id,
                    "required_status_code": dep.required_status_code,
                    "verified_ticket_id": link.get("ticket_id"),
                    "verified_assigned_owner": link.get("assigned_owner")
                }
            else:
                # P3 fix: fall back durably to compiled_plans in SQLite after coordinator restart
                dur_dep = self.storage_engine.get_dependency_obligation_constraints(tenant_id, exec_id, link["obligation_id"])
                if dur_dep:
                    first_constraints = {
                        "required_operation": dur_dep.get("required_operation"),
                        "required_template_id": dur_dep.get("required_template_id"),
                        "required_status_code": dur_dep.get("required_status_code"),
                        "verified_ticket_id": link.get("ticket_id"),
                        "verified_assigned_owner": link.get("assigned_owner")
                    }

        revs = self.storage_engine.get_execution_revisions(tenant_id, exec_id)
        return {
            "first_successor_status": "READY_BY_ALTERNATIVE" if link_valid else "BLOCKED",
            "first_successor_permitted": link_valid,
            "first_successor_constraints": first_constraints,
            "second_successor_status": "PERMITTED" if orig_resolved else "BLOCKED_BY_ORIGINAL_OBLIGATION",
            "second_successor_permitted": orig_resolved,
            "original_obligation_id": original_obligation_id,
            "original_obligation_state": orig_state,
            "auth_revision": revs["auth_revision"]
        }

    # =========================================================================
    # STEP 1(e): BOUND AUTHORIZATION TOKEN ISSUER (Claim 1(e), 8, [0067])
    # =========================================================================
    @staticmethod
    def _compute_token_canonical_digest(token_fields: dict[str, Any]) -> str:
        canonical_binding = json.dumps({
            "token_id": token_fields["token_id"],
            "issuer": token_fields["issuer"],
            "audience": token_fields["audience"],
            "tenant_id": token_fields["tenant_id"],
            "execution_id": token_fields["execution_id"],
            "occurrence_id": token_fields["occurrence_id"],
            "operation": token_fields["operation"],
            "request_constraints": token_fields["request_constraints"],
            "recipient": token_fields.get("recipient"),
            "required_edge_id": token_fields.get("required_edge_id"),
            "satisfaction_link_evidence": token_fields.get("satisfaction_link_evidence", []),
            "blocking_obligation_id": token_fields.get("blocking_obligation_id"),
            "unresolved_obligation_state": token_fields.get("unresolved_obligation_state"),
            "revisions": {
                "auth_revision": token_fields["auth_revision"],
                "evidence_revision": token_fields["evidence_revision"],
                "trust_epoch": token_fields["trust_epoch"],
                "verifier_revision": token_fields["verifier_revision"],
                "graph_revision": token_fields["graph_revision"],
                "policy_revision": token_fields["policy_revision"],
                "manifest_revision": token_fields["manifest_revision"]
            },
            "expiry": token_fields["expiry"]
        }, sort_keys=True)
        return hashlib.sha256(canonical_binding.encode("utf-8")).hexdigest()

    def issue_authorization_token(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        participant_id: str,
        op_name: str,
        params: dict[str, Any],
        token_id: str | None = None,
        required_edge_id: str | None = None,
        blocking_obligation_id: str | None = None,
        expiry: int | None = None,
        recipient: str | None = None
    ) -> dict[str, Any]:
        """
        Issues a single-use authorization token bound via canonical SHA-256 digest and HMAC
        signature to current revisions, satisfaction link, unresolved original-effect obligation,
        logical occurrence identifier, notification recipient (when applicable), and exact request
        constraints (Claim 1(e), 3, 8, [0067]; P5 & P7 fixes).
        Expiry is capped to no later than the earliest supporting-witness validity deadline.
        """
        self._last_execution_key = (tenant_id, exec_id)
        with self._token_seq_lock:
            self._token_seq += 1
            seq_num = self._token_seq
        # M4 fix: default token ids carry a random component so a replacement coordinator (whose
        # in-memory sequence restarts at 1) never collides with already-consumed token ids.
        t_id = token_id or f"TOK_{exec_id}_{occurrence_id}_{seq_num}_{uuid.uuid4().hex[:12]}"

        # P5 fix: bind notification recipient into the cryptographically signed authorization token.
        bound_recipient = recipient
        if participant_id == "service_notification_v1":
            bound_recipient = recipient if recipient is not None else DEFAULT_NOTIFICATION_RECIPIENT
            if not isinstance(bound_recipient, str) or not bound_recipient.strip():
                raise ValueError("INVALID_RECIPIENT: notification recipient must be a non-empty string")

        link = self._get_satisfaction_link(tenant_id, exec_id, required_edge_id, successor_occurrence_id=occurrence_id) if required_edge_id else None
        orig = self._get_obligation(tenant_id, exec_id, blocking_obligation_id) if blocking_obligation_id else None

        # Derive deadline no later than earliest supporting-witness deadline (Claim 8, [0067])
        witness_deadlines: list[int] = []
        if link:
            witness_deadlines.append(int(link.get("valid_until", 100)))
            for ev_id in link.get("evidence_ids", []):
                ev_db = self.storage_engine.get_effect_evidence(ev_id) or self.effect_evidence.get(ev_id)
                if ev_db and ev_db.get("valid_until") is not None:
                    witness_deadlines.append(int(ev_db["valid_until"]))
        if expiry is not None:
            witness_deadlines.append(int(expiry))
        effective_expiry = min(witness_deadlines) if witness_deadlines else (self.sim_time + 100)

        revs = self.storage_engine.get_execution_revisions(tenant_id, exec_id)
        token_obj: dict[str, Any] = {
            "token_id": t_id,
            "issuer": "COORDINATOR_AUTHORITY",
            "audience": participant_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "participant_id": participant_id,
            "operation": op_name,
            "request_constraints": copy.deepcopy(params),
            "recipient": bound_recipient,
            "required_edge_id": required_edge_id,
            "satisfaction_link_evidence": list(link.get("evidence_ids", [])) if link else [],
            "blocking_obligation_id": blocking_obligation_id,
            "unresolved_obligation_state": orig.get("state") if orig else None,
            "auth_revision": revs["auth_revision"],
            "evidence_revision": revs["evidence_revision"],
            "trust_epoch": revs["trust_registry_epoch"],
            "verifier_revision": revs["verifier_revision"],
            "graph_revision": revs["graph_revision"],
            "policy_revision": revs["policy_revision"],
            "manifest_revision": revs["manifest_revision"],
            "expiry": effective_expiry
        }
        canonical_digest = self._compute_token_canonical_digest(token_obj)
        signature = hmac.new(self._signing_secret, canonical_digest.encode("utf-8"), hashlib.sha256).hexdigest()
        token_obj["canonical_digest"] = canonical_digest
        token_obj["signature"] = signature

        self.issued_tokens[t_id] = copy.deepcopy(token_obj)
        return token_obj

    # =========================================================================
    # OBLIGATIONS, INVERSE PLANS, DISPUTE & CREDIT HELPERS
    # =========================================================================
    def _get_obligation(self, tenant_id: str, exec_id: str, ob_id: str) -> dict[str, Any] | None:
        d = self.storage_engine.get_obligation(tenant_id, exec_id, ob_id)
        if d:
            return d
        return self.retained_obligations.get(ob_id) or self.obligations.get(ob_id)

    def _get_all_obligations(self, tenant_id: str, exec_id: str) -> dict[str, dict[str, Any]]:
        return self.storage_engine.get_all_obligations(tenant_id, exec_id)

    def _get_satisfaction_link(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        successor_occurrence_id: str | None = None
    ) -> dict[str, Any] | None:
        d = self.storage_engine.get_satisfaction_link(
            tenant_id, exec_id, edge_id, successor_occurrence_id=successor_occurrence_id
        )
        if d:
            return d
        if successor_occurrence_id is None:
            return self.satisfaction_links.get(edge_id)
        cached = self.satisfaction_links.get(edge_id)
        if cached and cached.get("successor_occurrence_id") in (successor_occurrence_id, "*"):
            return cached
        return None

    def register_obligation(self, tenant_id: str, exec_id: str, obligation_id: str, ob_data: dict[str, Any]) -> dict[str, Any]:
        """
        Public entry point: registers or updates an obligation and atomically advances auth_revision
        on state transitions or when registering a new blocking obligation (Claims 1(c), 13, 18).
        Direct transition to RESOLVED is accepted only for PROOF_FREE_OBLIGATION_TYPES. For every other type,
        including an unknown or misspelled one, it is REJECTED here regardless of any evidence identifier
        supplied: the only resolution paths are
        resolve_original_obligation() and verify_and_resolve_customer_credit(), which run the
        manifest-selected verifier (M2 fix: admitted-but-unrelated evidence, e.g. repair evidence,
        must never resolve the original-effect obligation).
        """
        existing = self._get_obligation(tenant_id, exec_id, obligation_id)
        ob_type = (
            ob_data.get("type") or ob_data.get("obligation_type")
            or (existing.get("obligation_type") if existing else "ORIGINAL_EFFECT")
        )
        # Both types count, so a caller cannot lift this rule by supplying a different one. The stored type is read
        # from storage because the in-memory fallback of _get_obligation() is not scoped to one execution.
        stored = self.storage_engine.get_obligation(tenant_id, exec_id, obligation_id)
        ob_types = {ob_type, stored["obligation_type"]} if stored else {ob_type}
        if (
            ob_data.get("state", "OPEN") == ObligationState.RESOLVED.value
            and not ob_types <= PROOF_FREE_OBLIGATION_TYPES
        ):
            return self._reject_unverified_resolution(obligation_id)
        try:
            return self._register_obligation_unchecked(tenant_id, exec_id, obligation_id, ob_data)
        except ValueError as exc:
            if str(exc) != UNVERIFIED_RESOLUTION_ERROR:
                raise
            return self._reject_unverified_resolution(obligation_id)

    def _reject_unverified_resolution(self, obligation_id: str) -> dict[str, Any]:
        self.log_event("OBLIGATION", "UNVERIFIED_RESOLUTION_REJECTED", {
            "obligation_id": obligation_id,
            "reason": "REQUIRES_VERIFIER_RESOLUTION_PATH"
        })
        return {"success": False, "error": UNVERIFIED_RESOLUTION_ERROR}

    def _register_obligation_unchecked(self, tenant_id: str, exec_id: str, obligation_id: str, ob_data: dict[str, Any]) -> dict[str, Any]:
        """Internal writer. Callers MUST have run a registered verifier for any RESOLVED transition."""
        self._last_execution_key = (tenant_id, exec_id)
        ob_copy = copy.deepcopy(ob_data)
        ob_copy.setdefault("obligation_id", obligation_id)
        new_state = ob_copy.get("state", "OPEN")
        existing = self._get_obligation(tenant_id, exec_id, obligation_id)
        ob_type = str(ob_copy.get("type") or ob_copy.get("obligation_type") or (existing.get("obligation_type") if existing else "ORIGINAL_EFFECT") or "ORIGINAL_EFFECT")

        version = int(ob_copy.get("version", (existing.get("version", 0) + 1) if existing else 1))
        new_auth_rev = self.storage_engine.persist_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id=obligation_id,
            ob_type=ob_type,
            subject_scope=ob_copy.get("subject_scope", existing.get("subject_scope", {}) if existing else {}),
            predicate_name=ob_copy.get("predicate_name", obligation_id),
            state=new_state,
            resolution_verifier=ob_copy.get("resolution_verifier", "VERIFIER_DEFAULT"),
            owner_id=ob_copy.get("owner_id", "COORDINATOR"),
            version=version,
            sim_time=self.sim_time,
            subject_set_digest=ob_copy.get("subject_set_digest", ""),
            bump_auth_on_change=True
        )
        persisted = self.storage_engine.get_obligation(tenant_id, exec_id, obligation_id) or ob_copy
        self.obligations[obligation_id] = persisted
        if obligation_id in self.retained_obligations or ob_type in ("ORIGINAL_EFFECT", "HOST_RECOVERY"):
            self.retained_obligations[obligation_id] = persisted
        self.get_or_create_execution(tenant_id, exec_id)
        return {"success": True, "obligation": persisted, "auth_revision": new_auth_rev}

    def record_authenticated_dispute_notification(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        dispute_id: str,
        dispute_amount: int,
        dispute_evidence: dict[str, Any],
        obligation_id: str = "DISPUTE_MUTUAL_EXCLUSION"
    ) -> dict[str, Any]:
        """
        Authenticates a processor/acquirer dispute notification via VERIFIER_DISPUTE_WEBHOOK,
        records dispute evidence (advancing evidence_revision), records a separately typed
        exposure estimate (NOT proof of issuer posting), and registers the dispute reconciliation
        obligation (advancing auth_revision) (Claim 14, FIG. 8 ref 831/833).

        `dispute_id` and `dispute_amount` must equal the signed `dispute_id` and `amount`; a mismatched or
        missing value is refused and nothing is recorded. All disputes of a payment are counted together. Repeating a
        notice is safe: it succeeds, returns the evidence already saved and reopens nothing. A corrected amount needs a
        newer signed `observation_sequence`; an older or already stored notice, a tie, a correction without a sequence
        or a reused evidence_id is refused with its reason (dispute_notice_refusal()) and nothing is recorded.
        """
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        expected_fields: dict[str, Any] = {
            "payment_id": payment_id,
            "event": "charge.dispute.created",
            "dispute_id": dispute_id,
            "amount": dispute_amount,
        }
        pred = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_DISPUTE_WEBHOOK",
                        expected_authority="PAYMENT_PROCESSOR_AUTHORITY_V1",
                        tenant_id=tenant_id,
                        subject_set_digest=subj_digest,
                        field_path=field_path,
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=expected_value
                    )
                )
                for field_path, expected_value in expected_fields.items()
            ]
        )
        ok, reason = self.verifier_registry.verify_evidence(
            participant_id="processor_pay_v1",
            verifier_id="VERIFIER_DISPUTE_WEBHOOK",
            predicate_tree=pred,
            evidence=dispute_evidence,
            current_time=self.sim_time,
            require_temporal_closure=False
        )
        if not ok:
            return {"success": False, "error": "DISPUTE_AUTHENTICATION_FAILED", "details": reason}

        # Without its own evidence_id, a notice is named after its signed content, so a corrected notice gets a new
        # id and its proof is stored, while an identical repeat keeps the same id (dispute_notice_refusal()).
        signed_digest = hashlib.sha256(json.dumps(dispute_evidence, sort_keys=True, default=str).encode()).hexdigest()
        ev_id = dispute_evidence.get("evidence_id") or f"ev_dispute_{dispute_id}_{signed_digest[:24]}"
        ev_rec = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": "processor_pay_v1",
            "stable_operation_id": f"op_dispute_{dispute_id}",
            "request_digest": "",
            "effect_or_outcome": "DISPUTE_ACTIVE",
            "resource_scope": {"payment_id": payment_id},
            "subject_set_digest": subj_digest,
            "resource_version": 1,
            "observation_sequence": None,
            "contract_revision": 1,
            "closure_data": {},
            "key_id": dispute_evidence["key_id"],
            "signature": dispute_evidence["signature"],
            "admitted": True,
            "valid_until": dispute_evidence.get("valid_until", self.sim_time + 300),
            "payload": copy.deepcopy(dispute_evidence),
            "observed_time": self.sim_time
        }
        # Single atomic SQLite transaction: dispute evidence + durable typed exposure estimate +
        # credit_exposure_ledger overlap + DISPUTE_RECONCILIATION obligation + auth_rev++ / ev_rev++
        dispute_currency = str(dispute_evidence.get("currency", "USD"))
        try:
            new_auth_rev, new_ev_rev = self.storage_engine.atomic_record_dispute_notification(
                tenant_id=tenant_id,
                exec_id=exec_id,
                payment_id=payment_id,
                dispute_id=dispute_id,
                dispute_amount=dispute_amount,
                currency=dispute_currency,
                obligation_id=obligation_id,
                subject_set_digest=subj_digest,
                evidence_record=ev_rec,
                sim_time=self.sim_time
            )
        except DisputeNoticeRefused as refused:
            self.log_event("LEDGER", "DISPUTE_NOTICE_REJECTED", {
                "tenant_id": tenant_id, "execution_id": exec_id, "payment_id": payment_id,
                "dispute_id": dispute_id, "evidence_id": ev_id, "amount": dispute_amount, "reason": refused.code,
            })
            return {"success": False, "error": refused.code}
        saved_dispute = self.storage_engine.get_dispute_exposure_estimate(tenant_id, payment_id, dispute_id)
        if saved_dispute is not None and saved_dispute["evidence_id"] != ev_id:
            ev_id = saved_dispute["evidence_id"]  # a repeated notice: its own envelope was not stored
        else:
            self.effect_evidence[ev_id] = ev_rec

        # Sync in-memory caches from committed durable state
        self.evidence_lots[f"ESTIMATE_DISPUTE_{dispute_id}"] = {
            "lot_id": f"ESTIMATE_DISPUTE_{dispute_id}",
            "amount": dispute_amount,
            "state": "PROVISIONAL_EXPOSURE_ESTIMATE",
            "source": "PROCESSOR_DISPUTE_WEBHOOK",
            "is_verified_credit_lot": False
        }
        exp_summary = self.exposure_manager.get_summary(payment_id, tenant_id=tenant_id, currency=dispute_currency)
        if exp_summary is not None:
            self.credit_exposure_ledger[payment_id] = exp_summary
        persisted_ob = self.storage_engine.get_obligation(tenant_id, exec_id, obligation_id)
        if persisted_ob:
            self.obligations[obligation_id] = persisted_ob
        self.get_or_create_execution(tenant_id, exec_id)
        return {
            "success": True,
            "evidence_id": ev_id,
            "evidence_revision": new_ev_rev,
            "auth_revision": new_auth_rev
        }

    def verify_and_resolve_customer_credit(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        obligation_id: str,
        posting_evidence: dict[str, Any],
        expected_amount: int | None = None,
        expected_credit_effect_id: str | None = None,
        expected_route: str | None = None
    ) -> dict[str, Any]:
        """
        Resolves a CUSTOMER_CREDIT obligation ONLY when authenticated final issuer-posting
        evidence passes VERIFIER_ISSUER_POSTING_FINAL, committing evidence, exposure state,
        and obligation resolution atomically in one SQLite transaction (Claim 14, Probe 5 fix).

        `expected_credit_effect_id` and/or `expected_route` is required, so that a bank dispute credit of
        the same amount cannot resolve the refund obligation. Pass `REFUND_CREDIT_ROUTE` for a refund.
        A credit that already resolved another obligation is refused (ISSUER_CREDIT_ALREADY_APPLIED).

        `expected_amount` is required and must be the amount of the refund instruction, never the posting's
        own amount: only a posting of exactly that amount resolves the refund. A refused posting is not applied;
        it is recorded in the event log with its `reason` (for example POSTING_AMOUNT_SHORT) for review.

        Without `expected_credit_effect_id` the route alone cannot tell two open refunds of the same payment
        apart, so the credit is then held (AMBIGUOUS_CREDIT_HELD) while another refund of the payment is open.

        A posting that carries a signed `trace_reference` (e.g. `{"reference_type": "ARN", "reference_value": ...}`)
        is matched against the references recorded from the processor (record_processor_refund_reference()): it
        closes only the refund its reference was recorded for, even while another refund is open; a reference of
        another refund is refused (TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND) and an unknown one is held
        (TRACE_REFERENCE_UNKNOWN), both recorded in the event log.
        """
        self._last_execution_key = (tenant_id, exec_id)
        if not self.exposure_manager.names_expected_credit(expected_credit_effect_id, expected_route):
            return {"success": False, "error": "EXPECTED_CREDIT_IDENTITY_REQUIRED"}
        if expected_amount is None:
            return {"success": False, "error": "EXPECTED_AMOUNT_REQUIRED"}

        reason, acc = self.exposure_manager.check_issuer_posting_evidence(
            payment_id=payment_id,
            posting_evidence=posting_evidence,
            current_time=self.sim_time,
            expected_amount=expected_amount,
            expected_credit_effect_id=expected_credit_effect_id,
            expected_route=expected_route,
            tenant_id=tenant_id
        )
        if reason is not None or acc is None:
            self._record_refused_posting(
                tenant_id, exec_id, payment_id, obligation_id, posting_evidence, expected_amount, reason
            )
            refused = {"success": False, "error": "ISSUER_POSTING_VERIFICATION_FAILED", "reason": reason}
            return self._hold_credit_for_review(
                refused, reason, tenant_id, exec_id, payment_id, obligation_id, posting_evidence, expected_amount
            )

        # evidence_id is unique across tenants, while banks number their credits independently per tenant.
        credit_key = json.dumps([tenant_id, posting_evidence["credit_effect_id"]])
        ev_id = posting_evidence.get("evidence_id") or f"ev_posting_{hashlib.sha256(credit_key.encode()).hexdigest()}"
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        ev_rec = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": "service_issuer_posting_v1",
            "stable_operation_id": f"op_posting_{posting_evidence['credit_effect_id']}",
            "request_digest": "",
            "effect_or_outcome": "ISSUER_CREDIT_FINAL",
            "resource_scope": {
                "payment_id": payment_id,
                "destination_scope": posting_evidence["destination_scope"],
                "obligation_id": obligation_id
            },
            "subject_set_digest": subj_digest,
            "resource_version": 1,
            "observation_sequence": None,
            "contract_revision": 1,
            "closure_data": posting_evidence.get("closure_data", {}),
            "key_id": posting_evidence["key_id"],
            "signature": posting_evidence["signature"],
            "admitted": True,
            "valid_until": posting_evidence.get("valid_until", self.sim_time + 600),
            "payload": copy.deepcopy(posting_evidence),
            "observed_time": self.sim_time
        }
        res_ok, res_err, new_auth_rev, new_ev_rev = self.storage_engine.atomic_resolve_customer_credit(
            tenant_id=tenant_id,
            exec_id=exec_id,
            payment_id=payment_id,
            currency=acc["currency"],
            destination_scope=acc["destination_scope"],
            obligation_id=obligation_id,
            subject_set_digest=subj_digest,
            evidence_record=ev_rec,
            sim_time=self.sim_time,
            require_unambiguous=expected_credit_effect_id is None,
            trace_reference=normalized_trace_reference(posting_evidence.get("trace_reference"))[1],
        )
        if not res_ok:
            if res_err in _HELD_OR_MISMATCHED_CREDIT:
                self._record_refused_posting(
                    tenant_id, exec_id, payment_id, obligation_id, posting_evidence, expected_amount, res_err
                )
            refused = {"success": False, "error": res_err or "CUSTOMER_CREDIT_RESOLUTION_REJECTED"}
            return self._hold_credit_for_review(
                refused, res_err, tenant_id, exec_id, payment_id, obligation_id, posting_evidence, expected_amount
            )

        self.effect_evidence[ev_id] = ev_rec
        persisted_ob = self.storage_engine.get_obligation(tenant_id, exec_id, obligation_id)
        if persisted_ob:
            self.obligations[obligation_id] = persisted_ob
        exp_summary = self.exposure_manager.get_summary(
            payment_id, tenant_id=tenant_id, currency=acc["currency"], destination_scope=acc["destination_scope"]
        )
        if exp_summary is not None:
            self.credit_exposure_ledger[payment_id] = exp_summary
        self.get_or_create_execution(tenant_id, exec_id)
        return {
            "success": True,
            "evidence_id": ev_id,
            "evidence_revision": new_ev_rev,
            "auth_revision": new_auth_rev
        }

    def _record_refused_posting(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        obligation_id: str,
        posting_evidence: dict[str, Any],
        expected_amount: int,
        reason: str | None,
    ) -> None:
        """Keeps a refused bank posting in the stored event log, so a short or excess credit is not forgotten."""
        self.log_event("LEDGER", "ISSUER_POSTING_REJECTED", {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "payment_id": payment_id,
            "obligation_id": obligation_id,
            "reason": reason or "POSTING_EVIDENCE_REJECTED",
            "credit_effect_id": posting_evidence.get("credit_effect_id"),
            "credit_route": posting_evidence.get("credit_route"),
            "finality": posting_evidence.get("finality"),
            "currency": posting_evidence.get("currency"),
            "posted_amount": posting_evidence.get("amount"),
            "expected_amount": expected_amount,
            "trace_reference": posting_evidence.get("trace_reference"),
        })

    # =========================================================================
    # HELD-CREDIT REVIEW QUEUE (manual close; rules provisional pending supervisor confirmation)
    # =========================================================================
    def _hold_credit_for_review(
        self,
        refused: dict[str, Any],
        reason: str | None,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        obligation_id: str,
        posting_evidence: dict[str, Any],
        expected_amount: int,
    ) -> dict[str, Any]:
        """
        Adds an authenticated FINAL refund posting that was held or refused only for its amount, an ambiguous
        route or an unknown trace reference to the refund's held-credit review. Its signature, finality, payment,
        currency, route and destination were verified before any of those reasons is returned, so a forged or
        provisional posting never enters the queue; a posting of another refund (by its trace reference) does not
        either. Returns the refusal with `review_id` when the posting is held for review.
        """
        if reason not in _QUEUED_CREDIT_REASONS:
            return refused
        credit_key = json.dumps([tenant_id, posting_evidence["credit_effect_id"]])
        ev_id = posting_evidence.get("evidence_id") or f"ev_posting_{hashlib.sha256(credit_key.encode()).hexdigest()}"
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        entry = {
            "credit_effect_id": str(posting_evidence["credit_effect_id"]),
            "evidence_id": ev_id,
            "amount": int(posting_evidence["amount"]),
            "currency": str(posting_evidence["currency"]),
            "credit_route": posting_evidence.get("credit_route"),
            "trace_reference": posting_evidence.get("trace_reference"),
            "hold_reason": reason,
            "held_at": self.sim_time,
            "subject_set_digest": subj_digest,
            "payload": copy.deepcopy(posting_evidence),
        }
        review_key = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "obligation_id": obligation_id,
            "payment_id": payment_id,
            "currency": entry["currency"],
            "expected_amount": expected_amount,
            "subject_set_digest": subj_digest,
        }
        refusal, state, changed = self.storage_engine.atomic_record_held_credit(review_key, entry, self.sim_time)
        review_id = held_credit_review_id(tenant_id, exec_id, obligation_id)
        if refusal:
            self.log_event("LEDGER", "HELD_CREDIT_NOT_QUEUED", {
                "tenant_id": tenant_id, "execution_id": exec_id, "obligation_id": obligation_id,
                "credit_effect_id": entry["credit_effect_id"], "reason": refusal,
            })
            return refused
        if changed and state == "FOLLOW_UP":
            self.log_event("LEDGER", "CREDIT_AFTER_CLOSE_QUEUED_FOR_FOLLOW_UP", {
                "tenant_id": tenant_id, "execution_id": exec_id, "obligation_id": obligation_id,
                "review_id": review_id, "credit_effect_id": entry["credit_effect_id"], "hold_reason": reason,
                "posted_amount": entry["amount"], "expected_amount": expected_amount,
            })
        elif changed:
            self.log_event("LEDGER", "HELD_CREDIT_QUEUED_FOR_REVIEW", {
                "tenant_id": tenant_id, "execution_id": exec_id, "obligation_id": obligation_id,
                "review_id": review_id, "credit_effect_id": entry["credit_effect_id"], "hold_reason": reason,
                "posted_amount": entry["amount"], "expected_amount": expected_amount,
            })
        return {**refused, "review_id": review_id, "review_state": state}

    def open_credit_review(
        self, tenant_id: str, exec_id: str, refund_occurrence_id: str, obligation_id: str
    ) -> dict[str, Any]:
        """
        Opens the held-credit review of a dispatched refund for which no bank posting arrived, so that a reviewer
        can close it on outside proof (NO_ISSUER_POSTING, two reviewers). The payment, currency and amount come
        from the stored refund instruction. Nothing is closed by opening a review, and nothing ever closes a
        refund automatically after a timeout.
        """
        self._last_execution_key = (tenant_id, exec_id)
        terms = self.refund_instruction_terms(tenant_id, exec_id, refund_occurrence_id)
        if terms is None:
            return {"success": False, "error": "REFUND_NOT_DISPATCHED"}
        _, _, subj_digest = compute_subject_set_digest([terms["payment_id"]])
        review_key = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "obligation_id": obligation_id,
            "payment_id": terms["payment_id"],
            "currency": terms["currency"],
            "expected_amount": terms["amount"],
            "subject_set_digest": subj_digest,
        }
        refusal, state, changed = self.storage_engine.atomic_record_held_credit(review_key, None, self.sim_time)
        review_id = held_credit_review_id(tenant_id, exec_id, obligation_id)
        if refusal:
            return {"success": False, "error": refusal}
        if changed:
            self.log_event("LEDGER", "CREDIT_REVIEW_OPENED", {
                "tenant_id": tenant_id, "execution_id": exec_id, "obligation_id": obligation_id,
                "review_id": review_id, "expected_amount": terms["amount"],
            })
        return {"success": True, "review_id": review_id, "review_state": state, "opened": changed}

    def decide_held_credit_review(
        self, tenant_id: str, review_id: str, terms: dict[str, Any], approvals: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Applies a reviewer decision to a held-credit review. `terms` holds `decision` (APPROVE or REJECT) and, for
        an approval, `reason_code`, `cited_credit_effect_ids`, `credited_total`, `external_reference` and, for a
        short or excess credit, `difference_handling`; `note` is optional. Each approval is evidence signed by one
        reviewer's own registered key of `credit_review_v1` (VERIFIER_MANUAL_CREDIT_REVIEW) that carries the
        review's identity, the reviewer and the `decision_digest` of these terms; one key counts as one reviewer.

        The rules are applied by held_credit_review_refusal() inside the deciding transaction on every engine:
        one reviewer may close a refund whose cited postings add up exactly to the instructed amount
        (SPLIT_POSTINGS, CREDIT_ASSIGNED); a short, excess or missing credit needs two different reviewers and an
        outside reference. A cited posting already applied elsewhere is refused (ISSUER_CREDIT_ALREADY_APPLIED).
        An approved review is final: a later bank reversal must open a new obligation.
        """
        self._last_execution_key = (tenant_id, terms.get("execution_id", ""))
        review = self.storage_engine.get_held_credit_review(tenant_id, review_id)
        if review is None:
            return {"success": False, "error": "REVIEW_NOT_FOUND"}
        decision_terms = {
            **{k: terms.get(k) for k in _CREDIT_REVIEW_TERMS},
            "tenant_id": tenant_id,
            "review_id": review_id,
            "execution_id": review["execution_id"],
            "obligation_id": review["obligation_id"],
            "payment_id": review["payment_id"],
        }
        digest = credit_review_decision_digest(decision_terms)
        approvers: list[str] = []
        reviewer_ids: list[str] = []
        for approval in approvals:
            reason = self._credit_review_approval_refusal(approval, decision_terms, digest)
            if reason:
                return self._refuse_credit_review(decision_terms, "REVIEWER_APPROVAL_REJECTED", reason)
            approvers.append(str(approval["key_id"]))
            reviewer_ids.append(str(approval["reviewer_id"]).strip().casefold())
        if len(set(approvers)) != len(approvers) or len(set(reviewer_ids)) != len(reviewer_ids):
            return self._refuse_credit_review(decision_terms, "DUPLICATE_REVIEWER", None)
        decision = {
            **decision_terms,
            "decision_digest": digest,
            "approvers": approvers,
            "approvals": [copy.deepcopy(a) for a in approvals],
        }
        ok, err, auth_rev, ev_rev = self.storage_engine.atomic_decide_held_credit_review(decision, self.sim_time)
        if not ok:
            return self._refuse_credit_review(decision_terms, err or "REVIEW_DECISION_REFUSED", None)
        self.log_event("LEDGER", f"CREDIT_REVIEW_{'APPROVED' if terms.get('decision') == 'APPROVE' else 'REJECTED'}", {
            "tenant_id": tenant_id, "execution_id": review["execution_id"], "obligation_id": review["obligation_id"],
            "review_id": review_id, "reason_code": terms.get("reason_code"), "approvers": approvers,
            "credited_total": terms.get("credited_total"), "expected_amount": review["expected_amount"],
            "difference_handling": terms.get("difference_handling"),
        })
        if terms.get("decision") == "APPROVE":
            persisted_ob = self.storage_engine.get_obligation(tenant_id, review["execution_id"], review["obligation_id"])
            if persisted_ob:
                self.obligations[review["obligation_id"]] = persisted_ob
            self.get_or_create_execution(tenant_id, review["execution_id"])
        return {"success": True, "review_id": review_id, "auth_revision": auth_rev, "evidence_revision": ev_rev}

    def acknowledge_credit_follow_up(
        self, tenant_id: str, review_id: str, terms: dict[str, Any], approvals: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """
        Acknowledges the follow-up credits of a review: genuine bank credits that arrived after the refund was closed,
        so they are extra money for finance. `terms` holds `decision` "ACKNOWLEDGE", `cited_credit_effect_ids` (every
        unacknowledged follow-up credit), `external_reference` and `difference_handling` (RECORD_FOR_FINANCE or
        RETURN_TO_BANK); `note` is optional. Approvals are verified as for decide_held_credit_review(). PROVISIONAL:
        one reviewer is enough, because nothing is closed or reopened. The refund and its evidence never change.
        """
        review = self.storage_engine.get_held_credit_review(tenant_id, review_id)
        if review is None:
            return {"success": False, "error": "REVIEW_NOT_FOUND"}
        decision_terms = {
            **{k: terms.get(k) for k in _CREDIT_REVIEW_TERMS},
            "tenant_id": tenant_id,
            "review_id": review_id,
            "execution_id": review["execution_id"],
            "obligation_id": review["obligation_id"],
            "payment_id": review["payment_id"],
        }
        self._last_execution_key = (tenant_id, review["execution_id"])
        digest = credit_review_decision_digest(decision_terms)
        approvers: list[str] = []
        reviewer_ids: list[str] = []
        for approval in approvals:
            reason = self._credit_review_approval_refusal(approval, decision_terms, digest)
            if reason:
                return self._refuse_credit_review(decision_terms, "REVIEWER_APPROVAL_REJECTED", reason)
            approvers.append(str(approval["key_id"]))
            reviewer_ids.append(str(approval["reviewer_id"]).strip().casefold())
        if len(set(approvers)) != len(approvers) or len(set(reviewer_ids)) != len(reviewer_ids):
            return self._refuse_credit_review(decision_terms, "DUPLICATE_REVIEWER", None)
        decision = {
            **decision_terms, "decision_digest": digest, "approvers": approvers,
            "approvals": [copy.deepcopy(a) for a in approvals], "acknowledged_at": self.sim_time,
        }
        ok, err = self.storage_engine.atomic_acknowledge_credit_follow_up(decision, self.sim_time)
        if not ok:
            return self._refuse_credit_review(decision_terms, err or "FOLLOW_UP_ACKNOWLEDGEMENT_REFUSED", None)
        self.log_event("LEDGER", "CREDIT_FOLLOW_UP_ACKNOWLEDGED", {
            "tenant_id": tenant_id, "execution_id": review["execution_id"], "obligation_id": review["obligation_id"],
            "review_id": review_id, "credits": decision_terms["cited_credit_effect_ids"], "approvers": approvers,
            "difference_handling": terms.get("difference_handling"),
        })
        return {"success": True, "review_id": review_id}

    def _credit_review_approval_refusal(
        self, approval: Any, terms: dict[str, Any], digest: str
    ) -> str | None:
        if not isinstance(approval, dict) or not str(approval.get("reviewer_id") or "").strip():
            return "REVIEWER_ID_MISSING"
        _, _, subj_digest = compute_subject_set_digest([terms["payment_id"]])
        expected = {
            "review_id": terms["review_id"],
            "payment_id": terms["payment_id"],
            "obligation_id": terms["obligation_id"],
            "decision": terms["decision"],
            "decision_digest": digest,
        }
        tree = PredicateNode(operator="AND", children=[
            PredicateNode(operator="LEAF", leaf=PredicateLeaf(
                verifier_id=MANUAL_REVIEW_VERIFIER,
                expected_authority="MANUAL_CREDIT_REVIEW_AUTHORITY_V1",
                tenant_id=terms["tenant_id"],
                subject_set_digest=subj_digest,
                field_path=field,
                comparator="TYPED_EQUALITY",
                typed_expected_value=value,
            ))
            for field, value in expected.items()
        ])
        ok, reason = self.verifier_registry.verify_evidence(
            participant_id=CREDIT_REVIEW_PARTICIPANT,
            verifier_id=MANUAL_REVIEW_VERIFIER,
            predicate_tree=tree,
            evidence=approval,
            current_time=self.sim_time,
            strict_freshness=False,
        )
        return None if ok else (reason or "REVIEWER_APPROVAL_REJECTED")

    def _refuse_credit_review(self, terms: dict[str, Any], error: str, detail: str | None) -> dict[str, Any]:
        self.log_event("LEDGER", "CREDIT_REVIEW_REFUSED", {
            "tenant_id": terms["tenant_id"], "execution_id": terms["execution_id"],
            "obligation_id": terms["obligation_id"], "review_id": terms["review_id"],
            "decision": terms.get("decision"), "reason": error, "detail": detail,
        })
        return {"success": False, "error": error, **({"reason": detail} if detail else {})}

    def record_processor_refund_reference(
        self,
        tenant_id: str,
        exec_id: str,
        refund_occurrence_id: str,
        obligation_id: str,
        refund_evidence: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Records the card-network trace reference (e.g. the ARN) that the payment processor reports for one of our
        refunds, so that a bank posting carrying the same reference closes exactly that refund.

        `refund_evidence` is the processor's signed refund update, verified with VERIFIER_PROCESSOR_REFUND_STATUS.
        It must name the refund exactly as Gate 2 handed it over, read from the stored outbox row
        (refund_instruction_terms()): the same payment, amount, currency and idempotency_key. It also carries the
        processor's `processor_refund_id`, a `trace_reference` whose `reference_status` is AVAILABLE, tenant_id,
        subject_set_digest and an observation_sequence. The processor refund must already be confirmed
        (confirm_processor_refund()). One reference names one refund, and a processor refund keeps its first
        reference of a type; repeating the same record changes nothing. Refusals are kept in the event log.
        """
        self._last_execution_key = (tenant_id, exec_id)
        trace = refund_evidence.get("trace_reference") if isinstance(refund_evidence, dict) else None

        def refuse(error: str, details: str | None = None) -> dict[str, Any]:
            self.log_event("LEDGER", "REFUND_TRACE_REFERENCE_REJECTED", {
                "tenant_id": tenant_id, "execution_id": exec_id, "occurrence_id": refund_occurrence_id,
                "obligation_id": obligation_id, "reason": error, "details": details, "trace_reference": trace,
            })
            refused: dict[str, Any] = {"success": False, "error": error}
            if details:
                refused["details"] = details
            return refused

        terms = self.refund_instruction_terms(tenant_id, exec_id, refund_occurrence_id)
        if terms is None or terms["idempotency_key"] is None:
            return refuse("REFUND_NOT_DISPATCHED")
        valid, reference = normalized_trace_reference(trace)
        if not valid or reference is None or not isinstance(trace, dict):
            return refuse("TRACE_REFERENCE_INVALID")
        if str(trace.get("reference_status", "")).strip().upper() != "AVAILABLE":
            return refuse("TRACE_REFERENCE_NOT_AVAILABLE")
        processor_refund_id = refund_evidence.get("processor_refund_id")
        if not isinstance(processor_refund_id, str) or not processor_refund_id.strip():
            return refuse("PROCESSOR_REFUND_ID_MISSING")

        _, _, subj_digest = compute_subject_set_digest([terms["payment_id"]])
        expected_fields: dict[str, Any] = {
            "payment_id": terms["payment_id"],
            "amount": terms["amount"],
            "currency": terms["currency"],
            "idempotency_key": terms["idempotency_key"],
            "processor_refund_id": processor_refund_id,
        }
        pred = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_PROCESSOR_REFUND_STATUS",
                        expected_authority="PAYMENT_PROCESSOR_AUTHORITY_V1",
                        tenant_id=tenant_id,
                        subject_set_digest=subj_digest,
                        field_path=field_path,
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=expected_value,
                    ),
                )
                for field_path, expected_value in expected_fields.items()
            ],
        )
        ok, reason = self.verifier_registry.verify_evidence(
            participant_id="processor_pay_v1",
            verifier_id="VERIFIER_PROCESSOR_REFUND_STATUS",
            predicate_tree=pred,
            evidence=refund_evidence,
            current_time=self.sim_time,
            require_temporal_closure=False,
        )
        if not ok:
            return refuse("PROCESSOR_REFUND_AUTHENTICATION_FAILED", reason)

        link = {
            "tenant_id": tenant_id,
            "processor_refund_id": processor_refund_id,
            "payment_id": terms["payment_id"],
            "currency": terms["currency"],
            "amount": terms["amount"],
            "execution_id": exec_id,
            "obligation_id": obligation_id,
            "occurrence_id": refund_occurrence_id,
            "subject_set_digest": subj_digest,
            "reference_type": reference[0],
            "reference_value": reference[1],
        }
        stored, refusal, repeated = self.storage_engine.atomic_record_refund_trace_reference(
            link, copy.deepcopy(refund_evidence), self.sim_time
        )
        if not stored:
            return refuse(refusal or "TRACE_REFERENCE_REJECTED")
        if not repeated:
            self.log_event("LEDGER", "REFUND_TRACE_REFERENCE_RECORDED", {
                "tenant_id": tenant_id, "execution_id": exec_id, "occurrence_id": refund_occurrence_id,
                "obligation_id": obligation_id, "processor_refund_id": processor_refund_id,
                "reference_type": reference[0], "reference_value": reference[1],
            })
        return {
            "success": True,
            "repeated": repeated,
            "processor_refund_id": processor_refund_id,
            "reference_type": reference[0],
            "reference_value": reference[1],
        }

    def refund_instruction_terms(self, tenant_id: str, exec_id: str, occurrence_id: str) -> dict[str, Any] | None:
        """
        The payment, amount, currency and idempotency key of a refund that Gate 1 authorized and Gate 2 handed over, read from its
        stored outbox row. Those request bytes are immutable (outbox_immutable_request trigger), so the terms survive
        a restart and cannot change between this read and the resolving transaction. None if the refund was never
        authorized, never claimed for dispatch, or its stored terms are not a whole positive amount.
        """
        row = self.storage_engine.get_outbox_row(tenant_id, exec_id, occurrence_id)
        if not row or row.get("participant_id") != "processor_pay_v1" or row.get("operation") != "refund":
            return None
        if row.get("dispatch_state") not in ("CLAIMED", "DISPATCHED_PENDING", "DISPATCHED", "UNKNOWN"):
            return None
        try:
            params = json.loads(row["rendered_bytes"]).get("parameters", {})
        except (TypeError, ValueError, AttributeError):
            return None
        amount = params.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return None
        if not params.get("payment_id") or not params.get("currency"):
            return None
        key = params.get("idempotency_key")
        return {
            "payment_id": str(params["payment_id"]),
            "amount": amount,
            "currency": str(params["currency"]),
            "idempotency_key": key if isinstance(key, str) and key.strip() else None,
        }

    # =========================================================================
    # CLAIM 12: IMMUTABLE PRE-DISPATCH INVERSE PLAN & CONDITIONAL COMPENSATION
    # =========================================================================
    def create_pre_dispatch_inverse_plan(
        self,
        tenant_id: str,
        exec_id: str,
        stable_operation_id: str,
        participant_id: str,
        resource_id: str,
        prestate_version: int,
        prestate_values: dict[str, Any],
        operation_semantics: str,
        forward_params: dict[str, Any],
        inverse_template: dict[str, Any]
    ) -> PreDispatchInversePlan:
        """Delegates Claim 12 pre-dispatch inverse plan creation to CompensationController."""
        return self.compensation_controller.create_pre_dispatch_inverse_plan(
            tenant_id=tenant_id,
            exec_id=exec_id,
            stable_operation_id=stable_operation_id,
            participant_id=participant_id,
            resource_id=resource_id,
            prestate_version=prestate_version,
            prestate_values=prestate_values,
            operation_semantics=operation_semantics,
            forward_params=forward_params,
            inverse_template=inverse_template,
        )

    def record_forward_effect_evidence(
        self,
        tenant_id: str,
        exec_id: str,
        stable_operation_id: str,
        participant_id: str,
        resource_id: str,
        post_version: int,
        plan_digest_ref: str,
        outcome: str = "EFFECT_CONFIRMED"
    ) -> dict[str, Any]:
        """Delegates Claim 12 append-only forward-effect evidence recording to CompensationController."""
        return self.compensation_controller.record_forward_effect_evidence(
            tenant_id=tenant_id,
            exec_id=exec_id,
            stable_operation_id=stable_operation_id,
            participant_id=participant_id,
            resource_id=resource_id,
            post_version=post_version,
            plan_digest_ref=plan_digest_ref,
            outcome=outcome,
        )

    def execute_conditional_compensation(
        self,
        tenant_id: str,
        exec_id: str,
        plan_id: str,
        forward_evidence_id: str,
        obligation_id: str,
        simulator: Any,
        forward_occurrence_id: str | None = None
    ) -> dict[str, Any]:
        """Delegates Claim 12 conditional compensation execution to CompensationController."""
        return self.compensation_controller.execute_conditional_compensation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            plan_id=plan_id,
            forward_evidence_id=forward_evidence_id,
            obligation_id=obligation_id,
            simulator=simulator,
            forward_occurrence_id=forward_occurrence_id,
        )

    # =========================================================================
    # CLAIM 11: RETRY ACCEPTANCE INTERVAL & AUTOMATIC RETRY DISPATCH
    # =========================================================================
    def evaluate_retry_acceptance_interval(
        self,
        participant_id: str,
        initial_dispatch_time: int,
        check_instant: int,
        remaining_delay_bound_sec: float | None = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        has_dispute_block: bool = False,
        allow_participant_deadline: bool = False
    ) -> dict[str, Any]:
        """Delegates Claim 11 retry eligibility evaluation to RetryController."""
        return self.retry_controller.evaluate_retry_acceptance_interval(
            participant_id=participant_id,
            initial_dispatch_time=initial_dispatch_time,
            check_instant=check_instant,
            remaining_delay_bound_sec=remaining_delay_bound_sec,
            safety_margin_sec=safety_margin_sec,
            clock_drift_rho=clock_drift_rho,
            has_dispute_block=has_dispute_block,
            allow_participant_deadline=allow_participant_deadline,
        )

    def dispatch_automatic_retry(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None,
        initial_dispatch_time: int = 0,
        remaining_delay_bound_sec: float | None = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        allow_participant_deadline: bool = False
    ) -> dict[str, Any]:
        """Delegates Claim 11 automatic retry dispatch to RetryController."""
        return self.retry_controller.dispatch_automatic_retry(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            adapter_or_simulator=adapter_or_simulator,
            initial_dispatch_time=initial_dispatch_time,
            remaining_delay_bound_sec=remaining_delay_bound_sec,
            safety_margin_sec=safety_margin_sec,
            clock_drift_rho=clock_drift_rho,
            allow_participant_deadline=allow_participant_deadline,
        )

    def reconcile_uncertain_occurrence(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None
    ) -> dict[str, Any]:
        """Delegates Claim 20 uncertain occurrence reconciliation to RetryController."""
        return self.retry_controller.reconcile_uncertain_occurrence(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            adapter_or_simulator=adapter_or_simulator,
        )

    # =========================================================================
    # OUTBOX HELPERS
    # =========================================================================
    def _get_outbox_row_authoritative(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str | None = None
    ) -> dict[str, Any] | None:
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        db_row = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
        if db_row:
            self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(db_row)
            return db_row
        return None

    def get_claimed_outbox_row_authoritative(
        self,
        participant_id: str,
        operation: str | None = None,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        allow_unknown_retry: bool = False
    ) -> dict[str, Any] | None:
        """Reads committed CLAIMED outbox row directly from SQLite storage (survives restart, fixes Probe I-06 & Probe 6)."""
        row = self.storage_engine.get_claimed_outbox_row_for_participant(
            participant_id=participant_id,
            operation=operation,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            allow_unknown_retry=allow_unknown_retry
        )
        return copy.deepcopy(row) if row else None

    # =========================================================================
    # GATE 1: SINGLE-TRANSACTION ATOMIC AUTHORIZATION (Claims 1(d)–(f), 2, 3, 5, 6, 8, 9, 14, 15, 19)
    # =========================================================================
    def gate1_authorize(
        self,
        tenant_id: str,
        exec_id: str,
        token: dict[str, Any],
        occurrence_id: str,
        participant_id: str,
        op_name: str,
        params: dict[str, Any],
        validity_mode: str | None = None,
        deadline: int = 100,
        required_edge_id: str | None = None,
        blocking_obligation_id: str | None = None,
        recipient: str | None = None
    ) -> dict[str, Any]:
        """
        Gate 1: Atomic Authorization Transaction ([0068]–[0069], [0103], Claim 1(f)).
        Strictly validates:
        1. Signed digest-bound authorization token (recomputing canonical_digest and HMAC signature,
           and matching tenant_id, execution_id, occurrence_id, participant_id, operation,
           exact request_constraints, required_edge_id, blocking_obligation_id, expiry).
        2. Capability manifest, manifest-declared operation allowlist, and validity mode
           (binding participant-enforced condition for PARTICIPANT_GUARDED per Claim 9).
        3. Template anti-smuggling, compiled dependency constraints, and verified field bindings.
        4. Single BEGIN IMMEDIATE SQLite transaction checking current authoritative registry/execution
           revisions, single-use token consumption, obligations, satisfaction links, credit exposure
           reservation, and unique logical occurrence outbox persistence.
        """
        t0 = time.perf_counter()
        res = self._gate1_authorize_impl(
            tenant_id=tenant_id,
            exec_id=exec_id,
            token=token,
            occurrence_id=occurrence_id,
            participant_id=participant_id,
            op_name=op_name,
            params=params,
            validity_mode=validity_mode,
            deadline=deadline,
            required_edge_id=required_edge_id,
            blocking_obligation_id=blocking_obligation_id,
            recipient=recipient,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = bool(res.get("success"))
        reason = normalize_reason_code(
            str(res.get("status") or "APPROVED") if ok else res.get("error"),
            default="APPROVED" if ok else "REJECTED",
        )
        tags = {
            "outcome": "approved" if ok else "rejected",
            "reason": reason,
            "participant_id": participant_id,
            "operation": op_name,
        }
        self.telemetry.increment(METRIC_GATE1_DECISIONS, tags=tags)
        self.telemetry.observe(
            METRIC_GATE1_LATENCY_MS,
            elapsed_ms,
            tags={"outcome": tags["outcome"], "participant_id": participant_id},
        )
        emit_structured_log(
            _LEDGER_LOGGER,
            logging.INFO if ok else logging.WARNING,
            "GATE1_AUTHORIZED" if ok else "GATE1_REJECTED",
            tenant_id=tenant_id,
            execution_id=exec_id,
            occurrence_id=occurrence_id,
            participant_id=participant_id,
            operation=op_name,
            reason=reason,
            latency_ms=round(elapsed_ms, 3),
        )
        return res

    def _gate1_authorize_impl(
        self,
        tenant_id: str,
        exec_id: str,
        token: dict[str, Any],
        occurrence_id: str,
        participant_id: str,
        op_name: str,
        params: dict[str, Any],
        validity_mode: str | None = None,
        deadline: int = 100,
        required_edge_id: str | None = None,
        blocking_obligation_id: str | None = None,
        recipient: str | None = None
    ) -> dict[str, Any]:
        # 1. Strict Signed & Digest-Bound Token Verification (Claims 1(e)–(f), 6, 8; Fixes Probe I-01)
        self._last_execution_key = (tenant_id, exec_id)
        required_token_keys = {
            "token_id", "issuer", "audience", "tenant_id", "execution_id",
            "occurrence_id", "operation", "request_constraints",
            "auth_revision", "evidence_revision", "trust_epoch", "verifier_revision",
            "graph_revision", "policy_revision", "manifest_revision",
            "expiry", "canonical_digest", "signature"
        }
        if not isinstance(token, dict) or not required_token_keys.issubset(token.keys()):
            missing = sorted(required_token_keys - set(token.keys())) if isinstance(token, dict) else ["NOT_A_DICT"]
            self.log_event("GATE1", "TOKEN_STRUCTURE_OR_SIGNATURE_MISSING_REJECTED", {"missing": missing})
            return {"success": False, "error": "INVALID_OR_UNSIGNED_TOKEN", "missing_fields": missing}

        token_id = token["token_id"]
        if not isinstance(token_id, str) or not token_id.strip():
            return {"success": False, "error": "INVALID_TOKEN_ID"}

        # Recompute canonical digest from token fields & verify HMAC signature (prevents tampering with expiry/params/tenant!)
        recomputed_digest = self._compute_token_canonical_digest(token)
        if not hmac.compare_digest(str(token["canonical_digest"]), recomputed_digest):
            self.log_event("GATE1", "TOKEN_DIGEST_TAMPERED_REJECTED", {"token_id": token_id})
            return {"success": False, "error": "TOKEN_DIGEST_MISMATCH"}

        expected_sig = hmac.new(self._signing_secret, recomputed_digest.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(str(token["signature"]), expected_sig):
            self.log_event("GATE1", "TOKEN_SIGNATURE_INVALID_REJECTED", {"token_id": token_id})
            return {"success": False, "error": "TOKEN_SIGNATURE_INVALID"}

        # Verify exact token-to-request binding (Claims 1(e)–(f))
        if token["tenant_id"] != tenant_id or token["execution_id"] != exec_id:
            return {"success": False, "error": "TOKEN_TENANT_OR_EXECUTION_MISMATCH"}
        if token["occurrence_id"] != occurrence_id:
            return {"success": False, "error": "TOKEN_OCCURRENCE_MISMATCH"}
        if token["audience"] != participant_id or token.get("participant_id", participant_id) != participant_id:
            return {"success": False, "error": "TOKEN_PARTICIPANT_MISMATCH"}
        if token["operation"] != op_name:
            return {"success": False, "error": "TOKEN_OPERATION_MISMATCH"}
        if token["request_constraints"] != params:
            return {"success": False, "error": "TOKEN_REQUEST_CONSTRAINTS_MISMATCH"}
        if token.get("required_edge_id") != required_edge_id:
            return {"success": False, "error": "TOKEN_EDGE_BINDING_MISMATCH"}
        if token.get("blocking_obligation_id") != blocking_obligation_id:
            return {"success": False, "error": "TOKEN_OBLIGATION_BINDING_MISMATCH"}

        # Temporal expiry, clock trustworthiness & deadline capping (Claim 8, [0067], [0073]; Fixes Probe I-09)
        now_instant, clock_ok, clock_reason = self.clock.check_instant()
        if not clock_ok:
            self.log_event("GATE1", "CLOCK_AUTHORITY_UNTRUSTWORTHY_REJECTED", {
                "occurrence_id": occurrence_id,
                "clock_authority": self.clock.authority_id,
                "reason": clock_reason
            })
            return {
                "success": False,
                "error": "CLOCK_AUTHORITY_UNTRUSTWORTHY",
                "details": clock_reason,
                "clock_authority": self.clock.authority_id
            }
        token_expiry = int(token["expiry"])
        if now_instant >= token_expiry:
            return {"success": False, "error": "TOKEN_EXPIRED"}
        effective_deadline = min(int(deadline), token_expiry)
        if effective_deadline <= now_instant:
            self.log_event("GATE1", "ALREADY_EXPIRED_DEADLINE_REJECTED", {
                "occurrence_id": occurrence_id,
                "deadline": effective_deadline,
                "sim_time": now_instant
            })
            return {"success": False, "error": "DEADLINE_ALREADY_EXPIRED"}

        # 2. Capability Manifest, Operation Allowlist & Validity Mode Validation (Claims 5, 9)
        manifest = self.participant_manifest_index.get(participant_id)
        if not manifest:
            self.log_event("GATE1", "UNKNOWN_PARTICIPANT_REJECTED", {"participant_id": participant_id})
            return {"success": False, "error": "UNKNOWN_PARTICIPANT_MANIFEST"}

        caps = manifest.get("capabilities", {})
        if validity_mode is None:
            validity_mode = caps.get("validity_mode", "PARTICIPANT_GUARDED")

        if validity_mode not in {m.value for m in ValidityMode}:
            return {"success": False, "error": "INVALID_VALIDITY_MODE"}

        supported_modes = caps.get("supported_validity_modes", [])
        if validity_mode not in supported_modes:
            self.log_event("GATE1", "UNSUPPORTED_VALIDITY_MODE_REJECTED", {
                "participant_id": participant_id,
                "requested_mode": validity_mode,
                "supported_modes": supported_modes
            })
            return {"success": False, "error": "PARTICIPANT_LACKS_VALIDITY_MODE_CAPABILITY"}

        # Claim 9: PARTICIPANT_GUARDED requires binding a participant-enforced condition into the request!
        participant_condition: dict[str, Any] | None = None
        if validity_mode == ValidityMode.PARTICIPANT_GUARDED.value:
            if not (caps.get("supports_conditional_write") or caps.get("enforces_acceptance_deadline")):
                return {"success": False, "error": "PARTICIPANT_LACKS_ENFORCEMENT_CAPABILITY"}
            participant_condition = {}
            if "if_match_version" in params:
                participant_condition["if_match_version"] = params["if_match_version"]
            if caps.get("enforces_acceptance_deadline"):
                participant_condition["acceptance_deadline"] = effective_deadline
            if not participant_condition:
                return {"success": False, "error": "MISSING_PARTICIPANT_ENFORCED_CONDITION"}

        allowed_ops = set(manifest.get("supported_operations", []))
        if op_name not in allowed_ops:
            self.log_event("GATE1", "UNSUPPORTED_OPERATION_REJECTED", {
                "participant_id": participant_id,
                "operation": op_name
            })
            return {"success": False, "error": "UNSUPPORTED_OPERATION_FOR_PARTICIPANT"}

        # 3. Financial parameters validation
        is_financial_refund = (participant_id == "processor_pay_v1" and op_name == "refund")
        pay_id = ""
        refund_amount = 0
        if is_financial_refund:
            pay_id = str(params.get("payment_id", ""))
            raw_amt = params.get("amount", 0)
            if isinstance(raw_amt, bool) or not isinstance(raw_amt, int) or raw_amt <= 0:
                return {"success": False, "error": "INVALID_REFUND_AMOUNT"}
            refund_amount = raw_amt

        # 4. Notification Template Validation & Compiled Dependency Constraints (Claims 1(d), 2, 3)
        is_notification = (participant_id == "service_notification_v1")
        inferred_tpl_id: str | None = None
        completion_requested = False

        if is_notification:
            inferred_tpl_id = params.get("template_id")
            if not inferred_tpl_id:
                if "dispute_id" in params:
                    inferred_tpl_id = "TPL_REFUND_INVESTIGATION_PENDING_V1"
                elif "ticket_id" in params:
                    inferred_tpl_id = "TPL_HOST_ADJUSTMENT_PENDING_V1"
                elif op_name in ("send_completion_notification", "completion_notice"):
                    inferred_tpl_id = "TPL_COMPLETION_NOTICE_V1"

            if not inferred_tpl_id or inferred_tpl_id not in self.templates:
                self.log_event("GATE1", "MISSING_OR_UNKNOWN_TEMPLATE_REJECTED", {"template_id": inferred_tpl_id, "op_name": op_name})
                return {
                    "success": False,
                    "error": "MISSING_OR_UNKNOWN_TEMPLATE",
                    "details": f"Template '{inferred_tpl_id}' is missing or not registered"
                }

            is_valid, err_msg = validate_template_payload(inferred_tpl_id, params, templates=self.templates)
            if not is_valid and err_msg:
                self.log_event("GATE1", "TEMPLATE_VALIDATION_REJECTED", {"template_id": inferred_tpl_id, "error": err_msg})
                if "UNAPPROVED_FIELD" in err_msg:
                    return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD", "details": err_msg}
                elif "UNAUTHORIZED_STATUS_CODE" in err_msg:
                    return {"success": False, "error": "UNAUTHORIZED_STATUS_CODE", "details": err_msg}
                elif "UNKNOWN_TEMPLATE" in err_msg:
                    return {"success": False, "error": "UNKNOWN_TEMPLATE", "details": err_msg}
                return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION", "details": err_msg}

            completion_requested = (
                is_completion_intent(op_name, params, templates=self.templates)
                or bool(self.templates[inferred_tpl_id].get("is_completion_template", False))
            )

            # Enforce compiled dependency obligation template/operation/status constraints (P3 & Probe 1 fix!)
            effective_blocking_obligation_id = blocking_obligation_id
            if not completion_requested and required_edge_id:
                link_preview = self._get_satisfaction_link(
                    tenant_id, exec_id, required_edge_id, successor_occurrence_id=occurrence_id
                ) or self._get_satisfaction_link(tenant_id, exec_id, required_edge_id)
                if link_preview and link_preview.get("obligation_id"):
                    dep = self.dependency_obligations.get(link_preview["obligation_id"])
                    if dep:
                        req_op = dep.required_operation
                        req_tpl = dep.required_template_id
                        req_st = dep.required_status_code
                    else:
                        dur_dep = self.storage_engine.get_dependency_obligation_constraints(tenant_id, exec_id, link_preview["obligation_id"]) or {}
                        req_op = dur_dep.get("required_operation")
                        req_tpl = dur_dep.get("required_template_id")
                        req_st = dur_dep.get("required_status_code")
                    if req_op and op_name != req_op:
                        return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                    if req_tpl and inferred_tpl_id != req_tpl:
                        return {"success": False, "error": "COMPILED_TEMPLATE_CONSTRAINT_MISMATCH"}
                    status_val = params.get("status_code") or params.get("status")
                    if req_st and status_val != req_st:
                        return {"success": False, "error": "COMPILED_STATUS_CODE_CONSTRAINT_MISMATCH"}
                if effective_blocking_obligation_id is None and link_preview and link_preview.get("original_obligation_id"):
                    effective_blocking_obligation_id = link_preview["original_obligation_id"]
        else:
            effective_blocking_obligation_id = blocking_obligation_id
            if effective_blocking_obligation_id is None and required_edge_id:
                gen_link_preview = self._get_satisfaction_link(
                    tenant_id, exec_id, required_edge_id, successor_occurrence_id=occurrence_id
                ) or self._get_satisfaction_link(tenant_id, exec_id, required_edge_id)
                if gen_link_preview and gen_link_preview.get("original_obligation_id"):
                    effective_blocking_obligation_id = gen_link_preview["original_obligation_id"]

        # M1 + P5 fix: the notification recipient is cryptographically bound into the authorization token AND
        # fixed in the stored immutable outbox bytes at Gate 1; a caller cannot substitute a different recipient.
        if is_notification:
            token_recipient = token.get("recipient")
            if recipient is not None and token_recipient is not None and recipient != token_recipient:
                self.log_event("GATE1", "TOKEN_RECIPIENT_MISMATCH_REJECTED", {
                    "occurrence_id": occurrence_id,
                    "token_id": token_id
                })
                return {"success": False, "error": "TOKEN_RECIPIENT_MISMATCH"}
            recipient = recipient if recipient is not None else (token_recipient or DEFAULT_NOTIFICATION_RECIPIENT)
            if not isinstance(recipient, str) or not recipient.strip():
                return {"success": False, "error": "INVALID_RECIPIENT"}

        # 5. Deterministic Rendering & Canonical Request Digest Binding (Claims 1(f), 3, 9)
        canonical_payload, request_digest = render_template_deterministic(
            tenant_id=tenant_id,
            execution_id=exec_id,
            occurrence_id=occurrence_id,
            participant_id=participant_id,
            operation=op_name,
            template_id=inferred_tpl_id,
            params=params,
            required_edge_id=required_edge_id,
            blocking_obligation_id=effective_blocking_obligation_id,
            participant_condition=participant_condition,
            recipient=recipient,
            templates=self.templates,
        )

        # 6. Execute ALL Gate 1 checks, token consumption, exposure reservation & outbox insert in ONE SQLite transaction!
        row_template = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "token_id": token_id,
            "operation": op_name,
            "request_digest": request_digest,
            "rendered_bytes": canonical_payload,
            "participant_id": participant_id,
            "action_key": f"act_{occurrence_id}",
            "stable_operation_id": f"op_{tenant_id}_{exec_id}_{occurrence_id}",
            "validity_mode": validity_mode,
            "dispatch_deadline": effective_deadline,
            "dispatch_state": DispatchState.UNCLAIMED.value,
            "remote_effect_state": RemoteEffectState.UNEXECUTED.value,
            "recovery_state": RecoveryState.NONE.value,
            "outcome_state": "UNCLAIMED",
            "required_edge_id": required_edge_id,
            "blocking_obligation_id": effective_blocking_obligation_id,
            "claim_generation": 0,
            "created_at": self.sim_time,
            "claimed_at": None,
            "dispatched_at": None,
        }
        token_revisions = {
            "auth_revision": int(token["auth_revision"]),
            "evidence_revision": int(token["evidence_revision"]),
            "trust_epoch": int(token["trust_epoch"]),
            "verifier_revision": int(token["verifier_revision"]),
            "graph_revision": int(token["graph_revision"]),
            "policy_revision": int(token["policy_revision"]),
            "manifest_revision": int(token["manifest_revision"]),
        }

        tx_res = self.storage_engine.atomic_gate1_transaction(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            token_id=token_id,
            token_revisions=token_revisions,
            row=row_template,
            is_notification=is_notification,
            completion_requested=completion_requested,
            is_financial_refund=is_financial_refund,
            payment_id=pay_id,
            refund_amount=refund_amount,
            params=params,
            sim_time=self.sim_time,
            key_by_token=self.key_by_token,
            require_initialized_exposure=self.require_initialized_exposure,
            token_issuer=str(token["issuer"]),
            require_registered_refund_obligation=self.require_registered_refund_obligation,
        )

        if not tx_res["success"]:
            self.log_event("GATE1", f"REJECTED_{tx_res['error']}", {
                "occurrence_id": occurrence_id,
                "token_id": token_id,
                "error": tx_res["error"]
            })
            return tx_res

        outbox_row = tx_res["outbox_record"]
        lookup_occ = token_id if self.key_by_token else occurrence_id
        self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(outbox_row)
        self.consumed_tokens[token_id] = {"t": self.sim_time, "occ": lookup_occ, "digest": request_digest}
        if is_financial_refund and pay_id:
            synced = self.exposure_manager.get_summary(
                pay_id,
                tenant_id=tenant_id,
                currency=params.get("currency"),
                destination_scope=params.get("destination_scope")
            )
            if synced:
                self.credit_exposure_ledger[pay_id] = synced
        self.get_or_create_execution(tenant_id, exec_id)

        self.log_event("GATE1", "OUTBOX_ROW_CREATED" if tx_res["status"] == "NEW_CREATED" else "OCCURRENCE_REUSED_IDEMPOTENT", {
            "occurrence_id": occurrence_id,
            "operation": op_name,
            "status": tx_res["status"],
            "deadline": outbox_row["dispatch_deadline"],
            "guards": outbox_row["guards"]
        })
        return {
            "success": True,
            "outbox_record": copy.deepcopy(outbox_row),
            "status": tx_res["status"]
        }

    # =========================================================================
    # GATE 2: SINGLE-TRANSACTION CONDITIONAL CLAIM (Claims 1(g), 6, 8, 14, 15, 18, 19)
    # =========================================================================
    def gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str | None = None
    ) -> dict[str, Any]:
        """
        Gate 2: Conditional Dispatch-Claim Transaction ([0070], [0104], Claim 1(g); Fixes Probes I-05 & I-14).
        Delegates entirely to SQLiteStorageEngine.atomic_gate2_claim so reading the durable row,
        verifying UNCLAIMED, rechecking deadline, authoritative registry & execution revisions,
        exposure revision, satisfaction link, and continuing obligation permission, and transitioning
        to CLAIMED (or STALE_BLOCKED on failure) happen TOGETHER in one BEGIN IMMEDIATE transaction.
        """
        t0 = time.perf_counter()
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        check_now, clock_ok, clock_reason = self.clock.check_instant()
        if not clock_ok:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.telemetry.increment(
                METRIC_GATE2_DECISIONS,
                tags={"outcome": "rejected", "reason": "CLOCK_AUTHORITY_UNTRUSTWORTHY", "state": "CLOCK_BLOCKED"},
            )
            self.telemetry.observe(METRIC_GATE2_LATENCY_MS, elapsed_ms, tags={"outcome": "rejected"})
            self.log_event("GATE2", "CLAIM_REJECTED_CLOCK_UNTRUSTWORTHY", {
                "occurrence_id": lookup_occ,
                "clock_authority": self.clock.authority_id,
                "reason": clock_reason
            })
            return {
                "success": False,
                "error": "CLOCK_AUTHORITY_UNTRUSTWORTHY",
                "details": clock_reason,
                "clock_authority": self.clock.authority_id
            }
        res = self.storage_engine.atomic_gate2_claim(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=lookup_occ,
            sim_time=check_now,
            disable_gate2_guards=self.disable_gate2_guards
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Keep in-memory cache synchronized with authoritative SQLite state
        latest = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
        if latest:
            self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(latest)

        if res["success"]:
            self.telemetry.increment(
                METRIC_GATE2_DECISIONS,
                tags={"outcome": "claimed", "reason": "CLAIMED", "state": DispatchState.CLAIMED.value},
            )
            self.telemetry.observe(METRIC_GATE2_LATENCY_MS, elapsed_ms, tags={"outcome": "claimed"})
            self.log_event("GATE2", "ROW_CLAIMED", {"occurrence_id": lookup_occ, "t": self.sim_time})
            return {"success": True, "outbox_record": copy.deepcopy(res["outbox_record"])}
        else:
            err_code = normalize_reason_code(res.get("error"), default="REJECTED")
            result_state = str(res.get("state") or res.get("current_state") or "UNKNOWN")
            self.telemetry.increment(
                METRIC_GATE2_DECISIONS,
                tags={"outcome": "rejected", "reason": err_code, "state": result_state},
            )
            self.telemetry.observe(METRIC_GATE2_LATENCY_MS, elapsed_ms, tags={"outcome": "rejected"})
            if result_state == DispatchState.STALE_BLOCKED.value:
                self.telemetry.increment(
                    METRIC_GATE2_STALE_BLOCKED,
                    tags={"reason": err_code},
                )
            self.log_event("GATE2", f"CLAIM_REJECTED_{res['error']}", {
                "occurrence_id": lookup_occ,
                "error": res["error"],
                "state": res.get("state") or res.get("current_state")
            })
            return res

    # =========================================================================
    # DISPATCH LIFECYCLE & ORTHOGONAL STATE UPDATES (Claims 1(g), 10, 17, 20)
    # =========================================================================
    def record_dispatch_pending(self, tenant_id: str, exec_id: str, occurrence_id: str, token_id: str | None = None) -> bool:
        """Durably records DISPATCHED_PENDING before wire transmission (Claim 10, [0051])."""
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        row = self._get_outbox_row_authoritative(tenant_id, exec_id, lookup_occ)
        if not row or row["dispatch_state"] != DispatchState.CLAIMED.value:
            return False
        ok = self.storage_engine.update_outbox_state(
            tenant_id, exec_id, lookup_occ,
            new_state=DispatchState.DISPATCHED_PENDING.value
        )
        if ok:
            latest = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
            if latest:
                self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(latest)
        return ok

    def mark_dispatched(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str | None = None,
        remote_effect_state: str | None = None,
        outcome_state: str | None = None,
        consume_lot: bool = True,
        release_reservations: bool = False,
    ) -> dict[str, Any]:
        """
        Atomically marks an outbox row DISPATCHED (only if CLAIMED/DISPATCHED_PENDING) together
        with either consuming its reserved evidence-lot allocation or releasing its reserved
        evidence-lot and credit-exposure reservations on definitive no-effect rejection.
        """
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        tx_res = self.storage_engine.atomic_mark_dispatched(
            tenant_id,
            exec_id,
            lookup_occ,
            self.sim_time,
            remote_effect_state=remote_effect_state,
            outcome_state=outcome_state,
            consume_lot=consume_lot,
            release_reservations=release_reservations,
        )
        if not tx_res.get("success"):
            if tx_res.get("error") == "CANNOT_DISPATCH_UNCLAIMED_ROW":
                self.log_event("DISPATCHER", "UNCLAIMED_DISPATCH_REJECTED", {
                    "occurrence_id": lookup_occ,
                    "current_state": tx_res.get("current_state")
                })
            return tx_res

        latest = tx_res["outbox_record"]
        self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(latest)
        released_scope = tx_res.get("released_exposure_scope")
        if released_scope:
            synced = self.exposure_manager.get_summary(
                released_scope["payment_id"],
                tenant_id=released_scope["tenant_id"],
                currency=released_scope["currency"],
                destination_scope=released_scope["destination_scope"],
            )
            if synced is not None:
                self.credit_exposure_ledger[released_scope["payment_id"]] = synced
        self.log_event("DISPATCHER", "ROW_DISPATCHED", {"occurrence_id": lookup_occ, "t": self.sim_time})
        return {"success": True, "outbox_record": copy.deepcopy(latest)}

    def record_operation_timeout_unknown(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        is_compensation: bool = False
    ) -> dict[str, Any] | None:
        """
        Records a timeout or lost response across the four orthogonal ledger state fields,
        persisting outcome_state = 'UNKNOWN' and remote_effect_state / recovery_state in SQLite
        (Claims 8, 10, 17, FIG. 4; Fixes Probe I-09).
        """
        row = self._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return None
        new_remote_state = row["remote_effect_state"]
        new_recovery_state = row["recovery_state"]
        if is_compensation:
            new_recovery_state = RecoveryState.INVERSE_UNKNOWN.value
        else:
            new_remote_state = RemoteEffectState.UNKNOWN.value

        self.storage_engine.update_outbox_state(
            tenant_id, exec_id, occurrence_id,
            new_state=row["dispatch_state"],
            remote_effect_state=new_remote_state,
            recovery_state=new_recovery_state,
            outcome_state="UNKNOWN"
        )
        latest = self.storage_engine.get_outbox_row(tenant_id, exec_id, occurrence_id)
        if latest:
            self.outbox[(tenant_id, exec_id, occurrence_id)] = copy.deepcopy(latest)
        self.telemetry.increment(
            METRIC_DISPATCH_OUTCOMES,
            tags={
                "outcome": "timeout_unknown",
                "reason": "INVERSE_UNKNOWN" if is_compensation else "REMOTE_EFFECT_UNKNOWN",
            },
        )
        self.log_event("DISPATCHER", "TIMEOUT_OUTCOME_UNKNOWN_RETAINED", {
            "occurrence_id": occurrence_id,
            "is_compensation": is_compensation,
            "dispatch_state": latest["dispatch_state"] if latest else row["dispatch_state"],
            "remote_effect_state": new_remote_state,
            "recovery_state": new_recovery_state,
            "outcome_state": "UNKNOWN"
        })
        return copy.deepcopy(latest)
