"""
Tests for credit exposure ledger, conserved allowable capacity, $800 overlap retention,
and durable per-refund-ID idempotency across database restarts.
"""

import os
import tempfile
import unittest

from rollback_control.reconciliation.exposure_ledger import CreditExposureManager
from rollback_control.storage import POSTGRES_DDL, SQLITE_DDL, SQLiteStorageEngine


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
        assert acc is not None
        self.assertEqual(acc["allocations"]["refund_pending"], 400)
        self.assertEqual(acc["allocations"]["processor_refund_confirmed"], 0)

        # 2. Duplicate allocation beyond max capacity must fail
        ok2 = self.mgr.allocate_pending_refund(self.pay_id, 100)
        self.assertFalse(ok2)

        # 3. Confirm refund: pending is consumed into confirmed
        self.mgr.confirm_processor_refund(self.pay_id, 400)
        acc2 = self.mgr.get_summary(self.pay_id)
        assert acc2 is not None
        self.assertEqual(acc2["allocations"]["refund_pending"], 0)
        self.assertEqual(acc2["allocations"]["processor_refund_confirmed"], 400)

    def test_issuer_dispute_overlap_retention(self):
        self.mgr.allocate_pending_refund(self.pay_id, 400)
        self.mgr.confirm_processor_refund(self.pay_id, 400)

        # Bank provisional dispute arrives for $400
        self.mgr.record_issuer_dispute_overlap(self.pay_id, 400)
        acc = self.mgr.get_summary(self.pay_id)
        assert acc is not None
        # Total retained overlap = $400 platform + $400 bank = $800
        self.assertEqual(acc["retained_overlap_exposure"], 800)

    def test_processor_refund_confirmation_idempotent_across_restart_and_distinct_refund_adds_to_200(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "refund_idempotency.db")
            tenant_id = "t_refund"
            pay_id = "pay_partial_400"

            # Session 1: initialize 400-unit payment, reserve 100, transition PENDING -> SUCCEEDED for ref_101
            s1 = SQLiteStorageEngine(db_path)
            try:
                em1 = CreditExposureManager(storage_engine=s1)
                em1.initialize_account(pay_id, max_allowable_credit=400, currency="USD", tenant_id=tenant_id)
                em1.initialize_account("pay_other", max_allowable_credit=400, currency="USD", tenant_id=tenant_id)
                self.assertTrue(em1.allocate_pending_refund(pay_id, 100, sim_time=1, tenant_id=tenant_id))

                # Non-confirmed PENDING status records receipt with confirmed=False and leaves balance unchanged
                self.assertFalse(
                    em1.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_101",
                        provider_status="PENDING",
                        sim_time=2,
                        tenant_id=tenant_id,
                    )
                )
                r_pending = s1.get_processor_refund_confirmation(tenant_id, "ref_101")
                self.assertIsNotNone(r_pending)
                assert r_pending is not None
                self.assertFalse(r_pending["confirmed"])
                acc_pending = em1.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_pending is not None
                self.assertEqual(acc_pending["allocations"]["refund_pending"], 100)
                self.assertEqual(acc_pending["allocations"]["processor_refund_confirmed"], 0)

                # First confirmed transition for ref_101 moves 100 pending -> confirmed
                self.assertTrue(
                    em1.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_101",
                        trace_reference={"reference_type": "ARN", "reference_value": "arn_101"},
                        provider_status="SUCCEEDED",
                        sim_time=3,
                        tenant_id=tenant_id,
                    )
                )
                acc_after_first = em1.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_after_first is not None
                self.assertEqual(acc_after_first["allocations"]["refund_pending"], 0)
                self.assertEqual(acc_after_first["allocations"]["processor_refund_confirmed"], 100)
                rev_after_first = acc_after_first["exposure_revision"]
            finally:
                s1.close()

            # Session 2 (after DB reopen / restart): replaying ref_101 MUST keep confirmed at 100
            s2 = SQLiteStorageEngine(db_path)
            try:
                em2 = CreditExposureManager(storage_engine=s2)
                self.assertTrue(
                    em2.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_101",
                        trace_reference={"reference_type": "ARN", "reference_value": "arn_101"},
                        provider_status="SUCCEEDED",
                        sim_time=10,
                        tenant_id=tenant_id,
                    )
                )
                acc_after_replay = em2.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_after_replay is not None
                self.assertEqual(acc_after_replay["allocations"]["refund_pending"], 0)
                self.assertEqual(acc_after_replay["allocations"]["processor_refund_confirmed"], 100)
                self.assertEqual(acc_after_replay["exposure_revision"], rev_after_first)

                # Out-of-order PENDING after confirmation cannot downgrade ref_101 or re-trigger counting
                self.assertFalse(
                    em2.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_101",
                        provider_status="PENDING",
                        sim_time=11,
                        tenant_id=tenant_id,
                    )
                )
                self.assertTrue(
                    em2.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_101",
                        provider_status="COMPLETED",
                        sim_time=12,
                        tenant_id=tenant_id,
                    )
                )
                acc_still_100 = em2.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_still_100 is not None
                self.assertEqual(acc_still_100["allocations"]["processor_refund_confirmed"], 100)

                # Conflicting replay of ref_101 (wrong amount or wrong payment) is rejected without mutating balances
                self.assertFalse(
                    em2.confirm_processor_refund(
                        pay_id,
                        150,
                        processor_refund_id="ref_101",
                        provider_status="SUCCEEDED",
                        sim_time=13,
                        tenant_id=tenant_id,
                    )
                )
                self.assertFalse(
                    em2.confirm_processor_refund(
                        "pay_other",
                        100,
                        processor_refund_id="ref_101",
                        provider_status="SUCCEEDED",
                        sim_time=14,
                        tenant_id=tenant_id,
                    )
                )
                acc_other = em2.get_summary("pay_other", tenant_id=tenant_id)
                assert acc_other is not None
                self.assertEqual(acc_other["allocations"]["processor_refund_confirmed"], 0)

                # Second, genuinely distinct 100-unit refund (ref_102) brings confirmed total to 200
                self.assertTrue(em2.allocate_pending_refund(pay_id, 100, sim_time=15, tenant_id=tenant_id))
                self.assertTrue(
                    em2.confirm_processor_refund(
                        pay_id,
                        100,
                        processor_refund_id="ref_102",
                        trace_reference={"reference_type": "ARN", "reference_value": "arn_102"},
                        provider_status="SUCCEEDED",
                        sim_time=16,
                        tenant_id=tenant_id,
                    )
                )
                acc_200 = em2.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_200 is not None
                self.assertEqual(acc_200["allocations"]["refund_pending"], 0)
                self.assertEqual(acc_200["allocations"]["processor_refund_confirmed"], 200)

                # Replaying ref_102 also leaves total at 200
                self.assertTrue(
                    em2.confirm_processor_refund(
                        pay_id,
                        100,
                        trace_reference={"refund_id": "ref_102", "reference_type": "ARN", "reference_value": "arn_102"},
                        provider_status="SUCCEEDED",
                        sim_time=17,
                        tenant_id=tenant_id,
                    )
                )
                acc_final = em2.get_summary(pay_id, tenant_id=tenant_id)
                assert acc_final is not None
                self.assertEqual(acc_final["allocations"]["processor_refund_confirmed"], 200)

                r1 = s2.get_processor_refund_confirmation(tenant_id, "ref_101")
                r2 = s2.get_processor_refund_confirmation(tenant_id, "ref_102")
                self.assertIsNotNone(r1)
                self.assertIsNotNone(r2)
                assert r1 is not None and r2 is not None
                self.assertTrue(r1["confirmed"])
                self.assertTrue(r2["confirmed"])
                self.assertEqual(r1["amount"], 100)
                self.assertEqual(r2["amount"], 100)
            finally:
                s2.close()

    def test_in_memory_refund_confirmation_idempotency_and_ddl_parity(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS processor_refund_confirmations", SQLITE_DDL)
        self.assertIn("CREATE TABLE IF NOT EXISTS processor_refund_confirmations", POSTGRES_DDL)

        self.assertTrue(self.mgr.allocate_pending_refund(self.pay_id, 100))
        self.assertFalse(
            self.mgr.confirm_processor_refund(self.pay_id, 100, processor_refund_id="", provider_status="SUCCEEDED")
        )
        self.assertTrue(
            self.mgr.confirm_processor_refund(self.pay_id, 100, processor_refund_id="ref_mem_1", provider_status="SUCCEEDED")
        )
        self.assertTrue(
            self.mgr.confirm_processor_refund(self.pay_id, 100, processor_refund_id="ref_mem_1", provider_status="SUCCEEDED")
        )
        acc1 = self.mgr.get_summary(self.pay_id)
        assert acc1 is not None
        self.assertEqual(acc1["allocations"]["processor_refund_confirmed"], 100)

        self.assertTrue(
            self.mgr.confirm_processor_refund(self.pay_id, 100, processor_refund_id="ref_mem_2", provider_status="SUCCEEDED")
        )
        acc2 = self.mgr.get_summary(self.pay_id)
        assert acc2 is not None
        self.assertEqual(acc2["allocations"]["processor_refund_confirmed"], 200)


if __name__ == "__main__":
    unittest.main()
