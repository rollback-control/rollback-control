"""
Declared Provider Capability Manifests.
Every adapter explicitly specifies its operation version, evidence authority,
identity and scope binding, freshness condition, temporal-closure capability,
retention horizons, and supported verifications (Claim 1(a)-(b), 5, 9, 11, 13, 14).
"""

from typing import Any, Dict

API_MANIFESTS: Dict[str, Dict[str, Any]] = {
    "stripe_like_payment_processor": {
        "participant_id": "processor_pay_v1",
        "api_version": "2026-10-15",
        "operation_version": "2026-10-15.v1",
        "effect_type": "FINANCIAL_SETTLEMENT",
        "evidence_authority": "PROCESSOR_AUTHORITY_STRIPE_V1",
        "identity_and_scope_binding": ["tenant_id", "payment_id", "amount", "currency"],
        "verifier_identity_bindings": {
            "VERIFIER_PROCESSOR_REFUND_STATUS": ["tenant_id", "payment_id", "amount", "currency", "idempotency_key"],
            "VERIFIER_DISPUTE_WEBHOOK": ["tenant_id", "payment_id", "dispute_id", "amount", "currency"]
        },
        "freshness_condition": {"max_age_sec": 300, "requires_monotonic_sequence": True},
        "temporal_closure_capability": "ACCEPTANCE_DEADLINE_AND_QUERY_BOUND",
        "supported_verifiers": ["VERIFIER_PROCESSOR_REFUND_STATUS", "VERIFIER_DISPUTE_WEBHOOK"],
        "supported_operations": ["refund", "query_refund"],
        "registered_keys": ["key_processor_pay_v1"],
        "capabilities": {
            "supports_idempotency_keys": True,
            "idempotency_retention_sec": 60,
            "includes_retention_endpoint": False,
            "supports_authoritative_status_query": True,
            "supports_authoritative_query": True,
            "query_endpoint": "/v1/refunds/{refund_id}",
            "dispute_webhook_topic": "charge.dispute.created",
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "enforces_acceptance_deadline": True,
            "supports_conditional_write": True,
            "supports_temporal_closure": True
        },
        "limitations": [
            "Idempotency cache expires strictly after 60 seconds",
            "Queries past 60s without cached status return 404 NOT_FOUND",
            "Processor status and trace reference alone do not prove cardholder issuer posting"
        ]
    },
    "issuer_posting_authority": {
        "participant_id": "service_issuer_posting_v1",
        "api_version": "2026-10-20",
        "operation_version": "2026-10-20.v1",
        "effect_type": "ISSUER_CREDIT_POSTING",
        "evidence_authority": "ISSUER_BANK_POSTING_AUTHORITY_V1",
        "identity_and_scope_binding": ["tenant_id", "payment_id", "credit_effect_id", "amount", "currency", "destination_scope"],
        "freshness_condition": {"max_age_sec": 600, "requires_finality": "FINAL"},
        "temporal_closure_capability": "BANK_SETTLEMENT_FINALITY",
        "supported_verifiers": ["VERIFIER_ISSUER_POSTING_FINAL"],
        "supported_operations": ["verify_posting"],
        "registered_keys": ["key_issuer_posting_v1"],
        "capabilities": {
            "supports_authoritative_query": True,
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "supports_conditional_write": True,
            "supports_temporal_closure": True
        },
        "limitations": [
            "Provisional or reversed postings do not satisfy final customer-credit predicate"
        ]
    },
    "host_ledger_service": {
        "participant_id": "service_host_ledger_v2",
        "api_version": "2026-09-01",
        "operation_version": "2026-09-01.v2",
        "effect_type": "VERSIONED_RESOURCE",
        "evidence_authority": "HOST_LEDGER_VERSION_AUTHORITY_V2",
        "identity_and_scope_binding": ["tenant_id", "subject_set_digest", "resource_version"],
        "freshness_condition": {"max_age_sec": 120, "requires_exact_version": True},
        "temporal_closure_capability": "IF_MATCH_VERSION_FENCE",
        "supported_verifiers": ["VERIFIER_VERSIONED_RESOURCE", "VERIFIER_HOST_RECOVERY"],
        "supported_operations": ["conditional_update", "inverse_update"],
        "registered_keys": ["key_host_ledger_v2"],
        "capabilities": {
            "supports_conditional_write": True,
            "conditional_header": "If-Match",
            "version_field": "resource_version",
            "supports_authoritative_query": True,
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "enforces_acceptance_deadline": True,
            "supports_temporal_closure": True
        },
        "limitations": [
            "Conditional updates fail with 412 if intervening modifications occurred",
            "Does not support automatic 3-way merge"
        ]
    },
    "native_fenced_inventory_service": {
        "participant_id": "service_native_fenced_v1",
        "api_version": "2026-10-01",
        "operation_version": "2026-10-01.v1",
        "effect_type": "NATIVE_FENCED",
        "evidence_authority": "NATIVE_FENCE_AUTHORITY_V1",
        "identity_and_scope_binding": ["tenant_id", "subject_set_digest"],
        "freshness_condition": {"max_age_sec": 300, "requires_epoch_fence": True},
        "temporal_closure_capability": "NATIVE_REJECTION_TOMBSTONE_FENCE",
        "supported_verifiers": ["VERIFIER_NATIVE_FENCE_CLOSURE", "VERIFIER_RESOURCE_REASSIGNMENT"],
        "supported_operations": ["reserve", "commit", "cancel", "reassign"],
        "registered_keys": ["key_native_fenced_v1"],
        "capabilities": {
            "supports_epoch_fencing": True,
            "supports_rejection_tombstone": True,
            "supports_conditional_write": True,
            "supports_authoritative_query": True,
            "idempotency_retention_sec": 3600,
            "validity_mode": "PARTICIPANT_GUARDED",
            "supported_validity_modes": ["PARTICIPANT_GUARDED", "DISPATCH_GUARDED", "SNAPSHOT_ONLY"],
            "enforces_acceptance_deadline": True,
            "supports_temporal_closure": True
        },
        "limitations": [
            "Cancellation must establish rejection tombstone to exclude delayed reserve"
        ]
    },
    "jira_like_work_item_service": {
        "participant_id": "service_work_item_v1",
        "api_version": "2026-08-01",
        "operation_version": "2026-08-01.v1",
        "effect_type": "RECEIPT_ONLY",
        "evidence_authority": "WORK_ITEM_AUTHORITY_V1",
        "identity_and_scope_binding": ["tenant_id", "ticket_id", "subject_set_digest", "assigned_owner"],
        "freshness_condition": {"max_age_sec": 100, "allowed_statuses": ["OPEN", "ACCEPTED"]},
        "temporal_closure_capability": "NONE",
        "supported_verifiers": ["VERIFIER_WORK_ITEM_HANDOFF"],
        "supported_operations": ["create_ticket"],
        "registered_keys": ["key_work_item_v1"],
        "capabilities": {
            "supports_ticket_creation": True,
            "supports_assignment_verification": True,
            "supports_authoritative_query": True,
            "supports_conditional_write": False,
            "enforces_acceptance_deadline": False,
            "supports_temporal_closure": False,
            "validity_mode": "SNAPSHOT_ONLY",
            "supported_validity_modes": ["SNAPSHOT_ONLY", "DISPATCH_GUARDED"]
        },
        "limitations": [
            "Ticket creation verifies assignment only, not substantive completion",
            "Receipt-only guarantee: does not resolve underlying financial or reassignment obligation"
        ]
    },
    "notification_gateway": {
        "participant_id": "service_notification_v1",
        "api_version": "2026-07-01",
        "operation_version": "2026-07-01.v1",
        "effect_type": "NON_IDEMPOTENT_COMMUNICATION",
        "evidence_authority": "NOTIFICATION_DELIVERY_GATEWAY_V1",
        "identity_and_scope_binding": ["tenant_id", "occurrence_id", "template_id"],
        "freshness_condition": {"max_age_sec": 60, "requires_gate2_recheck": True},
        "temporal_closure_capability": "NONE",
        "supported_verifiers": ["VERIFIER_NOTIFICATION_RECEIPT"],
        "supported_operations": ["notify", "send_notification", "send_completion_notification", "completion_notice"],
        "registered_keys": ["key_notification_v1"],
        "capabilities": {
            "supports_conditional_write": False,
            "supports_authoritative_query": False,
            "enforces_acceptance_deadline": False,
            "supports_temporal_closure": False,
            "validity_mode": "DISPATCH_GUARDED",
            "supported_validity_modes": ["DISPATCH_GUARDED", "SNAPSHOT_ONLY"]
        },
        "limitations": [
            "Non-idempotent external dispatch without authoritative lookup",
            "Does not support PARTICIPANT_GUARDED mode",
            "Strictly requires Gate 2 pre-dispatch claim check and receives at most one automatic dispatch"
        ]
    }
}

PARTICIPANT_MANIFEST_INDEX: Dict[str, Dict[str, Any]] = {
    m["participant_id"]: m for m in API_MANIFESTS.values()
}
