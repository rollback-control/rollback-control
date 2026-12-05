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
import tempfile
import unittest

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

        # Unregistered PostgreSQL DSN fails cleanly with informative ImportError (no runtime dependency required)
        with self.assertRaises(ImportError):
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

    # 5. Strict validation of cache/buffer bounds
    def test_bounded_structures_reject_invalid_sizes(self) -> None:
        for bad in (0, -5, True):
            with self.assertRaises(ValueError):
                BoundedLRUCache(max_size=bad)
            with self.assertRaises(ValueError):
                BoundedEventLog(max_size=bad)
            with self.assertRaises(ValueError):
                CreditExposureManager(max_history_per_account=bad)


if __name__ == "__main__":
    unittest.main()
