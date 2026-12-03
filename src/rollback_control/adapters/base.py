"""
Base adapter interface and capability manifest contract.
"""

from abc import ABC, abstractmethod
import json
from typing import Dict, Any, Optional

class BaseAdapter(ABC):
    def __init__(self, participant_id: str, manifest: Dict[str, Any]):
        self.participant_id = participant_id
        self.manifest = manifest

    @property
    def capabilities(self) -> Dict[str, Any]:
        return self.manifest.get("capabilities", {})

    @abstractmethod
    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        pass

    @abstractmethod
    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        pass


def authorize_gateway_call(
    ledger: Any,
    participant_id: str,
    operation: str,
    tenant_id: Optional[str],
    exec_id: Optional[str],
    occurrence_id: Optional[str],
    gateway_credential: Optional[str]
) -> Dict[str, Any]:
    """
    Claim 16: an adapter acts only for the credential-holding gateway. Requires the ledger, a valid
    participant credential, and a committed CLAIMED outbox record for this occurrence and operation;
    returns the immutable parameters read from the stored bytes (never caller-supplied ones).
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
        tenant_id=tenant_id, exec_id=exec_id, occurrence_id=occurrence_id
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
