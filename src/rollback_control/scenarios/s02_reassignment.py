"""
SCENARIO S02: Accountable Resource Reassignment Handoff Without False Completion.
Implements Patent R7 Example Two ([0092]–[0093]), FIGS. 2 & 6, and Claims 1–4, 8, 13, 15, 16, 19:
1. Compiles resource reassignment graph (ALL_SUBJECTS_MATCH over configured resources),
   versioned policy, and capability manifests.
2. Demonstrates partial-witness rejection when only a subset of resources is observed (Claim 4).
3. Verifies signed repair work-item handoff via VERIFIER_WORK_ITEM_HANDOFF and commits
   the satisfaction link atomically while retaining REASSIGNMENT_ORIGINAL_OBLIGATION OPEN.
4. Blocks completion notification at Gate 1 while permitting the constrained
   TPL_REASSIGNMENT_PENDING_V1 (REASSIGNMENT_PENDING) status notice via CredentialHoldingGateway.
5. Optionally (when config.include_reassignment_resolution=True) verifies full reassignment
   evidence with native-fence temporal closure (Claim 13), resolves the original obligation,
   and dispatches the completion notification under updated revisions.
"""

from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import (
    PredicateLeaf,
    PredicateNode,
    compute_subject_set_digest,
    evaluate_predicate_tree,
)
from rollback_control.runtime_config import RuntimeBundle
from rollback_control.scenarios.config import (
    S02ReassignmentConfig,
    build_scenario_config,
    resolve_unique_execution_id,
    write_scenario_run_artifacts,
)
from rollback_control.scenarios.playbook_runner import (
    ScenarioExecutionError,
    build_extra_successor_alternatives,
    build_template_compliant_params,
    execute_extra_workflow_successors,
    resolve_scenario_specs,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.protocol import StorageConfig, create_storage_engine


def run_s02_demo(
    verbose: bool = True,
    output_dir: str = "output",
    config: S02ReassignmentConfig | dict[str, Any] | str | Path | None = None,
    config_source: str | Path | None = None,
    *,
    runtime_bundle: RuntimeBundle | None = None,
    storage_config: StorageConfig | None = None,
) -> dict[str, Any]:
    cfg = build_scenario_config(S02ReassignmentConfig, config)
    specs = resolve_scenario_specs("S02", runtime_bundle)
    eng = specs.bundle.runtime_config.engine
    sim = SimulatorGroundTruth()

    effective_storage: str | StorageConfig = storage_config if storage_config is not None else cfg.db_path
    with create_storage_engine(effective_storage) as storage:
        coord = CoordinatorLedger(
            storage_engine=storage,
            manifests=specs.bundle.manifests,
            templates=specs.bundle.templates,
            require_initialized_exposure=eng.require_initialized_exposure,
            strict_manifest_freshness=eng.strict_manifest_freshness,
            max_cache_entries=eng.max_cache_entries,
            max_event_log_entries=eng.max_event_log_entries,
        )
        sim.bind_gateway(coord.gateway)  # Claim 16: participant effects accept only the credential-holding gateway

        tenant = cfg.tenant_id
        exec_id = resolve_unique_execution_id(storage, tenant, cfg.execution_id)
        sorted_subjs, card, subj_digest = compute_subject_set_digest(cfg.resources)
        records: list[dict[str, Any]] = []

        pol = specs.scenario_policy
        pred_spec = dict(specs.predecessor_spec)
        orig_ob_id = str(pred_spec["obligation_id"])
        pred_op_prefix = pred_spec.pop("operation_id_prefix", "op_reassign_resources")
        pred_spec["operation_id"] = str(pred_spec.get("operation_id") or pred_op_prefix)
        pred_spec["subjects"] = sorted_subjs

        pend_succ = specs.pending_successor
        comp_succ = specs.completion_successor
        pend_tpl_id = str(pend_succ["required_template_id"])
        pend_st_code = str(pend_succ["required_status_code"])
        pend_op = str(pend_succ.get("required_operation") or "notify")
        comp_tpl_id = str(comp_succ["required_template_id"])
        comp_st_code = str(comp_succ["required_status_code"])
        comp_op = str(comp_succ.get("required_operation") or "send_completion_notification")
        alt_id = str(pol["alternative_id"])
        rep_pid = str(pol["repair_participant_id"])
        rep_route = str(pol["repair_route"])
        rep_ver = str(pol["verifier_id"])

        def record_step(step_name: str, desc: str, decision: str, effect: str):
            rec = {
                "step": len(records) + 1,
                "sim_time": coord.sim_time,
                "step_name": step_name,
                "description": desc,
                "decision": decision,
                "effect": effect
            }
            records.append(rec)
            if verbose:
                print(f"[{rec['sim_time']:02d}s] {step_name}: {desc}")
                print(f"       Decision: {decision} | Effect: {effect}")

        # Step 0: Compile reassignment workflow graph, policy & capability manifests (Claims 1(a), 2, 4, 5)
        pred_manifest = coord.participant_manifest_index[str(pred_spec["participant_id"])]
        orig_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id=str(pred_spec["verifier_id"]),
                expected_authority=str(pred_manifest["evidence_authority"]),
                tenant_id=tenant,
                subject_set_digest=subj_digest,
                field_path="owner",
                comparator="ALL_SUBJECTS_MATCH",
                typed_expected_value=cfg.destination_owner,
                required_subjects=sorted_subjs
            )
        )
        pred_spec["predicate_tree"] = orig_tree

        alt_tree = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id=rep_ver,
                        expected_authority=str(pol["expected_authority"]),
                        tenant_id=tenant,
                        subject_set_digest=subj_digest,
                        field_path="assigned_owner",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=cfg.accountable_owner
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id=rep_ver,
                        expected_authority=str(pol["expected_authority"]),
                        tenant_id=tenant,
                        subject_set_digest=subj_digest,
                        field_path="status",
                        comparator="ENUMERATED_MEMBERSHIP",
                        typed_expected_value=list(pol["allowed_work_item_statuses"])
                    )
                )
            ]
        )
        norm_extras, extra_alts = build_extra_successor_alternatives(
            extra_successors=specs.extra_successors,
            base_alt_id=alt_id,
            pol=pol,
            sorted_subjects=sorted_subjs,
            subj_digest=subj_digest,
            alt_pred_tree=alt_tree,
        )
        specs = type(specs)(
            bundle=specs.bundle,
            workflow=specs.workflow,
            policy_revision=specs.policy_revision,
            scenario_policy=specs.scenario_policy,
            predecessor_spec=specs.predecessor_spec,
            pending_successor=specs.pending_successor,
            completion_successor=specs.completion_successor,
            extra_successors=norm_extras,
        )
        all_succs = [
            {k: v for k, v in s.items() if k not in ("role", "dispatch_params") and not k.startswith("_")}
            for s in (pend_succ, comp_succ, *specs.extra_successors)
        ]
        graph_spec = {
            "graph_revision": int(specs.workflow.get("graph_revision", 1)),
            "manifest_revision": int(specs.workflow.get("manifest_revision", 1)),
            "predecessor": pred_spec,
            "successors": all_succs,
            "edges": list(specs.workflow.get("edges", [])),
        }
        policy_spec = {
            "policy_revision": specs.policy_revision,
            "alternatives": [
                {
                    "alternative_id": alt_id,
                    "obligation_id": str(pend_succ["obligation_id"]),
                    "repair_route": rep_route,
                    "repair_participant_id": rep_pid,
                    "alternative_predicate_id": "PRED_WORK_ITEM_HANDOFF",
                    "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": str(pend_succ["successor_id"]), "template_id": pend_tpl_id},
                    "verifier_id": rep_ver,
                    "residual_obligation_rule": str(pol["residual_obligation_rule"]),
                    "predicate_tree": alt_tree
                },
                *extra_alts,
            ]
        }
        compiled = coord.compile_workflow(tenant, exec_id, graph_spec, policy_spec)
        if not compiled.success:
            raise ScenarioExecutionError(f"S02 workflow compilation failed: {compiled.rejection_error}")
        record_step(
            "WORKFLOW_COMPILED",
            f"Compiled reassignment graph over {card} resource(s) {sorted_subjs} (digest={subj_digest[:12]})",
            "PERSIST_COMPILED_PLAN",
            "Created FIRST_DEP_OBLIGATION_STATUS, SECOND_DEP_OBLIGATION_COMPLETE, and REASSIGNMENT_ORIGINAL_OBLIGATION"
        )

        # Step 1: Demonstrate partial-witness rejection if cardinality > 1 (Claim 4)
        partial_rejected = False
        if card > 1:
            p_ok, p_reason = evaluate_predicate_tree(orig_tree, {
                "evidence_authority": "NATIVE_FENCE_AUTHORITY_V1",
                "tenant_id": tenant,
                "subject_set_digest": subj_digest,
                "subjects": {sorted_subjs[0]: {"owner": cfg.destination_owner}}
            })
            assert not p_ok
            partial_rejected = True
            record_step(
                "PARTIAL_WITNESS_TEST",
                f"Tested partial reassignment witness covering only 1/{card} resources",
                f"REJECTED ({p_reason})",
                "Partial observation cannot satisfy ALL_SUBJECTS_MATCH"
            )

        # Step 2: Repair work item created via CredentialHoldingGateway, signed, verified & atomically qualified (Claims 1(b)-(c), 2, 16)
        coord.sim_time = cfg.repair_time
        wi_params = {"issue_ref": cfg.issue_ref, "assigned_owner": cfg.accountable_owner, "subject_digest": subj_digest}
        wi_occ = f"occ_wi_s02_{exec_id}"
        tok_wi = coord.issue_authorization_token(
            tenant, exec_id, wi_occ, rep_pid, rep_route, wi_params, expiry=cfg.token_expiry
        )
        assert coord.gateway.authorize(
            tenant, exec_id, tok_wi, wi_occ, rep_pid, rep_route,
            wi_params, "DISPATCH_GUARDED", deadline=cfg.token_expiry
        )["success"]
        assert coord.gate2_claim(tenant, exec_id, wi_occ)["success"]
        wi_submit = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, wi_occ, sim)
        assert wi_submit["success"]
        ticket = wi_submit["delivery_result"]
        rep_key = coord.participant_manifest_index[rep_pid]["registered_keys"][0]
        signed_repair = coord.verifier_registry.sign_evidence(
            rep_pid,
            rep_key,
            {
                **ticket,
                "evidence_id": f"ev_repair_{ticket['ticket_id']}_{exec_id}",
                "tenant_id": tenant,
                "subject_set_digest": subj_digest,
                "observed_time": cfg.repair_time,
                "valid_until": cfg.witness_valid_until
            }
        )
        qual = coord.verify_and_qualify_repair(
            tenant_id=tenant,
            exec_id=exec_id,
            edge_id="edge_handoff_status",
            first_dependency_obligation_id=str(pend_succ["obligation_id"]),
            original_obligation_id=orig_ob_id,
            alternative_id=alt_id,
            repair_participant_id=rep_pid,
            verifier_id=rep_ver,
            predicate_tree=alt_tree,
            repair_evidence=signed_repair,
            subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            successor_occurrence_id="occ_reassignment_status_01",
            valid_until=cfg.witness_valid_until
        )
        assert qual["success"]
        perms = coord.evaluate_continuation_permissions(tenant, exec_id, "edge_handoff_status", orig_ob_id)
        assert perms["first_successor_permitted"] and not perms["second_successor_permitted"]
        record_step(
            "REPAIR_HANDOFF_QUALIFIED",
            f"Verified work item {ticket['ticket_id']} assigned to {cfg.accountable_owner}; auth_rev={coord.auth_revision}",
            "ATOMIC_QUALIFY_LINK",
            f"First successor READY_BY_ALTERNATIVE; {orig_ob_id} remains OPEN"
        )

        base_ctx = {
            "ticket_id": ticket["ticket_id"],
            "assigned_owner": cfg.accountable_owner,
            "subject_set_digest": subj_digest,
            "case_id": ticket["ticket_id"],
        }

        # Step 3: Negative Test — Completion notification blocked at Gate 1 (Claims 1(d), 2)
        comp_params = build_template_compliant_params(
            comp_tpl_id, comp_st_code, coord.templates, base_ctx, comp_succ.get("dispatch_params")
        )
        tok_comp_early = coord.issue_authorization_token(
            tenant, exec_id, "occ_comp_blocked", str(comp_succ["participant_id"]),
            comp_op, comp_params,
            blocking_obligation_id=orig_ob_id, expiry=cfg.token_expiry
        )
        g1_comp_early = coord.gateway.authorize(
            tenant, exec_id, tok_comp_early, "occ_comp_blocked", str(comp_succ["participant_id"]),
            comp_op, comp_params, str(comp_succ.get("validity_mode", "DISPATCH_GUARDED")),
            deadline=cfg.token_expiry, blocking_obligation_id=orig_ob_id
        )
        assert not g1_comp_early["success"] and g1_comp_early["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"
        record_step(
            "COMPLETION_BLOCKED_AT_GATE1",
            f"Attempted completion notification while {orig_ob_id} is OPEN",
            f"REJECTED ({g1_comp_early['error']})",
            "0 premature completion messages created"
        )

        # Step 4: Authorize, claim & dispatch constrained pending-reassignment notice via Gateway (Claims 1(e)-(g), 2, 3, 8, 16)
        coord.sim_time = cfg.dispatch_time
        pending_params = build_template_compliant_params(
            pend_tpl_id, pend_st_code, coord.templates, base_ctx, pend_succ.get("dispatch_params")
        )
        tok_pend = coord.issue_authorization_token(
            tenant, exec_id, "occ_reassignment_status_01", str(pend_succ["participant_id"]),
            pend_op, pending_params,
            required_edge_id="edge_handoff_status",
            blocking_obligation_id=orig_ob_id,
            expiry=cfg.token_expiry,
            recipient=cfg.recipient
        )
        g1_pend = coord.gateway.authorize(
            tenant, exec_id, tok_pend, "occ_reassignment_status_01", str(pend_succ["participant_id"]),
            pend_op, pending_params, str(pend_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            required_edge_id="edge_handoff_status",
            blocking_obligation_id=orig_ob_id,
            recipient=cfg.recipient
        )
        assert g1_pend["success"]
        assert coord.gate2_claim(tenant, exec_id, "occ_reassignment_status_01")["success"]
        gw_pend = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, "occ_reassignment_status_01", sim)
        assert gw_pend["success"]
        record_step(
            "PENDING_HANDOFF_DISPATCHED",
            f"Dispatched {pend_tpl_id} (deadline capped to {g1_pend['outbox_record']['dispatch_deadline']}s)",
            "GATE1_GATE2_GATEWAY_SUBMIT",
            f"Delivered constrained handoff notice to {cfg.recipient} from stored immutable bytes"
        )

        extra_outcomes = execute_extra_workflow_successors(
            coord=coord,
            sim=sim,
            specs=specs,
            tenant_id=tenant,
            exec_id=exec_id,
            original_obligation_id=orig_ob_id,
            sorted_subjects=sorted_subjs,
            subj_digest=subj_digest,
            alt_pred_tree=alt_tree,
            signed_repair_evidence=signed_repair,
            context_values=base_ctx,
            recipient=cfg.recipient,
            deadline=cfg.token_expiry,
            valid_until=cfg.witness_valid_until,
            phase="pending",
        )

        # Step 5 (Optional): Verified full reassignment resolution with temporal closure & completion dispatch (Claim 13)
        completion_sent = False
        if cfg.include_reassignment_resolution:
            coord.sim_time = cfg.resolution_time
            pred_key = pred_manifest["registered_keys"][0]
            signed_res = coord.verifier_registry.sign_evidence(
                str(pred_spec["participant_id"]),
                pred_key,
                {
                    "evidence_id": f"ev_reassign_complete_{cfg.resolution_time}_{exec_id}",
                    "tenant_id": tenant,
                    "subject_set_digest": subj_digest,
                    "owner_epoch": coord.owner_epoch,
                    "subjects": {r: {"owner": cfg.destination_owner} for r in sorted_subjs},
                    "closure_data": {"native_rejection_tombstone": True},
                    "observed_time": cfg.resolution_time,
                    "valid_until": cfg.resolution_time + 200
                }
            )
            res_ob = coord.resolve_original_obligation(
                tenant, exec_id, orig_ob_id,
                str(pred_spec["participant_id"]), str(pred_spec["verifier_id"]),
                orig_tree, signed_res
            )
            assert res_ob["success"]

            tok_comp = coord.issue_authorization_token(
                tenant, exec_id, "occ_comp_final", str(comp_succ["participant_id"]),
                comp_op, comp_params,
                blocking_obligation_id=orig_ob_id,
                expiry=cfg.resolution_time + 100,
                recipient=cfg.recipient
            )
            g1_comp = coord.gateway.authorize(
                tenant, exec_id, tok_comp, "occ_comp_final", str(comp_succ["participant_id"]),
                comp_op, comp_params, str(comp_succ.get("validity_mode", "DISPATCH_GUARDED")),
                deadline=cfg.resolution_time + 100,
                blocking_obligation_id=orig_ob_id,
                recipient=cfg.recipient
            )
            assert g1_comp["success"]
            assert coord.gate2_claim(tenant, exec_id, "occ_comp_final")["success"]
            assert coord.gateway.submit_claimed_outbox_record(tenant, exec_id, "occ_comp_final", sim)["success"]
            extra_outcomes.extend(
                execute_extra_workflow_successors(
                    coord=coord,
                    sim=sim,
                    specs=specs,
                    tenant_id=tenant,
                    exec_id=exec_id,
                    original_obligation_id=orig_ob_id,
                    sorted_subjects=sorted_subjs,
                    subj_digest=subj_digest,
                    alt_pred_tree=alt_tree,
                    signed_repair_evidence=signed_repair,
                    context_values=base_ctx,
                    recipient=cfg.recipient,
                    deadline=cfg.resolution_time + 100,
                    valid_until=cfg.witness_valid_until,
                    phase="post_resolution",
                )
            )
            completion_sent = True
            record_step(
                "REASSIGNMENT_VERIFIED_AND_COMPLETED",
                f"Verified ALL_SUBJECTS_MATCH + native tombstone for {sorted_subjs}; auth_rev={coord.auth_revision}",
                "RESOLVE_AND_DISPATCH_COMPLETION",
                f"{orig_ob_id}=RESOLVED; completion notice delivered to {cfg.recipient}"
            )

        final_ob_rec = coord._get_obligation(tenant, exec_id, orig_ob_id)
        assert final_ob_rec is not None
        final_ob_state = final_ob_rec["state"]
        result = {
            "scenario": "S02_REASSIGNMENT",
            "title": "Accountable Resource Reassignment Handoff Without False Completion",
            "status": "PASSED",
            "execution_id": exec_id,
            "resources": sorted_subjs,
            "subject_set_digest": subj_digest,
            "partial_witness_rejected": partial_rejected,
            "work_item_id": ticket["ticket_id"],
            "accountable_owner": cfg.accountable_owner,
            "destination_owner": cfg.destination_owner,
            "premature_completion_blocked": True,
            "pending_handoff_dispatched": True,
            "completion_dispatched_after_verification": completion_sent,
            "final_original_obligation_state": final_ob_state,
            "delivered_notifications_count": len(sim.delivered_notifications),
            "additional_successor_results": extra_outcomes,
            "event_steps": records
        }

        out_file, config_file = write_scenario_run_artifacts(
            output_dir,
            "s02",
            exec_id,
            "s02_reassignment_trace.json",
            result,
            cfg,
            config_input=config,
            config_source=config_source,
            runtime_config_digest=specs.bundle.config_digest if runtime_bundle is not None else None,
            storage=storage,
            storage_config=storage_config,
            tenant_id=tenant,
            event_log_count=len(coord.event_log),
        )

    if verbose:
        print("\n" + "=" * 80)
        print("S02 / RESOURCE REASSIGNMENT DEMONSTRATION SUMMARY:")
        print(f"  - Target Resources ({card}):        {sorted_subjs} (destination: {cfg.destination_owner})")
        print(f"  - Partial Witness Rejected:     {result['partial_witness_rejected']} (ALL_SUBJECTS_MATCH enforced)")
        print(f"  - Verified Handoff Work Item:   {ticket['ticket_id']} (owner: {cfg.accountable_owner})")
        print(f"  - Premature Completion Blocked: {result['premature_completion_blocked']} (Gate 1: BLOCKED_BY_ORIGINAL_OBLIGATION)")
        print(f"  - Final Obligation State:       {final_ob_state} | Completion Notice Sent: {completion_sent}")
        print(f"  - Total Notices Delivered:      {result['delivered_notifications_count']} via CredentialHoldingGateway")
        commit_display = (result["provenance"]["commit"] or "unavailable")[:12]
        print(f"  - Build Commit:                 {commit_display} ({result['provenance']['commit_source']})")
        print(f"  - Config saved to:              {config_file}")
        print(f"  - Trace saved to:               {out_file}")
        print("=" * 80 + "\n")

    return result
