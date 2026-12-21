"""
Phase 3 Production Security, ClockAuthority, and Unified AdapterRegistry Regression Tests:
1. Durable trust-registry key revocation atomically advancing `trust_registry_epoch`
   and rejecting historical witnesses signed by revoked keys across restarts ([0045], Claims 6, 18).
2. Pluggable custom EvidenceSigner protocol (asymmetric/KMS-ready signing & verification).
3. Pluggable ClockAuthority (MonotonicClockAuthority rollback/drift detection + fail-closed
   Gate 1, Gate 2, and retry rejection under clock uncertainty per [0073]).
4. Unified AdapterRegistry + TransportPolicy guardrails disabling implicit retries/redirects
   on single-attempt endpoints ([0075]) + zero-arg gateway dispatch/retry/reconciliation.
5. 17-table SQLite/PostgreSQL DDL parity including `trust_keys` and `processor_refund_confirmations`.
"""

import hashlib
import os
import tempfile
import unittest

from rollback_control.adapters import (
    AdapterRegistry,
    HostLedgerAdapter,
    NotificationGatewayAdapter,
    PaymentProcessorAdapter,
    TransportPolicy,
    WorkItemAdapter,
)
from rollback_control.core.clock import (
    ClockAuthority,
    MonotonicClockAuthority,
    SimulationClock,
)
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import (
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
)
from rollback_control.core.security import EvidenceSigner, HMACKeyProvider
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage import MYSQL_DDL, POSTGRES_DDL, SQLITE_DDL, SQLiteStorageEngine


class _CustomAsymmetricStubSigner:
    """Custom EvidenceSigner stub simulating an asymmetric/KMS signer backend."""

    def __init__(self, key_map: dict[str, bytes]):
        self._keys = dict(key_map)

    @property
    def algorithm(self) -> str:
        return "ED25519-KMS-STUB"

    def has_key(self, key_id: str) -> bool:
        return key_id in self._keys

    def sign(self, key_id: str, payload: bytes) -> str:
        return hashlib.sha512(self._keys[key_id] + b"::" + payload).hexdigest()

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        if key_id not in self._keys:
            return False
        return self.sign(key_id, payload) == signature


class TestPhase3SecurityClockRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "phase3.db")
        self.storage = SQLiteStorageEngine(self.db_path)
        self.coord = CoordinatorLedger(storage_engine=self.storage)

    def tearDown(self) -> None:
        self.storage.close()
        self.tmp.cleanup()

    # 1. Durable key revocation + atomic trust_registry_epoch bump + historical witness rejection
    def test_durable_key_revocation_bumps_trust_epoch_and_blocks_witnesses_and_gates(self) -> None:
        shared_keys = dict(self.coord.verifier_registry._key_secrets)
        self.coord.exposure_manager.initialize_account("pay_rev", 400, "USD", tenant_id="t_rev")
        p1 = {"payment_id": "pay_rev", "amount": 100, "currency": "USD", "idempotency_key": "ik_r1"}
        p2 = {"payment_id": "pay_rev", "amount": 100, "currency": "USD", "idempotency_key": "ik_r2"}

        tok1 = self.coord.issue_authorization_token("t_rev", "e_rev", "occ_r1", "processor_pay_v1", "refund", p1, expiry=100)
        tok2 = self.coord.issue_authorization_token("t_rev", "e_rev", "occ_r2", "processor_pay_v1", "refund", p2, expiry=100)
        self.assertTrue(
            self.coord.gateway.authorize("t_rev", "e_rev", tok1, "occ_r1", "processor_pay_v1", "refund", p1, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )

        # Historical witness signed BEFORE revocation (claiming observed_time=1)
        _, _, dig = compute_subject_set_digest(["res_rev"])
        wi_tree = PredicateNode(
            "LEAF",
            PredicateLeaf("VERIFIER_WORK_ITEM_HANDOFF", "WORK_ITEM_AUTHORITY_V1", "t_rev", dig, "status", "TYPED_EQUALITY", "OPEN"),
        )
        early_ev = self.coord.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
            {
                "tenant_id": "t_rev",
                "ticket_id": "tk_early",
                "assigned_owner": "ops_1",
                "subject_set_digest": dig,
                "status": "OPEN",
                "observed_time": 1,
                "valid_until": 100,
            },
        )
        self.assertTrue(
            self.coord.verifier_registry.verify_evidence("service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", wi_tree, early_ev, current_time=5)[0]
        )

        # Revoke key_work_item_v1 atomically
        self.coord.sim_time = 10
        epoch_before = self.coord.trust_registry_epoch
        new_epoch = self.coord.revoke_signing_key("service_work_item_v1", "key_work_item_v1", reason="compromised_key")
        self.assertEqual(new_epoch, epoch_before + 1)
        self.assertEqual(self.coord.trust_registry_epoch, epoch_before + 1)

        # Historical witness signed by revoked key MUST be rejected ([0045])
        ok_after, reason_after = self.coord.verifier_registry.verify_evidence(
            "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", wi_tree, early_ev, current_time=10
        )
        self.assertFalse(ok_after)
        self.assertIn("SIGNING_KEY_REVOKED", reason_after)

        # Gate 1 rejects pre-revocation token; Gate 2 blocks pre-revocation unclaimed outbox row
        g1_stale = self.coord.gateway.authorize("t_rev", "e_rev", tok2, "occ_r2", "processor_pay_v1", "refund", p2, "PARTICIPANT_GUARDED", deadline=100)
        self.assertFalse(g1_stale["success"])
        self.assertEqual(g1_stale["error"], "TRUST_REGISTRY_EPOCH_MISMATCH")

        g2_stale = self.coord.gate2_claim("t_rev", "e_rev", "occ_r1")
        self.assertFalse(g2_stale["success"])
        self.assertEqual(g2_stale["state"], "STALE_BLOCKED")
        self.assertEqual(g2_stale["error"], "REVISION_GUARD_FAILED")

        # Revocation persists across restart!
        s2 = SQLiteStorageEngine(self.db_path)
        try:
            c2 = CoordinatorLedger(storage_engine=s2, verifier_key_secrets=shared_keys)
            ok_restart, reason_restart = c2.verifier_registry.verify_evidence(
                "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", wi_tree, early_ev, current_time=12
            )
            self.assertFalse(ok_restart)
            self.assertIn("SIGNING_KEY_REVOKED", reason_restart)
        finally:
            s2.close()

    # 2. Pluggable custom EvidenceSigner protocol (asymmetric/KMS hook)
    def test_pluggable_custom_evidence_signer(self) -> None:
        self.assertIsInstance(HMACKeyProvider(), EvidenceSigner)
        custom_signer = _CustomAsymmetricStubSigner({"key_work_item_v1": b"asymmetric_pub_priv_stub"})
        self.assertIsInstance(custom_signer, EvidenceSigner)

        c_custom = CoordinatorLedger(storage_engine=self.storage, evidence_signer=custom_signer)
        _, _, dig = compute_subject_set_digest(["res_sig"])
        tree = PredicateNode(
            "LEAF",
            PredicateLeaf("VERIFIER_WORK_ITEM_HANDOFF", "WORK_ITEM_AUTHORITY_V1", "t_sig", dig, "status", "TYPED_EQUALITY", "OPEN"),
        )
        signed = c_custom.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
            {
                "tenant_id": "t_sig",
                "ticket_id": "tk_sig",
                "assigned_owner": "ops_1",
                "subject_set_digest": dig,
                "status": "OPEN",
                "observed_time": 0,
                "valid_until": 100,
            },
        )
        self.assertEqual(signed["sig_alg"], "ED25519-KMS-STUB")
        self.assertTrue(
            c_custom.verifier_registry.verify_evidence("service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", tree, signed, current_time=5)[0]
        )

        tampered = dict(signed, assigned_owner="evil_owner")
        self.assertFalse(
            c_custom.verifier_registry.verify_evidence("service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", tree, tampered, current_time=5)[0]
        )

    # 3. Pluggable ClockAuthority: MonotonicClockAuthority rollback/drift detection + fail-closed gates
    def test_clock_authority_rollback_and_uncertainty_fail_closed(self) -> None:
        self.assertIsInstance(SimulationClock(), ClockAuthority)

        mono_val = [100.0]
        wall_val = [1_700_000_000.0]
        prod_clock = MonotonicClockAuthority(
            max_wall_drift_sec=5.0,
            monotonic_fn=lambda: mono_val[0],
            wall_fn=lambda: wall_val[0],
        )
        self.assertIsInstance(prod_clock, ClockAuthority)

        # Normal advancement
        mono_val[0] = 110.0
        wall_val[0] = 1_700_000_010.0
        instant, ok, reason = prod_clock.check_instant()
        self.assertTrue(ok)
        self.assertEqual(reason, "OK")
        self.assertEqual(instant, 1_700_000_010)

        # Wall-clock rollback > 5s fails closed!
        wall_val[0] = 1_699_999_990.0
        _, ok_rb, reason_rb = prod_clock.check_instant()
        self.assertFalse(ok_rb)
        self.assertEqual(reason_rb, "WALL_CLOCK_ROLLBACK_DETECTED")

        # Forward wall-clock jump > 5s fails closed!
        wall_val[0] = 1_700_000_100.0
        _, ok_drift, reason_drift = prod_clock.check_instant()
        self.assertFalse(ok_drift)
        self.assertEqual(reason_drift, "CLOCK_DRIFT_UNCERTAINTY_EXCEEDED")

        # Manual sim_time mutation rejected on production MonotonicClockAuthority
        c_prod = CoordinatorLedger(storage_engine=self.storage, clock=prod_clock)
        with self.assertRaises(TypeError):
            c_prod.sim_time = 999

        # Fail-closed Gate 1, Gate 2, and automatic retry under SimulationClock uncertainty
        sim_clock = SimulationClock(initial_time=10)
        c_clk = CoordinatorLedger(storage_engine=self.storage, clock=sim_clock)
        c_clk.exposure_manager.initialize_account("pay_clk", 400, "USD", tenant_id="t_clk")
        p_clk = {"payment_id": "pay_clk", "amount": 200, "currency": "USD", "idempotency_key": "ik_clk"}
        tok_ok = c_clk.issue_authorization_token("t_clk", "e_clk", "occ_clk_1", "processor_pay_v1", "refund", p_clk, expiry=100)
        self.assertTrue(
            c_clk.gateway.authorize("t_clk", "e_clk", tok_ok, "occ_clk_1", "processor_pay_v1", "refund", p_clk, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )

        # Inject clock uncertainty -> Gate 1 & Gate 2 fail closed without claiming
        sim_clock.inject_uncertainty("NTP_UNBOUNDED_DRIFT")
        tok_blk = c_clk.issue_authorization_token("t_clk", "e_clk", "occ_clk_2", "processor_pay_v1", "refund", p_clk, expiry=100)
        g1_clk = c_clk.gateway.authorize("t_clk", "e_clk", tok_blk, "occ_clk_2", "processor_pay_v1", "refund", p_clk, "PARTICIPANT_GUARDED", deadline=100)
        self.assertFalse(g1_clk["success"])
        self.assertEqual(g1_clk["error"], "CLOCK_AUTHORITY_UNTRUSTWORTHY")

        g2_clk = c_clk.gate2_claim("t_clk", "e_clk", "occ_clk_1")
        self.assertFalse(g2_clk["success"])
        self.assertEqual(g2_clk["error"], "CLOCK_AUTHORITY_UNTRUSTWORTHY")
        # Row stays UNCLAIMED (not claimed on unproven clock)
        self.assertEqual(c_clk.outbox[("t_clk", "e_clk", "occ_clk_1")]["dispatch_state"], "UNCLAIMED")

        # Once clock recovers, Gate 2 succeeds cleanly
        sim_clock.clear_uncertainty()
        self.assertTrue(c_clk.gate2_claim("t_clk", "e_clk", "occ_clk_1")["success"])

        # And retry fails closed if clock becomes untrustworthy again
        c_clk.record_operation_timeout_unknown("t_clk", "e_clk", "occ_clk_1")
        sim_clock.inject_uncertainty("CLOCK_STEP_UNCERTAIN")
        retry_clk = c_clk.dispatch_automatic_retry("t_clk", "e_clk", "occ_clk_1", initial_dispatch_time=10, remaining_delay_bound_sec=5.0)
        self.assertFalse(retry_clk["success"])
        self.assertEqual(retry_clk["error"], "CLOCK_AUTHORITY_UNTRUSTWORTHY")

    # 4. Unified AdapterRegistry & TransportPolicy enforcement ([0075], Claim 16)
    def test_adapter_registry_transport_policy_and_zero_arg_dispatch(self) -> None:
        sim = SimulatorGroundTruth()
        sim.bind_gateway(self.coord.gateway)

        notif_ad = NotificationGatewayAdapter(sim, ledger=self.coord)
        wi_ad = WorkItemAdapter(sim, ledger=self.coord)
        proc_ad = PaymentProcessorAdapter(sim, ledger=self.coord)
        host_ad = HostLedgerAdapter(sim, ledger=self.coord)

        # Single-attempt / non-idempotent endpoints strictly reject implicit retries & redirects ([0075])
        with self.assertRaises(ValueError):
            self.coord.gateway.register_adapter(notif_ad, TransportPolicy(allow_implicit_retries=True))
        with self.assertRaises(ValueError):
            self.coord.gateway.register_adapter(wi_ad, TransportPolicy(allow_redirects=True))
        with self.assertRaises(ValueError):
            TransportPolicy(timeout_sec=0)

        # Register all 4 adapters with safe default TransportPolicy (TLS=True, retries=False, redirects=False)
        for ad in (proc_ad, host_ad, wi_ad, notif_ad):
            self.coord.gateway.register_adapter(ad)

        self.assertEqual(
            self.coord.gateway.adapter_registry.list_participants(),
            ["processor_pay_v1", "service_host_ledger_v2", "service_notification_v1", "service_work_item_v1"],
        )
        self.assertIsInstance(self.coord.gateway.adapter_registry, AdapterRegistry)

        # End-to-end dispatch, retry, and reconciliation using ONLY the gateway's registered adapter (adapter_or_simulator=None!)
        self.coord.exposure_manager.initialize_account("pay_tx_901", 400, "USD", tenant_id="t_reg")
        self.coord.sim_time = 1
        params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "ik_reg_1"}
        tok = self.coord.issue_authorization_token("t_reg", "e_reg", "occ_reg_1", "processor_pay_v1", "refund", params, expiry=100)
        self.assertTrue(
            self.coord.gateway.authorize("t_reg", "e_reg", tok, "occ_reg_1", "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100)["success"]
        )
        self.assertTrue(self.coord.gate2_claim("t_reg", "e_reg", "occ_reg_1")["success"])

        submit_res = self.coord.gateway.submit_claimed_outbox_record("t_reg", "e_reg", "occ_reg_1")
        self.assertTrue(submit_res["success"])
        self.assertEqual(sim.payments["pay_tx_901"]["refunded_amount"], 400)

        # Simulate timeout -> automatic retry via registered adapter (deduplicated!) -> reconciliation via adapter.query_status
        self.coord.sim_time = 10
        self.coord.record_operation_timeout_unknown("t_reg", "e_reg", "occ_reg_1")
        self.coord.sim_time = 20
        retry_res = self.coord.dispatch_automatic_retry(
            "t_reg", "e_reg", "occ_reg_1", initial_dispatch_time=1, remaining_delay_bound_sec=5.0, safety_margin_sec=1.0
        )
        self.assertTrue(retry_res["success"])
        self.assertEqual(sim.payments["pay_tx_901"]["refunded_amount"], 400)

        recon = self.coord.reconcile_uncertain_occurrence("t_reg", "e_reg", "occ_reg_1")
        self.assertTrue(recon["success"])
        self.assertEqual(recon["reconciliation_type"], "AUTHORITATIVE_QUERY")
        self.assertFalse(recon["replacement_effect_created"])

    # 5. 20-table DDL parity check (SQLite, PostgreSQL, and MySQL DDLs declare identical 20 tables)
    def test_17_table_ddl_parity_includes_trust_keys_and_refund_confirmations(self) -> None:
        import re

        sqlite_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SQLITE_DDL))
        postgres_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", POSTGRES_DDL))
        mysql_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", MYSQL_DDL))
        self.assertEqual(sqlite_tables, postgres_tables)
        self.assertEqual(sqlite_tables, mysql_tables)
        self.assertEqual(len(sqlite_tables), 20)
        self.assertIn("trust_keys", sqlite_tables)
        self.assertIn("processor_refund_confirmations", sqlite_tables)
        self.assertIn("refund_trace_references", sqlite_tables)
        self.assertIn("held_credit_reviews", sqlite_tables)
        self.assertIn("run_traces", sqlite_tables)


if __name__ == "__main__":
    unittest.main()
