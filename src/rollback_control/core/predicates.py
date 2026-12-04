"""
Verifier predicates, finite expression-tree evaluator, approved message template schemas,
deterministic rendering, and anti-smuggling rules.
Satisfies Patent R7 [0034]–[0036], [0044], Claims 1(b), 1(d), 2, 3, 4.
"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Dict, Any, List, Tuple, Optional

# Forbidden completion-assertion tokens in pending-template substitution slots (Claim 2, [0044], Probe P06 & I-04)
# Uses non-alphanumeric boundaries so underscore-joined smuggling (e.g., "reassignment_completed") is also caught.
FORBIDDEN_COMPLETION_PATTERNS = re.compile(
    r"(?:^|[^a-z0-9])("
    r"completed?|resolved|restored|finished|settled|done|"
    r"funds[\s_]+returned|"
    r"reassignment[\s_]+is[\s_]+complete|"
    r"full[\s_]+refund[\s_]+has[\s_]+already[\s_]+been[\s_]+granted"
    r")(?:$|[^a-z0-9])",
    re.IGNORECASE
)

SAFE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.:@-]{1,64}$")

APPROVED_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "TPL_REFUND_INVESTIGATION_PENDING_V1": {
        "version": "1.0",
        "is_completion_template": False,
        "required_fields": ["payment_id", "status", "dispute_id"],
        "optional_fields": ["template_id", "trace_reference"],
        "allowed_status": ["INVESTIGATION_PENDING"],
        "render_format": (
            "REFUND_STATUS_NOTICE[v1.0]: payment={payment_id} dispute={dispute_id} "
            "status={status} (Customer credit receipt remains unconfirmed pending investigation)"
        ),
        "description": "Customer notice that platform refund vs bank dispute is actively under investigation."
    },
    "TPL_HOST_ADJUSTMENT_PENDING_V1": {
        "version": "1.0",
        "is_completion_template": False,
        "required_fields": ["template_id", "status_code", "ticket_id", "assigned_owner"],
        "optional_fields": ["host_id"],
        "allowed_status": ["RECOVERY_INVESTIGATION_PENDING", "REASSIGNMENT_PENDING"],
        "render_format": (
            "PENDING_HANDOFF_NOTICE[v1.0]: status_code={status_code} ticket={ticket_id} "
            "assigned_owner={assigned_owner} (Substantive recovery/reassignment remains pending)"
        ),
        "description": "Notice that adjustment rollback or resource reassignment is queued under an accountable work item."
    },
    "TPL_REASSIGNMENT_PENDING_V1": {
        "version": "1.0",
        "is_completion_template": False,
        "required_fields": ["template_id", "status_code", "ticket_id", "assigned_owner"],
        "optional_fields": ["subject_set_digest", "observation_time"],
        "allowed_status": ["REASSIGNMENT_PENDING"],
        "render_format": (
            "REASSIGNMENT_HANDOFF_NOTICE[v1.0]: status_code={status_code} work_item={ticket_id} "
            "assigned_owner={assigned_owner} (Access revoked; resource reassignment pending)"
        ),
        "description": "Claim 2 pending-reassignment status notification template."
    },
    "TPL_COMPLETION_NOTICE_V1": {
        "version": "1.0",
        "is_completion_template": True,
        "required_fields": ["case_id", "status"],
        "optional_fields": ["template_id", "resolution_code", "settled_amount", "host_id", "payment_id"],
        "allowed_status": ["COMPLETED", "RESOLVED"],
        "render_format": (
            "COMPLETION_CONFIRMED_NOTICE[v1.0]: case={case_id} status={status}"
        ),
        "description": "Final completion notification issued only when original-effect obligation is verified RESOLVED."
    }
}


def is_completion_intent(op_name: str, params: Dict[str, Any]) -> bool:
    """
    Detects whether an operation or payload attempts to issue a completion assertion,
    regardless of the operation name chosen by the caller (Claim 1(d), 1(g), 2; Probes P01, P02).
    """
    if op_name in ("send_completion_notification", "completion_notice", "complete", "notify_completion"):
        return True
    tpl_id = params.get("template_id")
    if tpl_id and tpl_id in APPROVED_TEMPLATES and APPROVED_TEMPLATES[tpl_id].get("is_completion_template"):
        return True
    status_val = str(params.get("status") or params.get("status_code") or "").upper()
    if status_val in ("COMPLETED", "RESOLVED", "REASSIGNMENT_COMPLETE", "COMPLETED_REASSIGNMENT"):
        return True
    for k, v in params.items():
        if isinstance(v, str) and FORBIDDEN_COMPLETION_PATTERNS.search(v):
            return True
    return False


def validate_template_payload(template_id: str, params: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """
    Strict anti-smuggling template validation (Claim 1(d), 2, 3, [0044]).
    Rejects unrecognized fields, missing required fields, empty/illegal status codes,
    or free-text completion assertions smuggled inside permitted field slots (Probes P06, P07).
    """
    if not template_id or template_id not in APPROVED_TEMPLATES:
        return False, f"UNKNOWN_TEMPLATE: '{template_id}' is not in approved registry"

    spec = APPROVED_TEMPLATES[template_id]
    required = set(spec["required_fields"])
    allowed = required.union(set(spec.get("optional_fields", [])))
    actual = set(params.keys())

    # 1. Check for missing required fields
    missing = required - actual
    if missing:
        return False, f"TEMPLATE_SCHEMA_VIOLATION_MISSING_FIELDS: {sorted(list(missing))}"

    # 2. Check for smuggled/unapproved fields
    illegal = actual - allowed
    if illegal:
        return False, f"TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD: {sorted(list(illegal))}"

    # 3. Check allowed status codes (strict: must be non-empty and in allowed_status! Fixes Probe P07)
    status_key = "status_code" if "status_code" in required or "status_code" in params else "status"
    status_val = params.get(status_key)
    if not isinstance(status_val, str) or not status_val.strip() or status_val not in spec["allowed_status"]:
        return False, f"UNAUTHORIZED_STATUS_CODE: '{status_val}' not allowed for {template_id}"

    # 4. For pending templates, verify that permitted field substitutions cannot assert completion (Claim 2, Probe P06)
    if not spec.get("is_completion_template", False):
        for field_name, field_val in params.items():
            if field_name in ("template_id", "status", "status_code"):
                continue
            if isinstance(field_val, str):
                if FORBIDDEN_COMPLETION_PATTERNS.search(field_val):
                    return (
                        False,
                        f"TEMPLATE_SLOT_COMPLETION_ASSERTION_FORBIDDEN: field '{field_name}' cannot assert completion"
                    )
                if not SAFE_IDENTIFIER_PATTERN.match(field_val):
                    return (
                        False,
                        f"TEMPLATE_SLOT_INVALID_IDENTIFIER: field '{field_name}' must be a validated identifier"
                    )

    return True, None


def render_template_deterministic(
    tenant_id: str,
    execution_id: str,
    occurrence_id: str,
    participant_id: str,
    operation: str,
    template_id: Optional[str],
    params: Dict[str, Any],
    required_edge_id: Optional[str] = None,
    blocking_obligation_id: Optional[str] = None,
    participant_condition: Optional[Dict[str, Any]] = None,
    recipient: Optional[str] = None
) -> Tuple[str, str]:
    """
    Deterministically renders request bytes from the fixed template version and verified field values,
    binding satisfaction link, blocking obligation, and any participant-enforced condition into the
    canonical request digest (Claim 1(f), 3, 9, [0044]).
    """
    normalized_params = dict(params)
    rendered_message = None
    template_version = None
    if template_id and template_id in APPROVED_TEMPLATES:
        normalized_params["template_id"] = template_id
        spec = APPROVED_TEMPLATES[template_id]
        template_version = spec["version"]
        try:
            rendered_message = spec["render_format"].format(**normalized_params)
        except KeyError:
            rendered_message = None

    envelope: Dict[str, Any] = {
        "tenant_id": tenant_id,
        "execution_id": execution_id,
        "occurrence_id": occurrence_id,
        "participant_id": participant_id,
        "operation": operation,
        "parameters": normalized_params,
    }
    if required_edge_id is not None:
        envelope["required_edge_id"] = required_edge_id
    if blocking_obligation_id is not None:
        envelope["blocking_obligation_id"] = blocking_obligation_id
    if participant_condition is not None:
        envelope["participant_condition"] = dict(participant_condition)
    if recipient is not None:
        envelope["recipient"] = recipient
    if template_version is not None:
        envelope["template_version"] = template_version
    if rendered_message is not None:
        envelope["rendered_message"] = rendered_message

    canonical_bytes = json.dumps(envelope, sort_keys=True)
    digest = hashlib.sha256(canonical_bytes.encode("utf-8")).hexdigest()
    return canonical_bytes, digest


# =============================================================================
# FINITE EXPRESSION TREE PREDICATE EVALUATOR (Claim 4, [0034]–[0036])
# =============================================================================
SUPPORTED_COMPARATORS = {"TYPED_EQUALITY", "ENUMERATED_MEMBERSHIP", "ALL_SUBJECTS_MATCH"}
SUPPORTED_BOOLEAN_OPS = {"AND", "OR"}


def compute_subject_set_digest(subjects: List[str]) -> Tuple[List[str], int, str]:
    """
    Canonical subject-set snapshot: sorted unique subject IDs, cardinality, and SHA-256 digest ([0035]).
    """
    if not subjects:
        return [], 0, ""
    sorted_subjects = sorted(list(dict.fromkeys(str(s) for s in subjects)))
    canonical = json.dumps(sorted_subjects)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return sorted_subjects, len(sorted_subjects), digest


@dataclass
class PredicateLeaf:
    """Leaf node of a compiled finite predicate expression tree ([0034], Claim 4)."""
    verifier_id: str
    expected_authority: str
    tenant_id: str
    subject_set_digest: str
    field_path: str
    comparator: str  # TYPED_EQUALITY, ENUMERATED_MEMBERSHIP, ALL_SUBJECTS_MATCH
    typed_expected_value: Any
    validity_mode: str = "DISPATCH_GUARDED"
    required_subjects: List[str] = field(default_factory=list)


@dataclass
class PredicateNode:
    """Boolean AND / OR node or leaf wrapper in a finite expression tree ([0034], Claim 4)."""
    operator: str  # 'LEAF', 'AND', 'OR'
    leaf: Optional[PredicateLeaf] = None
    children: List["PredicateNode"] = field(default_factory=list)


def predicate_node_to_dict(node: PredicateNode) -> Dict[str, Any]:
    """Canonical JSON-serializable dict representation of a PredicateNode tree (for durable plan persistence)."""
    if node.operator == "LEAF" and node.leaf is not None:
        leaf = node.leaf
        expected = leaf.typed_expected_value
        if isinstance(expected, (set, tuple)):
            expected = sorted(list(expected))
        return {
            "operator": "LEAF",
            "leaf": {
                "verifier_id": leaf.verifier_id,
                "expected_authority": leaf.expected_authority,
                "tenant_id": leaf.tenant_id,
                "subject_set_digest": leaf.subject_set_digest,
                "field_path": leaf.field_path,
                "comparator": leaf.comparator,
                "typed_expected_value": expected,
                "validity_mode": leaf.validity_mode,
                "required_subjects": list(leaf.required_subjects),
            },
            "children": [],
        }
    return {
        "operator": node.operator,
        "leaf": None,
        "children": [predicate_node_to_dict(ch) for ch in node.children],
    }


def predicate_node_from_dict(data: Dict[str, Any]) -> PredicateNode:
    """Reconstructs a PredicateNode tree from its canonical serialized dict."""
    op = data["operator"]
    if op == "LEAF" and data.get("leaf"):
        ld = data["leaf"]
        return PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id=ld["verifier_id"],
                expected_authority=ld["expected_authority"],
                tenant_id=ld["tenant_id"],
                subject_set_digest=ld["subject_set_digest"],
                field_path=ld["field_path"],
                comparator=ld["comparator"],
                typed_expected_value=ld["typed_expected_value"],
                validity_mode=ld.get("validity_mode", "DISPATCH_GUARDED"),
                required_subjects=list(ld.get("required_subjects", [])),
            ),
        )
    return PredicateNode(
        operator=op,
        children=[predicate_node_from_dict(ch) for ch in data.get("children", [])],
    )


def _extract_field(data: Dict[str, Any], field_path: str) -> Tuple[bool, Any]:
    cur: Any = data
    for part in field_path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def evaluate_predicate_tree(node: PredicateNode, evidence: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Deterministic finite expression evaluator (Claim 4, [0034]–[0036]).
    Supports TYPED_EQUALITY, ENUMERATED_MEMBERSHIP, and ALL_SUBJECTS_MATCH over a nonempty bounded subject set.
    Strictly rejects partial witnesses, empty subject sets, or unsupported predicate operators.
    """
    if not isinstance(node, PredicateNode):
        return False, "INVALID_PREDICATE_NODE_TYPE"

    if node.operator == "LEAF":
        leaf = node.leaf
        if leaf is None:
            return False, "MISSING_PREDICATE_LEAF"
        if leaf.comparator not in SUPPORTED_COMPARATORS:
            return False, f"UNSUPPORTED_PREDICATE_OPERATOR: {leaf.comparator}"

        # Verify authority and tenant binding
        ev_authority = evidence.get("evidence_authority") or evidence.get("source_authority")
        if leaf.expected_authority and ev_authority != leaf.expected_authority:
            return False, f"AUTHORITY_MISMATCH: expected {leaf.expected_authority}, got {ev_authority}"

        ev_tenant = evidence.get("tenant_id")
        if leaf.tenant_id and ev_tenant != leaf.tenant_id:
            return False, f"TENANT_MISMATCH: expected {leaf.tenant_id}, got {ev_tenant}"

        if leaf.subject_set_digest:
            ev_digest = evidence.get("subject_set_digest") or evidence.get("subject_digest")
            if ev_digest != leaf.subject_set_digest:
                return False, f"SUBJECT_SET_DIGEST_MISMATCH: expected {leaf.subject_set_digest}, got {ev_digest}"

        if leaf.comparator == "TYPED_EQUALITY":
            found, actual_val = _extract_field(evidence, leaf.field_path)
            if not found:
                return False, f"FIELD_NOT_FOUND: {leaf.field_path}"
            if type(actual_val) is not type(leaf.typed_expected_value) or actual_val != leaf.typed_expected_value:
                return False, f"TYPED_EQUALITY_FAILED: {leaf.field_path}={actual_val!r} != {leaf.typed_expected_value!r}"
            return True, "MATCH"

        elif leaf.comparator == "ENUMERATED_MEMBERSHIP":
            if not isinstance(leaf.typed_expected_value, (list, set, tuple)) or len(leaf.typed_expected_value) == 0:
                return False, "INVALID_ENUMERATED_SET"
            found, actual_val = _extract_field(evidence, leaf.field_path)
            if not found:
                return False, f"FIELD_NOT_FOUND: {leaf.field_path}"
            if not any(type(actual_val) is type(v) and actual_val == v for v in leaf.typed_expected_value):
                return False, f"ENUMERATED_MEMBERSHIP_FAILED: {actual_val!r} not in {leaf.typed_expected_value!r}"
            return True, "MATCH"

        elif leaf.comparator == "ALL_SUBJECTS_MATCH":
            # Must have a nonempty bounded target subject set ([0035], Claim 4)
            target_subjects = leaf.required_subjects
            if not target_subjects or len(target_subjects) == 0:
                return False, "EMPTY_TARGET_SUBJECT_SET_REJECTED"

            # Check pagination / snapshot completeness ([0035])
            if evidence.get("has_more", False) or evidence.get("incomplete_snapshot", False):
                return False, "PARTIAL_WITNESS_PAGINATION_INCOMPLETE"

            subject_observations = evidence.get("subjects")
            if not isinstance(subject_observations, dict) or len(subject_observations) == 0:
                return False, "EMPTY_WITNESS_SUBJECT_OBSERVATIONS"

            # Every required subject must be present and match typed_expected_value on field_path
            for subj_id in target_subjects:
                if subj_id not in subject_observations:
                    return False, f"PARTIAL_WITNESS_MISSING_SUBJECT: {subj_id}"
                subj_data = subject_observations[subj_id]
                found, actual_val = _extract_field(subj_data, leaf.field_path) if isinstance(subj_data, dict) else (True, subj_data)
                if not found or type(actual_val) is not type(leaf.typed_expected_value) or actual_val != leaf.typed_expected_value:
                    return False, f"SUBJECT_PREDICATE_MISMATCH: subject {subj_id} field {leaf.field_path}={actual_val!r}"
            return True, "MATCH"

    elif node.operator in SUPPORTED_BOOLEAN_OPS:
        if not node.children:
            return False, f"EMPTY_BOOLEAN_CHILDREN: {node.operator}"
        if node.operator == "AND":
            for child in node.children:
                ok, reason = evaluate_predicate_tree(child, evidence)
                if not ok:
                    return False, reason
            return True, "MATCH"
        elif node.operator == "OR":
            reasons = []
            for child in node.children:
                ok, reason = evaluate_predicate_tree(child, evidence)
                if ok:
                    return True, "MATCH"
                reasons.append(reason)
            return False, f"OR_FAILED({'; '.join(reasons)})"

    return False, f"UNSUPPORTED_PREDICATE_OPERATOR: {node.operator}"
