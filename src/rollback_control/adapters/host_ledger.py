"""
Host Ledger Adapter (Versioned Resource with If-Match Conditional Updates).
"""

from typing import Dict, Any
from rollback_control.adapters.base import BaseAdapter
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

class HostLedgerAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth):
        super().__init__("service_host_ledger_v2", API_MANIFESTS["host_ledger_service"])
        self.simulator = simulator

    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        if operation == "conditional_update":
            return self.simulator.host_ledger_update(
                host_id=params["host_id"],
                if_match_version=params["if_match_version"],
                delta=params["delta"],
                desc=params.get("description", "adjustment"),
                sim_time=sim_time
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        acc = self.simulator.host_accounts.get(query_key)
        if acc:
            return {"status_code": 200, "data": acc}
        return {"status_code": 404, "error": "NOT_FOUND"}
