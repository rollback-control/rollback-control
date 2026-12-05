"""
Immutable Pre-Dispatch Inverse Plan & Conditional Compensation Controller (Claim 12, 16, 17).

Handles sealing immutable pre-dispatch inverse plans, recording append-only forward-effect
evidence, and executing conditional compensation (`If-Match`) through Gate 1 -> Gate 2 ->
CredentialHoldingGateway with conflict-obligation escalation and INVERSE_UNKNOWN preservation.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import TYPE_CHECKING, Any

from rollback_control.core.models import (
    ObligationState,
    PreDispatchInversePlan,
    RecoveryState,
)
from rollback_control.core.predicates import compute_subject_set_digest

if TYPE_CHECKING:
    from rollback_control.core.ledger import CoordinatorLedger


class CompensationController:
    """Cohesive collaborator owning Claim 12 inverse plans and conditional compensation."""

    def __init__(self, ledger: CoordinatorLedger) -> None:
        self.ledger = ledger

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
        inverse_template: dict[str, Any],
    ) -> PreDispatchInversePlan:
        """
        Creates and seals an immutable pre-dispatch inverse plan before forward execution,
        stored separately from subsequent forward-effect evidence (Claim 12, FIG. 5 ref 510, [0058]).
        """
        plan_id = f"plan_{stable_operation_id}"
        existing = self.ledger.storage_engine.get_inverse_plan(plan_id)
        if existing:
            return PreDispatchInversePlan(**existing)

        fwd_canonical = json.dumps(forward_params, sort_keys=True)
        fwd_digest = hashlib.sha256(fwd_canonical.encode("utf-8")).hexdigest()
        canonical_plan = json.dumps(
            {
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
                "inverse_template": inverse_template,
            },
            sort_keys=True,
        )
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
            created_at=self.ledger.sim_time,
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
            "created_at": plan.created_at,
        }
        self.ledger.inverse_plans[plan_id] = plan_dict
        self.ledger.storage_engine.persist_inverse_plan(plan_dict)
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
        outcome: str = "EFFECT_CONFIRMED",
    ) -> dict[str, Any]:
        """
        Records post-effect version evidence in append-only effect_evidence referencing
        the sealed pre-dispatch plan digest without mutating the sealed plan, and atomically
        advances evidence_revision (Claims 12, 18, [0058]; Fixes Probe I-11).
        """
        ev_id = f"ev_fwd_{stable_operation_id}_v{post_version}"
        _, _, subj_digest = compute_subject_set_digest([resource_id])
        manifest = self.ledger.participant_manifest_index.get(participant_id, {})
        key_id = (manifest.get("registered_keys") or ["key_host_ledger_v2"])[0]
        raw_payload = {
            "tenant_id": tenant_id,
            "resource_id": resource_id,
            "post_version": post_version,
            "resource_version": post_version,
            "subject_set_digest": subj_digest,
            "plan_digest_ref": plan_digest_ref,
            "observed_time": self.ledger.sim_time,
        }
        signed = (
            self.ledger.verifier_registry.sign_evidence(participant_id, key_id, raw_payload)
            if participant_id in self.ledger.participant_manifest_index
            else {"key_id": key_id, "signature": "sig_fwd"}
        )
        ev: dict[str, Any] = {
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
            "observation_sequence": self.ledger.storage_engine.next_observation_sequence(tenant_id, exec_id),
            "contract_revision": 1,
            "closure_data": {"if_match_version_verified": True},
            "key_id": signed["key_id"],
            "signature": signed["signature"],
            "admitted": True,
            "valid_until": self.ledger.sim_time + 120,
            "plan_digest_ref": plan_digest_ref,
            "payload": raw_payload,
            "observed_time": self.ledger.sim_time,
        }
        new_ev_rev = self.ledger.storage_engine.persist_effect_evidence(ev, advance_evidence_revision=True)
        self.ledger.effect_evidence[ev_id] = ev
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
        forward_occurrence_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Loads the immutable pre-dispatch inverse plan and forward-effect evidence authoritatively
        from SQLite (surviving restarts, Fixes Probe I-10), durably records INVERSE_PENDING when a
        forward outbox occurrence is linked (Claim 10, 17, FIG. 4 ref 450), executes conditional
        compensation (`If-Match: v1`) carrying the gateway credential (Claim 12, 16), produces a
        CONFLICT_BLOCKED obligation + advances auth_revision on 412, and records INVERSE_UNKNOWN
        without erasing EFFECT_CONFIRMED or resolving the obligation on timeout / 5xx (P9 fix, Claim 17).
        """
        self.ledger._last_execution_key = (tenant_id, exec_id)
        plan = self.ledger.storage_engine.get_inverse_plan(plan_id) or self.ledger.inverse_plans.get(plan_id)
        fwd_ev = (
            self.ledger.storage_engine.get_effect_evidence(forward_evidence_id)
            or self.ledger.effect_evidence.get(forward_evidence_id)
        )
        if not plan or not fwd_ev:
            return {"success": False, "error": "MISSING_INVERSE_PLAN_OR_FORWARD_EVIDENCE"}

        # Durably record INVERSE_PENDING before sending compensation (Claims 10, 17; FIG. 4 ref 450)
        if forward_occurrence_id:
            fwd_row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
            if fwd_row:
                self.ledger.storage_engine.update_outbox_state(
                    tenant_id,
                    exec_id,
                    forward_occurrence_id,
                    new_state=fwd_row["dispatch_state"],
                    recovery_state=RecoveryState.INVERSE_PENDING.value,
                )

        expected_post_version = fwd_ev["resource_version"]
        inv_tpl = plan["inverse_template"]

        # Route conditional inverse through Gate 1 -> Gate 2 -> CredentialHoldingGateway so every
        # coordinator-dispatched compensation has a committed outbox record and never reads
        # private gateway credentials directly (Claims 10, 12, 16; [0077]).
        inv_occ_id = f"occ_inv_{plan_id}_v{expected_post_version}"
        inv_params = {
            "host_id": plan["resource_id"],
            "if_match_version": expected_post_version,
            "delta": inv_tpl["delta"],
            "description": inv_tpl.get("description", "conditional_inverse"),
        }
        inv_deadline = self.ledger.sim_time + 100
        t_inv = self.ledger.issue_authorization_token(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=inv_occ_id,
            participant_id="service_host_ledger_v2",
            op_name="inverse_update",
            params=inv_params,
            expiry=inv_deadline,
        )
        g1_inv = self.ledger.gateway.authorize(
            tenant_id,
            exec_id,
            t_inv,
            inv_occ_id,
            "service_host_ledger_v2",
            "inverse_update",
            inv_params,
            "PARTICIPANT_GUARDED",
            deadline=inv_deadline,
        )
        if not g1_inv["success"]:
            return {"success": False, "error": f"INVERSE_AUTHORIZATION_FAILED: {g1_inv['error']}"}
        g2_inv = self.ledger.gate2_claim(tenant_id, exec_id, inv_occ_id)
        if not g2_inv["success"]:
            return {"success": False, "error": f"INVERSE_CLAIM_FAILED: {g2_inv['error']}"}

        submit_res = self.ledger.gateway.submit_claimed_outbox_record(tenant_id, exec_id, inv_occ_id, simulator)
        res = submit_res.get("delivery_result") if isinstance(submit_res, dict) else None
        if not isinstance(res, dict):
            res = {"status_code": 504, "error": submit_res.get("error", "COMPENSATION_TRANSPORT_ERROR")}

        status_code = res.get("status_code") if isinstance(res, dict) else None
        if status_code == 412:
            if forward_occurrence_id:
                fwd_row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
                if fwd_row:
                    self.ledger.storage_engine.update_outbox_state(
                        tenant_id,
                        exec_id,
                        forward_occurrence_id,
                        new_state=fwd_row["dispatch_state"],
                        recovery_state=RecoveryState.CONFLICT.value,
                    )
            new_rev = self.ledger.storage_engine.persist_obligation(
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
                sim_time=self.ledger.sim_time,
                bump_auth_on_change=True,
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
                "plan_digest_ref": plan["plan_digest"],
            }
            self.ledger.retained_obligations[obligation_id] = conflict_record
            self.ledger.obligations[obligation_id] = conflict_record
            self.ledger.get_or_create_execution(tenant_id, exec_id)
            self.ledger.log_event("RECOVERY", "INVERSE_CONFLICT_RECORDED", conflict_record)
            return {
                "success": False,
                "status_code": 412,
                "obligation_state": ObligationState.CONFLICT_BLOCKED.value,
                "conflict_record": copy.deepcopy(conflict_record),
                "auth_revision": new_rev,
            }
        if status_code in (408, 500, 502, 503, 504) or status_code is None:
            # P9 fix (Claims 10, 17): lost/ambiguous compensation response records INVERSE_UNKNOWN
            # without erasing EFFECT_CONFIRMED or marking the original-effect obligation RESOLVED!
            if forward_occurrence_id:
                self.ledger.record_operation_timeout_unknown(
                    tenant_id, exec_id, forward_occurrence_id, is_compensation=True
                )
            self.ledger.log_event(
                "RECOVERY",
                "COMPENSATION_OUTCOME_UNKNOWN",
                {
                    "obligation_id": obligation_id,
                    "plan_id": plan_id,
                    "status_code": status_code,
                    "recovery_state": RecoveryState.INVERSE_UNKNOWN.value,
                },
            )
            return {
                "success": False,
                "status_code": status_code or 504,
                "error": "COMPENSATION_OUTCOME_UNKNOWN",
                "recovery_state": RecoveryState.INVERSE_UNKNOWN.value,
                "result": res,
            }
        if status_code != 200:
            return {
                "success": False,
                "status_code": status_code,
                "error": res.get("error", "COMPENSATION_FAILED"),
                "result": res,
            }
        if forward_occurrence_id:
            fwd_row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, forward_occurrence_id)
            if fwd_row:
                self.ledger.storage_engine.update_outbox_state(
                    tenant_id,
                    exec_id,
                    forward_occurrence_id,
                    new_state=fwd_row["dispatch_state"],
                    recovery_state=RecoveryState.VERIFIED_TERMINAL.value,
                )
        return {"success": True, "status_code": 200, "result": res}
