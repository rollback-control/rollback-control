"""
Regression tests for the independent Patent R7 validation findings M1-M6
(recipient binding, verified-only resolution, compiled original-obligation linkage,
restart-safe token ids, authorization-revision advance on new original-effect obligations).
"""

import contextlib
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from rollback_control.core.ledger import DEFAULT_NOTIFICATION_RECIPIENT, CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

T, X = "tenant_h", "exec_h"
RES = ["res_a", "res_b"]
SORTED, _, DIG = compute_subject_set_digest(RES)
ORIG, DEP1, DEP2, ALT, EDGE, OCC = "ORIG_OB", "DEP1_OB", "DEP2_OB", "ALT_1", "edge_1", "occ_1"


def _leaf(field, comparator, value, authority="WORK_ITEM_AUTHORITY_V1", verifier="VERIFIER_WORK_ITEM_HANDOFF", **kw):
    return PredicateNode(operator="LEAF", leaf=PredicateLeaf(
        verifier_id=verifier, expected_authority=authority, tenant_id=T, subject_set_digest=DIG,
        field_path=field, comparator=comparator, typed_expected_value=value, **kw))


ALT_TREE = PredicateNode(operator="AND", children=[
    _leaf("assigned_owner", "TYPED_EQUALITY", "q7_owner"),
    _leaf("status", "ENUMERATED_MEMBERSHIP", ["OPEN", "ACCEPTED"]),
])
ORIG_TREE = _leaf("owner", "ALL_SUBJECTS_MATCH", "dest", authority="NATIVE_FENCE_AUTHORITY_V1",
                  verifier="VERIFIER_RESOURCE_REASSIGNMENT", required_subjects=SORTED)

GRAPH = {
    "graph_revision": 1, "manifest_revision": 1,
    "predecessor": {
        "operation_id": "op_reassign", "obligation_id": ORIG, "obligation_type": "ORIGINAL_EFFECT",
        "participant_id": "service_native_fenced_v1", "predicate_id": "PRED_ALL",
        "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT", "subjects": SORTED,
        "requires_temporal_closure": True, "predicate_tree": ORIG_TREE,
    },
    "successors": [
        {"successor_id": "s1", "obligation_id": DEP1, "participant_id": "service_notification_v1",
         "validity_mode": "DISPATCH_GUARDED", "accepted_alternatives": [ALT], "required_operation": "notify",
         "required_template_id": "TPL_REASSIGNMENT_PENDING_V1", "required_status_code": "REASSIGNMENT_PENDING"},
        {"successor_id": "s2", "obligation_id": DEP2, "participant_id": "service_notification_v1",
         "validity_mode": "DISPATCH_GUARDED", "accepted_alternatives": [],
         "required_operation": "send_completion_notification", "required_template_id": "TPL_COMPLETION_NOTICE_V1",
         "required_status_code": "COMPLETED"},
    ],
}
POLICY = {"policy_revision": 1, "alternatives": [{
    "alternative_id": ALT, "obligation_id": DEP1, "repair_route": "create_ticket",
    "repair_participant_id": "service_work_item_v1", "alternative_predicate_id": "PRED_WI",
    "subject_scope": {"subjects": SORTED, "subject_set_digest": DIG}, "action_scope": {"successor_id": "s1"},
    "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF", "residual_obligation_rule": "RETAIN_OPEN",
    "predicate_tree": ALT_TREE}]}


GRAPH_FOR_OCC = {
    "graph_revision": 1, "manifest_revision": 1,
    "predecessor": {
        "operation_id": "op_p", "obligation_id": "ORIG_O", "obligation_type": "ORIGINAL_EFFECT",
        "participant_id": "service_native_fenced_v1", "predicate_id": "PRED_O",
        "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT", "subjects": ["res_a"], "requires_temporal_closure": True},
    "successors": [
        {"successor_id": "succ_1", "obligation_id": "D1", "participant_id": "service_notification_v1",
         "validity_mode": "DISPATCH_GUARDED", "accepted_alternatives": []},
        {"successor_id": "succ_2", "obligation_id": "D2", "participant_id": "service_notification_v1",
         "validity_mode": "DISPATCH_GUARDED", "accepted_alternatives": []}],
}
POLICY_FOR_OCC = {"policy_revision": 1, "alternatives": []}


class TestR7ValidationFindings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "h.db")
        self.st = SQLiteStorageEngine(self.db)
        self.c = CoordinatorLedger(storage_engine=self.st)
        self.sim = SimulatorGroundTruth()
        self.assertTrue(self.c.compile_workflow(T, X, GRAPH, POLICY).success)
        self.c.sim_time = 10
        self.ticket = self.sim.create_work_item("fail", "q7_owner", DIG, sim_time=10)
        self.params = {"template_id": "TPL_REASSIGNMENT_PENDING_V1", "status_code": "REASSIGNMENT_PENDING",
                       "ticket_id": self.ticket["ticket_id"], "assigned_owner": "q7_owner"}

    def tearDown(self):
        self.st.close()
        with contextlib.suppress(PermissionError):
            self.tmp.cleanup()  # Windows: file handle released by GC

    # ---- helpers
    def _evidence(self):
        return self.c.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {**self.ticket, "tenant_id": T, "subject_set_digest": DIG, "observed_time": 10, "valid_until": 90})

    def _qualify(self, **over):
        args = {
            "tenant_id": T, "exec_id": X, "edge_id": EDGE, "first_dependency_obligation_id": DEP1, "original_obligation_id": ORIG,
            "alternative_id": ALT, "repair_participant_id": "service_work_item_v1", "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
            "predicate_tree": ALT_TREE, "repair_evidence": self._evidence(),
            "subject_scope": {"subjects": SORTED, "subject_set_digest": DIG}, "successor_occurrence_id": OCC, "valid_until": 90,
        }
        args.update(over)
        return self.c.verify_and_qualify_repair(**args)

    def _g1(self, token=None, **kw):
        tok = token or self.c.issue_authorization_token(
            T, X, OCC, "service_notification_v1", "notify", self.params,
            required_edge_id=EDGE, blocking_obligation_id=ORIG, recipient=kw.get("recipient"))
        return self.c.gateway.authorize(
            T, X, tok, OCC, "service_notification_v1", "notify", self.params, "DISPATCH_GUARDED", deadline=80,
            required_edge_id=EDGE, blocking_obligation_id=ORIG, **kw)

    # ---- M1
    def test_m1_recipient_is_bound_in_stored_bytes_and_caller_override_rejected(self):
        self.assertTrue(self._qualify()["success"])
        self.assertTrue(self._g1(recipient="ops@example.com")["success"])
        self.assertTrue(self.c.gate2_claim(T, X, OCC)["success"])
        res = self.c.gateway.submit_claimed_outbox_record(T, X, OCC, self.sim, recipient="attacker@evil.com")
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "RECIPIENT_MISMATCH_WITH_STORED_BYTES")
        self.assertEqual(self.sim.delivered_notifications, [])
        # row must still be dispatchable: rejection happens before DISPATCHED_PENDING
        self.assertEqual(self.st.get_outbox_row(T, X, OCC)["dispatch_state"], "CLAIMED")
        ok = self.c.gateway.submit_claimed_outbox_record(T, X, OCC, self.sim)
        self.assertTrue(ok["success"])
        self.assertEqual(self.sim.delivered_notifications[-1]["recipient"], "ops@example.com")

    def test_m1_default_recipient_is_bound_at_gate1_not_at_submit(self):
        self.assertTrue(self._qualify()["success"])
        self.assertTrue(self._g1()["success"])
        self.assertTrue(self.c.gate2_claim(T, X, OCC)["success"])
        self.assertTrue(self.c.gateway.submit_claimed_outbox_record(T, X, OCC, self.sim)["success"])
        self.assertEqual(self.sim.delivered_notifications[-1]["recipient"], DEFAULT_NOTIFICATION_RECIPIENT)

    # ---- M2
    def test_m2_admitted_repair_evidence_cannot_resolve_original_obligation(self):
        q = self._qualify()
        self.assertTrue(q["success"])
        ev_id = q["satisfaction_link"]["evidence_ids"][0]
        res = self.c.register_obligation(T, X, ORIG, {"state": "RESOLVED", "type": "ORIGINAL_EFFECT",
                                                      "verified_evidence_id": ev_id})
        self.assertFalse(res["success"])
        self.assertNotEqual(self.st.get_obligation(T, X, ORIG)["state"], "RESOLVED")

    def test_m2_verifier_path_still_resolves(self):
        self.assertTrue(self._qualify()["success"])
        ev = self.c.verifier_registry.sign_evidence(
            "service_native_fenced_v1", "key_native_fenced_v1",
            {"tenant_id": T, "subject_set_digest": DIG, "owner_epoch": 1, "subjects": {r: {"owner": "dest"} for r in RES},
             "observed_time": 10, "valid_until": 90, "closure_data": {"native_rejection_tombstone": True}})
        res = self.c.resolve_original_obligation(
            T, X, ORIG, "service_native_fenced_v1", "VERIFIER_RESOURCE_REASSIGNMENT", ORIG_TREE, ev)
        self.assertTrue(res["success"])
        self.assertEqual(self.st.get_obligation(T, X, ORIG)["state"], "RESOLVED")

    # ---- M3
    def test_m3_link_must_use_compiled_original_obligation(self):
        res = self._qualify(original_obligation_id="SOME_OTHER_OB")
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "ORIGINAL_OBLIGATION_MISMATCH")
        self.assertIsNone(self.st.get_satisfaction_link(T, X, EDGE))
        self.assertEqual(self.st.get_obligation(T, X, DEP1)["original_obligation_id"], ORIG)

    def test_m3_old_database_file_is_migrated(self):
        path = os.path.join(self.tmp.name, "old.db")
        import sqlite3
        raw = sqlite3.connect(path)
        raw.execute("CREATE TABLE obligations (tenant_id TEXT, execution_id TEXT, obligation_id TEXT, obligation_type TEXT, "
                    "subject_scope TEXT, subject_set_digest TEXT, predecessor_id TEXT, successor_id TEXT, predicate_name TEXT, "
                    "state TEXT, resolution_verifier TEXT, accepted_alternatives TEXT, owner_id TEXT, version INTEGER, updated_at INTEGER)")
        raw.commit()
        raw.close()
        eng = SQLiteStorageEngine(path)
        try:
            cols = {r[1] for r in eng.conn.execute("PRAGMA table_info(obligations)").fetchall()}
            self.assertIn("original_obligation_id", cols)
        finally:
            eng.close()

    # ---- M4
    def test_m4_default_token_ids_do_not_collide_after_restart(self):
        self.assertTrue(self._qualify()["success"])
        t1 = self.c.issue_authorization_token(T, X, OCC, "service_notification_v1", "notify", self.params,
                                              required_edge_id=EDGE, blocking_obligation_id=ORIG)
        self.assertTrue(self._g1(token=t1)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, OCC)["success"])
        self.st.close()
        self.st = SQLiteStorageEngine(self.db)
        self.c = CoordinatorLedger(storage_engine=self.st)
        self.c.sim_time = 20
        t2 = self.c.issue_authorization_token(T, X, OCC, "service_notification_v1", "notify", self.params,
                                              required_edge_id=EDGE, blocking_obligation_id=ORIG)
        self.assertNotEqual(t1["token_id"], t2["token_id"])
        res = self._g1(token=t2)
        self.assertTrue(res["success"])
        self.assertEqual(res["status"], "EXISTING_REUSED")
        self.assertEqual(self.st.get_outbox_row(T, X, OCC)["dispatch_state"], "CLAIMED")

    # ---- M6
    def test_m6_new_original_effect_obligation_advances_auth_revision_and_invalidates_token(self):
        self.assertTrue(self._qualify()["success"])
        tok = self.c.issue_authorization_token(T, X, OCC, "service_notification_v1", "notify", self.params,
                                               required_edge_id=EDGE, blocking_obligation_id=ORIG)
        before = self.c.auth_revision
        self.c.register_obligation(T, X, "SECOND_ORIG", {"state": "OPEN", "type": "ORIGINAL_EFFECT"})
        self.assertEqual(self.c.auth_revision, before + 1)
        res = self._g1(token=tok)
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "TOKEN_AUTH_REVISION_MISMATCH")



class TestR7PendingFindings(unittest.TestCase):
    """M5 (evidence-lot admission on the refund path), M7 (gateway-only adapters), M8 (immutable outbox bytes)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = SQLiteStorageEngine(os.path.join(self.tmp.name, "p.db"))
        self.c = CoordinatorLedger(storage_engine=self.st)
        self.c.sim_time = 5
        self.sim = SimulatorGroundTruth()
        self.sim.seed_payment("pay_1", 400)
        self.em = self.c.exposure_manager
        self.em.initialize_account("pay_1", 400, "USD", T, "dest_1", 5)

    def tearDown(self):
        self.st.close()
        with contextlib.suppress(PermissionError):
            self.tmp.cleanup()

    def _refund_g1(self, occ, amount, lot=None, deadline=90):
        p = {"payment_id": "pay_1", "idempotency_key": "k_" + occ, "amount": amount}
        if lot:
            p["evidence_lot_id"] = lot
        tok = self.c.issue_authorization_token(T, X, occ, "processor_pay_v1", "refund", p, expiry=100)
        return self.c.gateway.authorize(T, X, tok, occ, "processor_pay_v1", "refund", p, "PARTICIPANT_GUARDED", deadline=deadline)

    def _lot(self, amount=300, lot_id="lot_1"):
        self.em.register_evidence_lot(lot_id, T, "ISSUER_BANK_POSTING_AUTHORITY_V1", "eff_" + lot_id, "USD", amount,
                                      "ev_" + lot_id, state="FINAL", subject_scope={"payment_id": "pay_1"}, sim_time=5)

    def _allocs(self):
        return {r["successor_occurrence_id"]: r["state"] for r in self.st.conn.execute("SELECT * FROM lot_allocations")}

    # ---- M5
    def test_m5_lot_governed_payment_requires_a_named_lot(self):
        self._lot()
        res = self._refund_g1("r_nolot", 100)
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "EVIDENCE_LOT_REQUIRED_FOR_PAYMENT")

    def test_m5_lot_capacity_enforced_atomically_with_cap_and_rolled_back_on_failure(self):
        self._lot(300)
        self.assertTrue(self._refund_g1("r1", 200, "lot_1")["success"])
        pending_after_first = self.em.get_summary("pay_1")["allocations"]["refund_pending"]
        res = self._refund_g1("r2", 200, "lot_1")
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "EVIDENCE_LOT_CAPACITY_EXCEEDED")
        # failed admission must not leak a cap reservation, a token consumption or an outbox row
        self.assertEqual(self.em.get_summary("pay_1")["allocations"]["refund_pending"], pending_after_first)
        self.assertIsNone(self.st.get_outbox_row(T, X, "r2"))
        self.assertEqual(self._allocs(), {"r1": "RESERVED"})

    def test_m5_lot_for_other_payment_or_unknown_lot_rejected(self):
        self.em.register_evidence_lot("lot_other", T, "ISSUER_BANK_POSTING_AUTHORITY_V1", "eff_o", "USD", 500, "ev_o",
                                      state="FINAL", subject_scope={"payment_id": "pay_2"}, sim_time=5)
        self.assertEqual(self._refund_g1("r_o", 50, "lot_other")["error"], "EVIDENCE_LOT_SUBJECT_MISMATCH")
        self.assertEqual(self._refund_g1("r_u", 50, "nope")["error"], "EVIDENCE_LOT_NOT_FOUND")

    def test_m5_gate2_blocks_and_releases_when_lot_no_longer_final(self):
        self._lot(300)
        self.assertTrue(self._refund_g1("r1", 200, "lot_1")["success"])
        self.em.register_evidence_lot("lot_1", T, "ISSUER_BANK_POSTING_AUTHORITY_V1", "eff_lot_1", "USD", 300, "ev_lot_1",
                                      state="REVERSED", subject_scope={"payment_id": "pay_1"}, sim_time=6)
        res = self.c.gate2_claim(T, X, "r1")
        self.assertFalse(res["success"])
        self.assertEqual(self.st.get_outbox_row(T, X, "r1")["dispatch_state"], "STALE_BLOCKED")
        self.assertEqual(self._allocs(), {"r1": "RELEASED"})

    def test_m5_allocation_consumed_after_dispatch(self):
        self._lot(300)
        self.assertTrue(self._refund_g1("r1", 200, "lot_1")["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        self.assertEqual(self._allocs(), {"r1": "RESERVED"})
        self.assertTrue(self.c.gateway.submit_claimed_outbox_record(T, X, "r1", self.sim)["success"])
        self.assertEqual(self._allocs(), {"r1": "CONSUMED"})

    # ---- cap reservation lifecycle (Claim 14)
    def _pending(self):
        return self.em.get_summary("pay_1")["allocations"]["refund_pending"]

    def test_cap_two_admitted_refunds_can_both_be_claimed(self):
        self.assertTrue(self._refund_g1("r1", 100)["success"])
        self.assertTrue(self._refund_g1("r2", 100)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r2")["success"])
        self.assertEqual(self._pending(), 200)

    def test_cap_reservation_released_when_gate2_blocks_and_not_released_twice(self):
        self.assertTrue(self._refund_g1("r1", 300)["success"])
        self.assertTrue(self._refund_g1("r_keep", 100)["success"])
        self.assertEqual(self._pending(), 400)
        self.c.sim_time = 95  # r1 deadline (90) has passed
        res = self.c.gate2_claim(T, X, "r1")
        self.assertEqual(res["error"], "DEADLINE_EXPIRED")
        self.assertEqual(self._pending(), 100)
        again = self.c.gate2_claim(T, X, "r1")  # row is STALE_BLOCKED: must not release a second time
        self.assertEqual(again["error"], "ROW_NOT_UNCLAIMED")
        self.assertEqual(self._pending(), 100)
        self.c.sim_time = 6
        self.assertTrue(self._refund_g1("r_new", 300)["success"])  # released capacity is reusable

    def test_cap_reservation_kept_for_claimed_refund_and_released_for_dispute_block(self):
        self.assertTrue(self._refund_g1("r1", 150)["success"])
        self.assertTrue(self._refund_g1("r2", 150)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        self.em.record_issuer_dispute_overlap("pay_1", 400, "dp1", sim_time=6)
        res = self.c.gate2_claim(T, X, "r2")
        self.assertEqual(res["error"], "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")
        self.assertEqual(self._pending(), 150)  # r1 (claimed) keeps its reservation, r2 returned its own

    def test_cap_reduction_below_reservations_blocks_claim(self):
        self.assertTrue(self._refund_g1("r1", 300)["success"])
        self.em.record_reversal_or_shortfall("pay_1", 100, sim_time=6)
        res = self.c.gate2_claim(T, X, "r1")
        self.assertFalse(res["success"])
        self.assertEqual(self.st.get_outbox_row(T, X, "r1")["dispatch_state"], "STALE_BLOCKED")
        self.assertEqual(self._pending(), 0)

    # ---- claim 11: retry through an adapter, reusing stored action/payload/idempotency key
    def test_claim11_retry_through_adapter_reuses_stored_payload_and_key_and_respects_dedup_window(self):
        from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
        self.assertTrue(self._refund_g1("r1", 100, deadline=100)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        self.c.record_operation_timeout_unknown(T, X, "r1")
        ad = PaymentProcessorAdapter(self.sim, ledger=self.c)
        self.c.sim_time = 20
        res = self.c.dispatch_automatic_retry(T, X, "r1", ad, initial_dispatch_time=5)
        self.assertTrue(res["success"], res)
        self.assertEqual(res["reused_idempotency_key"], "k_r1")
        self.assertEqual(res["mode"], "PARTICIPANT_ENFORCED_DEADLINE")
        self.assertEqual(self.sim.payments["pay_1"]["refunded_amount"], 100)
        row = self.st.get_outbox_row(T, X, "r1")
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["remote_effect_state"], "UNKNOWN")
        self.c.sim_time = 70  # beyond the 60s deduplication retention measured from the initial dispatch
        late = self.c.dispatch_automatic_retry(T, X, "r1", ad, initial_dispatch_time=5)
        self.assertFalse(late["success"])
        self.assertEqual(late["error"], "RETRY_WITHHELD")

    # ---- claim 7: compiler-derived logical occurrence ids
    def test_claim7_logical_occurrence_id_is_stable_across_recompile_epoch_and_restart(self):
        c = self.c
        a = c.occurrence_id_for("t", "e", "succ_1")
        import copy
        g2 = copy.deepcopy(GRAPH_FOR_OCC)
        g2["graph_revision"] = 9
        c.compile_workflow("t", "e", GRAPH_FOR_OCC, POLICY_FOR_OCC)
        c.recompile_workflow_preserving_occurrences("t", "e", g2, POLICY_FOR_OCC)
        c.advance_owner_epoch("t", "e")
        c2 = CoordinatorLedger(storage_engine=self.st)
        self.assertEqual(a, c.occurrence_id_for("t", "e", "succ_1"))
        self.assertEqual(a, c2.occurrence_id_for("t", "e", "succ_1"))
        self.assertNotEqual(a, c.occurrence_id_for("t", "e", "succ_2"))
        self.assertNotEqual(a, c.occurrence_id_for("t2", "e", "succ_1"))
        plan = self.st.get_latest_compiled_plan("t", "e")
        payload = plan["plan_json"]
        deps = payload["dependency_obligations"]
        self.assertTrue(all(d["logical_occurrence_id"].startswith("occ_") for d in deps.values()))

    # ---- claim 1(d): generic satisfaction-link check for non-notification successors
    def test_claim1d_non_notification_successor_naming_an_edge_needs_a_verified_link(self):
        p = {"payment_id": "pay_1", "idempotency_key": "k_e", "amount": 10}
        tok = self.c.issue_authorization_token(T, X, "r_e", "processor_pay_v1", "refund", p, required_edge_id="NO_EDGE", expiry=100)
        res = self.c.gateway.authorize(T, X, tok, "r_e", "processor_pay_v1", "refund", p, "PARTICIPANT_GUARDED",
                                       deadline=90, required_edge_id="NO_EDGE")
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "MISSING_OR_UNVERIFIED_SATISFACTION_LINK")
        self.assertEqual(self._pending(), 0)  # rolled back with the cap reservation

    # ---- M7
    def test_m7_adapters_deny_calls_without_gateway_credential_or_claimed_record(self):
        from rollback_control.adapters.host_ledger import HostLedgerAdapter
        from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
        params = {"payment_id": "pay_1", "idempotency_key": "k", "amount": 10}
        with self.assertRaises(PermissionError):  # no ledger
            PaymentProcessorAdapter(self.sim).execute("refund", params, 6)
        ad = PaymentProcessorAdapter(self.sim, ledger=self.c)
        with self.assertRaises(PermissionError):  # ledger, but no credential
            ad.execute("refund", params, 6, tenant_id=T, exec_id=X, occurrence_id="r1")
        cred = self.c.gateway._participant_credentials["processor_pay_v1"]
        with self.assertRaises(PermissionError):  # credential, but no committed CLAIMED record
            ad.execute("refund", params, 6, tenant_id=T, exec_id=X, occurrence_id="r1", gateway_credential=cred)
        with self.assertRaises(PermissionError):
            HostLedgerAdapter(self.sim).execute("conditional_update", {"host_id": "host_acc_42", "if_match_version": 7, "delta": 1}, 6)
        self.assertEqual(self.sim.payments["pay_1"]["refunded_amount"], 0)

    def test_m7_adapter_dispatch_uses_stored_bytes_not_caller_params(self):
        from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
        self.assertTrue(self._refund_g1("r1", 100)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        ad = PaymentProcessorAdapter(self.sim, ledger=self.c)
        res = self.c.gateway.submit_claimed_outbox_record(T, X, "r1", ad)
        self.assertTrue(res["success"])
        self.assertEqual(self.sim.payments["pay_1"]["refunded_amount"], 100)
        cred = self.c.gateway._participant_credentials["processor_pay_v1"]
        # even with a valid credential, caller-supplied amount is ignored in favour of the stored bytes
        with self.assertRaises(PermissionError):
            ad.execute("refund", {"payment_id": "pay_1", "idempotency_key": "x", "amount": 9999}, 7,
                       tenant_id=T, exec_id=X, occurrence_id="r1", gateway_credential=cred)  # row is DISPATCHED now

    def test_m7_bound_simulator_rejects_direct_effectful_calls(self):
        self.sim.bind_gateway(self.c.gateway)
        with self.assertRaises(PermissionError):
            self.sim.deliver_notification("a@b.c", "t", {}, 6)
        with self.assertRaises(PermissionError):
            self.sim.processor_execute_refund("pay_1", "k", 10, 6)
        self.assertTrue(self._refund_g1("r1", 100)["success"])
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])
        self.assertTrue(self.c.gateway.submit_claimed_outbox_record(T, X, "r1", self.sim)["success"])

    def test_m7_gateway_credentials_are_unpredictable_and_injectable(self):
        import hashlib
        legacy = hashlib.sha256(b"cred_secret_processor_pay_v1_2026").hexdigest()
        self.assertNotEqual(self.c.gateway._participant_credentials["processor_pay_v1"], legacy)
        c2 = CoordinatorLedger(storage_engine=self.st, gateway_credentials=dict(self.c.gateway._participant_credentials))
        self.assertEqual(c2.gateway._participant_credentials, self.c.gateway._participant_credentials)

    # ---- M8
    def test_m8_database_blocks_rewriting_stored_request_bytes_but_allows_state_changes(self):
        import sqlite3
        self.assertTrue(self._refund_g1("r1", 100)["success"])
        for col, val in (("rendered_bytes", "{}"), ("request_digest", "x"), ("operation", "other"), ("participant_id", "p")):
            with self.assertRaises(sqlite3.DatabaseError):
                self.st.conn.execute(f"UPDATE outbox SET {col} = ? WHERE occurrence_id = 'r1'", (val,))
        self.st.conn.rollback()
        self.assertTrue(self.c.gate2_claim(T, X, "r1")["success"])  # state transition still allowed
        self.assertEqual(self.st.get_outbox_row(T, X, "r1")["dispatch_state"], "CLAIMED")


if __name__ == "__main__":
    unittest.main()
