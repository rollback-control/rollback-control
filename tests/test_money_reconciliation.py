"""
Tests for credit exposure ledger, conserved allowable capacity, and $800 overlap retention.
"""

import unittest

from rollback_control.reconciliation.exposure_ledger import CreditExposureManager


class TestMoneyReconciliation(unittest.TestCase):
    def setUp(self):
        self.mgr = CreditExposureManager()
        self.pay_id = "pay_tx_901"
        self.mgr.initialize_account(self.pay_id, max_allowable_credit=400)

    def test_conserved_capacity_allocation_and_confirmation(self):
        # 1. Allocate pending refund $400
        ok = self.mgr.allocate_pending_refund(self.pay_id, 400)
        self.assertTrue(ok)
        acc = self.mgr.get_summary(self.pay_id)
        self.assertEqual(acc["allocations"]["refund_pending"], 400)
        self.assertEqual(acc["allocations"]["processor_refund_confirmed"], 0)

        # 2. Duplicate allocation beyond max capacity must fail
        ok2 = self.mgr.allocate_pending_refund(self.pay_id, 100)
        self.assertFalse(ok2)

        # 3. Confirm refund: pending is consumed into confirmed
        self.mgr.confirm_processor_refund(self.pay_id, 400)
        acc2 = self.mgr.get_summary(self.pay_id)
        self.assertEqual(acc2["allocations"]["refund_pending"], 0)
        self.assertEqual(acc2["allocations"]["processor_refund_confirmed"], 400)

    def test_issuer_dispute_overlap_retention(self):
        self.mgr.allocate_pending_refund(self.pay_id, 400)
        self.mgr.confirm_processor_refund(self.pay_id, 400)

        # Bank provisional dispute arrives for $400
        self.mgr.record_issuer_dispute_overlap(self.pay_id, 400)
        acc = self.mgr.get_summary(self.pay_id)
        # Total retained overlap = $400 platform + $400 bank = $800
        self.assertEqual(acc["retained_overlap_exposure"], 800)

if __name__ == "__main__":
    unittest.main()
