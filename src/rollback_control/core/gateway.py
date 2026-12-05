"""
Credential-Holding Gateway (Claims 1(f)–(g), 3, 15, 16, 19; FIG. 1 ref 140).

Holds participant credentials outside the proposing agent's boundary and serves
as the sole authenticated call path that validates authorizations and transmits
only committed, claimed immutable request bytes from the durable outbox.
"""

from __future__ import annotations

import copy
import hmac
import json
import logging
import secrets
from typing import TYPE_CHECKING, Any

from rollback_control.adapters.registry import AdapterRegistry, TransportPolicy
from rollback_control.core.models import DispatchState, RemoteEffectState
from rollback_control.core.observability import (
    METRIC_DISPATCH_OUTCOMES,
    emit_structured_log,
    normalize_reason_code,
)

if TYPE_CHECKING:
    from rollback_control.core.ledger import CoordinatorLedger

_GATEWAY_LOGGER = logging.getLogger("rollback_control.gateway")

# Recipient bound into the immutable outbox bytes when a notification caller supplies none at Gate 1.
DEFAULT_NOTIFICATION_RECIPIENT = "customer@example.com"


class CredentialHoldingGateway:
    """
    Credential-Holding Gateway (Claims 1(f)–(g), 3, 15, 16, 19; FIG. 1 ref 140).
    Holds participant credentials outside the proposing agent's boundary and serves
    as the sole authenticated call path that validates authorizations and transmits
    only committed, claimed immutable request bytes from the durable outbox.
    """

    def __init__(
        self,
        ledger: CoordinatorLedger,
        credentials: dict[str, str] | None = None,
        adapter_registry: AdapterRegistry | None = None,
    ) -> None:
        self.ledger = ledger
        self.adapter_registry: AdapterRegistry = adapter_registry or AdapterRegistry()
        # M7 fix: unpredictable per-process secrets (previously SHA-256 of a fixed string).
        # Deployments pass credentials explicitly so a replacement coordinator keeps the same secrets.
        self._participant_credentials: dict[str, str] = {
            pid: (credentials or {}).get(pid) or secrets.token_hex(32)
            for pid in ledger.participant_manifest_index
        }

    def register_adapter(self, adapter: Any, transport_policy: TransportPolicy | None = None) -> None:
        """Registers a manifest-validated BaseAdapter on the gateway's unified AdapterRegistry."""
        self.adapter_registry.register(adapter, transport_policy=transport_policy)

    def has_credential(self, participant_id: str) -> bool:
        return participant_id in self._participant_credentials

    def verify_credential(self, participant_id: str, credential: str) -> bool:
        expected = self._participant_credentials.get(participant_id)
        if not expected or not isinstance(credential, str):
            return False
        return hmac.compare_digest(expected, credential)

    def authorize(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Gateway entry point for Gate 1 atomic authorization (Claim 1(f), 15, 19)."""
        return self.ledger.gate1_authorize(*args, **kwargs)

    _UNCERTAIN_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})

    def _finalize_dispatch_response(
        self,
        *,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        submitted_bytes: str,
        res: Any,
        default_status: int | None = None,
        is_compensation: bool = False,
        confirmed_remote_effect_state: str | None = None,
    ) -> dict[str, Any]:
        """
        Normalizes participant delivery outcomes across gateway dispatch targets:
        - Uncertain/timeout/5xx or missing status_code -> record_operation_timeout_unknown(),
          leaving remote_effect_state=UNKNOWN and outcome_state=UNKNOWN for reconciliation.
        - Definitive rejection (non-2xx, e.g. 404 PAYMENT_NOT_FOUND, 412 PRECONDITION_FAILED) ->
          marks request sent (dispatch_state=DISPATCHED, remote_effect_state=VERIFIED_NO_EFFECT,
          outcome_state=REJECTED) while atomically releasing reserved evidence-lot and
          credit-exposure reservations (when not compensation) and returns success=False with
          the participant's error and delivery_result.
        - Accepted (2xx) -> mark_dispatched() and returns success=True with delivery_result.
        """
        raw_status = res.get("status_code") if isinstance(res, dict) else None
        status = default_status if raw_status is None else raw_status

        if not isinstance(status, int) or isinstance(status, bool) or status in self._UNCERTAIN_STATUS_CODES or status >= 500:
            self.ledger.record_operation_timeout_unknown(
                tenant_id,
                exec_id,
                occurrence_id,
                is_compensation=is_compensation,
            )
            err = (res.get("error") if isinstance(res, dict) else None) or "PARTICIPANT_TIMEOUT_OR_ERROR"
            return {
                "success": False,
                "error": err,
                "delivery_result": res,
            }

        if 200 <= status < 300:
            self.ledger.mark_dispatched(
                tenant_id,
                exec_id,
                occurrence_id,
                remote_effect_state=confirmed_remote_effect_state,
                outcome_state="ACCEPTED",
            )
            return {
                "success": True,
                "status_code": status,
                "delivery_result": res,
                "submitted_bytes": submitted_bytes,
            }

        self.ledger.mark_dispatched(
            tenant_id,
            exec_id,
            occurrence_id,
            remote_effect_state=None if is_compensation else RemoteEffectState.VERIFIED_NO_EFFECT.value,
            outcome_state="REJECTED",
            consume_lot=False,
            release_reservations=(not is_compensation),
        )
        err = (res.get("error") if isinstance(res, dict) else None) or f"PARTICIPANT_REJECTED_{status}"
        return {
            "success": False,
            "error": err,
            "status_code": status,
            "delivery_result": res,
            "submitted_bytes": submitted_bytes,
        }

    def submit_claimed_outbox_record(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None,
        recipient: str | None = None,
    ) -> dict[str, Any]:
        """
        Submits stored immutable request bytes ONLY from a committed durable outbox record
        that has transitioned to CLAIMED via Gate 2 (Claims 1(g), 3, 10, 16).
        """
        res = self._submit_claimed_outbox_record_impl(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            adapter_or_simulator=adapter_or_simulator,
            recipient=recipient,
        )
        ok = bool(res.get("success"))
        err_code = normalize_reason_code(res.get("error"), default="DISPATCHED" if ok else "REJECTED")
        delivery_status = res["delivery_result"].get("status_code") if isinstance(res.get("delivery_result"), dict) else None
        is_timeout_path = err_code in ("PARTICIPANT_TRANSPORT_ERROR", "PARTICIPANT_TIMEOUT_OR_ERROR") or (
            isinstance(delivery_status, int)
            and not isinstance(delivery_status, bool)
            and (delivery_status in self._UNCERTAIN_STATUS_CODES or delivery_status >= 500)
        )
        if not is_timeout_path:
            self.ledger.telemetry.increment(
                METRIC_DISPATCH_OUTCOMES,
                tags={"outcome": "dispatched" if ok else "rejected", "reason": err_code},
            )
        emit_structured_log(
            _GATEWAY_LOGGER,
            logging.INFO if ok else logging.WARNING,
            "GATEWAY_SUBMIT_SUCCEEDED" if ok else "GATEWAY_SUBMIT_FAILED",
            tenant_id=tenant_id,
            execution_id=exec_id,
            occurrence_id=occurrence_id,
            reason=err_code,
        )
        return res

    def _submit_claimed_outbox_record_impl(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        adapter_or_simulator: Any = None,
        recipient: str | None = None,
    ) -> dict[str, Any]:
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
                "remote_effect_state": row.get("remote_effect_state"),
            }
        participant_id = row["participant_id"]
        if adapter_or_simulator is None:
            adapter_or_simulator = self.adapter_registry.get(participant_id)
            if adapter_or_simulator is None:
                return {"success": False, "error": f"NO_REGISTERED_ADAPTER_FOR_PARTICIPANT: {participant_id}"}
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
                self.ledger.log_event(
                    "GATEWAY",
                    "POST_CLAIM_RECIPIENT_OVERRIDE_REJECTED",
                    {"occurrence_id": occurrence_id},
                )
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
            try:
                res = adapter_or_simulator.deliver_notification(
                    recipient=effective_recipient,
                    template=tpl_id,
                    params=immutable_params,
                    sim_time=self.ledger.sim_time,
                    gateway_credential=cred,
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": f"PARTICIPANT_TRANSPORT_ERROR: {exc}"}
            return self._finalize_dispatch_response(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                submitted_bytes=row["rendered_bytes"],
                res=res,
                default_status=200 if (not isinstance(res, dict) or "delivery_id" in res) else None,
            )

        if (
            hasattr(adapter_or_simulator, "processor_execute_refund")
            and participant_id == "processor_pay_v1"
            and op_name == "refund"
        ):
            try:
                res = adapter_or_simulator.processor_execute_refund(
                    pay_id=immutable_params["payment_id"],
                    idemp_key=immutable_params["idempotency_key"],
                    amount=immutable_params["amount"],
                    sim_time=self.ledger.sim_time,
                    acceptance_deadline=immutable_params.get("acceptance_deadline"),
                    gateway_credential=cred,
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": f"PARTICIPANT_TRANSPORT_ERROR: {exc}"}
            return self._finalize_dispatch_response(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                submitted_bytes=row["rendered_bytes"],
                res=res,
                default_status=None,
            )

        if (
            hasattr(adapter_or_simulator, "host_ledger_update")
            and participant_id == "service_host_ledger_v2"
            and op_name in ("conditional_update", "inverse_update")
        ):
            try:
                res = adapter_or_simulator.host_ledger_update(
                    host_id=immutable_params["host_id"],
                    if_match_version=immutable_params["if_match_version"],
                    delta=immutable_params["delta"],
                    desc=immutable_params.get("description", "adjustment"),
                    sim_time=self.ledger.sim_time,
                    gateway_credential=cred,
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(
                    tenant_id, exec_id, occurrence_id, is_compensation=(op_name == "inverse_update")
                )
                return {
                    "success": False,
                    "error": f"PARTICIPANT_TRANSPORT_ERROR: {exc}",
                    "delivery_result": {"status_code": 504, "error": str(exc)},
                }
            return self._finalize_dispatch_response(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                submitted_bytes=row["rendered_bytes"],
                res=res,
                default_status=None,
                is_compensation=(op_name == "inverse_update"),
                confirmed_remote_effect_state=(
                    RemoteEffectState.EFFECT_CONFIRMED.value if op_name == "conditional_update" else None
                ),
            )

        if (
            hasattr(adapter_or_simulator, "create_work_item")
            and participant_id == "service_work_item_v1"
            and op_name == "create_ticket"
        ):
            try:
                res = adapter_or_simulator.create_work_item(
                    issue_ref=immutable_params["issue_ref"],
                    assigned_owner=immutable_params["assigned_owner"],
                    subject_digest=immutable_params["subject_digest"],
                    sim_time=self.ledger.sim_time,
                    gateway_credential=cred,
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(tenant_id, exec_id, occurrence_id, is_compensation=False)
                return {"success": False, "error": f"PARTICIPANT_TRANSPORT_ERROR: {exc}"}
            return self._finalize_dispatch_response(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                submitted_bytes=row["rendered_bytes"],
                res=res,
                default_status=200 if (not isinstance(res, dict) or "ticket_id" in res) else None,
                confirmed_remote_effect_state=RemoteEffectState.EFFECT_CONFIRMED.value,
            )

        if hasattr(adapter_or_simulator, "execute"):
            try:
                res = adapter_or_simulator.execute(
                    op_name,
                    immutable_params,
                    self.ledger.sim_time,
                    tenant_id=tenant_id,
                    exec_id=exec_id,
                    occurrence_id=occurrence_id,
                    gateway_credential=cred,
                )
            except (TimeoutError, ConnectionError) as exc:
                self.ledger.record_operation_timeout_unknown(
                    tenant_id, exec_id, occurrence_id, is_compensation=(op_name == "inverse_update")
                )
                return {
                    "success": False,
                    "error": f"PARTICIPANT_TRANSPORT_ERROR: {exc}",
                    "delivery_result": {"status_code": 504, "error": str(exc)},
                }
            eff_state = (
                RemoteEffectState.EFFECT_CONFIRMED.value
                if (
                    participant_id in ("service_host_ledger_v2", "service_work_item_v1")
                    and op_name != "inverse_update"
                )
                else None
            )
            default_exec_status = (
                200
                if (not isinstance(res, dict) or ("status_code" not in res and ("ticket_id" in res or "delivery_id" in res)))
                else None
            )
            return self._finalize_dispatch_response(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occurrence_id,
                submitted_bytes=row["rendered_bytes"],
                res=res,
                default_status=default_exec_status,
                is_compensation=(op_name == "inverse_update"),
                confirmed_remote_effect_state=eff_state,
            )

        return {"success": False, "error": "UNSUPPORTED_DISPATCH_TARGET"}
