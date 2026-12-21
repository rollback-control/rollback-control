"""
SQLite Credit Exposure Ledger, Dispute Estimates & Consumable Evidence Lots Mixin
(Claim 14, [0106]–[0109], [0119]).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from rollback_control.storage.errors import DisputeNoticeRefused
from rollback_control.storage.sqlite_base import (
    CONFIRMED_PROCESSOR_REFUND_STATUSES,
    MANUAL_REVIEW_VERIFIER,
    SQLiteBase,
    acknowledged_follow_up,
    ambiguous_credit_claimants,
    dispute_notice_refusal,
    follow_up_acknowledgement_refusal,
    held_credit_review_id,
    held_credit_review_refusal,
    held_credit_write,
    held_posting_evidence_record,
    is_repeated_dispute,
    issuer_credit_conflict,
    parsed_review,
    saved_dispute_exposure,
    trace_reference_record_refusal,
    trace_reference_refusal,
    unregistered_refund_claimants,
    warn_about_uncounted_disputes,
)


class SQLiteExposureMixin(SQLiteBase):
    # =========================================================================
    # CREDIT EXPOSURE LEDGER & CONSUMABLE EVIDENCE LOTS (Claim 14, [0106]–[0109])
    # =========================================================================
    @staticmethod
    def _row_to_credit_exposure_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["dispute_reconciliation_open"] = bool(d.get("dispute_reconciliation_open", 0))
        d["shortfall_conflict"] = bool(d.get("shortfall_conflict", 0))
        tr = d.get("trace_reference", "")
        d["trace_reference"] = json.loads(tr) if tr else None
        return d

    @staticmethod
    def _select_credit_exposure_in_tx(
        cur: sqlite3.Cursor,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> sqlite3.Row | None:
        clauses = ["resource_id = ?"]
        params: list[Any] = [resource_id]
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if currency is not None:
            clauses.append("currency = ?")
            params.append(currency)
        if destination_scope is not None:
            clauses.append("destination_scope = ?")
            params.append(destination_scope)
        cur.execute(
            f"SELECT * FROM credit_exposure_ledger WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 1",
            params
        )
        return cur.fetchone()

    @staticmethod
    def _select_saved_disputes_in_tx(cur: sqlite3.Cursor, tenant_id: str, payment_id: str) -> list[sqlite3.Row]:
        cur.execute(
            "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = ? AND payment_id = ?", (tenant_id, payment_id)
        )
        return cur.fetchall()

    def _apply_saved_disputes_in_tx(
        self, cur: sqlite3.Cursor, tenant_id: str, payment_id: str, sim_time: int, *, corrected: bool
    ) -> None:
        """
        Blocks every account of the payment and counts all its saved disputes; rows already correct stay untouched.
        Only a notice that corrects a saved dispute may lower the amount, which can include an estimate without a notice.
        """
        disputes = self._select_saved_disputes_in_tx(cur, tenant_id, payment_id)
        cur.execute(
            "SELECT * FROM credit_exposure_ledger WHERE tenant_id = ? AND resource_id = ?", (tenant_id, payment_id)
        )
        for row in cur.fetchall():
            warn_about_uncounted_disputes(disputes, row["currency"], tenant_id, payment_id)
            counted = saved_dispute_exposure(disputes, row["currency"])
            if row["dispute_reconciliation_open"] and not corrected:
                counted = max(counted, int(row["policy_counted_issuer_exposure"]))
            if row["dispute_reconciliation_open"] and int(row["policy_counted_issuer_exposure"]) == counted:
                continue
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET policy_counted_issuer_exposure = ?,
                    dispute_reconciliation_open = 1,
                    retained_overlap_exposure = ?,
                    exposure_revision = exposure_revision + 1,
                    updated_at = ?
                WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """,
                (
                    counted, int(row["refund_pending"]) + int(row["processor_refund_confirmed"]) + counted, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )

    def atomic_allocate_pending_refund(
        self,
        resource_id: str,
        amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> tuple[bool, dict[str, Any] | None]:
        """Single-transaction atomic pending-refund reservation enforcing cap and dispute/shortfall guards."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False, None
        with self._tx() as cur:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if not row:
                return False, None
            if row["dispute_reconciliation_open"] or row["shortfall_conflict"]:
                return False, self._row_to_credit_exposure_dict(row)
            current_total = (
                int(row["refund_pending"])
                + int(row["processor_refund_confirmed"])
                + int(row["policy_counted_issuer_exposure"])
            )
            if current_total + amount > int(row["max_allowable_credit"]):
                return False, self._row_to_credit_exposure_dict(row)
            new_pending = int(row["refund_pending"]) + amount
            new_overlap = (
                new_pending
                + int(row["processor_refund_confirmed"])
                + int(row["policy_counted_issuer_exposure"])
            )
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
                    new_pending, new_overlap, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"],
                currency=row["currency"], destination_scope=row["destination_scope"]
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

    @staticmethod
    def _resolve_processor_refund_id(
        processor_refund_id: str | None,
        trace_reference: dict[str, Any] | None,
    ) -> tuple[bool, str | None]:
        """
        Resolves and validates an optional stable processor refund ID from the explicit
        parameter or from `trace_reference` (`processor_refund_id` / `refund_id`).
        An explicitly provided non-string or blank string is rejected (`(False, None)`).
        """
        if processor_refund_id is not None:
            if not isinstance(processor_refund_id, str) or not processor_refund_id.strip():
                return False, None
            return True, processor_refund_id.strip()
        if isinstance(trace_reference, dict):
            raw = trace_reference.get("processor_refund_id")
            if raw is None:
                raw = trace_reference.get("refund_id")
            if raw is not None:
                if not isinstance(raw, str) or not raw.strip():
                    return False, None
                return True, raw.strip()
        return True, None

    def atomic_record_refund_trace_reference(
        self, link: dict[str, Any], source_evidence: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, bool]:
        """
        Links a processor refund's trace reference (e.g. its ARN) to one refund obligation, in one BEGIN IMMEDIATE
        transaction, after trace_reference_record_refusal() accepted it. Returns (ok, refusal, repeated).
        `link` is described there; the caller has already verified the signed processor evidence.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM processor_refund_confirmations WHERE tenant_id = ? AND processor_refund_id = ?",
                    (link["tenant_id"], link["processor_refund_id"]),
                )
                confirmation = cur.fetchone()
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (link["tenant_id"], link["execution_id"], link["obligation_id"]),
                )
                obligation = cur.fetchone()
                cur.execute(
                    "SELECT * FROM refund_trace_references "
                    "WHERE tenant_id = ? AND reference_type = ? AND reference_value = ?",
                    (link["tenant_id"], link["reference_type"], link["reference_value"]),
                )
                row_for_reference = cur.fetchone()
                cur.execute(
                    "SELECT * FROM refund_trace_references "
                    "WHERE tenant_id = ? AND processor_refund_id = ? AND reference_type = ?",
                    (link["tenant_id"], link["processor_refund_id"], link["reference_type"]),
                )
                row_for_refund = cur.fetchone()
                refusal, repeated = trace_reference_record_refusal(
                    link, confirmation, obligation, row_for_reference, row_for_refund
                )
                if refusal or repeated:
                    self._safe_rollback()
                    return refusal is None, refusal, repeated
                cur.execute(
                    """
                    INSERT INTO refund_trace_references (
                        tenant_id, reference_type, reference_value, processor_refund_id, payment_id,
                        execution_id, obligation_id, occurrence_id, source_evidence, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        link["tenant_id"], link["reference_type"], link["reference_value"],
                        link["processor_refund_id"], link["payment_id"], link["execution_id"],
                        link["obligation_id"], link["occurrence_id"],
                        json.dumps(source_evidence, sort_keys=True, default=str), sim_time,
                    ),
                )
                self.conn.execute("COMMIT")
                return True, None, False
            except Exception:
                self._safe_rollback()
                raise

    def atomic_record_held_credit(
        self, review_key: dict[str, Any], entry: dict[str, Any] | None, sim_time: int
    ) -> tuple[str | None, str, bool]:
        """
        Holds a posting for the refund's review (or, with entry None, opens the review by hand) in one BEGIN
        IMMEDIATE transaction, as held_credit_write() decides. `review_key` holds tenant_id, execution_id,
        obligation_id, payment_id, currency, expected_amount and subject_set_digest. Returns (refusal, state, changed).
        """
        tenant_id = review_key["tenant_id"]
        review_id = held_credit_review_id(tenant_id, review_key["execution_id"], review_key["obligation_id"])
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM held_credit_reviews WHERE tenant_id = ? AND review_id = ?", (tenant_id, review_id)
                )
                review = parsed_review(cur.fetchone())
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, review_key["execution_id"], review_key["obligation_id"]),
                )
                refusal, state, row = held_credit_write(review, review_key, cur.fetchone(), entry)
                if refusal or row is None:
                    self._safe_rollback()
                    return refusal, state, False
                columns = (
                    row["state"], json.dumps(row["postings"], sort_keys=True, default=str),
                    json.dumps(row["follow_up"], sort_keys=True, default=str), row["follow_up_state"],
                )
                if review is None:
                    cur.execute(
                        """
                        INSERT INTO held_credit_reviews (
                            tenant_id, review_id, execution_id, obligation_id, payment_id, currency, expected_amount,
                            state, postings, follow_up, follow_up_state, decision, follow_up_decisions,
                            opened_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', '[]', ?, ?)
                        """,
                        (
                            tenant_id, review_id, review_key["execution_id"], review_key["obligation_id"],
                            review_key["payment_id"], review_key["currency"], review_key["expected_amount"],
                            *columns, sim_time, sim_time,
                        ),
                    )
                else:
                    cur.execute(
                        "UPDATE held_credit_reviews SET state = ?, postings = ?, follow_up = ?, follow_up_state = ?, "
                        "updated_at = ? WHERE tenant_id = ? AND review_id = ?",
                        (*columns, sim_time, tenant_id, review_id),
                    )
                self.conn.execute("COMMIT")
                return None, state, True
            except Exception:
                self._safe_rollback()
                raise

    def get_held_credit_review(self, tenant_id: str, review_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM held_credit_reviews WHERE tenant_id = ? AND review_id = ?", (tenant_id, review_id))
            return parsed_review(cur.fetchone())

    def list_held_credit_reviews(
        self, tenant_id: str | None = None, state: str | None = "OPEN", limit: int = 100
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if state == "OPEN":  # needs a person: an undecided review or unacknowledged follow-up credits
            clauses.append("(state = 'OPEN' OR follow_up_state = 'OPEN')")
        elif state is not None:
            clauses.append("state = ?")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT * FROM held_credit_reviews {where} ORDER BY opened_at, review_id LIMIT ?",
                (*params, int(limit)),
            )
            rows = [parsed_review(row) for row in cur.fetchall()]
        return [row for row in rows if row is not None]

    def atomic_acknowledge_credit_follow_up(self, decision: dict[str, Any], sim_time: int) -> tuple[bool, str | None]:
        """Records a verified acknowledgement of follow-up credits (follow_up_acknowledgement_refusal()) in one
        BEGIN IMMEDIATE transaction. It changes no obligation, evidence or refund total."""
        tenant_id = decision["tenant_id"]
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM held_credit_reviews WHERE tenant_id = ? AND review_id = ?",
                    (tenant_id, decision["review_id"]),
                )
                review = parsed_review(cur.fetchone())
                refusal = follow_up_acknowledgement_refusal(review, decision)
                if refusal or review is None:
                    self._safe_rollback()
                    return False, refusal or "REVIEW_NOT_FOUND"
                cur.execute(
                    "UPDATE held_credit_reviews SET follow_up = ?, follow_up_state = 'DONE', follow_up_decisions = ?, "
                    "updated_at = ? WHERE tenant_id = ? AND review_id = ?",
                    (
                        json.dumps(acknowledged_follow_up(review, decision, sim_time), sort_keys=True, default=str),
                        json.dumps([*review["follow_up_decisions"], decision], sort_keys=True, default=str),
                        sim_time, tenant_id, decision["review_id"],
                    ),
                )
                self.conn.execute("COMMIT")
                return True, None
            except Exception:
                self._safe_rollback()
                raise

    def atomic_decide_held_credit_review(
        self, decision: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, int, int]:
        """
        Applies a verified reviewer decision in one BEGIN IMMEDIATE transaction, after held_credit_review_refusal()
        and, for an approval, issuer_credit_conflict() for every cited posting accepted it. An approval stores the
        cited postings and the decision as evidence and resolves the refund (VERIFIER_MANUAL_CREDIT_REVIEW); a
        rejection only records the decision. Returns (ok, refusal, auth_revision, evidence_revision).
        """
        tenant_id, exec_id, obligation_id = decision["tenant_id"], decision["execution_id"], decision["obligation_id"]
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM held_credit_reviews WHERE tenant_id = ? AND review_id = ?",
                    (tenant_id, decision["review_id"]),
                )
                review = parsed_review(cur.fetchone())
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id),
                )
                obligation = cur.fetchone()
                refusal = held_credit_review_refusal(review, obligation, decision)
                if refusal or review is None:
                    self._safe_rollback()
                    return False, refusal or "REVIEW_NOT_FOUND", 0, 0
                state = "APPROVED" if decision["decision"] == "APPROVE" else "REJECTED"
                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                new_auth_rev, new_ev_rev = int(ex["auth_revision"]), int(ex["evidence_revision"])
                if state == "APPROVED":
                    held = {p["credit_effect_id"]: p for p in review["postings"]}
                    records = [
                        held_posting_evidence_record(review, held[credit], sim_time)
                        for credit in decision["cited_credit_effect_ids"]
                    ]
                    for record in records:
                        cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = ?", (record["evidence_id"],))
                        same_id_row = cur.fetchone()
                        cur.execute(
                            """
                            SELECT tenant_id, execution_id, stable_operation_id, effect_or_outcome, resource_scope
                            FROM effect_evidence WHERE tenant_id = ? AND stable_operation_id = ?
                            """,
                            (tenant_id, record["stable_operation_id"]),
                        )
                        conflict = issuer_credit_conflict(same_id_row, cur.fetchall(), record, exec_id, obligation_id)
                        if conflict:
                            self._safe_rollback()
                            return False, conflict, 0, 0
                    records.append(self._review_decision_record(review, decision, sim_time))
                    for record in records:
                        inserted, _ = self._insert_effect_evidence_in_tx(record, default_observed_time=sim_time)
                        new_ev_rev += 1 if inserted else 0
                    cur.execute(
                        """
                        UPDATE credit_exposure_ledger
                        SET customer_credit_obligation_state = 'RESOLVED', exposure_revision = exposure_revision + 1,
                            updated_at = ?
                        WHERE tenant_id = ? AND resource_id = ? AND currency = ?
                        """,
                        (sim_time, tenant_id, review["payment_id"], review["currency"]),
                    )
                    cur.execute(
                        """
                        UPDATE obligations SET state = 'RESOLVED', resolution_verifier = ?, version = version + 1,
                            updated_at = ?
                        WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?
                        """,
                        (MANUAL_REVIEW_VERIFIER, sim_time, tenant_id, exec_id, obligation_id),
                    )
                    new_auth_rev += 1
                    cur.execute(
                        "UPDATE executions SET auth_revision = ?, evidence_revision = ?, updated_at = ? "
                        "WHERE tenant_id = ? AND execution_id = ?",
                        (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id),
                    )
                cur.execute(
                    "UPDATE held_credit_reviews SET state = ?, decision = ?, decided_at = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND review_id = ?",
                    (
                        state, json.dumps(decision, sort_keys=True, default=str), sim_time, sim_time,
                        tenant_id, decision["review_id"],
                    ),
                )
                self.conn.execute("COMMIT")
                return True, None, new_auth_rev, new_ev_rev
            except Exception:
                self._safe_rollback()
                raise

    @staticmethod
    def _review_decision_record(review: dict[str, Any], decision: dict[str, Any], sim_time: int) -> dict[str, Any]:
        first = decision["approvals"][0]
        return {
            "evidence_id": f"ev_{review['review_id']}",
            "tenant_id": review["tenant_id"],
            "execution_id": review["execution_id"],
            "source_id": "credit_review_v1",
            "stable_operation_id": f"op_{review['review_id']}",
            "request_digest": "",
            "effect_or_outcome": "MANUAL_CREDIT_REVIEW_APPROVED",
            "resource_scope": {"payment_id": review["payment_id"], "obligation_id": review["obligation_id"]},
            "subject_set_digest": "",
            "resource_version": 1,
            "observation_sequence": None,
            "contract_revision": 1,
            "closure_data": {},
            "key_id": first.get("key_id", ""),
            "signature": first.get("signature", ""),
            "admitted": True,
            "valid_until": sim_time,
            "payload": decision,
            "observed_time": sim_time,
        }

    def get_refund_trace_reference(
        self, tenant_id: str, reference_type: str, reference_value: str
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                "SELECT * FROM refund_trace_references WHERE tenant_id = ? AND reference_type = ? AND reference_value = ?",
                (tenant_id, reference_type, reference_value),
            )
            row = cur.fetchone()
        if row is None or (row["tenant_id"], row["reference_type"], row["reference_value"]) != (
            tenant_id, reference_type, reference_value
        ):
            return None
        d = dict(row)
        d["source_evidence"] = json.loads(d["source_evidence"] or "{}")
        return d

    def get_processor_refund_confirmation(
        self,
        tenant_id: str,
        processor_refund_id: str,
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT * FROM processor_refund_confirmations
                WHERE tenant_id = ? AND processor_refund_id = ?
                """,
                (tenant_id, processor_refund_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["confirmed"] = bool(d.get("confirmed", 0))
            tr = d.get("trace_reference", "")
            d["trace_reference"] = json.loads(tr) if tr else None
            return d

    def atomic_confirm_processor_refund(
        self,
        resource_id: str,
        amount: int,
        trace_reference: dict[str, Any] | None = None,
        provider_status: str = "SUCCEEDED",
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
        processor_refund_id: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """
        Single-transaction atomic confirmation of a processor refund without resolving customer credit.
        When a stable `processor_refund_id` is supplied (explicitly or inside `trace_reference`),
        persists the refund receipt durably in `processor_refund_confirmations` and applies the
        pending -> confirmed balance change ONLY on that refund ID's first confirmed transition.
        """
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False, None
        valid_refund_id, resolved_refund_id = self._resolve_processor_refund_id(
            processor_refund_id, trace_reference
        )
        if not valid_refund_id:
            return False, None
        normalized_status = str(provider_status or "").strip().upper()
        with self._tx() as cur:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if not row:
                return False, None
            trace_json = (
                json.dumps(dict(trace_reference), sort_keys=True)
                if trace_reference is not None
                else row["trace_reference"]
            )
            receipt_trace_json = (
                json.dumps(dict(trace_reference), sort_keys=True)
                if trace_reference is not None
                else ""
            )

            existing_receipt: sqlite3.Row | None = None
            if resolved_refund_id is not None:
                cur.execute(
                    """
                    SELECT * FROM processor_refund_confirmations
                    WHERE tenant_id = ? AND processor_refund_id = ?
                    """,
                    (row["tenant_id"], resolved_refund_id),
                )
                existing_receipt = cur.fetchone()
                if existing_receipt is not None:
                    scope_matches = (
                        existing_receipt["resource_id"] == row["resource_id"]
                        and existing_receipt["currency"] == row["currency"]
                        and existing_receipt["destination_scope"] == row["destination_scope"]
                    )
                    if not scope_matches:
                        return False, self._row_to_credit_exposure_dict(row)
                    if bool(existing_receipt["confirmed"]):
                        if normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
                            return False, self._row_to_credit_exposure_dict(row)
                        if int(existing_receipt["amount"]) != amount:
                            return False, self._row_to_credit_exposure_dict(row)
                        if receipt_trace_json and not existing_receipt["trace_reference"]:
                            cur.execute(
                                """
                                UPDATE processor_refund_confirmations
                                SET trace_reference = ?, updated_at = ?
                                WHERE tenant_id = ? AND processor_refund_id = ?
                                """,
                                (receipt_trace_json, sim_time, row["tenant_id"], resolved_refund_id),
                            )
                            if not row["trace_reference"]:
                                cur.execute(
                                    """
                                    UPDATE credit_exposure_ledger
                                    SET trace_reference = ?, updated_at = ?
                                    WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                                    """,
                                    (
                                        receipt_trace_json,
                                        sim_time,
                                        row["tenant_id"],
                                        row["resource_id"],
                                        row["currency"],
                                        row["destination_scope"],
                                    ),
                                )
                                updated = self._select_credit_exposure_in_tx(
                                    cur,
                                    row["resource_id"],
                                    tenant_id=row["tenant_id"],
                                    currency=row["currency"],
                                    destination_scope=row["destination_scope"],
                                )
                                return True, self._row_to_credit_exposure_dict(updated) if updated else None
                        return True, self._row_to_credit_exposure_dict(row)

            if normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
                if resolved_refund_id is not None:
                    effective_receipt_trace = (
                        receipt_trace_json
                        or (existing_receipt["trace_reference"] if existing_receipt is not None else "")
                    )
                    cur.execute(
                        """
                        INSERT INTO processor_refund_confirmations (
                            tenant_id, processor_refund_id, resource_id, currency,
                            destination_scope, amount, provider_status, confirmed,
                            trace_reference, confirmed_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?)
                        ON CONFLICT(tenant_id, processor_refund_id) DO UPDATE SET
                            amount = excluded.amount,
                            provider_status = excluded.provider_status,
                            trace_reference = CASE
                                WHEN excluded.trace_reference != '' THEN excluded.trace_reference
                                ELSE processor_refund_confirmations.trace_reference
                            END,
                            updated_at = excluded.updated_at
                        WHERE processor_refund_confirmations.confirmed = 0
                        """,
                        (
                            row["tenant_id"],
                            resolved_refund_id,
                            row["resource_id"],
                            row["currency"],
                            row["destination_scope"],
                            amount,
                            normalized_status or "UNKNOWN",
                            effective_receipt_trace,
                            sim_time,
                        ),
                    )
                cur.execute(
                    """
                    UPDATE credit_exposure_ledger
                    SET processor_status = ?,
                        trace_reference = ?,
                        exposure_revision = exposure_revision + 1,
                        updated_at = ?
                    WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                    """,
                    (
                        normalized_status or "UNKNOWN", trace_json, sim_time,
                        row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                    )
                )
                updated = self._select_credit_exposure_in_tx(
                    cur, row["resource_id"], tenant_id=row["tenant_id"],
                    currency=row["currency"], destination_scope=row["destination_scope"]
                )
                return False, self._row_to_credit_exposure_dict(updated) if updated else None

            pending = int(row["refund_pending"])
            confirmed = int(row["processor_refund_confirmed"])
            if pending >= amount:
                new_pending = pending - amount
                new_confirmed = confirmed + amount
            else:
                unreserved_delta = amount - pending
                if (pending + confirmed + unreserved_delta) > int(row["max_allowable_credit"]):
                    return False, self._row_to_credit_exposure_dict(row)
                new_pending = 0
                new_confirmed = confirmed + amount

            if resolved_refund_id is not None:
                effective_receipt_trace = (
                    receipt_trace_json
                    or (existing_receipt["trace_reference"] if existing_receipt is not None else "")
                )
                cur.execute(
                    """
                    INSERT INTO processor_refund_confirmations (
                        tenant_id, processor_refund_id, resource_id, currency,
                        destination_scope, amount, provider_status, confirmed,
                        trace_reference, confirmed_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    ON CONFLICT(tenant_id, processor_refund_id) DO UPDATE SET
                        amount = excluded.amount,
                        provider_status = excluded.provider_status,
                        confirmed = 1,
                        trace_reference = CASE
                            WHEN excluded.trace_reference != '' THEN excluded.trace_reference
                            ELSE processor_refund_confirmations.trace_reference
                        END,
                        confirmed_at = excluded.confirmed_at,
                        updated_at = excluded.updated_at
                    WHERE processor_refund_confirmations.confirmed = 0
                    """,
                    (
                        row["tenant_id"],
                        resolved_refund_id,
                        row["resource_id"],
                        row["currency"],
                        row["destination_scope"],
                        amount,
                        normalized_status,
                        effective_receipt_trace,
                        sim_time,
                        sim_time,
                    ),
                )

            new_overlap = new_pending + new_confirmed + int(row["policy_counted_issuer_exposure"])
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET refund_pending = ?,
                    processor_refund_confirmed = ?,
                    processor_status = ?,
                    trace_reference = ?,
                    retained_overlap_exposure = ?,
                    exposure_revision = exposure_revision + 1,
                    updated_at = ?
                WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """,
                (
                    new_pending, new_confirmed, normalized_status, trace_json, new_overlap, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"],
                currency=row["currency"], destination_scope=row["destination_scope"]
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

    def atomic_record_issuer_dispute_overlap(
        self,
        resource_id: str,
        dispute_amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> tuple[bool, dict[str, Any] | None]:
        """Single-transaction atomic update of policy-counted issuer dispute exposure overlap."""
        if isinstance(dispute_amount, bool) or not isinstance(dispute_amount, int) or dispute_amount <= 0:
            return False, None
        with self._tx() as cur:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if not row:
                return False, None
            # An estimate without a notice never hides disputes that were saved from notices.
            saved = saved_dispute_exposure(
                self._select_saved_disputes_in_tx(cur, row["tenant_id"], row["resource_id"]), row["currency"]
            )
            counted = max(dispute_amount, saved)
            total_platform = int(row["refund_pending"]) + int(row["processor_refund_confirmed"])
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET policy_counted_issuer_exposure = ?,
                    dispute_reconciliation_open = 1,
                    retained_overlap_exposure = ?,
                    exposure_revision = exposure_revision + 1,
                    updated_at = ?
                WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """,
                (
                    counted, total_platform + counted, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"],
                currency=row["currency"], destination_scope=row["destination_scope"]
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

    def atomic_record_reversal_or_shortfall(
        self,
        resource_id: str,
        reduced_capacity: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> dict[str, Any] | None:
        """
        Single-transaction atomic capacity reduction / shortfall handler ([0109], Claim 14/18).
        When reduced_capacity falls below active allocated quantity, sets shortfall_conflict = 1
        and atomically advances auth_revision on every execution holding an UNCLAIMED refund outbox
        row for the affected (tenant_id, resource_id).
        """
        with self._tx() as cur:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if not row:
                return None
            new_cap = max(0, int(reduced_capacity))
            allocated = int(row["refund_pending"]) + int(row["processor_refund_confirmed"])
            shortfall = 1 if (allocated > new_cap or bool(row["shortfall_conflict"])) else 0
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET max_allowable_credit = ?,
                    shortfall_conflict = ?,
                    exposure_revision = exposure_revision + 1,
                    updated_at = ?
                WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """,
                (
                    new_cap, shortfall, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )
            if allocated > new_cap:
                cur.execute(
                    """
                    SELECT DISTINCT execution_id, rendered_bytes
                    FROM outbox
                    WHERE tenant_id = ? AND participant_id = 'processor_pay_v1'
                      AND operation = 'refund' AND dispatch_state = 'UNCLAIMED'
                    """,
                    (row["tenant_id"],)
                )
                affected_execs = set()
                for orow in cur.fetchall():
                    try:
                        p = json.loads(orow["rendered_bytes"]).get("parameters", {})
                    except (TypeError, ValueError):
                        p = {}
                    if p.get("payment_id") == row["resource_id"]:
                        affected_execs.add(orow["execution_id"])
                for aff_exec_id in affected_execs:
                    self._ensure_and_read_execution_in_tx(row["tenant_id"], aff_exec_id, sim_time)
                    cur.execute(
                        "UPDATE executions SET auth_revision = auth_revision + 1, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                        (sim_time, row["tenant_id"], aff_exec_id)
                    )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"],
                currency=row["currency"], destination_scope=row["destination_scope"]
            )
            return self._row_to_credit_exposure_dict(updated) if updated else None

    def atomic_mark_issuer_posting_resolved(
        self,
        resource_id: str,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> tuple[bool, dict[str, Any] | None]:
        """Single-transaction atomic transition of credit_exposure_ledger.customer_credit_obligation_state to RESOLVED."""
        with self._tx() as cur:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
            )
            if not row:
                return False, None
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET customer_credit_obligation_state = 'RESOLVED',
                    exposure_revision = exposure_revision + 1,
                    updated_at = ?
                WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """,
                (
                    sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]
                )
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"],
                currency=row["currency"], destination_scope=row["destination_scope"]
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None
    def persist_credit_exposure(
        self,
        resource_id: str,
        currency: str,
        max_allowable_credit: int,
        refund_pending: int,
        processor_refund_confirmed: int,
        retained_overlap_exposure: int,
        sim_time: int,
        tenant_id: str = "tenant_mkt",
        destination_scope: str = "default_customer_dest",
        policy_counted_issuer_exposure: int = 0,
        dispute_reconciliation_open: bool = False,
        shortfall_conflict: bool = False,
        processor_status: str = "NONE",
        trace_reference: dict[str, Any] | None = None,
        customer_credit_obligation_state: str = "OPEN",
        exposure_revision: int = 1
    ):
        with self._lock:
            self._begin_immediate()
            try:
                # Creating the account again may change only its limit: earlier refunds and a dispute block always stay.
                cur = self.conn.cursor()
                existing = self._select_credit_exposure_in_tx(
                    cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope
                )
                disputes = self._select_saved_disputes_in_tx(cur, tenant_id, resource_id)
                warn_about_uncounted_disputes(disputes, currency, tenant_id, resource_id)
                saved = saved_dispute_exposure(disputes, currency)
                if existing is not None:
                    blocked = bool(disputes or existing["dispute_reconciliation_open"])
                    counted = int(existing["policy_counted_issuer_exposure"])
                    retained = int(existing["retained_overlap_exposure"])
                    if blocked:
                        counted = max(counted, saved)
                        retained = int(existing["refund_pending"]) + int(existing["processor_refund_confirmed"]) + counted
                    if (
                        int(existing["max_allowable_credit"]), bool(existing["dispute_reconciliation_open"]),
                        int(existing["policy_counted_issuer_exposure"]), int(existing["retained_overlap_exposure"]),
                    ) != (max_allowable_credit, blocked, counted, retained):
                        cur.execute(
                            """
                            UPDATE credit_exposure_ledger
                            SET max_allowable_credit = ?, dispute_reconciliation_open = ?,
                                policy_counted_issuer_exposure = ?, retained_overlap_exposure = ?,
                                exposure_revision = exposure_revision + 1, updated_at = ?
                            WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                            """,
                            (
                                max_allowable_credit, 1 if blocked else 0, counted, retained, sim_time,
                                existing["tenant_id"], existing["resource_id"], existing["currency"], existing["destination_scope"],
                            ),
                        )
                else:
                    counted, blocked, retained = (
                        policy_counted_issuer_exposure, dispute_reconciliation_open, retained_overlap_exposure
                    )
                    if disputes:
                        counted, blocked = max(counted, saved), True
                        retained = refund_pending + processor_refund_confirmed + counted
                    cur.execute(
                        """
                        INSERT INTO credit_exposure_ledger (
                            resource_id, tenant_id, currency, destination_scope,
                            max_allowable_credit, refund_pending, processor_refund_confirmed,
                            policy_counted_issuer_exposure, retained_overlap_exposure,
                            dispute_reconciliation_open, shortfall_conflict,
                            processor_status, trace_reference, customer_credit_obligation_state,
                            exposure_revision, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            resource_id, tenant_id, currency, destination_scope,
                            max_allowable_credit, refund_pending, processor_refund_confirmed,
                            counted, retained,
                            1 if blocked else 0,
                            1 if shortfall_conflict else 0,
                            processor_status,
                            json.dumps(trace_reference, sort_keys=True) if trace_reference else "",
                            customer_credit_obligation_state,
                            exposure_revision, sim_time,
                        ),
                    )
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def get_credit_exposure(
        self,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            clauses = ["resource_id = ?"]
            params: list[Any] = [resource_id]
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(tenant_id)
            if currency is not None:
                clauses.append("currency = ?")
                params.append(currency)
            if destination_scope is not None:
                clauses.append("destination_scope = ?")
                params.append(destination_scope)
            cur.execute(
                f"SELECT * FROM credit_exposure_ledger WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 1",
                params
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["dispute_reconciliation_open"] = bool(d.get("dispute_reconciliation_open", 0))
            d["shortfall_conflict"] = bool(d.get("shortfall_conflict", 0))
            tr = d.get("trace_reference", "")
            d["trace_reference"] = json.loads(tr) if tr else None
            return d

    def get_dispute_exposure_estimate(self, tenant_id: str, payment_id: str, dispute_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = ? AND payment_id = ? AND dispute_id = ?",
                (tenant_id, payment_id, dispute_id)
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["is_verified_credit_lot"] = bool(d.get("is_verified_credit_lot", 0))
            return d

    def persist_evidence_lot(self, lot: dict[str, Any], sim_time: int):
        """
        Stores or transitions a consumable evidence lot keyed by (tenant, source_authority, source_effect_id, currency) ([0106]).
        P8 + Probe 7 fix: strictly enforces monotonic source_sequence ordering so an older out-of-order observation never
        overwrites a newer lot state or quantity ([0047], [0106]), while in-order updates DO apply corrected `amount_minor_units`.
        When an in-order update transitions a lot to REVERSED OR reduces `amount_minor_units` below active RESERVED+CONSUMED
        allocations ([0109], Claim 14/18), atomically flags `shortfall_conflict` on the bound payment exposure row (if any)
        and advances `auth_revision` on every execution holding a RESERVED allocation against that lot.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                new_seq = int(lot.get("source_sequence", 1))
                new_state = lot.get("state", "FINAL")
                new_amount = int(lot["amount_minor_units"])
                cur.execute(
                    """
                    SELECT lot_id, state, source_sequence, amount_minor_units, subject_scope FROM evidence_lots
                    WHERE tenant_id = ? AND source_authority = ? AND source_effect_id = ? AND currency = ?
                    """,
                    (lot["tenant_id"], lot["source_authority"], lot["source_effect_id"], lot["currency"])
                )
                prev = cur.fetchone()
                self.conn.execute("""
                    INSERT INTO evidence_lots (
                        lot_id, tenant_id, source_authority, source_effect_id, currency,
                        subject_scope, amount_minor_units, source_sequence, evidence_id,
                        state, verification_revision, lot_revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(tenant_id, source_authority, source_effect_id, currency) DO UPDATE SET
                        amount_minor_units=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.amount_minor_units ELSE evidence_lots.amount_minor_units END,
                        state=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.state ELSE evidence_lots.state END,
                        source_sequence=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.source_sequence ELSE evidence_lots.source_sequence END,
                        evidence_id=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.evidence_id ELSE evidence_lots.evidence_id END,
                        verification_revision=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.verification_revision ELSE evidence_lots.verification_revision END,
                        lot_revision=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN evidence_lots.lot_revision + 1 ELSE evidence_lots.lot_revision END,
                        updated_at=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.updated_at ELSE evidence_lots.updated_at END
                """, (
                    lot["lot_id"], lot["tenant_id"], lot["source_authority"], lot["source_effect_id"],
                    lot["currency"], json.dumps(lot.get("subject_scope", {}), sort_keys=True),
                    new_amount, new_seq,
                    lot["evidence_id"], new_state,
                    int(lot.get("verification_revision", 1)), sim_time
                ))
                # Claim 14, 18 / [0109]: check reversal or downward correction below active allocations
                if prev is not None and new_seq >= prev["source_sequence"]:
                    cur.execute(
                        "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = ? AND state IN ('RESERVED', 'CONSUMED')",
                        (prev["lot_id"],)
                    )
                    used = int(cur.fetchone()["used"])
                    became_reversed = (new_state == "REVERSED" and prev["state"] != "REVERSED")
                    reduced_below_allocated = (new_amount < int(prev["amount_minor_units"]) and new_amount < used)
                    if became_reversed or reduced_below_allocated:
                        cur.execute(
                            "SELECT DISTINCT tenant_id, execution_id FROM lot_allocations WHERE lot_id = ? AND state = 'RESERVED'",
                            (prev["lot_id"],)
                        )
                        for aff in cur.fetchall():
                            self._ensure_and_read_execution_in_tx(aff["tenant_id"], aff["execution_id"], sim_time)
                            self.conn.execute(
                                "UPDATE executions SET auth_revision = auth_revision + 1, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                                (sim_time, aff["tenant_id"], aff["execution_id"])
                            )
                        scope_obj = lot.get("subject_scope") or (
                            json.loads(prev["subject_scope"]) if isinstance(prev["subject_scope"], str) else {}
                        )
                        pay_id = scope_obj.get("payment_id") if isinstance(scope_obj, dict) else None
                        if reduced_below_allocated and pay_id:
                            self.conn.execute("""
                                UPDATE credit_exposure_ledger
                                SET shortfall_conflict = 1,
                                    exposure_revision = exposure_revision + 1,
                                    updated_at = ?
                                WHERE tenant_id = ? AND resource_id = ? AND currency = ?
                            """, (sim_time, lot["tenant_id"], pay_id, lot["currency"]))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    @staticmethod
    def _allocate_lot_in_tx(
        cur: sqlite3.Cursor,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int,
        required_payment_id: str | None = None,
        required_currency: str | None = None
    ) -> tuple[bool, str]:
        """Admission rule inside an already-open transaction: SUM(RESERVED + CONSUMED) + quantity <= lot capacity, lot FINAL."""
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            return False, "INVALID_ALLOCATION_QUANTITY"
        cur.execute("SELECT * FROM evidence_lots WHERE lot_id = ? AND tenant_id = ?", (lot_id, tenant_id))
        lot = cur.fetchone()
        if not lot:
            return False, "EVIDENCE_LOT_NOT_FOUND"
        if lot["state"] != "FINAL":
            return False, f"EVIDENCE_LOT_NOT_FINAL: {lot['state']}"
        if required_currency is not None and lot["currency"] != required_currency:
            return False, "EVIDENCE_LOT_CURRENCY_MISMATCH"
        if required_payment_id is not None:
            scope = json.loads(lot["subject_scope"]) if isinstance(lot["subject_scope"], str) else (lot["subject_scope"] or {})
            if scope.get("payment_id") != required_payment_id:
                return False, "EVIDENCE_LOT_SUBJECT_MISMATCH"
        cur.execute("SELECT state FROM lot_allocations WHERE allocation_id = ?", (allocation_id,))
        if cur.fetchone() is not None:
            return False, "ALLOCATION_ALREADY_EXISTS"
        cur.execute(
            "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = ? AND state IN ('RESERVED', 'CONSUMED')",
            (lot_id,)
        )
        used = int(cur.fetchone()["used"])
        if used + quantity > int(lot["amount_minor_units"]):
            return False, "EVIDENCE_LOT_CAPACITY_EXCEEDED"
        cur.execute("""
            INSERT INTO lot_allocations (
                allocation_id, lot_id, tenant_id, execution_id, obligation_id,
                successor_occurrence_id, quantity, state, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'RESERVED', ?, ?)
        """, (allocation_id, lot_id, tenant_id, exec_id, obligation_id, successor_occurrence_id, quantity, sim_time, sim_time))
        cur.execute("UPDATE evidence_lots SET lot_revision = lot_revision + 1, updated_at = ? WHERE lot_id = ?", (sim_time, lot_id))
        return True, "ALLOCATED"

    def atomic_increase_lot_allocation(
        self,
        allocation_id: str,
        delta_quantity: int,
        sim_time: int,
        tenant_id: str | None = None
    ) -> tuple[bool, str]:
        """Transactional admission rule for an INCREASED quantity allocation on an existing RESERVED allocation (Claim 14, [0106])."""
        if isinstance(delta_quantity, bool) or not isinstance(delta_quantity, int) or delta_quantity <= 0:
            return False, "INVALID_ALLOCATION_QUANTITY"
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                if tenant_id is not None:
                    cur.execute(
                        "SELECT * FROM lot_allocations WHERE allocation_id = ? AND tenant_id = ?",
                        (allocation_id, tenant_id)
                    )
                else:
                    cur.execute("SELECT * FROM lot_allocations WHERE allocation_id = ?", (allocation_id,))
                alloc = cur.fetchone()
                if not alloc:
                    self._safe_rollback()
                    return False, "ALLOCATION_NOT_FOUND"
                if alloc["state"] != "RESERVED":
                    self._safe_rollback()
                    return False, f"ALLOCATION_NOT_RESERVED: {alloc['state']}"
                cur.execute("SELECT * FROM evidence_lots WHERE lot_id = ?", (alloc["lot_id"],))
                lot = cur.fetchone()
                if not lot or lot["state"] != "FINAL":
                    self._safe_rollback()
                    return False, "EVIDENCE_LOT_NOT_FINAL"
                cur.execute(
                    "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = ? AND state IN ('RESERVED', 'CONSUMED')",
                    (alloc["lot_id"],)
                )
                used = int(cur.fetchone()["used"])
                if used + delta_quantity > int(lot["amount_minor_units"]):
                    self._safe_rollback()
                    return False, "EVIDENCE_LOT_CAPACITY_EXCEEDED"
                cur.execute(
                    "UPDATE lot_allocations SET quantity = quantity + ?, updated_at = ? WHERE allocation_id = ?",
                    (delta_quantity, sim_time, allocation_id)
                )
                cur.execute(
                    "UPDATE evidence_lots SET lot_revision = lot_revision + 1, updated_at = ? WHERE lot_id = ?",
                    (sim_time, alloc["lot_id"])
                )
                self.conn.execute("COMMIT")
                return True, "ALLOCATION_INCREASED"
            except Exception:
                self._safe_rollback()
                raise

    def atomic_allocate_lot(
        self,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int
    ) -> tuple[bool, str]:
        """Standalone transactional admission for consumable evidence lots (Claim 14, [0106])."""
        with self._lock:
            self._begin_immediate()
            try:
                ok, reason = self._allocate_lot_in_tx(
                    self.conn.cursor(), allocation_id, lot_id, tenant_id, exec_id,
                    obligation_id, successor_occurrence_id, quantity, sim_time
                )
                self.conn.execute("COMMIT" if ok else "ROLLBACK")
                return ok, reason
            except Exception:
                self._safe_rollback()
                raise

    def consume_lot_allocation(self, tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int) -> int:
        """RESERVED -> CONSUMED once the bound request has been dispatched. Returns rows changed."""
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.execute("""
                    UPDATE lot_allocations SET state = 'CONSUMED', updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ? AND successor_occurrence_id = ? AND state = 'RESERVED'
                """, (sim_time, tenant_id, exec_id, occurrence_id))
                self.conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self._safe_rollback()
                raise


    def atomic_record_dispute_notification(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        dispute_id: str,
        dispute_amount: int,
        currency: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int
    ) -> tuple[int, int]:
        """
        Single atomic BEGIN IMMEDIATE transaction persisting:
        1. Authenticated dispute evidence in `effect_evidence` (advancing `evidence_revision`),
        2. Separately typed dispute exposure estimate in `dispute_exposure_estimates`,
        3. `policy_counted_issuer_exposure` & `dispute_reconciliation_open=1` in `credit_exposure_ledger`,
        4. `DISPUTE_RECONCILIATION` obligation in `obligations` (advancing `auth_revision`).

        All saved disputes of the payment are counted together. A notice that repeats a saved dispute (same amount
        and currency) adds no evidence and never reopens the obligation. A notice refused by
        dispute_notice_refusal() raises DisputeNoticeRefused and stores nothing.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                cur.execute(
                    "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = ? AND payment_id = ? AND dispute_id = ?",
                    (tenant_id, payment_id, dispute_id)
                )
                saved_dispute = cur.fetchone()
                repeated = is_repeated_dispute(saved_dispute, dispute_amount, currency)
                cur.execute(
                    "SELECT state, version FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id)
                )
                prev_ob = cur.fetchone()
                if repeated and prev_ob is not None:
                    self._apply_saved_disputes_in_tx(cur, tenant_id, payment_id, sim_time, corrected=False)
                    self.conn.execute("COMMIT")
                    return int(ex["auth_revision"]), int(ex["evidence_revision"])

                cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = ?", (evidence_record["evidence_id"],))
                same_id_row = cur.fetchone()
                saved_proof = None
                if saved_dispute is not None:
                    cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = ?", (saved_dispute["evidence_id"],))
                    saved_proof = cur.fetchone()
                refusal = dispute_notice_refusal(saved_dispute, saved_proof, same_id_row, evidence_record, repeated)
                if refusal:
                    raise DisputeNoticeRefused(refusal)

                ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                    evidence_record,
                    default_observed_time=sim_time,
                )
                new_ev_rev = ex["evidence_revision"] + (1 if ev_inserted else 0)

                # Persist separately typed dispute exposure estimate (never a verified credit lot!)
                self.conn.execute("""
                    INSERT INTO dispute_exposure_estimates (
                        tenant_id, payment_id, dispute_id, amount_minor_units, currency,
                        source_authority, evidence_id, state, is_verified_credit_lot,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'PROCESSOR_DISPUTE_WEBHOOK', ?, 'PROVISIONAL_EXPOSURE_ESTIMATE', 0, ?, ?)
                    ON CONFLICT(tenant_id, payment_id, dispute_id) DO UPDATE SET
                        amount_minor_units=excluded.amount_minor_units,
                        currency=excluded.currency,
                        evidence_id=excluded.evidence_id,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, payment_id, dispute_id, dispute_amount, currency,
                    evidence_record["evidence_id"], sim_time, sim_time
                ))

                self._apply_saved_disputes_in_tx(
                    cur, tenant_id, payment_id, sim_time, corrected=saved_dispute is not None and not repeated
                )

                old_state = prev_ob["state"] if prev_ob else None
                next_ver = (int(prev_ob["version"]) + 1) if prev_ob else 1
                self.conn.execute("""
                    INSERT INTO obligations (
                        tenant_id, execution_id, obligation_id, obligation_type,
                        subject_scope, subject_set_digest, predecessor_id, successor_id,
                        predicate_name, state, resolution_verifier, accepted_alternatives,
                        original_obligation_id, owner_id, version, updated_at
                    ) VALUES (?, ?, ?, 'DISPUTE_RECONCILIATION', ?, ?, '', '', ?, 'ACTIVE', 'VERIFIER_DISPUTE_WEBHOOK', '[]', '', 'COORDINATOR', ?, ?)
                    ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                        state='ACTIVE',
                        subject_scope=excluded.subject_scope,
                        subject_set_digest=excluded.subject_set_digest,
                        version=excluded.version,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, exec_id, obligation_id,
                    json.dumps({"payment_id": payment_id, "dispute_id": dispute_id}, sort_keys=True),
                    subject_set_digest, obligation_id, next_ver, sim_time
                ))
                should_bump = (old_state is None or old_state != "ACTIVE")
                new_auth_rev = ex["auth_revision"] + (1 if should_bump else 0)
                self.conn.execute("""
                    UPDATE executions
                    SET auth_revision = ?, evidence_revision = ?, updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ?
                """, (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id))
                self.conn.execute("COMMIT")
                evidence_record["observation_sequence"] = assigned_ev_seq
                return new_auth_rev, new_ev_rev
            except Exception:
                self._safe_rollback()
                raise

    def atomic_resolve_customer_credit(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        currency: str,
        destination_scope: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int,
        require_unambiguous: bool = False,
        trace_reference: tuple[str, str] | None = None,
    ) -> tuple[bool, str | None, int, int]:
        """
        Single atomic BEGIN IMMEDIATE transaction resolving a CUSTOMER_CREDIT obligation
        after VERIFIER_ISSUER_POSTING_FINAL succeeds (Probe 5 & atomicity fix):
        1. Validates target obligation (if pre-existing) has obligation_type == 'CUSTOMER_CREDIT'
           and matches payment subject_set_digest / payment_id (rejects resolving unrelated obligations!),
           and that this bank credit has not already resolved another obligation. With `require_unambiguous`,
           holds the credit while another refund of the payment is open (AMBIGUOUS_CREDIT_HELD). A posting with
           a `trace_reference` (e.g. its ARN) closes only the refund that reference was recorded for
           (trace_reference_refusal()), and then no other open refund makes it ambiguous.
        2. Inserts append-only issuer-posting evidence (advancing evidence_revision).
        3. Updates credit_exposure_ledger.customer_credit_obligation_state = 'RESOLVED'.
        4. Updates obligations state = 'RESOLVED' (advancing auth_revision).
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id)
                )
                existing_ob = cur.fetchone()
                if existing_ob is not None:
                    if existing_ob["obligation_type"] != "CUSTOMER_CREDIT":
                        self._safe_rollback()
                        return False, "OBLIGATION_TYPE_NOT_CUSTOMER_CREDIT", 0, 0
                    if existing_ob["subject_set_digest"] and existing_ob["subject_set_digest"] != subject_set_digest:
                        self._safe_rollback()
                        return False, "OBLIGATION_SUBJECT_SCOPE_MISMATCH", 0, 0
                trace_matched = False
                if trace_reference is not None:
                    cur.execute(
                        "SELECT * FROM refund_trace_references "
                        "WHERE tenant_id = ? AND reference_type = ? AND reference_value = ?",
                        (tenant_id, *trace_reference),
                    )
                    refusal = trace_reference_refusal(
                        cur.fetchone(), tenant_id, trace_reference, payment_id, exec_id, obligation_id
                    )
                    if refusal:
                        self._safe_rollback()
                        return False, refusal, 0, 0
                    trace_matched = True
                if require_unambiguous and not trace_matched:
                    cur.execute(
                        """
                        SELECT tenant_id, execution_id, obligation_id, obligation_type, subject_set_digest,
                               subject_scope, state
                        FROM obligations
                        WHERE tenant_id = ? AND obligation_type = 'CUSTOMER_CREDIT'
                        """,
                        (tenant_id,),
                    )
                    credit_obligations = cur.fetchall()
                    cur.execute(
                        """
                        SELECT tenant_id, execution_id, participant_id, operation, dispatch_state, rendered_bytes
                        FROM outbox
                        WHERE tenant_id = ? AND participant_id = 'processor_pay_v1' AND operation = 'refund'
                        """,
                        (tenant_id,),
                    )
                    # Another open refund of the payment, or a sent refund registered nowhere, may own the credit.
                    if ambiguous_credit_claimants(
                        credit_obligations, tenant_id, payment_id, subject_set_digest, exec_id, obligation_id
                    ) or unregistered_refund_claimants(
                        cur.fetchall(), credit_obligations, tenant_id, payment_id, subject_set_digest, exec_id
                    ):
                        self._safe_rollback()
                        return False, "AMBIGUOUS_CREDIT_HELD", 0, 0

                cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = ?", (evidence_record["evidence_id"],))
                same_id_row = cur.fetchone()
                cur.execute(
                    """
                    SELECT tenant_id, execution_id, stable_operation_id, effect_or_outcome, resource_scope
                    FROM effect_evidence WHERE tenant_id = ? AND stable_operation_id = ?
                    """,
                    (tenant_id, evidence_record["stable_operation_id"]),
                )
                conflict = issuer_credit_conflict(same_id_row, cur.fetchall(), evidence_record, exec_id, obligation_id)
                if conflict:
                    self._safe_rollback()
                    return False, conflict, 0, 0
                if existing_ob is not None and existing_ob["state"] == "RESOLVED" and same_id_row is None:
                    # Closed already (by its own posting or a reviewer): another credit is not applied to it again.
                    self._safe_rollback()
                    return False, "REFUND_ALREADY_RESOLVED", 0, 0

                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                    evidence_record,
                    default_observed_time=sim_time,
                )
                new_ev_rev = ex["evidence_revision"] + (1 if ev_inserted else 0)

                self.conn.execute("""
                    UPDATE credit_exposure_ledger
                    SET customer_credit_obligation_state = 'RESOLVED',
                        exposure_revision = exposure_revision + 1,
                        updated_at = ?
                    WHERE tenant_id = ? AND resource_id = ? AND currency = ? AND destination_scope = ?
                """, (sim_time, tenant_id, payment_id, currency, destination_scope))

                old_state = existing_ob["state"] if existing_ob else None
                next_ver = (int(existing_ob["version"]) + 1) if existing_ob else 1
                self.conn.execute("""
                    INSERT INTO obligations (
                        tenant_id, execution_id, obligation_id, obligation_type,
                        subject_scope, subject_set_digest, predecessor_id, successor_id,
                        predicate_name, state, resolution_verifier, accepted_alternatives,
                        original_obligation_id, owner_id, version, updated_at
                    ) VALUES (?, ?, ?, 'CUSTOMER_CREDIT', ?, ?, '', '', ?, 'RESOLVED', 'VERIFIER_ISSUER_POSTING_FINAL', '[]', '', 'COORDINATOR', ?, ?)
                    ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                        state='RESOLVED',
                        resolution_verifier='VERIFIER_ISSUER_POSTING_FINAL',
                        version=excluded.version,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, exec_id, obligation_id,
                    json.dumps({"payment_id": payment_id, "destination_scope": destination_scope}, sort_keys=True),
                    subject_set_digest, obligation_id, next_ver, sim_time
                ))
                new_auth_rev = ex["auth_revision"] + (1 if old_state != "RESOLVED" else 0)
                self.conn.execute("""
                    UPDATE executions
                    SET auth_revision = ?, evidence_revision = ?, updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ?
                """, (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id))
                # The refund closed on its own exact posting: a review of earlier held postings has nothing left.
                self.conn.execute(
                    "UPDATE held_credit_reviews SET state = 'CLOSED_BY_POSTING', decided_at = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ? AND state IN ('OPEN', 'REJECTED')",
                    (sim_time, sim_time, tenant_id, exec_id, obligation_id),
                )
                self.conn.execute("COMMIT")
                evidence_record["observation_sequence"] = assigned_ev_seq
                return True, None, new_auth_rev, new_ev_rev
            except Exception:
                self._safe_rollback()
                raise
