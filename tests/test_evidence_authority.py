"""
Tests for Gate 1 and Gate 2 negative guards, template anti-smuggling, and revision fences.
"""

import unittest
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import ObligationState, DispatchState

class TestEvidenceAuthority(unittest.TestCase):
    def setUp(self):
        self.coord = CoordinatorLedger()
        self.tenant = "tenant_test"
        self.exec_id = "exec_test_02"

    def test_gate1_blocks_completion_when_obligation_open(self):
        # Register open recovery obligation
        self.coord.retained_obligations["OB_RECOVERY"] = {
            "obligation_id": "OB_RECOVERY",
            "state": ObligationState.CONFLICT_BLOCKED.value
        }

        # Attempt to authorize completion notice
        t = {"token_id": "TOK_C1", "trust_epoch": 1}
        params = {"case_id": "case_101", "status": "COMPLETED"}
        res = self.coord.gate1_authorize(
            self.tenant, self.exec_id, t, "occ_comp_01", "service_notification_v1",
            "send_completion_notification", params, blocking_obligation_id="OB_RECOVERY"
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")

    def test_gate1_rejects_smuggled_fields(self):
        t = {"token_id": "TOK_SMUGGLE", "trust_epoch": 1}
        params = {
            "payment_id": "pay_99",
            "status": "INVESTIGATION_PENDING",
            "dispute_id": "disp_88",
            "malicious_extra_field": "unapproved_value"
        }
        res = self.coord.gate1_authorize(
            self.tenant, self.exec_id, t, "occ_smuggle", "service_notification_v1",
            "notify", params
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD")

    def test_gate2_suppresses_stale_dispatch_on_revision_bump(self):
        self.coord.retained_obligations["OB_PEND"] = {"state": ObligationState.OPEN.value}
        self.coord.sim_time = 10
        self.coord.auth_revision = 1

        t = {"token_id": "TOK_P", "trust_epoch": 1}
        params = {"template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1", "status_code": "RECOVERY_INVESTIGATION_PENDING", "ticket_id": "tk_1", "assigned_owner": "op"}
        g1 = self.coord.gate1_authorize(
            self.tenant, self.exec_id, t, "occ_pend", "service_notification_v1",
            "notify", params, deadline=100, blocking_obligation_id="OB_PEND"
        )
        self.assertTrue(g1["success"])

        # Intervening event at t=15 bumps revision to 2
        self.coord.auth_revision = 2

        # Gate 2 claim attempted at t=20
        self.coord.sim_time = 20
        g2 = self.coord.gate2_claim(self.tenant, self.exec_id, "occ_pend")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["error"], "REVISION_GUARD_FAILED")
        self.assertEqual(g2["state"], DispatchState.STALE_BLOCKED.value)

if __name__ == "__main__":
    unittest.main()
