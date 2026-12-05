"""
Base adapter interface and capability manifest contract.
"""

import json
from abc import ABC, abstractmethod
from typing import Any


class BaseAdapter(ABC):
    def __init__(self, participant_id: str, manifest: dict[str, Any]):
        self.participant_id = participant_id
        self.manifest = manifest

    @property
    def capabilities(self) -> dict[str, Any]:
        return self.manifest.get("capabilities", {})

    @abstractmethod
    def execute(self, operation: str, params: dict[str, Any], sim_time: int, **kwargs: Any) -> dict[str, Any]:
        pass

    @abstractmethod
    def query_status(self, query_key: str, sim_time: int) -> dict[str, Any]:
        pass


def authorize_gateway_call(
    ledger: Any,
    participant_id: str,
    operation: str,
    tenant_id: str | None,
    exec_id: str | None,
    occurrence_id: str | None,
    gateway_credential: str | None,
    allow_unknown_retry: bool = False
) -> dict[str, Any]:
    """
    Claim 16 & 20: an adapter acts only for the credential-holding gateway. Requires the ledger, a valid
    participant credential, and a committed CLAIMED outbox record for this occurrence and operation;
    returns the immutable parameters read from the stored bytes (never caller-supplied ones).
    Rejects occurrences in UNKNOWN outcome/remote_effect state unless `allow_unknown_retry=True` is
    explicitly passed by `dispatch_automatic_retry` for an idempotent participant.
    """
    if ledger is None:
        raise PermissionError("GATEWAY_LEDGER_REQUIRED: direct unmediated dispatch is forbidden (Claim 16)")
    gw = getattr(ledger, "gateway", None)
    if gw is None or not gw.verify_credential(participant_id, gateway_credential):
        raise PermissionError("INVALID_OR_MISSING_GATEWAY_CREDENTIAL")
    if not (tenant_id and exec_id and occurrence_id):
        raise PermissionError("OCCURRENCE_IDENTITY_REQUIRED: tenant, execution and occurrence ids must name the claimed record")
    row = ledger.get_claimed_outbox_row_authoritative(
        participant_id=participant_id, operation=operation,
        tenant_id=tenant_id, exec_id=exec_id, occurrence_id=occurrence_id,
        allow_unknown_retry=allow_unknown_retry
    )
    if not row or not row.get("rendered_bytes") or row.get("operation") != operation:
        raise PermissionError("NO_COMMITTED_CLAIMED_OUTBOX_RECORD")
    envelope = json.loads(row["rendered_bytes"])
    params = dict(envelope.get("parameters", {}))
    cond = envelope.get("participant_condition", {})
    for k in ("acceptance_deadline", "if_match_version"):
        if k in cond:
            params.setdefault(k, cond[k])
    return params
