"""
Workflow Graph Compiler & Manifest-Selected Registered Evidence Verifier.
Implements:
- WorkflowCompiler: Compiles a workflow graph, versioned policy, and capability manifests
  into per-successor DependencyObligationRecords, a separately stored original-effect
  ObligationRecord, and AlternativeRecords (Claim 1(a), 5, 9, FIG. 3, [0038]–[0042]).
- EvidenceVerifierRegistry: Selects eligible registered verifiers according to capability
  manifests and evaluates finite predicate expression trees, freshness, and temporal closure
  (Claim 1(b), 4, 5, 13, 14, FIG. 1, [0028], [0041], [0046]–[0049]).
"""

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Tuple

from rollback_control.core.models import (
    ObligationState, DependencyObligationRecord,
    AlternativeRecord, ObligationRecord
)
from rollback_control.core.predicates import (
    PredicateNode, evaluate_predicate_tree,
    compute_subject_set_digest
)
from rollback_control.adapters.manifests import API_MANIFESTS


def derive_logical_occurrence_id(tenant_id: str, execution_id: str, successor_id: str, logical_action: str = "primary") -> str:
    """
    Deterministic logical occurrence identifier (Claim 7): a function ONLY of tenant, execution, successor
    operation and logical action. It excludes graph/policy revision, coordinator ownership epoch and
    authorization token, so token refresh, coordinator replacement and graph recompilation map the same
    logical action to the same outbox key.
    """
    digest = hashlib.sha256(json.dumps(
        [tenant_id, execution_id, successor_id, logical_action], separators=(",", ":")
    ).encode("utf-8")).hexdigest()[:24]
    return f"occ_{digest}"


@dataclass
class CompiledPlanResult:
    """Result of compiling a workflow graph, policy, and capability manifests (FIG. 3, [0038]–[0039])."""
    success: bool
    tenant_id: str
    execution_id: str
    graph_revision: int
    policy_revision: int
    manifest_revision: int
    compilation_digest: str
    original_obligation: Optional[ObligationRecord] = None
    dependency_obligations: Dict[str, DependencyObligationRecord] = field(default_factory=dict)
    alternatives: Dict[str, AlternativeRecord] = field(default_factory=dict)
    predicate_trees: Dict[str, PredicateNode] = field(default_factory=dict)
    blocked_obligations: List[str] = field(default_factory=list)
    rejection_error: Optional[str] = None


class EvidenceVerifierRegistry:
    """
    Registered evidence verifiers selected according to operation capability manifests
    (Claim 1(b), 4, 5, 13, 14, [0028], [0041], [0046]–[0049]).
    """
    def __init__(self, manifests: Optional[Dict[str, Dict[str, Any]]] = None):
        self.manifests = manifests or API_MANIFESTS
        self.participant_index = {m["participant_id"]: m for m in self.manifests.values()}
        self.verifier_revision = 1
        self.verifiers: Dict[str, Dict[str, Any]] = {
            "VERIFIER_WORK_ITEM_HANDOFF": {
                "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
                "required_authority": "WORK_ITEM_AUTHORITY_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,
                "supported_validity_modes": ["SNAPSHOT_ONLY", "DISPATCH_GUARDED"]
            },
            "VERIFIER_RESOURCE_REASSIGNMENT": {
                "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT",
                "required_authority": "NATIVE_FENCE_AUTHORITY_V1",
                "requires_temporal_closure": True,
                "proves_original_effect": True,
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED"]
            },
            "VERIFIER_HOST_RECOVERY": {
                "verifier_id": "VERIFIER_HOST_RECOVERY",
                "required_authority": "HOST_LEDGER_VERSION_AUTHORITY_V2",
                "requires_temporal_closure": True,
                "proves_original_effect": True,
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED"]
            },
            "VERIFIER_VERSIONED_RESOURCE": {
                "verifier_id": "VERIFIER_VERSIONED_RESOURCE",
                "required_authority": "HOST_LEDGER_VERSION_AUTHORITY_V2",
                "requires_temporal_closure": True,
                "proves_original_effect": True,
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED"]
            },
            "VERIFIER_NATIVE_FENCE_CLOSURE": {
                "verifier_id": "VERIFIER_NATIVE_FENCE_CLOSURE",
                "required_authority": "NATIVE_FENCE_AUTHORITY_V1",
                "requires_temporal_closure": True,
                "proves_original_effect": True,
                "supported_validity_modes": ["PARTICIPANT_GUARDED"]
            },
            "VERIFIER_PROCESSOR_REFUND_STATUS": {
                "verifier_id": "VERIFIER_PROCESSOR_REFUND_STATUS",
                "required_authority": "PROCESSOR_AUTHORITY_STRIPE_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,  # Processor status alone NEVER satisfies customer-credit obligation (Claim 14)
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
            },
            "VERIFIER_ISSUER_POSTING_FINAL": {
                "verifier_id": "VERIFIER_ISSUER_POSTING_FINAL",
                "required_authority": "ISSUER_BANK_POSTING_AUTHORITY_V1",
                "requires_temporal_closure": True,
                "proves_original_effect": True,  # Satisfies customer-credit obligation when finality == FINAL (Claim 14)
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED"]
            },
            "VERIFIER_DISPUTE_WEBHOOK": {
                "verifier_id": "VERIFIER_DISPUTE_WEBHOOK",
                "required_authority": "PROCESSOR_AUTHORITY_STRIPE_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,  # Dispute notification is dispute evidence + exposure estimate, never issuer posting
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
            },
            "VERIFIER_NOTIFICATION_RECEIPT": {
                "verifier_id": "VERIFIER_NOTIFICATION_RECEIPT",
                "required_authority": "NOTIFICATION_DELIVERY_GATEWAY_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,
                "supported_validity_modes": ["DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
            }
        }
        # Registered participant signing key secrets for cryptographic evidence verification ([0046]-[0047])
        self._key_secrets: Dict[str, bytes] = {}
        for m in self.manifests.values():
            pid = m["participant_id"]
            for kid in m.get("registered_keys", []):
                self._key_secrets[kid] = hashlib.sha256(f"evidence_hmac_secret::{pid}::{kid}::2026".encode("utf-8")).digest()

    def sign_evidence(self, participant_id: str, key_id: str, evidence: Dict[str, Any]) -> Dict[str, Any]:
        """
        Produces a canonical HMAC-SHA256 authenticated evidence envelope for a registered participant key ([0046]).
        Covers canonical payload excluding signature itself; binds key_id and algorithm.
        """
        manifest = self.participant_index.get(participant_id)
        if not manifest or key_id not in manifest.get("registered_keys", []):
            raise ValueError(f"UNREGISTERED_SIGNING_KEY: {key_id} for {participant_id}")
        secret = self._key_secrets[key_id]
        signed = dict(evidence)
        signed["key_id"] = key_id
        signed["sig_alg"] = "HMAC-SHA256"
        signed.setdefault("evidence_authority", manifest["evidence_authority"])
        canonical_payload = self._canonical_evidence_bytes(signed)
        signed["signature"] = hmac.new(secret, canonical_payload, hashlib.sha256).hexdigest()
        signed.pop("signature_valid", None)
        return signed

    @staticmethod
    def _canonical_evidence_bytes(evidence: Dict[str, Any]) -> bytes:
        filtered = {k: v for k, v in evidence.items() if k not in ("signature", "signature_valid")}
        return json.dumps(filtered, sort_keys=True).encode("utf-8")

    def select_verifier_for_manifest(
        self,
        participant_id: str,
        verifier_id: str,
        require_temporal_closure: bool = False
    ) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        """
        Selects a registered verifier only when its assumptions are supported by the
        applicable capability manifest (Claim 1(b), 5, [0028], FIG. 3 step 333).
        """
        manifest = self.participant_index.get(participant_id)
        if not manifest:
            return False, None, f"MANIFEST_NOT_FOUND_FOR_PARTICIPANT: {participant_id}"

        required_manifest_fields = {
            "operation_version", "evidence_authority",
            "identity_and_scope_binding", "freshness_condition",
            "temporal_closure_capability"
        }
        missing = required_manifest_fields - set(manifest.keys())
        if missing:
            return False, None, f"MANIFEST_INCOMPLETE_SPECIFICATION: missing {sorted(list(missing))}"

        if verifier_id not in self.verifiers:
            return False, None, f"UNREGISTERED_VERIFIER: {verifier_id}"

        supported = manifest.get("supported_verifiers", [])
        if verifier_id not in supported:
            return False, None, f"VERIFIER_NOT_SUPPORTED_BY_MANIFEST: {verifier_id} not in {participant_id}"

        verifier = self.verifiers[verifier_id]
        if manifest["evidence_authority"] != verifier["required_authority"]:
            return False, None, "MANIFEST_AUTHORITY_MISMATCH"

        if (require_temporal_closure or verifier.get("requires_temporal_closure")) and not manifest.get("capabilities", {}).get("supports_temporal_closure", False):
            return False, None, f"TEMPORAL_CLOSURE_UNSUPPORTED_BY_MANIFEST: {participant_id}"

        return True, verifier, None

    def verify_evidence(
        self,
        participant_id: str,
        verifier_id: str,
        predicate_tree: PredicateNode,
        evidence: Dict[str, Any],
        current_time: int,
        require_temporal_closure: bool = False,
        require_proves_original_effect: bool = False
    ) -> Tuple[bool, str]:
        """
        Evaluates evidence against the manifest-selected verifier, checking source authentication,
        manifest-declared identity and scope bindings, predicate expression tree, temporal freshness,
        and any temporal closure / original-effect proof requirement
        (Claim 1(b), 4, 5, 13, 14, [0041], [0046]–[0049]).
        """
        ok, verifier, err = self.select_verifier_for_manifest(
            participant_id, verifier_id, require_temporal_closure=require_temporal_closure
        )
        if not ok or not verifier:
            return False, err or "VERIFIER_SELECTION_FAILED"

        # P1 fix: a verifier that does not prove the original effect (e.g. work item handoff or
        # processor refund status) can NEVER satisfy an original-effect / restoration / customer-credit obligation.
        if require_proves_original_effect and not verifier.get("proves_original_effect", False):
            return False, f"VERIFIER_CANNOT_PROVE_ORIGINAL_EFFECT: {verifier_id}"

        manifest = self.participant_index[participant_id]

        # 1. Structural & cryptographic key provenance check ([0046]-[0047], Claim 1(b), 5; Fixes I-02)
        key_id = evidence.get("key_id")
        registered_keys = manifest.get("registered_keys", [])
        if not key_id or not isinstance(key_id, str):
            return False, "MISSING_SIGNING_KEY_ID"
        if registered_keys and key_id not in registered_keys:
            return False, f"UNREGISTERED_SIGNING_KEY: {key_id}"
        if evidence.get("signature_valid") is False:
            return False, "INVALID_EVIDENCE_SIGNATURE"
        signature = evidence.get("signature")
        if not signature or not isinstance(signature, str):
            return False, "MISSING_EVIDENCE_SIGNATURE"
        secret = self._key_secrets.get(key_id)
        if not secret:
            return False, f"UNREGISTERED_SIGNING_KEY_SECRET: {key_id}"
        expected_sig = hmac.new(secret, self._canonical_evidence_bytes(evidence), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return False, "INVALID_EVIDENCE_SIGNATURE"

        # 1b. Enforce manifest-declared identity and scope binding fields (Claim 5, P10 fix)
        verifier_bindings = manifest.get("verifier_identity_bindings", {})
        required_binding_fields = verifier_bindings.get(
            verifier_id, manifest.get("identity_and_scope_binding", [])
        )
        for field_name in required_binding_fields:
            val = evidence.get(field_name)
            if val is None or (isinstance(val, str) and not val.strip()):
                return False, f"MISSING_IDENTITY_OR_SCOPE_BINDING_FIELD: {field_name}"

        # 2. Temporal freshness & manifest contract checks ([0041], Claim 5, 8)
        valid_until = evidence.get("valid_until")
        if valid_until is not None and current_time >= valid_until:
            return False, f"EVIDENCE_EXPIRED: current_time={current_time} >= valid_until={valid_until}"

        observed_time = evidence.get("observed_time", current_time)
        freshness = manifest.get("freshness_condition", {})
        max_age = freshness.get("max_age_sec")
        if max_age is not None and (current_time - observed_time) > max_age:
            return False, f"EVIDENCE_STALE_MAX_AGE_EXCEEDED: age={current_time - observed_time} > {max_age}"
        if freshness.get("requires_finality") and evidence.get("finality") != freshness["requires_finality"]:
            return False, f"FINALITY_REQUIREMENT_UNMET: expected {freshness['requires_finality']}, got {evidence.get('finality')}"
        if freshness.get("allowed_statuses") and "status" in evidence and evidence["status"] not in freshness["allowed_statuses"]:
            return False, f"STATUS_NOT_ALLOWED_BY_MANIFEST: {evidence['status']}"
        if freshness.get("requires_exact_version") and "resource_version" not in evidence:
            return False, "MISSING_REQUIRED_RESOURCE_VERSION"

        # 3. Temporal closure check for restoration / original-effect predicates (Claim 13, [0048]-[0049])
        if require_temporal_closure or verifier.get("requires_temporal_closure"):
            closure = evidence.get("closure_data", {})
            # Local timeout or resource absence alone NEVER establishes temporal closure! (Claim 13)
            if closure.get("inferred_from_timeout") or closure.get("resource_absence_only"):
                return False, "TEMPORAL_CLOSURE_REJECTED_TIMEOUT_OR_ABSENCE_ALONE"
            has_participant_closure = bool(
                closure.get("native_rejection_tombstone")
                or closure.get("if_match_version_verified")
                or closure.get("participant_deadline_closed")
                or closure.get("bank_settlement_final")
            )
            if not has_participant_closure:
                return False, "MISSING_TEMPORAL_CLOSURE_EVIDENCE"

        # 4. Evaluate finite predicate expression tree (Claim 4, [0034]-[0036])
        enriched_evidence = dict(evidence)
        if "evidence_authority" not in enriched_evidence:
            enriched_evidence["evidence_authority"] = manifest["evidence_authority"]
        tree_ok, tree_reason = evaluate_predicate_tree(predicate_tree, enriched_evidence)
        if not tree_ok:
            return False, tree_reason

        return True, "VERIFIED"


class WorkflowCompiler:
    """
    Compiles a workflow graph, versioned policy, and operation-specific capability manifests
    into dependency obligation records, a separately stored original-effect obligation,
    and scoped alternative records (Claim 1(a), 2, 5, 9, FIG. 3, [0038]–[0042]).
    """
    def __init__(self, verifier_registry: Optional[EvidenceVerifierRegistry] = None):
        self.verifier_registry = verifier_registry or EvidenceVerifierRegistry()

    def compile(
        self,
        tenant_id: str,
        execution_id: str,
        graph_spec: Dict[str, Any],
        policy_spec: Dict[str, Any],
        manifests: Optional[Dict[str, Dict[str, Any]]] = None
    ) -> CompiledPlanResult:
        manifests_map = manifests or self.verifier_registry.manifests
        participant_index = {m["participant_id"]: m for m in manifests_map.values()}

        graph_rev = int(graph_spec.get("graph_revision", 1))
        policy_rev = int(policy_spec.get("policy_revision", 1))
        manifest_rev = int(graph_spec.get("manifest_revision", 1))

        canonical_inputs = json.dumps({
            "tenant_id": tenant_id,
            "execution_id": execution_id,
            "graph": graph_spec,
            "policy": policy_spec,
            "manifest_ids": sorted(list(manifests_map.keys()))
        }, sort_keys=True, default=lambda o: o.__dict__)
        comp_digest = hashlib.sha256(canonical_inputs.encode("utf-8")).hexdigest()

        # FIG. 3 Step 331: Validate graph structure and cycle bounds ([0038])
        if graph_spec.get("has_unbounded_cycle", False):
            return CompiledPlanResult(
                success=False, tenant_id=tenant_id, execution_id=execution_id,
                graph_revision=graph_rev, policy_revision=policy_rev,
                manifest_revision=manifest_rev, compilation_digest=comp_digest,
                rejection_error="INVALID_GRAPH_UNBOUNDED_CYCLE"
            )

        predecessor = graph_spec.get("predecessor")
        successors = graph_spec.get("successors", [])
        if not predecessor or len(successors) < 2:
            return CompiledPlanResult(
                success=False, tenant_id=tenant_id, execution_id=execution_id,
                graph_revision=graph_rev, policy_revision=policy_rev,
                manifest_revision=manifest_rev, compilation_digest=comp_digest,
                rejection_error="INVALID_GRAPH_MISSING_PREDECESSOR_OR_SUCCESSORS"
            )

        # Resolve shared subject scope and immutable subject snapshot digest ([0035], Claim 1(a))
        subjects = predecessor.get("subjects", [])
        sorted_subjects, cardinality, subject_digest = compute_subject_set_digest(subjects)
        if cardinality == 0:
            return CompiledPlanResult(
                success=False, tenant_id=tenant_id, execution_id=execution_id,
                graph_revision=graph_rev, policy_revision=policy_rev,
                manifest_revision=manifest_rev, compilation_digest=comp_digest,
                rejection_error="EMPTY_SUBJECT_SCOPE_REJECTED"
            )
        shared_scope = {
            "tenant_id": tenant_id,
            "subjects": sorted_subjects,
            "cardinality": cardinality,
            "subject_set_digest": subject_digest,
            **predecessor.get("scope_metadata", {})
        }

        # Check predecessor manifest & verifier support (FIG. 3 Step 333, Claim 5)
        pred_participant = predecessor["participant_id"]
        pred_verifier_id = predecessor["verifier_id"]
        pred_ok, _, pred_err = self.verifier_registry.select_verifier_for_manifest(
            pred_participant, pred_verifier_id,
            require_temporal_closure=predecessor.get("requires_temporal_closure", True)
        )

        # Create separately stored Original-Effect Obligation (Claim 1(a), [0037])
        orig_ob_id = predecessor["obligation_id"]
        orig_obligation = ObligationRecord(
            tenant_id=tenant_id,
            execution_id=execution_id,
            obligation_id=orig_ob_id,
            obligation_type=predecessor.get("obligation_type", "ORIGINAL_EFFECT"),
            predicate_name=predecessor["predicate_id"],
            state=ObligationState.OPEN,
            subject_scope=shared_scope,
            subject_set_digest=subject_digest,
            predecessor_id=predecessor["operation_id"],
            resolution_verifier=pred_verifier_id,
            permitted_resolution_verifiers=[pred_verifier_id],
            owner_id=predecessor.get("owner_id", "COORDINATOR")
        )

        predicate_trees: Dict[str, PredicateNode] = {}
        if "predicate_tree" in predecessor:
            predicate_trees[predecessor["predicate_id"]] = predecessor["predicate_tree"]

        blocked_obligations: List[str] = []
        if not pred_ok:
            blocked_obligations.append(orig_ob_id)

        # FIG. 3 Step 332: Validate and compile policy alternatives ([0031], [0039])
        alternatives_out: Dict[str, AlternativeRecord] = {}
        for alt_spec in policy_spec.get("alternatives", []):
            if not alt_spec.get("subject_scope") or not alt_spec.get("verifier_id") or not alt_spec.get("action_scope"):
                return CompiledPlanResult(
                    success=False, tenant_id=tenant_id, execution_id=execution_id,
                    graph_revision=graph_rev, policy_revision=policy_rev,
                    manifest_revision=manifest_rev, compilation_digest=comp_digest,
                    rejection_error="INCOMPLETE_ALTERNATIVE_SPECIFICATION"
                )
            repair_participant = alt_spec["repair_participant_id"]
            alt_verifier_id = alt_spec["verifier_id"]
            alt_ok, _, alt_err = self.verifier_registry.select_verifier_for_manifest(
                repair_participant, alt_verifier_id, require_temporal_closure=False
            )
            if not alt_ok:
                return CompiledPlanResult(
                    success=False, tenant_id=tenant_id, execution_id=execution_id,
                    graph_revision=graph_rev, policy_revision=policy_rev,
                    manifest_revision=manifest_rev, compilation_digest=comp_digest,
                    rejection_error=f"ALTERNATIVE_VERIFIER_UNSUPPORTED: {alt_err}"
                )
            alt_rec = AlternativeRecord(
                alternative_id=alt_spec["alternative_id"],
                obligation_id=alt_spec["obligation_id"],
                repair_route=alt_spec["repair_route"],
                alternative_predicate_id=alt_spec["alternative_predicate_id"],
                subject_scope=shared_scope,
                action_scope=alt_spec["action_scope"],
                verifier_id=alt_verifier_id,
                residual_obligation_rule=alt_spec.get("residual_obligation_rule", "RETAIN_OPEN"),
                repair_participant_id=repair_participant
            )
            alternatives_out[alt_rec.alternative_id] = alt_rec
            if "predicate_tree" in alt_spec:
                predicate_trees[alt_rec.alternative_predicate_id] = alt_spec["predicate_tree"]

        # Compile Dependency Obligations for each gated successor (Claim 1(a), [0029], [0039])
        dep_obligations: Dict[str, DependencyObligationRecord] = {}
        for succ in successors:
            succ_participant = succ["participant_id"]
            succ_manifest = participant_index.get(succ_participant)
            if not succ_manifest:
                return CompiledPlanResult(
                    success=False, tenant_id=tenant_id, execution_id=execution_id,
                    graph_revision=graph_rev, policy_revision=policy_rev,
                    manifest_revision=manifest_rev, compilation_digest=comp_digest,
                    rejection_error=f"UNKNOWN_SUCCESSOR_PARTICIPANT: {succ_participant}"
                )

            # Claim 9 / [0072]: Reject PARTICIPANT_GUARDED mode if participant lacks enforcement capability
            req_validity = succ.get("validity_mode", "DISPATCH_GUARDED")
            caps = succ_manifest.get("capabilities", {})
            supported_modes = caps.get("supported_validity_modes", [])
            if req_validity not in supported_modes:
                return CompiledPlanResult(
                    success=False, tenant_id=tenant_id, execution_id=execution_id,
                    graph_revision=graph_rev, policy_revision=policy_rev,
                    manifest_revision=manifest_rev, compilation_digest=comp_digest,
                    rejection_error=f"UNSUPPORTED_VALIDITY_MODE: {req_validity} not supported by {succ_participant}"
                )
            if req_validity == "PARTICIPANT_GUARDED" and not (caps.get("supports_conditional_write") or caps.get("enforces_acceptance_deadline")):
                return CompiledPlanResult(
                    success=False, tenant_id=tenant_id, execution_id=execution_id,
                    graph_revision=graph_rev, policy_revision=policy_rev,
                    manifest_revision=manifest_rev, compilation_digest=comp_digest,
                    rejection_error=f"PARTICIPANT_LACKS_ENFORCEMENT_CAPABILITY: {succ_participant}"
                )

            dep_ob_id = succ["obligation_id"]
            accepted_alts = succ.get("accepted_alternatives", [])
            for alt_id in accepted_alts:
                matched_alt = alternatives_out.get(alt_id)
                if not matched_alt or matched_alt.obligation_id != dep_ob_id:
                    return CompiledPlanResult(
                        success=False, tenant_id=tenant_id, execution_id=execution_id,
                        graph_revision=graph_rev, policy_revision=policy_rev,
                        manifest_revision=manifest_rev, compilation_digest=comp_digest,
                        rejection_error=f"UNKNOWN_OR_MISBOUND_ALTERNATIVE: {alt_id} for {dep_ob_id}"
                    )
            dep_rec = DependencyObligationRecord(
                tenant_id=tenant_id,
                execution_id=execution_id,
                obligation_id=dep_ob_id,
                predecessor_id=predecessor["operation_id"],
                successor_id=succ["successor_id"],
                predicate_id=predecessor["predicate_id"],
                subject_scope=shared_scope,
                subject_set_digest=subject_digest,
                accepted_witness_forms=succ.get("accepted_witness_forms", ["SIGNED_STATEMENT", "AUTHENTICATED_OBSERVATION"]),
                verifier_id=pred_verifier_id,
                freshness_rule=succ.get("freshness_rule", {"max_age_sec": 100}),
                closure_rule=succ.get("closure_rule", {"requires_temporal_closure": not bool(accepted_alts)}),
                policy_revision=policy_rev,
                accepted_alternatives=accepted_alts,
                original_obligation_id=orig_ob_id,
                required_operation=succ.get("required_operation"),
                required_template_id=succ.get("required_template_id"),
                required_status_code=succ.get("required_status_code")
            )
            dep_obligations[dep_ob_id] = dep_rec
            if not pred_ok and not accepted_alts:
                blocked_obligations.append(dep_ob_id)

        return CompiledPlanResult(
            success=True,
            tenant_id=tenant_id,
            execution_id=execution_id,
            graph_revision=graph_rev,
            policy_revision=policy_rev,
            manifest_revision=manifest_rev,
            compilation_digest=comp_digest,
            original_obligation=orig_obligation,
            dependency_obligations=dep_obligations,
            alternatives=alternatives_out,
            predicate_trees=predicate_trees,
            blocked_obligations=blocked_obligations
        )
