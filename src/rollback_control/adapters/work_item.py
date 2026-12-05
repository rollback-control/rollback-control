"""
Work Item (Jira-like) Service Adapter and Notification Gateway Adapter.
Satisfies Claims 1(g), 2, 3, 16:
- NotificationGatewayAdapter requires a gateway credential and a committed, CLAIMED
  outbox record (read authoritatively from the ledger's SQLite storage engine), never
  falling back to mutable caller-supplied params after restart or without authorization.
"""

import json
from typing import Any

from rollback_control.adapters.base import BaseAdapter, authorize_gateway_call
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth


class WorkItemAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth, ledger: Any | None = None):
        super().__init__("service_work_item_v1", API_MANIFESTS["jira_like_work_item_service"])
        self.simulator = simulator
        self.ledger = ledger

    def execute(
        self,
        operation: str,
        params: dict[str, Any],
        sim_time: int,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        gateway_credential: str | None = None,
        **kwargs: Any
    ) -> dict[str, Any]:
        if operation == "create_ticket":
            # Claim 16 (P9 fix): repair work-item creation requires gateway credential & committed CLAIMED outbox record.
            stored = authorize_gateway_call(self.ledger, self.participant_id, operation, tenant_id, exec_id, occurrence_id, gateway_credential)
            return self.simulator.create_work_item(
                issue_ref=stored["issue_ref"],
                assigned_owner=stored["assigned_owner"],
                subject_digest=stored["subject_digest"],
                sim_time=sim_time,
                gateway_credential=gateway_credential
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> dict[str, Any]:
        item = self.simulator.work_items.get(query_key)
        if item:
            return {"status_code": 200, "data": item}
        return {"status_code": 404, "error": "NOT_FOUND"}


class NotificationGatewayAdapter(BaseAdapter):
    """
    Deterministic Notification Adapter (Claims 1(g), 3, 16, [0044]).
    Reads committed immutable rendered_bytes strictly from the ledger's durable storage
    for a CLAIMED outbox record and verifies gateway credential possession before transmission.
    Never falls back to mutable caller-supplied params (Fixes Probe I-06).
    """
    def __init__(self, simulator: SimulatorGroundTruth, ledger: Any | None = None):
        super().__init__("service_notification_v1", API_MANIFESTS["notification_gateway"])
        self.simulator = simulator
        self.ledger = ledger

    def execute(
        self,
        operation: str,
        params: dict[str, Any],
        sim_time: int,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        gateway_credential: str | None = None,
        **kwargs: Any
    ) -> dict[str, Any]:
        if operation not in ("notify", "send_notification", "send_completion_notification", "completion_notice"):
            raise ValueError(f"Unsupported operation: {operation}")

        if self.ledger is None:
            raise PermissionError("GATEWAY_LEDGER_REQUIRED: Direct unmediated notification dispatch is forbidden (Claims 3, 16)")

        # Verify gateway credential possession (Claim 16)
        gw = getattr(self.ledger, "gateway", None)
        if gw is None or not gw.has_credential(self.participant_id):
            raise PermissionError("MISSING_GATEWAY_CREDENTIAL: Participant credentials are held exclusively by CredentialHoldingGateway")
        if not gw.verify_credential(self.participant_id, gateway_credential):
            raise PermissionError("INVALID_GATEWAY_CREDENTIAL")

        if not (tenant_id and exec_id and occurrence_id):
            raise PermissionError("OCCURRENCE_IDENTITY_REQUIRED: tenant, execution and occurrence ids must name the claimed record")

        # Always read committed CLAIMED outbox row authoritatively from SQLite storage (survives process restart!).
        # Probe 6 fix (Claims 16, 20): non-idempotent notification adapter strictly forbids UNKNOWN outcomes.
        stored_row = self.ledger.get_claimed_outbox_row_authoritative(
            participant_id=self.participant_id,
            operation=operation,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id=occurrence_id,
            allow_unknown_retry=False
        )
        if not stored_row or not stored_row.get("rendered_bytes"):
            raise PermissionError(
                "NO_COMMITTED_CLAIMED_OUTBOX_RECORD: Cannot transmit mutable caller params or an UNKNOWN occurrence"
            )

        envelope = json.loads(stored_row["rendered_bytes"])
        stored_params = dict(envelope.get("parameters", {}))
        if "rendered_message" in envelope:
            stored_params["rendered_message"] = envelope["rendered_message"]
        recipient = envelope.get("recipient")
        if not recipient:
            raise PermissionError("STORED_RECIPIENT_MISSING: recipient must be fixed in the committed outbox bytes")

        return self.simulator.deliver_notification(
            recipient=recipient,
            template=stored_params.get("template_id", "default_template"),
            params=stored_params,
            sim_time=sim_time,
            gateway_credential=gateway_credential
        )

    def query_status(self, query_key: str, sim_time: int) -> dict[str, Any]:
        # Non-idempotent gateway does not support authoritative outcome lookup (Claim 20)
        return {"status_code": 501, "error": "QUERY_NOT_SUPPORTED"}
