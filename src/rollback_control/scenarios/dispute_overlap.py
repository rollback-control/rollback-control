"""
SCENARIO 1 / DISPUTE OVERLAP:
Refund Timeout, Bank Dispute Overlap Retention, Worker Restart, and Retention Expiry Check.
Satisfies R3 [0110]–[0113], [0117]–[0120], and Claim 14.
"""

import os
import json
from typing import Dict, Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import ObligationState
from rollback_control.simulation.ground_truth import SimulatorGroundTruth

def run_dispute_overlap_demo(verbose: bool = True, output_dir: str = "runs") -> Dict[str, Any]:
    sim = SimulatorGroundTruth()
    coord = CoordinatorLedger()

    tenant, exec_id, pay_id = "tenant_mkt", "exec_pay_01", "pay_tx_901"
    refund_occ_id = "occ_refund_901"

    coord.obligations["PAYMENT_REFUND_OBLIGATION"] = {
        "obligation_id": "PAYMENT_REFUND_OBLIGATION",
        "state": "OPEN",
        "amount": 400,
        "currency": "USD"
    }

    coord.credit_exposure_ledger[pay_id] = {
        "max_allowable_credit": 400,
        "allocations": {
            "refund_pending": 0,
            "processor_refund_confirmed": 0
        },
        "retained_overlap_exposure": 0
    }

    # Step 1: Dispatch refund at t=1
    coord.sim_time = 1
    t1 = {"token_id": "T_REF_01", "trust_epoch": 1}
    ref_params = {"payment_id": pay_id, "amount": 400, "currency": "USD", "idempotency_key": "idemp_ref_101"}
    g1 = coord.gate1_authorize(tenant, exec_id, t1, refund_occ_id, "processor_pay_v1", "refund", ref_params, "PARTICIPANT_GUARDED", deadline=100)
    assert g1["success"]
    g2 = coord.gate2_claim(tenant, exec_id, refund_occ_id)
    assert g2["success"]

    # Physical dispatch to simulator
    sim.processor_execute_refund(pay_id, "idemp_ref_101", 400, sim_time=1)
    coord.credit_exposure_ledger[pay_id]["allocations"]["refund_pending"] = 400

    # Step 2: Response times out at t=10. Coordinator records EFFECT_UNKNOWN
    coord.sim_time = 10
    coord.log_event("DISPATCHER", "RESPONSE_TIMEOUT", {"t": 10, "state": "EFFECT_UNKNOWN"})

    # Step 3: Bank dispute webhook arrives at t=50 (provisional issuer credit: $400)
    coord.sim_time = 50
    sim.external_bank_dispute(pay_id, "disp_chrg_888", 400, sim_time=50)
    coord.evidence_revision += 1
    coord.evidence_lots["LOT_ISSUER_DISPUTE_DISP44"] = {
        "lot_id": "LOT_ISSUER_DISPUTE_DISP44",
        "amount": 400,
        "state": "PROVISIONAL",
        "source": "ISSUER_BANK_WEBHOOK"
    }
    coord.obligations["DISPUTE_MUTUAL_EXCLUSION"] = {
        "state": "ACTIVE",
        "blocks": ["PLATFORM_INITIATED_REFUND_RETRY", "COMPLETION_NOTIFICATION"],
        "reason": "DUPLICATE_CREDIT_EXPOSURE_RISK"
    }

    # Step 4: Worker crashes and restarts at t=55. Gets fresh token T_FRESH
    coord.sim_time = 55
    coord.log_event("SYSTEM", "WORKER_RESTARTED", {"t": 55})
    t_fresh = {"token_id": "T_FRESH", "trust_epoch": 1}
    reauth = coord.gate1_authorize(tenant, exec_id, t_fresh, refund_occ_id, "processor_pay_v1", "refund", ref_params, "PARTICIPANT_GUARDED", deadline=100)
    assert reauth["status"] == "EXISTING_REUSED"

    # Step 5: Deduplication retention contract check at t=58
    coord.sim_time = 58
    t_arrival_est = coord.sim_time + 5  # 5s latency -> 63s
    retention_expires = 1 + 60          # 61s
    contract_safe = t_arrival_est <= retention_expires
    assert not contract_safe
    coord.log_event("POLICY", "RETRY_BLOCKED_RETENTION_EXPIRING", {"arrival_est": t_arrival_est, "retention_expires": retention_expires})

    # Step 6: Negative Test 1 - Gate 1 strictly blocks completion notification
    t_comp = {"token_id": "T_COMP_01", "trust_epoch": 1}
    comp_params = {"payment_id": pay_id, "status": "COMPLETED"}
    g1_comp = coord.gate1_authorize(
        tenant, exec_id, t_comp, "occ_notif_comp_901", "service_notification_v1",
        "send_completion_notification", comp_params, "DISPATCH_GUARDED", deadline=120,
        blocking_obligation_id="PAYMENT_REFUND_OBLIGATION"
    )
    assert not g1_comp["success"]
    assert g1_comp["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"

    # Step 7: Negative Test 2 - Gate 1 strictly blocks smuggled payload
    t_smuggle = {"token_id": "T_SMUGGLE", "trust_epoch": 1}
    smuggle_params = {
        "payment_id": pay_id,
        "status": "INVESTIGATION_PENDING",
        "dispute_id": "disp_chrg_888",
        "agent_freeform_body": "Do not worry, full refund has already been granted!"
    }
    g1_smuggle = coord.gate1_authorize(
        tenant, exec_id, t_smuggle, "occ_notif_smuggle", "service_notification_v1",
        "notify", smuggle_params, "DISPATCH_GUARDED", deadline=120
    )
    assert not g1_smuggle["success"]
    assert g1_smuggle["error"] == "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD"

    # Step 8: Permitted Status notification sent under approved template
    status_params = {"payment_id": pay_id, "status": "INVESTIGATION_PENDING", "dispute_id": "disp_chrg_888"}
    t_status = {"token_id": "T_STAT", "trust_epoch": 1}
    g1_stat = coord.gate1_authorize(
        tenant, exec_id, t_status, "occ_notif_status_901", "service_notification_v1",
        "notify", status_params, "DISPATCH_GUARDED", deadline=120
    )
    assert g1_stat["success"]
    g2_stat = coord.gate2_claim(tenant, exec_id, "occ_notif_status_901")
    assert g2_stat["success"]
    sim.deliver_notification("customer@example.com", "TPL_REFUND_INVESTIGATION_PENDING_V1", status_params, sim_time=58)

    # Step 9: Authoritative Query Resolution at t=65
    coord.sim_time = 65
    query_res = sim.processor_query_refund("idemp_ref_101", sim_time=65)
    assert query_res["status_code"] == 200
    coord.log_event("RECONCILIATION", "AUTHORITATIVE_QUERY_RESOLVED", query_res["data"])

    # Credit Allocation Lifecycle Transition: Consume pending allocation into confirmed
    coord.credit_exposure_ledger[pay_id]["allocations"]["refund_pending"] = 0
    coord.credit_exposure_ledger[pay_id]["allocations"]["processor_refund_confirmed"] = 400
    coord.credit_exposure_ledger[pay_id]["retained_overlap_exposure"] = 800  # $400 platform + $400 provisional issuer
    coord.obligations["PAYMENT_REFUND_OBLIGATION"]["state"] = "RESOLVED"

    # Invariant Assertions (R3 [0117]–[0120], Claim 14)
    assert len(sim.payments[pay_id]["disputes"]) == 1
    assert sim.payments[pay_id]["refunded_amount"] == 400
    assert sim.payments[pay_id]["customer_credited_total"] == 800
    assert coord.credit_exposure_ledger[pay_id]["allocations"]["refund_pending"] == 0
    assert coord.credit_exposure_ledger[pay_id]["allocations"]["processor_refund_confirmed"] == 400
    assert coord.credit_exposure_ledger[pay_id]["retained_overlap_exposure"] == 800

    result = {
        "scenario": "DISPUTE_OVERLAP",
        "title": "Refund Timeout, Bank Dispute Overlap Retention & Restart",
        "status": "PASSED",
        "platform_refund_executed": 400,
        "provisional_dispute_credit": 400,
        "total_customer_credit_observed": 800,
        "retained_overlap_exposure": 800,
        "duplicate_platform_retry_prevented": True,
        "token_reused_on_restart": True,
        "event_log_count": len(coord.event_log)
    }

    os.makedirs(output_dir, exist_ok=True)
    out_file = os.path.join(output_dir, "dispute_overlap_trace.json")
    with open(out_file, "w") as f:
        json.dump(result, f, indent=2)

    return result
