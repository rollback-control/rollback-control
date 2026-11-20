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

    def test_stable_occurrence_key_reused_on_restart(self):
        # First authorization with Token A
        t_a = {"token_id": "TOKEN_A", "trust_epoch": 1}
        g1_a = self.coord.gate1_authorize(self.tenant, self.exec_id, t_a, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1_a["success"])
        self.assertEqual(g1_a["status"], "NEW_CREATED")

        # Worker restart simulated: fresh token B for identical logical occurrence
        t_b = {"token_id": "TOKEN_B", "trust_epoch": 1}
        g1_b = self.coord.gate1_authorize(self.tenant, self.exec_id, t_b, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1_b["success"])
        self.assertEqual(g1_b["status"], "EXISTING_REUSED")
        self.assertEqual(g1_b["outbox_record"]["occurrence_id"], self.occ_id)

    def test_token_reuse_rejected(self):
        # Consuming the same token twice must fail
        t_a = {"token_id": "TOKEN_A", "trust_epoch": 1}
        g1 = self.coord.gate1_authorize(self.tenant, self.exec_id, t_a, self.occ_id, "processor_pay_v1", "refund", self.params)
        self.assertTrue(g1["success"])

        # Second attempt with same token_id
        g2 = self.coord.gate1_authorize(self.tenant, self.exec_id, t_a, "occ_action_02", "processor_pay_v1", "refund", self.params)
        self.assertFalse(g2["success"])
        self.assertEqual(g2["error"], "TOKEN_ALREADY_CONSUMED")

if __name__ == "__main__":
    unittest.main()
