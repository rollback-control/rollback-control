"""
Regression tests for independent Patent R7 validation findings P1–P11:
- P1: resolve_original_obligation enforces compiled resolution_verifier, proves_original_effect,
      subject_set_digest, and compiled predicate tree (Claims 1(b), 13, 14).
- P2: verify_and_qualify_repair enforces compiled AlternativeRecord verifier, repair participant,
      and compiled predicate tree across restarts (Claim 1(b)).
- P3: Compiled dependency obligation constraints (operation/template/status) survive coordinator
      restart in both Gate 1 and evaluate_continuation_permissions (Claims 1(d), 2).
- P4: Non-notification, non-refund successors enforce blocking_obligation_id at Gate 1 and Gate 2
      when no alternative satisfaction link is provided (Claims 1(d), 1(f), 1(g)).
- P5: Notification recipient is cryptographically bound into the authorization token digest and
      cannot be substituted at Gate 1 (Claims 1(e), 3).
- P6: dispatch_automatic_retry passes participant_enforced_deadline through PaymentProcessorAdapter,
      rechecks execution/registry revisions and dispatch_deadline, and enforces strict retention
      endpoint when includes_retention_endpoint is False (Claim 11).
- P7: Execution-scoped revisions (auth_revision, evidence_revision, graph_revision, owner_epoch)
      are isolated per (tenant_id, execution_id) in `executions` and checked at Gate 1 & Gate 2
      independently of shared `registry_state` epochs (Claims 1(f), 1(g), 6, 18).
- P8: Credit exposure enforces tenant/currency/destination scope, evidence_lots enforce monotonic
      source_sequence ordering and reversal auth_revision bump, and increased lot allocations are
      transactionally bounded; issuer-posting supports expected credit_effect_id/route (Claims 14, 18).
- P9: WorkItemAdapter, HostLedgerAdapter (conditional_update + inverse_update), and bound simulator
      enforce gateway credentials & committed outbox records; execute_conditional_compensation records
      INVERSE_PENDING before send and INVERSE_UNKNOWN on 504/timeout without erasing EFFECT_CONFIRMED;
      inverse_plans table has DB-level immutability trigger (Claims 10, 12, 16, 17).
- P10: Manifest identity_and_scope_binding fields are strictly enforced in verify_evidence (Claim 5).
- P11: submit_claimed_outbox_record rejects CLAIMED rows whose outcome_state is UNKNOWN (Claims 1(g), 20).
"""

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from rollback_control.adapters.host_ledger import HostLedgerAdapter
from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
from rollback_control.adapters.work_item import WorkItemAdapter
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import RecoveryState, RemoteEffectState
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


def _build_reassignment_workflow(tenant: str, resources: list[str]):
    sorted_s, _, dig = compute_subject_set_digest(resources)
    orig_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            verifier_id="VERIFIER_RESOURCE_REASSIGNMENT",
            expected_authority="NATIVE_FENCE_AUTHORITY_V1",
            tenant_id=tenant,
            subject_set_digest=dig,
            field_path="owner",
            comparator="ALL_SUBJECTS_MATCH",
            typed_expected_value="dest_q7",
            required_subjects=sorted_s,
        ),
    )
    alt_tree = PredicateNode(
        operator="AND",
        children=[
            PredicateNode(
                operator="LEAF",
                leaf=PredicateLeaf(
                    "VERIFIER_WORK_ITEM_HANDOFF",
                    "WORK_ITEM_AUTHORITY_V1",
                    tenant,
                    dig,
                    "assigned_owner",
                    "TYPED_EQUALITY",
                    "q7_owner",
                ),
            ),
            PredicateNode(
                operator="LEAF",
                leaf=PredicateLeaf(
                    "VERIFIER_WORK_ITEM_HANDOFF",
                    "WORK_ITEM_AUTHORITY_V1",
                    tenant,
                    dig,
                    "status",
                    "ENUMERATED_MEMBERSHIP",
                    ["OPEN", "ACCEPTED"],
                ),
            ),
        ],
    )
    graph = {
        "graph_revision": 1,
        "manifest_revision": 1,
        "predecessor": {
            "operation_id": "op_reassign",
            "obligation_id": "ORIG_REASSIGN",
            "obligation_type": "ORIGINAL_EFFECT",
            "participant_id": "service_native_fenced_v1",
            "predicate_id": "PRED_REASSIGN",
            "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT",
            "subjects": sorted_s,
            "requires_temporal_closure": True,
            "predicate_tree": orig_tree,
        },
        "successors": [
            {
                "successor_id": "s_status",
                "obligation_id": "DEP_STATUS",
                "participant_id": "service_notification_v1",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_WI"],
                "required_operation": "notify",
                "required_template_id": "TPL_REASSIGNMENT_PENDING_V1",
                "required_status_code": "REASSIGNMENT_PENDING",
            },
            {
                "successor_id": "s_comp",
                "obligation_id": "DEP_COMP",
                "participant_id": "service_notification_v1",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": [],
                "required_operation": "send_completion_notification",
                "required_template_id": "TPL_COMPLETION_NOTICE_V1",
                "required_status_code": "COMPLETED",
            },
        ],
    }
    policy = {
        "policy_revision": 1,
        "alternatives": [
            {
                "alternative_id": "ALT_WI",
                "obligation_id": "DEP_STATUS",
                "repair_route": "create_ticket",
                "repair_participant_id": "service_work_item_v1",
                "alternative_predicate_id": "PRED_WI",
                "subject_scope": {"subjects": sorted_s, "subject_set_digest": dig},
                "action_scope": {"successor_id": "s_status", "template_id": "TPL_REASSIGNMENT_PENDING_V1"},
                "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
                "residual_obligation_rule": "RETAIN_OPEN",
                "predicate_tree": alt_tree,
            }
        ],
    }
    return graph, policy, orig_tree, alt_tree, sorted_s, dig


class TestPatentClaimsR7RemediationP1ToP11(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "p1_p11.db")
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)
        self.sim = SimulatorGroundTruth()

    def tearDown(self):
        self.storage.close()
        with contextlib.suppress(PermissionError):
            self.tmp.cleanup()

    def _create_ticket_via_gateway(self, tenant: str, exec_id: str, occ: str, issue_ref: str, owner: str, dig: str):
        params = {"issue_ref": issue_ref, "assigned_owner": owner, "subject_digest": dig}
        tok = self.coord.issue_authorization_token(
            tenant, exec_id, occ, "service_work_item_v1", "create_ticket", params, expiry=100
        )
        self.assertTrue(
            self.coord.gateway.authorize(
                tenant, exec_id, tok, occ, "service_work_item_v1", "create_ticket", params, "DISPATCH_GUARDED", 100
            )["success"]
        )
        self.assertTrue(self.coord.gate2_claim(tenant, exec_id, occ)["success"])
        sub = self.coord.gateway.submit_claimed_outbox_record(tenant, exec_id, occ, self.sim)
        self.assertTrue(sub["success"])
        return sub["delivery_result"]

    # ---- P1
    def test_p1_resolve_original_obligation_rejects_wrong_verifier_proves_original_false_and_wrong_predicate(self):
        g, p, orig_tree, _, sorted_s, dig = _build_reassignment_workflow("t1", ["r1", "r2"])
        self.assertTrue(self.coord.compile_workflow("t1", "e1", g, p).success)

        # 1. Wrong verifier (processor status with proves_original_effect=False) rejected
        _, _, other_dig = compute_subject_set_digest(["pay_1"])
        proc_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_PROCESSOR_REFUND_STATUS", "PAYMENT_PROCESSOR_AUTHORITY_V1", "t1", other_dig,
                "status", "TYPED_EQUALITY", "SUCCEEDED"
            ),
        )
        proc_ev = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1", "key_processor_pay_v1",
            {
                "tenant_id": "t1", "payment_id": "pay_1", "amount": 400, "currency": "USD",
                "idempotency_key": "k1", "subject_set_digest": other_dig, "status": "SUCCEEDED",
                "closure_data": {"participant_deadline_closed": True}, "observed_time": 1, "valid_until": 100,
            },
        )
        res = self.coord.resolve_original_obligation(
            "t1", "e1", "ORIG_REASSIGN", "processor_pay_v1", "VERIFIER_PROCESSOR_REFUND_STATUS", proc_tree, proc_ev
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "RESOLUTION_VERIFIER_MISMATCH")
        self.assertEqual(self.storage.get_obligation("t1", "e1", "ORIG_REASSIGN")["state"], "OPEN")

        # 2. Even on an uncompiled obligation (VERIFIER_DEFAULT), proves_original_effect=False verifier is rejected
        self.coord.register_obligation("t1", "e1", "CUST_CREDIT_OB", {"type": "CUSTOMER_CREDIT", "state": "OPEN"})
        res_uncomp = self.coord.resolve_original_obligation(
            "t1", "e1", "CUST_CREDIT_OB", "processor_pay_v1", "VERIFIER_PROCESSOR_REFUND_STATUS", proc_tree, proc_ev
        )
        self.assertFalse(res_uncomp["success"])
        self.assertIn("VERIFIER_CANNOT_PROVE_ORIGINAL_EFFECT", res_uncomp.get("details", ""))

        # 3. Caller-weakened predicate tree for the right verifier is rejected
        weak_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_RESOURCE_REASSIGNMENT", "NATIVE_FENCE_AUTHORITY_V1", "t1", dig,
                "owner", "TYPED_EQUALITY", "dest_q7"
            ),
        )
        ev_good = self.coord.verifier_registry.sign_evidence(
            "service_native_fenced_v1", "key_native_fenced_v1",
            {
                "tenant_id": "t1", "subject_set_digest": dig, "owner_epoch": 1, "owner": "dest_q7",
                "subjects": {r: {"owner": "dest_q7"} for r in sorted_s},
                "closure_data": {"native_rejection_tombstone": True}, "observed_time": 2, "valid_until": 100,
            },
        )
        res_weak = self.coord.resolve_original_obligation(
            "t1", "e1", "ORIG_REASSIGN", "service_native_fenced_v1", "VERIFIER_RESOURCE_REASSIGNMENT", weak_tree, ev_good
        )
        self.assertFalse(res_weak["success"])
        self.assertEqual(res_weak["error"], "RESOLUTION_PREDICATE_MISMATCH")

        # 4. Exact compiled verifier + predicate + temporal closure succeeds
        res_ok = self.coord.resolve_original_obligation(
            "t1", "e1", "ORIG_REASSIGN", "service_native_fenced_v1", "VERIFIER_RESOURCE_REASSIGNMENT", orig_tree, ev_good
        )
        self.assertTrue(res_ok["success"])
        self.assertEqual(self.storage.get_obligation("t1", "e1", "ORIG_REASSIGN")["state"], "RESOLVED")

    # ---- P2
    def test_p2_verify_and_qualify_repair_enforces_compiled_alternative_verifier_and_predicate_across_restart(self):
        g, p, _, alt_tree, sorted_s, dig = _build_reassignment_workflow("t1", ["r1", "r2"])
        self.assertTrue(self.coord.compile_workflow("t1", "e1", g, p).success)

        # Restart coordinator so in-memory self.alternatives is empty
        self.storage.close()
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)
        self.coord.sim_time = 10

        # Wrong verifier rejected
        weak_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_NOTIFICATION_RECEIPT", "NOTIFICATION_DELIVERY_GATEWAY_V1", "t1", dig,
                "anything", "TYPED_EQUALITY", "yes"
            ),
        )
        wrong_ev = self.coord.verifier_registry.sign_evidence(
            "service_notification_v1", "key_notification_v1",
            {
                "tenant_id": "t1", "occurrence_id": "o1", "template_id": "T1",
                "subject_set_digest": dig, "anything": "yes", "observed_time": 10, "valid_until": 100,
            },
        )
        bad_ver = self.coord.verify_and_qualify_repair(
            "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
            "service_notification_v1", "VERIFIER_NOTIFICATION_RECEIPT", weak_tree, wrong_ev,
            {"subjects": sorted_s, "subject_set_digest": dig}, "occ_1", 100
        )
        self.assertFalse(bad_ver["success"])
        self.assertEqual(bad_ver["error"], "ALTERNATIVE_VERIFIER_MISMATCH")

        # Right verifier but weakened predicate tree rejected
        tk = self._create_ticket_via_gateway("t1", "e1", "occ_wi_p2", "fail", "q7_owner", dig)
        ev_tk = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {**tk, "tenant_id": "t1", "subject_set_digest": dig, "observed_time": 10, "valid_until": 90},
        )
        weak_wi_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_WORK_ITEM_HANDOFF", "WORK_ITEM_AUTHORITY_V1", "t1", dig,
                "status", "TYPED_EQUALITY", "OPEN"
            ),
        )
        bad_pred = self.coord.verify_and_qualify_repair(
            "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
            "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", weak_wi_tree, ev_tk,
            {"subjects": sorted_s, "subject_set_digest": dig}, "occ_1", 90
        )
        self.assertFalse(bad_pred["success"])
        self.assertEqual(bad_pred["error"], "ALTERNATIVE_PREDICATE_MISMATCH")

        # Exact compiled alternative verifier + predicate succeeds even after restart
        ok = self.coord.verify_and_qualify_repair(
            "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
            "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev_tk,
            {"subjects": sorted_s, "subject_set_digest": dig}, "occ_1", 90
        )
        self.assertTrue(ok["success"])

    # ---- P3
    def test_p3_compiled_dependency_constraints_persist_and_enforce_after_restart(self):
        g, p, _, alt_tree, sorted_s, dig = _build_reassignment_workflow("t1", ["r1", "r2"])
        self.assertTrue(self.coord.compile_workflow("t1", "e1", g, p).success)
        self.coord.sim_time = 10
        tk = self._create_ticket_via_gateway("t1", "e1", "occ_wi_p3", "fail", "q7_owner", dig)
        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {**tk, "tenant_id": "t1", "subject_set_digest": dig, "observed_time": 10, "valid_until": 90},
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
                "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": sorted_s, "subject_set_digest": dig}, "occ_1", 90
            )["success"]
        )

        # Restart coordinator
        self.storage.close()
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)
        self.coord.sim_time = 12

        perms = self.coord.evaluate_continuation_permissions("t1", "e1", "edge_1", "ORIG_REASSIGN")
        self.assertEqual(perms["first_successor_constraints"]["required_template_id"], "TPL_REASSIGNMENT_PENDING_V1")
        self.assertEqual(perms["first_successor_constraints"]["required_status_code"], "REASSIGNMENT_PENDING")

        wrong_tpl = {
            "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
            "status_code": "RECOVERY_INVESTIGATION_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "q7_owner",
        }
        tok = self.coord.issue_authorization_token(
            "t1", "e1", "occ_wrong", "service_notification_v1", "notify", wrong_tpl,
            required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN"
        )
        res = self.coord.gateway.authorize(
            "t1", "e1", tok, "occ_wrong", "service_notification_v1", "notify", wrong_tpl,
            "DISPATCH_GUARDED", 80, required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN"
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "COMPILED_TEMPLATE_CONSTRAINT_MISMATCH")

    # ---- P4
    def test_p4_non_notification_successor_blocked_at_gate1_and_gate2_by_unresolved_original_obligation(self):
        self.coord.register_obligation("t1", "e1", "ORIG_OPEN", {"type": "ORIGINAL_EFFECT", "state": "OPEN"})
        host_params = {"host_id": "host_acc_42", "if_match_version": 7, "delta": 10}
        tok = self.coord.issue_authorization_token(
            "t1", "e1", "occ_host_2nd", "service_host_ledger_v2", "conditional_update",
            host_params, blocking_obligation_id="ORIG_OPEN", expiry=100
        )
        g1 = self.coord.gateway.authorize(
            "t1", "e1", tok, "occ_host_2nd", "service_host_ledger_v2", "conditional_update",
            host_params, "PARTICIPANT_GUARDED", deadline=100, blocking_obligation_id="ORIG_OPEN"
        )
        self.assertFalse(g1["success"])
        self.assertEqual(g1["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")

        # Resolve obligation -> Gate 1 admits -> reopen directly in DB -> Gate 2 blocks!
        _, _, dig = compute_subject_set_digest(["host_acc_42"])
        self.coord.register_obligation("t1", "e1", "ORIG_OPEN", {"type": "ORIGINAL_EFFECT", "state": "OPEN", "subject_set_digest": dig})
        tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_HOST_RECOVERY", "HOST_LEDGER_VERSION_AUTHORITY_V2", "t1", dig,
                "restored_balance", "ALL_SUBJECTS_MATCH", 1000, required_subjects=["host_acc_42"]
            ),
        )
        ev = self.coord.verifier_registry.sign_evidence(
            "service_host_ledger_v2", "key_host_ledger_v2",
            {
                "tenant_id": "t1", "subject_set_digest": dig, "resource_version": 8,
                "subjects": {"host_acc_42": {"restored_balance": 1000}},
                "closure_data": {"if_match_version_verified": True}, "observed_time": 1, "valid_until": 100,
            },
        )
        self.assertTrue(
            self.coord.resolve_original_obligation(
                "t1", "e1", "ORIG_OPEN", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", tree, ev
            )["success"]
        )
        tok2 = self.coord.issue_authorization_token(
            "t1", "e1", "occ_host_2nd_ok", "service_host_ledger_v2", "conditional_update",
            host_params, blocking_obligation_id="ORIG_OPEN", expiry=100
        )
        self.assertTrue(
            self.coord.gateway.authorize(
                "t1", "e1", tok2, "occ_host_2nd_ok", "service_host_ledger_v2", "conditional_update",
                host_params, "PARTICIPANT_GUARDED", deadline=100, blocking_obligation_id="ORIG_OPEN"
            )["success"]
        )
        # Reopen in DB without bumping auth_rev: Gate 2 MUST still block!
        self.storage.persist_obligation(
            "t1", "e1", "ORIG_OPEN", "ORIGINAL_EFFECT", {}, "ORIG_OPEN", "OPEN", "VERIFIER_HOST_RECOVERY", "COORDINATOR", 5, 2
        )
        g2 = self.coord.gate2_claim("t1", "e1", "occ_host_2nd_ok")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")
        self.assertEqual(g2["state"], "STALE_BLOCKED")

    # ---- P5
    def test_p5_notification_recipient_bound_in_token_cannot_be_overridden_at_gate1(self):
        g, p, _, alt_tree, sorted_s, dig = _build_reassignment_workflow("t1", ["r1"])
        self.assertTrue(self.coord.compile_workflow("t1", "e1", g, p).success)
        self.coord.sim_time = 10
        tk = self._create_ticket_via_gateway("t1", "e1", "occ_wi_p5", "fail", "q7_owner", dig)
        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {**tk, "tenant_id": "t1", "subject_set_digest": dig, "observed_time": 10, "valid_until": 90},
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
                "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": sorted_s, "subject_set_digest": dig}, "occ_p5", 90
            )["success"]
        )
        np = {
            "template_id": "TPL_REASSIGNMENT_PENDING_V1",
            "status_code": "REASSIGNMENT_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "q7_owner",
        }
        tok = self.coord.issue_authorization_token(
            "t1", "e1", "occ_p5", "service_notification_v1", "notify", np,
            required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN", expiry=90,
            recipient="ops@example.com",
        )
        self.assertEqual(tok["recipient"], "ops@example.com")
        # Override at Gate 1 rejected
        g1_bad = self.coord.gateway.authorize(
            "t1", "e1", tok, "occ_p5", "service_notification_v1", "notify", np,
            "DISPATCH_GUARDED", 90, required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN",
            recipient="attacker@evil.com",
        )
        self.assertFalse(g1_bad["success"])
        self.assertEqual(g1_bad["error"], "TOKEN_RECIPIENT_MISMATCH")
        # Tampering with token["recipient"] rejected via canonical digest check
        tampered = dict(tok, recipient="attacker@evil.com")
        g1_tamp = self.coord.gateway.authorize(
            "t1", "e1", tampered, "occ_p5", "service_notification_v1", "notify", np,
            "DISPATCH_GUARDED", 90, required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN",
            recipient="attacker@evil.com",
        )
        self.assertFalse(g1_tamp["success"])
        self.assertEqual(g1_tamp["error"], "TOKEN_DIGEST_MISMATCH")
        # Omitting recipient at Gate 1 inherits the token-bound recipient
        g1_ok = self.coord.gateway.authorize(
            "t1", "e1", tok, "occ_p5", "service_notification_v1", "notify", np,
            "DISPATCH_GUARDED", 90, required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN",
        )
        self.assertTrue(g1_ok["success"])
        self.assertEqual(json.loads(g1_ok["outbox_record"]["rendered_bytes"])["recipient"], "ops@example.com")

    # ---- P6
    def test_p6_retry_adapter_sends_computed_deadline_checks_revisions_and_strict_endpoint(self):
        self.sim.bind_gateway(self.coord.gateway)
        self.coord.sim_time = 5
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id="t1")
        rp = {"payment_id": "pay_tx_901", "amount": 100, "currency": "USD", "idempotency_key": "k_p6"}
        tok = self.coord.issue_authorization_token("t1", "e1", "occ_r6", "processor_pay_v1", "refund", rp, expiry=200)
        self.assertTrue(
            self.coord.gateway.authorize(
                "t1", "e1", tok, "occ_r6", "processor_pay_v1", "refund", rp, "PARTICIPANT_GUARDED", deadline=200
            )["success"]
        )
        self.assertTrue(self.coord.gate2_claim("t1", "e1", "occ_r6")["success"])
        self.assertTrue(self.coord.gateway.submit_claimed_outbox_record("t1", "e1", "occ_r6", self.sim)["success"])
        self.coord.sim_time = 10
        self.coord.record_operation_timeout_unknown("t1", "e1", "occ_r6")

        seen_deadlines = []
        orig_fn = self.sim.processor_execute_refund

        def spy(*args, **kwargs):
            seen_deadlines.append(kwargs.get("acceptance_deadline"))
            return orig_fn(*args, **kwargs)

        self.sim.processor_execute_refund = spy
        ad = PaymentProcessorAdapter(self.sim, ledger=self.coord)
        self.coord.sim_time = 20
        retry = self.coord.dispatch_automatic_retry(
            "t1", "e1", "occ_r6", ad, initial_dispatch_time=5,
            remaining_delay_bound_sec=None, allow_participant_deadline=True,
        )
        self.assertTrue(retry["success"])
        self.assertEqual(retry["participant_enforced_deadline"], 65)
        self.assertEqual(seen_deadlines[-1], 65)  # Must be 65, NOT Gate 1's 200!

        # Strict endpoint: sim_time == acceptance_deadline (65) rejected by participant with 408
        self.sim.processor_execute_refund = orig_fn
        cred = self.coord.gateway._participant_credentials["processor_pay_v1"]
        at_endpoint = self.sim.processor_execute_refund(
            "pay_tx_901", "k_p6", 100, sim_time=65, acceptance_deadline=65, gateway_credential=cred
        )
        self.assertEqual(at_endpoint["status_code"], 408)

        # Revision bump blocks retry
        self.coord.auth_revision = self.coord.auth_revision + 1
        retry_blocked = self.coord.dispatch_automatic_retry(
            "t1", "e1", "occ_r6", ad, initial_dispatch_time=5,
            remaining_delay_bound_sec=None, allow_participant_deadline=True,
        )
        self.assertFalse(retry_blocked["success"])
        self.assertIn("REVISION_GUARD_CHANGED", retry_blocked["reasons"])

    # ---- P7
    def test_p7_per_execution_revisions_isolated_across_tenants_and_never_downgraded(self):
        self.coord.sim_time = 1
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id="tenant_A")
        pa = {"payment_id": "pay_tx_901", "amount": 50, "currency": "USD", "idempotency_key": "k_p7a"}
        ta = self.coord.issue_authorization_token("tenant_A", "exec_A", "occ_A", "processor_pay_v1", "refund", pa, expiry=100)
        self.assertTrue(
            self.coord.gateway.authorize(
                "tenant_A", "exec_A", ta, "occ_A", "processor_pay_v1", "refund", pa, "PARTICIPANT_GUARDED", 100
            )["success"]
        )
        # Unrelated tenant_B mutation must NOT invalidate tenant_A's unclaimed outbox row
        self.coord.register_obligation("tenant_B", "exec_B", "OB_B", {"type": "ORIGINAL_EFFECT", "state": "OPEN"})
        g2_a = self.coord.gate2_claim("tenant_A", "exec_A", "occ_A")
        self.assertTrue(g2_a["success"])

        # Advancing graph_revision on exec_A must NOT be downgraded by compiling exec_B2 at graph_revision=1
        self.storage.update_execution_revisions("tenant_A", "exec_A", sim_time=2, graph_revision=5)
        gb, pb, _, _, _, _ = _build_reassignment_workflow("tenant_B", ["rb"])
        self.assertTrue(self.coord.compile_workflow("tenant_B", "exec_B2", gb, pb).success)
        self.assertEqual(self.coord.get_execution_revisions("tenant_A", "exec_A")["graph_revision"], 5)
        self.assertEqual(self.coord.get_execution_revisions("tenant_B", "exec_B2")["graph_revision"], 1)

    # ---- P8
    def test_p8_exposure_tenant_currency_checks_lot_monotonic_ordering_and_increased_allocation(self):
        em = self.coord.exposure_manager
        em.initialize_account("pay_p8", 400, "USD", "tenant_A", "dest_A", 1)

        # Cross-tenant EUR refund against tenant_A USD account rejected
        p_eur = {"payment_id": "pay_p8", "amount": 100, "currency": "EUR", "idempotency_key": "k_eur"}
        t_eur = self.coord.issue_authorization_token("tenant_B", "exec_B", "occ_eur", "processor_pay_v1", "refund", p_eur, expiry=100)
        res_t = self.coord.gateway.authorize("tenant_B", "exec_B", t_eur, "occ_eur", "processor_pay_v1", "refund", p_eur, "PARTICIPANT_GUARDED", 100)
        self.assertFalse(res_t["success"])
        self.assertEqual(res_t["error"], "CREDIT_EXPOSURE_TENANT_MISMATCH")

        # Same tenant wrong currency rejected
        t_cur = self.coord.issue_authorization_token("tenant_A", "exec_A", "occ_cur", "processor_pay_v1", "refund", p_eur, expiry=100)
        res_c = self.coord.gateway.authorize("tenant_A", "exec_A", t_cur, "occ_cur", "processor_pay_v1", "refund", p_eur, "PARTICIPANT_GUARDED", 100)
        self.assertFalse(res_c["success"])
        self.assertEqual(res_c["error"], "CREDIT_EXPOSURE_CURRENCY_MISMATCH")

        # Monotonic source_sequence on evidence_lots: older sequence cannot regress FINAL -> PROVISIONAL
        em.register_evidence_lot("lot_seq", "tenant_A", "AUTH", "eff_seq", "USD", 400, "ev2", state="FINAL",
                                 subject_scope={"payment_id": "pay_p8"}, source_sequence=2, sim_time=10)
        em.register_evidence_lot("lot_seq", "tenant_A", "AUTH", "eff_seq", "USD", 400, "ev1", state="PROVISIONAL",
                                 subject_scope={"payment_id": "pay_p8"}, source_sequence=1, sim_time=11)
        lot_row = dict(self.storage.conn.execute("SELECT state, source_sequence FROM evidence_lots WHERE lot_id='lot_seq'").fetchone())
        self.assertEqual(lot_row["state"], "FINAL")
        self.assertEqual(lot_row["source_sequence"], 2)

        # Increased allocation on existing RESERVED allocation enforced transactionally (Claim 14)
        ok_a, _ = em.allocate_from_evidence_lot("alloc_inc", "lot_seq", "tenant_A", "exec_A", "OB", "occ_inc", 250, sim_time=12)
        self.assertTrue(ok_a)
        ok_inc1, _ = em.increase_evidence_lot_allocation("alloc_inc", 100, sim_time=13)
        self.assertTrue(ok_inc1)
        ok_inc2, reason_inc2 = em.increase_evidence_lot_allocation("alloc_inc", 100, sim_time=14)
        self.assertFalse(ok_inc2)
        self.assertEqual(reason_inc2, "EVIDENCE_LOT_CAPACITY_EXCEEDED")

        # In-order reversal advances affected execution auth_revision (Claim 18 / [0109])
        auth_before = self.coord.get_execution_revisions("tenant_A", "exec_A")["auth_revision"]
        em.register_evidence_lot("lot_seq", "tenant_A", "AUTH", "eff_seq", "USD", 400, "ev3", state="REVERSED",
                                 subject_scope={"payment_id": "pay_p8"}, source_sequence=3, sim_time=15)
        self.assertEqual(self.coord.get_execution_revisions("tenant_A", "exec_A")["auth_revision"], auth_before + 1)

        # Issuer posting enforces the required expected_credit_effect_id / expected_route
        _, _, pdig = compute_subject_set_digest(["pay_p8"])
        ev_post = self.coord.verifier_registry.sign_evidence(
            "service_issuer_posting_v1", "key_issuer_posting_v1",
            {
                "tenant_id": "tenant_A", "payment_id": "pay_p8", "subject_set_digest": pdig,
                "currency": "USD", "destination_scope": "dest_A", "amount": 400,
                "finality": "FINAL", "credit_effect_id": "eff_actual", "credit_route": "VISA_OCT",
                "closure_data": {"bank_settlement_final": True}, "observed_time": 16, "valid_until": 100,
            },
        )
        self.assertFalse(em.verify_and_record_issuer_posting("pay_p8", ev_post, 16, expected_credit_effect_id="eff_other"))
        self.assertTrue(em.verify_and_record_issuer_posting("pay_p8", ev_post, 16, expected_credit_effect_id="eff_actual", expected_route="VISA_OCT"))

    # ---- P9
    def test_p9_gateway_enforced_on_work_item_and_host_and_compensation_timeout_preserves_effect_confirmed(self):
        self.sim.bind_gateway(self.coord.gateway)
        # Direct bypasses rejected
        with self.assertRaises(PermissionError):
            self.sim.host_ledger_update("host_acc_42", 7, 150, "bypass", 1)
        with self.assertRaises(PermissionError):
            self.sim.create_work_item("bypass", "q7", "dig", 1)
        with self.assertRaises(PermissionError):
            WorkItemAdapter(self.sim, ledger=self.coord).execute(
                "create_ticket", {"issue_ref": "x", "assigned_owner": "q7", "subject_digest": "d"}, 1
            )

        # Forward host update via gateway sets EFFECT_CONFIRMED
        self.coord.sim_time = 1
        plan = self.coord.create_pre_dispatch_inverse_plan(
            "t1", "e1", "op_p9", "service_host_ledger_v2", "host_acc_42",
            7, {"balance": 1000}, "DELTA", {"delta": 150}, {"delta": -150}
        )
        # DB-level immutability trigger on inverse_plans (Claim 12)
        with self.assertRaises(sqlite3.DatabaseError):
            self.storage.conn.execute("UPDATE inverse_plans SET prestate_version = 99 WHERE plan_id = ?", (plan.plan_id,))
        self.storage.conn.rollback()

        fwd_params = {"host_id": "host_acc_42", "if_match_version": 7, "delta": 150, "description": "fwd"}
        tf = self.coord.issue_authorization_token("t1", "e1", "occ_fwd_p9", "service_host_ledger_v2", "conditional_update", fwd_params, expiry=100)
        self.assertTrue(self.coord.gateway.authorize("t1", "e1", tf, "occ_fwd_p9", "service_host_ledger_v2", "conditional_update", fwd_params, "PARTICIPANT_GUARDED", 100)["success"])
        self.assertTrue(self.coord.gate2_claim("t1", "e1", "occ_fwd_p9")["success"])
        host_ad = HostLedgerAdapter(self.sim, ledger=self.coord)
        sub_f = self.coord.gateway.submit_claimed_outbox_record("t1", "e1", "occ_fwd_p9", host_ad)
        self.assertTrue(sub_f["success"])
        self.assertEqual(self.storage.get_outbox_row("t1", "e1", "occ_fwd_p9")["remote_effect_state"], RemoteEffectState.EFFECT_CONFIRMED.value)

        fwd_ev = self.coord.record_forward_effect_evidence("t1", "e1", "op_p9", "service_host_ledger_v2", "host_acc_42", 8, plan.plan_digest)
        self.coord.register_obligation("t1", "e1", "HOST_REC_P9", {"type": "ORIGINAL_EFFECT", "state": "OPEN"})

        # Lost compensation response (504) -> INVERSE_UNKNOWN without erasing EFFECT_CONFIRMED or resolving obligation!
        class TimeoutSim:
            def host_ledger_update(self, **kwargs):
                return {"status_code": 504, "error": "GATEWAY_TIMEOUT"}

        comp_504 = self.coord.execute_conditional_compensation(
            "t1", "e1", plan.plan_id, fwd_ev["evidence_id"], "HOST_REC_P9", TimeoutSim(), forward_occurrence_id="occ_fwd_p9"
        )
        self.assertFalse(comp_504["success"])
        self.assertEqual(comp_504["error"], "COMPENSATION_OUTCOME_UNKNOWN")
        self.assertEqual(comp_504["recovery_state"], RecoveryState.INVERSE_UNKNOWN.value)
        row_after = self.storage.get_outbox_row("t1", "e1", "occ_fwd_p9")
        self.assertEqual(row_after["remote_effect_state"], RemoteEffectState.EFFECT_CONFIRMED.value)
        self.assertEqual(row_after["recovery_state"], RecoveryState.INVERSE_UNKNOWN.value)
        self.assertEqual(row_after["outcome_state"], "UNKNOWN")
        self.assertEqual(self.storage.get_obligation("t1", "e1", "HOST_REC_P9")["state"], "OPEN")

    # ---- P10
    def test_p10_manifest_identity_and_scope_binding_enforced_in_verify_evidence(self):
        _, _, d10 = compute_subject_set_digest(["r1"])
        tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                "VERIFIER_WORK_ITEM_HANDOFF", "WORK_ITEM_AUTHORITY_V1", "t1", d10, "status", "TYPED_EQUALITY", "OPEN"
            ),
        )
        ev_missing = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {"tenant_id": "t1", "subject_set_digest": d10, "status": "OPEN", "observed_time": 1, "valid_until": 100},
        )
        ok, reason = self.coord.verifier_registry.verify_evidence(
            "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", tree, ev_missing, 5
        )
        self.assertFalse(ok)
        self.assertIn("MISSING_IDENTITY_OR_SCOPE_BINDING_FIELD", reason)

    # ---- P11
    def test_p11_submit_claimed_outbox_record_rejects_claimed_occurrence_with_unknown_outcome(self):
        self.sim.bind_gateway(self.coord.gateway)
        g, p, _, alt_tree, sorted_s, dig = _build_reassignment_workflow("t1", ["r1"])
        self.assertTrue(self.coord.compile_workflow("t1", "e1", g, p).success)
        self.coord.sim_time = 10
        tk = self._create_ticket_via_gateway("t1", "e1", "occ_wi_p11", "fail", "q7_owner", dig)
        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {**tk, "tenant_id": "t1", "subject_set_digest": dig, "observed_time": 10, "valid_until": 90},
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                "t1", "e1", "edge_1", "DEP_STATUS", "ORIG_REASSIGN", "ALT_WI",
                "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": sorted_s, "subject_set_digest": dig}, "occ_p11", 90
            )["success"]
        )
        np = {
            "template_id": "TPL_REASSIGNMENT_PENDING_V1",
            "status_code": "REASSIGNMENT_PENDING",
            "ticket_id": tk["ticket_id"],
            "assigned_owner": "q7_owner",
        }
        tok = self.coord.issue_authorization_token(
            "t1", "e1", "occ_p11", "service_notification_v1", "notify", np,
            required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN", expiry=90
        )
        self.assertTrue(
            self.coord.gateway.authorize(
                "t1", "e1", tok, "occ_p11", "service_notification_v1", "notify", np,
                "DISPATCH_GUARDED", 90, required_edge_id="edge_1", blocking_obligation_id="ORIG_REASSIGN"
            )["success"]
        )
        self.assertTrue(self.coord.gate2_claim("t1", "e1", "occ_p11")["success"])
        self.coord.record_operation_timeout_unknown("t1", "e1", "occ_p11")
        sub = self.coord.gateway.submit_claimed_outbox_record("t1", "e1", "occ_p11", self.sim)
        self.assertFalse(sub["success"])
        self.assertEqual(sub["error"], "OUTBOX_RECORD_OUTCOME_UNKNOWN")
        self.assertEqual(len(self.sim.delivered_notifications), 0)


if __name__ == "__main__":
    unittest.main()
