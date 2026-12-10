"""
Executed Comparison: Proposed Controller vs. Conventional Baseline.
Exercises five deterministic simulator examples and records controller and baseline outcomes separately.
"""

import json
import os
import tempfile
from typing import Any

from rollback_control.benchmarks.ablations import _setup_pending_notice_with_link
from rollback_control.benchmarks.baseline import ConventionalBaselineCoordinator
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.simulation.ground_truth import SimulatorGroundTruth


def _safe_write_json(output_dir: str, filename: str, data: Any) -> str:
    try:
        os.makedirs(output_dir, exist_ok=True)
        out_file = os.path.join(output_dir, filename)
        with open(out_file, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
        return out_file
    except PermissionError:
        fallback_file = os.path.join(tempfile.gettempdir(), filename)
        with open(fallback_file, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2)
        return fallback_file


def run_executed_comparison(verbose: bool = True, output_dir: str = "output") -> dict[str, Any]:
    metrics = []

    # Test 1: authorization-token refresh within the processor deduplication window.
    sim_p1 = SimulatorGroundTruth()
    coord_p1 = CoordinatorLedger(key_by_token=False)
    coord_p1.sim_time = 1
    coord_p1.exposure_manager.initialize_account("pay_tx_901", max_allowable_credit=400, currency="USD", tenant_id="t1")
    p_params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_test_1"}
    t_p1a = coord_p1.issue_authorization_token("t1", "e1", "occ_ref_01", "processor_pay_v1", "refund", p_params, token_id="TOK_A", expiry=100)
    if not coord_p1.gateway.authorize("t1", "e1", t_p1a, "occ_ref_01", "processor_pay_v1", "refund", p_params)["success"]:
        raise RuntimeError("Benchmark simulator setup did not reach its required state")
    if not coord_p1.gate2_claim("t1", "e1", "occ_ref_01")["success"]:
        raise RuntimeError("Benchmark simulator setup did not reach its required state")
    if not coord_p1.gateway.submit_claimed_outbox_record("t1", "e1", "occ_ref_01", sim_p1)["success"]:
        raise RuntimeError("Benchmark simulator setup did not reach its required state")
    coord_p1.sim_time = 10
    t_p1b = coord_p1.issue_authorization_token("t1", "e1", "occ_ref_01", "processor_pay_v1", "refund", p_params, token_id="TOK_B", expiry=100)
    r_p = coord_p1.gateway.authorize("t1", "e1", t_p1b, "occ_ref_01", "processor_pay_v1", "refund", p_params)
    if r_p.get("status") == "NEW_CREATED" and coord_p1.gate2_claim("t1", "e1", "occ_ref_01")["success"]:
        coord_p1.gateway.submit_claimed_outbox_record("t1", "e1", "occ_ref_01", sim_p1)
    p1_refunds = sim_p1.payments["pay_tx_901"]["refunded_amount"]
    p1_dup_effects = max(0, (p1_refunds - 400) // 400)

    sim_b1 = SimulatorGroundTruth()
    base_1 = ConventionalBaselineCoordinator(sim_b1)
    base_1.sim_time = 1
    base_1.dispatch_refund("pay_tx_901", "idemp_test_1", 400, token_id="TOK_A")
    base_1.sim_time = 10
    base_1.dispatch_refund("pay_tx_901", "idemp_test_1", 400, token_id="TOK_B")
    b1_refunds = sim_b1.payments["pay_tx_901"]["refunded_amount"]

    metrics.append({
        "comparison_dimension": "Token refresh with a stable provider idempotency key",
        "external_fault": "A second attempt uses a fresh token and the same provider key at t=10",
        "proposed_controller": f"Processor refunded ${p1_refunds}",
        "conventional_baseline": f"Processor refunded ${b1_refunds} with the same retry key",
        "defect_prevented": "Duplicate Remote Financial Execution",
        "controller_advantage": "Stable occurrence identity across authorization-token refresh",
        "controller_refunded_amount": p1_refunds,
        "baseline_refunded_amount": b1_refunds,
        "invariant_preserved": p1_refunds == 400,
        "baseline_defective": b1_refunds > 400,
        "controller_duplicate_effects": p1_dup_effects,
        "controller_stale_dispatches": 0,
        "controller_lost_updates": 0
    })

    # Test 2: Invalidation Race (Delayed Stale Dispatch)
    sim_p2 = SimulatorGroundTruth()
    coord_p2 = CoordinatorLedger(disable_gate2_guards=False)
    coord_p2.sim_time = 35
    tk_p2, orig_tree_p2, dig_p2 = _setup_pending_notice_with_link(coord_p2, sim_p2, "t1", "e1")
    coord_p2.sim_time = 40
    msg_params = {
        "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
        "status_code": "RECOVERY_INVESTIGATION_PENDING",
        "ticket_id": tk_p2["ticket_id"],
        "assigned_owner": "op1"
    }
    tok_p2 = coord_p2.issue_authorization_token("t1", "e1", "occ_msg_02", "service_notification_v1", "notify", msg_params, required_edge_id="edge_abl", blocking_obligation_id="OB_REC", expiry=100)
    if not coord_p2.gateway.authorize("t1", "e1", tok_p2, "occ_msg_02", "service_notification_v1", "notify", msg_params, "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_abl", blocking_obligation_id="OB_REC")["success"]:
        raise RuntimeError("Benchmark simulator setup did not reach its required state")
    coord_p2.sim_time = 45
    res_ev_p2 = coord_p2.verifier_registry.sign_evidence(
        "service_host_ledger_v2", "key_host_ledger_v2",
        {"evidence_id": "ev_cmp2_res", "tenant_id": "t1", "subject_set_digest": dig_p2, "resource_version": 10,
         "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
         "observed_time": 45, "valid_until": 200}
    )
    if not coord_p2.resolve_original_obligation("t1", "e1", "OB_REC", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree_p2, res_ev_p2)["success"]:
        raise RuntimeError("Benchmark simulator setup did not reach its required state")
    coord_p2.sim_time = 50
    cl_p2 = coord_p2.gate2_claim("t1", "e1", "occ_msg_02")
    if cl_p2["success"]:
        coord_p2.gateway.submit_claimed_outbox_record("t1", "e1", "occ_msg_02", sim_p2)
    p2_delivered = len(sim_p2.delivered_notifications)

    sim_b2 = SimulatorGroundTruth()
    base_2 = ConventionalBaselineCoordinator(sim_b2)
    base_2.sim_time = 40
    base_2.queue_notification("TOK_MSG_02", "host@example.com", "TPL_HOST_ADJUSTMENT_PENDING_V1", {"status": "PENDING"})
    base_2.sim_time = 50
    base_2.dispatch_queued_notification("TOK_MSG_02")
    b2_delivered = len(sim_b2.delivered_notifications)

    metrics.append({
        "comparison_dimension": "Delayed Queue Worker Race",
        "external_fault": "Manual recovery resolves conflict while message is in queue",
        "proposed_controller": f"Gate 2 recheck suppressed stale claim ({p2_delivered} sent)",
        "conventional_baseline": f"Unguarded dispatch sent stale notice ({b2_delivered} sent)",
        "defect_prevented": "Stale-Authority Dispatch & Inaccurate User Notice",
        "controller_advantage": "Rechecked current authority & revision vector before send",
        "invariant_preserved": p2_delivered == 0,
        "baseline_defective": b2_delivered > 0,
        "controller_duplicate_effects": 0,
        "controller_stale_dispatches": p2_delivered,
        "controller_lost_updates": 0
    })

    # Test 3: Intervening Legitimate Update (Host Ledger via Pre-Dispatch Inverse Plan)
    sim_p3 = SimulatorGroundTruth()
    coord_p3 = CoordinatorLedger()
    plan_p3 = coord_p3.create_pre_dispatch_inverse_plan(
        "t1", "e1", "op_adj_p3", "service_host_ledger_v2", "host_acc_42",
        prestate_version=7, prestate_values={"balance": 1000},
        operation_semantics="DELTA", forward_params={"delta": 150},
        inverse_template={"delta": -150, "description": "inv_adj"}
    )
    fwd_p3 = sim_p3.host_ledger_update("host_acc_42", if_match_version=7, delta=150, desc="adj", sim_time=1)
    ev_p3 = coord_p3.record_forward_effect_evidence("t1", "e1", "op_adj_p3", "service_host_ledger_v2", "host_acc_42", fwd_p3["new_version"], plan_p3.plan_digest)
    sim_p3.host_ledger_update("host_acc_42", if_match_version=8, delta=-50, desc="cleaning", sim_time=20)
    inv_p3 = coord_p3.execute_conditional_compensation("t1", "e1", plan_p3.plan_id, ev_p3["evidence_id"], "HOST_RECOVERY_OBLIGATION", sim_p3)
    if inv_p3["status_code"] != 412:
        raise RuntimeError("Benchmark compensation conflict did not reach its required state")
    sim_p3.host_ledger_update("host_acc_42", if_match_version=9, delta=-150, desc="manual_recovery", sim_time=45)
    p3_balance = sim_p3.host_accounts["host_acc_42"]["balance"]
    p3_lost_updates = 0 if p3_balance == 950 else 1

    sim_b3 = SimulatorGroundTruth()
    base_3 = ConventionalBaselineCoordinator(sim_b3)
    sim_b3.host_ledger_update("host_acc_42", if_match_version=7, delta=150, desc="adj", sim_time=1)
    sim_b3.host_ledger_update("host_acc_42", if_match_version=8, delta=-50, desc="cleaning", sim_time=20)
    base_3.rollback_host_adjustment_blind("host_acc_42", target_version=7, target_balance=1000)
    b3_balance = sim_b3.host_accounts["host_acc_42"]["balance"]

    metrics.append({
        "comparison_dimension": "Intervening Concurrent Modification",
        "external_fault": "Intervening cleaning fee deduction (-$50) at version 8 -> 9",
        "proposed_controller": f"412 Precondition Failed; cleaning fee preserved (${p3_balance})",
        "conventional_baseline": f"Blind restore clobbered cleaning fee (${b3_balance}; $50 lost update)",
        "defect_prevented": "Lost Financial Updates / Blind Overwrites",
        "controller_advantage": "Conditional If-Match execution & explicit conflict obligation",
        "invariant_preserved": p3_balance == 950,
        "baseline_defective": b3_balance != 950,
        "controller_duplicate_effects": 0,
        "controller_stale_dispatches": 0,
        "controller_lost_updates": p3_lost_updates
    })

    # Test 4: Deduplication Retention Horizon Expiry
    sim_p4 = SimulatorGroundTruth()
    coord_p4 = CoordinatorLedger()
    sim_p4.processor_execute_refund("pay_tx_901", "idemp_abl3", 400, sim_time=1)
    coord_p4.sim_time = 58
    retry_eval_p4 = coord_p4.evaluate_retry_acceptance_interval(
        participant_id="processor_pay_v1",
        initial_dispatch_time=1,
        check_instant=58,
        remaining_delay_bound_sec=5.0
    )
    if retry_eval_p4["retry_permitted"]:
        sim_p4.processor_execute_refund("pay_tx_901", "idemp_abl3", 400, sim_time=63)
    p4_refunds = sim_p4.payments["pay_tx_901"]["refunded_amount"]
    p4_dup_effects = max(0, (p4_refunds - 400) // 400)

    sim_b4 = SimulatorGroundTruth()
    sim_b4.processor_execute_refund("pay_tx_901", "idemp_abl3", 400, sim_time=1)
    sim_b4.processor_execute_refund("pay_tx_901", "idemp_abl3", 400, sim_time=63)
    b4_refunds = sim_b4.payments["pay_tx_901"]["refunded_amount"]

    metrics.append({
        "comparison_dimension": "Deduplication Window Expiration",
        "external_fault": "Retry arrives at t=63s after 60s cache retention expired at t=61s",
        "proposed_controller": f"Retention contract check blocked unsafe retry (${p4_refunds} debited)",
        "conventional_baseline": f"Blind retry arrived past window; duplicate debit (${b4_refunds})",
        "defect_prevented": "Silent Double-Refund at Processor Boundary",
        "controller_advantage": "Provider capability manifest enforces retention horizon",
        "invariant_preserved": p4_refunds == 400,
        "baseline_defective": b4_refunds > 400,
        "controller_duplicate_effects": p4_dup_effects,
        "controller_stale_dispatches": 0,
        "controller_lost_updates": 0
    })

    # Test 5: Dispute Arrival Overlap Retention
    sim_p5 = SimulatorGroundTruth()
    coord_p5 = CoordinatorLedger()
    coord_p5.exposure_manager.initialize_account("pay_tx_901", max_allowable_credit=400, tenant_id="t1")
    coord_p5.exposure_manager.allocate_pending_refund("pay_tx_901", 400)
    sim_p5.processor_execute_refund("pay_tx_901", "idemp_p5", 400, sim_time=1)
    sim_p5.external_bank_dispute("pay_tx_901", "disp_p5", 400, sim_time=50)
    coord_p5.sim_time = 50
    coord_p5.exposure_manager.record_issuer_dispute_overlap("pay_tx_901", 400, "disp_p5")
    coord_p5.register_obligation("t1", "e1", "DISPUTE_MUTUAL_EXCLUSION", {"type": "DISPUTE_RECONCILIATION", "state": "ACTIVE"})
    p5_retry_params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_p5_retry"}
    tok_p5 = coord_p5.issue_authorization_token("t1", "e1", "occ_p5_retry", "processor_pay_v1", "refund", p5_retry_params, expiry=100)
    g1_p5_retry = coord_p5.gateway.authorize("t1", "e1", tok_p5, "occ_p5_retry", "processor_pay_v1", "refund", p5_retry_params, "PARTICIPANT_GUARDED", 100)
    if g1_p5_retry["success"]:
        sim_p5.processor_execute_refund("pay_tx_901", "idemp_p5_retry", 400, sim_time=55)
    p5_credited = sim_p5.payments["pay_tx_901"]["customer_credited_total"]
    p5_dup_effects = max(0, (p5_credited - 800) // 400)

    sim_b5 = SimulatorGroundTruth()
    sim_b5.processor_execute_refund("pay_tx_901", "idemp_b5", 400, sim_time=1)
    sim_b5.external_bank_dispute("pay_tx_901", "disp_b5", 400, sim_time=50)
    sim_b5.processor_execute_refund("pay_tx_901", "idemp_b5_retry", 400, sim_time=55)
    b5_credited = sim_b5.payments["pay_tx_901"]["customer_credited_total"]

    metrics.append({
        "comparison_dimension": "Credit Overlap Accounting",
        "external_fault": "Cardholder disputes charge while platform refund is unconfirmed",
        "proposed_controller": f"Retained $800 overlap; Gate 1 blocked platform retry (${p5_credited} total)",
        "conventional_baseline": f"Platform retry executed; customer credited ${b5_credited} on $400 charge",
        "defect_prevented": "Overlapping Credit Over-allocation (300% exposure)",
        "controller_advantage": "Conserved-capacity credit exposure ledger",
        "invariant_preserved": (not g1_p5_retry["success"]) and p5_credited == 800,
        "baseline_defective": b5_credited > 800,
        "controller_duplicate_effects": p5_dup_effects,
        "controller_stale_dispatches": 0,
        "controller_lost_updates": 0
    })

    total_scenarios = len(metrics)
    preserved_count = sum(1 for m in metrics if m.get("invariant_preserved", False))
    baseline_defects = sum(1 for m in metrics if m.get("baseline_defective", False))
    ctrl_duplicates = sum(m.get("controller_duplicate_effects", 0) for m in metrics)
    ctrl_stale = sum(m.get("controller_stale_dispatches", 0) for m in metrics)
    ctrl_lost_updates = sum(m.get("controller_lost_updates", 0) for m in metrics)

    result = {
        "benchmark_suite": "Conventional Baseline vs. Proposed Recovery Controller",
        "executed_comparisons": metrics,
        "summary": {
            "total_fault_scenarios_evaluated": total_scenarios,
            "controller_invariants_preserved_count": preserved_count,
            "baseline_defects_observed_count": baseline_defects,
            "controller_invariants_preserved_rate": f"{(preserved_count / total_scenarios) * 100:.1f}%",
            "duplicate_remote_effects_in_controller": ctrl_duplicates,
            "stale_dispatches_in_controller": ctrl_stale,
            "lost_updates_in_controller": ctrl_lost_updates
        }
    }

    out_file = _safe_write_json(output_dir, "baseline_comparison.json", result)

    if verbose:
        print("\n" + "="*80)
        print("EXECUTED COMPARISON: CONVENTIONAL BASELINE vs PROPOSED CONTROLLER")
        print("="*80)
        for m in metrics:
            print(f"\n[Dimension] {m['comparison_dimension']}")
            print(f"  External Fault:        {m['external_fault']}")
            print(f"  Proposed Controller:   {m['proposed_controller']}")
            print(f"  Conventional Baseline: {m['conventional_baseline']}")
            print(f"  Fault being tested:    {m['defect_prevented']}")
            print(f"  Controller mechanism:  {m['controller_advantage']}")
        print("\n" + "="*80)
        print(f"Controller invariants preserved: {preserved_count}/{total_scenarios}.")
        print(f"Baseline cases with observed defects: {baseline_defects}/{total_scenarios}.")
        print(f"Report saved to: {out_file}\n" + "="*80 + "\n")

    return result
