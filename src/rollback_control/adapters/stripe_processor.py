"""
Stripe-like Payment Processor Adapter.
"""

from typing import Dict, Any, Optional
from rollback_control.adapters.base import BaseAdapter, authorize_gateway_call
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

class StripeProcessorAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth, ledger: Optional[Any] = None):
        super().__init__("processor_pay_v1", API_MANIFESTS["stripe_like_payment_processor"])
        self.simulator = simulator
        self.ledger = ledger

    def execute(
        self,
        operation: str,
        params: Dict[str, Any],
        sim_time: int,
        tenant_id: Optional[str] = None,
        exec_id: Optional[str] = None,
        occurrence_id: Optional[str] = None,
        gateway_credential: Optional[str] = None,
        acceptance_deadline_override: Optional[int] = None
    ) -> Dict[str, Any]:
        if operation == "refund":
            # Claim 16: parameters come from the committed outbox bytes, never from the caller.
            stored = authorize_gateway_call(self.ledger, self.participant_id, operation, tenant_id, exec_id, occurrence_id, gateway_credential)
            # P6 fix (Claim 11): retry may strictly tighten (never extend) the participant acceptance deadline.
            stored_deadline = stored.get("acceptance_deadline")
            if acceptance_deadline_override is not None:
                effective_deadline = (
                    min(stored_deadline, acceptance_deadline_override)
                    if stored_deadline is not None
                    else acceptance_deadline_override
                )
            else:
                effective_deadline = stored_deadline
            return self.simulator.processor_execute_refund(
                pay_id=stored["payment_id"],
                idemp_key=stored["idempotency_key"],
                amount=stored["amount"],
                sim_time=sim_time,
                acceptance_deadline=effective_deadline,
                gateway_credential=gateway_credential
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        return self.simulator.processor_query_refund(query_key, sim_time)
