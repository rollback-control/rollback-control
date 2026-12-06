"""
Tests for stable logical occurrence identity, token refresh, and restart survival.
"""

import unittest

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.simulation.ground_truth import SimulatorGroundTruth


class TestIdentityUncertainty(unittest.TestCase):
    def setUp(self):
        self.sim = SimulatorGroundTruth()
        self.coord = CoordinatorLedger()
        self.tenant = "tenant_test"
        self.exec_id = "exec_test_01"
        self.occ_id = "occ_action_01"
        self.params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_test"}
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id=self.tenant)

    def test_stable_occurrence_key_reused_on_restart(self):
        t_a = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, self.occ_id, "processor_pay_v1", "refund", self.params, token_id="TOKEN_A", expiry=100
        )
        g1_a = self.coord.gateway.authorize(self.tenant, self.exec_id, t_a, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1_a["success"])
        self.assertEqual(g1_a["status"], "NEW_CREATED")

        t_b = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, self.occ_id, "processor_pay_v1", "refund", self.params, token_id="TOKEN_B", expiry=100
        )
        g1_b = self.coord.gateway.authorize(self.tenant, self.exec_id, t_b, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1_b["success"])
        self.assertEqual(g1_b["status"], "EXISTING_REUSED")
        self.assertEqual(g1_b["outbox_record"]["occurrence_id"], self.occ_id)

    def test_token_reuse_rejected(self):
        t_a = self.coord.issue_authorization_token(
            self.tenant, self.exec_id, self.occ_id, "processor_pay_v1", "refund", self.params, token_id="TOKEN_A", expiry=100
        )
        g1 = self.coord.gateway.authorize(self.tenant, self.exec_id, t_a, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1["success"])

        # Reusing consumed token for same or different occurrence must fail
        g2_same = self.coord.gateway.authorize(self.tenant, self.exec_id, t_a, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertFalse(g2_same["success"])
        self.assertEqual(g2_same["error"], "TOKEN_ALREADY_CONSUMED")

        g2_other = self.coord.gateway.authorize(self.tenant, self.exec_id, t_a, "occ_action_02", "processor_pay_v1", "refund", self.params)
        self.assertFalse(g2_other["success"])
        self.assertEqual(g2_other["error"], "TOKEN_OCCURRENCE_MISMATCH")


if __name__ == "__main__":
    unittest.main()
