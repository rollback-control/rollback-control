"""
SQLite Two-Gate Atomic Transactions (Gate 1 & Gate 2), Outbox Lifecycle,
Durable Verifier Watermarks & Trust Registry Key Revocation Mixin
(Claims 1(f)–(g), 5, 6, 8, 10, 14, 15, 18, 19; [0045], [0047], [0103]–[0104]).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from rollback_control.core.predicates import is_completion_intent
from rollback_control.storage.sqlite_base import refund_obligation_refusal
from rollback_control.storage.sqlite_exposure import SQLiteExposureMixin


class SQLiteGatesMixin(SQLiteExposureMixin):
    # =========================================================================
    # GATE 1 SINGLE ATOMIC TRANSACTION (Claims 1(f), 6, 8, 14, 15, 19; [0103])
    # =========================================================================
    def atomic_gate1_transaction(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str,
        token_revisions: dict[str, int],
        row: dict[str, Any],
        is_notification: bool,
        completion_requested: bool,
        is_financial_refund: bool,
        payment_id: str,
        refund_amount: int,
        params: dict[str, Any],
        sim_time: int,
        key_by_token: bool = False,
        require_initialized_exposure: bool = False,
        token_issuer: str = "COORDINATOR_AUTHORITY",
        require_registered_refund_obligation: bool = False
    ) -> dict[str, Any]:
        """
        Executes ALL Gate 1 validation, token consumption, exposure reservation, and outbox
        creation/lookup inside ONE serializable SQLite BEGIN IMMEDIATE transaction.
        Eliminates TOCTOU races between validation and persistence.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()

                # 1. Authoritative shared registry & per-execution revision check INSIDE transaction (Claims 1(f), 6, 18; P7 fix)
                reg = self._read_registry_state_in_tx()
                exec_row = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                if token_revisions["trust_epoch"] != reg["trust_registry_epoch"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TRUST_REGISTRY_EPOCH_MISMATCH"}
                if token_revisions["auth_revision"] != exec_row["auth_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_AUTH_REVISION_MISMATCH"}
                if token_revisions["evidence_revision"] != exec_row["evidence_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_EVIDENCE_REVISION_MISMATCH"}
                if token_revisions["verifier_revision"] != reg["verifier_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_VERIFIER_REVISION_MISMATCH"}
                if token_revisions["graph_revision"] != exec_row["graph_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_GRAPH_REVISION_MISMATCH"}
                if token_revisions["policy_revision"] != reg["policy_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_POLICY_REVISION_MISMATCH"}
                if token_revisions["manifest_revision"] != reg["manifest_revision"]:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_MANIFEST_REVISION_MISMATCH"}

                # 2. Single-use issuer+token check INSIDE transaction ([0102])
                cur.execute(
                    "SELECT 1 FROM consumed_tokens WHERE issuer = ? AND token_id = ?",
                    (token_issuer, token_id)
                )
                if cur.fetchone() is not None:
                    self._safe_rollback()
                    return {"success": False, "error": "TOKEN_ALREADY_CONSUMED"}

                # 3. Check existing outbox row by unique logical occurrence key (or token key in ablation)
                lookup_occ = token_id if key_by_token else occurrence_id
                cur.execute(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, lookup_occ)
                )
                existing_db = cur.fetchone()
                if existing_db is not None:
                    existing = self._row_to_outbox_dict(existing_db)
                    if existing["request_digest"] == row["request_digest"] and existing["participant_id"] == row["participant_id"]:
                        self.conn.execute(
                            "INSERT INTO consumed_tokens (issuer, token_id, occurrence_id, request_digest, consumed_at) VALUES (?, ?, ?, ?, ?)",
                            (token_issuer, token_id, lookup_occ, row["request_digest"], sim_time)
                        )
                        self.conn.execute("COMMIT")
                        return {"success": True, "outbox_record": existing, "status": "EXISTING_REUSED"}
                    else:
                        self._safe_rollback()
                        return {"success": False, "error": "BINDING_CONFLICT"}

                # 4. Load execution obligations inside transaction
                cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
                obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}

                # 5. Financial credit exposure & dispute reconciliation admission (Claim 14)
                exposure_rev = 1
                if is_financial_refund:
                    # A refund is registered before it is dispatched, so its bank credit always has an owner.
                    refusal = refund_obligation_refusal(obs.values(), payment_id) if require_registered_refund_obligation else None
                    if refusal:
                        self._safe_rollback()
                        return {"success": False, "error": refusal}
                    # Block if ANY dispute reconciliation obligation is unresolved
                    for ob_id, ob in obs.items():
                        is_dispute_ob = (
                            ob.get("obligation_type") == "DISPUTE_RECONCILIATION"
                            or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                        )
                        if is_dispute_ob and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                            self._safe_rollback()
                            return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}

                    # Check & atomically reserve credit exposure cap in the same transaction
                    # Probe 2 & 9 fix: composite multi-tenant key (tenant_id, resource_id, currency, destination_scope)
                    cur.execute(
                        "SELECT * FROM credit_exposure_ledger WHERE tenant_id = ? AND resource_id = ?",
                        (tenant_id, payment_id)
                    )
                    tenant_exp_rows = cur.fetchall()
                    exp_row = None
                    if tenant_exp_rows:
                        req_currency = params.get("currency")
                        req_dest = params.get("destination_scope")
                        matched_rows = list(tenant_exp_rows)
                        if req_currency is not None:
                            matched_rows = [r for r in matched_rows if r["currency"] == req_currency]
                            if not matched_rows:
                                self._safe_rollback()
                                return {"success": False, "error": "CREDIT_EXPOSURE_CURRENCY_MISMATCH"}
                        if req_dest is not None:
                            matched_rows = [r for r in matched_rows if r["destination_scope"] == req_dest]
                            if not matched_rows:
                                self._safe_rollback()
                                return {"success": False, "error": "CREDIT_EXPOSURE_DESTINATION_MISMATCH"}
                        exp_row = matched_rows[0]
                    else:
                        # Check if another tenant owns this resource_id (cross-tenant rejection)
                        cur.execute(
                            "SELECT 1 FROM credit_exposure_ledger WHERE resource_id = ? LIMIT 1",
                            (payment_id,)
                        )
                        if cur.fetchone() is not None:
                            self._safe_rollback()
                            return {"success": False, "error": "CREDIT_EXPOSURE_TENANT_MISMATCH"}
                        # Fail closed when strict exposure mode is enabled OR tenant has initialized exposure tracking
                        if require_initialized_exposure:
                            self._safe_rollback()
                            return {"success": False, "error": "PAYMENT_EXPOSURE_NOT_INITIALIZED"}
                        cur.execute(
                            "SELECT 1 FROM credit_exposure_ledger WHERE tenant_id = ? LIMIT 1",
                            (tenant_id,)
                        )
                        if cur.fetchone() is not None:
                            self._safe_rollback()
                            return {"success": False, "error": "PAYMENT_EXPOSURE_NOT_INITIALIZED"}

                    if exp_row:
                        if exp_row["dispute_reconciliation_open"] or exp_row["shortfall_conflict"]:
                            self._safe_rollback()
                            return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}
                        total_used = (
                            exp_row["refund_pending"]
                            + exp_row["processor_refund_confirmed"]
                            + exp_row["policy_counted_issuer_exposure"]
                        )
                        if total_used + refund_amount > exp_row["max_allowable_credit"]:
                            self._safe_rollback()
                            return {"success": False, "error": "CREDIT_EXPOSURE_CAP_EXCEEDED"}
                        new_pending = exp_row["refund_pending"] + refund_amount
                        new_overlap = new_pending + exp_row["processor_refund_confirmed"] + exp_row["policy_counted_issuer_exposure"]
                        exposure_rev = exp_row["exposure_revision"] + 1
                        self.conn.execute("""
                            UPDATE credit_exposure_ledger
                            SET refund_pending = ?,
                                retained_overlap_exposure = ?,
                                exposure_revision = ?,
                                updated_at = ?
                            WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                        """, (
                            new_pending, new_overlap, exposure_rev, sim_time,
                            exp_row["tenant_id"], exp_row["resource_id"], exp_row["currency"], exp_row["destination_scope"]
                        ))

                # 5b. Evidence-lot admission for separately identified verified effects (Claim 14, [0106]).
                # A payment governed by registered evidence lots can only be refunded against a named lot;
                # the reservation commits or rolls back together with the cap check, token and outbox row.
                if is_financial_refund:
                    lot_id = params.get("evidence_lot_id")
                    cur.execute("SELECT lot_id, subject_scope FROM evidence_lots WHERE tenant_id = ?", (tenant_id,))
                    governed = False
                    for lr in cur.fetchall():
                        sc = json.loads(lr["subject_scope"]) if isinstance(lr["subject_scope"], str) else (lr["subject_scope"] or {})
                        if sc.get("payment_id") == payment_id:
                            governed = True
                            break
                    if governed and not lot_id:
                        self._safe_rollback()
                        return {"success": False, "error": "EVIDENCE_LOT_REQUIRED_FOR_PAYMENT"}
                    if lot_id:
                        ok_lot, lot_reason = self._allocate_lot_in_tx(
                            cur,
                            allocation_id=f"alloc::{tenant_id}::{exec_id}::{occurrence_id}",
                            lot_id=str(lot_id), tenant_id=tenant_id, exec_id=exec_id,
                            obligation_id=b_ob_id_for_lot if (b_ob_id_for_lot := row.get("blocking_obligation_id")) else "CUSTOMER_CREDIT",
                            successor_occurrence_id=occurrence_id,
                            quantity=refund_amount, sim_time=sim_time,
                            required_payment_id=payment_id,
                            required_currency=params.get("currency")
                        )
                        if not ok_lot:
                            self._safe_rollback()
                            return {"success": False, "error": lot_reason.split(":")[0], "details": lot_reason}

                # 6. Notification obligation & satisfaction link verification INSIDE transaction (Claims 1(d), 2, 3, 14)
                req_edge_id = row.get("required_edge_id")
                b_ob_id = row.get("blocking_obligation_id")

                if is_notification:
                    if completion_requested:
                        designated_obs = self._designated_blocking_obligations(b_ob_id)
                        for target_ob in designated_obs:
                            ob_rec = obs.get(target_ob)
                            if not ob_rec:
                                self._safe_rollback()
                                return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": target_ob}
                            if ob_rec["state"] != "RESOLVED":
                                self._safe_rollback()
                                return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": target_ob, "current_state": ob_rec["state"]}
                        if not b_ob_id:
                            for other_id, other_ob in obs.items():
                                if other_ob.get("obligation_type") in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                                    continue
                                if other_ob.get("state") != "RESOLVED":
                                    self._safe_rollback()
                                    return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": other_id, "current_state": other_ob.get("state")}
                    else:
                        # Pending-status notification MUST have a valid, unexpired, occurrence-scoped satisfaction link! (Probe 1 fix)
                        if not req_edge_id:
                            self._safe_rollback()
                            return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK"}
                        cur.execute("""
                            SELECT * FROM edge_satisfaction_links
                            WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                              AND (successor_occurrence_id = ? OR successor_occurrence_id = '*')
                            ORDER BY CASE WHEN successor_occurrence_id = ? THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                        """, (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id))
                        link_row = cur.fetchone()
                        if not link_row:
                            self._safe_rollback()
                            return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                        if link_row["valid_until"] <= sim_time:
                            self._safe_rollback()
                            return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}

                        # Enforce verified field bindings from satisfaction link (Claims 2, 3, [0044])
                        link_ticket = link_row["ticket_id"]
                        link_owner = link_row["assigned_owner"]
                        if "ticket_id" in params and link_ticket and params["ticket_id"] != link_ticket:
                            self._safe_rollback()
                            return {"success": False, "error": "SATISFACTION_LINK_TICKET_MISMATCH"}
                        if "assigned_owner" in params and link_owner and params["assigned_owner"] != link_owner:
                            self._safe_rollback()
                            return {"success": False, "error": "SATISFACTION_LINK_OWNER_MISMATCH"}
                        if "subject_set_digest" in params and link_row["subject_digest"] and params["subject_set_digest"] != link_row["subject_digest"]:
                            self._safe_rollback()
                            return {"success": False, "error": "SATISFACTION_LINK_SUBJECT_MISMATCH"}

                        # P3 fix: enforce durable compiled dependency obligation constraints from compiled_plans (survives restart!)
                        compiled_dep = self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, link_row["obligation_id"])
                        if compiled_dep:
                            if compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                                self._safe_rollback()
                                return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                            rendered_tpl_id = params.get("template_id")
                            if not rendered_tpl_id:
                                try:
                                    rendered_tpl_id = json.loads(row["rendered_bytes"]).get("parameters", {}).get("template_id")
                                except (TypeError, ValueError):
                                    rendered_tpl_id = None
                            if compiled_dep.get("required_template_id") and rendered_tpl_id != compiled_dep["required_template_id"]:
                                self._safe_rollback()
                                return {"success": False, "error": "COMPILED_TEMPLATE_CONSTRAINT_MISMATCH"}
                            status_val = params.get("status_code") or params.get("status")
                            if compiled_dep.get("required_status_code") and status_val != compiled_dep["required_status_code"]:
                                self._safe_rollback()
                                return {"success": False, "error": "COMPILED_STATUS_CODE_CONSTRAINT_MISMATCH"}

                        # Cap deadline to link witness deadline (Claim 8)
                        row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(link_row["valid_until"]))

                        # Original obligation must remain unresolved for pending-status notice ([0044])
                        target_pending_ob = b_ob_id or link_row["original_obligation_id"]
                        if target_pending_ob:
                            pend_ob = obs.get(target_pending_ob)
                            if pend_ob and pend_ob["state"] == "RESOLVED":
                                self._safe_rollback()
                                return {"success": False, "error": "ORIGINAL_OBLIGATION_ALREADY_RESOLVED", "obligation_id": target_pending_ob}
                            row["blocking_obligation_id"] = target_pending_ob

                # 6b. Non-notification successors: enforce occurrence-scoped satisfaction links AND unresolved blocking obligations (Claims 1(d), 1(f); P4 & Probe 1 fix)
                if not is_notification and req_edge_id:
                    cur.execute("""
                        SELECT * FROM edge_satisfaction_links
                        WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                          AND (successor_occurrence_id = ? OR successor_occurrence_id = '*')
                        ORDER BY CASE WHEN successor_occurrence_id = ? THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                    """, (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id))
                    gen_link = cur.fetchone()
                    if not gen_link:
                        self._safe_rollback()
                        return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                    if gen_link["valid_until"] <= sim_time:
                        self._safe_rollback()
                        return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}
                    compiled_dep = self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, gen_link["obligation_id"])
                    if compiled_dep and compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                        self._safe_rollback()
                        return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                    row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(gen_link["valid_until"]))
                    if not row.get("blocking_obligation_id") and gen_link["original_obligation_id"]:
                        row["blocking_obligation_id"] = gen_link["original_obligation_id"]
                elif not is_notification and not is_financial_refund and b_ob_id:
                    # P4 fix: a non-notification successor guarded by an original-effect obligation with no
                    # alternative satisfaction link MUST remain blocked while that obligation is unresolved.
                    ob_rec = obs.get(b_ob_id)
                    if not ob_rec:
                        self._safe_rollback()
                        return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": b_ob_id}
                    if ob_rec["state"] != "RESOLVED":
                        self._safe_rollback()
                        return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": b_ob_id, "current_state": ob_rec["state"]}

                # 7. Insert outbox row + consume single-use token atomically!
                guards = {
                    "auth_rev": exec_row["auth_revision"],
                    "evidence_rev": exec_row["evidence_revision"],
                    "trust_epoch": reg["trust_registry_epoch"],
                    "verifier_rev": reg["verifier_revision"],
                    "graph_rev": exec_row["graph_revision"],
                    "policy_rev": reg["policy_revision"],
                    "manifest_rev": reg["manifest_revision"],
                    "exposure_rev": exposure_rev
                }
                row["guards"] = guards
                row["occurrence_id"] = lookup_occ

                self.conn.execute("""
                    INSERT INTO outbox (
                        tenant_id, execution_id, occurrence_id, token_id, operation,
                        request_digest, rendered_bytes, participant_id, action_key,
                        stable_operation_id, owner_epoch, validity_mode, dispatch_deadline,
                        dispatch_state, remote_effect_state, recovery_state, outcome_state,
                        required_edge_id, blocking_obligation_id,
                        auth_rev, evidence_rev, trust_epoch, verifier_rev,
                        graph_rev, policy_rev, manifest_rev, exposure_rev,
                        claim_generation, retry_count, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    tenant_id, exec_id, lookup_occ, token_id, row["operation"],
                    row["request_digest"], row["rendered_bytes"], row["participant_id"], row["action_key"],
                    row.get("stable_operation_id", f"op_{tenant_id}_{exec_id}_{occurrence_id}"),
                    exec_row["owner_epoch"],
                    row["validity_mode"], row["dispatch_deadline"], row["dispatch_state"],
                    row.get("remote_effect_state", "UNEXECUTED"),
                    row.get("recovery_state", "NONE"),
                    row.get("outcome_state", "UNCLAIMED"),
                    row.get("required_edge_id"), row.get("blocking_obligation_id"),
                    guards["auth_rev"], guards["evidence_rev"], guards["trust_epoch"], guards["verifier_rev"],
                    guards["graph_rev"], guards["policy_rev"], guards["manifest_rev"], guards["exposure_rev"],
                    row.get("claim_generation", 0), 0, sim_time
                ))
                self.conn.execute(
                    "INSERT INTO consumed_tokens (issuer, token_id, occurrence_id, request_digest, consumed_at) VALUES (?, ?, ?, ?, ?)",
                    (token_issuer, token_id, lookup_occ, row["request_digest"], sim_time)
                )
                self.conn.execute("COMMIT")
                return {"success": True, "outbox_record": row, "status": "NEW_CREATED"}
            except Exception:
                self._safe_rollback()
                raise

    # =========================================================================
    # GATE 2 SINGLE CONDITIONAL TRANSACTION (Claims 1(g), 6, 8, 14, 15, 18, 19; [0104])
    # =========================================================================
    def atomic_gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        disable_gate2_guards: bool = False
    ) -> dict[str, Any]:
        """
        Single conditional BEGIN IMMEDIATE transaction that:
        1. Reads the durable outbox row.
        2. Requires UNCLAIMED dispatch_state.
        3. Checks deadline, current authoritative registry & execution revisions, exposure revision,
           satisfaction link expiry, and continuing obligation permission (for both pending & completion notices).
        4. Transitions UNCLAIMED -> CLAIMED (recording checked_at & checked_revisions) OR
           UNCLAIMED -> STALE_BLOCKED on guard failure, all inside ONE atomic transaction.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, occurrence_id)
                )
                db_row = cur.fetchone()
                if not db_row:
                    self._safe_rollback()
                    return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}

                row = self._row_to_outbox_dict(db_row)
                if row["dispatch_state"] != "UNCLAIMED":
                    self._safe_rollback()
                    return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": row["dispatch_state"]}

                reg = self._read_registry_state_in_tx()
                exec_row = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                checked_revs = {
                    "auth_rev": exec_row["auth_revision"],
                    "evidence_rev": exec_row["evidence_revision"],
                    "trust_epoch": reg["trust_registry_epoch"],
                    "verifier_rev": reg["verifier_revision"],
                    "graph_rev": exec_row["graph_revision"],
                    "policy_rev": reg["policy_revision"],
                    "manifest_rev": reg["manifest_revision"]
                }

                def _block_unclaimed(error_code: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
                    upd = self.conn.execute("""
                        UPDATE outbox
                        SET dispatch_state = 'STALE_BLOCKED',
                            checked_at = ?,
                            checked_revisions = ?
                        WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                          AND dispatch_state = 'UNCLAIMED'
                    """, (sim_time, json.dumps(checked_revs, sort_keys=True), tenant_id, exec_id, occurrence_id))
                    if upd.rowcount != 1:
                        self._safe_rollback()
                        return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}
                    # Nothing was transmitted: return every reservation this request holds, in the same
                    # transaction as the block (evidence-lot capacity and payment-level credit cap).
                    self._release_outbox_reservations_in_tx(cur, row, tenant_id, exec_id, occurrence_id, sim_time)
                    self.conn.execute("COMMIT")
                    resp: dict[str, Any] = {"success": False, "error": error_code, "state": "STALE_BLOCKED"}
                    if extra:
                        resp.update(extra)
                    return resp

                if not disable_gate2_guards:
                    # 1. Monotonic clock deadline check (Claims 1(g), 8, 18)
                    if sim_time >= row["dispatch_deadline"]:
                        return _block_unclaimed("DEADLINE_EXPIRED")

                    # 2. Authoritative registry & per-execution revision vector check (Claims 1(g), 6, 18; P7 fix)
                    guards = row["guards"]
                    if (
                        guards["auth_rev"] != exec_row["auth_revision"]
                        or guards["evidence_rev"] != exec_row["evidence_revision"]
                        or guards["trust_epoch"] != reg["trust_registry_epoch"]
                        or guards.get("verifier_rev", 1) != reg["verifier_revision"]
                        or guards.get("graph_rev", 1) != exec_row["graph_revision"]
                        or guards.get("policy_rev", 1) != reg["policy_revision"]
                        or guards.get("manifest_rev", 1) != reg["manifest_revision"]
                    ):
                        return _block_unclaimed("REVISION_GUARD_FAILED", {"stored_guards": guards, "current_guards": checked_revs})

                    # 3. Satisfaction link continuing validity check (Claims 1(g), 18; Probe 1 fix)
                    req_edge_id = row.get("required_edge_id")
                    if req_edge_id:
                        cur.execute("""
                            SELECT * FROM edge_satisfaction_links
                            WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                              AND (successor_occurrence_id = ? OR successor_occurrence_id = '*')
                            ORDER BY CASE WHEN successor_occurrence_id = ? THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                        """, (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id))
                        link_row = cur.fetchone()
                        if not link_row or link_row["valid_until"] <= sim_time:
                            return _block_unclaimed("SATISFACTION_LINK_INVALIDATED")

                    # 4. Continuing obligation & exposure permission check (Claims 1(g), 14, 15, 19)
                    envelope = json.loads(row["rendered_bytes"])
                    stored_params = envelope.get("parameters", {})
                    op_name = row["operation"]
                    cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
                    obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}

                    # 4a. Financial refund exposure & dispute recheck ([0108], Claim 14; Probe 2 fix)
                    if row["participant_id"] == "processor_pay_v1" and op_name == "refund":
                        for ob_id, ob in obs.items():
                            is_disp = ob.get("obligation_type") == "DISPUTE_RECONCILIATION" or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                            if is_disp and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                                return _block_unclaimed("BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")
                        pay_id = stored_params.get("payment_id", "")
                        if pay_id:
                            cur.execute(
                                "SELECT * FROM credit_exposure_ledger WHERE tenant_id = ? AND resource_id = ?",
                                (tenant_id, pay_id)
                            )
                            exp_rows = cur.fetchall()
                            req_cur = stored_params.get("currency")
                            req_dst = stored_params.get("destination_scope")
                            if req_cur is not None:
                                exp_rows = [r for r in exp_rows if r["currency"] == req_cur]
                            if req_dst is not None:
                                exp_rows = [r for r in exp_rows if r["destination_scope"] == req_dst]
                            exp_row = exp_rows[0] if exp_rows else None
                            if exp_row:
                                if exp_row["dispute_reconciliation_open"] or exp_row["shortfall_conflict"]:
                                    return _block_unclaimed("BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")
                                # Other admissions legitimately advance exposure_revision, so identity of the revision is not
                                # the guard. The claim is valid while the payment is still within its cap (this request's own
                                # reservation is part of refund_pending) and no dispute/shortfall flag is open (checked above).
                                if (
                                    exp_row["refund_pending"] + exp_row["processor_refund_confirmed"]
                                    + exp_row["policy_counted_issuer_exposure"] > exp_row["max_allowable_credit"]
                                ):
                                    return _block_unclaimed("CREDIT_EXPOSURE_CAP_EXCEEDED_AT_CLAIM")

                    # 4a'. Evidence-lot allocation must still be reserved against a FINAL non-overallocated lot (Claim 14; Probe 7)
                    lot_ref = stored_params.get("evidence_lot_id") if (row["participant_id"] == "processor_pay_v1" and op_name == "refund") else None
                    if lot_ref:
                        cur.execute("""
                            SELECT a.state AS a_state, a.lot_id AS lot_id, l.state AS l_state, l.amount_minor_units AS cap
                            FROM lot_allocations a
                            JOIN evidence_lots l ON l.lot_id = a.lot_id
                            WHERE a.tenant_id = ? AND a.execution_id = ? AND a.successor_occurrence_id = ?
                        """, (tenant_id, exec_id, occurrence_id))
                        lr = cur.fetchone()
                        if not lr or lr["a_state"] != "RESERVED" or lr["l_state"] != "FINAL":
                            return _block_unclaimed("EVIDENCE_LOT_ALLOCATION_INVALID")
                        cur.execute(
                            "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = ? AND state IN ('RESERVED', 'CONSUMED')",
                            (lr["lot_id"],)
                        )
                        if int(cur.fetchone()["used"]) > int(lr["cap"]):
                            return _block_unclaimed("EVIDENCE_LOT_SHORTFALL_CONFLICT")

                    # 4b. Completion vs pending notification check using stored immutable bytes (fixes I-14!)
                    b_id = row.get("blocking_obligation_id")
                    if bool(envelope.get("template_is_completion")) or is_completion_intent(op_name, stored_params):
                        designated_obs = self._designated_blocking_obligations(b_id)
                        for target_ob in designated_obs:
                            target_rec = obs.get(target_ob)
                            if not target_rec or target_rec["state"] != "RESOLVED":
                                return _block_unclaimed("COMPLETION_INVALIDATED_BEFORE_CLAIM")
                        if not b_id:
                            for other_ob in obs.values():
                                if other_ob.get("obligation_type") in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                                    continue
                                if other_ob.get("state") != "RESOLVED":
                                    return _block_unclaimed("COMPLETION_INVALIDATED_BEFORE_CLAIM")
                    elif b_id and row["participant_id"] == "service_notification_v1":
                        pending_rec = obs.get(b_id)
                        if pending_rec and pending_rec["state"] == "RESOLVED":
                            return _block_unclaimed("OBLIGATION_STATE_CHANGED_STALE_BLOCKED")
                    elif b_id and not req_edge_id and not (row["participant_id"] == "processor_pay_v1" and op_name == "refund"):
                        # P4 fix: non-notification successor guarded by an original-effect obligation without an alternative link
                        blocked_rec = obs.get(b_id)
                        if not blocked_rec or blocked_rec["state"] != "RESOLVED":
                            return _block_unclaimed("BLOCKED_BY_ORIGINAL_OBLIGATION")

                # 5. Conditional compare-and-set transition UNCLAIMED -> CLAIMED inside same transaction
                upd = self.conn.execute("""
                    UPDATE outbox
                    SET dispatch_state = 'CLAIMED',
                        claimed_at = ?,
                        checked_at = ?,
                        checked_revisions = ?,
                        claim_generation = claim_generation + 1
                    WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                      AND dispatch_state = 'UNCLAIMED'
                """, (sim_time, sim_time, json.dumps(checked_revs, sort_keys=True), tenant_id, exec_id, occurrence_id))
                if upd.rowcount != 1:
                    self._safe_rollback()
                    return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}

                cur.execute(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, occurrence_id)
                )
                updated_row = self._row_to_outbox_dict(cur.fetchone())
                self.conn.execute("COMMIT")
                return {"success": True, "outbox_record": updated_row}
            except Exception:
                self._safe_rollback()
                raise

    # =========================================================================
    # OUTBOX HELPERS & STATE UPDATES
    # =========================================================================
    def _release_outbox_reservations_in_tx(
        self,
        cur: sqlite3.Cursor,
        row: dict[str, Any],
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
    ) -> dict[str, Any] | None:
        """
        Releases evidence-lot reservations (`RESERVED -> RELEASED`) and payment-level
        `credit_exposure_ledger.refund_pending` reservations inside an already-open transaction.
        Shared by Gate 2 `_block_unclaimed` and definitive-rejection `atomic_mark_dispatched`.
        Returns the affected payment scope dict when `credit_exposure_ledger` was updated.
        """
        cur.execute(
            """
            UPDATE lot_allocations SET state = 'RELEASED', updated_at = ?
            WHERE tenant_id = ? AND execution_id = ? AND successor_occurrence_id = ? AND state = 'RESERVED'
            """,
            (sim_time, tenant_id, exec_id, occurrence_id),
        )
        if row["participant_id"] != "processor_pay_v1" or row["operation"] != "refund":
            return None
        try:
            blocked_params = json.loads(row["rendered_bytes"]).get("parameters", {})
        except (TypeError, ValueError):
            blocked_params = {}
        b_pay, b_amt = str(blocked_params.get("payment_id", "")), blocked_params.get("amount")
        b_cur = blocked_params.get("currency")
        b_dest = blocked_params.get("destination_scope")
        if not (b_pay and isinstance(b_amt, int) and not isinstance(b_amt, bool) and b_amt > 0):
            return None
        cur.execute(
            "SELECT * FROM credit_exposure_ledger WHERE tenant_id = ? AND resource_id = ?",
            (tenant_id, b_pay),
        )
        xrows = cur.fetchall()
        if b_cur is not None:
            xrows = [r for r in xrows if r["currency"] == b_cur] or xrows
        if b_dest is not None:
            xrows = [r for r in xrows if r["destination_scope"] == b_dest] or xrows
        xr = xrows[0] if xrows else None
        if not xr:
            return None
        new_pending = max(0, xr["refund_pending"] - b_amt)
        cur.execute(
            """
            UPDATE credit_exposure_ledger
            SET refund_pending = ?,
                retained_overlap_exposure = ?,
                exposure_revision = exposure_revision + 1,
                updated_at = ?
            WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
            """,
            (
                new_pending,
                new_pending + xr["processor_refund_confirmed"] + xr["policy_counted_issuer_exposure"],
                sim_time,
                xr["tenant_id"],
                xr["resource_id"],
                xr["currency"],
                xr["destination_scope"],
            ),
        )
        return {
            "tenant_id": xr["tenant_id"],
            "payment_id": xr["resource_id"],
            "currency": xr["currency"],
            "destination_scope": xr["destination_scope"],
        }

    def atomic_mark_dispatched(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        *,
        remote_effect_state: str | None = None,
        outcome_state: str | None = None,
        consume_lot: bool = True,
        release_reservations: bool = False,
    ) -> dict[str, Any]:
        """
        Single atomic BEGIN IMMEDIATE transaction transitioning a CLAIMED/DISPATCHED_PENDING
        outbox row to DISPATCHED while either consuming its reserved evidence-lot allocation
        (`RESERVED -> CONSUMED`) or releasing both its evidence-lot and credit-exposure
        reservations (`RESERVED -> RELEASED` and `refund_pending -= amount`) on definitive
        no-effect rejection.
        """
        with self._tx() as cur:
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                (tenant_id, exec_id, occurrence_id),
            )
            db_row = cur.fetchone()
            if not db_row:
                return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
            row = self._row_to_outbox_dict(db_row)
            if row["dispatch_state"] not in ("CLAIMED", "DISPATCHED_PENDING"):
                return {
                    "success": False,
                    "error": "CANNOT_DISPATCH_UNCLAIMED_ROW",
                    "current_state": row["dispatch_state"],
                }

            upd = cur.execute(
                """
                UPDATE outbox
                SET dispatch_state = 'DISPATCHED',
                    dispatched_at = COALESCE(?, dispatched_at),
                    remote_effect_state = COALESCE(?, remote_effect_state),
                    outcome_state = COALESCE(?, outcome_state)
                WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                  AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING')
                """,
                (sim_time, remote_effect_state, outcome_state, tenant_id, exec_id, occurrence_id),
            )
            if upd.rowcount != 1:
                return {
                    "success": False,
                    "error": "CANNOT_DISPATCH_UNCLAIMED_ROW",
                    "current_state": row["dispatch_state"],
                }

            released_exposure_scope: dict[str, Any] | None = None
            if release_reservations:
                released_exposure_scope = self._release_outbox_reservations_in_tx(
                    cur, row, tenant_id, exec_id, occurrence_id, sim_time
                )
            elif consume_lot:
                cur.execute(
                    """
                    UPDATE lot_allocations SET state = 'CONSUMED', updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ? AND successor_occurrence_id = ? AND state = 'RESERVED'
                    """,
                    (sim_time, tenant_id, exec_id, occurrence_id),
                )

            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                (tenant_id, exec_id, occurrence_id),
            )
            updated_row = self._row_to_outbox_dict(cur.fetchone())
            return {
                "success": True,
                "outbox_record": updated_row,
                "released_exposure_scope": released_exposure_scope,
            }

    @staticmethod
    def _row_to_outbox_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["guards"] = {
            "auth_rev": d.pop("auth_rev"),
            "evidence_rev": d.pop("evidence_rev"),
            "trust_epoch": d.pop("trust_epoch"),
            "verifier_rev": d.pop("verifier_rev", 1),
            "graph_rev": d.pop("graph_rev", 1),
            "policy_rev": d.pop("policy_rev", 1),
            "manifest_rev": d.pop("manifest_rev", 1),
            "exposure_rev": d.pop("exposure_rev", 1),
        }
        return d

    def update_outbox_state(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        new_state: str,
        claimed_at: int | None = None,
        dispatched_at: int | None = None,
        require_unclaimed: bool = False,
        remote_effect_state: str | None = None,
        recovery_state: str | None = None,
        outcome_state: str | None = None,
        increment_retry: bool = False
    ) -> bool:
        with self._lock:
            self._begin_immediate()
            try:
                where_extra = " AND dispatch_state = 'UNCLAIMED'" if require_unclaimed else ""
                retry_expr = "retry_count = retry_count + 1," if increment_retry else ""
                cur = self.conn.execute(f"""
                    UPDATE outbox
                    SET dispatch_state = ?,
                        claimed_at = COALESCE(?, claimed_at),
                        dispatched_at = COALESCE(?, dispatched_at),
                        remote_effect_state = COALESCE(?, remote_effect_state),
                        recovery_state = COALESCE(?, recovery_state),
                        {retry_expr}
                        outcome_state = COALESCE(?, outcome_state)
                    WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?{where_extra}
                """, (
                    new_state, claimed_at, dispatched_at,
                    remote_effect_state, recovery_state, outcome_state,
                    tenant_id, exec_id, occurrence_id
                ))
                updated = cur.rowcount == 1
                self.conn.execute("COMMIT")
                return updated
            except Exception:
                self._safe_rollback()
                raise

    def get_outbox_row(self, tenant_id: str, exec_id: str, occurrence_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                (tenant_id, exec_id, occurrence_id)
            )
            row = cur.fetchone()
            return self._row_to_outbox_dict(row) if row else None

    def get_claimed_outbox_row_for_participant(
        self,
        participant_id: str,
        operation: str | None = None,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        allow_unknown_retry: bool = False
    ) -> dict[str, Any] | None:
        """
        Reads committed CLAIMED/DISPATCHED_PENDING outbox row from SQLite.
        Probe 6 fix (Claims 16, 20): rejects rows whose outcome_state or remote_effect_state
        is UNKNOWN unless explicitly executing an approved idempotent retry (`allow_unknown_retry=True`).
        """
        unknown_guard = "" if allow_unknown_retry else " AND outcome_state != 'UNKNOWN' AND remote_effect_state != 'UNKNOWN'"
        with self._lock:
            cur = self.conn.cursor()
            if tenant_id and exec_id and occurrence_id:
                cur.execute(f"""
                    SELECT * FROM outbox
                    WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                      AND participant_id = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                """, (tenant_id, exec_id, occurrence_id, participant_id))
            elif operation:
                cur.execute(f"""
                    SELECT * FROM outbox
                    WHERE participant_id = ? AND operation = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                """, (participant_id, operation))
            else:
                cur.execute(f"""
                    SELECT * FROM outbox
                    WHERE participant_id = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                """, (participant_id,))
            row = cur.fetchone()
            return self._row_to_outbox_dict(row) if row else None

    def list_outbox_occurrences(self, tenant_id: str, exec_id: str) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            return [self._row_to_outbox_dict(r) for r in cur.fetchall()]

    def is_token_consumed(self, token_id: str, issuer: str | None = None) -> bool:
        with self._lock:
            cur = self.conn.cursor()
            if issuer is not None:
                cur.execute("SELECT 1 FROM consumed_tokens WHERE issuer = ? AND token_id = ?", (issuer, token_id))
            else:
                cur.execute("SELECT 1 FROM consumed_tokens WHERE token_id = ?", (token_id,))
            return cur.fetchone() is not None

    # =========================================================================
    # DURABLE VERIFIER MONOTONIC WATERMARKS (Claim 5, [0047])
    # =========================================================================
    def get_verifier_watermark(self, participant_id: str, subject_key: str) -> tuple[int, int]:
        """Returns (max_observation_seq, max_owner_epoch) durably persisted for (participant_id, subject_key)."""
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT max_observation_seq, max_owner_epoch
                FROM verifier_watermarks
                WHERE participant_id = ? AND subject_key = ?
                """,
                (participant_id, subject_key)
            )
            row = cur.fetchone()
            if not row:
                return 0, 0
            return int(row["max_observation_seq"]), int(row["max_owner_epoch"])

    def advance_verifier_watermark(
        self,
        participant_id: str,
        subject_key: str,
        observation_seq: int | None = None,
        owner_epoch: int | None = None,
        sim_time: int = 0
    ) -> tuple[bool, str]:
        """
        Atomically verifies and advances durable monotonic observation_sequence and owner_epoch
        watermarks inside a single BEGIN IMMEDIATE transaction (Claim 5, [0047]).
        Survives process restarts and eliminates concurrent verifier TOCTOU races.
        """
        if observation_seq is None and owner_epoch is None:
            return True, "UNCHANGED"
        with self._tx() as cur:
            cur.execute(
                """
                SELECT max_observation_seq, max_owner_epoch
                FROM verifier_watermarks
                WHERE participant_id = ? AND subject_key = ?
                """,
                (participant_id, subject_key)
            )
            row = cur.fetchone()
            prev_seq = int(row["max_observation_seq"]) if row else 0
            prev_ep = int(row["max_owner_epoch"]) if row else 0
            if observation_seq is not None and observation_seq < prev_seq:
                return False, f"STALE_OBSERVATION_SEQUENCE: {observation_seq} < {prev_seq}"
            if owner_epoch is not None and owner_epoch < prev_ep:
                return False, f"STALE_EPOCH_FENCE: {owner_epoch} < {prev_ep}"
            new_seq = max(prev_seq, observation_seq) if observation_seq is not None else prev_seq
            new_ep = max(prev_ep, owner_epoch) if owner_epoch is not None else prev_ep
            cur.execute(
                """
                INSERT INTO verifier_watermarks (
                    participant_id, subject_key, max_observation_seq, max_owner_epoch, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(participant_id, subject_key) DO UPDATE SET
                    max_observation_seq = MAX(verifier_watermarks.max_observation_seq, excluded.max_observation_seq),
                    max_owner_epoch = MAX(verifier_watermarks.max_owner_epoch, excluded.max_owner_epoch),
                    updated_at = excluded.updated_at
                """,
                (participant_id, subject_key, new_seq, new_ep, sim_time)
            )
            return True, "ADVANCED"

    # =========================================================================
    # TRUST REGISTRY SIGNING KEY REVOCATION (Claims 6, 18, [0045])
    # =========================================================================
    def is_signing_key_revoked(self, participant_id: str, key_id: str) -> bool:
        """Returns True iff (participant_id, key_id) has been marked REVOKED in trust_keys."""
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                "SELECT status FROM trust_keys WHERE participant_id = ? AND key_id = ?",
                (participant_id, key_id)
            )
            row = cur.fetchone()
            return bool(row is not None and row["status"] == "REVOKED")

    def revoke_signing_key(
        self,
        participant_id: str,
        key_id: str,
        reason: str = "",
        sim_time: int = 0
    ) -> int:
        """
        Atomically marks a participant signing key REVOKED in `trust_keys` AND advances
        `registry_state.trust_registry_epoch` inside one BEGIN IMMEDIATE transaction ([0045], Claims 6, 18).
        Returns the new authoritative trust_registry_epoch.
        """
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO trust_keys (participant_id, key_id, status, revoked_at, reason, updated_at)
                VALUES (?, ?, 'REVOKED', ?, ?, ?)
                ON CONFLICT(participant_id, key_id) DO UPDATE SET
                    status = 'REVOKED',
                    revoked_at = COALESCE(trust_keys.revoked_at, excluded.revoked_at),
                    reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE trust_keys.reason END,
                    updated_at = excluded.updated_at
                """,
                (participant_id, key_id, sim_time, reason, sim_time)
            )
            cur.execute(
                """
                UPDATE registry_state
                SET trust_registry_epoch = trust_registry_epoch + 1,
                    updated_at = ?
                WHERE registry_key = 'GLOBAL'
                """,
                (sim_time,)
            )
            cur.execute("SELECT trust_registry_epoch FROM registry_state WHERE registry_key = 'GLOBAL'")
            row = cur.fetchone()
            return int(row["trust_registry_epoch"]) if row else 1

