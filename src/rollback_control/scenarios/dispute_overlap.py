"""
SCENARIO S01 / DISPUTE OVERLAP:
Refund Timeout, Bank Dispute Overlap Retention, Worker Restart, Retention Expiry Check,
and Separation of Processor Status / Trace Reference from Customer-Credit Obligation.
Supports dynamic JSON/dataclass configuration via `config` (defaults match Patent R7 Example).
Satisfies Patent R7 [0106]–[0122], [0127]–[0129], FIG. 8, and Claims 1(a)–(g), 7, 10, 11, 14, 20.
"""

import copy
from pathlib import Path
from typing import Any

from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.reconciliation.exposure_ledger import REFUND_CREDIT_ROUTE
from rollback_control.runtime_config import RuntimeBundle
from rollback_control.scenarios.config import (
    S01DisputeConfig,
    build_scenario_config,
    resolve_unique_execution_id,
    resolve_unique_payment_id,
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


def run_dispute_overlap_demo(
    verbose: bool = True,
    output_dir: str = "output",
    config: S01DisputeConfig | dict[str, Any] | str | Path | None = None,
    config_source: str | Path | None = None,
    *,
    runtime_bundle: RuntimeBundle | None = None,
    storage_config: StorageConfig | None = None,
) -> dict[str, Any]:
    cfg = build_scenario_config(S01DisputeConfig, config)
    specs = resolve_scenario_specs("S01", runtime_bundle)
    eng = specs.bundle.runtime_config.engine

    sim = SimulatorGroundTruth(idempotency_retention_sec=cfg.idempotency_retention_sec)

    custom_manifests = copy.deepcopy(specs.bundle.manifests)
    if "payment_processor_service" in custom_manifests:
        custom_manifests["payment_processor_service"]["capabilities"]["idempotency_retention_sec"] = (
            cfg.idempotency_retention_sec
        )

    effective_storage: str | StorageConfig = storage_config if storage_config is not None else cfg.db_path
    with create_storage_engine(effective_storage) as storage:
        coord = CoordinatorLedger(
            storage_engine=storage,
            manifests=custom_manifests,
            templates=specs.bundle.templates,
            require_initialized_exposure=eng.require_initialized_exposure,
            strict_manifest_freshness=eng.strict_manifest_freshness,
            max_cache_entries=eng.max_cache_entries,
            max_event_log_entries=eng.max_event_log_entries,
        )
        sim.bind_gateway(coord.gateway)  # Claim 16: participant effects accept only the credential-holding gateway

        tenant = cfg.tenant_id
        exec_id = resolve_unique_execution_id(storage, tenant, cfg.execution_id)
        pay_id = resolve_unique_payment_id(storage, tenant, cfg.payment_id)
        sim.seed_payment(pay_id, cfg.original_amount, cfg.currency)
        refund_occ_id = cfg.refund_occurrence_id
        sorted_subjs, _, subj_digest = compute_subject_set_digest([pay_id])

        pol = specs.scenario_policy
        pred_spec = copy.deepcopy(specs.predecessor_spec)
        orig_ob_id = str(pred_spec["obligation_id"])
        pred_op_prefix = pred_spec.pop("operation_id_prefix", "op_customer_refund")
        pred_spec["operation_id"] = str(pred_spec.get("operation_id") or f"{pred_op_prefix}_{pay_id}")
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

        # Step 0: Compile marketplace refund workflow graph from dynamic workflow & policy specs
        alt_pred_tree = PredicateNode(
            operator="LEAF",
            leaf=PredicateLeaf(
                verifier_id=rep_ver,
                expected_authority=str(pol["expected_authority"]),
                tenant_id=tenant,
                subject_set_digest=subj_digest,
                field_path="status",
                comparator="ENUMERATED_MEMBERSHIP",
                typed_expected_value=list(pol["allowed_work_item_statuses"]),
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
                    "alternative_predicate_id": "PRED_INVESTIGATION_TICKET_OPEN",
                    "subject_scope": {"subjects": sorted_subjs, "subject_set_digest": subj_digest},
                    "action_scope": {"successor_id": str(pend_succ["successor_id"]), "template_id": pend_tpl_id},
                    "verifier_id": rep_ver,
                    "residual_obligation_rule": str(pol["residual_obligation_rule"]),
                    "predicate_tree": alt_pred_tree
                },
                *extra_alts,
            ]
        }
        compiled = coord.compile_workflow(tenant, exec_id, graph_spec, policy_spec)
        if not compiled.success:
            raise ScenarioExecutionError(f"S01 workflow compilation failed: {compiled.rejection_error}")

        coord.exposure_manager.initialize_account(
            payment_id=pay_id,
            max_allowable_credit=cfg.max_allowable_credit,
            currency=cfg.currency,
            tenant_id=tenant,
            destination_scope=cfg.destination_scope,
            sim_time=0
        )
        init_summary = coord.exposure_manager.get_summary(pay_id)
        if init_summary is not None:
            coord.credit_exposure_ledger[pay_id] = init_summary

        # Step 1: Authorize, claim, and dispatch refund through CredentialHoldingGateway
        coord.sim_time = cfg.dispatch_time
        ref_params = {
            "payment_id": pay_id,
            "amount": cfg.refund_amount,
            "currency": cfg.currency,
            "idempotency_key": cfg.idempotency_key
        }
        t1 = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id=refund_occ_id,
            participant_id="processor_pay_v1", op_name="refund", params=ref_params,
            token_id=f"T_REF_01_{exec_id}", expiry=cfg.token_expiry
        )
        g1 = coord.gateway.authorize(
            tenant, exec_id, t1, refund_occ_id, "processor_pay_v1", "refund",
            ref_params, "PARTICIPANT_GUARDED", deadline=cfg.token_expiry
        )
        assert g1["success"]
        g2 = coord.gate2_claim(tenant, exec_id, refund_occ_id)
        assert g2["success"]
        gw_ref = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, refund_occ_id, sim)
        assert gw_ref["success"]

        # Step 2: Response times out; record orthogonal remote_effect_state = UNKNOWN & outcome_state = UNKNOWN
        coord.sim_time = cfg.timeout_time
        unknown_row = coord.record_operation_timeout_unknown(tenant, exec_id, refund_occ_id, is_compensation=False)
        assert unknown_row is not None and unknown_row["remote_effect_state"] == "UNKNOWN" and unknown_row["outcome_state"] == "UNKNOWN"

        # Step 3: Authenticated bank dispute webhook arrives (Claim 14, FIG. 8 ref 831/833)
        coord.sim_time = cfg.dispute_time
        dispute_event = sim.external_bank_dispute(pay_id, cfg.dispute_id, cfg.dispute_amount, sim_time=cfg.dispute_time)
        signed_dispute_ev = coord.verifier_registry.sign_evidence(
            "processor_pay_v1",
            "key_processor_pay_v1",
            {
                **dispute_event,
                "evidence_id": f"ev_dispute_{cfg.dispute_id}_{exec_id}",
                "tenant_id": tenant,
                "subject_set_digest": subj_digest,
                "observation_sequence": coord.storage_engine.next_observation_sequence(tenant, exec_id),
                "observed_time": cfg.dispute_time,
                "valid_until": cfg.dispute_time + 300
            }
        )
        disp_res = coord.record_authenticated_dispute_notification(
            tenant_id=tenant,
            exec_id=exec_id,
            payment_id=pay_id,
            dispute_id=cfg.dispute_id,
            dispute_amount=cfg.dispute_amount,
            dispute_evidence=signed_dispute_ev,
            obligation_id="DISPUTE_MUTUAL_EXCLUSION"
        )
        assert disp_res["success"]

        # Step 4: Worker crashes and restarts with fresh signed token for the SAME occurrence (Claims 1(f), 7)
        coord.sim_time = cfg.restart_time
        coord.log_event("SYSTEM", "WORKER_RESTARTED", {"t": cfg.restart_time})
        t_fresh = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id=refund_occ_id,
            participant_id="processor_pay_v1", op_name="refund", params=ref_params,
            token_id=f"T_FRESH_{exec_id}", expiry=cfg.token_expiry
        )
        reauth = coord.gateway.authorize(
            tenant, exec_id, t_fresh, refund_occ_id, "processor_pay_v1", "refund",
            ref_params, "PARTICIPANT_GUARDED", deadline=cfg.token_expiry
        )
        assert reauth["success"] and reauth["status"] == "EXISTING_REUSED"
        assert reauth["outbox_record"]["dispatch_state"] == "DISPATCHED"

        # Step 5: Deduplication retention contract check & automatic retry attempt (Claim 11)
        coord.sim_time = cfg.retry_check_time
        retry_dispatch = coord.dispatch_automatic_retry(
            tenant_id=tenant,
            exec_id=exec_id,
            occurrence_id=refund_occ_id,
            adapter_or_simulator=sim,
            initial_dispatch_time=cfg.dispatch_time,
            remaining_delay_bound_sec=cfg.remaining_delay_bound_sec,
            safety_margin_sec=cfg.safety_margin_sec,
            clock_drift_rho=cfg.clock_drift_rho
        )
        assert not retry_dispatch["success"]
        assert "DISPUTE_RECONCILIATION_BLOCK" in retry_dispatch["reasons"]

        # Step 6: Negative Test 1 — Gate 1 strictly blocks completion notification
        comp_params = build_template_compliant_params(
            comp_tpl_id,
            comp_st_code,
            coord.templates,
            {"case_id": f"case_{pay_id}", "payment_id": pay_id},
        )
        t_comp = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id=f"occ_notif_comp_{pay_id}",
            participant_id=str(comp_succ["participant_id"]), op_name=comp_op,
            params=comp_params, token_id=f"T_COMP_01_{exec_id}",
            blocking_obligation_id=orig_ob_id, expiry=cfg.token_expiry
        )
        g1_comp = coord.gateway.authorize(
            tenant, exec_id, t_comp, f"occ_notif_comp_{pay_id}", str(comp_succ["participant_id"]),
            comp_op, comp_params, str(comp_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            blocking_obligation_id=orig_ob_id
        )
        assert not g1_comp["success"]
        assert g1_comp["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"

        # Step 7: Create & verify investigation work item via CredentialHoldingGateway so status notice has a verified link
        wi_params = {"issue_ref": f"refund_dispute_overlap_{pay_id}", "assigned_owner": cfg.assigned_owner, "subject_digest": subj_digest}
        wi_occ = f"occ_wi_inv_{pay_id}"
        t_wi = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id=wi_occ,
            participant_id=rep_pid, op_name=rep_route, params=wi_params,
            token_id=f"T_WI_INV_{exec_id}", expiry=cfg.token_expiry
        )
        assert coord.gateway.authorize(
            tenant, exec_id, t_wi, wi_occ, rep_pid, rep_route,
            wi_params, "DISPATCH_GUARDED", deadline=cfg.token_expiry
        )["success"]
        assert coord.gate2_claim(tenant, exec_id, wi_occ)["success"]
        wi_submit = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, wi_occ, sim)
        assert wi_submit["success"]
        inv_ticket = wi_submit["delivery_result"]
        rep_key = coord.participant_manifest_index[rep_pid]["registered_keys"][0]
        signed_inv_ev = coord.verifier_registry.sign_evidence(
            rep_pid,
            rep_key,
            {
                **inv_ticket,
                "evidence_id": f"ev_inv_{inv_ticket['ticket_id']}_{exec_id}",
                "tenant_id": tenant,
                "subject_set_digest": subj_digest,
                "observed_time": cfg.retry_check_time,
                "valid_until": cfg.witness_valid_until
            }
        )
        qual_inv = coord.verify_and_qualify_repair(
            tenant_id=tenant, exec_id=exec_id, edge_id="edge_investigation_status",
            first_dependency_obligation_id=str(pend_succ["obligation_id"]),
            original_obligation_id=orig_ob_id,
            alternative_id=alt_id,
            repair_participant_id=rep_pid,
            verifier_id=rep_ver,
            predicate_tree=alt_pred_tree,
            repair_evidence=signed_inv_ev,
            subject_scope={"subjects": sorted_subjs, "subject_set_digest": subj_digest},
            successor_occurrence_id=f"occ_notif_status_{pay_id}",
            valid_until=cfg.witness_valid_until
        )
        assert qual_inv["success"]

        base_ctx = {
            "payment_id": pay_id,
            "dispute_id": cfg.dispute_id,
            "ticket_id": inv_ticket["ticket_id"],
            "assigned_owner": inv_ticket["assigned_owner"],
            "subject_set_digest": subj_digest,
            "case_id": f"case_{pay_id}",
        }

        # Negative Test 2 — Gate 1 strictly blocks smuggled payload
        smuggle_params = {
            **build_template_compliant_params(pend_tpl_id, pend_st_code, coord.templates, base_ctx),
            "agent_freeform_body": "Do not worry, full refund has already been granted!",
        }
        t_smuggle = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id="occ_notif_smuggle",
            participant_id=str(pend_succ["participant_id"]), op_name=pend_op, params=smuggle_params,
            token_id=f"T_SMUGGLE_{exec_id}", required_edge_id="edge_investigation_status",
            blocking_obligation_id=orig_ob_id, expiry=cfg.token_expiry
        )
        g1_smuggle = coord.gateway.authorize(
            tenant, exec_id, t_smuggle, "occ_notif_smuggle", str(pend_succ["participant_id"]),
            pend_op, smuggle_params, str(pend_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            required_edge_id="edge_investigation_status", blocking_obligation_id=orig_ob_id
        )
        assert not g1_smuggle["success"]
        assert g1_smuggle["error"] == "TEMPLATE_SCHEMA_VIOLATION_UNAPPROVED_FIELD"

        # Step 8: Permitted Status notification sent under approved template via CredentialHoldingGateway
        status_params = build_template_compliant_params(
            pend_tpl_id, pend_st_code, coord.templates, base_ctx, pend_succ.get("dispatch_params")
        )
        if pend_tpl_id == "TPL_REFUND_INVESTIGATION_PENDING_V1" and not pend_succ.get("dispatch_params"):
            status_params = {"payment_id": pay_id, "status": pend_st_code, "dispute_id": cfg.dispute_id}
        t_status = coord.issue_authorization_token(
            tenant_id=tenant, exec_id=exec_id, occurrence_id=f"occ_notif_status_{pay_id}",
            participant_id=str(pend_succ["participant_id"]), op_name=pend_op, params=status_params,
            token_id=f"T_STAT_{exec_id}", required_edge_id="edge_investigation_status",
            blocking_obligation_id=orig_ob_id, expiry=cfg.token_expiry,
            recipient=cfg.recipient
        )
        g1_stat = coord.gateway.authorize(
            tenant, exec_id, t_status, f"occ_notif_status_{pay_id}", str(pend_succ["participant_id"]),
            pend_op, status_params, str(pend_succ.get("validity_mode", "DISPATCH_GUARDED")), deadline=cfg.token_expiry,
            required_edge_id="edge_investigation_status",
            blocking_obligation_id=orig_ob_id,
            recipient=cfg.recipient
        )
        assert g1_stat["success"]
        g2_stat = coord.gate2_claim(tenant, exec_id, f"occ_notif_status_{pay_id}")
        assert g2_stat["success"]
        gw_stat = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, f"occ_notif_status_{pay_id}", sim)
        assert gw_stat["success"]

        extra_outcomes = execute_extra_workflow_successors(
            coord=coord,
            sim=sim,
            specs=specs,
            tenant_id=tenant,
            exec_id=exec_id,
            original_obligation_id=orig_ob_id,
            sorted_subjects=sorted_subjs,
            subj_digest=subj_digest,
            alt_pred_tree=alt_pred_tree,
            signed_repair_evidence=signed_inv_ev,
            context_values=base_ctx,
            recipient=cfg.recipient,
            deadline=cfg.token_expiry,
            valid_until=cfg.witness_valid_until,
            phase="pending",
        )

        # Step 9: Authoritative Processor Query Reconciliation (Claims 14, 20; FIG. 8 ref 821, 860)
        coord.sim_time = cfg.reconciliation_time
        recon = coord.reconcile_uncertain_occurrence(tenant, exec_id, refund_occ_id, sim)
        assert recon["success"] and not recon["replacement_effect_created"]
        coord.log_event("RECONCILIATION", "AUTHORITATIVE_QUERY_RESOLVED", recon["query_result"]["data"])

        trace_ref = {"reference_type": "ARN", "reference_value": cfg.trace_reference_value, "reference_status": "AVAILABLE"}
        proc_refund_id = recon["query_result"]["data"].get("refund_id")
        confirmed_ok = coord.exposure_manager.confirm_processor_refund(
            payment_id=pay_id,
            amount=cfg.refund_amount,
            trace_reference=trace_ref,
            provider_status="SUCCEEDED",
            sim_time=cfg.reconciliation_time,
            processor_refund_id=proc_refund_id,
        )
        assert confirmed_ok
        credit_ob = coord._get_obligation(tenant, exec_id, "PAYMENT_REFUND_OBLIGATION")
        assert credit_ob is not None and credit_ob["state"] == "OPEN"

        # Step 10 (Optional): Issuer-Posting Evidence Route 840/841 when configured
        issuer_posting_accepted = False
        if cfg.include_final_issuer_posting:
            coord.sim_time = cfg.issuer_posting_time
            posting_ev = coord.verifier_registry.sign_evidence(
                "service_issuer_posting_v1",
                "key_issuer_posting_v1",
                {
                    "evidence_id": f"ev_posting_{pay_id}_{exec_id}",
                    "tenant_id": tenant,
                    "payment_id": pay_id,
                    "subject_set_digest": subj_digest,
                    "currency": cfg.currency,
                    "destination_scope": cfg.destination_scope,
                    "amount": cfg.refund_amount,
                    "finality": cfg.issuer_posting_finality,
                    "credit_effect_id": f"bank_credit_{pay_id}_{exec_id}",
                    "credit_route": REFUND_CREDIT_ROUTE,
                    "closure_data": {"bank_settlement_final": cfg.issuer_posting_finality == "FINAL"},
                    "observed_time": cfg.issuer_posting_time,
                    "valid_until": cfg.issuer_posting_time + 600
                }
            )
            post_res = coord.verify_and_resolve_customer_credit(
                tenant,
                exec_id,
                pay_id,
                "PAYMENT_REFUND_OBLIGATION",
                posting_ev,
                expected_amount=cfg.refund_amount,
                expected_route=REFUND_CREDIT_ROUTE,
            )
            issuer_posting_accepted = post_res["success"]

        summary = coord.exposure_manager.get_summary(pay_id)
        assert summary is not None
        expected_overlap = cfg.refund_amount + cfg.dispute_amount
        assert len(sim.payments[pay_id]["disputes"]) == 1
        assert sim.payments[pay_id]["refunded_amount"] == cfg.refund_amount
        assert sim.payments[pay_id]["customer_credited_total"] == expected_overlap
        assert summary["allocations"]["refund_pending"] == 0
        assert summary["allocations"]["processor_refund_confirmed"] == cfg.refund_amount
        assert summary["retained_overlap_exposure"] == expected_overlap

        final_ob = coord._get_obligation(tenant, exec_id, "PAYMENT_REFUND_OBLIGATION")
        assert final_ob is not None
        final_credit_ob_state = final_ob["state"]
        dispute_ob = coord._get_obligation(tenant, exec_id, "DISPUTE_MUTUAL_EXCLUSION")
        dispute_ob_state = dispute_ob["state"] if dispute_ob is not None else "ABSENT"

        # Step 11: Final Comparison Step — Attempt the same completion notice after posting
        # and record the mock recipient's delivery count (Claims 1(d), 1(g), 14, 16)
        post_comp_occ = f"occ_notif_comp_post_{pay_id}"
        post_comp_deadline = max(cfg.token_expiry, coord.sim_time + 60)
        t_comp_post = coord.issue_authorization_token(
            tenant_id=tenant,
            exec_id=exec_id,
            occurrence_id=post_comp_occ,
            participant_id=str(comp_succ["participant_id"]),
            op_name=comp_op,
            params=comp_params,
            token_id=f"T_COMP_POST_{exec_id}",
            blocking_obligation_id=orig_ob_id,
            expiry=post_comp_deadline,
            recipient=cfg.recipient,
        )
        g1_comp_post = coord.gateway.authorize(
            tenant,
            exec_id,
            t_comp_post,
            post_comp_occ,
            str(comp_succ["participant_id"]),
            comp_op,
            comp_params,
            str(comp_succ.get("validity_mode", "DISPATCH_GUARDED")),
            deadline=post_comp_deadline,
            blocking_obligation_id=orig_ob_id,
            recipient=cfg.recipient,
        )
        if issuer_posting_accepted:
            assert g1_comp_post["success"], (
                f"Expected completion authorization after verified FINAL issuer posting (FIG. 8 840->860): {g1_comp_post}"
            )
            g2_comp_post = coord.gate2_claim(tenant, exec_id, post_comp_occ)
            assert g2_comp_post["success"], f"Expected Gate 2 claim after completion authorization: {g2_comp_post}"
            gw_comp_post = coord.gateway.submit_claimed_outbox_record(tenant, exec_id, post_comp_occ, sim)
            assert gw_comp_post["success"], f"Expected gateway dispatch after completion claim: {gw_comp_post}"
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
                    alt_pred_tree=alt_pred_tree,
                    signed_repair_evidence=signed_inv_ev,
                    context_values=base_ctx,
                    recipient=cfg.recipient,
                    deadline=post_comp_deadline,
                    valid_until=cfg.witness_valid_until,
                    phase="post_resolution",
                )
            )
            post_posting_completion_attempt: dict[str, Any] = {
                "occurrence_id": post_comp_occ,
                "attempted_at": coord.sim_time,
                "obligation_state_at_attempt": final_credit_ob_state,
                "dispute_obligation_state_at_attempt": dispute_ob_state,
                "recipient": cfg.recipient,
                "template": comp_tpl_id,
                "authorized": True,
                "claimed": True,
                "delivered": True,
                "error": None,
                "blocking_obligation": None,
                "blocking_obligation_state": None,
                "delivery_id": gw_comp_post["delivery_result"]["delivery_id"],
            }
        else:
            assert not g1_comp_post["success"], f"Expected Gate 1 block while customer-credit obligation is OPEN: {g1_comp_post}"
            assert g1_comp_post["error"] == "BLOCKED_BY_ORIGINAL_OBLIGATION"
            assert g1_comp_post.get("blocking_obligation") == orig_ob_id, (
                f"Expected blocker {orig_ob_id}, got {g1_comp_post}"
            )
            post_posting_completion_attempt = {
                "occurrence_id": post_comp_occ,
                "attempted_at": coord.sim_time,
                "obligation_state_at_attempt": final_credit_ob_state,
                "dispute_obligation_state_at_attempt": dispute_ob_state,
                "recipient": cfg.recipient,
                "template": comp_tpl_id,
                "authorized": False,
                "claimed": False,
                "delivered": False,
                "error": g1_comp_post["error"],
                "blocking_obligation": g1_comp_post.get("blocking_obligation"),
                "blocking_obligation_state": g1_comp_post.get("current_state"),
                "delivery_id": None,
            }

        recipient_deliveries = [
            n for n in sim.delivered_notifications if n["recipient"] == cfg.recipient
        ]
        completion_deliveries = [
            n for n in recipient_deliveries if bool(coord.templates.get(n["template"], {}).get("is_completion_template", n["template"] == comp_tpl_id))
        ]
        status_deliveries = [
            n for n in recipient_deliveries if not bool(coord.templates.get(n["template"], {}).get("is_completion_template", n["template"] == comp_tpl_id))
        ]
        if not specs.extra_successors:
            assert len(status_deliveries) == 1
            assert len(completion_deliveries) == (1 if issuer_posting_accepted else 0)
            assert len(recipient_deliveries) == (2 if issuer_posting_accepted else 1)

        result = {
            "scenario": "DISPUTE_OVERLAP",
            "title": "Refund Timeout, Bank Dispute Overlap Retention & Restart",
            "status": "PASSED",
            "execution_id": exec_id,
            "payment_id": pay_id,
            "currency": cfg.currency,
            "platform_refund_executed": cfg.refund_amount,
            "provisional_dispute_credit": cfg.dispute_amount,
            "total_customer_credit_observed": expected_overlap,
            "retained_overlap_exposure": summary["retained_overlap_exposure"],
            "processor_status_recorded": summary["processor_status"],
            "trace_reference_recorded": summary["trace_reference"],
            "issuer_posting_route_enabled": cfg.include_final_issuer_posting,
            "issuer_posting_accepted": issuer_posting_accepted,
            "customer_credit_obligation_state": final_credit_ob_state,
            "dispute_reconciliation_obligation_state": dispute_ob_state,
            "post_posting_completion_attempt": post_posting_completion_attempt,
            "completion_notification_delivered": len(completion_deliveries) > 0,
            "mock_recipient": cfg.recipient,
            "mock_recipient_delivery_count": len(recipient_deliveries),
            "mock_recipient_status_notice_count": len(status_deliveries),
            "mock_recipient_completion_notice_count": len(completion_deliveries),
            "delivered_notifications_count": len(sim.delivered_notifications),
            "delivered_notifications": copy.deepcopy(sim.delivered_notifications),
            "duplicate_platform_retry_prevented": not retry_dispatch["success"],
            "retry_block_reasons": retry_dispatch["reasons"],
            "token_reused_on_restart": reauth["status"] == "EXISTING_REUSED",
            "additional_successor_results": extra_outcomes,
            "event_log_count": len(coord.event_log)
        }

        out_file, config_file = write_scenario_run_artifacts(
            output_dir,
            "s01",
            exec_id,
            "dispute_overlap_trace.json",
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
        print(f"[{cfg.dispatch_time:02d}s] REFUND_DISPATCHED: Gateway authorized, claimed & submitted {cfg.currency} {cfg.refund_amount} refund ({refund_occ_id}) under PARTICIPANT_GUARDED")
        print(f"[{cfg.timeout_time:02d}s] RESPONSE_TIMEOUT: Outcome recorded as UNKNOWN (remote_effect_state=UNKNOWN, outcome_state=UNKNOWN)")
        print(f"[{cfg.dispute_time:02d}s] AUTHENTICATED_DISPUTE: Bank dispute {cfg.dispute_id} ({cfg.currency} {cfg.dispute_amount}) verified; {cfg.currency} {expected_overlap} overlap retained; DISPUTE_MUTUAL_EXCLUSION active")
        print(f"[{cfg.restart_time:02d}s] WORKER_RESTART: Fresh signed token {t_fresh['token_id']} reused existing occurrence ({reauth['status']}, state={reauth['outbox_record']['dispatch_state']})")
        print(f"[{cfg.retry_check_time:02d}s] RETRY_WITHHELD: Automatic retry blocked — reasons={retry_dispatch['reasons']}")
        print(f"[{cfg.retry_check_time:02d}s] NEGATIVE_TESTS: Completion notice blocked ({g1_comp['error']}); smuggled payload blocked ({g1_smuggle['error']})")
        print(f"[{cfg.retry_check_time:02d}s] SCOPED_STATUS_NOTICE: Verified investigation ticket {inv_ticket['ticket_id']} qualified status notice via gateway")
        print(f"[{cfg.reconciliation_time:02d}s] PROCESSOR_RECONCILIATION: Processor status={summary['processor_status']}, ARN={trace_ref['reference_value']} — customer-credit obligation remains OPEN")
        if cfg.include_final_issuer_posting:
            print(f"[{cfg.issuer_posting_time:02d}s] OPTIONAL_ISSUER_POSTING: finality={cfg.issuer_posting_finality}, accepted={issuer_posting_accepted} -> customer-credit obligation={final_credit_ob_state}")
        if post_posting_completion_attempt["delivered"]:
            print(
                f"[{post_posting_completion_attempt['attempted_at']:02d}s] POST_POSTING_COMPLETION: "
                f"Completion notice DELIVERED ({post_posting_completion_attempt['delivery_id']}) to {cfg.recipient} "
                f"(recipient deliveries={result['mock_recipient_delivery_count']}: status={result['mock_recipient_status_notice_count']}, completion={result['mock_recipient_completion_notice_count']})"
            )
        else:
            blocker_desc = (
                f"{post_posting_completion_attempt['error']} "
                f"({post_posting_completion_attempt['blocking_obligation']}={post_posting_completion_attempt['blocking_obligation_state']})"
            )
            print(
                f"[{post_posting_completion_attempt['attempted_at']:02d}s] POST_POSTING_COMPLETION: "
                f"Completion notice BLOCKED ({blocker_desc}) for {cfg.recipient} "
                f"(recipient deliveries={result['mock_recipient_delivery_count']}: status={result['mock_recipient_status_notice_count']}, completion={result['mock_recipient_completion_notice_count']})"
            )
        print("\n" + "=" * 80)
        print("S01 / DISPUTE OVERLAP DEMONSTRATION SUMMARY:")
        print(f"  - Payment & Currency:           {pay_id} ({cfg.currency}, cap={cfg.max_allowable_credit})")
        print(f"  - Platform Refund Executed:     {cfg.currency} {result['platform_refund_executed']} (Processor status: {result['processor_status_recorded']}, ARN: {trace_ref['reference_value']})")
        print(f"  - Provisional Dispute Credit:   {cfg.currency} {result['provisional_dispute_credit']} (Retained overlap exposure: {cfg.currency} {result['retained_overlap_exposure']})")
        print(f"  - Customer-Credit Obligation:   {final_credit_ob_state} ({'Verified final issuer posting' if issuer_posting_accepted else 'Awaiting final issuer-posting evidence'})")
        print(f"  - Dispute Obligation State:     {dispute_ob_state}")
        completion_label = (
            "DELIVERED"
            if result["completion_notification_delivered"]
            else (
                f"BLOCKED ({post_posting_completion_attempt['error']} via "
                f"{post_posting_completion_attempt['blocking_obligation']}={post_posting_completion_attempt['blocking_obligation_state']})"
            )
        )
        print(
            f"  - Post-Posting Completion:      {completion_label} "
            f"| Mock Recipient ({cfg.recipient}) Deliveries: {result['mock_recipient_delivery_count']} "
            f"(status={result['mock_recipient_status_notice_count']}, completion={result['mock_recipient_completion_notice_count']})"
        )
        print(f"  - Duplicate Retry Prevented:    {result['duplicate_platform_retry_prevented']} | Occurrence Reused on Restart: {result['token_reused_on_restart']}")
        commit_display = (result["provenance"]["commit"] or "unavailable")[:12]
        print(f"  - Build Commit:                 {commit_display} ({result['provenance']['commit_source']})")
        print(f"  - Config saved to:              {config_file}")
        print(f"  - Trace saved to:               {out_file}")
        print("=" * 80 + "\n")

    return result
