"""
SCENARIO S24: Invalidation of Stale Queued Message Before Dispatch.
Supports dynamic JSON/dataclass configuration via `config`.
Demonstrates end-to-end compliance with Claims 1(a)–(g), 6, 8, 13, 15, 18, 19.
"""

from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import DispatchState, ObligationState
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.runtime_config import RuntimeBundle
from rollback_control.scenarios.config import (
    S24InvalidationConfig,
    build_scenario_config,
    resolve_unique_execution_id,
    write_scenario_run_artifacts,
)
from rollback_control.scenarios.playbook_runner import (
    ScenarioExecutionError,
    build_extra_successor_alternatives,
    build_template_compliant_params,
    resolve_scenario_specs,
)
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage.protocol import StorageConfig, create_storage_engine


def run_s24_demo(
    verbose: bool = True,
    output_dir: str = "output",
    config: S24InvalidationConfig | dict[str, Any] | str | Path | None = None,
    config_source: str | Path | None = None,
    *,
    runtime_bundle: RuntimeBundle | None = None,
    storage_config: StorageConfig | None = None,
) -> dict[str, Any]:
    cfg = build_scenario_config(S24InvalidationConfig, config)
    specs = resolve_scenario_specs("S24", runtime_bundle)
    eng = specs.bundle.runtime_config.engine
    sim = SimulatorGroundTruth()
    sim.seed_host_account(cfg.host_id, cfg.conflict_version, cfg.conflict_balance)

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
        resolved_version = cfg.conflict_version + 1
        expected_final_balance = cfg.conflict_balance + cfg.manual_recovery_delta
        records: list[dict[str, Any]] = []

        pol = specs.scenario_policy
        pred_spec = dict(specs.predecessor_spec)
        orig_ob_id = str(pred_spec["obligation_id"])
        pred_op_prefix = pred_spec.pop("operation_id_prefix", "op_host_adj")
        pred_spec["operation_id"] = str(pred_spec.get("operation_id") or f"{pred_op_prefix}_{exec_id}")

        pend_succ = specs.pending_successor
        comp_succ = specs.completion_successor
        pend_tpl_id = str(pend_succ["required_template_id"])
        pend_st_code = str(pend_succ["required_status_code"])
        pend_op = str(pend_succ.get("required_operation") or "notify")
        alt_id = str(pol["alternative_id"])
        rep_pid = str(pol["repair_participant_id"])
        rep_route = str(pol["repair_route"])
        rep_ver = str(pol["verifier_id"])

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

        # Initial Setup: Compile workflow graph, policy, and manifests (Claim 1(a))
        coord.sim_time = cfg.qualification_time
        sorted_subjs, _, subj_digest = compute_subject_set_digest([host_id])
        pred_spec["subjects"] = sorted_subjs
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
                typed_expected_value=expected_final_balance,
                required_subjects=sorted_subjs
            )
        )
        pred_spec["predicate_tree"] = orig_pred_tree
        alt_pred_tree = PredicateNode(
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
                    "alternative_predicate_id": "PRED_WORK_ITEM_HANDOFF",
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
            raise ScenarioExecutionError(f"S24 workflow compilation failed: {compiled.rejection_error}")

        coord.register_obligation(tenant_id, exec_id, orig_ob_id, {
            "obligation_id": orig_ob_id,
            "type": "ORIGINAL_EFFECT",
            "state": ObligationState.CONFLICT_BLOCKED.value,
            "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            "version": cfg.conflict_version
        })

        wi_params = {"issue_ref": f"adj_conflict_{host_id}", "assigned_owner": cfg.assigned_owner, "subject_digest": subj_digest}
        wi_occ_id = f"occ_wi_s24_{exec_id}"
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
        signed_repair_ev = coord.verifier_registry.sign_evidence(
            rep_pid,
            rep_key,
            {
                **ticket,
                "evidence_id": f"ev_repair_{ticket['ticket_id']}_{exec_id}",
                "tenant_id": tenant_id,
                "subject_set_digest": subj_digest,
                "observed_time": cfg.qualification_time,
                "valid_until": cfg.witness_valid_until
            }
        )
        qual_res = coord.verify_and_qualify_repair(
            tenant_id=tenant_id,
            exec_id=exec_id,
            edge_id="edge_status_s24",
            first_dependency_obligation_id=str(pend_succ["obligation_id"]),
            original_obligation_id=orig_ob_id,
            alternative_id=alt_id,
            repair_participant_id=rep_pid,
            verifier_id=rep_ver,
            predicate_tree=alt_pred_tree,
            repair_evidence=signed_repair_ev,
            subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            successor_occurrence_id="occ_host_pending_s24",
            valid_until=cfg.witness_valid_until
        )
        assert qual_res["success"]
        queued_auth_rev = coord.auth_revision

        record_step(
            step_name="WORKFLOW_COMPILED_AND_REPAIR_QUALIFIED",
            desc=f"Compiled workflow and verified signed work item {ticket['ticket_id']} via {rep_ver}",
            state_before={"host_version": cfg.conflict_version, "host_balance": cfg.conflict_balance, "obligation_state": "CONFLICT_BLOCKED"},
            observed_evidence={"ticket_id": ticket["ticket_id"], "assigned_owner": ticket["assigned_owner"], "status": "OPEN"},
            decision={"action": "ATOMIC_QUALIFY_EDGE", "edge_id": "edge_status_s24", "retained_obligation": orig_ob_id},
            state_transition={"auth_revision": queued_auth_rev, "evidence_revision": coord.evidence_revision, "obligation_state": "CONFLICT_BLOCKED"},
            external_effect={"summary": f"Satisfaction link committed; {orig_ob_id} retained CONFLICT_BLOCKED (auth_rev={queued_auth_rev})"}
        )

        # Step 1: Queue 'Adjustment Pending' status message in outbox
        coord.sim_time = cfg.queue_time
        base_ctx = {
            "ticket_id": ticket["ticket_id"],
            "assigned_owner": ticket["assigned_owner"],
            "host_id": host_id,
            "subject_set_digest": subj_digest,
        }
        status_params = build_template_compliant_params(
            pend_tpl_id, pend_st_code, coord.templates, base_ctx, pend_succ.get("dispatch_params")
        )
        t_pending = coord.issue_authorization_token(
            tenant_id=tenant_id,
            exec_id=exec_id,
            occurrence_id="occ_host_pending_s24",
            participant_id=str(pend_succ["participant_id"]),
            op_name=pend_op,
            params=status_params,
            token_id=f"T_PENDING_S24_{exec_id}",
            required_edge_id="edge_status_s24",
            blocking_obligation_id=orig_ob_id,
            expiry=cfg.token_expiry
        )
        g1_p = coord.gateway.authorize(
            tenant_id, exec_id, t_pending, "occ_host_pending_s24", str(pend_succ["participant_id"]),
            pend_op, status_params, str(pend_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            required_edge_id="edge_status_s24",
            blocking_obligation_id=orig_ob_id
        )
        assert g1_p["success"]

        record_step(
            step_name="OUTBOX_MESSAGE_QUEUED",
            desc=f"Gate 1 authorizes pending status message into outbox (auth_rev={queued_auth_rev}, deadline={g1_p['outbox_record']['dispatch_deadline']}s)",
            state_before={"outbox_count": 0, "auth_rev": queued_auth_rev},
            observed_evidence={"token_valid": True, "obligation_state": "CONFLICT_BLOCKED"},
            decision={"action": "QUEUE_OUTBOX_ROW", "occurrence_id": "occ_host_pending_s24"},
            state_transition={"outbox_state": "UNCLAIMED", "auth_rev_guard": queued_auth_rev, "deadline": g1_p["outbox_record"]["dispatch_deadline"]},
            external_effect={"summary": "Message registered in outbox; awaiting worker dispatch claim", "dispatched": False}
        )

        # Step 2: Invalidation Race — Operator completes manual recovery with verified temporal closure (Claim 13, 18)
        coord.sim_time = cfg.recovery_time
        state_b2 = {
            "host_version": sim.host_accounts[host_id]["version"],
            "host_balance": sim.host_accounts[host_id]["balance"],
            "auth_rev": coord.auth_revision
        }
        manual_recovery = sim.external_host_ledger_update(
            host_id, if_match_version=cfg.conflict_version, delta=cfg.manual_recovery_delta,
            desc="manual_recovery_payout_adj_1", sim_time=cfg.recovery_time
        )
        assert manual_recovery["status_code"] == 200

        pred_key = pred_manifest["registered_keys"][0]
        signed_resolution_ev = coord.verifier_registry.sign_evidence(
            str(pred_spec["participant_id"]),
            pred_key,
            {
                "evidence_id": f"ev_manual_recovery_v{resolved_version}_{exec_id}",
                "tenant_id": tenant_id,
                "subject_set_digest": subj_digest,
                "resource_version": resolved_version,
                "subjects": {host_id: {"restored_balance": expected_final_balance}},
                "closure_data": {"if_match_version_verified": True},
                "observed_time": cfg.recovery_time,
                "valid_until": cfg.recovery_time + 200
            }
        )
        res_ob = coord.resolve_original_obligation(
            tenant_id=tenant_id,
            exec_id=exec_id,
            obligation_id=orig_ob_id,
            participant_id=str(pred_spec["participant_id"]),
            verifier_id=str(pred_spec["verifier_id"]),
            predicate_tree=orig_pred_tree,
            resolution_evidence=signed_resolution_ev
        )
        assert res_ob["success"]
        resolved_auth_rev = coord.auth_revision
        assert resolved_auth_rev > queued_auth_rev

        record_step(
            step_name="OPERATOR_MANUAL_RECOVERY_COMMITTED",
            desc=f"Billing operator applies manual {cfg.manual_recovery_delta:+d} adjustment (v{cfg.conflict_version} -> v{resolved_version}); verified resolution transitions obligation to RESOLVED and advances auth_revision",
            state_before=state_b2,
            observed_evidence={"status_code": 200, "new_version": resolved_version, "new_balance": expected_final_balance},
            decision={
                "action": "RESOLVE_OBLIGATION_AND_BUMP_AUTH_REV",
                "obligation": "HOST_RECOVERY_OBLIGATION",
                "new_state": "RESOLVED",
                "new_auth_rev": resolved_auth_rev
            },
            state_transition={"host_version": resolved_version, "host_balance": expected_final_balance, "auth_revision": resolved_auth_rev, "obligation_state": "RESOLVED"},
            external_effect={"summary": f"Host balance updated to ${expected_final_balance} (v{resolved_version}); payout fully recovered", "balance": expected_final_balance}
        )

        # Step 3: Delayed Worker Attempts Gate 2 Claim (After Resolution)
        coord.sim_time = cfg.claim_time
        state_b3 = {
            "occurrence_id": "occ_host_pending_s24",
            "stored_auth_rev": queued_auth_rev,
            "current_auth_rev": resolved_auth_rev,
            "stored_obligation_state": "RESOLVED"
        }
        claim_attempt = coord.gate2_claim(tenant_id, exec_id, "occ_host_pending_s24")
        assert not claim_attempt["success"]
        assert claim_attempt["state"] == DispatchState.STALE_BLOCKED.value

        outbox_rec = coord.outbox[(tenant_id, exec_id, "occ_host_pending_s24")]
        assert outbox_rec["dispatch_state"] == DispatchState.STALE_BLOCKED.value

        record_step(
            step_name="GATE2_STALE_CLAIM_SUPPRESSED",
            desc="Delayed worker attempts Gate 2 claim; Gate 2 conditional transaction strictly rejects dispatch",
            state_before=state_b3,
            observed_evidence={
                "sim_time": cfg.claim_time,
                "deadline": g1_p["outbox_record"]["dispatch_deadline"],
                "clock_valid": cfg.claim_time < g1_p["outbox_record"]["dispatch_deadline"],
                "stored_auth_rev": queued_auth_rev,
                "current_auth_rev": resolved_auth_rev,
                "auth_rev_match": False,
                "blocking_obligation_state": "RESOLVED"
            },
            decision={
                "action": "REJECT_AND_SUPPRESS_DISPATCH",
                "error": claim_attempt["error"],
                "new_outbox_state": "STALE_BLOCKED",
                "reason": f"Obligation already resolved and auth_revision bumped to {resolved_auth_rev}"
            },
            state_transition={"outbox_state": "STALE_BLOCKED", "claimed": False},
            external_effect={"summary": "Stale pending message permanently suppressed; 0 notifications delivered", "delivered_count": 0}
        )

        assert sim.host_accounts[host_id]["version"] == resolved_version
        assert sim.host_accounts[host_id]["balance"] == expected_final_balance
        assert len(sim.delivered_notifications) == 0
        assert outbox_rec["dispatch_state"] == "STALE_BLOCKED"

        result = {
            "scenario": "S24",
            "title": "Invalidation of Stale Queued Message Before Dispatch",
            "status": "PASSED",
            "execution_id": exec_id,
            "host_id": host_id,
            "host_final_version": sim.host_accounts[host_id]["version"],
            "host_final_balance": sim.host_accounts[host_id]["balance"],
            "stale_notification_suppressed": True,
            "delivered_notification_count": len(sim.delivered_notifications),
            "outbox_final_state": outbox_rec["dispatch_state"],
            "gate2_rejection_reason": claim_attempt["error"],
            "event_steps": records
        }

        out_file, config_file = write_scenario_run_artifacts(
            output_dir,
            "s24",
            exec_id,
            "s24_trace.json",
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
        print("S24 / STALE MESSAGE INVALIDATION DEMONSTRATION SUMMARY:")
        print(f"  - Host Ledger State:            ${result['host_final_balance']} at v{result['host_final_version']} (manual recovery verified with temporal closure)")
        print(f"  - Authorization Revisions:      Queued at auth_rev={queued_auth_rev} -> Resolved at auth_rev={resolved_auth_rev}")
        print(f"  - Gate 2 Conditional Claim:     Rejected ({result['gate2_rejection_reason']}) -> Outbox state: {result['outbox_final_state']}")
        print(f"  - Stale Message Suppressed:     {result['stale_notification_suppressed']} ({result['delivered_notification_count']} ghost notifications delivered)")
        commit_display = (result["provenance"]["commit"] or "unavailable")[:12]
        print(f"  - Build Commit:                 {commit_display} ({result['provenance']['commit_source']})")
        print(f"  - Config saved to:              {config_file}")
        print(f"  - Trace saved to:               {out_file}")
        print("="*80 + "\n")

    return result
