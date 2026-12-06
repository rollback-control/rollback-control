"""
Standalone Quickstart for rollback_control.
Demonstrates basic two-gate authorization and outbox registration.
"""

from rollback_control.core.ledger import CoordinatorLedger

def main():
    print("Running rollback_control Quickstart...")
    coord = CoordinatorLedger()

    tenant_id = "tenant_mkt"
    exec_id = "exec_demo_01"
    occ_id = "occ_refund_101"
    params = {"payment_id": "pay_901", "amount": 400, "currency": "USD", "idempotency_key": "idemp_101"}
    coord.exposure_manager.initialize_account("pay_901", max_allowable_credit=400, currency="USD", tenant_id=tenant_id)
    token = coord.issue_authorization_token(
        tenant_id=tenant_id,
        exec_id=exec_id,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        token_id="T_DEMO_01",
        expiry=100
    )

    # Gate 1: Atomic Authorization via Credential-Holding Gateway
    print("\n1. Invoking Gate 1 Authorization...")
    g1 = coord.gateway.authorize(
        tenant_id=tenant_id,
        exec_id=exec_id,
        token=token,
        occurrence_id=occ_id,
        participant_id="processor_pay_v1",
        op_name="refund",
        params=params,
        deadline=100
    )
    print(f"   Gate 1 Status: {g1['status']} (Row Created: {g1['success']})")

    # Gate 2: Guarded Dispatch-Claim
    print("\n2. Invoking Gate 2 Dispatch-Claim...")
    g2 = coord.gate2_claim(tenant_id, exec_id, occ_id)
    print(f"   Gate 2 Status: Claimed={g2['success']} (Dispatch State: {g2['outbox_record']['dispatch_state']})")
    print("\nQuickstart completed successfully!")

if __name__ == "__main__":
    main()
