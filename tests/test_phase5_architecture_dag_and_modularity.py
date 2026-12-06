"""
Phase 5 Regression Tests: General DAG Cycle Detection & Modular Architecture.

Verifies:
1. General 3-color DFS DAG cycle detection in `WorkflowCompiler` (self-loops, 2-node cycles,
   3+ node cycles, implicit predecessor/successor cycles, disconnected cyclic components,
   bounded vs invalidly-bounded edges, and diamond DAG non-false-positives).
2. Clean decomposition of `ledger.py` (`gateway.py`, `compensation.py`, `retry_controller.py`)
   and `sqlite_engine.py` (`sqlite_base.py`, `sqlite_exposure.py`, `sqlite_gates.py`)
   preserving full backward-compatible imports, `StorageBackend` conformance, and behavior.
"""

from __future__ import annotations

import unittest
from typing import Any

from rollback_control.core import (
    DEFAULT_NOTIFICATION_RECIPIENT as CORE_DEFAULT_RECIPIENT,
)
from rollback_control.core import (
    CompensationController,
    CoordinatorLedger,
    RetryController,
)
from rollback_control.core import (
    CredentialHoldingGateway as CoreGateway,
)
from rollback_control.core.compiler import WorkflowCompiler, detect_workflow_graph_cycle
from rollback_control.core.gateway import (
    DEFAULT_NOTIFICATION_RECIPIENT as GATEWAY_DEFAULT_RECIPIENT,
)
from rollback_control.core.gateway import (
    CredentialHoldingGateway as GatewayModuleGateway,
)
from rollback_control.core.ledger import (
    DEFAULT_NOTIFICATION_RECIPIENT as LEDGER_DEFAULT_RECIPIENT,
)
from rollback_control.core.ledger import (
    CredentialHoldingGateway as LedgerGateway,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.protocol import StorageBackend
from rollback_control.storage.sqlite_base import SQLiteBase
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine
from rollback_control.storage.sqlite_exposure import SQLiteExposureMixin
from rollback_control.storage.sqlite_gates import SQLiteGatesMixin


def _valid_base_graph_and_policy() -> tuple[dict[str, Any], dict[str, Any]]:
    graph: dict[str, Any] = {
        "graph_revision": 1,
        "predecessor": {
            "operation_id": "op_host_adjust",
            "participant_id": "service_host_ledger_v2",
            "obligation_id": "HOST_RECOVERY_OB",
            "predicate_id": "PRED_HOST_RECOVERED",
            "verifier_id": "VERIFIER_HOST_RECOVERY",
            "subjects": ["host_acc_42"],
            "requires_temporal_closure": True,
        },
        "successors": [
            {
                "successor_id": "succ_status_notice",
                "participant_id": "service_notification_v1",
                "obligation_id": "DEP_STATUS_NOTICE",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_TICKET"],
            },
            {
                "successor_id": "succ_completion_notice",
                "participant_id": "service_notification_v1",
                "obligation_id": "DEP_COMPLETION_NOTICE",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": [],
            },
        ],
    }
    policy: dict[str, Any] = {
        "policy_revision": 1,
        "alternatives": [
            {
                "alternative_id": "ALT_TICKET",
                "obligation_id": "DEP_STATUS_NOTICE",
                "repair_route": "WORK_ITEM_HANDOFF",
                "repair_participant_id": "service_work_item_v1",
                "alternative_predicate_id": "PRED_TICKET_OPEN",
                "subject_scope": {"subjects": ["host_acc_42"]},
                "action_scope": {"operation": "notify"},
                "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
            }
        ],
    }
    return graph, policy


class TestPhase5ArchitectureDagAndModularity(unittest.TestCase):
    def test_dag_cycle_detection_catches_self_two_three_node_and_disconnected_cycles(self) -> None:
        compiler = WorkflowCompiler()

        # 1. Self-loop A -> A
        assert detect_workflow_graph_cycle({"edges": [("A", "A")]}) == ["A", "A"]

        # 2. 2-node cycle A -> B -> A
        assert detect_workflow_graph_cycle({"edges": [{"from": "A", "to": "B"}, {"from": "B", "to": "A"}]}) == [
            "A",
            "B",
            "A",
        ]

        # 3. 3-node cycle via explicit edges in compile()
        graph, policy = _valid_base_graph_and_policy()
        graph["edges"] = [
            {"from": "node_a", "to": "node_b"},
            {"from": "node_b", "to": "node_c"},
            {"from": "node_c", "to": "node_a"},
        ]
        res = compiler.compile("t1", "e_cyc3", graph, policy)
        assert not res.success
        assert res.rejection_error is not None
        assert res.rejection_error.startswith("INVALID_GRAPH_UNBOUNDED_CYCLE:")
        assert "node_a -> node_b -> node_c -> node_a" in res.rejection_error

        # 4. Implicit cycle: predecessor depends on one of its own successors
        graph_impl, policy_impl = _valid_base_graph_and_policy()
        graph_impl["predecessor"]["depends_on"] = ["succ_status_notice"]
        res_impl = compiler.compile("t1", "e_impl", graph_impl, policy_impl)
        assert not res_impl.success
        assert res_impl.rejection_error is not None
        assert "INVALID_GRAPH_UNBOUNDED_CYCLE" in res_impl.rejection_error

        # 5. Disconnected cyclic component alongside valid workflow DAG
        graph_disc, policy_disc = _valid_base_graph_and_policy()
        graph_disc["edges"] = [("X", "Y"), ("Y", "Z"), ("Z", "X")]
        res_disc = compiler.compile("t1", "e_disc", graph_disc, policy_disc)
        assert not res_disc.success
        assert res_disc.rejection_error is not None
        assert "X -> Y -> Z -> X" in res_disc.rejection_error

    def test_dag_cycle_detection_accepts_diamond_dag_and_explicitly_bounded_loops(self) -> None:
        compiler = WorkflowCompiler()

        # 1. Diamond DAG (A -> B, A -> C, B -> D, C -> D) is valid (must NOT false-positive!)
        graph, policy = _valid_base_graph_and_policy()
        graph["edges"] = [
            ("op_host_adjust", "succ_status_notice"),
            ("op_host_adjust", "succ_completion_notice"),
            ("succ_status_notice", "final_sink"),
            ("succ_completion_notice", "final_sink"),
        ]
        assert detect_workflow_graph_cycle(graph) is None
        res = compiler.compile("t1", "e_diamond", graph, policy)
        assert res.success

        # 2. Explicitly bounded loop edge with positive max_iterations is allowed ([0038])
        graph_bounded, policy_bounded = _valid_base_graph_and_policy()
        graph_bounded["edges"] = [
            {"from": "succ_status_notice", "to": "op_host_adjust", "bounded": True, "max_iterations": 3},
        ]
        assert detect_workflow_graph_cycle(graph_bounded) is None
        assert compiler.compile("t1", "e_bounded", graph_bounded, policy_bounded).success

        # 3. Edge marked bounded=True WITHOUT positive max_iterations is STILL rejected as unbounded
        graph_bad_bound, policy_bad_bound = _valid_base_graph_and_policy()
        graph_bad_bound["edges"] = [
            {"from": "succ_status_notice", "to": "op_host_adjust", "bounded": True, "max_iterations": 0},
        ]
        res_bad = compiler.compile("t1", "e_bad_bound", graph_bad_bound, policy_bad_bound)
        assert not res_bad.success
        assert res_bad.rejection_error is not None
        assert "INVALID_GRAPH_UNBOUNDED_CYCLE" in res_bad.rejection_error

    def test_modular_decomposition_preserves_exports_inheritance_and_delegation(self) -> None:
        # 1. Backward-compatible identity of re-exported gateway symbols
        assert GatewayModuleGateway is LedgerGateway
        assert GatewayModuleGateway is CoreGateway
        assert GATEWAY_DEFAULT_RECIPIENT == LEDGER_DEFAULT_RECIPIENT == CORE_DEFAULT_RECIPIENT

        # 2. SQLiteStorageEngine modular mixin hierarchy + StorageBackend conformance
        engine = SQLiteStorageEngine(":memory:")
        try:
            assert isinstance(engine, SQLiteBase)
            assert isinstance(engine, SQLiteExposureMixin)
            assert isinstance(engine, SQLiteGatesMixin)
            assert isinstance(engine, StorageBackend)

            # 3. CoordinatorLedger exposes cohesive collaborators & delegates seamlessly
            ledger = CoordinatorLedger(storage_engine=engine)
            assert isinstance(ledger.compensation_controller, CompensationController)
            assert isinstance(ledger.retry_controller, RetryController)

            # Exercise compensation delegation (412 conflict -> CONFLICT_BLOCKED)
            sim = SimulatorGroundTruth()
            sim.bind_gateway(ledger.gateway)
            sim.seed_host_account("host_mod_1", version=1, balance=1000)

            ledger.sim_time = 10
            plan = ledger.create_pre_dispatch_inverse_plan(
                tenant_id="tenant_m",
                exec_id="exec_m",
                stable_operation_id="op_mod_1",
                participant_id="service_host_ledger_v2",
                resource_id="host_mod_1",
                prestate_version=1,
                prestate_values={"balance": 1000},
                operation_semantics="DELTA_ADJUSTMENT",
                forward_params={"host_id": "host_mod_1", "delta": 100, "if_match_version": 1},
                inverse_template={"delta": -100, "description": "undo"},
            )
            # Apply forward + intervening modification so version moves 1 -> 2 -> 3
            sim.external_host_ledger_update("host_mod_1", 1, 100, "forward", sim_time=10)
            fwd_ev = ledger.record_forward_effect_evidence(
                tenant_id="tenant_m",
                exec_id="exec_m",
                stable_operation_id="op_mod_1",
                participant_id="service_host_ledger_v2",
                resource_id="host_mod_1",
                post_version=2,
                plan_digest_ref=plan.plan_digest,
            )
            sim.external_host_ledger_update("host_mod_1", 2, -25, "intervening_fee", sim_time=12)

            ledger.sim_time = 15
            comp_res = ledger.execute_conditional_compensation(
                tenant_id="tenant_m",
                exec_id="exec_m",
                plan_id=plan.plan_id,
                forward_evidence_id=fwd_ev["evidence_id"],
                obligation_id="HOST_RECOVERY_OB_MOD",
                simulator=sim,
            )
            assert not comp_res["success"]
            assert comp_res["status_code"] == 412
            assert comp_res["obligation_state"] == "CONFLICT_BLOCKED"

            # Exercise retry controller delegation
            eval_res = ledger.evaluate_retry_acceptance_interval(
                participant_id="processor_pay_v1",
                initial_dispatch_time=10,
                check_instant=20,
                remaining_delay_bound_sec=10.0,
            )
            assert eval_res["retry_permitted"]
            assert eval_res["mode"] == "PROVEN_ACCEPTANCE_BOUND"
        finally:
            engine.close()


if __name__ == "__main__":
    unittest.main()
