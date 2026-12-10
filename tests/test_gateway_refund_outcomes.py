"""
Regression tests for CredentialHoldingGateway processor refund outcomes:
1. Accepted refund (200) -> marks DISPATCHED and returns success=True.
2. Definitive rejection (404 PAYMENT_NOT_FOUND, both direct mock processor & PaymentProcessorAdapter) ->
   records that the request was sent (DISPATCHED, VERIFIED_NO_EFFECT, REJECTED) and reports
   success=False with the processor's error to the caller.
3. Timeout (TimeoutError and 408/504 responses) -> leaves remote_effect_state=UNKNOWN and
   outcome_state=UNKNOWN for authoritative reconciliation.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any

from rollback_control.adapters.payment_processor import PaymentProcessorAdapter
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import DispatchState, RemoteEffectState
from rollback_control.core.observability import METRIC_DISPATCH_OUTCOMES, InMemoryTelemetrySink
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage import SQLiteStorageEngine


def _authorize_and_claim_refund(
    coord: CoordinatorLedger,
    *,
    tenant_id: str,
    exec_id: str,
    occ_id: str,
    payment_id: str,
    amount: int,
    idemp_key: str,
    deadline: int = 100,
) -> None:
    params = {
        "payment_id": payment_id,
        "amount": amount,
        "currency": "USD",
        "idempotency_key": idemp_key,
    }
    tok = coord.issue_authorization_token(
        tenant_id,
        exec_id,
        occ_id,
        "processor_pay_v1",
        "refund",
        params,
        expiry=deadline,
    )
    g1 = coord.gateway.authorize(
        tenant_id,
        exec_id,
        tok,
        occ_id,
        "processor_pay_v1",
        "refund",
        params,
        "PARTICIPANT_GUARDED",
        deadline=deadline,
    )
    assert g1["success"], f"Gate 1 unexpectedly failed: {g1}"
    g2 = coord.gate2_claim(tenant_id, exec_id, occ_id)
    assert g2["success"], f"Gate 2 unexpectedly failed: {g2}"


class TestGatewayRefundOutcomes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "gateway_outcomes.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_accepted_refund_records_dispatched_and_returns_success(self) -> None:
        sink = InMemoryTelemetrySink()
        storage = SQLiteStorageEngine(self.db_path)
        try:
            sim = SimulatorGroundTruth()
            coord = CoordinatorLedger(storage_engine=storage, telemetry=sink)
            sim.bind_gateway(coord.gateway)
            coord.sim_time = 15

            sim.seed_payment("pay_accepted", original_amount=400, currency="USD")
            coord.exposure_manager.initialize_account("pay_accepted", 400, "USD", tenant_id="t1")

            _authorize_and_claim_refund(
                coord,
                tenant_id="t1",
                exec_id="e_acc",
                occ_id="occ_acc",
                payment_id="pay_accepted",
                amount=100,
                idemp_key="ik_accepted",
            )

            res = coord.gateway.submit_claimed_outbox_record("t1", "e_acc", "occ_acc", sim)
            self.assertTrue(res["success"])
            self.assertEqual(res["status_code"], 200)
            self.assertEqual(res["delivery_result"]["status_code"], 200)
            self.assertEqual(res["delivery_result"]["data"]["amount"], 100)
            self.assertEqual(sim.payments["pay_accepted"]["refunded_amount"], 100)

            row = storage.get_outbox_row("t1", "e_acc", "occ_acc")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["dispatch_state"], DispatchState.DISPATCHED.value)
            self.assertEqual(row["dispatched_at"], 15)
            self.assertEqual(row["outcome_state"], "ACCEPTED")
            self.assertEqual(sink.counter_value(METRIC_DISPATCH_OUTCOMES, {"outcome": "dispatched"}), 1)
        finally:
            storage.close()

    def test_definitive_rejection_404_records_sent_and_reports_rejection_to_caller(self) -> None:
        sink = InMemoryTelemetrySink()
        storage = SQLiteStorageEngine(self.db_path)
        try:
            sim = SimulatorGroundTruth()
            coord = CoordinatorLedger(storage_engine=storage, telemetry=sink)
            sim.bind_gateway(coord.gateway)
            coord.sim_time = 22

            # Exposure account exists locally, but payment does NOT exist on the mock processor -> 404 PAYMENT_NOT_FOUND
            coord.exposure_manager.initialize_account("pay_missing_sim", 400, "USD", tenant_id="t1")
            coord.exposure_manager.initialize_account("pay_missing_adapter", 400, "USD", tenant_id="t1")

            # 1. Direct simulator path
            _authorize_and_claim_refund(
                coord,
                tenant_id="t1",
                exec_id="e_rej",
                occ_id="occ_rej_sim",
                payment_id="pay_missing_sim",
                amount=100,
                idemp_key="ik_rej_sim",
            )
            res = coord.gateway.submit_claimed_outbox_record("t1", "e_rej", "occ_rej_sim", sim)
            self.assertFalse(res["success"])
            self.assertEqual(res["error"], "PAYMENT_NOT_FOUND")
            self.assertEqual(res["status_code"], 404)
            self.assertEqual(res["delivery_result"], {"status_code": 404, "error": "PAYMENT_NOT_FOUND"})

            row = storage.get_outbox_row("t1", "e_rej", "occ_rej_sim")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["dispatch_state"], DispatchState.DISPATCHED.value)
            self.assertEqual(row["dispatched_at"], 22)
            self.assertEqual(row["remote_effect_state"], RemoteEffectState.VERIFIED_NO_EFFECT.value)
            self.assertEqual(row["outcome_state"], "REJECTED")

            # Must not be counted as a successful dispatch in metrics
            self.assertEqual(sink.counter_value(METRIC_DISPATCH_OUTCOMES, {"outcome": "dispatched"}), 0)
            self.assertEqual(
                sink.counter_value(
                    METRIC_DISPATCH_OUTCOMES,
                    {"outcome": "rejected", "reason": "PAYMENT_NOT_FOUND"},
                ),
                1,
            )

            # Already recorded as DISPATCHED; cannot be submitted a second time
            res_dup = coord.gateway.submit_claimed_outbox_record("t1", "e_rej", "occ_rej_sim", sim)
            self.assertFalse(res_dup["success"])
            self.assertEqual(res_dup["error"], "OUTBOX_RECORD_NOT_CLAIMED")

            # 2. PaymentProcessorAdapter path behaves identically on 404 PAYMENT_NOT_FOUND
            _authorize_and_claim_refund(
                coord,
                tenant_id="t1",
                exec_id="e_rej",
                occ_id="occ_rej_adapter",
                payment_id="pay_missing_adapter",
                amount=100,
                idemp_key="ik_rej_adapter",
            )
            adapter = PaymentProcessorAdapter(sim, ledger=coord)
            res_ad = coord.gateway.submit_claimed_outbox_record("t1", "e_rej", "occ_rej_adapter", adapter)
            self.assertFalse(res_ad["success"])
            self.assertEqual(res_ad["error"], "PAYMENT_NOT_FOUND")
            self.assertEqual(res_ad["status_code"], 404)
            row_ad = storage.get_outbox_row("t1", "e_rej", "occ_rej_adapter")
            self.assertIsNotNone(row_ad)
            assert row_ad is not None
            self.assertEqual(row_ad["dispatch_state"], DispatchState.DISPATCHED.value)
            self.assertEqual(row_ad["remote_effect_state"], RemoteEffectState.VERIFIED_NO_EFFECT.value)
            self.assertEqual(row_ad["outcome_state"], "REJECTED")
        finally:
            storage.close()

    def test_timeout_leaves_remote_outcome_unknown_for_reconciliation(self) -> None:
        storage = SQLiteStorageEngine(self.db_path)
        try:
            sim = SimulatorGroundTruth()
            coord = CoordinatorLedger(storage_engine=storage)
            sim.bind_gateway(coord.gateway)
            coord.sim_time = 10

            sim.seed_payment("pay_timeout_1", original_amount=400, currency="USD")
            sim.seed_payment("pay_timeout_2", original_amount=400, currency="USD")
            coord.exposure_manager.initialize_account("pay_timeout_1", 400, "USD", tenant_id="t1")
            coord.exposure_manager.initialize_account("pay_timeout_2", 400, "USD", tenant_id="t1")

            # Case A: Transport TimeoutError after request may have reached processor
            class _CommitThenTimeoutProcessor:
                def processor_execute_refund(self, **kwargs: Any) -> dict[str, Any]:
                    # Simulate processor committing the refund while the HTTP response is lost
                    sim.processor_execute_refund(**kwargs)
                    raise TimeoutError("socket read timed out after commit")

            _authorize_and_claim_refund(
                coord,
                tenant_id="t1",
                exec_id="e_to",
                occ_id="occ_to_exc",
                payment_id="pay_timeout_1",
                amount=100,
                idemp_key="ik_to_exc",
            )
            res_exc = coord.gateway.submit_claimed_outbox_record(
                "t1", "e_to", "occ_to_exc", _CommitThenTimeoutProcessor()
            )
            self.assertFalse(res_exc["success"])
            self.assertIn("PARTICIPANT_TRANSPORT_ERROR", res_exc["error"])

            row_exc = storage.get_outbox_row("t1", "e_to", "occ_to_exc")
            self.assertIsNotNone(row_exc)
            assert row_exc is not None
            self.assertEqual(row_exc["dispatch_state"], DispatchState.DISPATCHED_PENDING.value)
            self.assertEqual(row_exc["remote_effect_state"], RemoteEffectState.UNKNOWN.value)
            self.assertEqual(row_exc["outcome_state"], "UNKNOWN")

            # Authoritative reconciliation queries processor using stored idempotency key without creating a replacement effect
            recon = coord.reconcile_uncertain_occurrence("t1", "e_to", "occ_to_exc", sim)
            self.assertTrue(recon["success"])
            self.assertFalse(recon["replacement_effect_created"])
            self.assertEqual(recon["query_result"]["status_code"], 200)
            self.assertEqual(recon["query_result"]["data"]["amount"], 100)

            # Case B: HTTP 504 Gateway Timeout response leaves remote outcome UNKNOWN
            class _GatewayTimeout504Processor:
                def processor_execute_refund(self, **kwargs: Any) -> dict[str, Any]:
                    return {"status_code": 504, "error": "GATEWAY_TIMEOUT"}

            _authorize_and_claim_refund(
                coord,
                tenant_id="t1",
                exec_id="e_to",
                occ_id="occ_to_504",
                payment_id="pay_timeout_2",
                amount=100,
                idemp_key="ik_to_504",
            )
            res_504 = coord.gateway.submit_claimed_outbox_record(
                "t1", "e_to", "occ_to_504", _GatewayTimeout504Processor()
            )
            self.assertFalse(res_504["success"])
            self.assertEqual(res_504["error"], "GATEWAY_TIMEOUT")
            row_504 = storage.get_outbox_row("t1", "e_to", "occ_to_504")
            self.assertIsNotNone(row_504)
            assert row_504 is not None
            self.assertEqual(row_504["dispatch_state"], DispatchState.DISPATCHED_PENDING.value)
            self.assertEqual(row_504["remote_effect_state"], RemoteEffectState.UNKNOWN.value)
            self.assertEqual(row_504["outcome_state"], "UNKNOWN")
        finally:
            storage.close()

    def test_definitive_rejection_404_releases_exposure_and_lot_reservations_for_followup_refund(self) -> None:
        storage = SQLiteStorageEngine(self.db_path)
        try:
            sim = SimulatorGroundTruth()
            coord = CoordinatorLedger(storage_engine=storage)
            sim.bind_gateway(coord.gateway)
            coord.sim_time = 10

            # Cap = 100, FINAL evidence lot = 100; payment NOT yet seeded in simulator -> 404 PAYMENT_NOT_FOUND
            coord.exposure_manager.initialize_account("pay_rel", 100, "USD", tenant_id="t1")
            coord.exposure_manager.register_evidence_lot(
                "lot_rel",
                "t1",
                "ISSUER_BANK_POSTING_AUTHORITY_V1",
                "eff_rel",
                "USD",
                100,
                "ev_rel",
                state="FINAL",
                subject_scope={"payment_id": "pay_rel"},
                sim_time=5,
            )

            p1 = {
                "payment_id": "pay_rel",
                "amount": 100,
                "currency": "USD",
                "idempotency_key": "ik_rel_1",
                "evidence_lot_id": "lot_rel",
            }
            tok1 = coord.issue_authorization_token("t1", "e_rel", "occ_rel_1", "processor_pay_v1", "refund", p1, expiry=100)
            self.assertTrue(
                coord.gateway.authorize(
                    "t1", "e_rel", tok1, "occ_rel_1", "processor_pay_v1", "refund", p1, "PARTICIPANT_GUARDED", deadline=100
                )["success"]
            )
            self.assertTrue(coord.gate2_claim("t1", "e_rel", "occ_rel_1")["success"])

            res_404 = coord.gateway.submit_claimed_outbox_record("t1", "e_rel", "occ_rel_1", sim)
            self.assertFalse(res_404["success"])
            self.assertEqual(res_404["status_code"], 404)
            self.assertEqual(res_404["error"], "PAYMENT_NOT_FOUND")

            # Both credit_exposure_ledger.refund_pending and lot_allocations must be released atomically
            exp = storage.get_credit_exposure("pay_rel", tenant_id="t1")
            assert exp is not None
            self.assertEqual(exp["refund_pending"], 0)
            self.assertEqual(exp["retained_overlap_exposure"], 0)
            alloc = storage.conn.execute(
                "SELECT state FROM lot_allocations WHERE successor_occurrence_id = ?",
                ("occ_rel_1",),
            ).fetchone()
            assert alloc is not None
            self.assertEqual(alloc["state"], "RELEASED")

            # Follow-up refund for the full 100-unit cap & lot MUST now succeed
            sim.seed_payment("pay_rel", original_amount=100, currency="USD")
            p2 = {
                "payment_id": "pay_rel",
                "amount": 100,
                "currency": "USD",
                "idempotency_key": "ik_rel_2",
                "evidence_lot_id": "lot_rel",
            }
            tok2 = coord.issue_authorization_token("t1", "e_rel", "occ_rel_2", "processor_pay_v1", "refund", p2, expiry=100)
            g1_2 = coord.gateway.authorize(
                "t1", "e_rel", tok2, "occ_rel_2", "processor_pay_v1", "refund", p2, "PARTICIPANT_GUARDED", deadline=100
            )
            self.assertTrue(g1_2["success"], g1_2)
            self.assertTrue(coord.gate2_claim("t1", "e_rel", "occ_rel_2")["success"])
            res_ok = coord.gateway.submit_claimed_outbox_record("t1", "e_rel", "occ_rel_2", sim)
            self.assertTrue(res_ok["success"], res_ok)
            self.assertEqual(sim.payments["pay_rel"]["refunded_amount"], 100)
            alloc2 = storage.conn.execute(
                "SELECT state FROM lot_allocations WHERE successor_occurrence_id = ?",
                ("occ_rel_2",),
            ).fetchone()
            assert alloc2 is not None
            self.assertEqual(alloc2["state"], "CONSUMED")
        finally:
            storage.close()


if __name__ == "__main__":
    unittest.main()
