"""
Executable 5-Factor Ablation Engine with Dynamic Feature Switches.
Evaluates all 5 control mechanisms by invoking CoordinatorLedger, WorkflowCompiler,
EvidenceVerifierRegistry, CredentialHoldingGateway, evaluate_retry_acceptance_interval,
execute_conditional_compensation, and Gate 1/Gate 2:
- ABL-01: Stable Logical Occurrence Key vs Ephemeral Token Key
- ABL-02: Gate 2 Monotonic Clock & Revision Guard Re-Check vs Unguarded Dispatch
- ABL-03: Deduplication Acceptance-Interval Contract vs Blind Retry
- ABL-04: Conserved-Capacity Credit Exposure Ledger vs Scalar Matching
- ABL-05: Conditional Write (If-Match) vs Blind Restore Overwrite
"""

import json
import os
import tempfile
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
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


def _setup_pending_notice_with_link(coord: CoordinatorLedger, sim: SimulatorGroundTruth, tenant: str, exec_id: str):
    host_id = "host_acc_42"
    subjs, _, dig = compute_subject_set_digest([host_id])
    orig_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            verifier_id="VERIFIER_HOST_RECOVERY",
            expected_authority="HOST_LEDGER_VERSION_AUTHORITY_V2",
            tenant_id=tenant,
            subject_set_digest=dig,
            field_path="restored_balance",
            comparator="ALL_SUBJECTS_MATCH",
            typed_expected_value=950,
            required_subjects=subjs
        )
    )
    alt_tree = PredicateNode(
        operator="LEAF",
        leaf=PredicateLeaf(
            verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
            expected_authority="WORK_ITEM_AUTHORITY_V1",
            tenant_id=tenant,
            subject_set_digest=dig,
            field_path="status",
            comparator="ENUMERATED_MEMBERSHIP",
            typed_expected_value=["OPEN", "ACCEPTED"]
        )
    )
    graph = {
        "graph_revision": 1,
        "predecessor": {
            "operation_id": "op_h1", "obligation_id": "OB_REC",
            "participant_id": "service_host_ledger_v2", "predicate_id": "PRED_REC",
            "verifier_id": "VERIFIER_HOST_RECOVERY", "subjects": subjs, "predicate_tree": orig_tree
        },
        "successors": [
            {
                "successor_id": "s_stat", "obligation_id": "DEP_STAT",
                "participant_id": "service_notification_v1", "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_TK"], "required_operation": "notify",
                "required_template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
                "required_status_code": "RECOVERY_INVESTIGATION_PENDING"
            },
            {
                "successor_id": "s_comp", "obligation_id": "DEP_COMP",
                "participant_id": "service_notification_v1", "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": []
            }
        ]
    }
    policy = {
        "policy_revision": 1,
        "alternatives": [{
            "alternative_id": "ALT_TK", "obligation_id": "DEP_STAT",
            "repair_route": "create_ticket", "repair_participant_id": "service_work_item_v1",
            "alternative_predicate_id": "PRED_TK",
            "subject_scope": {"subjects": subjs, "subject_set_digest": dig},
            "action_scope": {"successor_id": "s_stat"},
            "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF", "predicate_tree": alt_tree
        }]
    }
    if not coord.compile_workflow(tenant, exec_id, graph, policy).success:
        raise RuntimeError("Ablation workflow compilation did not reach its required state")
    tk = sim.create_work_item("conflict", "op1", dig, sim_time=35)
    signed_tk = coord.verifier_registry.sign_evidence(
        "service_work_item_v1", "key_work_item_v1",
        {**tk, "tenant_id": tenant, "subject_set_digest": dig, "observed_time": 35, "valid_until": 100}
    )
    if not coord.verify_and_qualify_repair(
        tenant, exec_id, "edge_abl", "DEP_STAT", "OB_REC", "ALT_TK",
        "service_work_item_v1", "VERIFIER_WORK_ITEM_HANDOFF", alt_tree,
        signed_tk, {"subjects": subjs, "subject_set_digest": dig}, valid_until=100
    )["success"]:
        raise RuntimeError("Ablation repair qualification did not reach its required state")
    return tk, orig_tree, dig


def run_ablation_suite(verbose: bool = True, output_dir: str = "output") -> list[dict[str, Any]]:
    results = []

    # Ablation 1: Stable Logical Occurrence Key vs Ephemeral Token Key
    sim_p = SimulatorGroundTruth()
    coord_p = CoordinatorLedger(key_by_token=False)
    coord_p.exposure_manager.initialize_account("pay_tx_901", max_allowable_credit=400, currency="USD", tenant_id="t1")
    p_params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_abl_1"}
    tok_pa = coord_p.issue_authorization_token("t1", "e1", "occ_ref_abl1", "processor_pay_v1", "refund", p_params, token_id="TOK_A", expiry=100)
    if not coord_p.gateway.authorize("t1", "e1", tok_pa, "occ_ref_abl1", "processor_pay_v1", "refund", p_params, "PARTICIPANT_GUARDED", 100)["success"]:
        raise RuntimeError("ABL-01 controller setup did not reach its required state")
    if not coord_p.gate2_claim("t1", "e1", "occ_ref_abl1")["success"]:
        raise RuntimeError("ABL-01 controller setup did not reach its required state")
    if not coord_p.gateway.submit_claimed_outbox_record("t1", "e1", "occ_ref_abl1", sim_p)["success"]:
        raise RuntimeError("ABL-01 controller setup did not reach its required state")
    tok_pb = coord_p.issue_authorization_token("t1", "e1", "occ_ref_abl1", "processor_pay_v1", "refund", p_params, token_id="TOK_B", expiry=100)
    g1_p_retry = coord_p.gateway.authorize("t1", "e1", tok_pb, "occ_ref_abl1", "processor_pay_v1", "refund", p_params, "PARTICIPANT_GUARDED", 100)
    if not (g1_p_retry["success"] and g1_p_retry["status"] == "EXISTING_REUSED"):
        raise RuntimeError("ABL-01 controller retry did not reuse existing outbox occurrence")
    p_refund_count = sim_p.payments["pay_tx_901"]["refunded_amount"] // 400

    sim_b = SimulatorGroundTruth()
    coord_b = CoordinatorLedger(key_by_token=True, require_initialized_exposure=False)
    tok_ba = coord_b.issue_authorization_token("t1", "e1", "occ_ref_abl1", "processor_pay_v1", "refund", p_params, token_id="TOK_A", expiry=100)
    if not coord_b.gateway.authorize("t1", "e1", tok_ba, "occ_ref_abl1", "processor_pay_v1", "refund", p_params, "PARTICIPANT_GUARDED", 100)["success"]:
        raise RuntimeError("ABL-01 baseline setup did not reach its required state")
    if not coord_b.gate2_claim("t1", "e1", "occ_ref_abl1", token_id="TOK_A")["success"]:
        raise RuntimeError("ABL-01 baseline setup did not reach its required state")
    sim_b.processor_execute_refund("pay_tx_901", "idemp_abl_1", 400, sim_time=1)
    tok_bb = coord_b.issue_authorization_token("t1", "e1", "occ_ref_abl1", "processor_pay_v1", "refund", p_params, token_id="TOK_B", expiry=100)
    g1_b_retry = coord_b.gateway.authorize("t1", "e1", tok_bb, "occ_ref_abl1", "processor_pay_v1", "refund", p_params, "PARTICIPANT_GUARDED", 100)
    if not (g1_b_retry["success"] and g1_b_retry["status"] == "NEW_CREATED"):
        raise RuntimeError("ABL-01 baseline retry did not create expected duplicate occurrence")
    if not coord_b.gate2_claim("t1", "e1", "occ_ref_abl1", token_id="TOK_B")["success"]:
        raise RuntimeError("ABL-01 baseline retry claim did not reach its required state")
    sim_b.processor_execute_refund("pay_tx_901", "idemp_abl_1_tokB", 400, sim_time=10)
    b_refund_count = sim_b.payments["pay_tx_901"]["refunded_amount"] // 400

    results.append({
        "ablation_id": "ABL-01",
        "control_mechanism": "Stable Logical Occurrence Key in Outbox",
        "conventional_ablation": "Outbox keyed by ephemeral token_id",
        "fault_injected": "Worker restarts with fresh token for same action",
        "proposed_outcome": f"Single row reused; {p_refund_count} physical refund ($400)",
        "conventional_failure": f"Duplicate row created; {b_refund_count} physical refunds ($800 debited)",
        "invariant_preserved": p_refund_count == 1 and b_refund_count == 2
    })

    # Ablation 2: Gate 2 Monotonic Clock & Revision Guard Re-Check
    sim_p = SimulatorGroundTruth()
    coord_p = CoordinatorLedger(disable_gate2_guards=False)
    coord_p.sim_time = 35
    tk_p, orig_tree_p, dig_p = _setup_pending_notice_with_link(coord_p, sim_p, "t1", "e1")
    coord_p.sim_time = 40
    n_params_p = {
        "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
        "status_code": "RECOVERY_INVESTIGATION_PENDING",
        "ticket_id": tk_p["ticket_id"],
        "assigned_owner": "op1"
    }
    tok_p2 = coord_p.issue_authorization_token("t1", "e1", "occ_stat_abl2", "service_notification_v1", "notify", n_params_p, required_edge_id="edge_abl", blocking_obligation_id="OB_REC", expiry=100)
    if not coord_p.gateway.authorize("t1", "e1", tok_p2, "occ_stat_abl2", "service_notification_v1", "notify", n_params_p, "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_abl", blocking_obligation_id="OB_REC")["success"]:
        raise RuntimeError("ABL-02 controller authorization did not reach its required state")
    coord_p.sim_time = 45
    res_ev_p = coord_p.verifier_registry.sign_evidence(
        "service_host_ledger_v2", "key_host_ledger_v2",
        {"evidence_id": "ev_abl2_p", "tenant_id": "t1", "subject_set_digest": dig_p, "resource_version": 10,
         "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
         "observed_time": 45, "valid_until": 200}
    )
    if not coord_p.resolve_original_obligation("t1", "e1", "OB_REC", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree_p, res_ev_p)["success"]:
        raise RuntimeError("ABL-02 controller resolution did not reach its required state")
    coord_p.sim_time = 50
    cl_p = coord_p.gate2_claim("t1", "e1", "occ_stat_abl2")
    if cl_p["success"]:
        coord_p.gateway.submit_claimed_outbox_record("t1", "e1", "occ_stat_abl2", sim_p)

    sim_b = SimulatorGroundTruth()
    coord_b = CoordinatorLedger(disable_gate2_guards=True)
    coord_b.sim_time = 35
    tk_b, orig_tree_b, dig_b = _setup_pending_notice_with_link(coord_b, sim_b, "t1", "e1")
    coord_b.sim_time = 40
    n_params_b = {
        "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
        "status_code": "RECOVERY_INVESTIGATION_PENDING",
        "ticket_id": tk_b["ticket_id"],
        "assigned_owner": "op1"
    }
    tok_b2 = coord_b.issue_authorization_token("t1", "e1", "occ_stat_abl2", "service_notification_v1", "notify", n_params_b, required_edge_id="edge_abl", blocking_obligation_id="OB_REC", expiry=100)
    if not coord_b.gateway.authorize("t1", "e1", tok_b2, "occ_stat_abl2", "service_notification_v1", "notify", n_params_b, "DISPATCH_GUARDED", deadline=100, required_edge_id="edge_abl", blocking_obligation_id="OB_REC")["success"]:
        raise RuntimeError("ABL-02 baseline authorization did not reach its required state")
    coord_b.sim_time = 45
    res_ev_b = coord_b.verifier_registry.sign_evidence(
        "service_host_ledger_v2", "key_host_ledger_v2",
        {"evidence_id": "ev_abl2_b", "tenant_id": "t1", "subject_set_digest": dig_b, "resource_version": 10,
         "subjects": {"host_acc_42": {"restored_balance": 950}}, "closure_data": {"if_match_version_verified": True},
         "observed_time": 45, "valid_until": 200}
    )
    if not coord_b.resolve_original_obligation("t1", "e1", "OB_REC", "service_host_ledger_v2", "VERIFIER_HOST_RECOVERY", orig_tree_b, res_ev_b)["success"]:
        raise RuntimeError("ABL-02 baseline resolution did not reach its required state")
    coord_b.sim_time = 50
    cl_b = coord_b.gate2_claim("t1", "e1", "occ_stat_abl2")
    if cl_b["success"]:
        coord_b.gateway.submit_claimed_outbox_record("t1", "e1", "occ_stat_abl2", sim_b)

    p_delivered = len(sim_p.delivered_notifications)
    b_delivered = len(sim_b.delivered_notifications)
    results.append({
        "ablation_id": "ABL-02",
        "control_mechanism": "Gate 2 Monotonic Clock & Revision Guard Re-Check",
        "conventional_ablation": "Outbox items dispatched without claim-time recheck",
        "fault_injected": "Intervening recovery completion resolves obligation during queue delay",
        "proposed_outcome": f"Suppressed stale claim ({cl_p['state']}); {p_delivered} notifications sent",
        "conventional_failure": f"Bypassed re-check; {b_delivered} stale notifications sent after recovery",
        "invariant_preserved": p_delivered == 0 and b_delivered == 1
    })

    # Ablation 3: Deduplication Acceptance-Interval Contract
    sim_p = SimulatorGroundTruth()
    coord_p3 = CoordinatorLedger()
    sim_p.processor_execute_refund("pay_tx_901", "idemp_ref_abl3", 400, sim_time=1)
    retry_check = coord_p3.evaluate_retry_acceptance_interval(
        participant_id="processor_pay_v1",
        initial_dispatch_time=1,
        check_instant=58,
        remaining_delay_bound_sec=5.0
    )
    if retry_check["retry_permitted"]:
        sim_p.processor_execute_refund("pay_tx_901", "idemp_ref_abl3", 400, sim_time=63)

    sim_b = SimulatorGroundTruth()
    sim_b.processor_execute_refund("pay_tx_901", "idemp_ref_abl3", 400, sim_time=1)
    sim_b.processor_execute_refund("pay_tx_901", "idemp_ref_abl3", 400, sim_time=63)
    b_refunds = sim_b.payments["pay_tx_901"]["refunded_amount"]

    results.append({
        "ablation_id": "ABL-03",
        "control_mechanism": "Deduplication Acceptance-Interval Contract",
        "conventional_ablation": "Blind retry using same key near retention boundary",
        "fault_injected": "5s network latency pushes arrival to t=63 (retention expired at t=61)",
        "proposed_outcome": f"Retry blocked (arr {retry_check['latest_arrival']}s >= {retry_check['conservative_expiry_e_min']}s); physical refunds: ${sim_p.payments['pay_tx_901']['refunded_amount']}",
        "conventional_failure": f"Blind retry arrived at t=63s; duplicate refund executed: ${b_refunds}",
        "invariant_preserved": (not retry_check["retry_permitted"]) and sim_p.payments["pay_tx_901"]["refunded_amount"] == 400 and b_refunds == 800
    })

    # Ablation 4: Conserved-Capacity Credit Exposure Ledger
    sim_p = SimulatorGroundTruth()
    coord_p4 = CoordinatorLedger()
    coord_p4.exposure_manager.initialize_account("pay_tx_901", max_allowable_credit=400, tenant_id="t1")
    coord_p4.exposure_manager.allocate_pending_refund("pay_tx_901", 400)
    sim_p.processor_execute_refund("pay_tx_901", "idemp_p", 400, sim_time=1)
    sim_p.external_bank_dispute("pay_tx_901", "disp_p", 400, sim_time=50)
    coord_p4.exposure_manager.record_issuer_dispute_overlap("pay_tx_901", 400, "disp_p")
    coord_p4.register_obligation("t1", "e1", "DISPUTE_MUTUAL_EXCLUSION", {"type": "DISPUTE_RECONCILIATION", "state": "ACTIVE"})
    dup_params = {"payment_id": "pay_tx_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_p_retry"}
    tok_dup = coord_p4.issue_authorization_token("t1", "e1", "occ_ref_dup", "processor_pay_v1", "refund", dup_params, expiry=100)
    g1_second_refund = coord_p4.gateway.authorize("t1", "e1", tok_dup, "occ_ref_dup", "processor_pay_v1", "refund", dup_params, "PARTICIPANT_GUARDED", 100)
    if g1_second_refund["success"]:
        sim_p.processor_execute_refund("pay_tx_901", "idemp_p_retry", 400, sim_time=55)
    p_total_credited = sim_p.payments["pay_tx_901"]["customer_credited_total"]

    sim_b = SimulatorGroundTruth()
    sim_b.processor_execute_refund("pay_tx_901", "idemp_b", 400, sim_time=1)
    sim_b.external_bank_dispute("pay_tx_901", "disp_b", 400, sim_time=50)
    sim_b.processor_execute_refund("pay_tx_901", "idemp_b_retry", 400, sim_time=55)
    b_total_credited = sim_b.payments["pay_tx_901"]["customer_credited_total"]

    results.append({
        "ablation_id": "ABL-04",
        "control_mechanism": "Conserved-Capacity Credit Exposure Ledger",
        "conventional_ablation": "Scalar predicate matching on payment receipt",
        "fault_injected": "Bank dispute webhook arrives while refund response is lost",
        "proposed_outcome": f"Gate 1 blocked platform retry ({g1_second_refund['error']}); total credit ${p_total_credited}",
        "conventional_failure": f"Blind retry executed; customer credited ${b_total_credited} on $400 charge",
        "invariant_preserved": (not g1_second_refund["success"]) and p_total_credited == 800 and b_total_credited == 1200
    })

    # Ablation 5: Conditional Write (If-Match) via Pre-Dispatch Inverse Plan on Resource Ledger
    sim_p = SimulatorGroundTruth()
    coord_p5 = CoordinatorLedger()
    plan_p5 = coord_p5.create_pre_dispatch_inverse_plan(
        "t1", "e1", "op_adj1", "service_host_ledger_v2", "host_acc_42",
        prestate_version=7, prestate_values={"balance": 1000},
        operation_semantics="DELTA", forward_params={"delta": 150},
        inverse_template={"delta": -150, "description": "inv_adj1"}
    )
    fwd_p5 = sim_p.host_ledger_update("host_acc_42", if_match_version=7, delta=150, desc="adj1", sim_time=1)
    ev_p5 = coord_p5.record_forward_effect_evidence("t1", "e1", "op_adj1", "service_host_ledger_v2", "host_acc_42", fwd_p5["new_version"], plan_p5.plan_digest)
    sim_p.host_ledger_update("host_acc_42", if_match_version=8, delta=-50, desc="cleaning", sim_time=20)
    comp_p5 = coord_p5.execute_conditional_compensation("t1", "e1", plan_p5.plan_id, ev_p5["evidence_id"], "HOST_RECOVERY_OBLIGATION", sim_p)
    if comp_p5["success"] or comp_p5["status_code"] != 412:
        raise RuntimeError("ABL-05 compensation conflict did not reach its required state")
    sim_p.host_ledger_update("host_acc_42", if_match_version=9, delta=-150, desc="manual_recovery", sim_time=45)
    p_final_balance = sim_p.host_accounts["host_acc_42"]["balance"]

    sim_b = SimulatorGroundTruth()
    sim_b.host_ledger_update("host_acc_42", if_match_version=7, delta=150, desc="adj1", sim_time=1)
    sim_b.host_ledger_update("host_acc_42", if_match_version=8, delta=-50, desc="cleaning", sim_time=20)
    sim_b.host_ledger_blind_restore("host_acc_42", target_version=7, target_balance=1000, desc="blind_rollback", sim_time=30)
    b_final_balance = sim_b.host_accounts["host_acc_42"]["balance"]

    results.append({
        "ablation_id": "ABL-05",
        "control_mechanism": "Conditional Write (If-Match) on Resource Ledger",
        "conventional_ablation": "Blind restore of prestate version 7",
        "fault_injected": "Intervening legitimate cleaning fee deduction at version 8 -> 9",
        "proposed_outcome": f"412 rejected conflict; cleaning fee preserved; final balance ${p_final_balance}",
        "conventional_failure": f"Blind write clobbered cleaning fee; final balance ${b_final_balance} ($50 lost update)",
        "invariant_preserved": p_final_balance == 950 and b_final_balance == 1000
    })

    _safe_write_json(output_dir, "ablation_results.json", results)
    return results
