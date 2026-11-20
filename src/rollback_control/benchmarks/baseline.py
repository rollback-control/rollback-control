"""
Conventional Recovery Baseline Implementation.
Implements conventional retry outbox, ephemeral token keys, unversioned snapshot rollbacks,
and unguarded queue dispatch (representing industry-standard Saga/Outbox practices).
"""

from typing import Dict, Any, List, Optional
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

class ConventionalBaselineCoordinator:
    """
    Conventional Outbox & Saga coordinator:
    - Outbox keyed by ephemeral execution token (e.g. per-attempt token).
    - Dispatches outbox messages without claim-time recheck of continuing authority.
    - Performs blind restore / scalar rollbacks on conflict without conditional If-Match guards.
    - Retries idempotency keys blindly near/after retention boundaries.
    """
    def __init__(self, simulator: SimulatorGroundTruth):
        self.sim = simulator
        self.sim_time = 0
        self.outbox: Dict[str, Dict[str, Any]] = {}
        self.delivered_dispatches: List[Dict[str, Any]] = []
        self.event_log: List[Dict[str, Any]] = []

    def dispatch_refund(self, pay_id: str, idemp_key: str, amount: int, token_id: str) -> Dict[str, Any]:
        # Conventional outbox keyed by ephemeral token
        self.outbox[token_id] = {
            "token_id": token_id,
            "pay_id": pay_id,
            "idemp_key": idemp_key,
            "amount": amount,
            "state": "DISPATCHED"
        }
        res = self.sim.processor_execute_refund(pay_id, idemp_key, amount, self.sim_time)
        self.event_log.append({"t": self.sim_time, "event": "BASELINE_REFUND_SENT", "token": token_id, "res": res})
        return res

    def queue_notification(self, token_id: str, recipient: str, template: str, params: dict):
        # Conventional outbox enqueue without revision vector guards
        self.outbox[token_id] = {
            "token_id": token_id,
            "recipient": recipient,
            "template": template,
            "params": params,
            "state": "QUEUED"
        }

    def dispatch_queued_notification(self, token_id: str):
        # Conventional dispatch: claims and sends without rechecking current authority
        row = self.outbox.get(token_id)
        if row and row["state"] == "QUEUED":
            row["state"] = "DISPATCHED"
            res = self.sim.deliver_notification(row["recipient"], row["template"], row["params"], self.sim_time)
            self.delivered_dispatches.append({"token": token_id, "t": self.sim_time, "res": res})
            return res
        return None

    def rollback_host_adjustment_blind(self, host_id: str, target_version: int, target_balance: int):
        # Conventional unversioned overwrite (clobbers intervening transactions)
        return self.sim.host_ledger_blind_restore(host_id, target_version, target_balance, "blind_rollback", self.sim_time)
