"""
SCENARIO S24: Invalidation of Stale Queued Message Before Dispatch.
Demonstrates:
1. An outbox message (Pending Status Notice) is queued during an active conflict obligation.
2. An operator completes manual recovery at t=45, resolving the obligation and incrementing auth_rev.
3. A delayed worker attempts Gate 2 claim at t=50.
4. Gate 2 rechecks authority, detects revision mismatch and obligation resolution, and marks the row STALE_BLOCKED.
5. The stale notification is suppressed from external dispatch (zero ghost messages).
"""

import os
import json
import hashlib
from typing import Dict, Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import ObligationState, DispatchState
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

def run_s24_demo(verbose: bool = True, output_dir: str = "runs") -> Dict[str, Any]:
    sim = SimulatorGroundTruth()
    coord = CoordinatorLedger()

    tenant_id = "tenant_mkt"
    exec_id = "exec_s24_host_02"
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

    # Initial Setup: Host account has version 9 ($1100), conflict recorded
    coord.sim_time = 35
    sim.host_accounts[host_id]["version"] = 9
    sim.host_accounts[host_id]["balance"] = 1100
    coord.auth_revision = 3

    coord.retained_obligations["HOST_RECOVERY_OBLIGATION"] = {
        "obligation_id": "HOST_RECOVERY_OBLIGATION",
        "state": ObligationState.CONFLICT_BLOCKED.value,
        "current_version_observed": 9,
        "target_prestate_version": 7,
        "required_delta": -150
    }
    ticket = sim.create_work_item(
        issue_ref="adj_conflict_host_42",
        assigned_owner="billing_ops_q7",
        subject_digest=hashlib.sha256(host_id.encode()).hexdigest(),
        sim_time=35
    )

    # Step 1: Queue 'Adjustment Pending' status message in outbox at t=40 (auth_rev=3)
    coord.sim_time = 40
    t_pending = {"token_id": "T_PENDING_S24", "trust_epoch": 1}
    status_params = {
        "template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
        "status_code": "RECOVERY_INVESTIGATION_PENDING",
        "ticket_id": ticket["ticket_id"],
        "assigned_owner": ticket["assigned_owner"],
        "host_id": host_id
    }
    g1_p = coord.gate1_authorize(
        tenant_id, exec_id, t_pending, "occ_host_pending_s24", "service_notification_v1",
        "notify", status_params, "DISPATCH_GUARDED", deadline=100,
        blocking_obligation_id="HOST_RECOVERY_OBLIGATION"
    )
    assert g1_p["success"]

    record_step(
        step_name="OUTBOX_MESSAGE_QUEUED",
        desc="Gate 1 authorizes pending status message into outbox (auth_rev=3, deadline=100s)",
        state_before={"outbox_count": 0, "auth_rev": 3},
        observed_evidence={"token_valid": True, "obligation_state": "CONFLICT_BLOCKED"},
        decision={"action": "QUEUE_OUTBOX_ROW", "occurrence_id": "occ_host_pending_s24"},
        state_transition={"outbox_state": "UNCLAIMED", "auth_rev_guard": 3, "deadline": 100},
        external_effect={"summary": "Message registered in outbox; awaiting worker dispatch claim", "dispatched": False}
    )

    # Step 2: Invalidation Race — Operator completes manual recovery at t=45
    coord.sim_time = 45
    state_b2 = {
        "host_version": sim.host_accounts[host_id]["version"],
        "host_balance": sim.host_accounts[host_id]["balance"],
        "auth_rev": coord.auth_revision
    }
    manual_recovery = sim.host_ledger_update(
        host_id, if_match_version=9, delta=-150, desc="manual_recovery_payout_adj_1", sim_time=45
    )
    assert manual_recovery["status_code"] == 200

    # Advance auth_revision to 4 and mark obligation RESOLVED
    coord.auth_revision = 4
    coord.retained_obligations["HOST_RECOVERY_OBLIGATION"]["state"] = ObligationState.RESOLVED.value
    coord.log_event("OBLIGATION", "HOST_RECOVERY_RESOLVED", {"t": 45, "new_auth_rev": 4})

    record_step(
        step_name="OPERATOR_MANUAL_RECOVERY_COMMITTED",
        desc="Billing operator applies manual -150 adjustment (v9 -> v10); obligation transitions to RESOLVED",
        state_before=state_b2,
        observed_evidence={"status_code": 200, "new_version": 10, "new_balance": 950},
        decision={
            "action": "RESOLVE_OBLIGATION_AND_BUMP_AUTH_REV",
            "obligation": "HOST_RECOVERY_OBLIGATION",
            "new_state": "RESOLVED",
            "new_auth_rev": 4
        },
        state_transition={"host_version": 10, "host_balance": 950, "auth_revision": 4, "obligation_state": "RESOLVED"},
        external_effect={"summary": "Host balance updated to $950 (v10); payout fully recovered", "balance": 950}
    )

    # Step 3: Delayed Worker Attempts Gate 2 Claim at t=50 (After Resolution)
    coord.sim_time = 50
    state_b3 = {
        "occurrence_id": "occ_host_pending_s24",
        "stored_auth_rev": 3,
        "current_auth_rev": 4,
        "stored_obligation_state": "RESOLVED"
    }
    claim_attempt = coord.gate2_claim(tenant_id, exec_id, "occ_host_pending_s24")
    assert not claim_attempt["success"]
    assert claim_attempt["state"] == DispatchState.STALE_BLOCKED.value

    outbox_rec = coord.outbox[(tenant_id, exec_id, "occ_host_pending_s24")]
    assert outbox_rec["dispatch_state"] == DispatchState.STALE_BLOCKED.value

    record_step(
        step_name="GATE2_STALE_CLAIM_SUPPRESSED",
        desc="Delayed worker attempts Gate 2 claim; Gate 2 re-checks authority and strictly rejects dispatch",
        state_before=state_b3,
        observed_evidence={
            "sim_time": 50,
            "deadline": 100,
            "clock_valid": True,
            "stored_auth_rev": 3,
            "current_auth_rev": 4,
            "auth_rev_match": False,
            "blocking_obligation_state": "RESOLVED"
        },
        decision={
            "action": "REJECT_AND_SUPPRESS_DISPATCH",
            "error": claim_attempt["error"],
            "new_outbox_state": "STALE_BLOCKED",
            "reason": "Obligation already resolved and auth_revision bumped to 4"
        },
        state_transition={"outbox_state": "STALE_BLOCKED", "claimed": False},
        external_effect={"summary": "Stale pending message permanently suppressed; 0 notifications delivered", "delivered_count": 0}
    )

    # Invariant Verification
    assert sim.host_accounts[host_id]["version"] == 10
    assert sim.host_accounts[host_id]["balance"] == 950  # 1000 + 150 - 50 - 150 = 950
    assert len(sim.delivered_notifications) == 0  # Zero stale messages delivered
    assert outbox_rec["dispatch_state"] == "STALE_BLOCKED"

    result = {
        "scenario": "S24",
        "title": "Invalidation of Stale Queued Message Before Dispatch",
        "status": "PASSED",
        "host_final_version": sim.host_accounts[host_id]["version"],
        "host_final_balance": sim.host_accounts[host_id]["balance"],
        "stale_notification_suppressed": True,
        "delivered_notification_count": len(sim.delivered_notifications),
        "outbox_final_state": outbox_rec["dispatch_state"],
        "gate2_rejection_reason": claim_attempt["error"],
        "event_steps": records
    }

    os.makedirs(output_dir, exist_ok=True)
    out_file = os.path.join(output_dir, "s24_trace.json")
    with open(out_file, "w") as f:
        json.dump(result, f, indent=2)

    if verbose:
        print("\n" + "="*80)
        print("S24 DEMONSTRATION SUMMARY:")
        print(f"  - Invariant: Host balance is ${result['host_final_balance']} at v{result['host_final_version']}.")
        print(f"  - Gate 2 Rejection: {result['gate2_rejection_reason']} -> Outbox state is {result['outbox_final_state']}.")
        print(f"  - External Wire Effect: {result['delivered_notification_count']} delivered notifications (Stale message SUPPRESSED).")
        print(f"  - Trace saved to: {out_file}")
        print("="*80 + "\n")

    return result
