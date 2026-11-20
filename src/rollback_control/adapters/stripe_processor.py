"""
Stripe-like Payment Processor Adapter.
"""

from typing import Dict, Any
from rollback_control.adapters.base import BaseAdapter
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

class StripeProcessorAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth):
        super().__init__("processor_pay_v1", API_MANIFESTS["stripe_like_payment_processor"])
        self.simulator = simulator

    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        if operation == "refund":
            return self.simulator.processor_execute_refund(
                pay_id=params["payment_id"],
                idemp_key=params["idempotency_key"],
                amount=params["amount"],
                sim_time=sim_time
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        return self.simulator.processor_query_refund(query_key, sim_time)
