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
from rollback_control.scenarios.config import (
    S02ReassignmentConfig,
    build_scenario_config,
    resolve_unique_execution_id,
    write_scenario_run_artifacts,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine


def run_s02_demo(
    verbose: bool = True,
    output_dir: str = "runs",
    config: S02ReassignmentConfig | dict[str, Any] | str | Path | None = None,
    config_source: str | Path | None = None,
) -> dict[str, Any]:
    cfg = build_scenario_config(S02ReassignmentConfig, config)
    sim = SimulatorGroundTruth()

    with SQLiteStorageEngine(cfg.db_path) as storage:
        coord = CoordinatorLedger(storage_engine=storage)
        sim.bind_gateway(coord.gateway)  # Claim 16: participant effects accept only the credential-holding gateway

        tenant = cfg.tenant_id
        exec_id = resolve_unique_execution_id(storage, tenant, cfg.execution_id)
        sorted_subjs, card, subj_digest = compute_subject_set_digest(cfg.resources)
        records: list[dict[str, Any]] = []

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
        orig_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id="VERIFIER_RESOURCE_REASSIGNMENT",
                expected_authority="NATIVE_FENCE_AUTHORITY_V1",
                tenant_id=tenant,
                subject_set_digest=subj_digest,
                field_path="owner",
                comparator="ALL_SUBJECTS_MATCH",
                typed_expected_value=cfg.destination_owner,
                required_subjects=sorted_subjs
            )
        )
        alt_tree = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
                        expected_authority="WORK_ITEM_AUTHORITY_V1",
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
                        verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
                        expected_authority="WORK_ITEM_AUTHORITY_V1",
                        tenant_id=tenant,
                        subject_set_digest=subj_digest,
                        field_path="status",
                        comparator="ENUMERATED_MEMBERSHIP",
                        typed_expected_value=["OPEN", "ACCEPTED"]
                    )
                )
            ]
        )
        graph_spec = {
            "graph_revision": 1,
            "manifest_revision": 1,
            "predecessor": {
                "operation_id": "op_reassign_resources",
                "obligation_id": "REASSIGNMENT_ORIGINAL_OBLIGATION",
                "obligation_type": "ORIGINAL_EFFECT",
                "participant_id": "service_native_fenced_v1",
                "predicate_id": "PRED_ALL_RESOURCES_REASSIGNED",
                "verifier_id": "VERIFIER_RESOURCE_REASSIGNMENT",
                "subjects": sorted_subjs,
                "requires_temporal_closure": True,
                "predicate_tree": orig_tree
            },
            "successors": [
                {
                    "successor_id": "succ_handoff_status",
                    "obligation_id": "FIRST_DEP_OBLIGATION_STATUS",
                    "participant_id": "service_notification_v1",
                    "validity_mode": "DISPATCH_GUARDED",
                    "accepted_alternatives": ["ALT_WORK_ITEM_HANDOFF"],
                    "required_operation": "notify",
                    "required_template_id": "TPL_REASSIGNMENT_PENDING_V1",
                    "required_status_code": "REASSIGNMENT_PENDING"
                },
                {
                    "successor_id": "succ_reassignment_complete",
                    "obligation_id": "SECOND_DEP_OBLIGATION_COMPLETE",
                    "participant_id": "service_notification_v1",
                    "validity_mode": "DISPATCH_GUARDED",
                    "accepted_alternatives": [],
                    "required_operation": "send_completion_notification",
                    "required_template_id": "TPL_COMPLETION_NOTICE_V1",
                    "required_status_code": "COMPLETED"
                }
            ]
        }
        policy_spec = {
            "policy_revision": 1,
            "alternatives": [
                {
                    "alternative_id": "ALT_WORK_ITEM_HANDOFF",
                    "obligation_id": "FIRST_DEP_OBLIGATION_STATUS",
                    "repair_route": "create_ticket",
                    "repair_participant_id": "service_work_item_v1",
                    "alternative_predicate_id": "PRED_WORK_ITEM_HANDOFF",
                    "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": "succ_handoff_status", "template_id": "TPL_REASSIGNMENT_PENDING_V1"},
                    "verifier_id": "VERIFIER_WORK_ITEM_HANDOFF",
                    "residual_obligation_rule": "RETAIN_OPEN",
                    "predicate_tree": alt_tree
                }
            ]
        }
        compiled = coord.compile_workflow(tenant, exec_id, graph_spec, policy_spec)
        assert compiled.success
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
            tenant, exec_id, wi_occ, "service_work_item_v1", "create_ticket", wi_params, expiry=cfg.token_expiry
        )
        assert coord.gateway.authorize(
            tenant, exec_id, tok_wi, wi_occ, "service_work_item_v1", "create_ticket",
            wi_params, "DISPATCH_GUARDED", deadline=cfg.token_expiry
        )["success"]
        assert coord.gate2_claim(tenant, exec_id, wi_occ)["success"]
        wi_submit = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, wi_occ, sim)
        assert wi_submit["success"]
        ticket = wi_submit["delivery_result"]
        signed_repair = coord.verifier_registry.sign_evidence(
            "service_work_item_v1",
            "key_work_item_v1",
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
            first_dependency_obligation_id="FIRST_DEP_OBLIGATION_STATUS",
            original_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION",
            alternative_id="ALT_WORK_ITEM_HANDOFF",
            repair_participant_id="service_work_item_v1",
            verifier_id="VERIFIER_WORK_ITEM_HANDOFF",
            predicate_tree=alt_tree,
            repair_evidence=signed_repair,
            subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            successor_occurrence_id="occ_reassignment_status_01",
            valid_until=cfg.witness_valid_until
        )
        assert qual["success"]
        perms = coord.evaluate_continuation_permissions(tenant, exec_id, "edge_handoff_status", "REASSIGNMENT_ORIGINAL_OBLIGATION")
        assert perms["first_successor_permitted"] and not perms["second_successor_permitted"]
        record_step(
            "REPAIR_HANDOFF_QUALIFIED",
            f"Verified work item {ticket['ticket_id']} assigned to {cfg.accountable_owner}; auth_rev={coord.auth_revision}",
            "ATOMIC_QUALIFY_LINK",
            "First successor READY_BY_ALTERNATIVE; REASSIGNMENT_ORIGINAL_OBLIGATION remains OPEN"
        )

        # Step 3: Negative Test — Completion notification blocked at Gate 1 (Claims 1(d), 2)
        comp_params = {"template_id": "TPL_COMPLETION_NOTICE_V1", "case_id": ticket["ticket_id"], "status": "COMPLETED"}
        tok_comp_early = coord.issue_authorization_token(
            tenant, exec_id, "occ_comp_blocked", "service_notification_v1",
            "send_completion_notification", comp_params,
            blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION", expiry=cfg.token_expiry
        )
        g1_comp_early = coord.gateway.authorize(
            tenant, exec_id, tok_comp_early, "occ_comp_blocked", "service_notification_v1",
            "send_completion_notification", comp_params, "DISPATCH_GUARDED",
            deadline=cfg.token_expiry, blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION"
        )
        assert not g1_comp_early["success"] and g1_comp_early["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"
        record_step(
            "COMPLETION_BLOCKED_AT_GATE1",
            "Attempted completion notification while REASSIGNMENT_ORIGINAL_OBLIGATION is OPEN",
            f"REJECTED ({g1_comp_early['error']})",
            "0 premature completion messages created"
        )

        # Step 4: Authorize, claim & dispatch constrained pending-reassignment notice via Gateway (Claims 1(e)-(g), 2, 3, 8, 16)
        coord.sim_time = cfg.dispatch_time
        pending_params = {
            "template_id": "TPL_REASSIGNMENT_PENDING_V1",
            "status_code": "REASSIGNMENT_PENDING",
            "ticket_id": ticket["ticket_id"],
            "assigned_owner": cfg.accountable_owner,
            "subject_set_digest": subj_digest
        }
        tok_pend = coord.issue_authorization_token(
            tenant, exec_id, "occ_reassignment_status_01", "service_notification_v1",
            "notify", pending_params,
            required_edge_id="edge_handoff_status",
            blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION",
            expiry=cfg.token_expiry,
            recipient=cfg.recipient
        )
        g1_pend = coord.gateway.authorize(
            tenant, exec_id, tok_pend, "occ_reassignment_status_01", "service_notification_v1",
            "notify", pending_params, "DISPATCH_GUARDED", deadline=cfg.token_expiry,
            required_edge_id="edge_handoff_status",
            blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION",
            recipient=cfg.recipient
        )
        assert g1_pend["success"]
        assert coord.gate2_claim(tenant, exec_id, "occ_reassignment_status_01")["success"]
        gw_pend = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, "occ_reassignment_status_01", sim)
        assert gw_pend["success"]
        record_step(
            "PENDING_HANDOFF_DISPATCHED",
            f"Dispatched TPL_REASSIGNMENT_PENDING_V1 (deadline capped to {g1_pend['outbox_record']['dispatch_deadline']}s)",
            "GATE1_GATE2_GATEWAY_SUBMIT",
            f"Delivered constrained handoff notice to {cfg.recipient} from stored immutable bytes"
        )

        # Step 5 (Optional): Verified full reassignment resolution with temporal closure & completion dispatch (Claim 13)
        completion_sent = False
        if cfg.include_reassignment_resolution:
            coord.sim_time = cfg.resolution_time
            signed_res = coord.verifier_registry.sign_evidence(
                "service_native_fenced_v1",
                "key_native_fenced_v1",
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
                tenant, exec_id, "REASSIGNMENT_ORIGINAL_OBLIGATION",
                "service_native_fenced_v1", "VERIFIER_RESOURCE_REASSIGNMENT",
                orig_tree, signed_res
            )
            assert res_ob["success"]

            tok_comp = coord.issue_authorization_token(
                tenant, exec_id, "occ_comp_final", "service_notification_v1",
                "send_completion_notification", comp_params,
                blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION",
                expiry=cfg.resolution_time + 100,
                recipient=cfg.recipient
            )
            g1_comp = coord.gateway.authorize(
                tenant, exec_id, tok_comp, "occ_comp_final", "service_notification_v1",
                "send_completion_notification", comp_params, "DISPATCH_GUARDED",
                deadline=cfg.resolution_time + 100,
                blocking_obligation_id="REASSIGNMENT_ORIGINAL_OBLIGATION",
                recipient=cfg.recipient
            )
            assert g1_comp["success"]
            assert coord.gate2_claim(tenant, exec_id, "occ_comp_final")["success"]
            assert coord.gateway.submit_claimed_outbox_record(tenant, exec_id, "occ_comp_final", sim)["success"]
            completion_sent = True
            record_step(
                "REASSIGNMENT_VERIFIED_AND_COMPLETED",
                f"Verified ALL_SUBJECTS_MATCH + native tombstone for {sorted_subjs}; auth_rev={coord.auth_revision}",
                "RESOLVE_AND_DISPATCH_COMPLETION",
                f"REASSIGNMENT_ORIGINAL_OBLIGATION=RESOLVED; completion notice delivered to {cfg.recipient}"
            )

        final_ob_rec = coord._get_obligation(tenant, exec_id, "REASSIGNMENT_ORIGINAL_OBLIGATION")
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
