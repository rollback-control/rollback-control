"""
Dynamic Workflow Binding & Declarative Playbook Runner for rollback_control.

Eliminates hardcoded workflow/policy/template drift across scenarios and enables
external organizations to:
1. Customize `policies/`, `templates/`, `manifests/`, and `workflows/` for S01, S02, S14, S24
   (including adding extra successor steps to existing workflows that execute through Gate 1 & Gate 2).
2. Author brand-new declarative workflow playbooks (`input/workflows/*.json`) executed
   end-to-end through `CoordinatorLedger` and `CredentialHoldingGateway` without writing Python code.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import (
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
)
from rollback_control.defaults import load_bundled_json
from rollback_control.reconciliation.exposure_ledger import REFUND_CREDIT_ROUTE
from rollback_control.runtime_config import (
    RuntimeBundle,
    load_bundled_default_bundle,
)
from rollback_control.scenarios.config import (
    resolve_unique_execution_id,
    resolve_unique_payment_id,
    write_scenario_run_artifacts,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.protocol import StorageConfig, create_storage_engine


class ScenarioExecutionError(RuntimeError):
    """Raised when a configured workflow or policy fails a runtime controller contract."""


def _minor_units(step: dict[str, Any], key: str = "amount", default: int | None = None) -> int:
    """
    A money amount of a playbook step: a whole, positive number of minor units. int() would turn 400.9 into 400 and
    "400" into 400, so a refund, dispute or posting could silently use an amount nobody wrote; such values stop the run.
    """
    value = step.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ScenarioExecutionError(
            f"Step '{step.get('action')}' needs '{key}' as a whole positive number of minor units, got {value!r}."
        )
    return value


@dataclass(frozen=True)
class ResolvedScenarioSpecs:
    bundle: RuntimeBundle
    workflow: dict[str, Any]
    policy_revision: int
    scenario_policy: dict[str, Any]
    predecessor_spec: dict[str, Any]
    pending_successor: dict[str, Any]
    completion_successor: dict[str, Any]
    extra_successors: list[dict[str, Any]]


def resolve_scenario_specs(
    scenario_id: str,
    runtime_bundle: RuntimeBundle | None = None,
) -> ResolvedScenarioSpecs:
    """
    Resolves synchronized workflow, policy, manifest, and template definitions for
    a built-in scenario (`S01`, `S02`, `S14`, `S24`) from the active `RuntimeBundle`.
    """
    bundle = runtime_bundle if runtime_bundle is not None else load_bundled_default_bundle()
    key = scenario_id.upper()
    default_wf = load_bundled_json("workflows", f"{key.lower()}_workflow.json")
    wf = copy.deepcopy(bundle.workflows.get(key, default_wf))

    pol_root = bundle.policies
    policy_revision = int(pol_root.get("policy_revision", 1))
    default_pol_root = load_bundled_json("policies", "default_policy.json")
    scen_pol = copy.deepcopy(
        pol_root.get("scenarios", {}).get(key)
        or default_pol_root["scenarios"][key]
    )

    succs = [copy.deepcopy(s) for s in wf.get("successors", []) if isinstance(s, dict)]
    if len(succs) < 2:
        raise ScenarioExecutionError(
            f"Workflow '{key}' must define at least 2 successors (pending status and completion notice)."
        )

    pending_succ = next((s for s in succs if s.get("role") == "pending_status"), succs[0])
    comp_succ = next(
        (s for s in succs if s is not pending_succ and s.get("role") == "completion_notice"),
        next((s for s in succs if s is not pending_succ), succs[-1]),
    )
    extra_succs = [s for s in succs if s is not pending_succ and s is not comp_succ]

    # Synchronize template & status bindings: if workflow kept factory default, apply policy override;
    # if workflow itself was customized by the user, honor the workflow's explicit template/status!
    def_succs = default_wf.get("successors", [])
    def_pend_tpl = def_succs[0].get("required_template_id") if len(def_succs) > 0 else None
    def_pend_st = def_succs[0].get("required_status_code") if len(def_succs) > 0 else None
    if pending_succ.get("required_template_id") == def_pend_tpl:
        pending_succ["required_template_id"] = scen_pol["pending_template_id"]
    if pending_succ.get("required_status_code") == def_pend_st:
        pending_succ["required_status_code"] = scen_pol["pending_status_code"]
    pending_succ["accepted_alternatives"] = [scen_pol["alternative_id"]]

    def_comp_tpl = def_succs[1].get("required_template_id") if len(def_succs) > 1 else None
    def_comp_st = def_succs[1].get("required_status_code") if len(def_succs) > 1 else None
    if comp_succ.get("required_template_id") == def_comp_tpl:
        comp_succ["required_template_id"] = scen_pol["completion_template_id"]
    if comp_succ.get("required_status_code") == def_comp_st:
        comp_succ["required_status_code"] = scen_pol["completion_status_code"]

    return ResolvedScenarioSpecs(
        bundle=bundle,
        workflow=wf,
        policy_revision=policy_revision,
        scenario_policy=scen_pol,
        predecessor_spec=copy.deepcopy(wf["predecessor"]),
        pending_successor=pending_succ,
        completion_successor=comp_succ,
        extra_successors=extra_succs,
    )


def build_template_compliant_params(
    template_id: str,
    status_value: str,
    templates: dict[str, dict[str, Any]],
    context_values: dict[str, Any],
    explicit_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Constructs a payload matching the exact `required_fields` and available `optional_fields`
    of `template_id`, enabling custom user-defined templates to work seamlessly in scenarios.
    """
    spec = templates.get(template_id, {})
    req_fields = list(spec.get("required_fields", []))
    opt_fields = list(spec.get("optional_fields", []))
    allowed = set(req_fields) | set(opt_fields)

    merged_ctx = dict(context_values)
    merged_ctx["template_id"] = template_id
    if "status_code" in allowed and "status_code" not in merged_ctx:
        merged_ctx["status_code"] = status_value
    if "status" in allowed and "status" not in merged_ctx:
        merged_ctx["status"] = status_value

    if explicit_params:
        merged_ctx.update(explicit_params)

    payload: dict[str, Any] = {}
    for k in req_fields:
        if k in merged_ctx and merged_ctx[k] is not None:
            payload[k] = merged_ctx[k]
        elif k in ("status", "status_code"):
            payload[k] = status_value
        elif k == "template_id":
            payload[k] = template_id
        else:
            payload[k] = f"val_{k}"

    for k in opt_fields:
        if k in merged_ctx and merged_ctx[k] is not None:
            payload[k] = merged_ctx[k]

    return payload


def build_extra_successor_alternatives(
    *,
    extra_successors: list[dict[str, Any]],
    base_alt_id: str,
    pol: dict[str, Any],
    sorted_subjects: list[str],
    subj_digest: str,
    alt_pred_tree: PredicateNode,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Normalizes extra user-configured successors and generates scoped `AlternativeRecord`
    entries in `policy_spec['alternatives']` for any extra successor accepting repair handoffs.
    """
    normalized_extras: list[dict[str, Any]] = []
    extra_alt_specs: list[dict[str, Any]] = []
    for succ in extra_successors:
        s_copy = copy.deepcopy(succ)
        raw_alts = list(s_copy.get("accepted_alternatives") or [])
        if raw_alts:
            scoped_alt_id = (
                f"{base_alt_id}__{s_copy['successor_id']}"
                if raw_alts[0] == base_alt_id
                else str(raw_alts[0])
            )
            s_copy["accepted_alternatives"] = [scoped_alt_id]
            tpl_id = str(s_copy.get("required_template_id") or pol["pending_template_id"])
            extra_alt_specs.append(
                {
                    "alternative_id": scoped_alt_id,
                    "obligation_id": str(s_copy["obligation_id"]),
                    "repair_route": str(pol["repair_route"]),
                    "repair_participant_id": str(pol["repair_participant_id"]),
                    "alternative_predicate_id": f"PRED_{scoped_alt_id}",
                    "subject_scope": {"subjects": sorted_subjects, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": str(s_copy["successor_id"]), "template_id": tpl_id},
                    "verifier_id": str(pol["verifier_id"]),
                    "residual_obligation_rule": str(pol["residual_obligation_rule"]),
                    "predicate_tree": alt_pred_tree,
                }
            )
        normalized_extras.append(s_copy)
    return normalized_extras, extra_alt_specs


def execute_extra_workflow_successors(
    *,
    coord: CoordinatorLedger,
    sim: SimulatorGroundTruth,
    specs: ResolvedScenarioSpecs,
    tenant_id: str,
    exec_id: str,
    original_obligation_id: str,
    sorted_subjects: list[str],
    subj_digest: str,
    alt_pred_tree: PredicateNode,
    signed_repair_evidence: dict[str, Any] | None,
    context_values: dict[str, Any],
    recipient: str,
    deadline: int,
    valid_until: int,
    phase: str,  # "pending" or "post_resolution"
) -> list[dict[str, Any]]:
    """
    Executes any additional user-configured successor steps in `workflow["successors"]`
    through Gate 1, Outbox, Gate 2, and `CredentialHoldingGateway` so user edits to
    `input/workflows/*.json` have real, observable runtime execution.
    """
    outcomes: list[dict[str, Any]] = []

    for idx, succ in enumerate(specs.extra_successors, start=1):
        sid = str(succ["successor_id"])
        acc_alts = list(succ.get("accepted_alternatives") or [])
        tpl_id = str(succ.get("required_template_id") or specs.pending_successor["required_template_id"])
        tpl_spec = coord.templates.get(tpl_id, {})
        is_comp = bool(tpl_spec.get("is_completion_template", False)) or (not acc_alts)

        if phase == "pending" and is_comp:
            # Verify and record that Gate 1 blocks premature completion on extra completion successors too
            st_code = str(
                succ.get("required_status_code")
                or (tpl_spec.get("allowed_status") or ["COMPLETED"])[0]
            )
            op_name = str(succ.get("required_operation") or "send_completion_notification")
            occ_id = f"occ_extra_blocked_{sid}_{exec_id}"
            c_params = build_template_compliant_params(
                tpl_id, st_code, coord.templates, context_values, succ.get("dispatch_params")
            )
            tok = coord.issue_authorization_token(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occ_id,
                participant_id=str(succ["participant_id"]),
                op_name=op_name,
                params=c_params,
                blocking_obligation_id=original_obligation_id,
                expiry=deadline,
                recipient=recipient,
            )
            g1 = coord.gateway.authorize(
                tenant_id,
                exec_id,
                tok,
                occ_id,
                str(succ["participant_id"]),
                op_name,
                c_params,
                str(succ.get("validity_mode", "DISPATCH_GUARDED")),
                deadline=deadline,
                blocking_obligation_id=original_obligation_id,
                recipient=recipient,
            )
            outcomes.append(
                {
                    "successor_id": sid,
                    "phase": phase,
                    "authorized": bool(g1["success"]),
                    "dispatched": False,
                    "error": g1.get("error"),
                }
            )
            continue

        if phase == "pending" and acc_alts and signed_repair_evidence is not None:
            scoped_alt_id = str(acc_alts[0])
            edge_id = f"edge_extra_{sid}_{idx}"
            occ_id = f"occ_extra_{sid}_{exec_id}"
            qual = coord.verify_and_qualify_repair(
                tenant_id=tenant_id,
                exec_id=exec_id,
                edge_id=edge_id,
                first_dependency_obligation_id=str(succ["obligation_id"]),
                original_obligation_id=original_obligation_id,
                alternative_id=scoped_alt_id,
                repair_participant_id=str(specs.scenario_policy["repair_participant_id"]),
                verifier_id=str(specs.scenario_policy["verifier_id"]),
                predicate_tree=alt_pred_tree,
                repair_evidence=signed_repair_evidence,
                subject_scope={"subjects": sorted_subjects, "subject_set_digest": subj_digest},
                successor_occurrence_id=occ_id,
                valid_until=valid_until,
            )
            if not qual["success"]:
                outcomes.append(
                    {
                        "successor_id": sid,
                        "phase": phase,
                        "authorized": False,
                        "dispatched": False,
                        "error": qual.get("error", "QUALIFICATION_FAILED"),
                    }
                )
                continue

            st_code = str(
                succ.get("required_status_code")
                or (tpl_spec.get("allowed_status") or ["INVESTIGATION_PENDING"])[0]
            )
            op_name = str(succ.get("required_operation") or "notify")
            p_params = build_template_compliant_params(
                tpl_id, st_code, coord.templates, context_values, succ.get("dispatch_params")
            )
            tok = coord.issue_authorization_token(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occ_id,
                participant_id=str(succ["participant_id"]),
                op_name=op_name,
                params=p_params,
                required_edge_id=edge_id,
                blocking_obligation_id=original_obligation_id,
                expiry=deadline,
                recipient=recipient,
            )
            g1 = coord.gateway.authorize(
                tenant_id,
                exec_id,
                tok,
                occ_id,
                str(succ["participant_id"]),
                op_name,
                p_params,
                str(succ.get("validity_mode", "DISPATCH_GUARDED")),
                deadline=deadline,
                required_edge_id=edge_id,
                blocking_obligation_id=original_obligation_id,
                recipient=recipient,
            )
            dispatched = False
            if g1["success"] and coord.gate2_claim(tenant_id, exec_id, occ_id)["success"]:
                sub = coord.gateway.submit_claimed_outbox_record(
                    tenant_id, exec_id, occ_id, sim, recipient=recipient
                )
                dispatched = bool(sub["success"])
            outcomes.append(
                {
                    "successor_id": sid,
                    "phase": phase,
                    "authorized": bool(g1["success"]),
                    "dispatched": dispatched,
                    "error": g1.get("error"),
                }
            )

        elif phase == "post_resolution" and is_comp:
            st_code = str(
                succ.get("required_status_code")
                or (tpl_spec.get("allowed_status") or ["COMPLETED"])[0]
            )
            op_name = str(succ.get("required_operation") or "send_completion_notification")
            occ_id = f"occ_extra_comp_{sid}_{exec_id}"
            c_params = build_template_compliant_params(
                tpl_id, st_code, coord.templates, context_values, succ.get("dispatch_params")
            )
            tok = coord.issue_authorization_token(
                tenant_id=tenant_id,
                exec_id=exec_id,
                occurrence_id=occ_id,
                participant_id=str(succ["participant_id"]),
                op_name=op_name,
                params=c_params,
                blocking_obligation_id=original_obligation_id,
                expiry=deadline,
                recipient=recipient,
            )
            g1 = coord.gateway.authorize(
                tenant_id,
                exec_id,
                tok,
                occ_id,
                str(succ["participant_id"]),
                op_name,
                c_params,
                str(succ.get("validity_mode", "DISPATCH_GUARDED")),
                deadline=deadline,
                blocking_obligation_id=original_obligation_id,
                recipient=recipient,
            )
            dispatched = False
            if g1["success"] and coord.gate2_claim(tenant_id, exec_id, occ_id)["success"]:
                sub = coord.gateway.submit_claimed_outbox_record(
                    tenant_id, exec_id, occ_id, sim, recipient=recipient
                )
                dispatched = bool(sub["success"])
            outcomes.append(
                {
                    "successor_id": sid,
                    "phase": phase,
                    "authorized": bool(g1["success"]),
                    "dispatched": dispatched,
                    "error": g1.get("error"),
                }
            )

    return outcomes


# =============================================================================
# DECLARATIVE ORGANIZATION PLAYBOOK RUNNER (`mode == "playbook"`)
# =============================================================================
def run_declarative_playbook(
    workflow_key: str,
    *,
    runtime_bundle: RuntimeBundle | None = None,
    verbose: bool = True,
    output_dir: str = "output",
    db_override: str | None = None,
    config_override: dict[str, Any] | None = None,
    config_source: str | Path | None = None,
    storage_config: StorageConfig | None = None,
) -> dict[str, Any]:
    """
    Executes a user-authored declarative workflow playbook from `input/workflows/*.json`
    against `CoordinatorLedger`, `EvidenceVerifierRegistry`, and `CredentialHoldingGateway`.
    """
    bundle = runtime_bundle if runtime_bundle is not None else load_bundled_default_bundle()
    wf_raw = bundle.workflows.get(workflow_key.upper())
    if wf_raw is None:
        raise KeyError(f"Workflow '{workflow_key}' not found in loaded workflows.")

    wf = copy.deepcopy(wf_raw)
    if config_override:
        wf.update({k: v for k, v in config_override.items() if not k.startswith("_")})

    wf_id = str(wf["workflow_id"])
    title = str(wf.get("title", f"Custom Organization Playbook ({wf_id})"))
    tenant_id = str(wf.get("tenant_id", "tenant_org"))
    base_exec_id = str(wf.get("execution_id", f"exec_{wf_id.lower()}"))
    db_path = db_override or str(wf.get("db_path") or bundle.runtime_config.paths.db_path or ":memory:")
    effective_storage: str | StorageConfig = storage_config if storage_config is not None else db_path

    sim = SimulatorGroundTruth()
    eng_cfg = bundle.runtime_config.engine

    with create_storage_engine(effective_storage) as storage:
        coord = CoordinatorLedger(
            storage_engine=storage,
            manifests=bundle.manifests,
            templates=bundle.templates,
            require_initialized_exposure=eng_cfg.require_initialized_exposure,
            # A playbook refund is dispatched only after seed_payment registered its CUSTOMER_CREDIT obligation.
            require_registered_refund_obligation=True,
            strict_manifest_freshness=eng_cfg.strict_manifest_freshness,
            max_cache_entries=eng_cfg.max_cache_entries,
            max_event_log_entries=eng_cfg.max_event_log_entries,
        )
        sim.bind_gateway(coord.gateway)
        exec_id = resolve_unique_execution_id(storage, tenant_id, base_exec_id)
        steps: list[dict[str, Any]] = copy.deepcopy(list(wf.get("execution_steps", [])))
        run_payment_ids = {
            pid: resolve_unique_payment_id(storage, tenant_id, pid)
            for pid in (str(st["payment_id"]) for st in steps if st.get("action") == "seed_payment" and st.get("payment_id"))
        }
        for st in steps:
            if st.get("payment_id"):
                st["payment_id"] = run_payment_ids.get(str(st["payment_id"]), st["payment_id"])

        # Determine primary subject IDs from seed steps
        primary_subjects: list[str] = []
        for st in steps:
            if st.get("action") == "seed_payment" and st.get("payment_id"):
                primary_subjects.append(str(st["payment_id"]))
            elif st.get("action") == "seed_host_account" and st.get("host_id"):
                primary_subjects.append(str(st["host_id"]))
        if not primary_subjects:
            primary_subjects = [f"subj_{wf_id.lower()}"]
        sorted_subjs, _, subj_digest = compute_subject_set_digest(primary_subjects)

        pred_cfg = copy.deepcopy(wf["predecessor"])
        orig_ob_id = str(pred_cfg["obligation_id"])
        pred_cfg["operation_id"] = str(
            pred_cfg.get("operation_id") or f"{pred_cfg.get('operation_id_prefix', 'op_pred')}_{exec_id}"
        )
        pred_cfg["subjects"] = sorted_subjs
        pred_cfg.pop("operation_id_prefix", None)

        succ_list = []
        pending_succ = None
        for s in wf["successors"]:
            s_clean = {k: v for k, v in s.items() if k not in ("role", "dispatch_params") and not k.startswith("_")}
            succ_list.append(s_clean)
            if pending_succ is None and (s.get("role") == "pending_status" or s.get("accepted_alternatives")):
                pending_succ = s

        pol_block = copy.deepcopy(wf.get("policy") or {})
        alt_id = str(pol_block.get("alternative_id", "ALT_ORG_ESCALATION_TICKET"))
        allowed_wi_statuses = list(pol_block.get("allowed_work_item_statuses", ["OPEN", "ACCEPTED"]))
        alt_pred_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id=str(pol_block.get("verifier_id", "VERIFIER_WORK_ITEM_HANDOFF")),
                expected_authority=str(pol_block.get("expected_authority", "WORK_ITEM_AUTHORITY_V1")),
                tenant_id=tenant_id,
                subject_set_digest=subj_digest,
                field_path="status",
                comparator="ENUMERATED_MEMBERSHIP",
                typed_expected_value=allowed_wi_statuses,
            ),
        )
        target_dep_ob = str(
            pol_block.get("obligation_id")
            or (pending_succ["obligation_id"] if pending_succ else succ_list[0]["obligation_id"])
        )
        target_succ_id = str(pending_succ["successor_id"] if pending_succ else succ_list[0]["successor_id"])
        target_tpl_id = str(
            (pending_succ or succ_list[0]).get("required_template_id", "TPL_REFUND_INVESTIGATION_PENDING_V1")
        )

        graph_spec: dict[str, Any] = {
            "graph_revision": int(wf.get("graph_revision", 1)),
            "manifest_revision": int(wf.get("manifest_revision", 1)),
            "predecessor": pred_cfg,
            "successors": succ_list,
            "edges": list(wf.get("edges", [])),
        }
        policy_spec: dict[str, Any] = {
            "policy_revision": int(pol_block.get("policy_revision", bundle.policies.get("policy_revision", 1))),
            "alternatives": [
                {
                    "alternative_id": alt_id,
                    "obligation_id": target_dep_ob,
                    "repair_route": str(pol_block.get("repair_route", "create_ticket")),
                    "repair_participant_id": str(pol_block.get("repair_participant_id", "service_work_item_v1")),
                    "alternative_predicate_id": f"PRED_{alt_id}",
                    "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": target_succ_id, "template_id": target_tpl_id},
                    "verifier_id": str(pol_block.get("verifier_id", "VERIFIER_WORK_ITEM_HANDOFF")),
                    "residual_obligation_rule": str(pol_block.get("residual_obligation_rule", "RETAIN_OPEN")),
                    "predicate_tree": alt_pred_tree,
                }
            ],
        }

        compiled = coord.compile_workflow(tenant_id, exec_id, graph_spec, policy_spec)
        if not compiled.success:
            raise ScenarioExecutionError(
                f"Workflow '{wf_id}' failed compilation: {compiled.rejection_error}"
            )

        records: list[dict[str, Any]] = []
        last_ticket_id: str | None = None
        last_assigned_owner: str | None = None
        # A bank posting is checked against the refund instruction, never against its own amount. The playbook must
        # name exactly one refund, so the runner never guesses which refund a posting belongs to; its terms are read
        # back from the stored outbox row (refund_instruction_terms()), so they also hold after a restart.
        refund_occurrences = [str(st["occurrence_id"]) for st in steps if st.get("action") == "dispatch_refund"]

        def log_step(action_name: str, summary: str, outcome: dict[str, Any]) -> None:
            entry = {
                "step": len(records) + 1,
                "sim_time": coord.sim_time,
                "action": action_name,
                "summary": summary,
                "outcome": outcome,
            }
            records.append(entry)
            if verbose:
                print(f"[{coord.sim_time:02d}s] {action_name.upper()}: {summary}")

        for step in steps:
            act = str(step["action"])
            if "sim_time" in step:
                coord.sim_time = int(step["sim_time"])

            if act == "seed_payment":
                pid = str(step["payment_id"])
                amt = _minor_units(step)
                cur = str(step.get("currency", "USD"))
                cap = _minor_units(step, "max_allowable_credit", amt)
                dst = str(step.get("destination_scope", f"acct_{pid}"))
                sim.seed_payment(pid, amt, cur)
                coord.exposure_manager.initialize_account(
                    payment_id=pid,
                    max_allowable_credit=cap,
                    currency=cur,
                    tenant_id=tenant_id,
                    destination_scope=dst,
                    sim_time=coord.sim_time,
                )
                coord.register_obligation(
                    tenant_id,
                    exec_id,
                    orig_ob_id,
                    {
                        "obligation_id": orig_ob_id,
                        "type": str(pred_cfg.get("obligation_type", "CUSTOMER_CREDIT")),
                        "state": "OPEN",
                        "subject_scope": {"subjects": [pid], "subject_set_digest": subj_digest},
                    },
                )
                log_step(act, f"Seeded payment {pid} ({cur} {amt}, cap={cap}) & opened {orig_ob_id}", {"payment_id": pid})

            elif act == "seed_host_account":
                hid = str(step["host_id"])
                ver = int(step.get("version", 1))
                bal = int(step.get("balance", 1000))
                sim.seed_host_account(hid, ver, bal)
                coord.register_obligation(
                    tenant_id,
                    exec_id,
                    orig_ob_id,
                    {
                        "obligation_id": orig_ob_id,
                        "type": "ORIGINAL_EFFECT",
                        "state": str(step.get("initial_obligation_state", "OPEN")),
                        "subject_scope": {"subjects": [hid], "subject_set_digest": subj_digest},
                        "version": ver,
                    },
                )
                log_step(act, f"Seeded host account {hid} (v{ver}, balance={bal})", {"host_id": hid})

            elif act == "dispatch_refund":
                occ_id = str(step["occurrence_id"])
                pid = str(step["payment_id"])
                amt = _minor_units(step)
                cur = str(step.get("currency", "USD"))
                idem = str(step.get("idempotency_key", f"idemp_{occ_id}"))
                deadline = int(step.get("deadline", coord.sim_time + 100))
                r_params = {"payment_id": pid, "amount": amt, "currency": cur, "idempotency_key": idem}
                tok = coord.issue_authorization_token(
                    tenant_id, exec_id, occ_id, "processor_pay_v1", "refund", r_params, expiry=deadline
                )
                g1 = coord.gateway.authorize(
                    tenant_id, exec_id, tok, occ_id, "processor_pay_v1", "refund",
                    r_params, "PARTICIPANT_GUARDED", deadline=deadline
                )
                dispatched = False
                outcome_label: str | None = None
                if g1["success"] and coord.gate2_claim(tenant_id, exec_id, occ_id)["success"]:
                    sub_res = coord.gateway.submit_claimed_outbox_record(
                        tenant_id, exec_id, occ_id, sim
                    )
                    dispatched = bool(sub_res["success"])
                    outcome_label = str(sub_res.get("outcome_state", "ACCEPTED"))
                    if bool(step.get("simulate_timeout", False)):
                        unk = coord.record_operation_timeout_unknown(
                            tenant_id, exec_id, occ_id, is_compensation=False
                        )
                        outcome_label = str(unk["outcome_state"]) if unk else "UNKNOWN"
                log_step(
                    act,
                    f"Refund {occ_id} ({cur} {amt}) -> authorized={g1['success']}, outcome={outcome_label or g1.get('error')}",
                    {"authorized": g1["success"], "dispatched": dispatched, "outcome": outcome_label},
                )

            elif act == "inject_dispute":
                pid = str(step["payment_id"])
                did = str(step["dispute_id"])
                amt = _minor_units(step)
                cur = str(step.get("currency", "USD"))
                disp_event = sim.external_bank_dispute(pid, did, amt, sim_time=coord.sim_time)
                disp_ev = coord.verifier_registry.sign_evidence(
                    "processor_pay_v1",
                    "key_processor_pay_v1",
                    {
                        **disp_event,
                        "evidence_id": f"ev_disp_{did}_{exec_id}",
                        "tenant_id": tenant_id,
                        "payment_id": pid,
                        "dispute_id": did,
                        "amount": amt,
                        "currency": cur,
                        "subject_set_digest": subj_digest,
                        "observation_sequence": coord.storage_engine.next_observation_sequence(tenant_id, exec_id),
                        "observed_time": coord.sim_time,
                        "valid_until": coord.sim_time + 300,
                    },
                )
                d_res = coord.record_authenticated_dispute_notification(
                    tenant_id=tenant_id,
                    exec_id=exec_id,
                    payment_id=pid,
                    dispute_id=did,
                    dispute_amount=amt,
                    dispute_evidence=disp_ev,
                    obligation_id="DISPUTE_MUTUAL_EXCLUSION",
                )
                log_step(
                    act,
                    f"Recorded authenticated dispute {did} ({cur} {amt}) -> success={d_res['success']}",
                    d_res,
                )

            elif act == "qualify_work_item_repair":
                wi_occ = str(step.get("occurrence_id", f"occ_wi_{len(records)}_{exec_id}"))
                edge_id = str(step["edge_id"])
                succ_occ = str(step["successor_occurrence_id"])
                owner = str(step["assigned_owner"])
                issue_ref = str(step.get("issue_ref", f"issue_{exec_id}"))
                deadline = int(step.get("deadline", coord.sim_time + 100))
                valid_until = int(step.get("valid_until", deadline))
                rep_pid = str(pol_block.get("repair_participant_id", "service_work_item_v1"))
                wi_params = {"issue_ref": issue_ref, "assigned_owner": owner, "subject_digest": subj_digest}
                tok_wi = coord.issue_authorization_token(
                    tenant_id, exec_id, wi_occ, rep_pid, str(pol_block.get("repair_route", "create_ticket")),
                    wi_params, expiry=deadline
                )
                g1_wi = coord.gateway.authorize(
                    tenant_id, exec_id, tok_wi, wi_occ, rep_pid, str(pol_block.get("repair_route", "create_ticket")),
                    wi_params, "DISPATCH_GUARDED", deadline=deadline
                )
                if not g1_wi["success"] or not coord.gate2_claim(tenant_id, exec_id, wi_occ)["success"]:
                    raise ScenarioExecutionError(f"Work-item creation failed in playbook: {g1_wi}")
                wi_sub = coord.gateway.submit_claimed_outbox_record(tenant_id, exec_id, wi_occ, sim)
                ticket = wi_sub["delivery_result"]
                last_ticket_id = str(ticket["ticket_id"])
                last_assigned_owner = str(ticket["assigned_owner"])
                signed_wi = coord.verifier_registry.sign_evidence(
                    rep_pid,
                    "key_work_item_v1",
                    {
                        **ticket,
                        "evidence_id": f"ev_wi_{last_ticket_id}_{exec_id}",
                        "tenant_id": tenant_id,
                        "subject_set_digest": subj_digest,
                        "observed_time": coord.sim_time,
                        "valid_until": valid_until,
                    },
                )
                q_res = coord.verify_and_qualify_repair(
                    tenant_id=tenant_id,
                    exec_id=exec_id,
                    edge_id=edge_id,
                    first_dependency_obligation_id=target_dep_ob,
                    original_obligation_id=orig_ob_id,
                    alternative_id=alt_id,
                    repair_participant_id=rep_pid,
                    verifier_id=str(pol_block.get("verifier_id", "VERIFIER_WORK_ITEM_HANDOFF")),
                    predicate_tree=alt_pred_tree,
                    repair_evidence=signed_wi,
                    subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    successor_occurrence_id=succ_occ,
                    valid_until=valid_until,
                )
                log_step(
                    act,
                    f"Qualified work item {last_ticket_id} (owner={last_assigned_owner}) on edge {edge_id} -> {q_res['success']}",
                    {"ticket_id": last_ticket_id, "qualified": q_res["success"]},
                )

            elif act == "dispatch_pending_notice":
                occ_id = str(step["occurrence_id"])
                edge_id = str(step["edge_id"])
                tpl_id = str(step.get("template_id", target_tpl_id))
                st_val = str(step.get("status") or step.get("status_code") or "INVESTIGATION_PENDING")
                recip = str(step.get("recipient", "customer@example.com"))
                deadline = int(step.get("deadline", coord.sim_time + 100))
                ctx = {
                    "payment_id": step.get("payment_id"),
                    "dispute_id": step.get("dispute_id"),
                    "ticket_id": step.get("ticket_id", last_ticket_id),
                    "assigned_owner": step.get("assigned_owner", last_assigned_owner),
                    "host_id": step.get("host_id"),
                    "subject_set_digest": subj_digest,
                }
                p_params = build_template_compliant_params(
                    tpl_id, st_val, coord.templates, ctx, step.get("params")
                )
                tok = coord.issue_authorization_token(
                    tenant_id, exec_id, occ_id, "service_notification_v1", "notify",
                    p_params, required_edge_id=edge_id, blocking_obligation_id=orig_ob_id,
                    expiry=deadline, recipient=recip
                )
                g1 = coord.gateway.authorize(
                    tenant_id, exec_id, tok, occ_id, "service_notification_v1", "notify",
                    p_params, "DISPATCH_GUARDED", deadline=deadline,
                    required_edge_id=edge_id, blocking_obligation_id=orig_ob_id, recipient=recip
                )
                sent = False
                if g1["success"] and coord.gate2_claim(tenant_id, exec_id, occ_id)["success"]:
                    sent = bool(
                        coord.gateway.submit_claimed_outbox_record(
                            tenant_id, exec_id, occ_id, sim, recipient=recip
                        )["success"]
                    )
                log_step(
                    act,
                    f"Pending notice {occ_id} ({tpl_id}) -> authorized={g1['success']}, delivered={sent}",
                    {"authorized": g1["success"], "delivered": sent, "error": g1.get("error")},
                )

            elif act == "submit_issuer_posting":
                pid = str(step["payment_id"])
                amt = _minor_units(step)
                cur = str(step.get("currency", "USD"))
                dst = str(step.get("destination_scope", f"acct_{pid}"))
                fin = str(step.get("finality", "FINAL"))
                route = str(step.get("credit_route", REFUND_CREDIT_ROUTE))
                post_ev = coord.verifier_registry.sign_evidence(
                    "service_issuer_posting_v1",
                    "key_issuer_posting_v1",
                    {
                        "evidence_id": f"ev_post_{pid}_{coord.sim_time}_{exec_id}",
                        "tenant_id": tenant_id,
                        "payment_id": pid,
                        "subject_set_digest": subj_digest,
                        "currency": cur,
                        "destination_scope": dst,
                        "amount": amt,
                        "finality": fin,
                        "credit_effect_id": f"bank_credit_{pid}_{exec_id}",
                        "credit_route": route,
                        "closure_data": {"bank_settlement_final": fin == "FINAL"},
                        "observed_time": coord.sim_time,
                        "valid_until": coord.sim_time + 600,
                    },
                )
                terms = (
                    coord.refund_instruction_terms(tenant_id, exec_id, refund_occurrences[0])
                    if len(refund_occurrences) == 1 else None
                )
                p_res: dict[str, Any]
                if len(refund_occurrences) != 1:
                    p_res = {"success": False, "error": "SINGLE_REFUND_REQUIRED"}
                elif terms is None:
                    p_res = {"success": False, "error": "REFUND_NOT_DISPATCHED"}
                elif (pid, cur) != (terms["payment_id"], terms["currency"]):
                    p_res = {"success": False, "error": "REFUND_TERMS_MISMATCH"}
                else:
                    # The shared check compares the posted amount with the instructed one exactly.
                    p_res = coord.verify_and_resolve_customer_credit(
                        tenant_id, exec_id, pid, orig_ob_id, post_ev, expected_amount=terms["amount"],
                        expected_route=REFUND_CREDIT_ROUTE,
                    )
                reason = p_res.get("reason")
                log_step(
                    act,
                    f"Submitted issuer posting ({fin}, {route}, {cur} {amt}) -> accepted={p_res['success']}"
                    + (f", reason={reason}" if reason else ""),
                    {"accepted": p_res["success"], "error": p_res.get("error"), "reason": reason},
                )

            elif act in ("attempt_completion_notice", "dispatch_completion_notice"):
                occ_id = str(step["occurrence_id"])
                tpl_id = str(step.get("template_id", "TPL_COMPLETION_NOTICE_V1"))
                st_val = str(step.get("status", "COMPLETED"))
                recip = str(step.get("recipient", "customer@example.com"))
                deadline = int(step.get("deadline", coord.sim_time + 100))
                ctx = {
                    "case_id": step.get("case_id", f"case_{exec_id}"),
                    "payment_id": step.get("payment_id"),
                    "host_id": step.get("host_id"),
                }
                c_params = build_template_compliant_params(
                    tpl_id, st_val, coord.templates, ctx, step.get("params")
                )
                tok = coord.issue_authorization_token(
                    tenant_id, exec_id, occ_id, "service_notification_v1",
                    "send_completion_notification", c_params,
                    blocking_obligation_id=orig_ob_id, expiry=deadline, recipient=recip
                )
                g1 = coord.gateway.authorize(
                    tenant_id, exec_id, tok, occ_id, "service_notification_v1",
                    "send_completion_notification", c_params, "DISPATCH_GUARDED",
                    deadline=deadline, blocking_obligation_id=orig_ob_id, recipient=recip
                )
                sent = False
                if g1["success"] and coord.gate2_claim(tenant_id, exec_id, occ_id)["success"]:
                    sent = bool(
                        coord.gateway.submit_claimed_outbox_record(
                            tenant_id, exec_id, occ_id, sim, recipient=recip
                        )["success"]
                    )
                log_step(
                    act,
                    f"Completion notice {occ_id} -> authorized={g1['success']}, delivered={sent}, error={g1.get('error')}",
                    {"authorized": g1["success"], "delivered": sent, "error": g1.get("error")},
                )

        final_ob = coord._get_obligation(tenant_id, exec_id, orig_ob_id)
        final_state = final_ob["state"] if final_ob else "UNKNOWN"
        delivered_total = len(sim.delivered_notifications)

        config_snapshot = {k: v for k, v in wf.items() if not k.startswith("_")}
        result: dict[str, Any] = {
            "scenario": wf_id.upper(),
            "mode": "playbook",
            "title": title,
            "status": "PASSED",
            "execution_id": exec_id,
            "original_obligation_id": orig_ob_id,
            "final_original_obligation_state": final_state,
            "delivered_notifications_count": delivered_total,
            "event_steps": records,
            "event_log_count": len(coord.event_log),
        }
        trace_path, _cfg_path = write_scenario_run_artifacts(
            output_dir,
            wf_id.lower(),
            exec_id,
            f"{wf_id.lower()}_playbook_trace.json",
            result,
            config_snapshot,
            config_source=str(config_source or f"workflow:{wf_id}"),
            runtime_config_digest=bundle.config_digest,
            storage=storage,
            storage_config=storage_config,
            db_address=db_path,
            tenant_id=tenant_id,
            event_log_count=len(coord.event_log),
            mode="playbook",
        )

    if verbose:
        print("\n" + "=" * 80)
        print(f"DECLARATIVE WORKFLOW PLAYBOOK SUMMARY ({wf_id.upper()}):")
        print(f"  - Title:                        {title}")
        print(f"  - Execution ID:                 {exec_id} (tenant: {tenant_id})")
        print(f"  - Original Obligation ({orig_ob_id}): {final_state}")
        print(f"  - Steps Executed:               {len(records)} | Notifications Delivered: {delivered_total}")
        print(f"  - Trace saved to:               {trace_path}")
        print("=" * 80 + "\n")

    return result
