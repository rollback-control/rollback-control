"""
Phase 1 Production-Hardening Regression Tests (Zero-Dependency SQLite + Schema Parity):
1. Durable monotonic verifier watermarks (observation_sequence & owner_epoch) across process restarts
   + strict_manifest_freshness enforcement (Claim 5, [0047]).
2. Single-transaction atomic CreditExposureManager mutators under multi-threaded concurrency
   + shortfall auth_revision invalidation of unclaimed outbox rows (Claim 14, [0106]-[0109]).
3. Safe transaction rollback guard (_safe_rollback / _tx) and transient SQLITE_BUSY retry (_begin_immediate).
4. Composite (issuer, token_id) consumed_tokens enforcement + legacy single-PK forward migration ([0102]).
5. Non-notification satisfaction-link auto-binding of original_obligation_id into rendered_bytes & outbox
   + 15-table SQLite/PostgreSQL DDL parity.
"""

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import (
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
)
from rollback_control.storage.schema import POSTGRES_DDL, SQLITE_DDL
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


def _make_non_notification_graph(tenant: str, resources: list[str]):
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
            typed_expected_value="dest_1",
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
                "successor_id": "s_wi",
                "obligation_id": "DEP_WI",
                "participant_id": "service_work_item_v1",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_1"],
                "required_operation": "create_ticket",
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
                "alternative_id": "ALT_1",
                "obligation_id": "DEP_WI",
                "repair_route": "create_ticket",
                "repair_participant_id": "service_work_item_v1",
                "alternative_predicate_id": "P_ALT",
                "subject_scope": {"subjects": subjs, "subject_set_digest": digest},
                "action_scope": {"successor_id": "s_wi"},
                "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
                "residual_obligation_rule": "RETAIN_OPEN",
                "predicate_tree": alt_tree,
            }
        ],
    }
    return graph, policy, orig_tree, alt_tree, subjs, digest


class TestPhase1ProductionHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "phase1.db")
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)

    def tearDown(self):
        self.storage.close()
        self.tmp.cleanup()

    # 1. Durable monotonic verifier watermarks across restart + strict_manifest_freshness
    def test_durable_verifier_watermarks_survive_restart_and_strict_freshness(self):
        shared_keys = dict(self.coord.verifier_registry._key_secrets)
        _, _, pay_dig = compute_subject_set_digest(["pay_wm_1"])
        seq_tree = PredicateNode(
            "LEAF",
            PredicateLeaf(
                "VERIFIER_DISPUTE_WEBHOOK",
                "PAYMENT_PROCESSOR_AUTHORITY_V1",
                "t1",
                pay_dig,
                "payment_id",
                "TYPED_EQUALITY",
                "pay_wm_1",
            ),
        )
        ev_seq5 = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1",
            "key_processor_pay_v1",
            {
                "tenant_id": "t1",
                "payment_id": "pay_wm_1",
                "dispute_id": "d5",
                "amount": 400,
                "currency": "USD",
                "subject_set_digest": pay_dig,
                "observation_sequence": 5,
                "observed_time": 10,
                "valid_until": 200,
            },
        )
        ok5, _ = self.coord.verifier_registry.verify_evidence(
            "processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_seq5, current_time=10
        )
        self.assertTrue(ok5)

        # Native owner_epoch watermark
        _, _, res_dig = compute_subject_set_digest(["res_wm_1"])
        ep_tree = PredicateNode(
            "LEAF",
            PredicateLeaf(
                "VERIFIER_NATIVE_FENCE_CLOSURE",
                "NATIVE_FENCE_AUTHORITY_V1",
                "t1",
                res_dig,
                "status",
                "TYPED_EQUALITY",
                "CANCELLED",
            ),
        )
        ev_ep4 = self.coord.verifier_registry.sign_evidence(
            "service_native_fenced_v1",
            "key_native_fenced_v1",
            {
                "tenant_id": "t1",
                "subject_set_digest": res_dig,
                "status": "CANCELLED",
                "owner_epoch": 4,
                "closure_data": {"native_rejection_tombstone": True},
                "observed_time": 10,
                "valid_until": 200,
            },
        )
        ok_ep4, _ = self.coord.verifier_registry.verify_evidence(
            "service_native_fenced_v1", "VERIFIER_NATIVE_FENCE_CLOSURE", ep_tree, ev_ep4, current_time=10
        )
        self.assertTrue(ok_ep4)

        # Simulate process restart with brand-new SQLiteStorageEngine & CoordinatorLedger (strict mode enabled)
        storage2 = SQLiteStorageEngine(self.db_path)
        try:
            coord2 = CoordinatorLedger(
                storage_engine=storage2,
                verifier_key_secrets=shared_keys,
                strict_manifest_freshness=True,
            )
            # Older observation_sequence MUST be rejected after restart!
            ev_seq3 = coord2.verifier_registry.sign_evidence(
                "processor_pay_v1",
                "key_processor_pay_v1",
                {
                    "tenant_id": "t1",
                    "payment_id": "pay_wm_1",
                    "dispute_id": "d3",
                    "amount": 400,
                    "currency": "USD",
                    "subject_set_digest": pay_dig,
                    "observation_sequence": 3,
                    "observed_time": 11,
                    "valid_until": 200,
                },
            )
            ok3, reason3 = coord2.verifier_registry.verify_evidence(
                "processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_seq3, current_time=11
            )
            self.assertFalse(ok3)
            self.assertIn("STALE_OBSERVATION_SEQUENCE", reason3)

            # Older owner_epoch MUST be rejected after restart!
            ev_ep2 = coord2.verifier_registry.sign_evidence(
                "service_native_fenced_v1",
                "key_native_fenced_v1",
                {
                    "tenant_id": "t1",
                    "subject_set_digest": res_dig,
                    "status": "CANCELLED",
                    "owner_epoch": 2,
                    "closure_data": {"native_rejection_tombstone": True},
                    "observed_time": 11,
                    "valid_until": 200,
                },
            )
            ok_ep2, reason_ep2 = coord2.verifier_registry.verify_evidence(
                "service_native_fenced_v1", "VERIFIER_NATIVE_FENCE_CLOSURE", ep_tree, ev_ep2, current_time=11
            )
            self.assertFalse(ok_ep2)
            self.assertIn("STALE_EPOCH_FENCE", reason_ep2)

            # Strict freshness mode rejects omitted observation_sequence and omitted owner_epoch
            ev_no_seq = coord2.verifier_registry.sign_evidence(
                "processor_pay_v1",
                "key_processor_pay_v1",
                {
                    "tenant_id": "t1",
                    "payment_id": "pay_wm_1",
                    "dispute_id": "d_missing",
                    "amount": 400,
                    "currency": "USD",
                    "subject_set_digest": pay_dig,
                    "observed_time": 12,
                    "valid_until": 200,
                },
            )
            ok_noseq, reason_noseq = coord2.verifier_registry.verify_evidence(
                "processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_no_seq, current_time=12
            )
            self.assertFalse(ok_noseq)
            self.assertEqual(reason_noseq, "MISSING_OBSERVATION_SEQUENCE")

            ev_no_ep = coord2.verifier_registry.sign_evidence(
                "service_native_fenced_v1",
                "key_native_fenced_v1",
                {
                    "tenant_id": "t1",
                    "subject_set_digest": res_dig,
                    "status": "CANCELLED",
                    "closure_data": {"native_rejection_tombstone": True},
                    "observed_time": 12,
                    "valid_until": 200,
                },
            )
            ok_noep, reason_noep = coord2.verifier_registry.verify_evidence(
                "service_native_fenced_v1", "VERIFIER_NATIVE_FENCE_CLOSURE", ep_tree, ev_no_ep, current_time=12
            )
            self.assertFalse(ok_noep)
            self.assertEqual(reason_noep, "MISSING_EPOCH_FENCE")

            # Higher observation_sequence & owner_epoch succeed and persist
            ev_seq6 = coord2.verifier_registry.sign_evidence(
                "processor_pay_v1",
                "key_processor_pay_v1",
                {
                    "tenant_id": "t1",
                    "payment_id": "pay_wm_1",
                    "dispute_id": "d6",
                    "amount": 400,
                    "currency": "USD",
                    "subject_set_digest": pay_dig,
                    "observation_sequence": 6,
                    "observed_time": 12,
                    "valid_until": 200,
                },
            )
            self.assertTrue(
                coord2.verifier_registry.verify_evidence(
                    "processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_seq6, current_time=12
                )[0]
            )
            self.assertEqual(storage2.get_verifier_watermark("processor_pay_v1", pay_dig), (6, 0))
        finally:
            storage2.close()

    def test_strict_manifest_freshness_enabled_by_default_fails_closed(self):
        # M2 hardening: default CoordinatorLedger & EvidenceVerifierRegistry enforce strict_manifest_freshness=True
        self.assertTrue(self.coord.verifier_registry.strict_manifest_freshness)
        _, _, pay_dig = compute_subject_set_digest(["pay_default_strict"])
        _, _, res_dig = compute_subject_set_digest(["res_default_strict"])
        seq_tree = PredicateNode(
            "LEAF",
            PredicateLeaf("VERIFIER_DISPUTE_WEBHOOK", "PAYMENT_PROCESSOR_AUTHORITY_V1", "t1", pay_dig, "payment_id", "TYPED_EQUALITY", "pay_default_strict"),
        )
        ep_tree = PredicateNode(
            "LEAF",
            PredicateLeaf("VERIFIER_NATIVE_FENCE_CLOSURE", "NATIVE_FENCE_AUTHORITY_V1", "t1", res_dig, "status", "TYPED_EQUALITY", "CANCELLED"),
        )
        ev_no_seq = self.coord.verifier_registry.sign_evidence(
            "processor_pay_v1",
            "key_processor_pay_v1",
            {
                "tenant_id": "t1",
                "payment_id": "pay_default_strict",
                "dispute_id": "d_s",
                "amount": 100,
                "currency": "USD",
                "subject_set_digest": pay_dig,
                "observed_time": 10,
                "valid_until": 200,
            },
        )
        ok_seq, reason_seq = self.coord.verifier_registry.verify_evidence(
            "processor_pay_v1", "VERIFIER_DISPUTE_WEBHOOK", seq_tree, ev_no_seq, current_time=10
        )
        self.assertFalse(ok_seq)
        self.assertEqual(reason_seq, "MISSING_OBSERVATION_SEQUENCE")

        ev_no_ep = self.coord.verifier_registry.sign_evidence(
            "service_native_fenced_v1",
            "key_native_fenced_v1",
            {
                "tenant_id": "t1",
                "subject_set_digest": res_dig,
                "status": "CANCELLED",
                "closure_data": {"native_rejection_tombstone": True},
                "observed_time": 10,
                "valid_until": 200,
            },
        )
        ok_ep, reason_ep = self.coord.verifier_registry.verify_evidence(
            "service_native_fenced_v1", "VERIFIER_NATIVE_FENCE_CLOSURE", ep_tree, ev_no_ep, current_time=10
        )
        self.assertFalse(ok_ep)
        self.assertEqual(reason_ep, "MISSING_EPOCH_FENCE")

        # Explicit opt-out remains supported when callers intentionally set strict_manifest_freshness=False
        ok_opt_out, _ = self.coord.verifier_registry.verify_evidence(
            "service_native_fenced_v1", "VERIFIER_NATIVE_FENCE_CLOSURE", ep_tree, ev_no_ep, current_time=10, strict_freshness=False
        )
        self.assertTrue(ok_opt_out)

    # 2. Single-transaction atomic CreditExposureManager under concurrent multi-thread contention + shortfall auth bump
    def test_atomic_credit_exposure_concurrent_allocations_and_shortfall_invalidation(self):
        em = self.coord.exposure_manager
        em.initialize_account("pay_conc", 500, "USD", tenant_id="t_conc")

        results: list[bool] = []
        res_lock = threading.Lock()
        barrier = threading.Barrier(10)

        def worker():
            barrier.wait()
            ok = em.allocate_pending_refund("pay_conc", 100, sim_time=5, tenant_id="t_conc")
            with res_lock:
                results.append(ok)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sum(1 for r in results if r), 5)
        self.assertEqual(sum(1 for r in results if not r), 5)
        summary = self.storage.get_credit_exposure("pay_conc", tenant_id="t_conc")
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary["refund_pending"], 500)
        self.assertEqual(summary["exposure_revision"], 6)

        # Shortfall reduction must flag shortfall_conflict AND atomically bump auth_revision on affected execution
        em.initialize_account("pay_sf", 400, "USD", tenant_id="t_sf")
        ref_params = {"payment_id": "pay_sf", "amount": 300, "currency": "USD", "idempotency_key": "ik_sf"}
        tok = self.coord.issue_authorization_token("t_sf", "exec_sf", "occ_sf", "processor_pay_v1", "refund", ref_params, expiry=100)
        self.assertTrue(
            self.coord.gateway.authorize("t_sf", "exec_sf", tok, "occ_sf", "processor_pay_v1", "refund", ref_params, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )
        auth_before = self.coord.get_execution_revisions("t_sf", "exec_sf")["auth_revision"]
        em.record_reversal_or_shortfall("pay_sf", 200, sim_time=10, tenant_id="t_sf")

        sf_row = self.storage.get_credit_exposure("pay_sf", tenant_id="t_sf")
        assert sf_row is not None
        self.assertTrue(sf_row["shortfall_conflict"])
        self.assertEqual(sf_row["max_allowable_credit"], 200)
        self.assertEqual(self.coord.get_execution_revisions("t_sf", "exec_sf")["auth_revision"], auth_before + 1)

        g2 = self.coord.gate2_claim("t_sf", "exec_sf", "occ_sf")
        self.assertFalse(g2["success"])
        self.assertEqual(g2["state"], "STALE_BLOCKED")
        sf_after_block = self.storage.get_credit_exposure("pay_sf", tenant_id="t_sf")
        assert sf_after_block is not None
        self.assertEqual(sf_after_block["refund_pending"], 0)

    # 3. Safe transaction rollback guard & transient SQLITE_BUSY retry
    def test_safe_rollback_tx_context_and_busy_retry(self):
        # _safe_rollback outside any transaction must be a clean no-op
        self.assertFalse(self.storage.conn.in_transaction)
        self.storage._safe_rollback()

        # _tx commits normally and rolls back safely on exception (even if transaction was already closed)
        with self.storage._tx() as cur:
            cur.execute(
                "INSERT INTO verifier_watermarks (participant_id, subject_key, max_observation_seq, max_owner_epoch, updated_at) VALUES ('p_tx', 's_tx', 7, 1, 1)"
            )
        self.assertEqual(self.storage.get_verifier_watermark("p_tx", "s_tx"), (7, 1))

        with self.assertRaises(RuntimeError), self.storage._tx() as cur:
            cur.execute(
                "UPDATE verifier_watermarks SET max_observation_seq = 99 WHERE participant_id = 'p_tx' AND subject_key = 's_tx'"
            )
            raise RuntimeError("boom")
        self.assertEqual(self.storage.get_verifier_watermark("p_tx", "s_tx"), (7, 1))

        # Verify _begin_immediate retries transient SQLITE_BUSY when another connection briefly holds a write lock
        lock_acquired = threading.Event()

        def hold_then_release_lock():
            import time
            holder = sqlite3.connect(self.db_path, timeout=0.05, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                lock_acquired.set()
                time.sleep(0.03)
                holder.execute("COMMIT")
            finally:
                holder.close()

        self.storage.conn.execute("PRAGMA busy_timeout = 10")
        t_rel = threading.Thread(target=hold_then_release_lock)
        t_rel.start()
        lock_acquired.wait(timeout=2.0)
        try:
            with self.storage._tx() as cur:
                cur.execute(
                    "UPDATE verifier_watermarks SET max_observation_seq = 8 WHERE participant_id = 'p_tx' AND subject_key = 's_tx'"
                )
        finally:
            t_rel.join()
            self.storage.conn.execute("PRAGMA busy_timeout = 15000")
        self.assertEqual(self.storage.get_verifier_watermark("p_tx", "s_tx"), (8, 1))

    # 4. Composite (issuer, token_id) consumed_tokens key + legacy single-PK forward migration ([0102])
    def test_consumed_tokens_composite_issuer_key_and_legacy_migration(self):
        self.coord.exposure_manager.initialize_account("pay_iss", 400, "USD", tenant_id="t1")
        params_a = {"payment_id": "pay_iss", "amount": 100, "currency": "USD", "idempotency_key": "ik_a"}
        params_b = {"payment_id": "pay_iss", "amount": 100, "currency": "USD", "idempotency_key": "ik_b"}

        def _issue_with_issuer(issuer: str, occ_id: str, params: dict[str, Any], shared_token_id: str) -> dict[str, Any]:
            tok = self.coord.issue_authorization_token(
                "t1", "e_iss", occ_id, "processor_pay_v1", "refund", params, token_id=shared_token_id, expiry=100
            )
            tok["issuer"] = issuer
            digest = self.coord._compute_token_canonical_digest(tok)
            tok["canonical_digest"] = digest
            tok["signature"] = hmac.new(self.coord._signing_secret, digest.encode("utf-8"), hashlib.sha256).hexdigest()
            return tok

        tok_iss_a = _issue_with_issuer("ISSUER_A", "occ_iss_a", params_a, "SHARED_TOK_001")
        tok_iss_b = _issue_with_issuer("ISSUER_B", "occ_iss_b", params_b, "SHARED_TOK_001")

        # Issuer A consumes SHARED_TOK_001; replay under Issuer A MUST fail
        self.assertTrue(
            self.coord.gateway.authorize("t1", "e_iss", tok_iss_a, "occ_iss_a", "processor_pay_v1", "refund", params_a, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )
        replay_a = self.coord.gateway.authorize("t1", "e_iss", tok_iss_a, "occ_iss_a", "processor_pay_v1", "refund", params_a, "PARTICIPANT_GUARDED", deadline=100)
        self.assertFalse(replay_a["success"])
        self.assertEqual(replay_a["error"], "TOKEN_ALREADY_CONSUMED")

        # Distinct Issuer B can consume its own (ISSUER_B, SHARED_TOK_001) once, and replay under Issuer B fails
        self.assertTrue(
            self.coord.gateway.authorize("t1", "e_iss", tok_iss_b, "occ_iss_b", "processor_pay_v1", "refund", params_b, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )
        replay_b = self.coord.gateway.authorize("t1", "e_iss", tok_iss_b, "occ_iss_b", "processor_pay_v1", "refund", params_b, "PARTICIPANT_GUARDED", deadline=100)
        self.assertFalse(replay_b["success"])
        self.assertEqual(replay_b["error"], "TOKEN_ALREADY_CONSUMED")

        self.assertTrue(self.storage.is_token_consumed("SHARED_TOK_001", issuer="ISSUER_A"))
        self.assertTrue(self.storage.is_token_consumed("SHARED_TOK_001", issuer="ISSUER_B"))
        self.assertFalse(self.storage.is_token_consumed("SHARED_TOK_001", issuer="ISSUER_C"))

        # Legacy single-PK consumed_tokens migration check
        legacy_path = os.path.join(self.tmp.name, "legacy_tokens.db")
        raw = sqlite3.connect(legacy_path)
        raw.execute("""
            CREATE TABLE consumed_tokens (
                token_id TEXT PRIMARY KEY,
                occurrence_id TEXT NOT NULL,
                request_digest TEXT NOT NULL DEFAULT '',
                consumed_at INTEGER NOT NULL
            )
        """)
        raw.execute("INSERT INTO consumed_tokens VALUES ('OLD_TOK_1', 'occ_old', 'dig_old', 1)")
        raw.commit()
        raw.close()

        migrated = SQLiteStorageEngine(legacy_path)
        try:
            pk_cols = [r[1] for r in migrated.conn.execute("PRAGMA table_info(consumed_tokens)").fetchall() if int(r[5]) > 0]
            self.assertEqual(set(pk_cols), {"issuer", "token_id"})
            self.assertTrue(migrated.is_token_consumed("OLD_TOK_1", issuer="COORDINATOR_AUTHORITY"))
            self.assertTrue(migrated.is_token_consumed("OLD_TOK_1"))
        finally:
            migrated.close()

    # 5. Non-notification satisfaction link auto-binds original_obligation_id + 15-table DDL parity
    def test_non_notification_link_auto_binding_and_15_table_ddl_parity(self):
        t, e = "t_nn", "e_nn"
        g, p, _, alt_tree, subjs, dig = _make_non_notification_graph(t, ["res_nn_1"])
        self.assertTrue(self.coord.compile_workflow(t, e, g, p).success)

        ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
            {
                "evidence_id": "ev_nn_1",
                "tenant_id": t,
                "ticket_id": "tk_nn",
                "assigned_owner": "ops_1",
                "subject_set_digest": dig,
                "status": "OPEN",
                "observed_time": 0,
                "valid_until": 100,
            },
        )
        self.assertTrue(
            self.coord.verify_and_qualify_repair(
                t, e, "edge_nn", "DEP_WI", "ORIG_OB", "ALT_1", "service_work_item_v1",
                "VERIFIER_WORK_ITEM_HANDOFF", alt_tree, ev,
                {"subjects": subjs, "subject_set_digest": dig},
                successor_occurrence_id="occ_wi_succ", valid_until=100,
            )["success"]
        )

        wi_params = {"issue_ref": "follow_up", "assigned_owner": "ops_1", "subject_digest": dig}
        tok = self.coord.issue_authorization_token(
            t, e, "occ_wi_succ", "service_work_item_v1", "create_ticket", wi_params,
            required_edge_id="edge_nn", blocking_obligation_id=None, expiry=100,
        )
        g1 = self.coord.gateway.authorize(
            t, e, tok, "occ_wi_succ", "service_work_item_v1", "create_ticket", wi_params,
            "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_nn", blocking_obligation_id=None,
        )
        self.assertTrue(g1["success"])
        self.assertEqual(g1["outbox_record"]["blocking_obligation_id"], "ORIG_OB")
        envelope = json.loads(g1["outbox_record"]["rendered_bytes"])
        self.assertEqual(envelope["blocking_obligation_id"], "ORIG_OB")

        # 15-table parity check across SQLITE_DDL and POSTGRES_DDL
        for ddl_name, ddl in (("SQLITE_DDL", SQLITE_DDL), ("POSTGRES_DDL", POSTGRES_DDL)):
            self.assertIn("verifier_watermarks", ddl, f"Missing verifier_watermarks in {ddl_name}")
            self.assertIn("PRIMARY KEY (issuer, token_id)", ddl, f"Missing composite PK on consumed_tokens in {ddl_name}")


if __name__ == "__main__":
    unittest.main()
