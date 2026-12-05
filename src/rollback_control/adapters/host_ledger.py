"""
Host Ledger Adapter (Versioned Resource with If-Match Conditional Updates).
"""

from typing import Any

from rollback_control.adapters.base import BaseAdapter, authorize_gateway_call
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth


class HostLedgerAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth, ledger: Any | None = None):
        super().__init__("service_host_ledger_v2", API_MANIFESTS["host_ledger_service"])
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
        if operation in ("conditional_update", "inverse_update"):
            # Claim 16: parameters come from the committed outbox bytes, never from the caller.
            stored = authorize_gateway_call(self.ledger, self.participant_id, operation, tenant_id, exec_id, occurrence_id, gateway_credential)
            return self.simulator.host_ledger_update(
                host_id=stored["host_id"],
                if_match_version=stored["if_match_version"],
                delta=stored["delta"],
                desc=stored.get("description", "adjustment"),
                sim_time=sim_time,
                gateway_credential=gateway_credential
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> dict[str, Any]:
        acc = self.simulator.host_accounts.get(query_key)
        if acc:
            return {"status_code": 200, "data": acc}
        return {"status_code": 404, "error": "NOT_FOUND"}
