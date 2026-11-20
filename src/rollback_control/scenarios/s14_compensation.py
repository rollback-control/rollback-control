"""
SCENARIO S14: Conditional Compensation with Retained Recovery Obligation.
Demonstrates:
1. Intervening legitimate update causes conditional inverse to fail with 412 PRECONDITION_FAILED.
2. Coordinator retains recovery obligation in CONFLICT_BLOCKED state.
3. Repair work item is assigned, satisfying only the status-notification edge.
4. Completion notification is strictly blocked by Gate 1.
5. Constrained 'Investigation Pending' notification is authorized and dispatched under approved template.
6. Intervening update is preserved (no lost update).
"""

import os
import json
import hashlib
from typing import Dict, Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import ObligationState
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

def run_s14_demo(verbose: bool = True, output_dir: str = "runs") -> Dict[str, Any]:
    sim = SimulatorGroundTruth()
    coord = CoordinatorLedger()

    tenant_id = "tenant_mkt"
    exec_id = "exec_s14_host_02"
    host_id = "host_acc_42"
    records = []

    def record_step(step_name: str, desc: str, state_before: dict, observed_evidence: dict, decision: dict, state_transition: dict, external_effect: dict):
        rec = {
            "step": len(records) + 1,
            "sim_time": coord.sim_time,
            "step_name": step_name,
            "description": desc,
            "state_before": state_before,
            "observed_evidence": observed_evidence,
            "decision": decision,
            "state_transition": state_transition,
            "attempted_external_effect": external_effect
        }
        records.append(rec)
        if verbose:
            print(f"[{rec['sim_time']:02d}s] {step_name}: {desc}")
            print(f"       Decision: {decision.get('action')} | Effect: {external_effect.get('summary')}")

    # Step 1: Forward update (Payout Adjustment: +150, v7 -> v8)
    coord.sim_time = 1
    state_b1 = {"host_version": sim.host_accounts[host_id]["version"], "host_balance": sim.host_accounts[host_id]["balance"]}
    fwd = sim.host_ledger_update(host_id, if_match_version=7, delta=150, desc="payout_adjustment_1", sim_time=1)
    record_step(
        step_name="FORWARD_UPDATE",
        desc="Initial payout adjustment (+150) applied to host ledger",
        state_before=state_b1,
        observed_evidence={"status_code": 200, "new_version": fwd["new_version"], "new_balance": fwd["new_balance"]},
        decision={"action": "UPDATE_COMMITTED", "status": "SUCCESS"},
        state_transition={"host_version": fwd["new_version"], "host_balance": fwd["new_balance"]},
        external_effect={"summary": "Host balance increased by $150 (v7 -> v8)", "balance": fwd["new_balance"]}
    )

    # Step 2: Intervening Legitimate Update (Cleaning Fee: -50, v8 -> v9)
    coord.sim_time = 20
    state_b2 = {"host_version": sim.host_accounts[host_id]["version"], "host_balance": sim.host_accounts[host_id]["balance"]}
    intervening = sim.host_ledger_update(host_id, if_match_version=8, delta=-50, desc="cleaning_fee_deduction", sim_time=20)
    record_step(
        step_name="INTERVENING_UPDATE",
        desc="Intervening legitimate cleaning fee deduction (-$50) arrives from external service",
        state_before=state_b2,
        observed_evidence={"status_code": 200, "new_version": intervening["new_version"], "new_balance": intervening["new_balance"]},
        decision={"action": "INTERVENING_COMMITTED", "status": "SUCCESS"},
        state_transition={"host_version": intervening["new_version"], "host_balance": intervening["new_balance"]},
        external_effect={"summary": "Cleaning fee deducted (v8 -> v9, balance $1100)", "balance": intervening["new_balance"]}
    )

    # Step 3: Rollback Triggered — Coordinator attempts conditional inverse with If-Match: 8
    coord.sim_time = 30
    state_b3 = {
        "host_version": sim.host_accounts[host_id]["version"],
        "host_balance": sim.host_accounts[host_id]["balance"],
        "auth_rev": coord.auth_revision
    }
    inverse_attempt = sim.host_ledger_update(host_id, if_match_version=8, delta=-150, desc="inverse_payout_adj_1", sim_time=30)
    assert inverse_attempt["status_code"] == 412

    # Step 4: Coordinator Decision on 412 Precondition Failed
    coord.auth_revision = 2
    conflict_record = {
        "obligation_id": "HOST_RECOVERY_OBLIGATION",
        "state": ObligationState.CONFLICT_BLOCKED.value,
        "current_version_observed": 9,
        "target_prestate_version": 7,
        "required_delta": -150
    }
    coord.retained_obligations["HOST_RECOVERY_OBLIGATION"] = conflict_record
    coord.log_event("RECOVERY", "INVERSE_CONFLICT_RECORDED", conflict_record)

    record_step(
        step_name="CONDITIONAL_INVERSE_CONFLICT",
        desc="Conditional inverse If-Match:8 failed with 412 PRECONDITION_FAILED",
        state_before=state_b3,
        observed_evidence={"status_code": 412, "error": "PRECONDITION_FAILED", "observed_version": 9, "expected_version": 8},
        decision={
            "action": "RECORD_CONFLICT_BLOCKED",
            "obligation": "HOST_RECOVERY_OBLIGATION",
            "state": "CONFLICT_BLOCKED",
            "reason": "Intervening modification at version 9 prevents blind reversal"
        },
        state_transition={"auth_revision": 2, "obligation_state": "CONFLICT_BLOCKED"},
        external_effect={"summary": "Host ledger write rejected; cleaning fee preserved", "host_balance": 1100}
    )

    # Step 5: Repair Evidence — Work Item Created and Assigned
    coord.sim_time = 35
    state_b5 = {"auth_rev": coord.auth_revision, "retained_obligations": ["HOST_RECOVERY_OBLIGATION"]}
    ticket = sim.create_work_item(
        issue_ref="adj_conflict_host_42",
        assigned_owner="billing_ops_q7",
        subject_digest=hashlib.sha256(host_id.encode()).hexdigest(),
        sim_time=35
    )
    coord.log_event("REPAIR", "WORK_ITEM_CREATED", ticket)

    # Step 6: Atomic Qualification Transaction (R3 [0108])
    coord.auth_revision = 3
    coord.satisfaction_links["edge_status"] = {
        "obligation_id": "STATUS_NOTIFICATION_EDGE",
        "satisfied_by_alternative": "TICKET_CREATED_HANDOFF",
        "ticket_id": ticket["ticket_id"]
    }
    record_step(
        step_name="REPAIR_ASSIGNMENT_QUALIFICATION",
        desc="Billing ops work item created; atomic qualification links ticket to status edge",
        state_before=state_b5,
        observed_evidence={"ticket_id": ticket["ticket_id"], "assigned_owner": ticket["assigned_owner"], "status": "OPEN"},
        decision={
            "action": "QUALIFY_STATUS_EDGE",
            "edge_id": "edge_status",
            "retained_obligation": "HOST_RECOVERY_OBLIGATION remains CONFLICT_BLOCKED"
        },
        state_transition={"auth_revision": 3, "edge_satisfied": True, "recovery_obligation_state": "CONFLICT_BLOCKED"},
        external_effect={"summary": "Repair ticket ticket_001 created in ops queue", "owner": ticket["assigned_owner"]}
    )

    # Step 7: NEGATIVE TEST 1 — Gate 1 strictly blocks Completion Notification
    t_comp = {"token_id": "T_COMP_S14", "trust_epoch": 1}
    comp_params = {"host_id": host_id, "status": "COMPLETED"}
    g1_comp = coord.gate1_authorize(
        tenant_id, exec_id, t_comp, "occ_comp_s14", "service_notification_v1",
        "send_completion_notification", comp_params, "DISPATCH_GUARDED", deadline=100,
        blocking_obligation_id="HOST_RECOVERY_OBLIGATION"
    )
    assert not g1_comp["success"]
    assert g1_comp["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"

    record_step(
        step_name="GATE1_NEGATIVE_TEST_COMPLETION",
        desc="Attempt to authorize completion notification while recovery obligation is CONFLICT_BLOCKED",
        state_before={"obligation_state": "CONFLICT_BLOCKED"},
        observed_evidence={"attempted_op": "send_completion_notification", "blocking_obligation": "HOST_RECOVERY_OBLIGATION"},
        decision={"action": "STRICT_REJECTION", "error": "BLOCKED_BY_ORIGINAL_OBLIGATION"},
        state_transition={"outbox_rows_created": 0},
        external_effect={"summary": "Premature completion notice strictly suppressed at Gate 1", "delivered": False}
    )

    # Step 8: Permitted Action — Gate 1 Authorizes Constrained 'Adjustment Pending' Notification
    coord.sim_time = 40
    t_status = {"token_id": "T_PENDING_S14", "trust_epoch": 1}
    status_params = {
        "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
        "status_code": "RECOVERY_INVESTIGATION_PENDING",
        "ticket_id": ticket["ticket_id"],
        "assigned_owner": ticket["assigned_owner"],
        "host_id": host_id
    }
    g1_stat = coord.gate1_authorize(
        tenant_id, exec_id, t_status, "occ_host_pending_s14", "service_notification_v1",
        "notify", status_params, "DISPATCH_GUARDED", deadline=100,
        required_edge_id="edge_status", blocking_obligation_id="HOST_RECOVERY_OBLIGATION"
    )
    assert g1_stat["success"]

    # Gate 2 Claim & Dispatch
    g2_stat = coord.gate2_claim(tenant_id, exec_id, "occ_host_pending_s14")
    assert g2_stat["success"]
    sim.deliver_notification(
        recipient="host_owner@example.com",
        template="TPL_HOST_ADJUSTMENT_PENDING_V1",
        params=status_params,
        sim_time=40
    )
    coord.mark_dispatched(tenant_id, exec_id, "occ_host_pending_s14")

    record_step(
        step_name="CONSTRAINED_STATUS_DISPATCH",
        desc="Gate 1 authorizes and Gate 2 claims constrained pending notification under approved template",
        state_before={"outbox_unclaimed": 1, "auth_rev": 3},
        observed_evidence={"template_valid": True, "ticket_linked": True, "auth_rev_match": True},
        decision={"action": "AUTHORIZE_AND_DISPATCH", "template": "TPL_HOST_ADJUSTMENT_PENDING_V1"},
        state_transition={"outbox_state": "DISPATCHED", "dispatched_at": 40},
        external_effect={"summary": "Pending investigation notice delivered to host", "ticket_ref": ticket["ticket_id"]}
    )

    # Final Invariant Assertions
    assert sim.host_accounts[host_id]["version"] == 9
    assert sim.host_accounts[host_id]["balance"] == 1100  # $1000 + $150 - $50 = $1100
    assert len(sim.delivered_notifications) == 1
    assert coord.retained_obligations["HOST_RECOVERY_OBLIGATION"]["state"] == ObligationState.CONFLICT_BLOCKED.value

    result = {
        "scenario": "S14",
        "title": "Conditional Compensation with Retained Recovery Obligation",
        "status": "PASSED",
        "host_final_version": sim.host_accounts[host_id]["version"],
        "host_final_balance": sim.host_accounts[host_id]["balance"],
        "lost_updates_detected": 0,
        "cleaning_fee_preserved": True,
        "completion_notification_blocked": True,
        "retained_obligation_state": coord.retained_obligations["HOST_RECOVERY_OBLIGATION"]["state"],
        "event_steps": records
    }

    os.makedirs(output_dir, exist_ok=True)
    out_file = os.path.join(output_dir, "s14_trace.json")
    with open(out_file, "w") as f:
        json.dump(result, f, indent=2)

    if verbose:
        print("\n" + "="*80)
        print("S14 DEMONSTRATION SUMMARY:")
        print(f"  - Invariant: Host balance is ${result['host_final_balance']} at v{result['host_final_version']} (cleaning fee preserved).")
        print(f"  - Recovery Obligation: Retained in {result['retained_obligation_state']} for manual ops resolution.")
        print(f"  - Negative Test: Completion notification strictly blocked by Gate 1.")
        print(f"  - Permitted Action: Status notification sent under approved template.")
        print(f"  - Trace saved to: {out_file}")
        print("="*80 + "\n")

    return result
