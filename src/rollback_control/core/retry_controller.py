"""
Retry Acceptance Interval Evaluator, Automatic Retry Controller & Uncertain Occurrence Reconciler
(Claims 11, 20; [0075], [0110]–[0112]).
"""

from __future__ import annotations

import copy
import json
import logging
from typing import TYPE_CHECKING, Any

from rollback_control.core.models import DispatchState, RemoteEffectState
from rollback_control.core.observability import (
    METRIC_RETRY_DECISIONS,
    emit_structured_log,
    normalize_reason_code,
)

if TYPE_CHECKING:
    from rollback_control.core.ledger import CoordinatorLedger

_RETRY_LOGGER = logging.getLogger("rollback_control.retry")


class RetryController:
    """Cohesive collaborator owning Claim 11 retry eligibility/dispatch and Claim 20 reconciliation."""

    def __init__(self, ledger: CoordinatorLedger) -> None:
        self.ledger = ledger

    def evaluate_retry_acceptance_interval(
        self,
        participant_id: str,
        initial_dispatch_time: int,
        check_instant: int,
        remaining_delay_bound_sec: float | None = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        has_dispute_block: bool = False,
        allow_participant_deadline: bool = False,
    ) -> dict[str, Any]:
        """
        Evaluates automatic retry eligibility under a participant deduplication contract
        (Claim 11, [0075], [0110]–[0112]; Fixes Probe I-13).
        """
        manifest = self.ledger.participant_manifest_index.get(participant_id)
        if not manifest or not manifest.get("capabilities", {}).get("supports_idempotency_keys", False):
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["NO_DEDUPLICATION_CONTRACT"],
                "outcome_if_withheld": "UNKNOWN",
            }

        if safety_margin_sec < 0 or clock_drift_rho < 0 or clock_drift_rho >= 1.0:
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["INVALID_TIMING_PARAMETERS"],
                "outcome_if_withheld": "UNKNOWN",
            }
        if remaining_delay_bound_sec is not None and remaining_delay_bound_sec < 0:
            return {
                "retry_permitted": False,
                "mode": "WITHHELD",
                "participant_enforced_deadline": None,
                "reasons": ["INVALID_NEGATIVE_DELAY_BOUND"],
                "outcome_if_withheld": "UNKNOWN",
            }

        caps = manifest["capabilities"]
        retention_sec = float(caps.get("idempotency_retention_sec", 0))
        includes_endpoint = bool(caps.get("includes_retention_endpoint", False))
        enforces_deadline = bool(caps.get("enforces_acceptance_deadline", False))
        e_min = initial_dispatch_time + (retention_sec / (1.0 + clock_drift_rho))

        reasons: list[str] = []
        mode = "WITHHELD"
        participant_deadline: int | None = None
        latest_arrival: float | None = None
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

        self.ledger.log_event(
            "RETRY_EVALUATOR",
            "RETRY_ELIGIBILITY_EVALUATED",
            {
                "participant_id": participant_id,
                "check_instant": check_instant,
                "latest_arrival": latest_arrival,
                "e_min": e_min,
                "mode": mode,
                "participant_enforced_deadline": participant_deadline,
                "retry_permitted": permitted,
                "reasons": reasons,
            },
        )
        return {
            "retry_permitted": permitted,
            "mode": mode,
            "latest_arrival": latest_arrival,
            "conservative_expiry_e_min": e_min,
            "participant_enforced_deadline": participant_deadline,
            "reasons": reasons,
            "outcome_if_withheld": "UNKNOWN",
        }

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
        allow_participant_deadline: bool = False,
    ) -> dict[str, Any]:
        """
        Executes an automatic retry for an uncertain operation reusing the EXACT stored action,
        immutable payload, and action-specific deduplication key without resetting the occurrence
        or creating a second outbox record (Claim 11, [0075], [0110]–[0112]).
        """
        res = self._dispatch_automatic_retry_impl(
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
        ok = bool(res.get("success"))
        err_code = normalize_reason_code(
            res.get("error"), default=str(res.get("mode") or ("DISPATCHED" if ok else "REJECTED"))
        )
        if ok:
            outcome = "dispatched"
        elif err_code == "RETRY_WITHHELD":
            outcome = "withheld"
        elif err_code == "RETRY_TRANSPORT_ERROR":
            outcome = "transport_error"
        else:
            outcome = "rejected"
        self.ledger.telemetry.increment(
            METRIC_RETRY_DECISIONS,
            tags={"outcome": outcome, "reason": err_code},
        )
        emit_structured_log(
            _RETRY_LOGGER,
            logging.INFO if ok else logging.WARNING,
            "RETRY_DISPATCHED" if ok else f"RETRY_{outcome.upper()}",
            tenant_id=tenant_id,
            execution_id=exec_id,
            occurrence_id=occurrence_id,
            outcome=outcome,
            reason=err_code,
            reasons=res.get("reasons"),
        )
        return res

    def _payment_has_open_dispute(self, tenant_id: str, row: dict[str, Any]) -> bool:
        """A dispute blocks its payment even when another execution recorded it, as in Gate 1 and Gate 2."""
        if row["participant_id"] != "processor_pay_v1" or row["operation"] != "refund":
            return False
        params = json.loads(row["rendered_bytes"]).get("parameters", {})
        exposure = self.ledger.storage_engine.get_credit_exposure(
            params.get("payment_id", ""),
            tenant_id=tenant_id,
            currency=params.get("currency"),
            destination_scope=params.get("destination_scope"),
        )
        return bool(exposure and exposure["dispute_reconciliation_open"])

    def _dispatch_automatic_retry_impl(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None,
        initial_dispatch_time: int = 0,
        remaining_delay_bound_sec: float | None = None,
        safety_margin_sec: float = 0.0,
        clock_drift_rho: float = 0.0,
        allow_participant_deadline: bool = False,
    ) -> dict[str, Any]:
        check_now, clock_ok, clock_reason = self.ledger.clock.check_instant()
        if not clock_ok:
            return {
                "success": False,
                "error": "CLOCK_AUTHORITY_UNTRUSTWORTHY",
                "details": clock_reason,
                "clock_authority": self.ledger.clock.authority_id,
            }

        row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
        if row["remote_effect_state"] != RemoteEffectState.UNKNOWN.value:
            return {"success": False, "error": "OPERATION_NOT_IN_UNKNOWN_STATE", "state": row["remote_effect_state"]}
        if adapter_or_simulator is None:
            adapter_or_simulator = self.ledger.gateway.adapter_registry.get(row["participant_id"])
            if adapter_or_simulator is None:
                return {"success": False, "error": f"NO_REGISTERED_ADAPTER_FOR_PARTICIPANT: {row['participant_id']}"}

        # Recheck current per-execution & shared registry revisions, dispatch deadline, and dispute blocks ([0075], P6 fix)
        revs = self.ledger.storage_engine.get_execution_revisions(tenant_id, exec_id)
        guards = row["guards"]
        extra_block_reasons: list[str] = []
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
        if check_now >= int(row["dispatch_deadline"]):
            extra_block_reasons.append("DISPATCH_DEADLINE_EXPIRED")

        all_obs = self.ledger._get_all_obligations(tenant_id, exec_id)
        has_dispute_block = any(
            (
                ob.get("obligation_type") == "DISPUTE_RECONCILIATION"
                or oid in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
            )
            and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED")
            for oid, ob in all_obs.items()
        ) or self._payment_has_open_dispute(tenant_id, row)

        eval_res = self.evaluate_retry_acceptance_interval(
            participant_id=row["participant_id"],
            initial_dispatch_time=initial_dispatch_time,
            check_instant=check_now,
            remaining_delay_bound_sec=remaining_delay_bound_sec,
            safety_margin_sec=safety_margin_sec,
            clock_drift_rho=clock_drift_rho,
            has_dispute_block=has_dispute_block,
            allow_participant_deadline=allow_participant_deadline,
        )
        all_reasons = list(eval_res["reasons"]) + [r for r in extra_block_reasons if r not in eval_res["reasons"]]
        if not eval_res["retry_permitted"] or extra_block_reasons:
            return {
                "success": False,
                "error": "RETRY_WITHHELD",
                "reasons": all_reasons,
                "remote_effect_state": row["remote_effect_state"],
                "retry_evaluation": eval_res,
            }

        envelope = json.loads(row["rendered_bytes"])
        immutable_params = copy.deepcopy(envelope.get("parameters", {}))
        op_name = envelope.get("operation", row["operation"])
        acceptance_deadline = eval_res.get("participant_enforced_deadline")

        # Durably record the retry as DISPATCHED_PENDING BEFORE transmitting (Claim 10) and count it; the occurrence
        # is never reset to UNCLAIMED and the remote-effect state stays UNKNOWN until supported evidence arrives.
        self.ledger.storage_engine.update_outbox_state(
            tenant_id,
            exec_id,
            occurrence_id,
            new_state=DispatchState.DISPATCHED_PENDING.value,
            increment_retry=True,
        )

        if (
            hasattr(adapter_or_simulator, "processor_execute_refund")
            and row["participant_id"] == "processor_pay_v1"
            and op_name == "refund"
        ):
            try:
                res = adapter_or_simulator.processor_execute_refund(
                    pay_id=immutable_params["payment_id"],
                    idemp_key=immutable_params["idempotency_key"],
                    amount=immutable_params["amount"],
                    sim_time=self.ledger.sim_time,
                    acceptance_deadline=acceptance_deadline,
                    gateway_credential=self.ledger.gateway._participant_credentials.get("processor_pay_v1"),
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": f"RETRY_TRANSPORT_ERROR: {exc}"}
            status = res.get("status_code") if isinstance(res, dict) else None
            if isinstance(status, int) and not isinstance(status, bool) and 200 <= status < 300:
                # Probe 8 fix: transition dispatch_state out of DISPATCHED_PENDING while preserving remote_effect_state=UNKNOWN ([0075])
                self.ledger.mark_dispatched(tenant_id, exec_id, occurrence_id)
                return {
                    "success": True,
                    "status_code": status,
                    "mode": eval_res["mode"],
                    "reused_action_key": row["action_key"],
                    "reused_idempotency_key": immutable_params["idempotency_key"],
                    "participant_enforced_deadline": acceptance_deadline,
                    "delivery_result": res,
                }
            if not isinstance(status, int) or isinstance(status, bool) or status in (408, 429, 500, 502, 503, 504) or status >= 500:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                err = (res.get("error") if isinstance(res, dict) else None) or "PARTICIPANT_TIMEOUT_OR_ERROR"
                return {
                    "success": False,
                    "error": err,
                    "mode": eval_res["mode"],
                    "reused_action_key": row["action_key"],
                    "reused_idempotency_key": immutable_params["idempotency_key"],
                    "participant_enforced_deadline": acceptance_deadline,
                    "delivery_result": res,
                }
            self.ledger.mark_dispatched(
                tenant_id,
                exec_id,
                occurrence_id,
                remote_effect_state=RemoteEffectState.VERIFIED_NO_EFFECT.value,
                outcome_state="REJECTED",
                consume_lot=False,
                release_reservations=True,
            )
            err = (res.get("error") if isinstance(res, dict) else None) or f"PARTICIPANT_REJECTED_{status}"
            return {
                "success": False,
                "error": err,
                "status_code": status,
                "mode": eval_res["mode"],
                "reused_action_key": row["action_key"],
                "reused_idempotency_key": immutable_params["idempotency_key"],
                "participant_enforced_deadline": acceptance_deadline,
                "delivery_result": res,
            }

        if hasattr(adapter_or_simulator, "execute"):
            # Adapter path (P6 & Probe 6/8 fix): pass acceptance_deadline_override and allow_unknown_retry=True
            # exclusively for this idempotency-verified retry, then transition dispatch_state cleanly on 200.
            exec_kwargs: dict[str, Any] = {
                "tenant_id": tenant_id,
                "exec_id": exec_id,
                "occurrence_id": occurrence_id,
                "gateway_credential": self.ledger.gateway._participant_credentials.get(row["participant_id"]),
                "allow_unknown_retry": True,
            }
            if acceptance_deadline is not None and row["participant_id"] == "processor_pay_v1":
                exec_kwargs["acceptance_deadline_override"] = acceptance_deadline
            try:
                res = adapter_or_simulator.execute(op_name, immutable_params, self.ledger.sim_time, **exec_kwargs)
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": f"RETRY_TRANSPORT_ERROR: {exc}"}
            status = res.get("status_code") if isinstance(res, dict) else None
            if isinstance(status, int) and not isinstance(status, bool) and 200 <= status < 300:
                self.ledger.mark_dispatched(tenant_id, exec_id, occurrence_id)
                return {
                    "success": True,
                    "status_code": status,
                    "mode": eval_res["mode"],
                    "reused_action_key": row["action_key"],
                    "reused_idempotency_key": immutable_params.get("idempotency_key"),
                    "participant_enforced_deadline": acceptance_deadline,
                    "delivery_result": res,
                }
            if not isinstance(status, int) or isinstance(status, bool) or status in (408, 429, 500, 502, 503, 504) or status >= 500:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                err = (res.get("error") if isinstance(res, dict) else None) or "PARTICIPANT_TIMEOUT_OR_ERROR"
                return {
                    "success": False,
                    "error": err,
                    "mode": eval_res["mode"],
                    "reused_action_key": row["action_key"],
                    "reused_idempotency_key": immutable_params.get("idempotency_key"),
                    "participant_enforced_deadline": acceptance_deadline,
                    "delivery_result": res,
                }
            self.ledger.mark_dispatched(
                tenant_id,
                exec_id,
                occurrence_id,
                remote_effect_state=RemoteEffectState.VERIFIED_NO_EFFECT.value,
                outcome_state="REJECTED",
                consume_lot=False,
                release_reservations=True,
            )
            err = (res.get("error") if isinstance(res, dict) else None) or f"PARTICIPANT_REJECTED_{status}"
            return {
                "success": False,
                "error": err,
                "status_code": status,
                "mode": eval_res["mode"],
                "reused_action_key": row["action_key"],
                "reused_idempotency_key": immutable_params.get("idempotency_key"),
                "participant_enforced_deadline": acceptance_deadline,
                "delivery_result": res,
            }

        return {"success": False, "error": "UNSUPPORTED_RETRY_TARGET"}

    def reconcile_uncertain_occurrence(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None,
    ) -> dict[str, Any]:
        """
        Reconciliation operation distinct from a replacement substantive effect (Claim 20).
        Queries authoritative outcome if supported by manifest; otherwise retains UNKNOWN.
        """
        row = self.ledger._get_outbox_row_authoritative(tenant_id, exec_id, occurrence_id)
        if not row:
            return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
        manifest = self.ledger.participant_manifest_index.get(row["participant_id"], {})
        if not manifest.get("capabilities", {}).get("supports_authoritative_query", False):
            return {
                "success": False,
                "reconciliation_type": "AUTHORITATIVE_QUERY_UNSUPPORTED",
                "occurrence_id": occurrence_id,
                "remote_effect_state": row["remote_effect_state"],
                "replacement_effect_created": False,
            }
        if adapter_or_simulator is None:
            adapter_or_simulator = self.ledger.gateway.adapter_registry.get(row["participant_id"])
        envelope = json.loads(row["rendered_bytes"])
        params = envelope.get("parameters", {})
        if hasattr(adapter_or_simulator, "processor_query_refund") and "idempotency_key" in params:
            qres = adapter_or_simulator.processor_query_refund(params["idempotency_key"], self.ledger.sim_time)
            return {
                "success": qres.get("status_code") == 200,
                "reconciliation_type": "AUTHORITATIVE_QUERY",
                "occurrence_id": occurrence_id,
                "query_result": qres,
                "replacement_effect_created": False,
            }
        if hasattr(adapter_or_simulator, "query_status"):
            query_key = str(params.get("idempotency_key") or params.get("host_id") or params.get("ticket_id") or "")
            if query_key:
                qres = adapter_or_simulator.query_status(query_key, self.ledger.sim_time)
                return {
                    "success": qres.get("status_code") == 200,
                    "reconciliation_type": "AUTHORITATIVE_QUERY",
                    "occurrence_id": occurrence_id,
                    "query_result": qres,
                    "replacement_effect_created": False,
                }
        return {"success": False, "reconciliation_type": "NO_QUERY_HANDLER", "replacement_effect_created": False}
