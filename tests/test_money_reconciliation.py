"""
Tests for credit exposure ledger, conserved allowable capacity, $800 overlap retention,
durable per-refund-ID idempotency across database restarts, and credit identity
checks that keep a bank dispute credit from being accepted as the platform refund.
"""

import os
import tempfile
import unittest

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.defaults import load_bundled_json
from rollback_control.reconciliation.exposure_ledger import REFUND_CREDIT_ROUTE, CreditExposureManager
from rollback_control.scenarios.playbook_runner import ScenarioExecutionError, run_declarative_playbook
from rollback_control.storage import POSTGRES_DDL, SQLITE_DDL, SQLiteStorageEngine


class TestMoneyReconciliation(unittest.TestCase):
    def setUp(self):
        self.mgr = CreditExposureManager()
        self.pay_id = "pay_tx_901"
        self.mgr.initialize_account(self.pay_id, max_allowable_credit=400)

    def test_registering_a_payment_again_keeps_its_refunds_without_storage(self):
        self.assertTrue(self.mgr.allocate_pending_refund(self.pay_id, 400))
        self.mgr.initialize_account(self.pay_id, max_allowable_credit=400)
        self.assertEqual(self.mgr.current_total_exposure(self.pay_id), 400)
        self.assertFalse(self.mgr.allocate_pending_refund(self.pay_id, 1))
        self.mgr.initialize_account(self.pay_id, max_allowable_credit=500)
        self.assertFalse(self.mgr.allocate_pending_refund(self.pay_id, 101))
        self.assertTrue(self.mgr.allocate_pending_refund(self.pay_id, 100))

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


class TestRefundCreditIdentity(unittest.TestCase):
    """A bank dispute credit must never be accepted as proof that the platform refund arrived (Claim 14)."""

    TENANT, EXEC, PAYMENT = "tenant_rc", "exec_rc", "pay_rc"
    OBLIGATION = "PAYMENT_REFUND_OBLIGATION"

    def setUp(self):
        self.coord = CoordinatorLedger()
        self.addCleanup(self.coord.close)
        self.coord.sim_time = 10
        self.coord.exposure_manager.initialize_account(
            self.PAYMENT, 400, "USD", tenant_id=self.TENANT, destination_scope="acct_rc"
        )
        _, _, self.digest = compute_subject_set_digest([self.PAYMENT])
        self.coord.register_obligation(self.TENANT, self.EXEC, self.OBLIGATION, {
            "type": "CUSTOMER_CREDIT", "state": "OPEN",
            "subject_scope": {"subjects": [self.PAYMENT], "subject_set_digest": self.digest},
        })

    def _posting(self, **overrides):
        payload = {
            "evidence_id": "ev_rc", "tenant_id": self.TENANT, "payment_id": self.PAYMENT,
            "subject_set_digest": self.digest, "currency": "USD", "destination_scope": "acct_rc",
            "amount": 400, "finality": "FINAL", "credit_effect_id": "bank_credit_rc",
            "credit_route": REFUND_CREDIT_ROUTE, "closure_data": {"bank_settlement_final": True},
            "observed_time": 10, "valid_until": 600, **overrides,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        return self.coord.verifier_registry.sign_evidence("service_issuer_posting_v1", "key_issuer_posting_v1", payload)

    def _resolve(self, posting, **expected):
        return self.coord.verify_and_resolve_customer_credit(
            self.TENANT, self.EXEC, self.PAYMENT, self.OBLIGATION, posting, expected_amount=400, **expected
        )

    def _assert_still_open(self):
        obligation = self.coord._get_obligation(self.TENANT, self.EXEC, self.OBLIGATION)
        assert obligation is not None
        self.assertEqual(obligation["state"], "OPEN")
        summary = self.coord.exposure_manager.get_summary(self.PAYMENT)
        assert summary is not None
        self.assertEqual(summary["customer_credit_obligation_state"], "OPEN")

    def test_same_amount_dispute_credit_does_not_resolve_refund(self):
        before = self.coord.get_execution_revisions(self.TENANT, self.EXEC)
        res = self._resolve(self._posting(credit_route="DISPUTE"), expected_route=REFUND_CREDIT_ROUTE)
        self.assertFalse(res["success"])
        self._assert_still_open()
        self.assertEqual(self.coord.get_execution_revisions(self.TENANT, self.EXEC), before)

    def test_caller_must_name_the_expected_credit(self):
        for expected in ({}, {"expected_route": ""}, {"expected_credit_effect_id": ""}, {"expected_route": "  "}):
            with self.subTest(expected=expected):
                res = self._resolve(self._posting(), **expected)
                self.assertFalse(res["success"])
                self.assertEqual(res["error"], "EXPECTED_CREDIT_IDENTITY_REQUIRED")
                self.assertFalse(
                    self.coord.exposure_manager.verify_and_record_issuer_posting(
                        self.PAYMENT, self._posting(), 10, **expected
                    )
                )
                self._assert_still_open()

    def test_posting_without_route_is_rejected_when_route_expected(self):
        res = self._resolve(self._posting(credit_route=None), expected_route=REFUND_CREDIT_ROUTE)
        self.assertFalse(res["success"])
        self._assert_still_open()

    def test_both_expectations_must_match_when_both_given(self):
        res = self._resolve(
            self._posting(credit_route="DISPUTE"),
            expected_credit_effect_id="bank_credit_rc", expected_route=REFUND_CREDIT_ROUTE,
        )
        self.assertFalse(res["success"])
        self._assert_still_open()

    def test_genuine_refund_credit_resolves_by_route(self):
        self.assertTrue(self._resolve(self._posting(), expected_route=REFUND_CREDIT_ROUTE)["success"])
        obligation = self.coord._get_obligation(self.TENANT, self.EXEC, self.OBLIGATION)
        assert obligation is not None
        self.assertEqual(obligation["state"], "RESOLVED")

    def test_genuine_refund_credit_resolves_by_exact_effect_id(self):
        res = self._resolve(self._posting(credit_route=None), expected_credit_effect_id="bank_credit_rc")
        self.assertTrue(res["success"])

    def test_generic_resolution_cannot_bypass_credit_identity_check(self):
        posting = self._posting(credit_route="DISPUTE")
        tree = PredicateNode(operator="LEAF", leaf=PredicateLeaf(
            verifier_id="VERIFIER_ISSUER_POSTING_FINAL", expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1",
            tenant_id=self.TENANT, subject_set_digest=self.digest, field_path="finality",
            comparator="TYPED_EQUALITY", typed_expected_value="FINAL",
        ))
        res = self.coord.resolve_original_obligation(
            self.TENANT, self.EXEC, self.OBLIGATION, "service_issuer_posting_v1",
            "VERIFIER_ISSUER_POSTING_FINAL", tree, posting,
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "CUSTOMER_CREDIT_REQUIRES_ISSUER_POSTING_VERIFICATION")
        self._assert_still_open()

    def _run_s05(self, credit_route):
        workflow = load_bundled_json("workflows", "s05_custom_playbook.json")
        steps = workflow["execution_steps"]
        for step in steps:
            if step["action"] == "submit_issuer_posting":
                step.pop("credit_route", None)
                if credit_route is not None:
                    step["credit_route"] = credit_route
        with tempfile.TemporaryDirectory() as out:
            return run_declarative_playbook(
                "S05", verbose=False, output_dir=out, db_override=":memory:",
                config_override={"execution_steps": steps},
            )

    def test_playbook_dispute_credit_keeps_completion_notice_blocked(self):
        outcomes = {s["action"]: s["outcome"] for s in self._run_s05("DISPUTE")["event_steps"]}
        self.assertFalse(outcomes["submit_issuer_posting"]["accepted"])
        self.assertFalse(outcomes["dispatch_completion_notice"]["authorized"])
        self.assertEqual(outcomes["dispatch_completion_notice"]["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")

    def test_existing_playbooks_without_credit_route_still_complete(self):
        outcomes = {s["action"]: s["outcome"] for s in self._run_s05(None)["event_steps"]}
        self.assertTrue(outcomes["submit_issuer_posting"]["accepted"])
        self.assertTrue(outcomes["dispatch_completion_notice"]["delivered"])

    def _run_s05_steps(self, mutate):
        workflow = load_bundled_json("workflows", "s05_custom_playbook.json")
        steps = workflow["execution_steps"]
        mutate(steps)
        with tempfile.TemporaryDirectory() as out:
            result = run_declarative_playbook(
                "S05", verbose=False, output_dir=out, db_override=":memory:",
                config_override={"execution_steps": steps},
            )
        return result, {s["action"]: s["outcome"] for s in result["event_steps"]}

    @staticmethod
    def _step(steps, action):
        return next(s for s in steps if s["action"] == action)

    def _assert_posting_keeps_refund_open(self, mutate, error, reason=None):
        result, outcomes = self._run_s05_steps(mutate)
        self.assertFalse(outcomes["submit_issuer_posting"]["accepted"])
        self.assertEqual(outcomes["submit_issuer_posting"]["error"], error)
        self.assertEqual(outcomes["submit_issuer_posting"]["reason"], reason)
        self.assertFalse(outcomes["dispatch_completion_notice"]["authorized"])
        self.assertFalse(outcomes["dispatch_completion_notice"]["delivered"])
        self.assertEqual(result["final_original_obligation_state"], "OPEN")
        self.assertEqual(result["delivered_notifications_count"], 1)
        return result

    def _refund_amount(self):
        steps = load_bundled_json("workflows", "s05_custom_playbook.json")["execution_steps"]
        return self._step(steps, "dispatch_refund")["amount"]

    def test_playbook_posting_must_equal_the_dispatched_refund_amount(self):
        refund = self._refund_amount()
        for amount, reason in ((1, "POSTING_AMOUNT_SHORT"), (refund - 1, "POSTING_AMOUNT_SHORT"),
                               (refund + 1, "POSTING_AMOUNT_EXCESS")):
            with self.subTest(amount=amount):
                self._assert_posting_keeps_refund_open(
                    lambda steps, a=amount: self._step(steps, "submit_issuer_posting").update(amount=a),
                    "ISSUER_POSTING_VERIFICATION_FAILED", reason,
                )

    def test_playbook_split_postings_are_never_added_up(self):
        refund = self._refund_amount()

        def split(steps):
            posting = self._step(steps, "submit_issuer_posting")
            first = dict(posting, amount=refund - 150)
            second = dict(posting, amount=150, sim_time=posting["sim_time"] + 1)
            index = steps.index(posting)
            steps[index:index + 1] = [first, second]

        result = self._assert_posting_keeps_refund_open(split, "ISSUER_POSTING_VERIFICATION_FAILED",
                                                        "POSTING_AMOUNT_SHORT")
        postings = [s["outcome"] for s in result["event_steps"] if s["action"] == "submit_issuer_posting"]
        self.assertEqual([p["accepted"] for p in postings], [False, False])

    def test_playbook_money_amounts_must_be_whole_minor_units(self):
        for action in ("dispatch_refund", "submit_issuer_posting", "inject_dispute"):
            for bad in (499.9, "500", True, 0):
                with self.subTest(action=action, amount=bad), self.assertRaises(ScenarioExecutionError):
                    self._run_s05_steps(lambda steps, a=action, b=bad: self._step(steps, a).update(amount=b))

    def test_playbook_posting_must_match_the_refund_currency(self):
        self._assert_posting_keeps_refund_open(
            lambda steps: self._step(steps, "submit_issuer_posting").update(currency="EUR"),
            "REFUND_TERMS_MISMATCH",
        )

    def test_playbook_posting_without_a_dispatched_refund_keeps_refund_open(self):
        self._assert_posting_keeps_refund_open(
            lambda steps: steps.remove(self._step(steps, "dispatch_refund")),
            "SINGLE_REFUND_REQUIRED",
        )

    def test_playbook_with_two_refunds_does_not_guess_which_one_was_posted(self):
        def add_second_refund(steps):
            first = self._step(steps, "dispatch_refund")
            second = dict(first, occurrence_id="occ_second_refund", idempotency_key="idemp_second_refund", amount=1)
            steps.insert(steps.index(first) + 1, second)

        self._assert_posting_keeps_refund_open(add_second_refund, "SINGLE_REFUND_REQUIRED")

    def test_playbook_posting_of_the_exact_refund_still_completes(self):
        result, outcomes = self._run_s05_steps(lambda steps: None)
        self.assertTrue(outcomes["submit_issuer_posting"]["accepted"])
        self.assertTrue(outcomes["dispatch_completion_notice"]["delivered"])
        self.assertEqual(result["final_original_obligation_state"], "RESOLVED")
        self.assertEqual(result["delivered_notifications_count"], 2)


if __name__ == "__main__":
    unittest.main()
