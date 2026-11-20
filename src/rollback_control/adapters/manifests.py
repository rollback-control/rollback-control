"""
Declared Provider Capability Manifests.
Every adapter explicitly specifies its capabilities, retention horizons,
and supported verifications (Section 3 of Dr. Pal memo).
"""

API_MANIFESTS = {
    "stripe_like_payment_processor": {
        "participant_id": "processor_pay_v1",
        "api_version": "2026-10-15",
        "effect_type": "FINANCIAL_SETTLEMENT",
        "capabilities": {
            "supports_idempotency_keys": True,
            "idempotency_retention_sec": 60,
            "supports_authoritative_status_query": True,
            "query_endpoint": "/v1/refunds/{idempotency_key}",
            "dispute_webhook_topic": "charge.dispute.created",
            "validity_mode": "PARTICIPANT_GUARDED",
            "enforces_acceptance_deadline": True
        },
        "limitations": [
            "Idempotency cache expires strictly after 60 seconds",
            "Queries past 60s without cached status return 404 NOT_FOUND",
            "Does not coordinate with cardholder issuing banks"
        ]
    },
    "host_ledger_service": {
        "participant_id": "service_host_ledger_v2",
        "api_version": "2026-09-01",
        "effect_type": "VERSIONED_RESOURCE",
        "capabilities": {
            "supports_conditional_write": True,
            "conditional_header": "If-Match",
            "version_field": "resource_version",
            "supports_authoritative_query": True,
            "validity_mode": "PARTICIPANT_GUARDED"
        },
        "limitations": [
            "Conditional updates fail with 412 if intervening modifications occurred",
            "Does not support automatic 3-way merge"
        ]
    },
    "jira_like_work_item_service": {
        "participant_id": "service_work_item_v1",
        "api_version": "2026-08-01",
        "effect_type": "RECEIPT_ONLY",
        "capabilities": {
            "supports_ticket_creation": True,
            "supports_assignment_verification": True,
            "validity_mode": "SNAPSHOT_ONLY"
        },
        "limitations": [
            "Ticket creation verifies assignment only, not substantive completion",
            "Receipt-only guarantee: does not resolve underlying financial obligation"
        ]
    },
    "notification_gateway": {
        "participant_id": "service_notification_v1",
        "api_version": "2026-07-01",
        "effect_type": "NON_IDEMPOTENT_COMMUNICATION",
        "capabilities": {
            "supports_conditional_write": False,
            "supports_authoritative_query": False,
            "validity_mode": "DISPATCH_GUARDED"
        },
        "limitations": [
            "Non-idempotent external dispatch",
            "Message revocation after wire transmission is impossible",
            "Strictly requires Gate 2 pre-dispatch claim check"
        ]
    }
}
