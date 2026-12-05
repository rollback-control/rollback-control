"""
Phase 4 Regression Tests: Structured Logging & Zero-Dependency TelemetrySink Observability.

Verifies:
1. Gate 1 approvals/rejections, Gate 2 claims/STALE_BLOCKED transitions, and latency metrics.
2. Dispatch timeout/unknown and retry withhold vs retry dispatch metrics.
3. Open obligation count & open-age gauges/histograms via `observe_open_obligations`.
4. Verifier checks, signing key revocation, credit exposure rejections/shortfalls, and SQLite busy retries.
5. Single-line JSON structured logging, automatic secret/credential redaction, and fail-safe telemetry isolation.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import DispatchState, ObligationState
from rollback_control.core.observability import (
    METRIC_DISPATCH_OUTCOMES,
    METRIC_EXPOSURE_EVENTS,
    METRIC_GATE1_DECISIONS,
    METRIC_GATE1_LATENCY_MS,
    METRIC_GATE2_DECISIONS,
    METRIC_GATE2_LATENCY_MS,
    METRIC_GATE2_STALE_BLOCKED,
    METRIC_KEY_REVOCATIONS,
    METRIC_OBLIGATIONS_MAX_OPEN_AGE,
    METRIC_OBLIGATIONS_OPEN_AGE,
    METRIC_OBLIGATIONS_OPEN_COUNT,
    METRIC_RETRY_DECISIONS,
    METRIC_STORAGE_BUSY_RETRIES,
    METRIC_VERIFIER_CHECKS,
    REDACTED_VALUE,
    InMemoryTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    sanitize_log_fields,
)
from rollback_control.core.predicates import (
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


def _issue_and_authorize_refund(
    ledger: CoordinatorLedger,
    *,
    tenant_id: str,
    exec_id: str,
    occ_id: str,
    payment_id: str,
    idemp_key: str,
    amount: int,
    deadline: int = 100,
) -> dict[str, Any]:
    params = {
        "payment_id": payment_id,
        "idempotency_key": idemp_key,
        "amount": amount,
        "currency": "USD",
    }
    tok = ledger.issue_authorization_token(
        tenant_id=tenant_id,
        exec_id=exec_id,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        expiry=deadline,
    )
    return ledger.gate1_authorize(
        tenant_id=tenant_id,
        exec_id=exec_id,
        token=tok,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        deadline=deadline,
    )


class TestPhase4Observability(unittest.TestCase):
    def test_gate1_gate2_and_stale_blocked_telemetry_metrics(self) -> None:
        sink = InMemoryTelemetrySink()
        assert isinstance(sink, TelemetrySink)

        ledger = CoordinatorLedger(telemetry=sink)
        ledger.sim_time = 10
        tenant_id, exec_id = "tenant_obs", "exec_gates_1"
        ledger.exposure_manager.initialize_account("pay_obs_1", 10000, tenant_id=tenant_id, sim_time=10)

        # 1. Gate 1 rejection (tampered/unsigned token)
        bad_g1 = ledger.gate1_authorize(
            tenant_id=tenant_id,
            exec_id=exec_id,
            token={"token_id": "forged"},
            occurrence_id="occ_bad",
            participant_id="processor_pay_v1",
            op_name="refund",
            params={"payment_id": "pay_obs_1", "idempotency_key": "k_bad", "amount": 100},
        )
        assert not bad_g1["success"]
        assert sink.counter_value(
            METRIC_GATE1_DECISIONS,
            {"outcome": "rejected", "reason": "INVALID_OR_UNSIGNED_TOKEN"},
        ) == 1

        # 2. Gate 1 approval + Gate 2 claim
        ok_g1 = _issue_and_authorize_refund(
            ledger,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occ_id="occ_ok_1",
            payment_id="pay_obs_1",
            idemp_key="k_ok_1",
            amount=2500,
            deadline=100,
        )
        assert ok_g1["success"]
        assert sink.counter_value(METRIC_GATE1_DECISIONS, {"outcome": "approved", "participant_id": "processor_pay_v1"}) == 1
        assert len(sink.observations_for(METRIC_GATE1_LATENCY_MS)) == 2

        ok_g2 = ledger.gate2_claim(tenant_id, exec_id, "occ_ok_1")
        assert ok_g2["success"]
        assert sink.counter_value(METRIC_GATE2_DECISIONS, {"outcome": "claimed", "state": DispatchState.CLAIMED.value}) == 1
        assert len(sink.observations_for(METRIC_GATE2_LATENCY_MS, {"outcome": "claimed"})) == 1

        # 3. Second occurrence authorized then invalidated before Gate 2 -> STALE_BLOCKED metric
        ok_g1_stale = _issue_and_authorize_refund(
            ledger,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occ_id="occ_stale_2",
            payment_id="pay_obs_1",
            idemp_key="k_stale_2",
            amount=2500,
            deadline=100,
        )
        assert ok_g1_stale["success"]

        # Advance auth_revision so Gate 2 must transition row to STALE_BLOCKED
        ledger.auth_revision = ledger.auth_revision + 1
        stale_g2 = ledger.gate2_claim(tenant_id, exec_id, "occ_stale_2")
        assert not stale_g2["success"]
        assert stale_g2["state"] == DispatchState.STALE_BLOCKED.value
        assert sink.counter_value(
            METRIC_GATE2_DECISIONS,
            {"outcome": "rejected", "reason": "REVISION_GUARD_FAILED", "state": DispatchState.STALE_BLOCKED.value},
        ) == 1
        assert sink.counter_value(METRIC_GATE2_STALE_BLOCKED, {"reason": "REVISION_GUARD_FAILED"}) == 1

    def test_dispatch_timeout_and_retry_withhold_vs_dispatch_telemetry(self) -> None:
        sink = InMemoryTelemetrySink()
        ledger = CoordinatorLedger(telemetry=sink)
        sim = SimulatorGroundTruth()
        ledger.sim_time = 10

        tenant_id, exec_id = "tenant_obs", "exec_retry_1"
        pay_id = "pay_retry_obs"
        ledger.exposure_manager.initialize_account(pay_id, 5000, tenant_id=tenant_id, sim_time=10)
        sim.seed_payment(pay_id, original_amount=5000)

        g1 = _issue_and_authorize_refund(
            ledger,
            tenant_id=tenant_id,
            exec_id=exec_id,
            occ_id="occ_retry_1",
            payment_id=pay_id,
            idemp_key="idemp_retry_obs_1",
            amount=5000,
            deadline=5000,
        )
        assert g1["success"]
        assert ledger.gate2_claim(tenant_id, exec_id, "occ_retry_1")["success"]

        # Inject timeout on initial dispatch -> timeout_unknown outcome metric
        class _TimeoutProcessor:
            def processor_execute_refund(self, **kwargs: Any) -> dict[str, Any]:
                raise TimeoutError("simulated processor timeout")

        submit_res = ledger.gateway.submit_claimed_outbox_record(
            tenant_id, exec_id, "occ_retry_1", _TimeoutProcessor()
        )
        assert not submit_res["success"]
        assert sink.counter_value(METRIC_DISPATCH_OUTCOMES, {"outcome": "timeout_unknown"}) == 1

        # Retry withheld when retention boundary is exceeded (manifest retention_window_sec=60; initial_dispatch=10 -> e_min=70)
        ledger.sim_time = 20
        withheld = ledger.dispatch_automatic_retry(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_retry_1",
            adapter_or_simulator=sim,
            initial_dispatch_time=10,
            remaining_delay_bound_sec=100.0,
        )
        assert not withheld["success"]
        assert withheld["error"] == "RETRY_WITHHELD"
        assert sink.counter_value(METRIC_RETRY_DECISIONS, {"outcome": "withheld", "reason": "RETRY_WITHHELD"}) == 1

        # Retry succeeds when network clears and arrival (20 + 10 = 30) is inside proven retention window (70)
        dispatched = ledger.dispatch_automatic_retry(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_retry_1",
            adapter_or_simulator=sim,
            initial_dispatch_time=10,
            remaining_delay_bound_sec=10.0,
        )
        assert dispatched["success"]
        assert sink.counter_value(METRIC_RETRY_DECISIONS, {"outcome": "dispatched"}) == 1

    def test_open_obligation_age_observability_gauges_and_histograms(self) -> None:
        sink = InMemoryTelemetrySink()
        ledger = CoordinatorLedger(telemetry=sink)
        tenant_id, exec_id = "tenant_age", "exec_age_1"

        ledger.sim_time = 10
        ledger.storage_engine.persist_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id="OB_OLD_OPEN",
            ob_type="ORIGINAL_EFFECT",
            subject_scope={"resource": "r1"},
            predicate_name="P_OLD",
            state=ObligationState.CONFLICT_BLOCKED.value,
            resolution_verifier="VERIFIER_HOST_RECOVERY",
            owner_id="ops_a",
            version=1,
            sim_time=10,
        )

        ledger.sim_time = 25
        ledger.storage_engine.persist_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id="OB_RECENT_OPEN",
            ob_type="CUSTOMER_CREDIT",
            subject_scope={"payment_id": "p1"},
            predicate_name="P_CREDIT",
            state=ObligationState.OPEN.value,
            resolution_verifier="VERIFIER_ISSUER_POSTING_FINAL",
            owner_id="ops_b",
            version=1,
            sim_time=25,
        )

        ledger.sim_time = 30
        ledger.storage_engine.persist_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id="OB_RESOLVED",
            ob_type="ORIGINAL_EFFECT",
            subject_scope={"resource": "r2"},
            predicate_name="P_DONE",
            state=ObligationState.RESOLVED.value,
            resolution_verifier="VERIFIER_HOST_RECOVERY",
            owner_id="ops_a",
            version=2,
            sim_time=30,
        )

        ledger.sim_time = 60
        report = ledger.observe_open_obligations(tenant_id, exec_id)
        assert report["open_count"] == 2
        assert report["max_age"] == 50  # 60 - 10

        scope_tags = {"tenant_id": tenant_id, "execution_id": exec_id}
        assert sink.gauge_value(METRIC_OBLIGATIONS_OPEN_COUNT, scope_tags) == 2.0
        assert sink.gauge_value(METRIC_OBLIGATIONS_MAX_OPEN_AGE, scope_tags) == 50.0
        ages = sorted(sink.observations_for(METRIC_OBLIGATIONS_OPEN_AGE, {"tenant_id": tenant_id}))
        assert ages == [35.0, 50.0]

    def test_verifier_revocation_exposure_and_sqlite_busy_retry_telemetry(self) -> None:
        sink = InMemoryTelemetrySink()
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_file = Path(tmp_dir) / "phase4_obs.db"
            engine = SQLiteStorageEngine(str(db_file), telemetry=sink)
            try:
                ledger = CoordinatorLedger(storage_engine=engine, telemetry=sink)

                # 1. Key revocation + verifier rejection metrics
                ledger.sim_time = 5
                work_item_key = ledger.participant_manifest_index["service_work_item_v1"]["registered_keys"][0]
                ledger.revoke_signing_key("service_work_item_v1", work_item_key, reason="compromised")
                assert sink.counter_value(METRIC_KEY_REVOCATIONS, {"participant_id": "service_work_item_v1"}) == 1

                _, _, subj_digest = compute_subject_set_digest(["issue_1"])
                ev = ledger.verifier_registry.sign_evidence(
                    "service_work_item_v1",
                    work_item_key,
                    {
                        "ticket_id": "t_obs_1",
                        "issue_ref": "issue_1",
                        "assigned_owner": "ops_1",
                        "subject_digest": subj_digest,
                        "status": "OPEN",
                        "observed_time": 5,
                        "valid_until": 500,
                    },
                )
                tree = PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
                        expected_authority="WORK_ITEM_AUTHORITY_V1",
                        tenant_id="tenant_obs",
                        subject_set_digest=subj_digest,
                        field_path="status",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value="OPEN",
                    ),
                )
                ok, reason = ledger.verifier_registry.verify_evidence(
                    participant_id="service_work_item_v1",
                    verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
                    predicate_tree=tree,
                    evidence=ev,
                    current_time=5,
                )
                assert not ok
                assert "SIGNING_KEY_REVOKED" in reason
                assert sink.counter_value(
                    METRIC_VERIFIER_CHECKS,
                    {"outcome": "rejected", "reason": "SIGNING_KEY_REVOKED", "participant_id": "service_work_item_v1"},
                ) == 1

                # 2. Credit exposure cap rejection & shortfall conflict telemetry
                ledger.exposure_manager.initialize_account("pay_exp_1", 1000, tenant_id="tenant_obs", sim_time=5)
                assert ledger.exposure_manager.allocate_pending_refund("pay_exp_1", 800, tenant_id="tenant_obs", sim_time=5)
                assert not ledger.exposure_manager.allocate_pending_refund("pay_exp_1", 500, tenant_id="tenant_obs", sim_time=5)
                ledger.exposure_manager.record_reversal_or_shortfall("pay_exp_1", 400, tenant_id="tenant_obs", sim_time=6)

                assert sink.counter_value(METRIC_EXPOSURE_EVENTS, {"event": "allocate_pending", "outcome": "approved"}) == 1
                assert sink.counter_value(METRIC_EXPOSURE_EVENTS, {"event": "allocate_pending", "outcome": "rejected"}) == 1
                assert sink.counter_value(METRIC_EXPOSURE_EVENTS, {"event": "reversal_shortfall", "outcome": "shortfall_conflict"}) == 1

                # 3. Transient SQLITE_BUSY retry metric via concurrent write lock
                engine.conn.execute("PRAGMA busy_timeout = 0")
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_write_lock() -> None:
                    holder = sqlite3.connect(str(db_file), isolation_level=None)
                    try:
                        holder.execute("BEGIN IMMEDIATE")
                        lock_held.set()
                        release_lock.wait(timeout=2.0)
                        time.sleep(0.03)
                        holder.execute("COMMIT")
                    finally:
                        holder.close()

                worker = threading.Thread(target=_hold_write_lock, daemon=True)
                worker.start()
                assert lock_held.wait(timeout=2.0)
                release_lock.set()
                with engine._tx():
                    engine.conn.execute("UPDATE registry_state SET updated_at = 99 WHERE registry_key = 'GLOBAL'")
                worker.join(timeout=2.0)

                assert sink.counter_value(METRIC_STORAGE_BUSY_RETRIES, {"outcome": "retrying"}) >= 1
            finally:
                engine.close()

    def test_structured_logging_redaction_and_failsafe_telemetry(self) -> None:
        # 1. Secret redaction in sanitize_log_fields & emit_structured_log
        raw = {
            "occurrence_id": "occ_1",
            "gateway_credential": "super_secret_gw_cred",
            "nested": {
                "signature": "deadbeef1234",
                "signing_secret": b"top-secret-bytes",
                "password": "pw",
                "safe_field": "visible",
            },
        }
        clean = sanitize_log_fields(raw)
        assert clean["occurrence_id"] == "occ_1"
        assert clean["gateway_credential"] == REDACTED_VALUE
        assert clean["nested"]["signature"] == REDACTED_VALUE
        assert clean["nested"]["signing_secret"] == REDACTED_VALUE
        assert clean["nested"]["password"] == REDACTED_VALUE
        assert clean["nested"]["safe_field"] == "visible"

        logger = logging.getLogger("rollback_control.test_redaction")
        with self.assertLogs("rollback_control", level=logging.WARNING) as log_cm:
            emit_structured_log(logger, logging.WARNING, "TEST_SECURITY_LOG", **raw)

        assert len(log_cm.records) == 1
        parsed = json.loads(log_cm.records[0].getMessage())
        assert parsed["event"] == "TEST_SECURITY_LOG"
        assert parsed["gateway_credential"] == REDACTED_VALUE
        assert parsed["nested"]["signature"] == REDACTED_VALUE
        assert "super_secret_gw_cred" not in log_cm.records[0].getMessage()
        assert "deadbeef1234" not in log_cm.records[0].getMessage()

        # 2. Fail-safe isolation: a broken TelemetrySink never aborts Gate 1 / Gate 2
        class _BrokenTelemetrySink:
            def increment(self, name: str, value: int = 1, tags: dict[str, str] | None = None) -> None:
                raise RuntimeError("metrics exporter unavailable")

            def observe(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
                raise RuntimeError("metrics exporter unavailable")

            def gauge(self, name: str, value: float, tags: dict[str, str] | None = None) -> None:
                raise RuntimeError("metrics exporter unavailable")

            def emit_event(self, event_type: str, fields: dict[str, Any]) -> None:
                raise RuntimeError("event pipeline unavailable")

        ledger = CoordinatorLedger(telemetry=_BrokenTelemetrySink())
        ledger.sim_time = 10
        ledger.exposure_manager.initialize_account("pay_resilient", 2000, tenant_id="tenant_r", sim_time=10)

        g1 = _issue_and_authorize_refund(
            ledger,
            tenant_id="tenant_r",
            exec_id="exec_r1",
            occ_id="occ_r1",
            payment_id="pay_resilient",
            idemp_key="idemp_r1",
            amount=1000,
            deadline=100,
        )
        assert g1["success"]
        g2 = ledger.gate2_claim("tenant_r", "exec_r1", "occ_r1")
        assert g2["success"]
        report = ledger.observe_open_obligations("tenant_r", "exec_r1")
        assert report["open_count"] == 0
        assert ledger.telemetry.error_count > 0


if __name__ == "__main__":
    unittest.main()
