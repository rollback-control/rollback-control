"""
Core Recovery Coordinator, Workflow Compiler Integration, Atomic Qualification,
Digest-Bound Authorization Token Issuer, Credential-Holding Gateway (Gate 1),
Guarded Dispatch-Claim (Gate 2), Verified Resolution, and Retry Controller.
Implements the full two-gate authorization, retained-obligation, conditional
compensation, and conserved-capacity recovery control specification.
"""

import copy
import hmac
import json
import hashlib
import secrets
import uuid
import weakref
from typing import Dict, Any, List, Optional, Tuple

from rollback_control.core.models import (
    ObligationState, DispatchState, RemoteEffectState, RecoveryState,
    ValidityMode, ExecutionRecord, DependencyObligationRecord,
    AlternativeRecord, PreDispatchInversePlan
)
from rollback_control.core.predicates import (
    validate_template_payload, render_template_deterministic,
    is_completion_intent, compute_subject_set_digest,
    APPROVED_TEMPLATES, PredicateLeaf, PredicateNode, predicate_node_to_dict
)
from rollback_control.core.compiler import (
    WorkflowCompiler, EvidenceVerifierRegistry, CompiledPlanResult, derive_logical_occurrence_id
)
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.reconciliation.exposure_ledger import CreditExposureManager
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


# Recipient bound into the immutable outbox bytes when a notification caller supplies none at Gate 1.
DEFAULT_NOTIFICATION_RECIPIENT = "customer@example.com"


class CredentialHoldingGateway:
    """
    Credential-Holding Gateway (Claims 1(f)–(g), 3, 15, 16, 19; FIG. 1 ref 140).
    Holds participant credentials outside the proposing agent's boundary and serves
    as the sole authenticated call path that validates authorizations and transmits
    only committed, claimed immutable request bytes from the durable outbox.
    """
    def __init__(self, ledger: "CoordinatorLedger", credentials: Optional[Dict[str, str]] = None):
        self.ledger = ledger
        # M7 fix: unpredictable per-process secrets (previously SHA-256 of a fixed string).
        # Deployments pass credentials explicitly so a replacement coordinator keeps the same secrets.
        self._participant_credentials: Dict[str, str] = {
            pid: (credentials or {}).get(pid) or secrets.token_hex(32)
            for pid in ledger.participant_manifest_index.keys()
        }

    def has_credential(self, participant_id: str) -> bool:
        return participant_id in self._participant_credentials

    def verify_credential(self, participant_id: str, credential: str) -> bool:
        expected = self._participant_credentials.get(participant_id)
        if not expected or not isinstance(credential, str):
            return False
        return hmac.compare_digest(expected, credential)

    def authorize(self, *args, **kwargs) -> Dict[str, Any]:
        """Gateway entry point for Gate 1 atomic authorization (Claim 1(f), 15, 19)."""
        return self.ledger.gate1_authorize(*args, **kwargs)

    def submit_claimed_outbox_record(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any,
        recipient: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Submits stored immutable request bytes ONLY from a committed durable outbox record
        that has transitioned to CLAIMED via Gate 2 (Claims 1(g), 3, 10, 16).
        """
        row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return {"success": False, "error": "OUTBOX_RECORD_NOT_FOUND"}
        if row["dispatch_state"] != DispatchState.CLAIMED.value:
            return {"success": False, "error": "OUTBOX_RECORD_NOT_CLAIMED", "state": row["dispatch_state"]}
        # P11 fix (Claims 1(g), 20): a claimed occurrence whose outcome is already UNKNOWN must never be dispatched again.
        if row.get("outcome_state") == "UNKNOWN" or row.get("remote_effect_state") == RemoteEffectState.UNKNOWN.value:
            return {
                "success": False,
                "error": "OUTBOX_RECORD_OUTCOME_UNKNOWN",
                "outcome_state": row.get("outcome_state"),
                "remote_effect_state": row.get("remote_effect_state")
            }
        participant_id = row["participant_id"]
        if not self.has_credential(participant_id):
            return {"success": False, "error": "MISSING_PARTICIPANT_CREDENTIAL"}

        cred = self._participant_credentials[participant_id]

        envelope = json.loads(row["rendered_bytes"])
        # M1 fix: the recipient comes ONLY from the committed immutable bytes. A caller-supplied value
        # that differs is rejected; it is never used as a fallback.
        stored_recipient = envelope.get("recipient")
        if participant_id == "service_notification_v1":
            if not stored_recipient:
                return {"success": False, "error": "STORED_RECIPIENT_MISSING"}
            if recipient is not None and recipient != stored_recipient:
                self.ledger.log_event("GATEWAY", "POST_CLAIM_RECIPIENT_OVERRIDE_REJECTED", {
                    "occurrence_id": occurrence_id
                })
                return {"success": False, "error": "RECIPIENT_MISMATCH_WITH_STORED_BYTES"}
        effective_recipient = stored_recipient

        # Step [0051] / Claim 10: Durably record DISPATCHED_PENDING before wire transmission
        if not self.ledger.record_dispatch_pending(tenant_id, exec_id, occurrence_id):
            return {"success": False, "error": "FAILED_TO_RECORD_DISPATCH_PENDING"}

        immutable_params = copy.deepcopy(envelope.get("parameters", {}))
        if "rendered_message" in envelope:
            immutable_params["rendered_message"] = envelope["rendered_message"]
        if "participant_condition" in envelope:
            cond = envelope["participant_condition"]
            if "acceptance_deadline" in cond:
                immutable_params.setdefault("acceptance_deadline", cond["acceptance_deadline"])
            if "if_match_version" in cond:
                immutable_params.setdefault("if_match_version", cond["if_match_version"])

        op_name = envelope.get("operation", row["operation"])

        if hasattr(adapter_or_simulator, "deliver_notification") and participant_id == "service_notification_v1":
            tpl_id = immutable_params.get("template_id", "default_template")
            res = adapter_or_simulator.deliver_notification(
                recipient=effective_recipient,
                template=tpl_id,
                params=immutable_params,
                sim_time=self.ledger.sim_time,
                gateway_credential=cred
            )
            self.ledger.mark_dispatched(tenant_id, exec_id, occurrence_id)
            return {"success": True, "delivery_result": res, "submitted_bytes": row["rendered_bytes"]}

        if hasattr(adapter_or_simulator, "processor_execute_refund") and participant_id == "processor_pay_v1" and op_name == "refund":
            res = adapter_or_simulator.processor_execute_refund(
                pay_id=immutable_params["payment_id"],
                idemp_key=immutable_params["idempotency_key"],
                amount=immutable_params["amount"],
                sim_time=self.ledger.sim_time,
                acceptance_deadline=immutable_params.get("acceptance_deadline"),
                gateway_credential=cred
            )
            status = res.get("status_code") if isinstance(res, dict) else None
            if status in (408, 500, 502, 503, 504):
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": res.get("error", "PARTICIPANT_TIMEOUT_OR_ERROR"), "delivery_result": res}
            self.ledger.mark_dispatched(tenant_id, exec_id, occurrence_id)
            return {"success": True, "delivery_result": res, "submitted_bytes": row["rendered_bytes"]}

        if hasattr(adapter_or_simulator, "host_ledger_update") and participant_id == "service_host_ledger_v2" and op_name in ("conditional_update", "inverse_update"):
            res = adapter_or_simulator.host_ledger_update(
                host_id=immutable_params["host_id"],
                if_match_version=immutable_params["if_match_version"],
                delta=immutable_params["delta"],
                desc=immutable_params.get("description", "adjustment"),
                sim_time=self.ledger.sim_time,
                gateway_credential=cred
            )
            status = res.get("status_code") if isinstance(res, dict) else None
            if status in (408, 500, 502, 503, 504):
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=(op_name == "inverse_update"))
                return {"success": False, "error": res.get("error", "PARTICIPANT_TIMEOUT_OR_ERROR"), "delivery_result": res}
            self.ledger.mark_dispatched(
                tenant_id, exec_id, occurrence_id,
                remote_effect_state=RemoteEffectState.EFFECT_CONFIRMED.value if (op_name == "conditional_update" and status == 200) else None
            )
            return {"success": status == 200, "delivery_result": res, "submitted_bytes": row["rendered_bytes"]}

        if hasattr(adapter_or_simulator, "create_work_item") and participant_id == "service_work_item_v1" and op_name == "create_ticket":
            res = adapter_or_simulator.create_work_item(
                issue_ref=immutable_params["issue_ref"],
                assigned_owner=immutable_params["assigned_owner"],
                subject_digest=immutable_params["subject_digest"],
                sim_time=self.ledger.sim_time,
                gateway_credential=cred
            )
            self.ledger.mark_dispatched(
                tenant_id, exec_id, occurrence_id,
                remote_effect_state=RemoteEffectState.EFFECT_CONFIRMED.value
            )
            return {"success": True, "delivery_result": res, "submitted_bytes": row["rendered_bytes"]}

        if hasattr(adapter_or_simulator, "execute"):
            res = adapter_or_simulator.execute(
                op_name,
                immutable_params,
                self.ledger.sim_time,
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                gateway_credential=cred
            )
            status = res.get("status_code") if isinstance(res, dict) else 200
            if status in (408, 500, 502, 503, 504):
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=(op_name == "inverse_update"))
                return {"success": False, "error": res.get("error", "PARTICIPANT_TIMEOUT_OR_ERROR"), "delivery_result": res}
            eff_state = RemoteEffectState.EFFECT_CONFIRMED.value if (
                participant_id in ("service_host_ledger_v2", "service_work_item_v1") and op_name != "inverse_update" and status == 200
            ) else None
            self.ledger.mark_dispatched(tenant_id, exec_id, occurrence_id, remote_effect_state=eff_state)
            return {"success": True, "delivery_result": res, "submitted_bytes": row["rendered_bytes"]}

        return {"success": False, "error": "UNSUPPORTED_DISPATCH_TARGET"}


class CoordinatorLedger:
    """
    Authoritative transactional workflow recovery coordinator backed by SQLiteStorageEngine.
    """
    def __init__(
        self,
        key_by_token: bool = False,
        disable_gate2_guards: bool = False,
        storage_engine: Optional[SQLiteStorageEngine] = None,
        manifests: Optional[Dict[str, Dict[str, Any]]] = None,
        gateway_credentials: Optional[Dict[str, str]] = None
    ):
        self.sim_time = 0
        self._token_seq = 0
        self._signing_secret = b"coordinator_r7_hmac_secret_2026"

        self.manifests: Dict[str, Dict[str, Any]] = copy.deepcopy(manifests or API_MANIFESTS)
        self.participant_manifest_index: Dict[str, Dict[str, Any]] = {
            m["participant_id"]: m for m in self.manifests.values()
        }

        self._owns_storage = storage_engine is None
        self.storage_engine: SQLiteStorageEngine = storage_engine or SQLiteStorageEngine(":memory:")
        if self._owns_storage:
            weakref.finalize(self, self.storage_engine.close)

        self.verifier_registry = EvidenceVerifierRegistry(manifests=self.manifests)
        self.compiler = WorkflowCompiler(self.verifier_registry)
        self.gateway = CredentialHoldingGateway(self, credentials=gateway_credentials)
        self.exposure_manager = CreditExposureManager(
            storage_engine=self.storage_engine,
            verifier_registry=self.verifier_registry
        )

        self.executions: Dict[Tuple[str, str], ExecutionRecord] = {}
        self.compiled_plans: Dict[Tuple[str, str], CompiledPlanResult] = {}
        self.dependency_obligations: Dict[str, DependencyObligationRecord] = {}
        self.alternatives: Dict[str, AlternativeRecord] = {}
        self.obligations: Dict[str, Dict[str, Any]] = {}
        self.retained_obligations: Dict[str, Dict[str, Any]] = {}
        self.satisfaction_links: Dict[str, Dict[str, Any]] = {}
        self.inverse_plans: Dict[str, Dict[str, Any]] = {}
        self.effect_evidence: Dict[str, Dict[str, Any]] = {}
        self.issued_tokens: Dict[str, Dict[str, Any]] = {}
        self.outbox: Dict[Any, Dict[str, Any]] = {}
        self.consumed_tokens: Dict[str, Dict[str, Any]] = {}
        self.credit_exposure_ledger: Dict[str, Dict[str, Any]] = {}
        self.evidence_lots: Dict[str, Dict[str, Any]] = {}
        self.event_log: List[Dict[str, Any]] = []
        self._last_execution_key: Optional[Tuple[str, str]] = None

        # Ablation / feature switches for research comparisons
        self.key_by_token = key_by_token
        self.disable_gate2_guards = disable_gate2_guards

    def close(self):
        if self._owns_storage:
            self.storage_engine.close()

    # =========================================================================
    # AUTHORITATIVE REGISTRY & PER-EXECUTION REVISION PROPERTIES (Claims 6, 18, [0045]; P7 fix)
    # =========================================================================
    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> Dict[str, int]:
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

    def advance_owner_epoch(self, tenant_id: str, exec_id: str) -> Tuple[bool, int]:
        """Advances per-execution owner epoch via conditional ledger update ([0024], Claim 7)."""
        self._last_execution_key = (tenant_id, exec_id)
        cur_epoch = self.storage_engine.get_execution_revisions(tenant_id, exec_id)["owner_epoch"]
        return self.storage_engine.advance_owner_epoch(tenant_id, exec_id, cur_epoch, self.sim_time)

    # =========================================================================
    # LOGGING & EXECUTION RECORDS
    # =========================================================================
    def log_event(self, source: str, event: str, details: Dict[str, Any]):
        entry = {
            "step": len(self.event_log) + 1,
            "sim_time": self.sim_time,
            "source": source,
            "event": event,
            "details": details
        }
        self.event_log.append(entry)
        self.storage_engine.append_event_log(self.sim_time, source, event, details)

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
        graph_spec: Dict[str, Any],
        policy_spec: Dict[str, Any],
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
        self.storage_engine.persist_compiled_plan(
            tenant_id=tenant_id,
            exec_id=exec_id,
            graph_revision=res.graph_revision,
            policy_revision=res.policy_revision,
            manifest_revision=res.manifest_revision,
            compilation_digest=res.compilation_digest,
            plan_payload=plan_payload,
            sim_time=self.sim_time
        )
        self.get_or_create_execution(tenant_id, exec_id)

        # Persist original-effect obligation separately (block if no manifest-supported verifier exists! Fixes I-07)
        if res.original_obligation:
            orig = res.original_obligation
            orig_state = (
                ObligationState.CONFLICT_BLOCKED.value
                if orig.obligation_id in res.blocked_obligations
                else orig.state.value
            )
            self.storage_engine.persist_obligation(
                tenant_id=tenant_id,
                exec_id=exec_id,
                obligation_id=orig.obligation_id,
                ob_type=orig.obligation_type,
                subject_scope=orig.subject_scope,
                predicate_name=orig.predicate_name,
                state=orig_state,
                resolution_verifier=orig.resolution_verifier,
                owner_id=orig.owner_id,
                version=orig.version,
                sim_time=self.sim_time,
                subject_set_digest=orig.subject_set_digest,
                predecessor_id=orig.predecessor_id,
                preserve_existing_state=preserve_existing_obligations
            )
            persisted_orig = self.storage_engine.get_obligation(tenant_id, exec_id, orig.obligation_id)
            if persisted_orig:
                self.retained_obligations[orig.obligation_id] = persisted_orig
                self.obligations[orig.obligation_id] = persisted_orig

        # Persist compiled dependency obligations & alternatives
        for dep_id, dep in res.dependency_obligations.items():
            self.dependency_obligations[dep_id] = dep
            dep_state = (
                ObligationState.CONFLICT_BLOCKED.value
                if dep_id in res.blocked_obligations
                else ObligationState.OPEN.value
            )
            self.storage_engine.persist_obligation(
                tenant_id=tenant_id,
                exec_id=exec_id,
                obligation_id=dep.obligation_id,
                ob_type="DEPENDENCY_OBLIGATION",
                subject_scope=dep.subject_scope,
                predicate_name=dep.predicate_id,
                state=dep_state,
                resolution_verifier=dep.verifier_id,
                owner_id="COMPILER",
                version=1,
                sim_time=self.sim_time,
                subject_set_digest=dep.subject_set_digest,
                predecessor_id=dep.predecessor_id,
                successor_id=dep.successor_id,
                accepted_alternatives=dep.accepted_alternatives,
                preserve_existing_state=preserve_existing_obligations,
                original_obligation_id=dep.original_obligation_id or ""
            )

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
        new_graph_spec: Dict[str, Any],
        new_policy_spec: Dict[str, Any]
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
        repair_evidence: Dict[str, Any],
        subject_scope: Dict[str, Any],
        successor_occurrence_id: str = "*",
        valid_until: int = 100
    ) -> Dict[str, Any]:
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
            if alt_pred_id and alt_pred_id in compiled_trees:
                if predicate_node_to_dict(predicate_tree) != compiled_trees[alt_pred_id]:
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
            "observation_sequence": len(self.effect_evidence) + 1,
            "contract_revision": 1,
            "closure_data": repair_evidence.get("closure_data", {}),
            "key_id": repair_evidence["key_id"],
            "signature": repair_evidence["signature"],
            "admitted": True,
            "valid_until": repair_evidence.get("valid_until", valid_until),
            "payload": copy.deepcopy(repair_evidence),
            "observed_time": self.sim_time
        }

        # Ensure original-effect obligation remains unresolved (OPEN or CONFLICT_BLOCKED)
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
                orig_ob["state"] = ObligationState.CONFLICT_BLOCKED.value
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
        new_auth_rev, new_ev_rev = self.storage_engine.atomic_qualify_satisfaction_link(
            link=link_record,
            retained_obligation=orig_ob,
            evidence_record=ev_rec,
            sim_time=self.sim_time
        )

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
        resolution_evidence: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Resolves an original-effect or restoration obligation ONLY after:
        1. Checking that the obligation exists and enforcing its compiled resolution_verifier,
           subject_set_digest, and compiled predicate tree (P1 fix, Claims 1(b), 13, 14).
        2. Running the manifest-selected registered verifier with require_proves_original_effect=True
           and require_temporal_closure=True (so repair or processor-status verifiers can NEVER
           resolve an original-effect or customer-credit obligation).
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
            if pred_name and pred_name in compiled_trees:
                if predicate_node_to_dict(predicate_tree) != compiled_trees[pred_name]:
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
            "observation_sequence": len(self.effect_evidence) + 1,
            "contract_revision": 1,
            "closure_data": resolution_evidence.get("closure_data", {}),
            "key_id": resolution_evidence["key_id"],
            "signature": resolution_evidence["signature"],
            "admitted": True,
            "valid_until": resolution_evidence.get("valid_until", self.sim_time + 300),
            "payload": copy.deepcopy(resolution_evidence),
            "observed_time": self.sim_time
        }
        new_ev_rev = self.storage_engine.persist_effect_evidence(ev_rec, advance_evidence_revision=True)
        self.effect_evidence[ev_id] = ev_rec

        existing = self._get_obligation(tenant_id, exec_id, obligation_id) or {}
        version = int(existing.get("version", 0)) + 1
        new_auth_rev = self.storage_engine.persist_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id=obligation_id,
            ob_type=existing.get("obligation_type", existing.get("type", "ORIGINAL_EFFECT")),
            subject_scope=existing.get("subject_scope", {}),
            predicate_name=existing.get("predicate_name", obligation_id),
            state=ObligationState.RESOLVED.value,
            resolution_verifier=verifier_id,
            owner_id=existing.get("owner_id", "COORDINATOR"),
            version=version,
            sim_time=self.sim_time,
            subject_set_digest=existing.get("subject_set_digest", resolution_evidence.get("subject_set_digest", "")),
            bump_auth_on_change=True
        )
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
    ) -> Dict[str, Any]:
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

        first_constraints: Dict[str, Any] = {}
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
    def _compute_token_canonical_digest(token_fields: Dict[str, Any]) -> str:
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
        params: Dict[str, Any],
        token_id: Optional[str] = None,
        required_edge_id: Optional[str] = None,
        blocking_obligation_id: Optional[str] = None,
        expiry: Optional[int] = None,
        recipient: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Issues a single-use authorization token bound via canonical SHA-256 digest and HMAC
        signature to current revisions, satisfaction link, unresolved original-effect obligation,
        logical occurrence identifier, notification recipient (when applicable), and exact request
        constraints (Claim 1(e), 3, 8, [0067]; P5 & P7 fixes).
        Expiry is capped to no later than the earliest supporting-witness validity deadline.
        """
        self._last_execution_key = (tenant_id, exec_id)
        self._token_seq += 1
        # M4 fix: default token ids carry a random component so a replacement coordinator (whose
        # in-memory sequence restarts at 1) never collides with already-consumed token ids.
        t_id = token_id or f"TOK_{exec_id}_{occurrence_id}_{self._token_seq}_{uuid.uuid4().hex[:12]}"

        # P5 fix: bind notification recipient into the cryptographically signed authorization token.
        bound_recipient = recipient
        if participant_id == "service_notification_v1":
            bound_recipient = recipient if recipient is not None else DEFAULT_NOTIFICATION_RECIPIENT
            if not isinstance(bound_recipient, str) or not bound_recipient.strip():
                raise ValueError("INVALID_RECIPIENT: notification recipient must be a non-empty string")

        link = self._get_satisfaction_link(tenant_id, exec_id, required_edge_id) if required_edge_id else None
        orig = self._get_obligation(tenant_id, exec_id, blocking_obligation_id) if blocking_obligation_id else None

        # Derive deadline no later than earliest supporting-witness deadline (Claim 8, [0067])
        witness_deadlines: List[int] = []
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
        token_obj: Dict[str, Any] = {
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
    def _get_obligation(self, tenant_id: str, exec_id: str, ob_id: str) -> Optional[Dict[str, Any]]:
        d = self.storage_engine.get_obligation(tenant_id, exec_id, ob_id)
        if d:
            return d
        return self.retained_obligations.get(ob_id) or self.obligations.get(ob_id)

    def _get_all_obligations(self, tenant_id: str, exec_id: str) -> Dict[str, Dict[str, Any]]:
        return self.storage_engine.get_all_obligations(tenant_id, exec_id)

    def _get_satisfaction_link(self, tenant_id: str, exec_id: str, edge_id: str) -> Optional[Dict[str, Any]]:
        d = self.storage_engine.get_satisfaction_link(tenant_id, exec_id, edge_id)
        if d:
            return d
        return self.satisfaction_links.get(edge_id)

    # Obligation types whose RESOLVED transition must go through a verifier path (Claims 1(b), 13).
    VERIFIED_RESOLUTION_ONLY_TYPES = ("ORIGINAL_EFFECT", "HOST_RECOVERY", "CUSTOMER_CREDIT")

    def register_obligation(self, tenant_id: str, exec_id: str, obligation_id: str, ob_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Public entry point: registers or updates an obligation and atomically advances auth_revision
        on state transitions or when registering a new blocking obligation (Claims 1(c), 13, 18).
        Direct transition of an original-effect / recovery / customer-credit obligation to RESOLVED is
        REJECTED here regardless of any evidence identifier supplied: the only resolution paths are
        resolve_original_obligation() and verify_and_resolve_customer_credit(), which run the
        manifest-selected verifier (M2 fix: admitted-but-unrelated evidence, e.g. repair evidence,
        must never resolve the original-effect obligation).
        """
        existing = self._get_obligation(tenant_id, exec_id, obligation_id)
        ob_type = (
            ob_data.get("type") or ob_data.get("obligation_type")
            or (existing.get("obligation_type") if existing else "ORIGINAL_EFFECT")
        )
        if ob_data.get("state", "OPEN") == ObligationState.RESOLVED.value and ob_type in self.VERIFIED_RESOLUTION_ONLY_TYPES:
            self.log_event("OBLIGATION", "UNVERIFIED_RESOLUTION_REJECTED", {
                "obligation_id": obligation_id,
                "reason": "REQUIRES_VERIFIER_RESOLUTION_PATH"
            })
            return {"success": False, "error": "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED"}
        return self._register_obligation_unchecked(tenant_id, exec_id, obligation_id, ob_data)

    def _register_obligation_unchecked(self, tenant_id: str, exec_id: str, obligation_id: str, ob_data: Dict[str, Any]) -> Dict[str, Any]:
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
        dispute_evidence: Dict[str, Any],
        obligation_id: str = "DISPUTE_MUTUAL_EXCLUSION"
    ) -> Dict[str, Any]:
        """
        Authenticates a processor/acquirer dispute notification via VERIFIER_DISPUTE_WEBHOOK,
        records dispute evidence (advancing evidence_revision), records a separately typed
        exposure estimate (NOT proof of issuer posting), and registers the dispute reconciliation
        obligation (advancing auth_revision) (Claim 14, FIG. 8 ref 831/833).
        """
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        pred = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_DISPUTE_WEBHOOK",
                        expected_authority="PROCESSOR_AUTHORITY_STRIPE_V1",
                        tenant_id=tenant_id,
                        subject_set_digest=subj_digest,
                        field_path="payment_id",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=payment_id
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_DISPUTE_WEBHOOK",
                        expected_authority="PROCESSOR_AUTHORITY_STRIPE_V1",
                        tenant_id=tenant_id,
                        subject_set_digest=subj_digest,
                        field_path="event",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value="charge.dispute.created"
                    )
                )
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

        ev_id = dispute_evidence.get("evidence_id") or f"ev_dispute_{dispute_id}"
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
            "observation_sequence": len(self.effect_evidence) + 1,
            "contract_revision": 1,
            "closure_data": {},
            "key_id": dispute_evidence["key_id"],
            "signature": dispute_evidence["signature"],
            "admitted": True,
            "valid_until": dispute_evidence.get("valid_until", self.sim_time + 300),
            "payload": copy.deepcopy(dispute_evidence),
            "observed_time": self.sim_time
        }
        new_ev_rev = self.storage_engine.persist_effect_evidence(ev_rec, advance_evidence_revision=True)
        self.effect_evidence[ev_id] = ev_rec

        # Record separately typed exposure estimate (never a verified credit lot!)
        self.evidence_lots[f"ESTIMATE_DISPUTE_{dispute_id}"] = {
            "lot_id": f"ESTIMATE_DISPUTE_{dispute_id}",
            "amount": dispute_amount,
            "state": "PROVISIONAL_EXPOSURE_ESTIMATE",
            "source": "PROCESSOR_DISPUTE_WEBHOOK",
            "is_verified_credit_lot": False
        }
        self.exposure_manager.record_issuer_dispute_overlap(
            payment_id=payment_id,
            dispute_amount=dispute_amount,
            dispute_id=dispute_id,
            sim_time=self.sim_time
        )
        exp_summary = self.exposure_manager.get_summary(payment_id)
        if exp_summary is not None:
            self.credit_exposure_ledger[payment_id] = exp_summary

        ob_res = self.register_obligation(tenant_id, exec_id, obligation_id, {
            "obligation_id": obligation_id,
            "type": "DISPUTE_RECONCILIATION",
            "state": "ACTIVE",
            "subject_scope": {"payment_id": payment_id, "dispute_id": dispute_id},
            "subject_set_digest": subj_digest
        })
        return {
            "success": True,
            "evidence_id": ev_id,
            "evidence_revision": new_ev_rev,
            "auth_revision": ob_res["auth_revision"]
        }

    def verify_and_resolve_customer_credit(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        obligation_id: str,
        posting_evidence: Dict[str, Any],
        expected_amount: Optional[int] = None,
        expected_credit_effect_id: Optional[str] = None,
        expected_route: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Resolves the customer-credit obligation ONLY when authenticated final issuer-posting
        evidence passes VERIFIER_ISSUER_POSTING_FINAL (Claim 14, FIG. 8 ref 840/860).
        """
        self._last_execution_key = (tenant_id, exec_id)
        ok = self.exposure_manager.verify_and_record_issuer_posting(
            payment_id=payment_id,
            posting_evidence=posting_evidence,
            current_time=self.sim_time,
            expected_amount=expected_amount,
            expected_credit_effect_id=expected_credit_effect_id,
            expected_route=expected_route
        )
        if not ok:
            return {"success": False, "error": "ISSUER_POSTING_VERIFICATION_FAILED"}

        ev_id = posting_evidence.get("evidence_id") or f"ev_posting_{posting_evidence['credit_effect_id']}"
        _, _, subj_digest = compute_subject_set_digest([payment_id])
        ev_rec = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": "service_issuer_posting_v1",
            "stable_operation_id": f"op_posting_{posting_evidence['credit_effect_id']}",
            "request_digest": "",
            "effect_or_outcome": "ISSUER_CREDIT_FINAL",
            "resource_scope": {"payment_id": payment_id, "destination_scope": posting_evidence["destination_scope"]},
            "subject_set_digest": subj_digest,
            "resource_version": 1,
            "observation_sequence": len(self.effect_evidence) + 1,
            "contract_revision": 1,
            "closure_data": posting_evidence.get("closure_data", {}),
            "key_id": posting_evidence["key_id"],
            "signature": posting_evidence["signature"],
            "admitted": True,
            "valid_until": posting_evidence.get("valid_until", self.sim_time + 600),
            "payload": copy.deepcopy(posting_evidence),
            "observed_time": self.sim_time
        }
        new_ev_rev = self.storage_engine.persist_effect_evidence(ev_rec, advance_evidence_revision=True)
        self.effect_evidence[ev_id] = ev_rec

        # Verifier (VERIFIER_ISSUER_POSTING_FINAL) already accepted the evidence above.
        ob_res = self._register_obligation_unchecked(tenant_id, exec_id, obligation_id, {
            "obligation_id": obligation_id,
            "type": "CUSTOMER_CREDIT",
            "state": ObligationState.RESOLVED.value,
            "verified_evidence_id": ev_id
        })
        exp_summary = self.exposure_manager.get_summary(payment_id)
        if exp_summary is not None:
            self.credit_exposure_ledger[payment_id] = exp_summary
        return {
            "success": ob_res["success"],
            "evidence_id": ev_id,
            "evidence_revision": new_ev_rev,
            "auth_revision": ob_res.get("auth_revision", self.auth_revision)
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
        prestate_values: Dict[str, Any],
        operation_semantics: str,
        forward_params: Dict[str, Any],
        inverse_template: Dict[str, Any]
    ) -> PreDispatchInversePlan:
        """
        Creates and seals an immutable pre-dispatch inverse plan before forward execution,
        stored separately from subsequent forward-effect evidence (Claim 12, FIG. 5 ref 510, [0058]).
        """
        plan_id = f"plan_{stable_operation_id}"
        existing = self.storage_engine.get_inverse_plan(plan_id)
        if existing:
            return PreDispatchInversePlan(**existing)

        fwd_canonical = json.dumps(forward_params, sort_keys=True)
        fwd_digest = hashlib.sha256(fwd_canonical.encode("utf-8")).hexdigest()
        canonical_plan = json.dumps({
            "plan_id": plan_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "stable_operation_id": stable_operation_id,
            "participant_id": participant_id,
            "resource_id": resource_id,
            "prestate_version": prestate_version,
            "prestate_values": prestate_values,
            "operation_semantics": operation_semantics,
            "forward_request_digest": fwd_digest,
            "inverse_template": inverse_template
        }, sort_keys=True)
        plan_digest = hashlib.sha256(canonical_plan.encode("utf-8")).hexdigest()

        plan = PreDispatchInversePlan(
            plan_id=plan_id,
            tenant_id=tenant_id,
            execution_id=exec_id,
            stable_operation_id=stable_operation_id,
            participant_id=participant_id,
            resource_id=resource_id,
            prestate_version=prestate_version,
            prestate_values=copy.deepcopy(prestate_values),
            operation_semantics=operation_semantics,
            forward_request_digest=fwd_digest,
            inverse_template=copy.deepcopy(inverse_template),
            plan_digest=plan_digest,
            created_at=self.sim_time
        )
        plan_dict = {
            "plan_id": plan.plan_id,
            "tenant_id": plan.tenant_id,
            "execution_id": plan.execution_id,
            "stable_operation_id": plan.stable_operation_id,
            "participant_id": plan.participant_id,
            "resource_id": plan.resource_id,
            "prestate_version": plan.prestate_version,
            "prestate_values": plan.prestate_values,
            "operation_semantics": plan.operation_semantics,
            "forward_request_digest": plan.forward_request_digest,
            "inverse_template": plan.inverse_template,
            "plan_digest": plan.plan_digest,
            "created_at": plan.created_at
        }
        self.inverse_plans[plan_id] = plan_dict
        self.storage_engine.persist_inverse_plan(plan_dict)
        return plan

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
    ) -> Dict[str, Any]:
        """
        Records post-effect version evidence in append-only effect_evidence referencing
        the sealed pre-dispatch plan digest without mutating the sealed plan, and atomically
        advances evidence_revision (Claims 12, 18, [0058]; Fixes Probe I-11).
        """
        ev_id = f"ev_fwd_{stable_operation_id}_v{post_version}"
        _, _, subj_digest = compute_subject_set_digest([resource_id])
        manifest = self.participant_manifest_index.get(participant_id, {})
        key_id = (manifest.get("registered_keys") or ["key_host_ledger_v2"])[0]
        raw_payload = {
            "tenant_id": tenant_id,
            "resource_id": resource_id,
            "post_version": post_version,
            "resource_version": post_version,
            "subject_set_digest": subj_digest,
            "plan_digest_ref": plan_digest_ref,
            "observed_time": self.sim_time
        }
        signed = self.verifier_registry.sign_evidence(participant_id, key_id, raw_payload) if participant_id in self.participant_manifest_index else {"key_id": key_id, "signature": "sig_fwd"}
        ev = {
            "evidence_id": ev_id,
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "source_id": participant_id,
            "stable_operation_id": stable_operation_id,
            "request_digest": "",
            "effect_or_outcome": outcome,
            "resource_scope": {"resource_id": resource_id},
            "subject_set_digest": subj_digest,
            "resource_version": post_version,
            "observation_sequence": len(self.effect_evidence) + 1,
            "contract_revision": 1,
            "closure_data": {"if_match_version_verified": True},
            "key_id": signed["key_id"],
            "signature": signed["signature"],
            "admitted": True,
            "valid_until": self.sim_time + 120,
            "plan_digest_ref": plan_digest_ref,
            "payload": raw_payload,
            "observed_time": self.sim_time
        }
        new_ev_rev = self.storage_engine.persist_effect_evidence(ev, advance_evidence_revision=True)
        self.effect_evidence[ev_id] = ev
        ev["evidence_revision"] = new_ev_rev
        return ev

    def execute_conditional_compensation(
        self,
        tenant_id: str,
        exec_id: str,
        plan_id: str,
        forward_evidence_id: str,
        obligation_id: str,
        simulator: Any,
        forward_occurrence_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Loads the immutable pre-dispatch inverse plan and forward-effect evidence authoritatively
        from SQLite (surviving restarts, Fixes Probe I-10), durably records INVERSE_PENDING when a
        forward outbox occurrence is linked (Claim 10, 17, FIG. 4 ref 450), executes conditional
        compensation (`If-Match: v1`) carrying the gateway credential (Claim 12, 16), produces a
        CONFLICT_BLOCKED obligation + advances auth_revision on 412, and records INVERSE_UNKNOWN
        without erasing EFFECT_CONFIRMED or resolving the obligation on timeout / 5xx (P9 fix, Claim 17).
        """
        self._last_execution_key = (tenant_id, exec_id)
        plan = self.storage_engine.get_inverse_plan(plan_id) or self.inverse_plans.get(plan_id)
        fwd_ev = self.storage_engine.get_effect_evidence(forward_evidence_id) or self.effect_evidence.get(forward_evidence_id)
        if not plan or not fwd_ev:
            return {"success": False, "error": "MISSING_INVERSE_PLAN_OR_FORWARD_EVIDENCE"}

        # Durably record INVERSE_PENDING before sending compensation (Claims 10, 17; FIG. 4 ref 450)
        if forward_occurrence_id:
            fwd_row = self._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
            if fwd_row:
                self.storage_engine.update_outbox_state(
                    tenant_id, exec_id, forward_occurrence_id,
                    new_state=fwd_row["dispatch_state"],
                    recovery_state=RecoveryState.INVERSE_PENDING.value
                )

        expected_post_version = fwd_ev["resource_version"]
        inv_tpl = plan["inverse_template"]
        host_cred = self.gateway._participant_credentials.get("service_host_ledger_v2")
        try:
            res = simulator.host_ledger_update(
                host_id=plan["resource_id"],
                if_match_version=expected_post_version,
                delta=inv_tpl["delta"],
                desc=inv_tpl.get("description", "conditional_inverse"),
                sim_time=self.sim_time,
                gateway_credential=host_cred
            )
        except (TimeoutError, ConnectionError) as exc:
            res = {"status_code": 504, "error": f"COMPENSATION_TRANSPORT_ERROR: {exc}"}

        status_code = res.get("status_code") if isinstance(res, dict) else None
        if status_code == 412:
            if forward_occurrence_id:
                fwd_row = self._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
                if fwd_row:
                    self.storage_engine.update_outbox_state(
                        tenant_id, exec_id, forward_occurrence_id,
                        new_state=fwd_row["dispatch_state"],
                        recovery_state=RecoveryState.CONFLICT.value
                    )
            new_rev = self.storage_engine.persist_obligation(
                tenant_id=tenant_id,
                exec_id=exec_id,
                obligation_id=obligation_id,
                ob_type="ORIGINAL_EFFECT",
                subject_scope={"host_id": plan["resource_id"]},
                predicate_name=obligation_id,
                state=ObligationState.CONFLICT_BLOCKED.value,
                resolution_verifier="VERIFIER_HOST_RECOVERY",
                owner_id="COORDINATOR",
                version=expected_post_version,
                sim_time=self.sim_time,
                bump_auth_on_change=True
            )
            conflict_record = {
                "obligation_id": obligation_id,
                "type": "ORIGINAL_EFFECT",
                "state": ObligationState.CONFLICT_BLOCKED.value,
                "subject_scope": {"host_id": plan["resource_id"]},
                "current_version_observed": res.get("current_version"),
                "expected_forward_post_version": expected_post_version,
                "target_prestate_version": plan["prestate_version"],
                "required_delta": inv_tpl["delta"],
                "plan_digest_ref": plan["plan_digest"]
            }
            self.retained_obligations[obligation_id] = conflict_record
            self.obligations[obligation_id] = conflict_record
            self.get_or_create_execution(tenant_id, exec_id)
            self.log_event("RECOVERY", "INVERSE_CONFLICT_RECORDED", conflict_record)
            return {
                "success": False,
                "status_code": 412,
                "obligation_state": ObligationState.CONFLICT_BLOCKED.value,
                "conflict_record": copy.deepcopy(conflict_record),
                "auth_revision": new_rev
            }
        if status_code in (408, 500, 502, 503, 504) or status_code is None:
            # P9 fix (Claims 10, 17): lost/ambiguous compensation response records INVERSE_UNKNOWN
            # without erasing EFFECT_CONFIRMED or marking the original-effect obligation RESOLVED!
            if forward_occurrence_id:
                self.record_operation_timeout_unknown(tenant_id, exec_id, forward_occurrence_id, is_compensation=True)
            self.log_event("RECOVERY", "COMPENSATION_OUTCOME_UNKNOWN", {
                "obligation_id": obligation_id,
                "plan_id": plan_id,
                "status_code": status_code,
                "recovery_state": RecoveryState.INVERSE_UNKNOWN.value
            })
            return {
                "success": False,
                "status_code": status_code or 504,
                "error": "COMPENSATION_OUTCOME_UNKNOWN",
                "recovery_state": RecoveryState.INVERSE_UNKNOWN.value,
                "result": res
            }
        if status_code != 200:
            return {
                "success": False,
                "status_code": status_code,
                "error": res.get("error", "COMPENSATION_FAILED"),
                "result": res
            }
        if forward_occurrence_id:
            fwd_row = self._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
            if fwd_row:
                self.storage_engine.update_outbox_state(
                    tenant_id, exec_id, forward_occurrence_id,
                    new_state=fwd_row["dispatch_state"],
                    recovery_state=RecoveryState.VERIFIED_TERMINAL.value
                )
        return {"success": True, "status_code": 200, "result": res}

    # =========================================================================
    # CLAIM 11: RETRY ACCEPTANCE INTERVAL & AUTOMATIC RETRY DISPATCH
    # =========================================================================
    def evaluate_retry_acceptance_interval(
        self,
        participant_id: str,
        initial_dispatch_time: int,
        check_instant: int,
        remaining_delay_bound_sec: Optional[float] = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        has_dispute_block: bool = False,
        allow_participant_deadline: bool = False
    ) -> Dict[str, Any]:
        """
        Evaluates automatic retry eligibility under a participant deduplication contract
        (Claim 11, [0075], [0110]–[0112]; Fixes Probe I-13):
        - Rejects negative delay bounds, negative safety margins, or invalid clock drift rho outside [0, 1).
        - Computes E_min = initial_dispatch_time + L / (1 + rho).
        - Admission Mode 1 (PROVEN_ACCEPTANCE_BOUND): when B is provided and t_check + B + M < E_min
          (or <= when manifest expressly includes the endpoint).
        - Admission Mode 2 (PARTICIPANT_ENFORCED_DEADLINE): when B is omitted/unjustified (or exceeds E_min
          only if allow_participant_deadline=True) and participant supports enforces_acceptance_deadline
          and check_instant < E_min, selects participant_enforced_deadline = int(E_min).
        - Otherwise withholds retry and retains outcome UNKNOWN.
        """
        manifest = self.participant_manifest_index.get(participant_id)
        if not manifest or not manifest.get("capabilities", {}).get("supports_idempotency_keys", False):
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["NO_DEDUPLICATION_CONTRACT"],
                "outcome_if_withheld": "UNKNOWN"
            }

        if safety_margin_sec < 0 or clock_drift_rho < 0 or clock_drift_rho >= 1.0:
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["INVALID_TIMING_PARAMETERS"],
                "outcome_if_withheld": "UNKNOWN"
            }
        if remaining_delay_bound_sec is not None and remaining_delay_bound_sec < 0:
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["INVALID_NEGATIVE_DELAY_BOUND"],
                "outcome_if_withheld": "UNKNOWN"
            }

        caps = manifest["capabilities"]
        L = float(caps.get("idempotency_retention_sec", 0))
        includes_endpoint = bool(caps.get("includes_retention_endpoint", False))
        enforces_deadline = bool(caps.get("enforces_acceptance_deadline", False))
        e_min = initial_dispatch_time + (L / (1.0 + clock_drift_rho))

        reasons: List[str] = []
        mode = "WITHHELD"
        participant_deadline: Optional[int] = None
        latest_arrival: Optional[float] = None
        timing_ok = False

        if remaining_delay_bound_sec is not None:
            latest_arrival = check_instant + remaining_delay_bound_sec + safety_margin_sec
            timing_ok = (latest_arrival <= e_min) if includes_endpoint else (latest_arrival < e_min)
            if timing_ok:
                mode = "PROVEN_ACCEPTANCE_BOUND"
            else:
                reasons.append("RETENTION_BOUNDARY_EXCEEDED")

        # Alternative branch of Claim 11: select a participant-enforced acceptance deadline when supported ([0111])
        if not timing_ok and enforces_deadline and (remaining_delay_bound_sec is None or allow_participant_deadline):
            deadline_check = (check_instant <= e_min) if includes_endpoint else (check_instant < e_min)
            if deadline_check:
                timing_ok = True
                mode = "PARTICIPANT_ENFORCED_DEADLINE"
                participant_deadline = int(e_min)
                if "RETENTION_BOUNDARY_EXCEEDED" in reasons:
                    reasons.remove("RETENTION_BOUNDARY_EXCEEDED")
            elif "RETENTION_BOUNDARY_EXCEEDED" not in reasons:
                reasons.append("RETENTION_BOUNDARY_EXCEEDED")
        elif remaining_delay_bound_sec is None and not enforces_deadline:
            reasons.append("UNSUPPORTED_ACCEPTANCE_BOUND_AND_NO_PARTICIPANT_DEADLINE")

        if has_dispute_block:
            reasons.append("DISPUTE_RECONCILIATION_BLOCK")

        permitted = timing_ok and not has_dispute_block
        if not permitted:
            mode = "WITHHELD"
            participant_deadline = None

        self.log_event("RETRY_EVALUATOR", "RETRY_ELIGIBILITY_EVALUATED", {
            "participant_id": participant_id,
            "check_instant": check_instant,
            "latest_arrival": latest_arrival,
            "e_min": e_min,
            "mode": mode,
            "participant_enforced_deadline": participant_deadline,
            "retry_permitted": permitted,
            "reasons": reasons
        })
        return {
            "retry_permitted": permitted,
            "mode": mode,
            "latest_arrival": latest_arrival,
            "conservative_expiry_e_min": e_min,
            "participant_enforced_deadline": participant_deadline,
            "reasons": reasons,
            "outcome_if_withheld": "UNKNOWN"
        }

    def dispatch_automatic_retry(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any,
        initial_dispatch_time: int,
        remaining_delay_bound_sec: Optional[float] = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        allow_participant_deadline: bool = False
    ) -> Dict[str, Any]:
        """
        Executes an automatic retry for an uncertain operation reusing the EXACT stored action,
        immutable payload, and action-specific deduplication key without resetting the occurrence
        or creating a second outbox record (Claim 11, [0075], [0110]–[0112]).
        Rechecks current revisions, active dispute blocks, and deduplication acceptance contract.
        """
        row = self._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
        if row["remote_effect_state"] != RemoteEffectState.UNKNOWN.value:
            return {"success": False, "error": "OPERATION_NOT_IN_UNKNOWN_STATE", "state": row["remote_effect_state"]}

        # Recheck current per-execution & shared registry revisions, dispatch deadline, and dispute blocks ([0075], P6 fix)
        revs = self.storage_engine.get_execution_revisions(tenant_id, exec_id)
        guards = row["guards"]
        extra_block_reasons: List[str] = []
        if (
            guards["trust_epoch"] != revs["trust_registry_epoch"]
            or guards["verifier_rev"] != revs["verifier_revision"]
            or guards.get("policy_rev", 1) != revs["policy_revision"]
            or guards.get("manifest_rev", 1) != revs["manifest_revision"]
            or guards["auth_rev"] != revs["auth_revision"]
            or guards["evidence_rev"] != revs["evidence_revision"]
            or guards.get("graph_rev", 1) != revs["graph_revision"]
        ):
            extra_block_reasons.append("REVISION_GUARD_CHANGED")
        if self.sim_time >= int(row["dispatch_deadline"]):
            extra_block_reasons.append("DISPATCH_DEADLINE_EXPIRED")

        all_obs = self._get_all_obligations(tenant_id, exec_id)
        has_dispute_block = any(
            (ob.get("obligation_type") == "DISPUTE_RECONCILIATION" or oid in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION"))
            and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED")
            for oid, ob in all_obs.items()
        )

        eval_res = self.evaluate_retry_acceptance_interval(
            participant_id=row["participant_id"],
            initial_dispatch_time=initial_dispatch_time,
            check_instant=self.sim_time,
            remaining_delay_bound_sec=remaining_delay_bound_sec,
            safety_margin_sec=safety_margin_sec,
            clock_drift_rho=clock_drift_rho,
            has_dispute_block=has_dispute_block,
            allow_participant_deadline=allow_participant_deadline
        )
        all_reasons = list(eval_res["reasons"]) + [r for r in extra_block_reasons if r not in eval_res["reasons"]]
        if not eval_res["retry_permitted"] or extra_block_reasons:
            return {
                "success": False,
                "error": "RETRY_WITHHELD",
                "reasons": all_reasons,
                "remote_effect_state": row["remote_effect_state"],
                "retry_evaluation": eval_res
            }

        envelope = json.loads(row["rendered_bytes"])
        immutable_params = copy.deepcopy(envelope.get("parameters", {}))
        op_name = envelope.get("operation", row["operation"])
        acceptance_deadline = eval_res.get("participant_enforced_deadline")

        # Durably record the retry as DISPATCHED_PENDING BEFORE transmitting (Claim 10) and count it; the occurrence
        # is never reset to UNCLAIMED and the remote-effect state stays UNKNOWN until supported evidence arrives.
        self.storage_engine.update_outbox_state(
            tenant_id, exec_id, occurrence_id,
            new_state=DispatchState.DISPATCHED_PENDING.value,
            increment_retry=True
        )

        if hasattr(adapter_or_simulator, "processor_execute_refund") and row["participant_id"] == "processor_pay_v1" and op_name == "refund":
            res = adapter_or_simulator.processor_execute_refund(
                pay_id=immutable_params["payment_id"],
                idemp_key=immutable_params["idempotency_key"],
                amount=immutable_params["amount"],
                sim_time=self.sim_time,
                acceptance_deadline=acceptance_deadline,
                gateway_credential=self.gateway._participant_credentials.get("processor_pay_v1")
            )
            return {
                "success": res.get("status_code") == 200,
                "mode": eval_res["mode"],
                "reused_action_key": row["action_key"],
                "reused_idempotency_key": immutable_params["idempotency_key"],
                "participant_enforced_deadline": acceptance_deadline,
                "delivery_result": res
            }

        if hasattr(adapter_or_simulator, "execute"):
            # Adapter path (P6 fix): pass acceptance_deadline_override so the participant strictly enforces
            # the computed retry deadline (never falling back to a looser Gate 1 deadline).
            exec_kwargs: Dict[str, Any] = {
                "tenant_id": tenant_id,
                "exec_id": exec_id,
                "occurrence_id": occurrence_id,
                "gateway_credential": self.gateway._participant_credentials.get(row["participant_id"]),
            }
            if acceptance_deadline is not None and row["participant_id"] == "processor_pay_v1":
                exec_kwargs["acceptance_deadline_override"] = acceptance_deadline
            res = adapter_or_simulator.execute(op_name, immutable_params, self.sim_time, **exec_kwargs)
            return {
                "success": res.get("status_code") == 200,
                "mode": eval_res["mode"],
                "reused_action_key": row["action_key"],
                "reused_idempotency_key": immutable_params.get("idempotency_key"),
                "participant_enforced_deadline": acceptance_deadline,
                "delivery_result": res
            }

        return {"success": False, "error": "UNSUPPORTED_RETRY_TARGET"}

    def reconcile_uncertain_occurrence(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any
    ) -> Dict[str, Any]:
        """
        Reconciliation operation distinct from a replacement substantive effect (Claim 20).
        Queries authoritative outcome if supported by manifest; otherwise retains UNKNOWN.
        """
        row = self._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
        manifest = self.participant_manifest_index.get(row["participant_id"], {})
        if not manifest.get("capabilities", {}).get("supports_authoritative_query", False):
            return {
                "success": False,
                "reconciliation_type": "AUTHORITATIVE_QUERY_UNSUPPORTED",
                "occurrence_id": occurrence_id,
                "remote_effect_state": row["remote_effect_state"],
                "replacement_effect_created": False
            }
        envelope = json.loads(row["rendered_bytes"])
        params = envelope.get("parameters", {})
        if hasattr(adapter_or_simulator, "processor_query_refund") and "idempotency_key" in params:
            qres = adapter_or_simulator.processor_query_refund(params["idempotency_key"], self.sim_time)
            return {
                "success": qres.get("status_code") == 200,
                "reconciliation_type": "AUTHORITATIVE_QUERY",
                "occurrence_id": occurrence_id,
                "query_result": qres,
                "replacement_effect_created": False
            }
        return {"success": False, "reconciliation_type": "NO_QUERY_HANDLER", "replacement_effect_created": False}

    # =========================================================================
    # OUTBOX HELPERS
    # =========================================================================
    def _get_outbox_row_authoritative(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        db_row = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
        if db_row:
            self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(db_row)
            return db_row
        return None

    def get_claimed_outbox_row_authoritative(
        self,
        participant_id: str,
        operation: Optional[str] = None,
        tenant_id: Optional[str] = None,
        exec_id: Optional[str] = None,
        occurrence_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Reads committed CLAIMED outbox row directly from SQLite storage (survives restart, fixes Probe I-06)."""
        row = self.storage_engine.get_claimed_outbox_row_for_participant(
            participant_id=participant_id,
            operation=operation,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id
        )
        return copy.deepcopy(row) if row else None

    # =========================================================================
    # GATE 1: SINGLE-TRANSACTION ATOMIC AUTHORIZATION (Claims 1(d)–(f), 2, 3, 5, 6, 8, 9, 14, 15, 19)
    # =========================================================================
    def gate1_authorize(
        self,
        tenant_id: str,
        exec_id: str,
        token: Dict[str, Any],
        occurrence_id: str,
        participant_id: str,
        op_name: str,
        params: Dict[str, Any],
        validity_mode: Optional[str] = None,
        deadline: int = 100,
        required_edge_id: Optional[str] = None,
        blocking_obligation_id: Optional[str] = None,
        recipient: Optional[str] = None
    ) -> Dict[str, Any]:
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
            missing = sorted(list(required_token_keys - set(token.keys()))) if isinstance(token, dict) else ["NOT_A_DICT"]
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

        # Temporal expiry & deadline capping (Claim 8, [0067]; Fixes Probe I-09)
        token_expiry = int(token["expiry"])
        if self.sim_time >= token_expiry:
            return {"success": False, "error": "TOKEN_EXPIRED"}
        effective_deadline = min(int(deadline), token_expiry)
        if effective_deadline <= self.sim_time:
            self.log_event("GATE1", "ALREADY_EXPIRED_DEADLINE_REJECTED", {
                "occurrence_id": occurrence_id,
                "deadline": effective_deadline,
                "sim_time": self.sim_time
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
        participant_condition: Optional[Dict[str, Any]] = None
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
        inferred_tpl_id: Optional[str] = None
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

            if not inferred_tpl_id or inferred_tpl_id not in APPROVED_TEMPLATES:
                self.log_event("GATE1", "MISSING_OR_UNKNOWN_TEMPLATE_REJECTED", {"template_id": inferred_tpl_id, "op_name": op_name})
                return {
                    "success": False,
                    "error": "MISSING_OR_UNKNOWN_TEMPLATE",
                    "details": f"Template '{inferred_tpl_id}' is missing or not registered"
                }

            is_valid, err_msg = validate_template_payload(inferred_tpl_id, params)
            if not is_valid and err_msg:
                self.log_event("GATE1", "TEMPLATE_VALIDATION_REJECTED", {"template_id": inferred_tpl_id, "error": err_msg})
                if "UNAPPROVED_FIELD" in err_msg:
                    return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD", "details": err_msg}
                elif "UNAUTHORIZED_STATUS_CODE" in err_msg:
                    return {"success": False, "error": "UNAUTHORIZED_STATUS_CODE", "details": err_msg}
                elif "UNKNOWN_TEMPLATE" in err_msg:
                    return {"success": False, "error": "UNKNOWN_TEMPLATE", "details": err_msg}
                return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION", "details": err_msg}

            completion_requested = is_completion_intent(op_name, params) or APPROVED_TEMPLATES[inferred_tpl_id].get("is_completion_template", False)

            # Enforce compiled dependency obligation template/operation/status constraints (P3 fix: durable fallback across restarts!)
            if not completion_requested and required_edge_id:
                link_preview = self._get_satisfaction_link(tenant_id, exec_id, required_edge_id)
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
            blocking_obligation_id=blocking_obligation_id,
            participant_condition=participant_condition,
            recipient=recipient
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
            "blocking_obligation_id": blocking_obligation_id,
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
            key_by_token=self.key_by_token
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
            synced = self.exposure_manager.get_summary(pay_id)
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
        token_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Gate 2: Conditional Dispatch-Claim Transaction ([0070], [0104], Claim 1(g); Fixes Probes I-05 & I-14).
        Delegates entirely to SQLiteStorageEngine.atomic_gate2_claim so reading the durable row,
        verifying UNCLAIMED, rechecking deadline, authoritative registry & execution revisions,
        exposure revision, satisfaction link, and continuing obligation permission, and transitioning
        to CLAIMED (or STALE_BLOCKED on failure) happen TOGETHER in one BEGIN IMMEDIATE transaction.
        """
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        res = self.storage_engine.atomic_gate2_claim(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=lookup_occ,
            sim_time=self.sim_time,
            disable_gate2_guards=self.disable_gate2_guards
        )
        # Keep in-memory cache synchronized with authoritative SQLite state
        latest = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
        if latest:
            self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(latest)

        if res["success"]:
            self.log_event("GATE2", "ROW_CLAIMED", {"occurrence_id": lookup_occ, "t": self.sim_time})
            return {"success": True, "outbox_record": copy.deepcopy(res["outbox_record"])}
        else:
            self.log_event("GATE2", f"CLAIM_REJECTED_{res['error']}", {
                "occurrence_id": lookup_occ,
                "error": res["error"],
                "state": res.get("state") or res.get("current_state")
            })
            return res

    # =========================================================================
    # DISPATCH LIFECYCLE & ORTHOGONAL STATE UPDATES (Claims 1(g), 10, 17, 20)
    # =========================================================================
    def record_dispatch_pending(self, tenant_id: str, exec_id: str, occurrence_id: str, token_id: Optional[str] = None) -> bool:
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
        token_id: Optional[str] = None,
        remote_effect_state: Optional[str] = None
    ) -> Dict[str, Any]:
        """Marks an outbox row DISPATCHED only if CLAIMED/DISPATCHED_PENDING; persists dispatched_at cleanly (Fixes I-14)."""
        lookup_occ = token_id if (self.key_by_token and token_id) else occurrence_id
        row = self._get_outbox_row_authoritative(tenant_id, exec_id, lookup_occ)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
        if row["dispatch_state"] not in (DispatchState.CLAIMED.value, DispatchState.DISPATCHED_PENDING.value):
            self.log_event("DISPATCHER", "UNCLAIMED_DISPATCH_REJECTED", {
                "occurrence_id": lookup_occ,
                "current_state": row["dispatch_state"]
            })
            return {
                "success": False,
                "error": "CANNOT_DISPATCH_UNCLAIMED_ROW",
                "current_state": row["dispatch_state"]
            }

        self.storage_engine.update_outbox_state(
            tenant_id, exec_id, lookup_occ,
            new_state=DispatchState.DISPATCHED.value,
            dispatched_at=self.sim_time,
            remote_effect_state=remote_effect_state
        )
        self.storage_engine.consume_lot_allocation(tenant_id, exec_id, lookup_occ, self.sim_time)
        latest = self.storage_engine.get_outbox_row(tenant_id, exec_id, lookup_occ)
        if latest:
            self.outbox[(tenant_id, exec_id, lookup_occ)] = copy.deepcopy(latest)
        self.log_event("DISPATCHER", "ROW_DISPATCHED", {"occurrence_id": lookup_occ, "t": self.sim_time})
        return {"success": True, "outbox_record": copy.deepcopy(latest)}

    def record_operation_timeout_unknown(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        is_compensation: bool = False
    ) -> Optional[Dict[str, Any]]:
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
        self.log_event("DISPATCHER", "TIMEOUT_OUTCOME_UNKNOWN_RETAINED", {
            "occurrence_id": occurrence_id,
            "is_compensation": is_compensation,
            "dispatch_state": latest["dispatch_state"] if latest else row["dispatch_state"],
            "remote_effect_state": new_remote_state,
            "recovery_state": new_recovery_state,
            "outcome_state": "UNKNOWN"
        })
        return copy.deepcopy(latest)
