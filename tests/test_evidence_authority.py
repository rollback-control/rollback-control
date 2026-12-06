"""
Tests for Gate 1 and Gate 2 negative guards, template anti-smuggling, and revision fences.
"""

import unittest

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import DispatchState, ObligationState
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.simulation.ground_truth import SimulatorGroundTruth


def _compile_and_qualify_pending(coord: CoordinatorLedger, sim: SimulatorGroundTruth, tenant: str, exec_id: str, ob_id: str = "OB_PEND"):
    subjs, _, dig = compute_subject_set_digest(["host_acc_42"])
    alt_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            "VERIFIER_WORK_ITEM_HANDOFF", "WORK_ITEM_AUTHORITY_V1",
            tenant, dig, "status", "ENUMERATED_MEMBERSHIP", ["OPEN", "ACCEPTED"]
        )
    )
    graph = {
        "graph_revision": 1,
        "predecessor": {
            "operation_id": "op_h1", "obligation_id": ob_id,
            "participant_id": "service_host_ledger_v2", "predicate_id": "PRED_REC",
            "verifier_id": "VERIFIER_HOST_RECOVERY", "subjects": subjs
        },
        "successors": [
            {
                "successor_id": "s_stat", "obligation_id": "DEP_STAT",
                "participant_id": "service_notification_v1", "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_TK"], "required_operation": "notify",
                "required_template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
                "required_status_code": "RECOVERY_INVESTIGATION_PENDING"
            },
            {
                "successor_id": "s_comp", "obligation_id": "DEP_COMP",
                "participant_id": "service_notification_v1", "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": []
            }
        ]
    }
    policy = {
        "policy_revision": 1,
        "alternatives": [{
            "alternative_id": "ALT_TK", "obligation_id": "DEP_STAT",
            "repair_route": "create_ticket", "repair_participant_id": "service_work_item_v1",
            "alternative_predicate_id": "PRED_TK",
            "subject_scope": {"subjects": subjs, "subject_set_digest": dig},
            "action_scope": {"successor_id": "s_stat"},
            "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF", "predicate_tree": alt_tree
        }]
    }
    assert coord.compile_workflow(tenant, exec_id, graph, policy).success
    tk = sim.create_work_item("conflict", "ops_user", dig, sim_time=10)
    signed_tk = coord.verifier_registry.sign_evidence(
        "service_work_item_v1", "key_work_item_v1",
        {**tk, "tenant_id": tenant, "subject_set_digest": dig, "observed_time": 10, "valid_until": 100}
    )
    assert coord.verify_and_qualify_repair(
        tenant, exec_id, "edge_pending", "DEP_STAT", ob_id, "ALT_TK",
        "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree,
        signed_tk, {"subjects": subjs, "subject_set_digest": dig}, valid_until=100
    )["success"]
    return tk, None, dig


class TestEvidenceAuthority(unittest.TestCase):
    def setUp(self):
        self.coord = CoordinatorLedger()
        self.sim = SimulatorGroundTruth()
        self.tenant = "tenant_test"
        self.exec_id = "exec_test_02"

    def test_gate1_blocks_completion_when_obligation_open(self):
        self.coord.register_obligation(self.tenant, self.exec_id, "OB_RECOVERY", {
            "obligation_id": "OB_RECOVERY",
            "state": ObligationState.CONFLICT_BLOCKED.value
        })

        params = {"case_id": "case_101", "status": "COMPLETED"}
        t = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, "occ_comp_01", "service_notification_v1",
            "send_completion_notification", params, blocking_obligation_id="OB_RECOVERY", expiry=100
        )
        res = self.coord.gateway.authorize(
            self.tenant, self.exec_id, t, "occ_comp_01", "service_notification_v1",
            "send_completion_notification", params, blocking_obligation_id="OB_RECOVERY"
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")

    def test_gate1_rejects_smuggled_fields(self):
        params = {
            "payment_id": "pay_99",
            "status": "INVESTIGATION_PENDING",
            "dispute_id": "disp_88",
            "malicious_extra_field": "unapproved_value"
        }
        t = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, "occ_smuggle", "service_notification_v1",
            "notify", params, expiry=100
        )
        res = self.coord.gateway.authorize(
            self.tenant, self.exec_id, t, "occ_smuggle", "service_notification_v1",
            "notify", params
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD")

    def test_gate2_suppresses_stale_dispatch_on_revision_bump(self):
        self.coord.sim_time = 10
        tk, _, _ = _compile_and_qualify_pending(self.coord, self.sim, self.tenant, self.exec_id, ob_id="OB_PEND")
        params = {
            "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
            "status_code": "RECOVERY_INVESTIGATION_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "ops_user"
        }
        t = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, "occ_pend", "service_notification_v1",
            "notify", params, required_edge_id="edge_pending", blocking_obligation_id="OB_PEND", expiry=100
        )
        g1 = self.coord.gateway.authorize(
            self.tenant, self.exec_id, t, "occ_pend", "service_notification_v1",
            "notify", params, deadline=100, required_edge_id="edge_pending", blocking_obligation_id="OB_PEND"
        )
        self.assertTrue(g1["success"])

        # Intervening event at t=15 bumps revision
        self.coord.auth_revision = self.coord.auth_revision + 1

        # Gate 2 claim attempted at t=20
        self.coord.sim_time = 20
        g2 = self.coord.gate2_claim(self.tenant, self.exec_id, "occ_pend")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["error"], "REVISION_GUARD_FAILED")
        self.assertEqual(g2["state"], DispatchState.STALE_BLOCKED.value)


if __name__ == "__main__":
    unittest.main()
