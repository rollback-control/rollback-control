"""
Core Recovery Coordinator & Two-Gate Authorization Ledger.
Implements Gate 1 (Atomic Authorization Transaction) and Gate 2 (Guarded Dispatch-Claim).
"""

import json
import hashlib
from typing import Dict, Any, List, Optional, Tuple, Set

from rollback_control.core.models import (
    ObligationState, DispatchState, ValidityMode,
    AuthorizationGuard, ExecutionRecord, ObligationRecord,
    EdgeSatisfactionLink, OutboxRecord, CreditExposureRecord
)
from rollback_control.core.predicates import validate_template_payload, APPROVED_TEMPLATES
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

class CoordinatorLedger:
    """
    Authoritative coordinator ledger implementing two-gate pipeline,
    stable logical occurrence identity, and orthogonal state dimensions.
    """
    def __init__(self, key_by_token: bool = False, disable_gate2_guards: bool = False, storage_engine: Optional[SQLiteStorageEngine] = None):
        self.sim_time = 0
        self.auth_revision = 1
        self.evidence_revision = 1
        self.trust_registry_epoch = 1
        self.storage_engine = storage_engine

        self.executions: Dict[Tuple[str, str], ExecutionRecord] = {}
        self.obligations: Dict[str, Dict[str, Any]] = {}
        self.retained_obligations: Dict[str, Dict[str, Any]] = {}
        self.satisfaction_links: Dict[str, Dict[str, Any]] = {}
        self.outbox: Dict[Any, Dict[str, Any]] = {}
        self.consumed_tokens: Dict[str, Dict[str, Any]] = {}
        self.credit_exposure_ledger: Dict[str, Dict[str, Any]] = {}
        self.evidence_lots: Dict[str, Dict[str, Any]] = {}
        self.event_log: List[Dict[str, Any]] = []

        # Ablation / feature switches for research comparisons
        self.key_by_token = key_by_token
        self.disable_gate2_guards = disable_gate2_guards

    def log_event(self, source: str, event: str, details: Dict[str, Any]):
        self.event_log.append({
            "step": len(self.event_log) + 1,
            "sim_time": self.sim_time,
            "source": source,
            "event": event,
            "details": details
        })

    def get_or_create_execution(self, tenant_id: str, exec_id: str) -> ExecutionRecord:
        key = (tenant_id, exec_id)
        if key not in self.executions:
            self.executions[key] = ExecutionRecord(
                tenant_id=tenant_id,
                execution_id=exec_id,
                auth_revision=self.auth_revision,
                evidence_revision=self.evidence_revision,
                trust_epoch=self.trust_registry_epoch,
                created_at=self.sim_time,
                updated_at=self.sim_time
            )
        return self.executions[key]

    # =========================================================================

    def _get_obligation(self, tenant_id: str, exec_id: str, ob_id: str) -> Optional[Dict[str, Any]]:
        # Check memory retained obligations
        if ob_id in self.retained_obligations:
            return self.retained_obligations[ob_id]
        # Check memory general obligations
        if ob_id in self.obligations:
            return self.obligations[ob_id]
        # Check persistent storage if connected
        if self.storage_engine:
            d = self.storage_engine.get_obligation(tenant_id, exec_id, ob_id)
            if d:
                return d
        return None

    def register_obligation(self, tenant_id: str, exec_id: str, obligation_id: str, ob_data: Dict[str, Any]):
        self.obligations[obligation_id] = ob_data
        if self.storage_engine:
            self.storage_engine.persist_obligation(
                tenant_id=tenant_id,
                exec_id=exec_id,
                obligation_id=obligation_id,
                ob_type=ob_data.get("type", "ORIGINAL_EFFECT"),
                subject_scope=ob_data.get("subject_scope", {}),
                predicate_name=ob_data.get("predicate_name", obligation_id),
                state=ob_data.get("state", "OPEN"),
                resolution_verifier=ob_data.get("resolution_verifier", "VERIFIER_DEFAULT"),
                owner_id=ob_data.get("owner_id", "COORDINATOR"),
                version=ob_data.get("version", 1),
                sim_time=self.sim_time
            )

    def _is_token_consumed(self, token_id: str) -> bool:
        if token_id in self.consumed_tokens:
            return True
        if self.storage_engine:
            return self.storage_engine.is_token_consumed(token_id)
        return False

    def _record_token_consumption(self, token_id: str, occurrence_id: str):
        self.consumed_tokens[token_id] = {"t": self.sim_time, "occ": occurrence_id}
        if self.storage_engine:
            self.storage_engine.consume_token(token_id, occurrence_id, self.sim_time)
    # GATE 1: ATOMIC AUTHORIZATION TRANSACTION (R3 [0107], Claim 1(f))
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
        validity_mode: str = "PARTICIPANT_GUARDED",
        deadline: int = 100,
        required_edge_id: Optional[str] = None,
        blocking_obligation_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Gate 1: Verifies token, trust epoch, predicates, template anti-smuggling,
        and atomically registers outbox record keyed by stable logical occurrence.
        """
        token_id = token["token_id"]

        # 1. Single-use token consumption check
        if token_id in self.consumed_tokens:
            self.log_event("GATE1", "TOKEN_ALREADY_CONSUMED_REJECTED", {"token_id": token_id})
            return {"success": False, "error": "TOKEN_ALREADY_CONSUMED"}

        # 2. Trust epoch check
        if token.get("trust_epoch", 1) != self.trust_registry_epoch:
            self.log_event("GATE1", "TRUST_EPOCH_MISMATCH_REJECTED", {
                "token_epoch": token.get("trust_epoch"),
                "current_epoch": self.trust_registry_epoch
            })
            return {"success": False, "error": "TRUST_REGISTRY_EPOCH_MISMATCH"}

        # 3. Predicate & Obligation Enforcement (R3 [0107], Claim 1(d))
        # Completion notification is strictly blocked if original obligation is not RESOLVED
        if op_name in ("send_completion_notification", "completion_notice"):
            target_ob = blocking_obligation_id or "HOST_RECOVERY_OBLIGATION"
            ob_record = self.retained_obligations.get(target_ob) or self.obligations.get(target_ob)
            if ob_record and ob_record.get("state") != ObligationState.RESOLVED.value and ob_record.get("state") != "RESOLVED":
                self.log_event("GATE1", "COMPLETION_BLOCKED_BY_OBLIGATION", {
                    "occurrence_id": occurrence_id,
                    "blocking_obligation": target_ob,
                    "current_state": ob_record.get("state")
                })
                return {
                    "success": False,
                    "error": "BLOCKED_BY_ORIGINAL_OBLIGATION",
                    "blocking_obligation": target_ob,
                    "current_state": ob_record.get("state")
                }

        # 4. Approved Template Schema Enforcement & Anti-Smuggling (R3 [0107], Claim 1(d))
        if op_name in ("notify", "send_notification", "send_completion_notification"):
            tpl_id = params.get("template_id")
            if not tpl_id:
                if "dispute_id" in params:
                    tpl_id = "TPL_REFUND_INVESTIGATION_PENDING_V1"
                elif "ticket_id" in params:
                    tpl_id = "TPL_HOST_ADJUSTMENT_PENDING_V1"
                elif op_name == "send_completion_notification":
                    tpl_id = "TPL_COMPLETION_NOTICE_V1"

            if tpl_id:
                is_valid, err_msg = validate_template_payload(tpl_id, params)
                if not is_valid:
                    self.log_event("GATE1", "TEMPLATE_VALIDATION_REJECTED", {"template_id": tpl_id, "error": err_msg})
                    if "UNAPPROVED_FIELD" in err_msg:
                        return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD", "details": err_msg}
                    elif "UNAUTHORIZED_STATUS_CODE" in err_msg:
                        return {"success": False, "error": "UNAUTHORIZED_STATUS_CODE", "details": err_msg}
                    elif "UNKNOWN_TEMPLATE" in err_msg:
                        return {"success": False, "error": "UNKNOWN_TEMPLATE", "details": err_msg}
                    else:
                        return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION", "details": err_msg}

        # 5. Canonical Request Digest Hashing (R3 [0106], Claim 1(f))
        canonical_payload = json.dumps({
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "operation": op_name,
            "parameters": params
        }, sort_keys=True)
        request_digest = hashlib.sha256(canonical_payload.encode()).hexdigest()

        # 6. Unique Logical Occurrence Constraint: (tenant_id, exec_id, occurrence_id)
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)

        existing = self.outbox.get(outbox_key)
        if existing:
            # Reused occurrence: verify request digest matches exactly
            if existing["request_digest"] == request_digest:
                self.consumed_tokens[token_id] = {"t": self.sim_time, "occ": occurrence_id}
                self.log_event("GATE1", "OCCURRENCE_REUSED_IDEMPOTENT", {
                    "occurrence_id": occurrence_id,
                    "token": token_id,
                    "dispatch_state": existing["dispatch_state"]
                })
                return {"success": True, "outbox_record": existing, "status": "EXISTING_REUSED"}
            else:
                self.log_event("GATE1", "BINDING_CONFLICT_REJECTED", {"occurrence_id": occurrence_id})
                return {"success": False, "error": "BINDING_CONFLICT"}

        # 7. Create Outbox Row Atomically
        row = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "token_id": token_id,
            "operation": op_name,
            "request_digest": request_digest,
            "rendered_bytes": canonical_payload,
            "participant_id": participant_id,
            "action_key": f"act_{occurrence_id}",
            "validity_mode": validity_mode,
            "dispatch_deadline": deadline,
            "dispatch_state": DispatchState.UNCLAIMED.value,
            "required_edge_id": required_edge_id,
            "blocking_obligation_id": blocking_obligation_id,
            "created_at": self.sim_time,
            "claimed_at": None,
            "dispatched_at": None,
            "guards": {
                "auth_rev": self.auth_revision,
                "evidence_rev": self.evidence_revision,
                "trust_epoch": self.trust_registry_epoch
            }
        }
        self.outbox[outbox_key] = row
        self.consumed_tokens[token_id] = {"t": self.sim_time, "occ": occurrence_id}
        self.log_event("GATE1", "OUTBOX_ROW_CREATED", {
            "occurrence_id": occurrence_id,
            "operation": op_name,
            "deadline": deadline,
            "guards": row["guards"]
        })
        return {"success": True, "outbox_record": row, "status": "NEW_CREATED"}

    # =========================================================================
    # GATE 2: GUARDED DISPATCH-CLAIM TRANSACTION (R3 [0108], Claim 1(g))
    # =========================================================================
    def gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Gate 2: Re-checks current authority, monotonic clock deadlines, revision guards,
        and continuing obligation permissions before claiming row for external dispatch.
        """
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)

        row = self.outbox.get(outbox_key)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}

        if row["dispatch_state"] != DispatchState.UNCLAIMED.value and row["dispatch_state"] != "UNCLAIMED":
            return {
                "success": False,
                "error": "ROW_NOT_UNCLAIMED",
                "current_state": row["dispatch_state"]
            }

        # Ablation bypass: if guards are disabled, claim blindly
        if self.disable_gate2_guards:
            row["dispatch_state"] = DispatchState.CLAIMED.value
            row["claimed_at"] = self.sim_time
            self.log_event("GATE2", "ROW_CLAIMED_UNGUARDED", {"occurrence_id": occurrence_id})
            return {"success": True, "outbox_record": row}

        # 1. Monotonic Clock Deadline Check
        if self.sim_time >= row["dispatch_deadline"]:
            row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
            self.log_event("GATE2", "DEADLINE_EXPIRED_BLOCKED", {
                "occurrence_id": occurrence_id,
                "current_time": self.sim_time,
                "deadline": row["dispatch_deadline"]
            })
            return {"success": False, "error": "DEADLINE_EXPIRED", "state": "STALE_BLOCKED"}

        # 2. Monotonic Revision Vector Guard Check
        guards = row["guards"]
        if (guards["auth_rev"] != self.auth_revision or
            guards["evidence_rev"] != self.evidence_revision or
            guards["trust_epoch"] != self.trust_registry_epoch):
            row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
            self.log_event("GATE2", "REVISION_GUARD_FAILED_BLOCKED", {
                "occurrence_id": occurrence_id,
                "stored_guards": guards,
                "current_guards": {
                    "auth_rev": self.auth_revision,
                    "evidence_rev": self.evidence_revision,
                    "trust_epoch": self.trust_registry_epoch
                }
            })
            return {"success": False, "error": "REVISION_GUARD_FAILED", "state": "STALE_BLOCKED"}

        # 3. Continuing Obligation Permission Check (R3 [0108], Claim 15, 19)
        # For pending messages, if the blocking recovery obligation has been RESOLVED,
        # the pending message is invalidated as STALE before dispatch!
        b_id = row.get("blocking_obligation_id")
        if b_id:
            ob = self.retained_obligations.get(b_id) or self.obligations.get(b_id)
            if ob and (ob.get("state") == ObligationState.RESOLVED.value or ob.get("state") == "RESOLVED"):
                row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
                self.log_event("GATE2", "OBLIGATION_STATE_CHANGED_STALE_BLOCKED", {
                    "occurrence_id": occurrence_id,
                    "obligation": b_id,
                    "obligation_state": ob.get("state")
                })
                return {
                    "success": False,
                    "error": "OBLIGATION_STATE_CHANGED_STALE_BLOCKED",
                    "state": "STALE_BLOCKED"
                }

        # Claim succeeded: mark row CLAIMED
        row["dispatch_state"] = DispatchState.CLAIMED.value
        row["claimed_at"] = self.sim_time
        self.log_event("GATE2", "ROW_CLAIMED", {"occurrence_id": occurrence_id, "t": self.sim_time})
        return {"success": True, "outbox_record": row}

    def mark_dispatched(self, tenant_id: str, exec_id: str, occurrence_id: str, token_id: Optional[str] = None):
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)
        row = self.outbox.get(outbox_key)
        if row:
            row["dispatch_state"] = DispatchState.DISPATCHED.value
            row["dispatched_at"] = self.sim_time
            self.log_event("DISPATCHER", "ROW_DISPATCHED", {"occurrence_id": occurrence_id, "t": self.sim_time})    # =========================================================================
    # GATE 1: ATOMIC AUTHORIZATION TRANSACTION (R3 [0107], Claim 1(f))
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
        validity_mode: str = "PARTICIPANT_GUARDED",
        deadline: int = 100,
        required_edge_id: Optional[str] = None,
        blocking_obligation_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Gate 1: Verifies token, trust epoch, predicates, template anti-smuggling,
        and atomically registers outbox record keyed by stable logical occurrence.
        Strict fail-closed on missing templates or missing obligation records.
        """
        token_id = token["token_id"]

        # 1. Single-use token consumption check (durable / memory)
        if self._is_token_consumed(token_id):
            self.log_event("GATE1", "TOKEN_ALREADY_CONSUMED_REJECTED", {"token_id": token_id})
            return {"success": False, "error": "TOKEN_ALREADY_CONSUMED"}

        # 2. Trust epoch check
        if token.get("trust_epoch", 1) != self.trust_registry_epoch:
            self.log_event("GATE1", "TRUST_EPOCH_MISMATCH_REJECTED", {
                "token_epoch": token.get("trust_epoch"),
                "current_epoch": self.trust_registry_epoch
            })
            return {"success": False, "error": "TRUST_REGISTRY_EPOCH_MISMATCH"}

        # 3. Predicate & Obligation Enforcement (R3 [0107], Claim 1(d)) - STRICT FAIL CLOSED
        if op_name in ("send_completion_notification", "completion_notice"):
            target_ob = blocking_obligation_id or "HOST_RECOVERY_OBLIGATION"
            ob_record = self._get_obligation(tenant_id, exec_id, target_ob)
            if not ob_record:
                self.log_event("GATE1", "COMPLETION_REJECTED_OBLIGATION_RECORD_NOT_FOUND", {
                    "occurrence_id": occurrence_id,
                    "blocking_obligation": target_ob
                })
                return {
                    "success": False,
                    "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED",
                    "blocking_obligation": target_ob,
                    "details": f"Blocking obligation '{target_ob}' record does not exist in ledger"
                }

            ob_state = ob_record.get("state")
            if ob_state != ObligationState.RESOLVED.value and ob_state != "RESOLVED":
                self.log_event("GATE1", "COMPLETION_BLOCKED_BY_OBLIGATION", {
                    "occurrence_id": occurrence_id,
                    "blocking_obligation": target_ob,
                    "current_state": ob_state
                })
                return {
                    "success": False,
                    "error": "BLOCKED_BY_ORIGINAL_OBLIGATION",
                    "blocking_obligation": target_ob,
                    "current_state": ob_state
                }

        # 4. Approved Template Schema Enforcement & Anti-Smuggling (R3 [0107], Claim 1(d)) - STRICT FAIL CLOSED
        if op_name in ("notify", "send_notification", "send_completion_notification", "completion_notice"):
            tpl_id = params.get("template_id")
            if not tpl_id:
                if "dispute_id" in params:
                    tpl_id = "TPL_REFUND_INVESTIGATION_PENDING_V1"
                elif "ticket_id" in params:
                    tpl_id = "TPL_HOST_ADJUSTMENT_PENDING_V1"
                elif op_name in ("send_completion_notification", "completion_notice"):
                    tpl_id = "TPL_COMPLETION_NOTICE_V1"

            # Strict fail-closed: template validation cannot be skipped when template_id is missing or unknown
            if not tpl_id or tpl_id not in APPROVED_TEMPLATES:
                self.log_event("GATE1", "MISSING_OR_UNKNOWN_TEMPLATE_REJECTED", {"template_id": tpl_id, "op_name": op_name})
                return {
                    "success": False,
                    "error": "MISSING_OR_UNKNOWN_TEMPLATE",
                    "details": f"Template '{tpl_id}' is missing or not registered in approved template whitelist"
                }

            is_valid, err_msg = validate_template_payload(tpl_id, params)
            if not is_valid:
                self.log_event("GATE1", "TEMPLATE_VALIDATION_REJECTED", {"template_id": tpl_id, "error": err_msg})
                if "UNAPPROVED_FIELD" in err_msg:
                    return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD", "details": err_msg}
                elif "UNAUTHORIZED_STATUS_CODE" in err_msg:
                    return {"success": False, "error": "UNAUTHORIZED_STATUS_CODE", "details": err_msg}
                elif "UNKNOWN_TEMPLATE" in err_msg:
                    return {"success": False, "error": "UNKNOWN_TEMPLATE", "details": err_msg}
                else:
                    return {"success": False, "error": "TEMPLATE_SCHEMA_VIOLATION", "details": err_msg}

        # 5. Canonical Request Digest Hashing (R3 [0106], Claim 1(f))
        canonical_payload = json.dumps({
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "operation": op_name,
            "parameters": params
        }, sort_keys=True)
        request_digest = hashlib.sha256(canonical_payload.encode()).hexdigest()

        # 6. Unique Logical Occurrence Constraint: (tenant_id, exec_id, occurrence_id)
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
            existing = self.outbox.get(outbox_key)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)
            existing = self.outbox.get(outbox_key)
            if not existing and self.storage_engine:
                existing = self.storage_engine.get_outbox_row(tenant_id, exec_id, occurrence_id)

        if existing:
            # Reused occurrence: verify request digest matches exactly
            if existing["request_digest"] == request_digest:
                self._record_token_consumption(token_id, occurrence_id)
                self.log_event("GATE1", "OCCURRENCE_REUSED_IDEMPOTENT", {
                    "occurrence_id": occurrence_id,
                    "token": token_id,
                    "dispatch_state": existing["dispatch_state"]
                })
                return {"success": True, "outbox_record": existing, "status": "EXISTING_REUSED"}
            else:
                self.log_event("GATE1", "BINDING_CONFLICT_REJECTED", {"occurrence_id": occurrence_id})
                return {"success": False, "error": "BINDING_CONFLICT"}

        # 7. Create Outbox Row Atomically
        row = {
            "tenant_id": tenant_id,
            "execution_id": exec_id,
            "occurrence_id": occurrence_id,
            "token_id": token_id,
            "operation": op_name,
            "request_digest": request_digest,
            "rendered_bytes": canonical_payload,
            "participant_id": participant_id,
            "action_key": f"act_{occurrence_id}",
            "validity_mode": validity_mode,
            "dispatch_deadline": deadline,
            "dispatch_state": DispatchState.UNCLAIMED.value,
            "required_edge_id": required_edge_id,
            "blocking_obligation_id": blocking_obligation_id,
            "created_at": self.sim_time,
            "claimed_at": None,
            "dispatched_at": None,
            "guards": {
                "auth_rev": self.auth_revision,
                "evidence_rev": self.evidence_revision,
                "trust_epoch": self.trust_registry_epoch
            }
        }
        self.outbox[outbox_key] = row
        if self.storage_engine and not self.key_by_token:
            self.storage_engine.persist_outbox_row(row)
        self._record_token_consumption(token_id, occurrence_id)
        self.log_event("GATE1", "OUTBOX_ROW_CREATED", {
            "occurrence_id": occurrence_id,
            "operation": op_name,
            "deadline": deadline,
            "guards": row["guards"]
        })
        return {"success": True, "outbox_record": row, "status": "NEW_CREATED"}

    # =========================================================================
    # GATE 2: GUARDED DISPATCH-CLAIM TRANSACTION (R3 [0108], Claim 1(g))
    # =========================================================================
    def gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Gate 2: Re-checks current authority, monotonic clock deadlines, revision guards,
        and continuing obligation permissions before claiming row for external dispatch.
        Supports both pending-status and completion message continuing checks.
        """
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
            row = self.outbox.get(outbox_key)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)
            row = self.outbox.get(outbox_key)
            if not row and self.storage_engine:
                row = self.storage_engine.get_outbox_row(tenant_id, exec_id, occurrence_id)

        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}

        if row["dispatch_state"] != DispatchState.UNCLAIMED.value and row["dispatch_state"] != "UNCLAIMED":
            return {
                "success": False,
                "error": "ROW_NOT_UNCLAIMED",
                "current_state": row["dispatch_state"]
            }

        # Ablation bypass: if guards are disabled, claim blindly
        if self.disable_gate2_guards:
            row["dispatch_state"] = DispatchState.CLAIMED.value
            row["claimed_at"] = self.sim_time
            if self.storage_engine and not self.key_by_token:
                self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.CLAIMED.value, self.sim_time)
            self.log_event("GATE2", "ROW_CLAIMED_UNGUARDED", {"occurrence_id": occurrence_id})
            return {"success": True, "outbox_record": row}

        # 1. Monotonic Clock Deadline Check
        if self.sim_time >= row["dispatch_deadline"]:
            row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
            if self.storage_engine and not self.key_by_token:
                self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.STALE_BLOCKED.value)
            self.log_event("GATE2", "DEADLINE_EXPIRED_BLOCKED", {
                "occurrence_id": occurrence_id,
                "current_time": self.sim_time,
                "deadline": row["dispatch_deadline"]
            })
            return {"success": False, "error": "DEADLINE_EXPIRED", "state": "STALE_BLOCKED"}

        # 2. Monotonic Revision Vector Guard Check
        guards = row["guards"]
        if (guards["auth_rev"] != self.auth_revision or
            guards["evidence_rev"] != self.evidence_revision or
            guards["trust_epoch"] != self.trust_registry_epoch):
            row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
            if self.storage_engine and not self.key_by_token:
                self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.STALE_BLOCKED.value)
            self.log_event("GATE2", "REVISION_GUARD_FAILED_BLOCKED", {
                "occurrence_id": occurrence_id,
                "stored_guards": guards,
                "current_guards": {
                    "auth_rev": self.auth_revision,
                    "evidence_rev": self.evidence_revision,
                    "trust_epoch": self.trust_registry_epoch
                }
            })
            return {"success": False, "error": "REVISION_GUARD_FAILED", "state": "STALE_BLOCKED"}

        # 3. Continuing Obligation Permission Check (R3 [0108], Claim 15, 19)
        # Check A: For pending messages, if the blocking recovery obligation has been RESOLVED,
        # the pending message is invalidated as STALE before dispatch!
        b_id = row.get("blocking_obligation_id")
        if b_id and (row.get("operation") == "notify" or "PENDING" in str(row.get("rendered_bytes", ""))):
            ob = self._get_obligation(tenant_id, exec_id, b_id)
            if ob and (ob.get("state") == ObligationState.RESOLVED.value or ob.get("state") == "RESOLVED"):
                row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
                if self.storage_engine and not self.key_by_token:
                    self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.STALE_BLOCKED.value)
                self.log_event("GATE2", "OBLIGATION_STATE_CHANGED_STALE_BLOCKED", {
                    "occurrence_id": occurrence_id,
                    "obligation": b_id,
                    "obligation_state": ob.get("state")
                })
                return {
                    "success": False,
                    "error": "OBLIGATION_STATE_CHANGED_STALE_BLOCKED",
                    "state": "STALE_BLOCKED"
                }

        # Check B: For completion messages, if obligation was un-resolved or is missing, suppress!
        if row.get("operation") in ("send_completion_notification", "completion_notice"):
            target_ob = b_id or "HOST_RECOVERY_OBLIGATION"
            ob = self._get_obligation(tenant_id, exec_id, target_ob)
            if not ob or (ob.get("state") != ObligationState.RESOLVED.value and ob.get("state") != "RESOLVED"):
                row["dispatch_state"] = DispatchState.STALE_BLOCKED.value
                if self.storage_engine and not self.key_by_token:
                    self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.STALE_BLOCKED.value)
                return {
                    "success": False,
                    "error": "COMPLETION_INVALIDATED_BEFORE_CLAIM",
                    "state": "STALE_BLOCKED"
                }

        # Claim succeeded: mark row CLAIMED
        row["dispatch_state"] = DispatchState.CLAIMED.value
        row["claimed_at"] = self.sim_time
        if self.storage_engine and not self.key_by_token:
            self.storage_engine.update_outbox_state(tenant_id, exec_id, occurrence_id, DispatchState.CLAIMED.value, self.sim_time)
        self.log_event("GATE2", "ROW_CLAIMED", {"occurrence_id": occurrence_id, "t": self.sim_time})
        return {"success": True, "outbox_record": row}

    def mark_dispatched(self, tenant_id: str, exec_id: str, occurrence_id: str, token_id: Optional[str] = None):
        if self.key_by_token:
            outbox_key = (tenant_id, exec_id, token_id)
        else:
            outbox_key = (tenant_id, exec_id, occurrence_id)
        row = self.outbox.get(outbox_key)
        if row:
            row["dispatch_state"] = DispatchState.DISPATCHED.value
            row["dispatched_at"] = self.sim_time
            self.log_event("DISPATCHER", "ROW_DISPATCHED", {"occurrence_id": occurrence_id, "t": self.sim_time})
