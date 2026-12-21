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
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.core.cache import BoundedLRUCache
from rollback_control.core.models import (
    AlternativeRecord,
    DependencyObligationRecord,
    ObligationRecord,
    ObligationState,
)
from rollback_control.core.observability import (
    METRIC_KEY_REVOCATIONS,
    METRIC_VERIFIER_CHECKS,
    SafeTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    normalize_reason_code,
    wrap_telemetry,
)
from rollback_control.core.predicates import PredicateNode, compute_subject_set_digest, evaluate_predicate_tree
from rollback_control.core.security import EvidenceSigner, HMACKeyProvider
from rollback_control.storage.protocol import StorageBackend

_VERIFIER_LOGGER = logging.getLogger("rollback_control.verifier")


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


def detect_workflow_graph_cycle(graph_spec: dict[str, Any]) -> list[str] | None:
    """
    Performs deterministic 3-color DFS cycle detection across explicit `edges` and implicit
    `predecessor`/`successors`/`depends_on`/`next` links in `graph_spec` (FIG. 3 Step 331, [0038]).

    Edges explicitly declared with `bounded=True` and a positive integer `max_iterations`
    represent bounded retry/loop constructs and are excluded from unbounded cycle detection.
    Returns the cycle node sequence (e.g. `["A", "B", "C", "A"]`) when an unbounded cycle exists,
    or `None` when the graph is a valid DAG.
    """
    adjacency: dict[str, list[str]] = {}

    def _add_node(node_id: str) -> None:
        if node_id not in adjacency:
            adjacency[node_id] = []

    def _add_edge(src: str, dst: str) -> None:
        _add_node(src)
        _add_node(dst)
        if dst not in adjacency[src]:
            adjacency[src].append(dst)

    for raw_node in graph_spec.get("nodes", []) or []:
        if isinstance(raw_node, dict):
            nid = raw_node.get("id") or raw_node.get("node_id") or raw_node.get("operation_id")
            if nid:
                _add_node(str(nid))
        elif raw_node is not None:
            _add_node(str(raw_node))

    for raw_edge in graph_spec.get("edges", []) or []:
        if isinstance(raw_edge, dict):
            max_iter = raw_edge.get("max_iterations")
            if (
                raw_edge.get("bounded") is True
                and isinstance(max_iter, int)
                and not isinstance(max_iter, bool)
                and max_iter > 0
            ):
                continue
            src = raw_edge.get("from") or raw_edge.get("source") or raw_edge.get("predecessor")
            dst = raw_edge.get("to") or raw_edge.get("target") or raw_edge.get("successor")
            if src is not None and dst is not None:
                _add_edge(str(src), str(dst))
        elif isinstance(raw_edge, (list, tuple)) and len(raw_edge) >= 2:
            _add_edge(str(raw_edge[0]), str(raw_edge[1]))

    predecessor = graph_spec.get("predecessor")
    pred_id: str | None = None
    if isinstance(predecessor, dict) and predecessor.get("operation_id"):
        pred_id = str(predecessor["operation_id"])
        _add_node(pred_id)
        for dep in predecessor.get("depends_on", []) or []:
            _add_edge(str(dep), pred_id)

    for succ in graph_spec.get("successors", []) or []:
        if not isinstance(succ, dict):
            continue
        succ_id_raw = succ.get("successor_id") or succ.get("operation_id")
        if not succ_id_raw:
            continue
        succ_id = str(succ_id_raw)
        _add_node(succ_id)
        if pred_id is not None:
            _add_edge(pred_id, succ_id)
        for dep in succ.get("depends_on", []) or []:
            _add_edge(str(dep), succ_id)
        for nxt in succ.get("next", []) or []:
            _add_edge(succ_id, str(nxt))
        for nxt in succ.get("next_nodes", []) or []:
            _add_edge(succ_id, str(nxt))

    # Deterministic 3-color DFS (0=WHITE unvisited, 1=GRAY on active stack, 2=BLACK finished)
    color: dict[str, int] = dict.fromkeys(adjacency, 0)
    stack: list[str] = []

    def _dfs(node: str) -> list[str] | None:
        color[node] = 1
        stack.append(node)
        for neighbor in sorted(adjacency.get(node, [])):
            state = color.get(neighbor, 0)
            if state == 1:
                idx = stack.index(neighbor)
                return [*stack[idx:], neighbor]
            if state == 0:
                found = _dfs(neighbor)
                if found is not None:
                    return found
        stack.pop()
        color[node] = 2
        return None

    for start in sorted(adjacency.keys()):
        if color[start] == 0:
            cycle = _dfs(start)
            if cycle is not None:
                return cycle
    return None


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
    original_obligation: ObligationRecord | None = None
    dependency_obligations: dict[str, DependencyObligationRecord] = field(default_factory=dict)
    alternatives: dict[str, AlternativeRecord] = field(default_factory=dict)
    predicate_trees: dict[str, PredicateNode] = field(default_factory=dict)
    blocked_obligations: list[str] = field(default_factory=list)
    rejection_error: str | None = None


class EvidenceVerifierRegistry:
    """
    Registered evidence verifiers selected according to operation capability manifests
    (Claim 1(b), 4, 5, 13, 14, [0028], [0041], [0046]–[0049]).
    """
    def __init__(
        self,
        manifests: dict[str, dict[str, Any]] | None = None,
        key_secrets: dict[str, bytes] | None = None,
        storage_engine: StorageBackend | None = None,
        strict_manifest_freshness: bool = True,
        max_cache_entries: int = 1024,
        signer: EvidenceSigner | None = None,
        telemetry: TelemetrySink | None = None
    ):
        self.manifests = manifests or API_MANIFESTS
        self.participant_index = {m["participant_id"]: m for m in self.manifests.values()}
        self.storage_engine: StorageBackend | None = storage_engine
        self.strict_manifest_freshness = bool(strict_manifest_freshness)
        self.telemetry: SafeTelemetrySink = wrap_telemetry(telemetry)
        self.verifier_revision = 1
        # Track highest seen observation_sequence / owner_epoch per (participant_id, subject_set_digest)
        # for manifest freshness conditions (`requires_monotonic_sequence`, `requires_epoch_fence`, Claim 5).
        # Persisted durably via StorageBackend when bound; bounded LRU fallback for standalone instances.
        self._highest_observation_seq: BoundedLRUCache[tuple[str, str], int] = BoundedLRUCache(max_size=max_cache_entries)
        self._highest_epoch_fence: BoundedLRUCache[tuple[str, str], int] = BoundedLRUCache(max_size=max_cache_entries)
        self._revoked_keys: set[tuple[str, str]] = set()
        self.verifiers: dict[str, dict[str, Any]] = {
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
                "required_authority": "PAYMENT_PROCESSOR_AUTHORITY_V1",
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
                "required_authority": "PAYMENT_PROCESSOR_AUTHORITY_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,  # Dispute notification is dispute evidence + exposure estimate, never issuer posting
                "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
            },
            "VERIFIER_MANUAL_CREDIT_REVIEW": {
                "verifier_id": "VERIFIER_MANUAL_CREDIT_REVIEW",
                "required_authority": "MANUAL_CREDIT_REVIEW_AUTHORITY_V1",
                "requires_temporal_closure": False,
                # A reviewer's signed decision closes a held refund only through the held-credit review
                # (atomic_decide_held_credit_review()); it never satisfies an obligation as ordinary evidence.
                "proves_original_effect": False,
                "supported_validity_modes": ["SNAPSHOT_ONLY"]
            },
            "VERIFIER_NOTIFICATION_RECEIPT": {
                "verifier_id": "VERIFIER_NOTIFICATION_RECEIPT",
                "required_authority": "NOTIFICATION_DELIVERY_GATEWAY_V1",
                "requires_temporal_closure": False,
                "proves_original_effect": False,
                "supported_validity_modes": ["DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
            }
        }
        # Pluggable cryptographic EvidenceSigner (defaults to zero-dependency CSPRNG HMACKeyProvider).
        # Production deployments may inject an asymmetric Ed25519/ECDSA/KMS EvidenceSigner.
        if signer is not None:
            self.signer: EvidenceSigner = signer
            self._key_secrets: dict[str, bytes] = dict(key_secrets or {})
        else:
            hmac_provider = HMACKeyProvider(key_secrets=key_secrets)
            for m in self.manifests.values():
                for kid in m.get("registered_keys", []):
                    hmac_provider.ensure_key(kid)
            self.signer = hmac_provider
            self._key_secrets = hmac_provider.key_secrets

    def is_key_revoked(self, participant_id: str, key_id: str) -> bool:
        """Checks authoritative trust registry (or in-memory fallback) for key revocation ([0045])."""
        if self.storage_engine is not None and self.storage_engine.is_signing_key_revoked(participant_id, key_id):
            return True
        return (participant_id, key_id) in self._revoked_keys

    def revoke_key(self, participant_id: str, key_id: str, reason: str = "", sim_time: int = 0) -> int:
        """
        Revokes a participant signing key and atomically advances `trust_registry_epoch`
        when backed by StorageBackend ([0045], Claims 6, 18).
        """
        self._revoked_keys.add((participant_id, key_id))
        if self.storage_engine is not None:
            new_epoch = self.storage_engine.revoke_signing_key(
                participant_id, key_id, reason=reason, sim_time=sim_time
            )
        else:
            new_epoch = 1
        self.telemetry.increment(
            METRIC_KEY_REVOCATIONS,
            tags={"participant_id": participant_id},
        )
        emit_structured_log(
            _VERIFIER_LOGGER,
            logging.WARNING,
            "SIGNING_KEY_REVOKED",
            participant_id=participant_id,
            key_id=key_id,
            reason=reason,
            new_trust_registry_epoch=new_epoch,
            sim_time=sim_time,
        )
        return new_epoch

    def sign_evidence(self, participant_id: str, key_id: str, evidence: dict[str, Any]) -> dict[str, Any]:
        """
        Produces a canonical authenticated evidence envelope using the configured EvidenceSigner ([0046]).
        Covers canonical payload excluding signature itself; binds key_id and algorithm.
        """
        manifest = self.participant_index.get(participant_id)
        if not manifest or key_id not in manifest.get("registered_keys", []):
            raise ValueError(f"UNREGISTERED_SIGNING_KEY: {key_id} for {participant_id}")
        if not self.signer.has_key(key_id):
            raise ValueError(f"UNREGISTERED_SIGNING_KEY_SECRET: {key_id}")
        signed = dict(evidence)
        signed["key_id"] = key_id
        signed["sig_alg"] = self.signer.algorithm
        signed.setdefault("evidence_authority", manifest["evidence_authority"])
        canonical_payload = self._canonical_evidence_bytes(signed)
        signed["signature"] = self.signer.sign(key_id, canonical_payload)
        signed.pop("signature_valid", None)
        return signed

    @staticmethod
    def _canonical_evidence_bytes(evidence: dict[str, Any]) -> bytes:
        filtered = {k: v for k, v in evidence.items() if k not in ("signature", "signature_valid")}
        return json.dumps(filtered, sort_keys=True).encode("utf-8")

    def select_verifier_for_manifest(
        self,
        participant_id: str,
        verifier_id: str,
        require_temporal_closure: bool = False
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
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
            return False, None, f"MANIFEST_INCOMPLETE_SPECIFICATION: missing {sorted(missing)}"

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
        evidence: dict[str, Any],
        current_time: int,
        require_temporal_closure: bool = False,
        require_proves_original_effect: bool = False,
        strict_freshness: bool | None = None
    ) -> tuple[bool, str]:
        """
        Evaluates evidence against the manifest-selected verifier, checking source authentication,
        manifest-declared identity and scope bindings, predicate expression tree, temporal freshness,
        and any temporal closure / original-effect proof requirement
        (Claim 1(b), 4, 5, 13, 14, [0041], [0046]–[0049]).
        """
        ok, reason = self._verify_evidence_impl(
            participant_id=participant_id,
            verifier_id=verifier_id,
            predicate_tree=predicate_tree,
            evidence=evidence,
            current_time=current_time,
            require_temporal_closure=require_temporal_closure,
            require_proves_original_effect=require_proves_original_effect,
            strict_freshness=strict_freshness,
        )
        reason_code = normalize_reason_code(reason, default="VERIFIED" if ok else "REJECTED")
        self.telemetry.increment(
            METRIC_VERIFIER_CHECKS,
            tags={
                "outcome": "verified" if ok else "rejected",
                "participant_id": participant_id,
                "verifier_id": verifier_id,
                "reason": reason_code,
            },
        )
        emit_structured_log(
            _VERIFIER_LOGGER,
            logging.DEBUG if ok else logging.WARNING,
            "EVIDENCE_VERIFIED" if ok else "EVIDENCE_VERIFICATION_REJECTED",
            participant_id=participant_id,
            verifier_id=verifier_id,
            key_id=evidence.get("key_id") if isinstance(evidence, dict) else None,
            reason=reason,
            current_time=current_time,
        )
        return ok, reason

    def _verify_evidence_impl(
        self,
        participant_id: str,
        verifier_id: str,
        predicate_tree: PredicateNode,
        evidence: dict[str, Any],
        current_time: int,
        require_temporal_closure: bool = False,
        require_proves_original_effect: bool = False,
        strict_freshness: bool | None = None
    ) -> tuple[bool, str]:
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

        # 1. Structural, trust-revocation & cryptographic key provenance check ([0045]-[0047], Claim 1(b), 5; Fixes I-02)
        key_id = evidence.get("key_id")
        registered_keys = manifest.get("registered_keys", [])
        if not key_id or not isinstance(key_id, str):
            return False, "MISSING_SIGNING_KEY_ID"
        if registered_keys and key_id not in registered_keys:
            return False, f"UNREGISTERED_SIGNING_KEY: {key_id}"
        if self.is_key_revoked(participant_id, key_id):
            return False, f"SIGNING_KEY_REVOKED: {key_id}"
        if evidence.get("signature_valid") is False:
            return False, "INVALID_EVIDENCE_SIGNATURE"
        signature = evidence.get("signature")
        if not signature or not isinstance(signature, str):
            return False, "MISSING_EVIDENCE_SIGNATURE"
        if not self.signer.has_key(key_id):
            return False, f"UNREGISTERED_SIGNING_KEY_SECRET: {key_id}"
        if not self.signer.verify(key_id, self._canonical_evidence_bytes(evidence), signature):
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

        # Claim 5 freshness enforcement: durable monotonic sequence & epoch fence (survives restart via SQLite!)
        enforce_strict_freshness = self.strict_manifest_freshness if strict_freshness is None else bool(strict_freshness)
        subj_key = str(evidence.get("subject_set_digest") or evidence.get("subject_digest") or evidence.get("payment_id") or "")
        if self.storage_engine is not None:
            prev_seq, prev_ep = self.storage_engine.get_verifier_watermark(participant_id, subj_key)
        else:
            prev_seq = self._highest_observation_seq.get((participant_id, subj_key), 0)
            prev_ep = self._highest_epoch_fence.get((participant_id, subj_key), 0)

        obs_seq_to_record: int | None = None
        epoch_to_record: int | None = None
        if freshness.get("requires_monotonic_sequence"):
            if "observation_sequence" in evidence:
                seq_val = evidence["observation_sequence"]
                if isinstance(seq_val, bool) or not isinstance(seq_val, int) or seq_val <= 0:
                    return False, "INVALID_OBSERVATION_SEQUENCE"
                if seq_val < prev_seq:
                    return False, f"STALE_OBSERVATION_SEQUENCE: {seq_val} < {prev_seq}"
                obs_seq_to_record = seq_val
            elif enforce_strict_freshness:
                return False, "MISSING_OBSERVATION_SEQUENCE"

        if freshness.get("requires_epoch_fence"):
            if "owner_epoch" in evidence:
                ep_val = evidence["owner_epoch"]
                if isinstance(ep_val, bool) or not isinstance(ep_val, int) or ep_val <= 0:
                    return False, "INVALID_EPOCH_FENCE"
                if ep_val < prev_ep:
                    return False, f"STALE_EPOCH_FENCE: {ep_val} < {prev_ep}"
                epoch_to_record = ep_val
            elif enforce_strict_freshness:
                return False, "MISSING_EPOCH_FENCE"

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

        # Advance durable monotonic watermarks atomically only after full verification succeeds
        if obs_seq_to_record is not None or epoch_to_record is not None:
            if self.storage_engine is not None:
                wm_ok, wm_reason = self.storage_engine.advance_verifier_watermark(
                    participant_id,
                    subj_key,
                    observation_seq=obs_seq_to_record,
                    owner_epoch=epoch_to_record,
                    sim_time=current_time
                )
                if not wm_ok:
                    return False, wm_reason
            if obs_seq_to_record is not None:
                self._highest_observation_seq[(participant_id, subj_key)] = max(
                    self._highest_observation_seq.get((participant_id, subj_key), 0), obs_seq_to_record
                )
            if epoch_to_record is not None:
                self._highest_epoch_fence[(participant_id, subj_key)] = max(
                    self._highest_epoch_fence.get((participant_id, subj_key), 0), epoch_to_record
                )

        return True, "VERIFIED"


class WorkflowCompiler:
    """
    Compiles a workflow graph, versioned policy, and operation-specific capability manifests
    into dependency obligation records, a separately stored original-effect obligation,
    and scoped alternative records (Claim 1(a), 2, 5, 9, FIG. 3, [0038]–[0042]).
    """
    def __init__(self, verifier_registry: EvidenceVerifierRegistry | None = None):
        self.verifier_registry = verifier_registry or EvidenceVerifierRegistry()

    def compile(
        self,
        tenant_id: str,
        execution_id: str,
        graph_spec: dict[str, Any],
        policy_spec: dict[str, Any],
        manifests: dict[str, dict[str, Any]] | None = None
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
            "manifest_ids": sorted(manifests_map.keys())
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
        detected_cycle = detect_workflow_graph_cycle(graph_spec)
        if detected_cycle is not None:
            return CompiledPlanResult(
                success=False, tenant_id=tenant_id, execution_id=execution_id,
                graph_revision=graph_rev, policy_revision=policy_rev,
                manifest_revision=manifest_rev, compilation_digest=comp_digest,
                rejection_error=f"INVALID_GRAPH_UNBOUNDED_CYCLE: {' -> '.join(detected_cycle)}"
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
        pred_ok, _, _pred_err = self.verifier_registry.select_verifier_for_manifest(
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

        predicate_trees: dict[str, PredicateNode] = {}
        if "predicate_tree" in predecessor:
            predicate_trees[predecessor["predicate_id"]] = predecessor["predicate_tree"]

        blocked_obligations: list[str] = []
        if not pred_ok:
            blocked_obligations.append(orig_ob_id)

        # FIG. 3 Step 332: Validate and compile policy alternatives ([0031], [0039])
        alternatives_out: dict[str, AlternativeRecord] = {}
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
        dep_obligations: dict[str, DependencyObligationRecord] = {}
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
