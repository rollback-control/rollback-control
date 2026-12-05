"""
Durable Persistence, Crash Recovery & Concurrency Race Test Suite.
Tests:
- Actual process restart recovery using durable SQLite on disk
- Concurrent-claimant race test WITHOUT any external lock (proving SQLite atomic Gate 2!)
- Resolution-versus-claim race tests (both orderings tested)
- Fail-closed template & obligation validation guardrails
"""

import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


def _compile_and_qualify_pending(coord: CoordinatorLedger, sim: SimulatorGroundTruth, tenant: str, exec_id: str, ob_id: str = "HOST_RECOVERY_OB"):
    host_id = "host_acc_42"
    subjs, _, dig = compute_subject_set_digest([host_id])
    orig_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            verifier_id="VERIFIER_HOST_RECOVERY",
            expected_authority="HOST_LEDGER_VERSION_AUTHORITY_V2",
            tenant_id=tenant,
            subject_set_digest=dig,
            field_path="restored_balance",
            comparator="ALL_SUBJECTS_MATCH",
            typed_expected_value=950,
            required_subjects=subjs
        )
    )
    alt_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
            expected_authority="WORK_ITEM_AUTHORITY_V1",
            tenant_id=tenant,
            subject_set_digest=dig,
            field_path="status",
            comparator="ENUMERATED_MEMBERSHIP",
            typed_expected_value=["OPEN", "ACCEPTED"]
        )
    )
    graph = {
        "graph_revision": 1,
        "predecessor": {
            "operation_id": "op_h1", "obligation_id": ob_id,
            "participant_id": "service_host_ledger_v2", "predicate_id": "PRED_REC",
            "verifier_id": "VERIFIER_HOST_RECOVERY", "subjects": subjs, "predicate_tree": orig_tree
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
    coord.register_obligation(tenant, exec_id, ob_id, {"type": "ORIGINAL_EFFECT", "state": "CONFLICT_BLOCKED", "version": 9})
    tk = sim.create_work_item("conflict", "ops_user", dig, sim_time=35)
    signed_tk = coord.verifier_registry.sign_evidence(
        "service_work_item_v1", "key_work_item_v1",
        {**tk, "tenant_id": tenant, "subject_set_digest": dig, "observed_time": 35, "valid_until": 100}
    )
    assert coord.verify_and_qualify_repair(
        tenant, exec_id, "edge_pending", "DEP_STAT", ob_id, "ALT_TK",
        "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree,
        signed_tk, {"subjects": subjs, "subject_set_digest": dig}, valid_until=100
    )["success"]
    return tk, orig_tree, dig


class TestDurableConcurrency(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "durable_rollback.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_actual_process_restart_recovery_from_disk(self):
        sim = SimulatorGroundTruth()
        tenant, exec_id = "tenant_mkt", "exec_restart_01"
        pay_id, occ_id = "pay_tx_901", "occ_ref_restart_01"

        storage_1 = SQLiteStorageEngine(self.db_path)
        coord_1 = CoordinatorLedger(storage_engine=storage_1)
        coord_1.exposure_manager.initialize_account(pay_id, 400, "USD", tenant_id=tenant)
        coord_1.sim_time = 1
        ref_params = {"payment_id": pay_id, "amount": 400, "currency": "USD", "idempotency_key": "idemp_durable_1"}
        t1 = coord_1.issue_authorization_token(tenant, exec_id, occ_id, "processor_pay_v1", "refund", ref_params, token_id="T_WORKER1_INITIAL", expiry=100)

        g1_res = coord_1.gateway.authorize(tenant, exec_id, t1, occ_id, "processor_pay_v1", "refund", ref_params, "PARTICIPANT_GUARDED", 100)
        self.assertTrue(g1_res["success"])
        self.assertEqual(g1_res["status"], "NEW_CREATED")

        storage_1.close()
        del coord_1
        del storage_1

        storage_2 = SQLiteStorageEngine(self.db_path)
        coord_2 = CoordinatorLedger(storage_engine=storage_2)
        coord_2.sim_time = 55

        t_fresh = coord_2.issue_authorization_token(tenant, exec_id, occ_id, "processor_pay_v1", "refund", ref_params, token_id="T_WORKER2_FRESH", expiry=100)
        reauth = coord_2.gateway.authorize(tenant, exec_id, t_fresh, occ_id, "processor_pay_v1", "refund", ref_params, "PARTICIPANT_GUARDED", 100)
        self.assertTrue(reauth["success"])
        self.assertEqual(reauth["status"], "EXISTING_REUSED")

        claim_res = coord_2.gate2_claim(tenant, exec_id, occ_id)
        self.assertTrue(claim_res["success"])
        self.assertEqual(claim_res["outbox_record"]["dispatch_state"], "CLAIMED")

        gw_res = coord_2.gateway.submit_claimed_outbox_record(tenant, exec_id, occ_id, sim)
        self.assertTrue(gw_res["success"])

        self.assertEqual(sim.payments[pay_id]["refunded_amount"], 400)
        self.assertEqual(len(sim.processor_idempotency_cache), 1)
        storage_2.close()

    def test_concurrent_claimants_single_winner(self):
        """Two concurrent workers race on Gate 2 WITHOUT any external lock: SQLite guarantees single winner."""
        sim = SimulatorGroundTruth()
        storage_init = SQLiteStorageEngine(self.db_path)
        coord_init = CoordinatorLedger(storage_engine=storage_init)
        tenant, exec_id = "tenant_mkt", "exec_concurrent_01"
        occ_id = "occ_claim_race_01"
        coord_init.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id=tenant)

        params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_race_1"}
        t0 = coord_init.issue_authorization_token(tenant, exec_id, occ_id, "processor_pay_v1", "refund", params, token_id="T_RACE_INIT", expiry=100)
        assert coord_init.gateway.authorize(tenant, exec_id, t0, occ_id, "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", 100)["success"]
        storage_init.close()

        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def worker_claim(worker_id: str):
            storage = SQLiteStorageEngine(self.db_path)
            coord = CoordinatorLedger(storage_engine=storage)
            coord.sim_time = 10
            barrier.wait()
            # NO external lock around gate2_claim: SQLite BEGIN IMMEDIATE provides atomicity!
            res = coord.gate2_claim(tenant, exec_id, occ_id)
            if res["success"]:
                coord.gateway.submit_claimed_outbox_record(tenant, exec_id, occ_id, sim)
            with results_lock:
                results.append((worker_id, res))
            storage.close()

        th1 = threading.Thread(target=worker_claim, args=("Worker-A",))
        th2 = threading.Thread(target=worker_claim, args=("Worker-B",))
        th1.start()
        th2.start()
        th1.join()
        th2.join()

        successes = [r for r in results if r[1]["success"]]
        failures = [r for r in results if not r[1]["success"]]

        self.assertEqual(len(successes), 1, "Exactly one claimant must win Gate 2")
        self.assertEqual(len(failures), 1, "Exactly one claimant must be rejected")
        self.assertEqual(failures[0][1]["error"], "ROW_NOT_UNCLAIMED")
        self.assertEqual(sim.payments["pay_tx_901"]["refunded_amount"], 400)

    def test_resolution_before_claim_ordering(self):
        sim = SimulatorGroundTruth()
        storage = SQLiteStorageEngine(self.db_path)
        coord = CoordinatorLedger(storage_engine=storage)
        tenant, exec_id = "tenant_mkt", "exec_race_ord_A"
        occ_id = "occ_pending_ord_A"

        coord.sim_time = 35
        tk, orig_tree, dig = _compile_and_qualify_pending(coord, sim, tenant, exec_id)

        coord.sim_time = 40
        p_params = {
            "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
            "status_code": "RECOVERY_INVESTIGATION_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "ops_user"
        }
        t1 = coord.issue_authorization_token(tenant, exec_id, occ_id, "service_notification_v1", "notify", p_params, required_edge_id="edge_pending", blocking_obligation_id="HOST_RECOVERY_OB", expiry=100, recipient="host@example.com")
        self.assertTrue(coord.gateway.authorize(tenant, exec_id, t1, occ_id, "service_notification_v1", "notify", p_params, "DISPATCH_GUARDED", 100, required_edge_id="edge_pending", blocking_obligation_id="HOST_RECOVERY_OB")["success"])

        coord.sim_time = 45
        res_ev = coord.verifier_registry.sign_evidence(
            "service_host_ledger_v2", "key_host_ledger_v2",
            {"evidence_id": "ev_ord_A", "tenant_id": tenant, "subject_set_digest": dig, "resource_version": 10,
             "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
             "observed_time": 45, "valid_until": 200}
        )
        self.assertTrue(coord.resolve_original_obligation(tenant, exec_id, "HOST_RECOVERY_OB", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree, res_ev)["success"])

        coord.sim_time = 50
        claim_res = coord.gate2_claim(tenant, exec_id, occ_id)
        self.assertFalse(claim_res["success"])
        self.assertEqual(claim_res["state"], "STALE_BLOCKED")
        self.assertIn(claim_res["error"], ("REVISION_GUARD_FAILED", "OBLIGATION_STATE_CHANGED_STALE_BLOCKED"))
        self.assertEqual(len(sim.delivered_notifications), 0)
        storage.close()

    def test_claim_before_resolution_ordering(self):
        sim = SimulatorGroundTruth()
        storage = SQLiteStorageEngine(self.db_path)
        coord = CoordinatorLedger(storage_engine=storage)
        tenant, exec_id = "tenant_mkt", "exec_race_ord_B"
        occ_id = "occ_pending_ord_B"

        coord.sim_time = 35
        tk, orig_tree, dig = _compile_and_qualify_pending(coord, sim, tenant, exec_id)

        coord.sim_time = 40
        p_params = {
            "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
            "status_code": "RECOVERY_INVESTIGATION_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "ops_user"
        }
        t1 = coord.issue_authorization_token(tenant, exec_id, occ_id, "service_notification_v1", "notify", p_params, required_edge_id="edge_pending", blocking_obligation_id="HOST_RECOVERY_OB", expiry=100, recipient="host@example.com")
        self.assertTrue(coord.gateway.authorize(tenant, exec_id, t1, occ_id, "service_notification_v1", "notify", p_params, "DISPATCH_GUARDED", 100, required_edge_id="edge_pending", blocking_obligation_id="HOST_RECOVERY_OB", recipient="host@example.com")["success"])

        coord.sim_time = 42
        claim_res = coord.gate2_claim(tenant, exec_id, occ_id)
        self.assertTrue(claim_res["success"])
        self.assertEqual(claim_res["outbox_record"]["dispatch_state"], "CLAIMED")
        self.assertTrue(coord.gateway.submit_claimed_outbox_record(tenant, exec_id, occ_id, sim)["success"])

        coord.sim_time = 45
        res_ev = coord.verifier_registry.sign_evidence(
            "service_host_ledger_v2", "key_host_ledger_v2",
            {"evidence_id": "ev_ord_B", "tenant_id": tenant, "subject_set_digest": dig, "resource_version": 10,
             "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
             "observed_time": 45, "valid_until": 200}
        )
        self.assertTrue(coord.resolve_original_obligation(tenant, exec_id, "HOST_RECOVERY_OB", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree, res_ev)["success"])

        self.assertEqual(len(sim.delivered_notifications), 1)
        storage.close()

    def test_missing_template_fails_closed(self):
        coord = CoordinatorLedger()
        params = {"random_key": "some_value", "freeform": "unregulated text"}
        t = coord.issue_authorization_token("t1", "e1", "occ_no_tpl", "service_notification_v1", "notify", params, expiry=100)

        res = coord.gateway.authorize("t1", "e1", t, "occ_no_tpl", "service_notification_v1", "notify", params)
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "MISSING_OR_UNKNOWN_TEMPLATE")

    def test_missing_obligation_record_fails_closed(self):
        coord = CoordinatorLedger()
        comp_params = {"template_id": "TPL_COMPLETION_NOTICE_V1", "case_id": "case_101", "status": "COMPLETED"}
        t = coord.issue_authorization_token("t1", "e1", "occ_missing_ob", "service_notification_v1", "send_completion_notification", comp_params, blocking_obligation_id="NON_EXISTENT_OBLIGATION_999", expiry=100)

        res = coord.gateway.authorize(
            "t1", "e1", t, "occ_missing_ob", "service_notification_v1", "send_completion_notification",
            comp_params, blocking_obligation_id="NON_EXISTENT_OBLIGATION_999"
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED")

    def test_gate2_completion_invalidated_if_obligation_reopened(self):
        coord = CoordinatorLedger()
        subjs, _, dig = compute_subject_set_digest(["host_acc_42"])
        orig_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id="VERIFIER_HOST_RECOVERY", expected_authority="HOST_LEDGER_VERSION_AUTHORITY_V2",
                tenant_id="t1", subject_set_digest=dig, field_path="restored_balance",
                comparator="ALL_SUBJECTS_MATCH", typed_expected_value=950, required_subjects=subjs
            )
        )
        coord.register_obligation("t1", "e1", "WORKFLOW_OB_1", {"state": "OPEN", "subject_set_digest": dig})
        res_ev = coord.verifier_registry.sign_evidence(
            "service_host_ledger_v2", "key_host_ledger_v2",
            {"evidence_id": "ev_wf_1", "tenant_id": "t1", "subject_set_digest": dig, "resource_version": 10,
             "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
             "observed_time": 1, "valid_until": 200}
        )
        self.assertTrue(coord.resolve_original_obligation("t1", "e1", "WORKFLOW_OB_1", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree, res_ev)["success"])

        comp_params = {"template_id": "TPL_COMPLETION_NOTICE_V1", "case_id": "case_102", "status": "COMPLETED"}
        t = coord.issue_authorization_token("t1", "e1", "occ_comp_guard", "service_notification_v1", "send_completion_notification", comp_params, blocking_obligation_id="WORKFLOW_OB_1", expiry=100)
        g1 = coord.gateway.authorize("t1", "e1", t, "occ_comp_guard", "service_notification_v1", "send_completion_notification", comp_params, blocking_obligation_id="WORKFLOW_OB_1")
        self.assertTrue(g1["success"])

        # Reopen obligation directly in SQLite (even without auth_revision bump, Gate 2 must catch it!)
        coord.storage_engine.persist_obligation("t1", "e1", "WORKFLOW_OB_1", "ORIGINAL_EFFECT", {}, "WORKFLOW_OB_1", "OPEN", "VERIFIER_HOST_RECOVERY", "COORDINATOR", 3, 5)

        g2 = coord.gate2_claim("t1", "e1", "occ_comp_guard")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["error"], "COMPLETION_INVALIDATED_BEFORE_CLAIM")
        self.assertEqual(g2["state"], "STALE_BLOCKED")


if __name__ == "__main__":
    unittest.main()
