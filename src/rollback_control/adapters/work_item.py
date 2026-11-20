"""
Work Item (Jira-like) Service Adapter and Notification Gateway Adapter.
"""

from typing import Dict, Any
from rollback_control.adapters.base import BaseAdapter
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

class WorkItemAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth):
        super().__init__("service_work_item_v1", API_MANIFESTS["jira_like_work_item_service"])
        self.simulator = simulator

    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        if operation == "create_ticket":
            return self.simulator.create_work_item(
                issue_ref=params["issue_ref"],
                assigned_owner=params["assigned_owner"],
                subject_digest=params["subject_digest"],
                sim_time=sim_time
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        item = self.simulator.work_items.get(query_key)
        if item:
            return {"status_code": 200, "data": item}
        return {"status_code": 404, "error": "NOT_FOUND"}


class NotificationGatewayAdapter(BaseAdapter):
    def __init__(self, simulator: SimulatorGroundTruth):
        super().__init__("service_notification_v1", API_MANIFESTS["notification_gateway"])
        self.simulator = simulator

    def execute(self, operation: str, params: Dict[str, Any], sim_time: int) -> Dict[str, Any]:
        if operation in ("notify", "send_notification", "send_completion_notification"):
            return self.simulator.deliver_notification(
                recipient=params.get("recipient", "customer@example.com"),
                template=params.get("template_id", "default_template"),
                params=params,
                sim_time=sim_time
            )
        raise ValueError(f"Unsupported operation: {operation}")

    def query_status(self, query_key: str, sim_time: int) -> Dict[str, Any]:
        # Non-idempotent gateway does not support query
        return {"status_code": 501, "error": "QUERY_NOT_SUPPORTED"}
