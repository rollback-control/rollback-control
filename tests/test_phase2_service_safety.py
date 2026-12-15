"""
Phase 2 Long-Running Service Safety & Storage Abstraction Regression Tests:
1. StorageBackend runtime-checkable Protocol conformance & pluggable create_storage_engine factory
   (zero-dependency SQLite default + optional custom backend registration).
2. Bounded LRU caches (outbox, issued_tokens, consumed_tokens, executions, effect_evidence,
   CreditExposureManager accounts/history) and BoundedEventLog ring buffer preventing OOM.
3. Cross-worker AuthoritativeOutboxView reads (no stale in-memory cache across workers).
4. Durable monotonic next_observation_sequence surviving LRU eviction and process restarts.
"""

import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

from rollback_control.core.cache import BoundedEventLog, BoundedLRUCache
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.reconciliation.exposure_ledger import CreditExposureManager
from rollback_control.storage import (
    SQLiteStorageEngine,
    StorageBackend,
    create_storage_engine,
    register_storage_backend,
    unregister_storage_backend,
)


class TestPhase2ServiceSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "phase2.db")

    def tearDown(self) -> None:
        unregister_storage_backend("custom-sqlite")
        self.tmp.cleanup()

    # 1. StorageBackend protocol conformance & pluggable factory
    def test_storage_backend_protocol_and_factory(self) -> None:
        mem = create_storage_engine(":memory:")
        try:
            self.assertIsInstance(mem, StorageBackend)
            self.assertIsInstance(mem, SQLiteStorageEngine)
        finally:
            mem.close()

        uri_path = self.db_path.replace("\\", "/")
        file_eng = create_storage_engine(f"sqlite:///{uri_path}")
        try:
            self.assertIsInstance(file_eng, StorageBackend)
            coord = CoordinatorLedger(storage_engine=file_eng)
            coord.get_or_create_execution("t_fac", "e_fac")
            self.assertIsNotNone(file_eng.get_execution("t_fac", "e_fac"))
        finally:
            file_eng.close()

        # Without its driver, a PostgreSQL DSN fails cleanly with an informative ImportError. The missing driver is
        # simulated, so a machine that has psycopg installed never contacts a real server here.
        with mock.patch.dict(sys.modules, {"psycopg": None}), self.assertRaisesRegex(ImportError, "requires 'psycopg'"):
            create_storage_engine("postgresql://user:pass@localhost:5432/rollback")

        with self.assertRaises(ValueError):
            create_storage_engine("unknownscheme://host/db")

        # Custom backend registration hooks cleanly into create_storage_engine
        created_dsns: list[str] = []

        def custom_factory(dsn: str) -> StorageBackend:
            created_dsns.append(dsn)
            return SQLiteStorageEngine(":memory:")

        register_storage_backend("custom-sqlite", custom_factory)
        custom_eng = create_storage_engine("custom-sqlite://cluster-a")
        try:
            self.assertIsInstance(custom_eng, StorageBackend)
            self.assertEqual(created_dsns, ["custom-sqlite://cluster-a"])
        finally:
            custom_eng.close()

    # 2. Bounded caches & ring buffer prevent unbounded memory growth while keeping DB complete
    def test_bounded_caches_and_event_log_prevent_memory_growth(self) -> None:
        storage = SQLiteStorageEngine(self.db_path)
        try:
            coord = CoordinatorLedger(
                storage_engine=storage,
                max_cache_entries=5,
                max_event_log_entries=10,
            )
            coord.exposure_manager.initialize_account("pay_bulk", 100_000, "USD", tenant_id="t_bulk")

            for i in range(20):
                exec_id = f"exec_{i:02d}"
                occ_id = f"occ_{i:02d}"
                params = {
                    "payment_id": "pay_bulk",
                    "amount": 100,
                    "currency": "USD",
                    "idempotency_key": f"ik_{i:02d}",
                }
                tok = coord.issue_authorization_token(
                    "t_bulk", exec_id, occ_id, "processor_pay_v1", "refund", params, expiry=100
                )
                g1 = coord.gateway.authorize(
                    "t_bulk", exec_id, tok, occ_id, "processor_pay_v1", "refund", params,
                    "PARTICIPANT_GUARDED", deadline=100
                )
                self.assertTrue(g1["success"])

            # All in-memory caches strictly respect max_cache_entries=5
            self.assertLessEqual(len(coord.outbox), 5)
            self.assertLessEqual(len(coord.issued_tokens), 5)
            self.assertLessEqual(len(coord.consumed_tokens), 5)
            self.assertLessEqual(len(coord.executions), 5)
            self.assertGreater(coord.issued_tokens.eviction_count, 0)

            # BoundedEventLog retains last 10 in memory while total_logged & SQLite audit log retain all
            self.assertEqual(len(coord.event_log), 10)
            self.assertGreaterEqual(coord.event_log.total_logged, 20)
            self.assertEqual(coord.event_log[-1]["step"], coord.event_log.total_logged)
            db_events = storage.conn.execute("SELECT COUNT(*) FROM event_log").fetchone()[0]
            self.assertEqual(int(db_events), coord.event_log.total_logged)

            # Evicted earliest occurrence (exec_00 / occ_00) is still transparently readable via AuthoritativeOutboxView!
            old_row = coord.outbox[("t_bulk", "exec_00", "occ_00")]
            self.assertEqual(old_row["occurrence_id"], "occ_00")
            self.assertEqual(old_row["dispatch_state"], "UNCLAIMED")
            self.assertLessEqual(len(coord.outbox), 5)

            # CreditExposureManager bounds accounts and per-account allocation_history
            em = CreditExposureManager(storage_engine=storage, max_cache_entries=3, max_history_per_account=3)
            for j in range(6):
                pid = f"pay_hist_{j}"
                em.initialize_account(pid, 1000, "USD", tenant_id="t_h")
                for _ in range(5):
                    self.assertTrue(em.allocate_pending_refund(pid, 100, tenant_id="t_h"))
            self.assertLessEqual(len(em.accounts), 3)
            latest_summary = em.get_summary("pay_hist_5", tenant_id="t_h")
            self.assertIsNotNone(latest_summary)
            assert latest_summary is not None
            self.assertLessEqual(len(latest_summary["allocation_history"]), 3)
        finally:
            storage.close()

    # 3. Cross-worker authoritative outbox reads never serve stale cache
    def test_cross_worker_authoritative_outbox_view_has_no_stale_cache(self) -> None:
        s1 = SQLiteStorageEngine(self.db_path)
        s2 = SQLiteStorageEngine(self.db_path)
        try:
            shared_secret = b"shared_phase2_secret_32_bytes!!!"
            w1 = CoordinatorLedger(storage_engine=s1, signing_secret=shared_secret)
            w2 = CoordinatorLedger(storage_engine=s2, signing_secret=shared_secret)

            w1.exposure_manager.initialize_account("pay_cw", 400, "USD", tenant_id="t_cw")
            params = {"payment_id": "pay_cw", "amount": 200, "currency": "USD", "idempotency_key": "ik_cw"}
            tok = w1.issue_authorization_token("t_cw", "e_cw", "occ_cw", "processor_pay_v1", "refund", params, expiry=100)
            self.assertTrue(
                w1.gateway.authorize("t_cw", "e_cw", tok, "occ_cw", "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100)["success"]
            )
            self.assertEqual(w1.outbox[("t_cw", "e_cw", "occ_cw")]["dispatch_state"], "UNCLAIMED")

            # Worker 2 claims the row in SQLite
            g2 = w2.gate2_claim("t_cw", "e_cw", "occ_cw")
            self.assertTrue(g2["success"])

            # Worker 1's outbox view MUST immediately reflect CLAIMED from durable storage (not stale UNCLAIMED!)
            self.assertEqual(w1.outbox[("t_cw", "e_cw", "occ_cw")]["dispatch_state"], "CLAIMED")
        finally:
            s1.close()
            s2.close()

    # 4. Durable monotonic observation_sequence survives LRU eviction and process restart
    def test_durable_observation_sequence_monotonic_across_eviction_and_restart(self) -> None:
        s1 = SQLiteStorageEngine(self.db_path)
        try:
            c1 = CoordinatorLedger(storage_engine=s1, max_cache_entries=2)
            plan = c1.create_pre_dispatch_inverse_plan(
                "t_seq", "e_seq", "op_seq", "service_host_ledger_v2", "host_1",
                1, {"balance": 100}, "DELTA", {"delta": 10}, {"delta": -10}
            )
            seqs: list[int] = []
            for v in range(2, 8):
                ev = c1.record_forward_effect_evidence(
                    "t_seq", "e_seq", "op_seq", "service_host_ledger_v2", "host_1", v, plan.plan_digest
                )
                seqs.append(int(ev["observation_sequence"]))
            self.assertEqual(seqs, [1, 2, 3, 4, 5, 6])
            self.assertEqual(len(c1.effect_evidence), 2)
        finally:
            s1.close()

        # Process restart: fresh CoordinatorLedger continues monotonically at 7 (never resets to 1)
        s2 = SQLiteStorageEngine(self.db_path)
        try:
            c2 = CoordinatorLedger(storage_engine=s2, max_cache_entries=2)
            plan_db = s2.get_inverse_plan("plan_op_seq")
            self.assertIsNotNone(plan_db)
            assert plan_db is not None
            ev7 = c2.record_forward_effect_evidence(
                "t_seq", "e_seq", "op_seq", "service_host_ledger_v2", "host_1", 8, plan_db["plan_digest"]
            )
            self.assertEqual(ev7["observation_sequence"], 7)
        finally:
            s2.close()

    # 5. Concurrent two-connection writers assign 40 distinct observation sequences atomically
    def test_concurrent_two_connections_assign_40_distinct_observation_sequences(self) -> None:
        tenant_id, exec_id = "t_race", "e_race"
        init_storage = SQLiteStorageEngine(self.db_path)
        try:
            init_coord = CoordinatorLedger(storage_engine=init_storage)
            plan = init_coord.create_pre_dispatch_inverse_plan(
                tenant_id, exec_id, "op_race", "service_host_ledger_v2", "host_race",
                1, {"balance": 100}, "DELTA", {"delta": 10}, {"delta": -10},
            )
            plan_digest = plan.plan_digest
        finally:
            init_storage.close()

        barrier = threading.Barrier(2)
        returned_seqs: list[int] = []
        errors: list[BaseException] = []
        collect_lock = threading.Lock()

        def worker(worker_id: str) -> None:
            storage = SQLiteStorageEngine(self.db_path)
            try:
                coord = CoordinatorLedger(storage_engine=storage)
                local_seqs: list[int] = []
                barrier.wait()
                for i in range(20):
                    ev = coord.record_forward_effect_evidence(
                        tenant_id=tenant_id,
                        exec_id=exec_id,
                        stable_operation_id=f"op_{worker_id}_{i:02d}",
                        participant_id="service_host_ledger_v2",
                        resource_id="host_race",
                        post_version=i + 2,
                        plan_digest_ref=plan_digest,
                    )
                    local_seqs.append(int(ev["observation_sequence"]))
                with collect_lock:
                    returned_seqs.extend(local_seqs)
            except BaseException as exc:  # noqa: BLE001
                with collect_lock:
                    errors.append(exc)
            finally:
                storage.close()

        t1 = threading.Thread(target=worker, args=("worker_a",))
        t2 = threading.Thread(target=worker, args=("worker_b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(errors, [], f"Concurrent workers raised unexpected errors: {errors}")
        self.assertEqual(len(returned_seqs), 40)
        self.assertEqual(len(set(returned_seqs)), 40)
        self.assertEqual(set(returned_seqs), set(range(1, 41)))

        verify_storage = SQLiteStorageEngine(self.db_path)
        try:
            rows = verify_storage.conn.execute(
                """
                SELECT evidence_id, observation_sequence
                FROM effect_evidence
                WHERE tenant_id = ? AND execution_id = ?
                """,
                (tenant_id, exec_id),
            ).fetchall()
            db_seqs = [int(r["observation_sequence"]) for r in rows]
            self.assertEqual(len(rows), 40)
            self.assertEqual(len(set(db_seqs)), 40)
            self.assertEqual(set(db_seqs), set(range(1, 41)))

            # Verify sequence uniqueness is scoped to (tenant_id, execution_id)
            verify_coord = CoordinatorLedger(storage_engine=verify_storage)
            ev_other_exec = verify_coord.record_forward_effect_evidence(
                tenant_id, "e_other", "op_other_exec", "service_host_ledger_v2", "host_race", 2, plan_digest
            )
            ev_other_tenant = verify_coord.record_forward_effect_evidence(
                "t_other", exec_id, "op_other_tenant", "service_host_ledger_v2", "host_race", 2, plan_digest
            )
            self.assertEqual(ev_other_exec["observation_sequence"], 1)
            self.assertEqual(ev_other_tenant["observation_sequence"], 1)
        finally:
            verify_storage.close()

    # 6. DB-level UNIQUE(tenant_id, execution_id, observation_sequence) & legacy DB migration
    def test_effect_evidence_uniqueness_constraint_idempotency_and_legacy_migration(self) -> None:
        storage = SQLiteStorageEngine(self.db_path)
        try:
            ev1 = {
                "evidence_id": "ev_uniq_1",
                "tenant_id": "t_u",
                "execution_id": "e_u",
                "source_id": "service_host_ledger_v2",
                "stable_operation_id": "op_u1",
                "effect_or_outcome": "EFFECT_CONFIRMED",
                "observed_time": 10,
            }
            rev1 = storage.persist_effect_evidence(ev1, advance_evidence_revision=True)
            self.assertEqual(ev1["observation_sequence"], 1)

            # Replaying the exact same evidence_id is idempotent and does not bump evidence_revision
            ev1_replay = {
                "evidence_id": "ev_uniq_1",
                "tenant_id": "t_u",
                "execution_id": "e_u",
                "source_id": "service_host_ledger_v2",
                "stable_operation_id": "op_u1",
                "effect_or_outcome": "EFFECT_CONFIRMED",
                "observed_time": 10,
            }
            rev_replay = storage.persist_effect_evidence(ev1_replay, advance_evidence_revision=True)
            self.assertEqual(rev_replay, rev1)
            self.assertEqual(ev1_replay["observation_sequence"], 1)

            # Distinct evidence_id colliding on (tenant_id, execution_id, observation_sequence) MUST fail loudly
            ev_collision = {
                "evidence_id": "ev_uniq_collision",
                "tenant_id": "t_u",
                "execution_id": "e_u",
                "source_id": "service_host_ledger_v2",
                "stable_operation_id": "op_u2",
                "effect_or_outcome": "EFFECT_CONFIRMED",
                "observation_sequence": 1,
                "observed_time": 11,
            }
            with self.assertRaises(sqlite3.IntegrityError):
                storage.persist_effect_evidence(ev_collision, advance_evidence_revision=True)
            self.assertIsNone(storage.get_effect_evidence("ev_uniq_collision"))
        finally:
            storage.close()

        # Legacy DB created before UNIQUE(tenant_id, execution_id, observation_sequence) existed gets migrated on init
        legacy_path = os.path.join(self.tmp.name, "legacy_evidence.db")
        raw_conn = sqlite3.connect(legacy_path)
        try:
            raw_conn.execute(
                """
                CREATE TABLE effect_evidence (
                    evidence_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    execution_id TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    stable_operation_id TEXT NOT NULL,
                    request_digest TEXT NOT NULL,
                    effect_or_outcome TEXT NOT NULL,
                    resource_scope TEXT NOT NULL,
                    subject_set_digest TEXT NOT NULL,
                    resource_version INTEGER NOT NULL,
                    observation_sequence INTEGER NOT NULL,
                    contract_revision INTEGER NOT NULL,
                    closure_data TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    signature TEXT NOT NULL,
                    admitted INTEGER NOT NULL DEFAULT 1,
                    valid_until INTEGER NOT NULL DEFAULT 100,
                    plan_digest_ref TEXT NOT NULL DEFAULT '',
                    payload TEXT NOT NULL DEFAULT '{}',
                    observed_time INTEGER NOT NULL
                )
                """
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        migrated = SQLiteStorageEngine(legacy_path)
        try:
            migrated.persist_effect_evidence(
                {
                    "evidence_id": "ev_leg_1",
                    "tenant_id": "t_leg",
                    "execution_id": "e_leg",
                    "source_id": "src",
                    "stable_operation_id": "op1",
                    "effect_or_outcome": "OK",
                }
            )
            with self.assertRaises(sqlite3.IntegrityError):
                migrated.persist_effect_evidence(
                    {
                        "evidence_id": "ev_leg_dup",
                        "tenant_id": "t_leg",
                        "execution_id": "e_leg",
                        "source_id": "src",
                        "stable_operation_id": "op2",
                        "effect_or_outcome": "OK",
                        "observation_sequence": 1,
                    }
                )
        finally:
            migrated.close()

    # 7. Strict validation of cache/buffer bounds
    def test_bounded_structures_reject_invalid_sizes(self) -> None:
        for bad in (0, -5, True):
            with self.assertRaises(ValueError):
                BoundedLRUCache(max_size=bad)
            with self.assertRaises(ValueError):
                BoundedEventLog(max_size=bad)
            with self.assertRaises(ValueError):
                CreditExposureManager(max_history_per_account=bad)

    # 8. Single-transaction atomic compile_workflow() and mark_dispatched() (M3 hardening)
    def test_atomic_compile_workflow_and_mark_dispatched_single_commit(self) -> None:
        with SQLiteStorageEngine(self.db_path) as storage:
            coord = CoordinatorLedger(storage_engine=storage)
            commits: list[str] = []

            def tracer(sql: str) -> None:
                if sql.strip().upper().startswith("COMMIT"):
                    commits.append(sql.strip())

            graph = {
                "graph_revision": 1,
                "predecessor": {
                    "operation_id": "op_atomic_1",
                    "obligation_id": "ORIG_ATOMIC",
                    "participant_id": "service_native_fenced_v1",
                    "predicate_id": "PRED_ATOMIC",
                    "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT",
                    "subjects": ["res_1"],
                },
                "successors": [
                    {
                        "successor_id": "s1",
                        "obligation_id": "DEP_ATOMIC_1",
                        "participant_id": "service_notification_v1",
                        "validity_mode": "DISPATCH_GUARDED",
                        "accepted_alternatives": [],
                    },
                    {
                        "successor_id": "s2",
                        "obligation_id": "DEP_ATOMIC_2",
                        "participant_id": "service_notification_v1",
                        "validity_mode": "DISPATCH_GUARDED",
                        "accepted_alternatives": [],
                    },
                ],
            }
            policy = {"policy_revision": 1, "alternatives": []}

            storage.conn.set_trace_callback(tracer)
            commits.clear()
            res = coord.compile_workflow("t_m3", "e_m3_ok", graph, policy)
            storage.conn.set_trace_callback(None)
            self.assertTrue(res.success)
            # Exactly 1 COMMIT for compiled_plan + execution + all 3 obligations, plus 1 for event_log
            self.assertEqual(len(commits), 2)
            self.assertEqual(
                set(storage.get_all_obligations("t_m3", "e_m3_ok").keys()),
                {"ORIG_ATOMIC", "DEP_ATOMIC_1", "DEP_ATOMIC_2"},
            )

            # Verify single-transaction rollback on failure inside atomic_persist_compiled_workflow
            # (malformed obligation missing required key forces exception mid-loop -> zero partial rows!)
            with self.assertRaises(KeyError):
                storage.atomic_persist_compiled_workflow(
                    tenant_id="t_m3",
                    exec_id="e_m3_fail",
                    graph_revision=1,
                    policy_revision=1,
                    manifest_revision=1,
                    compilation_digest="dig_fail",
                    plan_payload={"k": "v"},
                    obligations=[
                        {
                            "obligation_id": "OB_OK",
                            "ob_type": "ORIGINAL_EFFECT",
                            "subject_scope": {},
                            "predicate_name": "P",
                            "state": "OPEN",
                            "resolution_verifier": "VERIFIER_RESOURCE_REASSIGNMENT",
                            "owner_id": "COORDINATOR",
                        },
                        {"obligation_id": "OB_BROKEN"},  # missing ob_type -> raises mid-tx
                    ],
                    sim_time=1,
                )
            self.assertIsNone(storage.get_latest_compiled_plan("t_m3", "e_m3_fail"))
            self.assertEqual(storage.get_all_obligations("t_m3", "e_m3_fail"), {})

            # Verify mark_dispatched atomically updates outbox AND consumes lot in 1 COMMIT (+1 event_log)
            coord.exposure_manager.initialize_account("pay_m3", 100, "USD", tenant_id="t_m3")
            coord.exposure_manager.register_evidence_lot(
                "lot_m3",
                "t_m3",
                "ISSUER_BANK_POSTING_AUTHORITY_V1",
                "eff_m3",
                "USD",
                100,
                "ev_m3",
                state="FINAL",
                subject_scope={"payment_id": "pay_m3"},
                sim_time=1,
            )
            pm3 = {
                "payment_id": "pay_m3",
                "amount": 100,
                "currency": "USD",
                "idempotency_key": "ik_m3",
                "evidence_lot_id": "lot_m3",
            }
            tok = coord.issue_authorization_token("t_m3", "e_m3_md", "occ_m3", "processor_pay_v1", "refund", pm3, expiry=100)
            self.assertTrue(
                coord.gateway.authorize(
                    "t_m3", "e_m3_md", tok, "occ_m3", "processor_pay_v1", "refund", pm3, "PARTICIPANT_GUARDED", deadline=100
                )["success"]
            )
            self.assertTrue(coord.gate2_claim("t_m3", "e_m3_md", "occ_m3")["success"])

            storage.conn.set_trace_callback(tracer)
            commits.clear()
            md = coord.mark_dispatched("t_m3", "e_m3_md", "occ_m3")
            storage.conn.set_trace_callback(None)
            self.assertTrue(md["success"])
            # Exactly 1 COMMIT for outbox + lot_allocations, plus 1 for event_log
            self.assertEqual(len(commits), 2)
            alloc_row = storage.conn.execute(
                "SELECT state FROM lot_allocations WHERE successor_occurrence_id = ?",
                ("occ_m3",),
            ).fetchone()
            assert alloc_row is not None
            self.assertEqual(alloc_row["state"], "CONSUMED")

    # 9. Thread-safe monotonic _token_seq under concurrent token issuance
    def test_concurrent_token_issuance_produces_distinct_token_ids(self) -> None:
        with SQLiteStorageEngine(self.db_path) as storage:
            coord = CoordinatorLedger(storage_engine=storage)
            barrier = threading.Barrier(4)
            issued_ids: list[str] = []
            lock = threading.Lock()

            def worker(idx: int) -> None:
                barrier.wait()
                local: list[str] = []
                for j in range(15):
                    tok = coord.issue_authorization_token(
                        "t_tok", "e_tok", f"occ_{idx}_{j}", "processor_pay_v1", "refund",
                        {"payment_id": "p", "amount": 10}, expiry=100,
                    )
                    local.append(tok["token_id"])
                with lock:
                    issued_ids.extend(local)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(len(issued_ids), 60)
            self.assertEqual(len(set(issued_ids)), 60)
            self.assertEqual(coord._token_seq, 60)


if __name__ == "__main__":
    unittest.main()
