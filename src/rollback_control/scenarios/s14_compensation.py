"""
SCENARIO S14: Conditional Compensation with Retained Recovery Obligation.
Demonstrates end-to-end compliance with Claims 1(a)–(g), 2, 3, 4, 5, 6, 8, 9, 12, 13, 15, 16, 17, 18, 19:
1. WorkflowCompiler compiles the workflow graph, versioned policy, and capability manifests into:
   - First dependency obligation (STATUS_NOTIFICATION_OBLIGATION) accepting alternative repair predicate
   - Second dependency obligation (COMPLETION_NOTIFICATION_OBLIGATION) requiring original effect predicate
   - Separately stored original-effect obligation (HOST_RECOVERY_OBLIGATION) sharing the subject scope.
2. Pre-dispatch immutable inverse plan is sealed before forward update (v7 -> v8), and forward-effect
   version evidence (v8) is stored separately in append-only effect_evidence.
3. Intervening legitimate update (v8 -> v9) causes conditional inverse (If-Match: 8) to fail with 412,
   transitioning HOST_RECOVERY_OBLIGATION to CONFLICT_BLOCKED and advancing auth_revision.
4. Repair work item is verified by the manifest-selected registered verifier (VERIFIER_WORK_ITEM_HANDOFF)
   using a finite expression tree (AND over subject_set_digest equality, assigned_owner equality, and status membership).
5. Atomic qualification transaction stores the scoped satisfaction link, retains HOST_RECOVERY_OBLIGATION
   in CONFLICT_BLOCKED, and advances auth_revision.
6. Gate 1 strictly blocks Completion Notification while permitting the constrained Pending Status Notification
   via a digest-bound single-use authorization token, and CredentialHoldingGateway submits the stored immutable bytes.
"""

from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import ObligationState
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.runtime_config import RuntimeBundle
from rollback_control.scenarios.config import (
    S14CompensationConfig,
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


def run_s14_demo(
    verbose: bool = True,
    output_dir: str = "output",
    config: S14CompensationConfig | dict[str, Any] | str | Path | None = None,
    config_source: str | Path | None = None,
    *,
    runtime_bundle: RuntimeBundle | None = None,
    storage_config: StorageConfig | None = None,
) -> dict[str, Any]:
    cfg = build_scenario_config(S14CompensationConfig, config)
    specs = resolve_scenario_specs("S14", runtime_bundle)
    eng = specs.bundle.runtime_config.engine
    sim = SimulatorGroundTruth()
    sim.seed_host_account(cfg.host_id, cfg.initial_version, cfg.initial_balance)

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

        tenant_id = cfg.tenant_id
        exec_id = resolve_unique_execution_id(storage, tenant_id, cfg.execution_id)
        host_id = cfg.host_id

        pol = specs.scenario_policy
        pred_spec = dict(specs.predecessor_spec)
        orig_ob_id = str(pred_spec["obligation_id"])
        pred_op_prefix = pred_spec.pop("operation_id_prefix", "op_host_adjustment")
        stable_op_id = str(pred_spec.get("operation_id") or f"{pred_op_prefix}_{exec_id}")
        pred_spec["operation_id"] = stable_op_id
        pred_spec["subjects"] = [host_id]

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

        fwd_version = cfg.initial_version + 1
        intervening_version = cfg.initial_version + 2
        expected_conflict_balance = cfg.initial_balance + cfg.forward_delta + cfg.intervening_delta
        target_restored_balance = cfg.initial_balance + cfg.intervening_delta
        records: list[dict[str, Any]] = []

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

        # Step 0: Compile workflow graph, versioned policy, and capability manifests (Claim 1(a), 2, 4, 5, 9)
        sorted_subjs, _, subj_digest = compute_subject_set_digest([host_id])
        pred_manifest = coord.participant_manifest_index[str(pred_spec["participant_id"])]
        orig_pred_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id=str(pred_spec["verifier_id"]),
                expected_authority=str(pred_manifest["evidence_authority"]),
                tenant_id=tenant_id,
                subject_set_digest=subj_digest,
                field_path="restored_balance",
                comparator="ALL_SUBJECTS_MATCH",
                typed_expected_value=target_restored_balance,
                required_subjects=sorted_subjs
            )
        )
        pred_spec["predicate_tree"] = orig_pred_tree

        alt_pred_tree = PredicateNode(
            operator="AND",
            children=[
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id=rep_ver,
                        expected_authority=str(pol["expected_authority"]),
                        tenant_id=tenant_id,
                        subject_set_digest=subj_digest,
                        field_path="assigned_owner",
                        comparator="TYPED_EQUALITY",
                        typed_expected_value=cfg.assigned_owner
                    )
                ),
                PredicateNode(
                    operator="LEAF",
                    leaf=PredicateLeaf(
                        verifier_id=rep_ver,
                        expected_authority=str(pol["expected_authority"]),
                        tenant_id=tenant_id,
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
            alt_pred_tree=alt_pred_tree,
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
                    "alternative_predicate_id": "PRED_WORK_ITEM_CREATED_ASSIGNED",
                    "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": str(pend_succ["successor_id"]), "template_id": pend_tpl_id},
                    "verifier_id": rep_ver,
                    "residual_obligation_rule": str(pol["residual_obligation_rule"]),
                    "predicate_tree": alt_pred_tree
                },
                *extra_alts,
            ]
        }
        compiled = coord.compile_workflow(tenant_id, exec_id, graph_spec, policy_spec)
        if not compiled.success:
            raise ScenarioExecutionError(f"S14 workflow compilation failed: {compiled.rejection_error}")
        record_step(
            step_name="WORKFLOW_COMPILED",
            desc="Compiled workflow graph, versioned policy, and capability manifests into scoped obligations",
            state_before={"host_version": sim.host_accounts[host_id]["version"], "host_balance": sim.host_accounts[host_id]["balance"]},
            observed_evidence={"compilation_digest": compiled.compilation_digest[:12], "subject_digest": subj_digest[:12]},
            decision={"action": "PERSIST_COMPILED_PLAN", "original_obligation": "HOST_RECOVERY_OBLIGATION", "alternatives": ["ALT_WORK_ITEM_HANDOFF"]},
            state_transition={"graph_revision": compiled.graph_revision, "obligations_created": 3},
            external_effect={"summary": "Compiled 2 dependency obligations + 1 original-effect obligation (Claim 1(a))"}
        )

        # Step 1: Seal Immutable Pre-Dispatch Inverse Plan & Execute Forward Update (Claim 12, [0058])
        coord.sim_time = cfg.forward_time
        state_b1 = {"host_version": sim.host_accounts[host_id]["version"], "host_balance": sim.host_accounts[host_id]["balance"]}
        fwd_params = {"host_id": host_id, "if_match_version": cfg.initial_version, "delta": cfg.forward_delta, "description": "payout_adjustment_1"}
        inv_plan = coord.create_pre_dispatch_inverse_plan(
            tenant_id=tenant_id,
            exec_id=exec_id,
            stable_operation_id=stable_op_id,
            participant_id="service_host_ledger_v2",
            resource_id=host_id,
            prestate_version=cfg.initial_version,
            prestate_values={"balance": cfg.initial_balance},
            operation_semantics="ADDITIVE_BALANCE_DELTA",
            forward_params={"host_id": host_id, "if_match_version": cfg.initial_version, "delta": cfg.forward_delta},
            inverse_template={"delta": -cfg.forward_delta, "description": "inverse_payout_adj_1"}
        )
        fwd_occ_id = f"occ_fwd_host_{exec_id}"
        t_fwd = coord.issue_authorization_token(
            tenant_id=tenant_id, exec_id=exec_id, occurrence_id=fwd_occ_id,
            participant_id="service_host_ledger_v2", op_name="conditional_update",
            params=fwd_params, expiry=cfg.token_expiry
        )
        assert coord.gateway.authorize(
            tenant_id, exec_id, t_fwd, fwd_occ_id, "service_host_ledger_v2", "conditional_update",
            fwd_params, "PARTICIPANT_GUARDED", deadline=cfg.token_expiry
        )["success"]
        assert coord.gate2_claim(tenant_id, exec_id, fwd_occ_id)["success"]
        fwd_submit = coord.gateway.submit_claimed_outbox_record(tenant_id, exec_id, fwd_occ_id, sim)
        assert fwd_submit["success"]
        fwd = fwd_submit["delivery_result"]
        fwd_ev = coord.record_forward_effect_evidence(
            tenant_id=tenant_id,
            exec_id=exec_id,
            stable_operation_id=stable_op_id,
            participant_id="service_host_ledger_v2",
            resource_id=host_id,
            post_version=fwd["new_version"],
            plan_digest_ref=inv_plan.plan_digest
        )
        record_step(
            step_name="FORWARD_UPDATE",
            desc=f"Initial payout adjustment ({cfg.forward_delta:+d}) applied to host ledger with sealed pre-dispatch inverse plan",
            state_before=state_b1,
            observed_evidence={"status_code": 200, "new_version": fwd["new_version"], "new_balance": fwd["new_balance"], "plan_digest": inv_plan.plan_digest},
            decision={"action": "UPDATE_COMMITTED", "status": "SUCCESS"},
            state_transition={"host_version": fwd["new_version"], "host_balance": fwd["new_balance"]},
            external_effect={"summary": f"Host balance changed by {cfg.forward_delta:+d} (v{cfg.initial_version} -> v{fwd['new_version']}, balance ${fwd['new_balance']})", "balance": fwd["new_balance"]}
        )

        # Step 2: Intervening Legitimate Update
        coord.sim_time = cfg.intervening_time
        state_b2 = {"host_version": sim.host_accounts[host_id]["version"], "host_balance": sim.host_accounts[host_id]["balance"]}
        intervening = sim.external_host_ledger_update(host_id, if_match_version=fwd_version, delta=cfg.intervening_delta, desc="cleaning_fee_deduction", sim_time=cfg.intervening_time)
        record_step(
            step_name="INTERVENING_UPDATE",
            desc=f"Intervening legitimate adjustment ({cfg.intervening_delta:+d}) arrives from external service",
            state_before=state_b2,
            observed_evidence={"status_code": 200, "new_version": intervening["new_version"], "new_balance": intervening["new_balance"]},
            decision={"action": "INTERVENING_COMMITTED", "status": "SUCCESS"},
            state_transition={"host_version": intervening["new_version"], "host_balance": intervening["new_balance"]},
            external_effect={"summary": f"Intervening update applied (v{fwd_version} -> v{intervening['new_version']}, balance ${intervening['new_balance']})", "balance": intervening["new_balance"]}
        )

        # Step 3: Rollback Triggered — Coordinator executes conditional compensation conditioned on forward post-version (Claim 12)
        coord.sim_time = cfg.compensation_time
        state_b3 = {
            "host_version": sim.host_accounts[host_id]["version"],
            "host_balance": sim.host_accounts[host_id]["balance"],
            "auth_rev": coord.auth_revision
        }
        comp_res = coord.execute_conditional_compensation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            plan_id=inv_plan.plan_id,
            forward_evidence_id=fwd_ev["evidence_id"],
            obligation_id=orig_ob_id,
            simulator=sim,
            forward_occurrence_id=fwd_occ_id
        )
        assert not comp_res["success"] and comp_res["status_code"] == 412

        record_step(
            step_name="CONDITIONAL_INVERSE_CONFLICT",
            desc=f"Conditional inverse If-Match:{fwd_version} failed with 412 PRECONDITION_FAILED",
            state_before=state_b3,
            observed_evidence={"status_code": 412, "error": "PRECONDITION_FAILED", "observed_version": intervening_version, "expected_version": fwd_version},
            decision={
                "action": "RECORD_CONFLICT_BLOCKED",
                "obligation": orig_ob_id,
                "state": "CONFLICT_BLOCKED",
                "reason": f"Intervening modification at version {intervening_version} prevents blind reversal"
            },
            state_transition={"auth_revision": coord.auth_revision, "obligation_state": "CONFLICT_BLOCKED"},
            external_effect={"summary": "Host ledger write rejected; intervening update preserved", "host_balance": expected_conflict_balance}
        )

        # Step 4: Repair Evidence Verified & Atomic Qualification Transaction Executed (Claim 1(b)–(c))
        coord.sim_time = cfg.repair_time
        state_b5 = {"auth_rev": coord.auth_revision, "retained_obligations": [orig_ob_id]}
        wi_params = {"issue_ref": f"adj_conflict_{host_id}", "assigned_owner": cfg.assigned_owner, "subject_digest": subj_digest}
        wi_occ_id = f"occ_wi_s14_{exec_id}"
        t_wi = coord.issue_authorization_token(
            tenant_id=tenant_id, exec_id=exec_id, occurrence_id=wi_occ_id,
            participant_id=rep_pid, op_name=rep_route, params=wi_params,
            expiry=cfg.token_expiry
        )
        assert coord.gateway.authorize(
            tenant_id, exec_id, t_wi, wi_occ_id, rep_pid, rep_route,
            wi_params, "DISPATCH_GUARDED", deadline=cfg.token_expiry
        )["success"]
        assert coord.gate2_claim(tenant_id, exec_id, wi_occ_id)["success"]
        wi_submit = coord.gateway.submit_claimed_outbox_record(tenant_id, exec_id, wi_occ_id, sim)
        assert wi_submit["success"]
        ticket = wi_submit["delivery_result"]
        rep_key = coord.participant_manifest_index[rep_pid]["registered_keys"][0]
        repair_evidence = coord.verifier_registry.sign_evidence(
            rep_pid,
            rep_key,
            {
                **ticket,
                "evidence_id": f"ev_repair_{ticket['ticket_id']}_{exec_id}",
                "tenant_id": tenant_id,
                "subject_set_digest": subj_digest,
                "observed_time": cfg.repair_time,
                "valid_until": cfg.witness_valid_until
            }
        )
        qual_res = coord.verify_and_qualify_repair(
            tenant_id=tenant_id,
            exec_id=exec_id,
            edge_id="edge_status",
            first_dependency_obligation_id=str(pend_succ["obligation_id"]),
            original_obligation_id=orig_ob_id,
            alternative_id=alt_id,
            repair_participant_id=rep_pid,
            verifier_id=rep_ver,
            predicate_tree=alt_pred_tree,
            repair_evidence=repair_evidence,
            subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            successor_occurrence_id="occ_host_pending_s14",
            valid_until=cfg.witness_valid_until
        )
        assert qual_res["success"]

        perms = coord.evaluate_continuation_permissions(
            tenant_id=tenant_id,
            exec_id=exec_id,
            first_edge_id="edge_status",
            original_obligation_id=orig_ob_id
        )
        assert perms["first_successor_permitted"] and not perms["second_successor_permitted"]

        record_step(
            step_name="REPAIR_ASSIGNMENT_QUALIFICATION",
            desc="Billing ops work item verified by manifest verifier; atomic qualification links ticket to status edge",
            state_before=state_b5,
            observed_evidence={"ticket_id": ticket["ticket_id"], "assigned_owner": ticket["assigned_owner"], "status": "OPEN"},
            decision={
                "action": "QUALIFY_STATUS_EDGE",
                "edge_id": "edge_status",
                "retained_obligation": f"{orig_ob_id} remains CONFLICT_BLOCKED"
            },
            state_transition={"auth_revision": coord.auth_revision, "edge_satisfied": True, "recovery_obligation_state": "CONFLICT_BLOCKED"},
            external_effect={"summary": f"Repair ticket {ticket['ticket_id']} created and verified", "owner": ticket["assigned_owner"]}
        )

        base_ctx = {
            "ticket_id": ticket["ticket_id"],
            "assigned_owner": ticket["assigned_owner"],
            "host_id": host_id,
            "case_id": f"case_{host_id}",
            "subject_set_digest": subj_digest,
        }

        # Step 5: NEGATIVE TEST 1 — Gate 1 strictly blocks Completion Notification (Claim 1(d), 1(g))
        comp_params = build_template_compliant_params(
            comp_tpl_id, comp_st_code, coord.templates, base_ctx, comp_succ.get("dispatch_params")
        )
        t_comp = coord.issue_authorization_token(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_comp_s14",
            participant_id=str(comp_succ["participant_id"]),
            op_name=comp_op,
            params=comp_params,
            token_id=f"T_COMP_S14_{exec_id}",
            blocking_obligation_id=orig_ob_id,
            expiry=cfg.token_expiry
        )
        g1_comp = coord.gate1_authorize(
            tenant_id, exec_id, t_comp, "occ_comp_s14", str(comp_succ["participant_id"]),
            comp_op, comp_params, str(comp_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            blocking_obligation_id=orig_ob_id
        )
        assert not g1_comp["success"]
        assert g1_comp["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"

        record_step(
            step_name="GATE1_NEGATIVE_TEST_COMPLETION",
            desc="Attempt to authorize completion notification while recovery obligation is CONFLICT_BLOCKED",
            state_before={"obligation_state": "CONFLICT_BLOCKED"},
            observed_evidence={"attempted_op": comp_op, "blocking_obligation": orig_ob_id},
            decision={"action": "STRICT_REJECTION", "error": "BLOCKED_BY_ORIGINAL_OBLIGATION"},
            state_transition={"outbox_rows_created": 0},
            external_effect={"summary": "Premature completion notice strictly suppressed at Gate 1", "delivered": False}
        )

        # Step 6: Permitted Action — Issue bound token, Gate 1 Authorizes, Gate 2 Claims, and Gateway Dispatches Stored Bytes (Claim 1(e)–(g), 3, 16)
        coord.sim_time = cfg.dispatch_time
        status_params = build_template_compliant_params(
            pend_tpl_id, pend_st_code, coord.templates, base_ctx, pend_succ.get("dispatch_params")
        )
        t_status = coord.issue_authorization_token(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_host_pending_s14",
            participant_id=str(pend_succ["participant_id"]),
            op_name=pend_op,
            params=status_params,
            token_id=f"T_PENDING_S14_{exec_id}",
            required_edge_id="edge_status",
            blocking_obligation_id=orig_ob_id,
            expiry=cfg.token_expiry,
            recipient=cfg.recipient
        )
        g1_stat = coord.gateway.authorize(
            tenant_id, exec_id, t_status, "occ_host_pending_s14", str(pend_succ["participant_id"]),
            pend_op, status_params, str(pend_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            required_edge_id="edge_status", blocking_obligation_id=orig_ob_id,
            recipient=cfg.recipient
        )
        assert g1_stat["success"]

        g2_stat = coord.gate2_claim(tenant_id, exec_id, "occ_host_pending_s14")
        assert g2_stat["success"]

        gw_submit = coord.gateway.submit_claimed_outbox_record(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_host_pending_s14",
            adapter_or_simulator=sim,
            recipient=cfg.recipient
        )
        assert gw_submit["success"]

        extra_outcomes = execute_extra_workflow_successors(
            coord=coord,
            sim=sim,
            specs=specs,
            tenant_id=tenant_id,
            exec_id=exec_id,
            original_obligation_id=orig_ob_id,
            sorted_subjects=sorted_subjs,
            subj_digest=subj_digest,
            alt_pred_tree=alt_pred_tree,
            signed_repair_evidence=repair_evidence,
            context_values=base_ctx,
            recipient=cfg.recipient,
            deadline=cfg.token_expiry,
            valid_until=cfg.witness_valid_until,
            phase="pending",
        )

        record_step(
            step_name="CONSTRAINED_STATUS_DISPATCH",
            desc="Gate 1 authorizes, Gate 2 claims, and CredentialHoldingGateway transmits stored immutable bytes",
            state_before={"outbox_unclaimed": 1, "auth_rev": coord.auth_revision},
            observed_evidence={"template_valid": True, "ticket_linked": True, "auth_rev_match": True},
            decision={"action": "AUTHORIZE_AND_DISPATCH", "template": pend_tpl_id},
            state_transition={"outbox_state": "DISPATCHED", "dispatched_at": cfg.dispatch_time},
            external_effect={"summary": "Pending investigation notice delivered to host from stored outbox bytes", "ticket_ref": ticket["ticket_id"]}
        )

        # Final Invariant Assertions
        assert sim.host_accounts[host_id]["version"] == intervening_version
        assert sim.host_accounts[host_id]["balance"] == expected_conflict_balance
        if not specs.extra_successors:
            assert len(sim.delivered_notifications) == 1
        assert coord.retained_obligations[orig_ob_id]["state"] == ObligationState.CONFLICT_BLOCKED.value

        result = {
            "scenario": "S14",
            "title": "Conditional Compensation with Retained Recovery Obligation",
            "status": "PASSED",
            "execution_id": exec_id,
            "host_final_version": sim.host_accounts[host_id]["version"],
            "host_final_balance": sim.host_accounts[host_id]["balance"],
            "lost_updates_detected": 0,
            "cleaning_fee_preserved": True,
            "completion_notification_blocked": True,
            "retained_obligation_state": coord.retained_obligations[orig_ob_id]["state"],
            "additional_successor_results": extra_outcomes,
            "event_steps": records
        }

        out_file, config_file = write_scenario_run_artifacts(
            output_dir,
            "s14",
            exec_id,
            "s14_trace.json",
            result,
            cfg,
            config_input=config,
            config_source=config_source,
            runtime_config_digest=specs.bundle.config_digest if runtime_bundle is not None else None,
            storage=storage,
            storage_config=storage_config,
            tenant_id=tenant_id,
            event_log_count=len(coord.event_log),
        )

    if verbose:
        print("\n" + "="*80)
        print("S14 / CONDITIONAL COMPENSATION DEMONSTRATION SUMMARY:")
        print(f"  - Host Ledger State:            ${result['host_final_balance']} at v{result['host_final_version']} (cleaning fee preserved; lost updates: {result['lost_updates_detected']})")
        print(f"  - Pre-Dispatch Inverse Plan:    Sealed ({inv_plan.plan_id}, If-Match:{fwd_version} rejected with 412)")
        print(f"  - Original Recovery Obligation: {result['retained_obligation_state']} (owner: {ticket['assigned_owner']}, ticket: {ticket['ticket_id']})")
        print(f"  - Completion Notice Blocked:    {result['completion_notification_blocked']} (Gate 1: BLOCKED_BY_ORIGINAL_OBLIGATION)")
        print(f"  - Scoped Status Dispatched:     {len(sim.delivered_notifications)} notice sent via CredentialHoldingGateway (TPL_HOST_ADJUSTMENT_PENDING_V1)")
        commit_display = (result["provenance"]["commit"] or "unavailable")[:12]
        print(f"  - Build Commit:                 {commit_display} ({result['provenance']['commit_source']})")
        print(f"  - Config saved to:              {config_file}")
        print(f"  - Trace saved to:               {out_file}")
        print("="*80 + "\n")

    return result
