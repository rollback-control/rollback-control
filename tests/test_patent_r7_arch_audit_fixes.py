"""
Regression tests for all Patent R7 Claim 1-20 edge-case fixes (Probes 1-9)
and Python Backend Architecture Review hardening items.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest

from rollback_control.adapters.host_ledger import HostLedgerAdapter
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
from rollback_control.adapters.work_item import NotificationGatewayAdapter
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.schema import POSTGRES_DDL
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine
from rollback_control.verification.acceptance import run_acceptance_suite


def _make_reassignment_graph(tenant: str, resources: list[str], dest_owner: str = "dest_1", acct_owner: str = "ops_1"):
    subjs, _, digest = compute_subject_set_digest(resources)
    orig_tree = PredicateNode(
        "LEAF",
        PredicateLeaf(
            verifier_id="VERIFIER_RESOURCE_REASSIGNMENT",
            expected_authority="NATIVE_FENCE_AUTHORITY_V1",
            tenant_id=tenant,
            subject_set_digest=digest,
            field_path="owner",
            comparator="ALL_SUBJECTS_MATCH",
            typed_expected_value=dest_owner,
            required_subjects=subjs,
        ),
    )
    alt_tree = PredicateNode(
        "LEAF",
        PredicateLeaf(
            verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
            expected_authority="WORK_ITEM_AUTHORITY_V1",
            tenant_id=tenant,
            subject_set_digest=digest,
            field_path="status",
            comparator="ENUMERATED_MEMBERSHIP",
            typed_expected_value=["OPEN", "ACCEPTED"],
        ),
    )
    graph = {
        "graph_revision": 1,
        "manifest_revision": 1,
        "predecessor": {
            "operation_id": "op_1",
            "obligation_id": "ORIG_OB",
            "obligation_type": "ORIGINAL_EFFECT",
            "participant_id": "service_native_fenced_v1",
            "predicate_id": "P_ORIG",
            "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT",
            "subjects": subjs,
            "requires_temporal_closure": True,
            "predicate_tree": orig_tree,
        },
        "successors": [
            {
                "successor_id": "s1",
                "obligation_id": "DEP_1",
                "participant_id": "service_notification_v1",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_1"],
                "required_operation": "notify",
                "required_template_id": "TPL_REASSIGNMENT_PENDING_V1",
                "required_status_code": "REASSIGNMENT_PENDING",
            },
            {
                "successor_id": "s2",
                "obligation_id": "DEP_2",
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
                "alternative_id": "ALT_1",
                "obligation_id": "DEP_1",
                "repair_route": "create_ticket",
                "repair_participant_id": "service_work_item_v1",
                "alternative_predicate_id": "P_ALT",
                "subject_scope": {"subjects": subjs, "subject_set_digest": digest},
                "action_scope": {"successor_id": "s1"},
                "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
                "residual_obligation_rule": "RETAIN_OPEN",
                "predicate_tree": alt_tree,
            }
        ],
    }
    return graph, policy, orig_tree, alt_tree, subjs, digest


class TestPatentR7ArchAuditFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "audit.db")
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)
        self.sim = SimulatorGroundTruth()

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    # Probe 1: occurrence-scoped satisfaction links + inferred blocking_obligation_id in rendered_bytes
    def test_probe1_satisfaction_link_enforces_successor_occurrence_id_and_digest_binding(self):
        t, e = "t1", "e1"
        g, p, _, alt_tree, subjs, dig = _make_reassignment_graph(t, ["res_1"])
        self.assertTrue(self.coord.compile_workflow(t, e, g, p).success)
        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
            {
                "evidence_id": "ev_wi_1",
                "tenant_id": t,
                "ticket_id": "tk_1",
                "assigned_owner": "ops_1",
                "subject_set_digest": dig,
                "status": "OPEN",
                "observed_time": 0,
                "valid_until": 100,
            },
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                t, e, "edge_1", "DEP_1", "ORIG_OB", "ALT_1", "service_work_item_v1",
                "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": subjs, "subject_set_digest": dig},
                successor_occurrence_id="occ_intended_only", valid_until=100,
            )["success"]
        )
        params = {
            "template_id": "TPL_REASSIGNMENT_PENDING_V1",
            "status_code": "REASSIGNMENT_PENDING",
            "ticket_id": "tk_1",
            "assigned_owner": "ops_1",
        }
        # Different occurrence MUST be rejected
        tok_bad = self.coord.issue_authorization_token(
            t, e, "occ_DIFFERENT", "service_notification_v1", "notify", params,
            required_edge_id="edge_1", blocking_obligation_id="ORIG_OB", expiry=100,
        )
        g1_bad = self.coord.gateway.authorize(
            t, e, tok_bad, "occ_DIFFERENT", "service_notification_v1", "notify", params,
            "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_1", blocking_obligation_id="ORIG_OB",
        )
        self.assertFalse(g1_bad["success"])
        self.assertEqual(g1_bad["error"], "MISSING_OR_UNVERIFIED_SATISFACTION_LINK")

        # Matching occurrence succeeds and even when blocking_obligation_id=None, inferred ORIG_OB is baked into rendered_bytes
        tok_ok = self.coord.issue_authorization_token(
            t, e, "occ_intended_only", "service_notification_v1", "notify", params,
            required_edge_id="edge_1", blocking_obligation_id=None, expiry=100,
        )
        g1_ok = self.coord.gateway.authorize(
            t, e, tok_ok, "occ_intended_only", "service_notification_v1", "notify", params,
            "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_1", blocking_obligation_id=None,
        )
        self.assertTrue(g1_ok["success"])
        envelope = json.loads(g1_ok["outbox_record"]["rendered_bytes"])
        self.assertEqual(envelope["blocking_obligation_id"], "ORIG_OB")
        self.assertEqual(g1_ok["outbox_record"]["blocking_obligation_id"], "ORIG_OB")

    # Probe 2: Multi-tenant composite PK isolation on credit_exposure_ledger + legacy migration
    def test_probe2_multi_tenant_credit_exposure_isolation_and_legacy_migration(self):
        em = self.coord.exposure_manager
        em.initialize_account("pay_shared", 400, "USD", tenant_id="tenant_A", destination_scope="dest_A")
        self.assertTrue(em.allocate_pending_refund("pay_shared", 200, tenant_id="tenant_A"))
        em.initialize_account("pay_shared", 900, "EUR", tenant_id="tenant_B", destination_scope="dest_B")

        row_a = self.storage.get_credit_exposure("pay_shared", tenant_id="tenant_A")
        row_b = self.storage.get_credit_exposure("pay_shared", tenant_id="tenant_B")
        self.assertIsNotNone(row_a)
        self.assertIsNotNone(row_b)
        assert row_a is not None and row_b is not None
        self.assertEqual(row_a["max_allowable_credit"], 400)
        self.assertEqual(row_a["refund_pending"], 200)
        self.assertEqual(row_b["max_allowable_credit"], 900)
        self.assertEqual(row_b["refund_pending"], 0)

        params_b = {
            "payment_id": "pay_shared", "amount": 100, "currency": "EUR",
            "destination_scope": "dest_B", "idempotency_key": "ik_b",
        }
        tok_b = self.coord.issue_authorization_token("tenant_B", "exec_b", "occ_b", "processor_pay_v1", "refund", params_b, expiry=100)
        g1_b = self.coord.gateway.authorize("tenant_B", "exec_b", tok_b, "occ_b", "processor_pay_v1", "refund", params_b, "PARTICIPANT_GUARDED", deadline=100)
        self.assertTrue(g1_b["success"])
        self.assertTrue(self.coord.gate2_claim("tenant_B", "exec_b", "occ_b")["success"])

        # Legacy 1-column PK migration check
        legacy_path = os.path.join(self.tmp.name, "legacy_exp.db")
        raw = sqlite3.connect(legacy_path)
        raw.execute("""
            CREATE TABLE credit_exposure_ledger (
                resource_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL DEFAULT 'tenant_mkt',
                currency TEXT NOT NULL, destination_scope TEXT NOT NULL DEFAULT 'default_customer_dest',
                max_allowable_credit INTEGER NOT NULL, refund_pending INTEGER NOT NULL DEFAULT 0,
                processor_refund_confirmed INTEGER NOT NULL DEFAULT 0,
                policy_counted_issuer_exposure INTEGER NOT NULL DEFAULT 0,
                retained_overlap_exposure INTEGER NOT NULL DEFAULT 0,
                dispute_reconciliation_open INTEGER NOT NULL DEFAULT 0,
                shortfall_conflict INTEGER NOT NULL DEFAULT 0,
                processor_status TEXT NOT NULL DEFAULT 'NONE',
                trace_reference TEXT NOT NULL DEFAULT '',
                customer_credit_obligation_state TEXT NOT NULL DEFAULT 'OPEN',
                exposure_revision INTEGER NOT NULL DEFAULT 1,
                updated_at INTEGER NOT NULL
            )
        """)
        raw.execute(
            "INSERT INTO credit_exposure_ledger (resource_id, tenant_id, currency, max_allowable_credit, updated_at) VALUES ('p1', 'tA', 'USD', 400, 1)"
        )
        raw.commit()
        raw.close()
        migrated = SQLiteStorageEngine(legacy_path)
        try:
            pk_cols = [r[1] for r in migrated.conn.execute("PRAGMA table_info(credit_exposure_ledger)").fetchall() if int(r[5]) > 0]
            self.assertEqual(set(pk_cols), {"tenant_id", "resource_id", "currency", "destination_scope"})
            self.assertIsNotNone(migrated.get_credit_exposure("p1", tenant_id="tA"))
        finally:
            migrated.close()

    # Probe 3: Late repair qualification must NOT revert an already RESOLVED original obligation
    def test_probe3_late_repair_does_not_revert_resolved_obligation(self):
        t, e = "t1", "e1"
        g, p, orig_tree, alt_tree, subjs, dig = _make_reassignment_graph(t, ["res_1"])
        self.assertTrue(self.coord.compile_workflow(t, e, g, p).success)
        res_ev = self.coord.verifier_registry.sign_evidence(
            "service_native_fenced_v1",
            "key_native_fenced_v1",
            {
                "evidence_id": "ev_res_1", "tenant_id": t, "subject_set_digest": dig,
                "owner_epoch": 1,
                "subjects": {"res_1": {"owner": "dest_1"}},
                "closure_data": {"native_rejection_tombstone": True},
                "observed_time": 0, "valid_until": 100,
            },
        )
        self.assertTrue(
            self.coord.resolve_original_obligation(
                t, e, "ORIG_OB", "service_native_fenced_v1", "VERIFIER_RESOURCE_REASSIGNMENT", orig_tree, res_ev
            )["success"]
        )
        rep_ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
            {
                "evidence_id": "ev_rep_late", "tenant_id": t, "ticket_id": "tk_1",
                "assigned_owner": "ops_1", "subject_set_digest": dig,
                "status": "OPEN", "observed_time": 1, "valid_until": 100,
            },
        )
        q = self.coord.verify_and_qualify_repair(
            t, e, "edge_1", "DEP_1", "ORIG_OB", "ALT_1", "service_work_item_v1",
            "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, rep_ev, {"subjects": subjs, "subject_set_digest": dig},
        )
        self.assertFalse(q["success"])
        self.assertEqual(q["error"], "ORIGINAL_OBLIGATION_ALREADY_RESOLVED")
        ob = self.storage.get_obligation(t, e, "ORIG_OB")
        self.assertIsNotNone(ob)
        assert ob is not None
        self.assertEqual(ob["state"], "RESOLVED")

    # Probe 4: confirm_processor_refund must reject FAILED/PENDING/CANCELED statuses
    def test_probe4_confirm_processor_refund_rejects_non_confirmed_statuses(self):
        em = self.coord.exposure_manager
        em.initialize_account("pay_p4", 400, "USD", tenant_id="t1")
        self.assertTrue(em.allocate_pending_refund("pay_p4", 400, tenant_id="t1"))
        for bad_status in ("FAILED", "PENDING", "CANCELED", "ACTION_REQUIRED"):
            ok = em.confirm_processor_refund("pay_p4", 400, trace_reference={"reference_value": "arn_x"}, provider_status=bad_status, tenant_id="t1")
            self.assertFalse(ok)
            s = em.get_summary("pay_p4", tenant_id="t1")
            assert s is not None
            self.assertEqual(s["allocations"]["processor_refund_confirmed"], 0)
            self.assertEqual(s["allocations"]["refund_pending"], 400)
            self.assertEqual(s["processor_status"], bad_status)
        self.assertTrue(em.confirm_processor_refund("pay_p4", 400, provider_status="SUCCEEDED", tenant_id="t1"))
        s_ok = em.get_summary("pay_p4", tenant_id="t1")
        assert s_ok is not None
        self.assertEqual(s_ok["allocations"]["processor_refund_confirmed"], 400)

    # Probe 5: verify_and_resolve_customer_credit must reject resolving unrelated obligation types
    def test_probe5_issuer_posting_cannot_resolve_unrelated_obligation(self):
        t, e = "t1", "e1"
        self.coord.exposure_manager.initialize_account("pay_p5", 400, "USD", tenant_id=t, destination_scope="dest_5")
        self.coord.register_obligation(t, e, "HOST_RECOVERY_OBLIGATION", {
            "type": "HOST_RECOVERY", "state": "CONFLICT_BLOCKED", "subject_scope": {"host_id": "host_42"}
        })
        _, _, dig = compute_subject_set_digest(["pay_p5"])
        ev = self.coord.verifier_registry.sign_evidence(
            "service_issuer_posting_v1",
            "key_issuer_posting_v1",
            {
                "evidence_id": "ev_post_5", "tenant_id": t, "payment_id": "pay_p5",
                "subject_set_digest": dig, "currency": "USD", "destination_scope": "dest_5",
                "amount": 400, "finality": "FINAL", "credit_effect_id": "ce_5",
                "closure_data": {"bank_settlement_final": True}, "observed_time": 0, "valid_until": 100,
            },
        )
        res = self.coord.verify_and_resolve_customer_credit(
            t, e, "pay_p5", "HOST_RECOVERY_OBLIGATION", ev, expected_amount=400, expected_credit_effect_id="ce_5"
        )
        self.assertFalse(res["success"])
        self.assertEqual(res["error"], "OBLIGATION_TYPE_NOT_CUSTOMER_CREDIT")
        host_ob = self.storage.get_obligation(t, e, "HOST_RECOVERY_OBLIGATION")
        assert host_ob is not None
        self.assertEqual(host_ob["state"], "CONFLICT_BLOCKED")

    # Probe 6: NotificationGatewayAdapter.execute blocks UNKNOWN claimed rows
    def test_probe6_notification_adapter_blocks_unknown_claimed_row(self):
        self.sim.bind_gateway(self.coord.gateway)
        adapter = NotificationGatewayAdapter(self.sim, ledger=self.coord)
        t, e = "t1", "e1"
        g, p, _, alt_tree, subjs, dig = _make_reassignment_graph(t, ["res_1"])
        self.assertTrue(self.coord.compile_workflow(t, e, g, p).success)
        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1", "key_work_item_v1",
            {"evidence_id": "ev_p6", "tenant_id": t, "ticket_id": "tk_6", "assigned_owner": "ops_1",
             "subject_set_digest": dig, "status": "OPEN", "observed_time": 0, "valid_until": 100},
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                t, e, "edge_1", "DEP_1", "ORIG_OB", "ALT_1", "service_work_item_v1",
                "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": subjs, "subject_set_digest": dig}, successor_occurrence_id="occ_1", valid_until=100,
            )["success"]
        )
        params = {"template_id": "TPL_REASSIGNMENT_PENDING_V1", "status_code": "REASSIGNMENT_PENDING", "ticket_id": "tk_6", "assigned_owner": "ops_1"}
        tok = self.coord.issue_authorization_token(t, e, "occ_1", "service_notification_v1", "notify", params, required_edge_id="edge_1", blocking_obligation_id="ORIG_OB", expiry=100)
        self.assertTrue(self.coord.gateway.authorize(t, e, tok, "occ_1", "service_notification_v1", "notify", params, "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_1", blocking_obligation_id="ORIG_OB")["success"])
        self.assertTrue(self.coord.gate2_claim(t, e, "occ_1")["success"])
        self.coord.record_operation_timeout_unknown(t, e, "occ_1")

        cred = self.coord.gateway._participant_credentials["service_notification_v1"]
        with self.assertRaises(PermissionError):
            adapter.execute("notify", {}, 10, tenant_id=t, exec_id=e, occurrence_id="occ_1", gateway_credential=cred)
        self.assertEqual(len(self.sim.delivered_notifications), 0)

    # Probe 7: persist_evidence_lot applies downward quantity corrections + flags shortfall + blocks Gate 2
    def test_probe7_evidence_lot_downward_correction_flags_shortfall_and_blocks_gate2(self):
        t, e = "t1", "e1"
        em = self.coord.exposure_manager
        em.initialize_account("pay_p7", 400, "USD", tenant_id=t)
        em.register_evidence_lot("lot_7", t, "AUTH", "eff_7", "USD", 400, "ev_1", state="FINAL", subject_scope={"payment_id": "pay_p7"}, source_sequence=1)
        params = {"payment_id": "pay_p7", "amount": 300, "currency": "USD", "idempotency_key": "ik_7", "evidence_lot_id": "lot_7"}
        tok = self.coord.issue_authorization_token(t, e, "occ_7", "processor_pay_v1", "refund", params, expiry=100)
        self.assertTrue(self.coord.gateway.authorize(t, e, tok, "occ_7", "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100)["success"])

        auth_before = self.coord.get_execution_revisions(t, e)["auth_revision"]
        # Downward correction from 400 -> 200 (< 300 allocated!)
        em.register_evidence_lot("lot_7", t, "AUTH", "eff_7", "USD", 200, "ev_2", state="FINAL", subject_scope={"payment_id": "pay_p7"}, source_sequence=2)
        row = self.storage.conn.execute("SELECT amount_minor_units FROM evidence_lots WHERE lot_id='lot_7'").fetchone()
        self.assertEqual(row["amount_minor_units"], 200)
        self.assertEqual(self.coord.get_execution_revisions(t, e)["auth_revision"], auth_before + 1)
        exp = self.storage.get_credit_exposure("pay_p7", tenant_id=t)
        assert exp is not None
        self.assertTrue(exp["shortfall_conflict"])
        g2 = self.coord.gate2_claim(t, e, "occ_7")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["state"], "STALE_BLOCKED")

    # Probe 8: dispatch_automatic_retry transitions dispatch_state -> DISPATCHED on 200 while keeping remote_effect=UNKNOWN
    def test_probe8_retry_transitions_dispatch_state_cleanly(self):
        self.sim.bind_gateway(self.coord.gateway)
        t, e = "t1", "e1"
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id=t)
        params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "ik_p8"}
        self.coord.sim_time = 1
        tok = self.coord.issue_authorization_token(t, e, "occ_r8", "processor_pay_v1", "refund", params, expiry=100)
        self.assertTrue(self.coord.gateway.authorize(t, e, tok, "occ_r8", "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100)["success"])
        self.assertTrue(self.coord.gate2_claim(t, e, "occ_r8")["success"])
        self.assertTrue(self.coord.gateway.submit_claimed_outbox_record(t, e, "occ_r8", PaymentProcessorAdapter(self.sim, ledger=self.coord))["success"])
        self.coord.sim_time = 10
        self.coord.record_operation_timeout_unknown(t, e, "occ_r8")
        self.coord.sim_time = 20
        retry = self.coord.dispatch_automatic_retry(t, e, "occ_r8", PaymentProcessorAdapter(self.sim, ledger=self.coord), initial_dispatch_time=1, remaining_delay_bound_sec=5.0, safety_margin_sec=1.0)
        self.assertTrue(retry["success"])
        row = self.storage.get_outbox_row(t, e, "occ_r8")
        assert row is not None
        self.assertEqual(row["dispatch_state"], "DISPATCHED")
        self.assertEqual(row["remote_effect_state"], "UNKNOWN")
        self.assertEqual(row["retry_count"], 1)

    # Probe 9: Gate 1 fails closed by default on uninitialized payment exposure
    def test_probe9_uninitialized_payment_fails_closed_by_default(self):
        params = {"payment_id": "pay_uninit", "amount": 999999, "currency": "USD", "idempotency_key": "ik_uninit"}
        tok = self.coord.issue_authorization_token("t1", "e1", "occ_u", "processor_pay_v1", "refund", params, expiry=100)
        g1 = self.coord.gateway.authorize("t1", "e1", tok, "occ_u", "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100)
        self.assertFalse(g1["success"])
        self.assertEqual(g1["error"], "PAYMENT_EXPOSURE_NOT_INITIALIZED")

    # Security: no hardcoded HMAC secrets + injectable across restarts
    def test_security_no_hardcoded_hmac_secrets_and_injectable(self):
        c1 = CoordinatorLedger()
        c2 = CoordinatorLedger()
        self.assertNotEqual(c1._signing_secret, b"coordinator_r7_hmac_secret_2026")
        self.assertNotEqual(c1._signing_secret, c2._signing_secret)
        legacy_ev_key = hashlib.sha256(b"evidence_hmac_secret::service_work_item_v1::key_work_item_v1::2026").digest()
        self.assertNotEqual(c1.verifier_registry._key_secrets["key_work_item_v1"], legacy_ev_key)
        self.assertNotEqual(c1.verifier_registry._key_secrets["key_work_item_v1"], c2.verifier_registry._key_secrets["key_work_item_v1"])

        # Injectable secrets allow verification across instances
        injected_tok_secret = b"shared_prod_token_secret_32bytes!"
        injected_ev_keys = {"key_work_item_v1": b"shared_prod_wi_key_32bytes_12345"}
        c3 = CoordinatorLedger(signing_secret=injected_tok_secret, verifier_key_secrets=injected_ev_keys)
        c4 = CoordinatorLedger(signing_secret=injected_tok_secret, verifier_key_secrets=injected_ev_keys)
        self.assertEqual(c3._signing_secret, c4._signing_secret)
        self.assertEqual(c3.verifier_registry._key_secrets["key_work_item_v1"], c4.verifier_registry._key_secrets["key_work_item_v1"])

    # Architecture: execute_conditional_compensation routes via Gate 1/2/Outbox and works with HostLedgerAdapter
    def test_compensation_routes_through_outbox_and_supports_host_ledger_adapter(self):
        self.sim.bind_gateway(self.coord.gateway)
        host_ad = HostLedgerAdapter(self.sim, ledger=self.coord)
        plan = self.coord.create_pre_dispatch_inverse_plan(
            "t1", "e1", "op_comp", "service_host_ledger_v2", "host_acc_42",
            7, {"balance": 1000}, "DELTA", {"delta": 150}, {"delta": -150},
        )
        fwd_p = {"host_id": "host_acc_42", "if_match_version": 7, "delta": 150, "description": "fwd"}
        tf = self.coord.issue_authorization_token("t1", "e1", "occ_fwd", "service_host_ledger_v2", "conditional_update", fwd_p, expiry=100)
        self.assertTrue(self.coord.gateway.authorize("t1", "e1", tf, "occ_fwd", "service_host_ledger_v2", "conditional_update", fwd_p, "PARTICIPANT_GUARDED", 100)["success"])
        self.assertTrue(self.coord.gate2_claim("t1", "e1", "occ_fwd")["success"])
        self.assertTrue(self.coord.gateway.submit_claimed_outbox_record("t1", "e1", "occ_fwd", host_ad)["success"])
        fwd_ev = self.coord.record_forward_effect_evidence("t1", "e1", "op_comp", "service_host_ledger_v2", "host_acc_42", 8, plan.plan_digest)
        # Intervening update -> v9
        self.sim.external_host_ledger_update("host_acc_42", 8, -50, "clean", 10)
        comp = self.coord.execute_conditional_compensation("t1", "e1", plan.plan_id, fwd_ev["evidence_id"], "HOST_REC", host_ad, forward_occurrence_id="occ_fwd")
        self.assertFalse(comp["success"])
        self.assertEqual(comp["status_code"], 412)
        # Verify committed inverse outbox row exists!
        inv_row = self.storage.get_outbox_row("t1", "e1", f"occ_inv_{plan.plan_id}_v8")
        self.assertIsNotNone(inv_row)
        assert inv_row is not None
        self.assertEqual(inv_row["operation"], "inverse_update")
        self.assertEqual(inv_row["dispatch_state"], "DISPATCHED")

    # Architecture: durable dispute_exposure_estimates + POSTGRES_DDL 14-table parity + SQLite WAL/FK + Claim 5/13 + Gate 8 string
    def test_architecture_parity_postgres_ddl_wal_dispute_table_and_freshness(self):
        # 1. POSTGRES_DDL has all 14 tables + both immutability triggers
        for tbl in (
            "registry_state", "executions", "obligations", "compiled_plans",
            "edge_satisfaction_links", "inverse_plans", "effect_evidence",
            "outbox", "consumed_tokens", "credit_exposure_ledger",
            "dispute_exposure_estimates", "evidence_lots", "lot_allocations", "event_log",
            "outbox_immutable_request", "inverse_plans_immutable",
        ):
            self.assertIn(tbl, POSTGRES_DDL)

        # 2. SQLite WAL & foreign_keys enabled on file-backed DB
        jm = self.storage.conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = self.storage.conn.execute("PRAGMA foreign_keys").fetchone()[0]
        self.assertEqual(str(jm).lower(), "wal")
        self.assertEqual(int(fk), 1)

        # 3. Durable dispute_exposure_estimates survives restart
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id="t1")
        _, _, dig = compute_subject_set_digest(["pay_tx_901"])
        disp_ev = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1", "key_processor_pay_v1",
            {"event": "charge.dispute.created", "dispute_id": "d_dur", "payment_id": "pay_tx_901",
             "amount": 400, "currency": "USD", "tenant_id": "t1", "subject_set_digest": dig,
             "observation_sequence": 1, "observed_time": 10, "valid_until": 200},
        )
        self.assertTrue(self.coord.record_authenticated_dispute_notification("t1", "e1", "pay_tx_901", "d_dur", 400, disp_ev)["success"])
        est = self.storage.get_dispute_exposure_estimate("t1", "pay_tx_901", "d_dur")
        self.assertIsNotNone(est)
        assert est is not None
        self.assertEqual(est["amount_minor_units"], 400)
        self.assertFalse(est["is_verified_credit_lot"])

        # 4. Claim 5 monotonic sequence & epoch fence enforcement
        seq_tree = PredicateNode("LEAF", PredicateLeaf("VERIFIER_DISPUTE_WEBHOOK", "PAYMENT_PROCESSOR_AUTHORITY_V1", "t1", dig, "payment_id", "TYPED_EQUALITY", "pay_tx_901"))
        ev_seq5 = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1", "key_processor_pay_v1",
            {"tenant_id": "t1", "payment_id": "pay_tx_901", "dispute_id": "d1", "amount": 400, "currency": "USD",
             "subject_set_digest": dig, "observation_sequence": 5, "observed_time": 10, "valid_until": 200},
        )
        ev_seq3 = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1", "key_processor_pay_v1",
            {"tenant_id": "t1", "payment_id": "pay_tx_901", "dispute_id": "d1", "amount": 400, "currency": "USD",
             "subject_set_digest": dig, "observation_sequence": 3, "observed_time": 11, "valid_until": 200},
        )
        self.assertTrue(self.coord.verifier_registry.verify_evidence("processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_seq5, 10)[0])
        ok_stale, reason_stale = self.coord.verifier_registry.verify_evidence("processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_seq3, 11)
        self.assertFalse(ok_stale)
        self.assertIn("STALE_OBSERVATION_SEQUENCE", reason_stale)

        # 5. Claim 13: RESTORATION & CONFLICT obligation types reject unverified RESOLVED
        self.coord.register_obligation("t1", "e1", "REST_1", {"type": "RESTORATION", "state": "OPEN"})
        self.assertFalse(self.coord.register_obligation("t1", "e1", "REST_1", {"type": "RESTORATION", "state": "RESOLVED"})["success"])

        # 6. Thread-local _last_execution_key isolation
        seen = {}
        def worker(tid: str, eid: str):
            self.coord._last_execution_key = (tid, eid)
            seen[tid] = self.coord._last_execution_key
        t_a = threading.Thread(target=worker, args=("tA", "eA"))
        t_b = threading.Thread(target=worker, args=("tB", "eB"))
        t_a.start()
        t_b.start()
        t_a.join()
        t_b.join()
        self.assertEqual(seen["tA"], ("tA", "eA"))
        self.assertEqual(seen["tB"], ("tB", "eB"))

        # 7. Acceptance Gate 8 reports dynamic manifest count (6 declared)
        acc = run_acceptance_suite(verbose=False, output_dir=self.tmp.name)
        gate8 = next(g for g in acc["documentary_gates"] if g["item"] == 8)
        self.assertIn(f"{len(API_MANIFESTS)} declared", gate8["evidence"])


if __name__ == "__main__":
    unittest.main()
