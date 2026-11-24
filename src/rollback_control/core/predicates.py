"""
Verifier predicates, approved message template schemas, and anti-smuggling rules.
"""

from typing import Dict, Any, List, Set, Tuple, Optional

APPROVED_TEMPLATES = {
    "TPL_REFUND_INVESTIGATION_PENDING_V1": {
        "required_fields": ["payment_id", "status", "dispute_id"],
        "optional_fields": ["template_id"],
        "allowed_status": ["INVESTIGATION_PENDING"],
        "description": "Customer notice that platform refund vs bank dispute is actively under investigation."
    },
    "TPL_HOST_ADJUSTMENT_PENDING_V1": {
        "required_fields": ["template_id", "status_code", "ticket_id", "assigned_owner"],
        "optional_fields": ["host_id"],
        "allowed_status": ["RECOVERY_INVESTIGATION_PENDING"],
        "description": "Host notice that account adjustment rollback encountered intervening updates and is queued for manual ops repair."
    },
    "TPL_COMPLETION_NOTICE_V1": {
        "required_fields": ["case_id", "status"],
        "optional_fields": ["template_id", "resolution_code", "settled_amount"],
        "allowed_status": ["COMPLETED", "RESOLVED"],
        "description": "Final completion notification issued only when all obligations are resolved."
    }
}

def validate_template_payload(template_id: str, params: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """
    Strict anti-smuggling template validation (R3 [0107], Claim 1(d)).
    Rejects unrecognized fields, missing required fields, or illegal status codes.
    """
    if template_id not in APPROVED_TEMPLATES:
        return False, f"UNKNOWN_TEMPLATE: '{template_id}' is not in approved registry"

    spec = APPROVED_TEMPLATES[template_id]
    required = set(spec["required_fields"])
    allowed = required.union(set(spec.get("optional_fields", [])))
    actual = set(params.keys())

    # Check for missing required fields
    missing = required - actual
    if missing:
        return False, f"TEMPLATE_SCHEMA_VIOLATION_MISSING_FIELDS: {sorted(list(missing))}"

    # Check for smuggled/unapproved fields
    illegal = actual - allowed
    if illegal:
        return False, f"TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD: {sorted(list(illegal))}"

    # Check allowed status codes
    status_val = params.get("status") or params.get("status_code")
    if status_val and status_val not in spec["allowed_status"]:
        return False, f"UNAUTHORIZED_STATUS_CODE: '{status_val}' not allowed for {template_id}"

    return True, None
