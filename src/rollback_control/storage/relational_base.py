"""
Shared Dialect-Aware Relational Persistence Engine for PostgreSQL 15+ and MySQL 8.0+ (InnoDB).

Implements the full `StorageBackend` transactional contract with:
- Deterministic row-locking order (`registry_state` -> `executions` -> `credit_exposure_ledger` ->
  `evidence_lots` -> `outbox`) using `SELECT ... FOR UPDATE` to prevent cross-worker deadlocks.
- Bounded jittered transaction retry on transient serialization/deadlock errors
  (`SQLSTATE 40001`/`40P01` in PostgreSQL; errno `1213`/`1205` in MySQL).
- FK-safe write ordering matching `POSTGRES_DDL` and `MYSQL_DDL`.
- Explicit dialect builders for upsert/insert-ignore statements (zero fragile SQL regex rewriting).
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self

from rollback_control.core.observability import (
    METRIC_STORAGE_BUSY_RETRIES,
    SafeTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    wrap_telemetry,
)
from rollback_control.core.predicates import is_completion_intent
from rollback_control.storage.errors import (
    DisputeNoticeRefused,
    StorageImmutabilityError,
    StorageTransactionConflictError,
)
from rollback_control.storage.sqlite_base import (
    CONFIRMED_PROCESSOR_REFUND_STATUSES,
    CUSTOMER_CREDIT_RESOLUTION_ERROR,
    MANUAL_REVIEW_VERIFIER,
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
    merged_obligation,
    parsed_review,
    refund_obligation_refusal,
    saved_dispute_exposure,
    trace_reference_record_refusal,
    trace_reference_refusal,
    unregistered_refund_claimants,
    warn_about_uncounted_disputes,
)

_REL_LOGGER = logging.getLogger("rollback_control.storage.relational")


def _parse_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value).decode("utf-8")
        return json.loads(raw) if raw else default
    if isinstance(value, str):
        return json.loads(value) if value else default
    return default


def _as_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8")
    return str(value)


def _designated_blocking_obligations(blocking_obligation_id: str | None) -> list[str]:
    if not blocking_obligation_id:
        return ["HOST_RECOVERY_OBLIGATION"]
    parsed = [part.strip() for part in blocking_obligation_id.split(",") if part.strip()]
    return parsed or ["HOST_RECOVERY_OBLIGATION"]


@dataclass(frozen=True)
class SQLDialect:
    """Explicit SQL dialect strategy differentiating PostgreSQL 15+ and MySQL 8.0+ (InnoDB)."""

    name: str  # "postgresql" | "mysql"
    bool_true: Any
    bool_false: Any

    @property
    def is_postgres(self) -> bool:
        return self.name == "postgresql"

    def sql_insert_ignore_registry_state(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO registry_state (
                    registry_key, auth_revision, evidence_revision, trust_registry_epoch,
                    verifier_revision, policy_revision, manifest_revision, graph_revision, owner_epoch, updated_at
                ) VALUES ('GLOBAL', 1, 1, 1, 1, 1, 1, 1, 1, 0)
                ON CONFLICT (registry_key) DO NOTHING
            """
        return """
            INSERT IGNORE INTO registry_state (
                registry_key, auth_revision, evidence_revision, trust_registry_epoch,
                verifier_revision, policy_revision, manifest_revision, graph_revision, owner_epoch, updated_at
            ) VALUES ('GLOBAL', 1, 1, 1, 1, 1, 1, 1, 1, 0)
        """

    def sql_insert_ignore_execution(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO executions (
                    tenant_id, execution_id, policy_version,
                    graph_revision, policy_revision, manifest_revision, verifier_revision,
                    auth_revision, evidence_revision, trust_epoch, owner_epoch,
                    decision, confirmation_status, created_at, updated_at
                ) VALUES (%s, %s, '2026-11-14', 1, %s, %s, %s, 1, 1, %s, 1, 'UNSET', 'UNCONFIRMED', %s, %s)
                ON CONFLICT (tenant_id, execution_id) DO NOTHING
            """
        return """
            INSERT IGNORE INTO executions (
                tenant_id, execution_id, policy_version,
                graph_revision, policy_revision, manifest_revision, verifier_revision,
                auth_revision, evidence_revision, trust_epoch, owner_epoch,
                decision, confirmation_status, created_at, updated_at
            ) VALUES (%s, %s, '2026-11-14', 1, %s, %s, %s, 1, 1, %s, 1, 'UNSET', 'UNCONFIRMED', %s, %s)
        """

    def sql_upsert_execution(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO executions (
                    tenant_id, execution_id, policy_version,
                    graph_revision, policy_revision, manifest_revision, verifier_revision,
                    auth_revision, evidence_revision, trust_epoch, owner_epoch,
                    decision, confirmation_status, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, execution_id) DO UPDATE SET
                    graph_revision = EXCLUDED.graph_revision,
                    policy_revision = EXCLUDED.policy_revision,
                    manifest_revision = EXCLUDED.manifest_revision,
                    verifier_revision = EXCLUDED.verifier_revision,
                    auth_revision = EXCLUDED.auth_revision,
                    evidence_revision = EXCLUDED.evidence_revision,
                    trust_epoch = EXCLUDED.trust_epoch,
                    owner_epoch = EXCLUDED.owner_epoch,
                    decision = CASE WHEN executions.decision IN ('COMMIT', 'ABORT') THEN executions.decision ELSE EXCLUDED.decision END,
                    confirmation_status = EXCLUDED.confirmation_status,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO executions (
                tenant_id, execution_id, policy_version,
                graph_revision, policy_revision, manifest_revision, verifier_revision,
                auth_revision, evidence_revision, trust_epoch, owner_epoch,
                decision, confirmation_status, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                graph_revision = VALUES(graph_revision),
                policy_revision = VALUES(policy_revision),
                manifest_revision = VALUES(manifest_revision),
                verifier_revision = VALUES(verifier_revision),
                auth_revision = VALUES(auth_revision),
                evidence_revision = VALUES(evidence_revision),
                trust_epoch = VALUES(trust_epoch),
                owner_epoch = VALUES(owner_epoch),
                decision = CASE WHEN executions.decision IN ('COMMIT', 'ABORT') THEN executions.decision ELSE VALUES(decision) END,
                confirmation_status = VALUES(confirmation_status),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_compiled_plan(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO compiled_plans (
                    tenant_id, execution_id, graph_revision, policy_revision,
                    manifest_revision, compilation_digest, plan_json, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, execution_id, graph_revision) DO UPDATE SET
                    policy_revision = EXCLUDED.policy_revision,
                    manifest_revision = EXCLUDED.manifest_revision,
                    compilation_digest = EXCLUDED.compilation_digest,
                    plan_json = EXCLUDED.plan_json
            """
        return """
            INSERT INTO compiled_plans (
                tenant_id, execution_id, graph_revision, policy_revision,
                manifest_revision, compilation_digest, plan_json, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                policy_revision = VALUES(policy_revision),
                manifest_revision = VALUES(manifest_revision),
                compilation_digest = VALUES(compilation_digest),
                plan_json = VALUES(plan_json)
        """

    def sql_upsert_obligation(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO obligations (
                    tenant_id, execution_id, obligation_id, obligation_type,
                    subject_scope, subject_set_digest, predecessor_id, successor_id,
                    predicate_name, state, resolution_verifier, accepted_alternatives,
                    original_obligation_id, owner_id, version, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, execution_id, obligation_id) DO UPDATE SET
                    obligation_type = EXCLUDED.obligation_type,
                    state = EXCLUDED.state,
                    subject_scope = EXCLUDED.subject_scope,
                    subject_set_digest = CASE WHEN EXCLUDED.subject_set_digest != '' THEN EXCLUDED.subject_set_digest ELSE obligations.subject_set_digest END,
                    accepted_alternatives = CASE WHEN EXCLUDED.accepted_alternatives::text != '[]' THEN EXCLUDED.accepted_alternatives ELSE obligations.accepted_alternatives END,
                    original_obligation_id = CASE WHEN EXCLUDED.original_obligation_id != '' THEN EXCLUDED.original_obligation_id ELSE obligations.original_obligation_id END,
                    version = EXCLUDED.version,
                    owner_id = EXCLUDED.owner_id,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO obligations (
                tenant_id, execution_id, obligation_id, obligation_type,
                subject_scope, subject_set_digest, predecessor_id, successor_id,
                predicate_name, state, resolution_verifier, accepted_alternatives,
                original_obligation_id, owner_id, version, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                obligation_type = VALUES(obligation_type),
                state = VALUES(state),
                subject_scope = VALUES(subject_scope),
                subject_set_digest = CASE WHEN VALUES(subject_set_digest) != '' THEN VALUES(subject_set_digest) ELSE obligations.subject_set_digest END,
                accepted_alternatives = CASE WHEN JSON_LENGTH(VALUES(accepted_alternatives)) > 0 THEN VALUES(accepted_alternatives) ELSE obligations.accepted_alternatives END,
                original_obligation_id = CASE WHEN VALUES(original_obligation_id) != '' THEN VALUES(original_obligation_id) ELSE obligations.original_obligation_id END,
                version = VALUES(version),
                owner_id = VALUES(owner_id),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_edge_satisfaction_link(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO edge_satisfaction_links (
                    tenant_id, execution_id, successor_occurrence_id, edge_id,
                    obligation_id, alternative_id, original_obligation_id,
                    subject_digest, subject_scope, repair_operation_id,
                    evidence_ids, ticket_id, assigned_owner,
                    verification_revision, valid_until, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, execution_id, successor_occurrence_id, edge_id) DO UPDATE SET
                    obligation_id = EXCLUDED.obligation_id,
                    alternative_id = EXCLUDED.alternative_id,
                    subject_digest = EXCLUDED.subject_digest,
                    subject_scope = EXCLUDED.subject_scope,
                    repair_operation_id = EXCLUDED.repair_operation_id,
                    evidence_ids = EXCLUDED.evidence_ids,
                    ticket_id = EXCLUDED.ticket_id,
                    assigned_owner = EXCLUDED.assigned_owner,
                    verification_revision = EXCLUDED.verification_revision,
                    valid_until = EXCLUDED.valid_until
            """
        return """
            INSERT INTO edge_satisfaction_links (
                tenant_id, execution_id, successor_occurrence_id, edge_id,
                obligation_id, alternative_id, original_obligation_id,
                subject_digest, subject_scope, repair_operation_id,
                evidence_ids, ticket_id, assigned_owner,
                verification_revision, valid_until, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                obligation_id = VALUES(obligation_id),
                alternative_id = VALUES(alternative_id),
                subject_digest = VALUES(subject_digest),
                subject_scope = VALUES(subject_scope),
                repair_operation_id = VALUES(repair_operation_id),
                evidence_ids = VALUES(evidence_ids),
                ticket_id = VALUES(ticket_id),
                assigned_owner = VALUES(assigned_owner),
                verification_revision = VALUES(verification_revision),
                valid_until = VALUES(valid_until)
        """

    def sql_upsert_retained_obligation(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO obligations (
                    tenant_id, execution_id, obligation_id, obligation_type,
                    subject_scope, subject_set_digest, predecessor_id, successor_id,
                    predicate_name, state, resolution_verifier, accepted_alternatives,
                    owner_id, version, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, execution_id, obligation_id) DO UPDATE SET
                    state = EXCLUDED.state,
                    owner_id = EXCLUDED.owner_id,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO obligations (
                tenant_id, execution_id, obligation_id, obligation_type,
                subject_scope, subject_set_digest, predecessor_id, successor_id,
                predicate_name, state, resolution_verifier, accepted_alternatives,
                owner_id, version, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                state = VALUES(state),
                owner_id = VALUES(owner_id),
                updated_at = VALUES(updated_at)
        """

    def sql_insert_ignore_inverse_plan(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO inverse_plans (
                    plan_id, tenant_id, execution_id, stable_operation_id,
                    participant_id, resource_id, prestate_version, prestate_values,
                    operation_semantics, forward_request_digest, inverse_template,
                    plan_digest, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (plan_id) DO NOTHING
            """
        return """
            INSERT IGNORE INTO inverse_plans (
                plan_id, tenant_id, execution_id, stable_operation_id,
                participant_id, resource_id, prestate_version, prestate_values,
                operation_semantics, forward_request_digest, inverse_template,
                plan_digest, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """

    def sql_upsert_refund_confirmation(self, *, confirmed: bool) -> str:
        c_lit = "TRUE" if (confirmed and self.is_postgres) else ("FALSE" if self.is_postgres else ("1" if confirmed else "0"))
        zero_lit = "FALSE" if self.is_postgres else "0"
        if confirmed:
            if self.is_postgres:
                return f"""
                    INSERT INTO processor_refund_confirmations (
                        tenant_id, processor_refund_id, resource_id, currency,
                        destination_scope, amount, provider_status, confirmed,
                        trace_reference, confirmed_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, {c_lit}, %s, %s, %s)
                    ON CONFLICT (tenant_id, processor_refund_id) DO UPDATE SET
                        amount = EXCLUDED.amount,
                        provider_status = EXCLUDED.provider_status,
                        confirmed = {c_lit},
                        trace_reference = COALESCE(EXCLUDED.trace_reference, processor_refund_confirmations.trace_reference),
                        confirmed_at = EXCLUDED.confirmed_at,
                        updated_at = EXCLUDED.updated_at
                    WHERE processor_refund_confirmations.confirmed = {zero_lit}
                """
            return f"""
                INSERT INTO processor_refund_confirmations (
                    tenant_id, processor_refund_id, resource_id, currency,
                    destination_scope, amount, provider_status, confirmed,
                    trace_reference, confirmed_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, {c_lit}, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    amount = CASE WHEN confirmed = 0 THEN VALUES(amount) ELSE amount END,
                    provider_status = CASE WHEN confirmed = 0 THEN VALUES(provider_status) ELSE provider_status END,
                    trace_reference = CASE WHEN confirmed = 0 THEN COALESCE(VALUES(trace_reference), trace_reference) ELSE trace_reference END,
                    confirmed_at = CASE WHEN confirmed = 0 THEN VALUES(confirmed_at) ELSE confirmed_at END,
                    updated_at = CASE WHEN confirmed = 0 THEN VALUES(updated_at) ELSE updated_at END,
                    confirmed = 1
            """
        if self.is_postgres:
            return f"""
                INSERT INTO processor_refund_confirmations (
                    tenant_id, processor_refund_id, resource_id, currency,
                    destination_scope, amount, provider_status, confirmed,
                    trace_reference, confirmed_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, {c_lit}, %s, NULL, %s)
                ON CONFLICT (tenant_id, processor_refund_id) DO UPDATE SET
                    amount = EXCLUDED.amount,
                    provider_status = EXCLUDED.provider_status,
                    trace_reference = COALESCE(EXCLUDED.trace_reference, processor_refund_confirmations.trace_reference),
                    updated_at = EXCLUDED.updated_at
                WHERE processor_refund_confirmations.confirmed = {zero_lit}
            """
        return f"""
            INSERT INTO processor_refund_confirmations (
                tenant_id, processor_refund_id, resource_id, currency,
                destination_scope, amount, provider_status, confirmed,
                trace_reference, confirmed_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, {c_lit}, %s, NULL, %s)
            ON DUPLICATE KEY UPDATE
                amount = CASE WHEN confirmed = 0 THEN VALUES(amount) ELSE amount END,
                provider_status = CASE WHEN confirmed = 0 THEN VALUES(provider_status) ELSE provider_status END,
                trace_reference = CASE WHEN confirmed = 0 THEN COALESCE(VALUES(trace_reference), trace_reference) ELSE trace_reference END,
                updated_at = CASE WHEN confirmed = 0 THEN VALUES(updated_at) ELSE updated_at END
        """

    def sql_upsert_dispute_estimate(self) -> str:
        false_lit = "FALSE" if self.is_postgres else "0"
        if self.is_postgres:
            return f"""
                INSERT INTO dispute_exposure_estimates (
                    tenant_id, payment_id, dispute_id, amount_minor_units, currency,
                    source_authority, evidence_id, state, is_verified_credit_lot,
                    created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, 'PROCESSOR_DISPUTE_WEBHOOK', %s, 'PROVISIONAL_EXPOSURE_ESTIMATE', {false_lit}, %s, %s)
                ON CONFLICT (tenant_id, payment_id, dispute_id) DO UPDATE SET
                    amount_minor_units = EXCLUDED.amount_minor_units,
                    currency = EXCLUDED.currency,
                    evidence_id = EXCLUDED.evidence_id,
                    updated_at = EXCLUDED.updated_at
            """
        return f"""
            INSERT INTO dispute_exposure_estimates (
                tenant_id, payment_id, dispute_id, amount_minor_units, currency,
                source_authority, evidence_id, state, is_verified_credit_lot,
                created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, 'PROCESSOR_DISPUTE_WEBHOOK', %s, 'PROVISIONAL_EXPOSURE_ESTIMATE', {false_lit}, %s, %s)
            ON DUPLICATE KEY UPDATE
                amount_minor_units = VALUES(amount_minor_units),
                currency = VALUES(currency),
                evidence_id = VALUES(evidence_id),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_evidence_lot(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO evidence_lots (
                    lot_id, tenant_id, source_authority, source_effect_id, currency,
                    subject_scope, amount_minor_units, source_sequence, evidence_id,
                    state, verification_revision, lot_revision, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s)
                ON CONFLICT (tenant_id, source_authority, source_effect_id, currency) DO UPDATE SET
                    amount_minor_units = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.amount_minor_units ELSE evidence_lots.amount_minor_units END,
                    state = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.state ELSE evidence_lots.state END,
                    source_sequence = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.source_sequence ELSE evidence_lots.source_sequence END,
                    evidence_id = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.evidence_id ELSE evidence_lots.evidence_id END,
                    verification_revision = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.verification_revision ELSE evidence_lots.verification_revision END,
                    lot_revision = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN evidence_lots.lot_revision + 1 ELSE evidence_lots.lot_revision END,
                    updated_at = CASE WHEN EXCLUDED.source_sequence >= evidence_lots.source_sequence THEN EXCLUDED.updated_at ELSE evidence_lots.updated_at END
            """
        return """
            INSERT INTO evidence_lots (
                lot_id, tenant_id, source_authority, source_effect_id, currency,
                subject_scope, amount_minor_units, source_sequence, evidence_id,
                state, verification_revision, lot_revision, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1, %s)
            ON DUPLICATE KEY UPDATE
                amount_minor_units = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(amount_minor_units) ELSE amount_minor_units END,
                state = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(state) ELSE state END,
                evidence_id = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(evidence_id) ELSE evidence_id END,
                verification_revision = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(verification_revision) ELSE verification_revision END,
                lot_revision = CASE WHEN VALUES(source_sequence) >= source_sequence THEN lot_revision + 1 ELSE lot_revision END,
                updated_at = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(updated_at) ELSE updated_at END,
                source_sequence = CASE WHEN VALUES(source_sequence) >= source_sequence THEN VALUES(source_sequence) ELSE source_sequence END
        """

    def sql_upsert_dispute_obligation(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO obligations (
                    tenant_id, execution_id, obligation_id, obligation_type,
                    subject_scope, subject_set_digest, predecessor_id, successor_id,
                    predicate_name, state, resolution_verifier, accepted_alternatives,
                    original_obligation_id, owner_id, version, updated_at
                ) VALUES (%s, %s, %s, 'DISPUTE_RECONCILIATION', %s, %s, '', '', %s, 'ACTIVE', 'VERIFIER_DISPUTE_WEBHOOK', '[]', '', 'COORDINATOR', %s, %s)
                ON CONFLICT (tenant_id, execution_id, obligation_id) DO UPDATE SET
                    state = 'ACTIVE',
                    subject_scope = EXCLUDED.subject_scope,
                    subject_set_digest = EXCLUDED.subject_set_digest,
                    version = EXCLUDED.version,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO obligations (
                tenant_id, execution_id, obligation_id, obligation_type,
                subject_scope, subject_set_digest, predecessor_id, successor_id,
                predicate_name, state, resolution_verifier, accepted_alternatives,
                original_obligation_id, owner_id, version, updated_at
            ) VALUES (%s, %s, %s, 'DISPUTE_RECONCILIATION', %s, %s, '', '', %s, 'ACTIVE', 'VERIFIER_DISPUTE_WEBHOOK', '[]', '', 'COORDINATOR', %s, %s)
            ON DUPLICATE KEY UPDATE
                state = 'ACTIVE',
                subject_scope = VALUES(subject_scope),
                subject_set_digest = VALUES(subject_set_digest),
                version = VALUES(version),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_customer_credit_obligation(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO obligations (
                    tenant_id, execution_id, obligation_id, obligation_type,
                    subject_scope, subject_set_digest, predecessor_id, successor_id,
                    predicate_name, state, resolution_verifier, accepted_alternatives,
                    original_obligation_id, owner_id, version, updated_at
                ) VALUES (%s, %s, %s, 'CUSTOMER_CREDIT', %s, %s, '', '', %s, 'RESOLVED', 'VERIFIER_ISSUER_POSTING_FINAL', '[]', '', 'COORDINATOR', %s, %s)
                ON CONFLICT (tenant_id, execution_id, obligation_id) DO UPDATE SET
                    state = 'RESOLVED',
                    resolution_verifier = 'VERIFIER_ISSUER_POSTING_FINAL',
                    version = EXCLUDED.version,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO obligations (
                tenant_id, execution_id, obligation_id, obligation_type,
                subject_scope, subject_set_digest, predecessor_id, successor_id,
                predicate_name, state, resolution_verifier, accepted_alternatives,
                original_obligation_id, owner_id, version, updated_at
            ) VALUES (%s, %s, %s, 'CUSTOMER_CREDIT', %s, %s, '', '', %s, 'RESOLVED', 'VERIFIER_ISSUER_POSTING_FINAL', '[]', '', 'COORDINATOR', %s, %s)
            ON DUPLICATE KEY UPDATE
                state = 'RESOLVED',
                resolution_verifier = 'VERIFIER_ISSUER_POSTING_FINAL',
                version = VALUES(version),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_verifier_watermark(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO verifier_watermarks (
                    participant_id, subject_key, max_observation_seq, max_owner_epoch, updated_at
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (participant_id, subject_key) DO UPDATE SET
                    max_observation_seq = GREATEST(verifier_watermarks.max_observation_seq, EXCLUDED.max_observation_seq),
                    max_owner_epoch = GREATEST(verifier_watermarks.max_owner_epoch, EXCLUDED.max_owner_epoch),
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO verifier_watermarks (
                participant_id, subject_key, max_observation_seq, max_owner_epoch, updated_at
            ) VALUES (%s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                max_observation_seq = GREATEST(max_observation_seq, VALUES(max_observation_seq)),
                max_owner_epoch = GREATEST(max_owner_epoch, VALUES(max_owner_epoch)),
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_trust_key(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO trust_keys (participant_id, key_id, status, revoked_at, reason, updated_at)
                VALUES (%s, %s, 'REVOKED', %s, %s, %s)
                ON CONFLICT (participant_id, key_id) DO UPDATE SET
                    status = 'REVOKED',
                    revoked_at = COALESCE(trust_keys.revoked_at, EXCLUDED.revoked_at),
                    reason = CASE WHEN EXCLUDED.reason != '' THEN EXCLUDED.reason ELSE trust_keys.reason END,
                    updated_at = EXCLUDED.updated_at
            """
        return """
            INSERT INTO trust_keys (participant_id, key_id, status, revoked_at, reason, updated_at)
            VALUES (%s, %s, 'REVOKED', %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                status = 'REVOKED',
                revoked_at = COALESCE(revoked_at, VALUES(revoked_at)),
                reason = CASE WHEN VALUES(reason) != '' THEN VALUES(reason) ELSE reason END,
                updated_at = VALUES(updated_at)
        """

    def sql_upsert_run_trace(self) -> str:
        if self.is_postgres:
            return """
                INSERT INTO run_traces (
                    run_id, tenant_id, execution_id, scenario_slug, mode, status,
                    config_sha256, runtime_config_digest, config_snapshot,
                    provenance, trace_payload, event_log_count, created_at_utc
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    config_snapshot = EXCLUDED.config_snapshot,
                    provenance = EXCLUDED.provenance,
                    trace_payload = EXCLUDED.trace_payload,
                    event_log_count = EXCLUDED.event_log_count
            """
        return """
            INSERT INTO run_traces (
                run_id, tenant_id, execution_id, scenario_slug, mode, status,
                config_sha256, runtime_config_digest, config_snapshot,
                provenance, trace_payload, event_log_count, created_at_utc
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                config_snapshot = VALUES(config_snapshot),
                provenance = VALUES(provenance),
                trace_payload = VALUES(trace_payload),
                event_log_count = VALUES(event_log_count)
        """


POSTGRES_DIALECT = SQLDialect(name="postgresql", bool_true=True, bool_false=False)
MYSQL_DIALECT = SQLDialect(name="mysql", bool_true=1, bool_false=0)


class RelationalStorageBase:
    """
    Production relational implementation of `StorageBackend` parameterized by `SQLDialect`.
    Subclasses (`PostgresStorageEngine`, `MySQLStorageEngine`) supply connection pooling,
    DDL startup locking/migrations, and dialect error classification.
    """

    _dialect: SQLDialect

    def __init__(self, telemetry: TelemetrySink | None = None, max_tx_retries: int = 5) -> None:
        self.telemetry: SafeTelemetrySink = wrap_telemetry(telemetry)
        self._max_tx_retries = max(1, int(max_tx_retries))

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    # Subclass hooks
    def close(self) -> None:
        raise NotImplementedError

    def health_check(self) -> dict[str, Any]:
        raise NotImplementedError

    @contextlib.contextmanager
    def _connection(self) -> Iterator[Any]:
        raise NotImplementedError

    def _make_cursor(self, conn: Any) -> Any:
        return conn.cursor()

    def _is_retryable_tx_error(self, exc: Exception) -> bool:
        return False

    def _is_immutability_error(self, exc: Exception) -> bool:
        msg = str(exc).upper()
        return "OUTBOX_REQUEST_IMMUTABLE" in msg or "INVERSE_PLAN_IMMUTABLE" in msg

    def _run_in_tx(
        self,
        fn: Callable[[Any], Any],
        *,
        commit_if: Callable[[Any], bool] | None = None,
    ) -> Any:
        """Executes `fn(cursor)` atomically with bounded jittered retry on serialization/deadlock errors."""
        for attempt in range(self._max_tx_retries + 1):
            try:
                with self._connection() as conn:
                    cur = self._make_cursor(conn)
                    try:
                        result = fn(cur)
                        if commit_if is None or commit_if(result):
                            conn.commit()
                        else:
                            conn.rollback()
                        return result
                    except Exception:
                        with contextlib.suppress(Exception):
                            conn.rollback()
                        raise
                    finally:
                        with contextlib.suppress(Exception):
                            cur.close()
            except Exception as exc:
                if self._is_immutability_error(exc):
                    raise StorageImmutabilityError(str(exc)) from exc
                if not self._is_retryable_tx_error(exc):
                    raise
                if attempt >= self._max_tx_retries:
                    self.telemetry.increment(METRIC_STORAGE_BUSY_RETRIES, tags={"outcome": "exhausted", "backend": self._dialect.name})
                    emit_structured_log(
                        _REL_LOGGER,
                        logging.ERROR,
                        "RELATIONAL_TX_RETRIES_EXHAUSTED",
                        backend=self._dialect.name,
                        attempts=attempt + 1,
                        error=str(exc),
                    )
                    raise StorageTransactionConflictError(
                        f"{self._dialect.name} transaction retries exhausted after {attempt + 1} attempts: {exc}"
                    ) from exc
                self.telemetry.increment(METRIC_STORAGE_BUSY_RETRIES, tags={"outcome": "retrying", "backend": self._dialect.name})
                time.sleep(0.01 * (2**attempt) + random.uniform(0.0, 0.01))
        raise StorageTransactionConflictError("Unexpected retry loop termination")

    def _run_read(self, fn: Callable[[Any], Any]) -> Any:
        with self._connection() as conn:
            cur = self._make_cursor(conn)
            try:
                res = fn(cur)
                # End any implicit read transaction cleanly on pooled connections
                with contextlib.suppress(Exception):
                    conn.rollback()
                return res
            finally:
                with contextlib.suppress(Exception):
                    cur.close()

    # =========================================================================
    # AUTHORITATIVE REGISTRY STATE & PER-EXECUTION REVISIONS
    # =========================================================================
    def _read_registry_state_in_tx(self, cur: Any, *, lock: bool = False) -> dict[str, int]:
        suffix = " FOR UPDATE" if lock else ""
        cur.execute(f"SELECT * FROM registry_state WHERE registry_key = 'GLOBAL'{suffix}")
        row = cur.fetchone()
        if row:
            return {
                "auth_revision": int(row["auth_revision"]),
                "evidence_revision": int(row["evidence_revision"]),
                "trust_registry_epoch": int(row["trust_registry_epoch"]),
                "verifier_revision": int(row["verifier_revision"]),
                "policy_revision": int(row["policy_revision"]),
                "manifest_revision": int(row["manifest_revision"]),
                "graph_revision": int(row["graph_revision"]),
                "owner_epoch": int(row["owner_epoch"]),
            }
        return {
            "auth_revision": 1,
            "evidence_revision": 1,
            "trust_registry_epoch": 1,
            "verifier_revision": 1,
            "policy_revision": 1,
            "manifest_revision": 1,
            "graph_revision": 1,
            "owner_epoch": 1,
        }

    def get_registry_state(self) -> dict[str, int]:
        return self._run_read(lambda cur: self._read_registry_state_in_tx(cur, lock=False))

    def update_registry_state(self, **kwargs: Any) -> None:
        if not kwargs:
            return
        allowed = {
            "auth_revision", "evidence_revision", "trust_registry_epoch",
            "verifier_revision", "policy_revision", "manifest_revision",
            "graph_revision", "owner_epoch", "updated_at",
        }
        fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = %s" for k in fields)
        values = list(fields.values())

        def _op(cur: Any) -> None:
            cur.execute(f"UPDATE registry_state SET {set_clause} WHERE registry_key = 'GLOBAL'", values)

        self._run_in_tx(_op)

    def _ensure_and_read_execution_in_tx(
        self, cur: Any, tenant_id: str, exec_id: str, sim_time: int = 0, *, lock: bool = True
    ) -> dict[str, Any]:
        suffix = " FOR UPDATE" if lock else ""
        cur.execute(
            f"SELECT * FROM executions WHERE tenant_id = %s AND execution_id = %s{suffix}",
            (tenant_id, exec_id),
        )
        row = cur.fetchone()
        if row:
            return dict(row)
        reg = self._read_registry_state_in_tx(cur, lock=False)
        cur.execute(
            self._dialect.sql_insert_ignore_execution(),
            (
                tenant_id,
                exec_id,
                reg["policy_revision"],
                reg["manifest_revision"],
                reg["verifier_revision"],
                reg["trust_registry_epoch"],
                sim_time,
                sim_time,
            ),
        )
        cur.execute(
            f"SELECT * FROM executions WHERE tenant_id = %s AND execution_id = %s{suffix}",
            (tenant_id, exec_id),
        )
        return dict(cur.fetchone())

    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> dict[str, int]:
        def _op(cur: Any) -> dict[str, int]:
            reg = self._read_registry_state_in_tx(cur, lock=False)
            cur.execute(
                "SELECT * FROM executions WHERE tenant_id = %s AND execution_id = %s",
                (tenant_id, exec_id),
            )
            ex = cur.fetchone()
            if ex:
                return {
                    "auth_revision": int(ex["auth_revision"]),
                    "evidence_revision": int(ex["evidence_revision"]),
                    "graph_revision": int(ex["graph_revision"]),
                    "owner_epoch": int(ex["owner_epoch"]),
                    "trust_registry_epoch": reg["trust_registry_epoch"],
                    "verifier_revision": reg["verifier_revision"],
                    "policy_revision": reg["policy_revision"],
                    "manifest_revision": reg["manifest_revision"],
                }
            return {
                "auth_revision": 1,
                "evidence_revision": 1,
                "graph_revision": 1,
                "owner_epoch": 1,
                "trust_registry_epoch": reg["trust_registry_epoch"],
                "verifier_revision": reg["verifier_revision"],
                "policy_revision": reg["policy_revision"],
                "manifest_revision": reg["manifest_revision"],
            }

        return self._run_read(_op)

    def update_execution_revisions(
        self, tenant_id: str, exec_id: str, sim_time: int = 0, **kwargs: Any
    ) -> None:
        allowed = {"auth_revision", "evidence_revision", "graph_revision", "owner_epoch"}
        fields = {k: int(v) for k, v in kwargs.items() if k in allowed and v is not None}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = %s" for k in fields)
        values = [*fields.values(), sim_time, tenant_id, exec_id]

        def _op(cur: Any) -> None:
            self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                f"UPDATE executions SET {set_clause}, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                values,
            )

        self._run_in_tx(_op)

    def advance_owner_epoch(
        self, tenant_id: str, exec_id: str, expected_epoch: int, sim_time: int
    ) -> tuple[bool, int]:
        def _op(cur: Any) -> tuple[bool, int]:
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            if int(ex["owner_epoch"]) != expected_epoch:
                return False, int(ex["owner_epoch"])
            new_epoch = expected_epoch + 1
            cur.execute(
                """
                UPDATE executions
                SET owner_epoch = %s, updated_at = %s
                WHERE tenant_id = %s AND execution_id = %s AND owner_epoch = %s
                """,
                (new_epoch, sim_time, tenant_id, exec_id, expected_epoch),
            )
            if cur.rowcount != 1:
                return False, int(ex["owner_epoch"])
            return True, new_epoch

        return self._run_in_tx(_op)

    # =========================================================================
    # EXECUTIONS, COMPILED PLANS, EVENTS & RUN TRACES
    # =========================================================================
    def persist_execution(
        self,
        tenant_id: str,
        exec_id: str,
        policy_ver: str,
        auth_rev: int,
        evidence_rev: int,
        trust_epoch: int,
        sim_time: int,
        graph_rev: int = 1,
        policy_rev: int = 1,
        manifest_rev: int = 1,
        verifier_rev: int = 1,
        owner_epoch: int = 1,
        decision: str = "UNSET",
        confirmation_status: str = "UNCONFIRMED",
    ) -> None:
        def _op(cur: Any) -> None:
            cur.execute(
                self._dialect.sql_upsert_execution(),
                (
                    tenant_id, exec_id, policy_ver,
                    graph_rev, policy_rev, manifest_rev, verifier_rev,
                    auth_rev, evidence_rev, trust_epoch, owner_epoch,
                    decision, confirmation_status, sim_time, sim_time,
                ),
            )

        self._run_in_tx(_op)

    def get_execution(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM executions WHERE tenant_id = %s AND execution_id = %s",
                (tenant_id, exec_id),
            )
            row = cur.fetchone()
            return dict(row) if row else None

        return self._run_read(_op)

    def persist_compiled_plan(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        sim_time: int,
    ) -> None:
        def _op(cur: Any) -> None:
            # Lock registry_state -> executions first (FK-safe and deadlock-free)
            self._read_registry_state_in_tx(cur, lock=True)
            self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                self._dialect.sql_upsert_compiled_plan(),
                (
                    tenant_id, exec_id, graph_revision, policy_revision,
                    manifest_revision, compilation_digest,
                    json.dumps(plan_payload, sort_keys=True), sim_time,
                ),
            )
            cur.execute(
                """
                UPDATE executions
                SET graph_revision = GREATEST(graph_revision, %s),
                    policy_revision = %s,
                    manifest_revision = %s,
                    updated_at = %s
                WHERE tenant_id = %s AND execution_id = %s
                """,
                (graph_revision, policy_revision, manifest_revision, sim_time, tenant_id, exec_id),
            )
            cur.execute(
                """
                UPDATE registry_state
                SET policy_revision = GREATEST(policy_revision, %s),
                    manifest_revision = GREATEST(manifest_revision, %s),
                    updated_at = %s
                WHERE registry_key = 'GLOBAL'
                """,
                (policy_revision, manifest_revision, sim_time),
            )

        self._run_in_tx(_op)

    def atomic_persist_compiled_workflow(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        obligations: list[dict[str, Any]],
        sim_time: int,
        preserve_existing_state: bool = False,
    ) -> dict[str, Any]:
        def _op(cur: Any) -> dict[str, Any]:
            self._read_registry_state_in_tx(cur, lock=True)
            self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                self._dialect.sql_upsert_compiled_plan(),
                (
                    tenant_id, exec_id, graph_revision, policy_revision,
                    manifest_revision, compilation_digest,
                    json.dumps(plan_payload, sort_keys=True), sim_time,
                ),
            )
            cur.execute(
                """
                UPDATE executions
                SET graph_revision = GREATEST(graph_revision, %s),
                    policy_revision = %s,
                    manifest_revision = %s,
                    updated_at = %s
                WHERE tenant_id = %s AND execution_id = %s
                """,
                (graph_revision, policy_revision, manifest_revision, sim_time, tenant_id, exec_id),
            )
            cur.execute(
                """
                UPDATE registry_state
                SET policy_revision = GREATEST(policy_revision, %s),
                    manifest_revision = GREATEST(manifest_revision, %s),
                    updated_at = %s
                WHERE registry_key = 'GLOBAL'
                """,
                (policy_revision, manifest_revision, sim_time),
            )

            persisted_obligations: dict[str, dict[str, Any]] = {}
            for ob in obligations:
                ob_id = ob["obligation_id"]
                cur.execute(
                    "SELECT obligation_type, state FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                    (tenant_id, exec_id, ob_id),
                )
                existing_row = cur.fetchone()
                effective_type, effective_state = merged_obligation(
                    existing_row, ob["ob_type"], ob["state"], preserve_existing_state
                )
                cur.execute(
                    self._dialect.sql_upsert_obligation(),
                    (
                        tenant_id,
                        exec_id,
                        ob_id,
                        effective_type,
                        json.dumps(ob["subject_scope"], sort_keys=True),
                        ob.get("subject_set_digest", ""),
                        ob.get("predecessor_id", ""),
                        ob.get("successor_id", ""),
                        ob["predicate_name"],
                        effective_state,
                        ob["resolution_verifier"],
                        json.dumps(ob.get("accepted_alternatives") or []),
                        ob.get("original_obligation_id", ""),
                        ob["owner_id"],
                        int(ob.get("version", 1)),
                        sim_time,
                    ),
                )
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s",
                    (tenant_id, exec_id, ob_id),
                )
                ob_row = cur.fetchone()
                if ob_row is not None:
                    d = dict(ob_row)
                    d["subject_scope"] = _parse_json(d.get("subject_scope"), {})
                    d["accepted_alternatives"] = _parse_json(d.get("accepted_alternatives"), [])
                    persisted_obligations[ob_id] = d

            reg = self._read_registry_state_in_tx(cur, lock=False)
            cur.execute(
                "SELECT * FROM executions WHERE tenant_id = %s AND execution_id = %s",
                (tenant_id, exec_id),
            )
            ex = cur.fetchone()
            revs = {
                "auth_revision": int(ex["auth_revision"]),
                "evidence_revision": int(ex["evidence_revision"]),
                "graph_revision": int(ex["graph_revision"]),
                "owner_epoch": int(ex["owner_epoch"]),
                "trust_registry_epoch": reg["trust_registry_epoch"],
                "verifier_revision": reg["verifier_revision"],
                "policy_revision": reg["policy_revision"],
                "manifest_revision": reg["manifest_revision"],
            }
            return {"revisions": revs, "obligations": persisted_obligations}

        return self._run_in_tx(_op)

    def get_latest_compiled_plan(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                """
                SELECT * FROM compiled_plans
                WHERE tenant_id = %s AND execution_id = %s
                ORDER BY graph_revision DESC LIMIT 1
                """,
                (tenant_id, exec_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["plan_json"] = _parse_json(d.get("plan_json"), {})
            return d

        return self._run_read(_op)

    def _get_compiled_dep_constraints_in_tx(
        self, cur: Any, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None:
        if not obligation_id:
            return None
        cur.execute(
            """
            SELECT plan_json FROM compiled_plans
            WHERE tenant_id = %s AND execution_id = %s
            ORDER BY graph_revision DESC LIMIT 1
            """,
            (tenant_id, exec_id),
        )
        row = cur.fetchone()
        if not row:
            return None
        plan = _parse_json(row["plan_json"], {})
        return plan.get("dependency_obligations", {}).get(obligation_id)

    def get_dependency_obligation_constraints(
        self, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None:
        return self._run_read(
            lambda cur: self._get_compiled_dep_constraints_in_tx(cur, tenant_id, exec_id, obligation_id)
        )

    def append_event_log(
        self, sim_time: int, source: str, event: str, details: dict[str, Any]
    ) -> None:
        def _op(cur: Any) -> None:
            cur.execute(
                "INSERT INTO event_log (sim_time, source, event, details) VALUES (%s, %s, %s, %s)",
                (sim_time, source, event, json.dumps(details, sort_keys=True)),
            )

        self._run_in_tx(_op)

    def list_event_logs(
        self, sim_time_from: int | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))

        def _op(cur: Any) -> list[dict[str, Any]]:
            if sim_time_from is not None:
                cur.execute(
                    "SELECT * FROM event_log WHERE sim_time >= %s ORDER BY event_id ASC LIMIT %s",
                    (int(sim_time_from), safe_limit),
                )
            else:
                cur.execute("SELECT * FROM event_log ORDER BY event_id ASC LIMIT %s", (safe_limit,))
            out: list[dict[str, Any]] = []
            for r in cur.fetchall():
                d = dict(r)
                d["details"] = _parse_json(d.get("details"), {})
                out.append(d)
            return out

        return self._run_read(_op)

    def persist_run_trace(
        self,
        run_id: str,
        tenant_id: str,
        execution_id: str,
        scenario_slug: str,
        status: str,
        trace_payload: dict[str, Any],
        config_snapshot: dict[str, Any],
        provenance: dict[str, Any],
        *,
        mode: str = "mock",
        config_sha256: str = "",
        runtime_config_digest: str = "",
        event_log_count: int = 0,
        created_at_utc: str | None = None,
    ) -> None:
        ts_utc = created_at_utc or str(provenance.get("timestamp_utc") or datetime.now(UTC).isoformat())

        def _op(cur: Any) -> None:
            cur.execute(
                self._dialect.sql_upsert_run_trace(),
                (
                    run_id,
                    tenant_id,
                    execution_id,
                    scenario_slug,
                    mode,
                    status,
                    config_sha256,
                    runtime_config_digest,
                    json.dumps(config_snapshot, sort_keys=True),
                    json.dumps(provenance, sort_keys=True),
                    json.dumps(trace_payload, sort_keys=True),
                    int(event_log_count),
                    ts_utc,
                ),
            )

        self._run_in_tx(_op)

    @staticmethod
    def _row_to_run_trace_dict(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jcol in ("config_snapshot", "provenance", "trace_payload"):
            d[jcol] = _parse_json(d.get(jcol), {})
        created = d.get("created_at_utc")
        if isinstance(created, datetime):
            # PostgreSQL returns the time in the session's time zone.
            d["created_at_utc"] = (created.astimezone(UTC) if created.tzinfo else created).isoformat()
        return d

    def get_run_trace(self, run_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute("SELECT * FROM run_traces WHERE run_id = %s", (run_id,))
            row = cur.fetchone()
            return self._row_to_run_trace_dict(row) if row else None

        return self._run_read(_op)

    def list_run_traces(
        self,
        tenant_id: str | None = None,
        execution_id: str | None = None,
        scenario_slug: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if execution_id is not None:
            clauses.append("execution_id = %s")
            params.append(execution_id)
        if scenario_slug is not None:
            clauses.append("scenario_slug = %s")
            params.append(scenario_slug)
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)

        def _op(cur: Any) -> list[dict[str, Any]]:
            cur.execute(
                f"SELECT * FROM run_traces{where_sql} ORDER BY created_at_utc DESC LIMIT %s",
                params,
            )
            return [self._row_to_run_trace_dict(r) for r in cur.fetchall()]

        return self._run_read(_op)

    # =========================================================================
    # OBLIGATIONS & ATOMIC QUALIFICATION TRANSACTION
    # =========================================================================
    def persist_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        ob_type: str,
        subject_scope: dict[str, Any],
        predicate_name: str,
        state: str,
        resolution_verifier: str,
        owner_id: str,
        version: int,
        sim_time: int,
        subject_set_digest: str = "",
        predecessor_id: str = "",
        successor_id: str = "",
        accepted_alternatives: list[str] | None = None,
        new_auth_revision: int | None = None,
        bump_auth_on_change: bool = False,
        preserve_existing_state: bool = False,
        original_obligation_id: str = "",
    ) -> int:
        def _op(cur: Any) -> int:
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT obligation_type, state FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, exec_id, obligation_id),
            )
            existing_row = cur.fetchone()
            old_state = existing_row["state"] if existing_row else None
            effective_type, effective_state = merged_obligation(existing_row, ob_type, state, preserve_existing_state)

            cur.execute(
                self._dialect.sql_upsert_obligation(),
                (
                    tenant_id, exec_id, obligation_id, effective_type,
                    json.dumps(subject_scope, sort_keys=True),
                    subject_set_digest, predecessor_id, successor_id,
                    predicate_name, effective_state, resolution_verifier,
                    json.dumps(accepted_alternatives or []),
                    original_obligation_id or "",
                    owner_id, version, sim_time,
                ),
            )
            result_auth_rev = int(ex["auth_revision"])
            is_new_blocking = (
                old_state is None
                and ob_type in ("DISPUTE_RECONCILIATION", "CONFLICT", "ORIGINAL_EFFECT", "HOST_RECOVERY", "CUSTOMER_CREDIT")
                and effective_state in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED")
            )
            state_changed = old_state is not None and old_state != effective_state
            if new_auth_revision is not None:
                result_auth_rev = max(int(ex["auth_revision"]) + 1, int(new_auth_revision))
                cur.execute(
                    "UPDATE executions SET auth_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                    (result_auth_rev, sim_time, tenant_id, exec_id),
                )
            elif bump_auth_on_change and (state_changed or is_new_blocking):
                result_auth_rev = int(ex["auth_revision"]) + 1
                cur.execute(
                    "UPDATE executions SET auth_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                    (result_auth_rev, sim_time, tenant_id, exec_id),
                )
            return result_auth_rev

        return self._run_in_tx(_op)

    def get_obligation(self, tenant_id: str, exec_id: str, obligation_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s",
                (tenant_id, exec_id, obligation_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["subject_scope"] = _parse_json(d.get("subject_scope"), {})
            d["accepted_alternatives"] = _parse_json(d.get("accepted_alternatives"), [])
            return d

        return self._run_read(_op)

    def get_all_obligations(self, tenant_id: str, exec_id: str) -> dict[str, dict[str, Any]]:
        def _op(cur: Any) -> dict[str, dict[str, Any]]:
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s",
                (tenant_id, exec_id),
            )
            out: dict[str, dict[str, Any]] = {}
            for r in cur.fetchall():
                d = dict(r)
                d["subject_scope"] = _parse_json(d.get("subject_scope"), {})
                d["accepted_alternatives"] = _parse_json(d.get("accepted_alternatives"), [])
                out[d["obligation_id"]] = d
            return out

        return self._run_read(_op)

    def atomic_qualify_satisfaction_link(
        self,
        link: dict[str, Any],
        retained_obligation: dict[str, Any] | None,
        evidence_record: dict[str, Any] | None,
        sim_time: int,
    ) -> tuple[int, int]:
        def _op(cur: Any) -> tuple[int, int, int | None]:
            ex = self._ensure_and_read_execution_in_tx(cur, link["tenant_id"], link["execution_id"], sim_time, lock=True)
            new_auth_rev = int(ex["auth_revision"]) + 1
            new_ev_rev = int(ex["evidence_revision"])
            assigned_ev_seq: int | None = None

            if evidence_record:
                ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                    cur, evidence_record, default_observed_time=sim_time
                )
                if ev_inserted:
                    new_ev_rev = int(ex["evidence_revision"]) + 1

            # Retain / validate original obligation BEFORE inserting link (satisfies strict FK ordering)
            if retained_obligation:
                cur.execute(
                    "SELECT state FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                    (link["tenant_id"], link["execution_id"], retained_obligation["obligation_id"]),
                )
                existing_ob_row = cur.fetchone()
                if existing_ob_row is not None and existing_ob_row["state"] == "RESOLVED":
                    raise ValueError("ORIGINAL_OBLIGATION_ALREADY_RESOLVED")
                retained_state = retained_obligation.get("state", "OPEN")
                if retained_state == "RESOLVED":
                    raise ValueError("ORIGINAL_OBLIGATION_ALREADY_RESOLVED")
                cur.execute(
                    self._dialect.sql_upsert_retained_obligation(),
                    (
                        link["tenant_id"],
                        link["execution_id"],
                        retained_obligation["obligation_id"],
                        retained_obligation.get("type", "ORIGINAL_EFFECT"),
                        json.dumps(retained_obligation.get("subject_scope", {}), sort_keys=True),
                        retained_obligation.get("subject_set_digest", link["subject_digest"]),
                        retained_obligation.get("predecessor_id", ""),
                        retained_obligation.get("successor_id", ""),
                        retained_obligation.get("predicate_name", retained_obligation["obligation_id"]),
                        retained_state,
                        retained_obligation.get("resolution_verifier", "VERIFIER_DEFAULT"),
                        json.dumps(retained_obligation.get("accepted_alternatives", [])),
                        retained_obligation.get("owner_id", "COORDINATOR"),
                        retained_obligation.get("version", 1),
                        sim_time,
                    ),
                )

            cur.execute(
                self._dialect.sql_upsert_edge_satisfaction_link(),
                (
                    link["tenant_id"],
                    link["execution_id"],
                    link.get("successor_occurrence_id", "*"),
                    link["edge_id"],
                    link.get("obligation_id") or link.get("first_dependency_obligation_id", ""),
                    link["alternative_id"],
                    link["original_obligation_id"],
                    link["subject_digest"],
                    json.dumps(link.get("subject_scope", {}), sort_keys=True),
                    link.get("repair_operation_id", ""),
                    json.dumps(link.get("evidence_ids", [])),
                    str(link.get("ticket_id") or ""),
                    str(link.get("assigned_owner") or ""),
                    link.get("verification_revision", 1),
                    link.get("valid_until", 100),
                    sim_time,
                ),
            )
            cur.execute(
                "UPDATE executions SET auth_revision = %s, evidence_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                (new_auth_rev, new_ev_rev, sim_time, link["tenant_id"], link["execution_id"]),
            )
            return new_auth_rev, new_ev_rev, assigned_ev_seq

        new_auth_rev, new_ev_rev, assigned_ev_seq = self._run_in_tx(_op)
        if evidence_record is not None and assigned_ev_seq is not None:
            evidence_record["observation_sequence"] = assigned_ev_seq
        return new_auth_rev, new_ev_rev

    def get_satisfaction_link(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        successor_occurrence_id: str | None = None,
    ) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            if successor_occurrence_id is not None:
                cur.execute(
                    """
                    SELECT * FROM edge_satisfaction_links
                    WHERE tenant_id = %s AND execution_id = %s AND edge_id = %s
                      AND (successor_occurrence_id = %s OR successor_occurrence_id = '*')
                    ORDER BY CASE WHEN successor_occurrence_id = %s THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                    """,
                    (tenant_id, exec_id, edge_id, successor_occurrence_id, successor_occurrence_id),
                )
            else:
                cur.execute(
                    """
                    SELECT * FROM edge_satisfaction_links
                    WHERE tenant_id = %s AND execution_id = %s AND edge_id = %s
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (tenant_id, exec_id, edge_id),
                )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["subject_scope"] = _parse_json(d.get("subject_scope"), {})
            d["evidence_ids"] = _parse_json(d.get("evidence_ids"), [])
            d["first_dependency_obligation_id"] = d.get("obligation_id", "")
            return d

        return self._run_read(_op)

    # =========================================================================
    # INVERSE PLANS & APPEND-ONLY EFFECT EVIDENCE
    # =========================================================================
    def persist_inverse_plan(self, plan: dict[str, Any]) -> None:
        def _op(cur: Any) -> None:
            cur.execute(
                self._dialect.sql_insert_ignore_inverse_plan(),
                (
                    plan["plan_id"], plan["tenant_id"], plan["execution_id"], plan["stable_operation_id"],
                    plan["participant_id"], plan["resource_id"], plan["prestate_version"],
                    json.dumps(plan["prestate_values"], sort_keys=True),
                    plan["operation_semantics"], plan["forward_request_digest"],
                    json.dumps(plan["inverse_template"], sort_keys=True),
                    plan["plan_digest"], plan.get("created_at", 0),
                ),
            )

        self._run_in_tx(_op)

    def get_inverse_plan(self, plan_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute("SELECT * FROM inverse_plans WHERE plan_id = %s", (plan_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["prestate_values"] = _parse_json(d.get("prestate_values"), {})
            d["inverse_template"] = _parse_json(d.get("inverse_template"), {})
            return d

        return self._run_read(_op)

    def _insert_effect_evidence_in_tx(
        self, cur: Any, ev: dict[str, Any], default_observed_time: int = 0
    ) -> tuple[bool, int]:
        cur.execute(
            "SELECT observation_sequence FROM effect_evidence WHERE evidence_id = %s",
            (ev["evidence_id"],),
        )
        existing = cur.fetchone()
        if existing is not None:
            return False, int(existing["observation_sequence"])

        explicit_seq = ev.get("observation_sequence")
        if explicit_seq is None:
            cur.execute(
                """
                SELECT COALESCE(MAX(observation_sequence), 0) AS max_seq
                FROM effect_evidence
                WHERE tenant_id = %s AND execution_id = %s
                """,
                (ev["tenant_id"], ev["execution_id"]),
            )
            row = cur.fetchone()
            assigned_seq = int(row["max_seq"]) + 1 if row else 1
        else:
            if isinstance(explicit_seq, bool) or not isinstance(explicit_seq, int) or explicit_seq <= 0:
                raise ValueError("observation_sequence must be a positive integer")
            assigned_seq = explicit_seq

        admitted_val = self._dialect.bool_true if ev.get("admitted", True) else self._dialect.bool_false
        cur.execute(
            """
            INSERT INTO effect_evidence (
                evidence_id, tenant_id, execution_id, source_id,
                stable_operation_id, request_digest, effect_or_outcome,
                resource_scope, subject_set_digest, resource_version,
                observation_sequence, contract_revision, closure_data,
                key_id, signature, admitted, valid_until, plan_digest_ref,
                payload, observed_time
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                ev["evidence_id"],
                ev["tenant_id"],
                ev["execution_id"],
                ev["source_id"],
                ev["stable_operation_id"],
                ev.get("request_digest", ""),
                ev["effect_or_outcome"],
                json.dumps(ev.get("resource_scope", {}), sort_keys=True),
                ev.get("subject_set_digest", ""),
                ev.get("resource_version", 1),
                assigned_seq,
                ev.get("contract_revision", 1),
                json.dumps(ev.get("closure_data", {}), sort_keys=True),
                ev.get("key_id", ""),
                ev.get("signature", ""),
                admitted_val,
                ev.get("valid_until", 100),
                ev.get("plan_digest_ref", ""),
                json.dumps(ev.get("payload", {}), sort_keys=True),
                ev.get("observed_time", default_observed_time),
            ),
        )
        return cur.rowcount == 1, assigned_seq

    def persist_effect_evidence(self, ev: dict[str, Any], advance_evidence_revision: bool = True) -> int:
        def _op(cur: Any) -> tuple[int, int]:
            ex = self._ensure_and_read_execution_in_tx(
                cur, ev["tenant_id"], ev["execution_id"], ev.get("observed_time", 0), lock=True
            )
            ev_inserted, assigned_seq = self._insert_effect_evidence_in_tx(cur, ev, default_observed_time=0)
            new_ev_rev = int(ex["evidence_revision"])
            if advance_evidence_revision and ev_inserted:
                new_ev_rev = int(ex["evidence_revision"]) + 1
                cur.execute(
                    "UPDATE executions SET evidence_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                    (new_ev_rev, ev.get("observed_time", 0), ev["tenant_id"], ev["execution_id"]),
                )
            return new_ev_rev, assigned_seq

        new_ev_rev, assigned_seq = self._run_in_tx(_op)
        ev["observation_sequence"] = assigned_seq
        return new_ev_rev

    def get_effect_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = %s", (evidence_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["resource_scope"] = _parse_json(d.get("resource_scope"), {})
            d["closure_data"] = _parse_json(d.get("closure_data"), {})
            d["payload"] = _parse_json(d.get("payload"), {})
            d["admitted"] = bool(d.get("admitted", 1))
            return d

        return self._run_read(_op)

    def next_observation_sequence(self, tenant_id: str, exec_id: str) -> int:
        def _op(cur: Any) -> int:
            cur.execute(
                """
                SELECT COALESCE(MAX(observation_sequence), 0) AS max_seq
                FROM effect_evidence
                WHERE tenant_id = %s AND execution_id = %s
                """,
                (tenant_id, exec_id),
            )
            row = cur.fetchone()
            return int(row["max_seq"]) + 1 if row else 1

        return self._run_read(_op)

    def atomic_resolve_original_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        verifier_id: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[bool, str | None, int, int]:
        def _op(cur: Any) -> tuple[bool, str | None, int, int, int | None]:
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, exec_id, obligation_id),
            )
            existing = cur.fetchone()
            if not existing:
                return False, "OBLIGATION_NOT_FOUND", 0, 0, None
            # Checked again here because the type may have been corrected after the ledger read it.
            if existing["obligation_type"] == "CUSTOMER_CREDIT":
                return False, CUSTOMER_CREDIT_RESOLUTION_ERROR, 0, 0, None
            ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                cur, evidence_record, default_observed_time=sim_time
            )
            new_ev_rev = int(ex["evidence_revision"]) + (1 if ev_inserted else 0)
            state_changed = existing["state"] != "RESOLVED"
            new_auth_rev = int(ex["auth_revision"]) + (1 if state_changed else 0)
            new_ver = int(existing["version"]) + 1
            cur.execute(
                """
                UPDATE obligations
                SET state = 'RESOLVED', resolution_verifier = %s, version = %s, updated_at = %s
                WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s
                """,
                (verifier_id, new_ver, sim_time, tenant_id, exec_id, obligation_id),
            )
            cur.execute(
                "UPDATE executions SET auth_revision = %s, evidence_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id),
            )
            return True, None, new_auth_rev, new_ev_rev, assigned_ev_seq

        ok, err, auth_rev, ev_rev, assigned_seq = self._run_in_tx(_op, commit_if=lambda res: bool(res[0]))
        if ok and assigned_seq is not None:
            evidence_record["observation_sequence"] = assigned_seq
        return ok, err, auth_rev, ev_rev

    # =========================================================================
    # CREDIT EXPOSURE LEDGER & CONSUMABLE EVIDENCE LOTS
    # =========================================================================
    @staticmethod
    def _row_to_credit_exposure_dict(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["dispute_reconciliation_open"] = bool(d.get("dispute_reconciliation_open", 0))
        d["shortfall_conflict"] = bool(d.get("shortfall_conflict", 0))
        d["trace_reference"] = _parse_json(d.get("trace_reference"), None)
        return d

    @staticmethod
    def _select_credit_exposure_in_tx(
        cur: Any,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
        *,
        lock: bool = True,
    ) -> Any:
        clauses = ["resource_id = %s"]
        params: list[Any] = [resource_id]
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if currency is not None:
            clauses.append("currency = %s")
            params.append(currency)
        if destination_scope is not None:
            clauses.append("destination_scope = %s")
            params.append(destination_scope)
        suffix = " FOR UPDATE" if lock else ""
        cur.execute(
            f"SELECT * FROM credit_exposure_ledger WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT 1{suffix}",
            params,
        )
        return cur.fetchone()

    @staticmethod
    def _select_saved_disputes_in_tx(cur: Any, tenant_id: str, payment_id: str) -> Any:
        cur.execute(
            "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = %s AND payment_id = %s", (tenant_id, payment_id)
        )
        return cur.fetchall()

    def _apply_saved_disputes_in_tx(
        self, cur: Any, tenant_id: str, payment_id: str, sim_time: int, *, corrected: bool
    ) -> None:
        """
        Blocks every account of the payment and counts all its saved disputes; rows already correct stay untouched.
        Only a notice that corrects a saved dispute may lower the amount, which can include an estimate without a notice.
        """
        disputes = self._select_saved_disputes_in_tx(cur, tenant_id, payment_id)
        cur.execute(
            "SELECT * FROM credit_exposure_ledger WHERE tenant_id = %s AND resource_id = %s FOR UPDATE",
            (tenant_id, payment_id),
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
                SET policy_counted_issuer_exposure = %s,
                    dispute_reconciliation_open = %s,
                    retained_overlap_exposure = %s,
                    exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (
                    counted, self._dialect.bool_true,
                    int(row["refund_pending"]) + int(row["processor_refund_confirmed"]) + counted, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"],
                ),
            )

    @staticmethod
    def _resolve_processor_refund_id(
        processor_refund_id: str | None,
        trace_reference: dict[str, Any] | None,
    ) -> tuple[bool, str | None]:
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
        exposure_revision: int = 1,
    ) -> None:
        trace_val = json.dumps(trace_reference, sort_keys=True) if trace_reference else None

        def _op(cur: Any) -> None:
            # Creating the account again may change only its limit: earlier refunds and a dispute block always stay. Two
            # workers may create it at once, and a notice for a payment without an account shares no row with this
            # transaction, so registry_state serializes them (first in the lock order).
            self._read_registry_state_in_tx(cur, lock=True)
            existing = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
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
                        SET max_allowable_credit = %s, dispute_reconciliation_open = %s,
                            policy_counted_issuer_exposure = %s, retained_overlap_exposure = %s,
                            exposure_revision = exposure_revision + 1, updated_at = %s
                        WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                        """,
                        (
                            max_allowable_credit, self._dialect.bool_true if blocked else self._dialect.bool_false, counted, retained, sim_time,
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
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        resource_id, tenant_id, currency, destination_scope,
                        max_allowable_credit, refund_pending, processor_refund_confirmed,
                        counted, retained,
                        self._dialect.bool_true if blocked else self._dialect.bool_false,
                        self._dialect.bool_true if shortfall_conflict else self._dialect.bool_false,
                        processor_status,
                        trace_val,
                        customer_credit_obligation_state,
                        exposure_revision, sim_time,
                    ),
                )

        self._run_in_tx(_op)

    def get_credit_exposure(
        self,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=False
            )
            return self._row_to_credit_exposure_dict(row) if row else None

        return self._run_read(_op)

    def get_dispute_exposure_estimate(
        self, tenant_id: str, payment_id: str, dispute_id: str
    ) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = %s AND payment_id = %s AND dispute_id = %s",
                (tenant_id, payment_id, dispute_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["is_verified_credit_lot"] = bool(d.get("is_verified_credit_lot", 0))
            return d

        return self._run_read(_op)

    def atomic_record_refund_trace_reference(
        self, link: dict[str, Any], source_evidence: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, bool]:
        """
        Links a processor refund's trace reference (e.g. its ARN) to one refund obligation in one transaction,
        after trace_reference_record_refusal() accepted it. Returns (ok, refusal, repeated).
        """
        def _op(cur: Any) -> tuple[bool, str | None, bool]:
            # Two workers may record the same reference for two refunds, which share no other row, so
            # registry_state serializes them (first in the lock order). It precedes every plain SELECT, so that
            # under MySQL REPEATABLE READ the snapshot is taken after the lock and shows the other worker's row.
            self._read_registry_state_in_tx(cur, lock=True)
            cur.execute(
                "SELECT * FROM processor_refund_confirmations WHERE tenant_id = %s AND processor_refund_id = %s",
                (link["tenant_id"], link["processor_refund_id"]),
            )
            confirmation = cur.fetchone()
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s",
                (link["tenant_id"], link["execution_id"], link["obligation_id"]),
            )
            obligation = cur.fetchone()
            cur.execute(
                "SELECT * FROM refund_trace_references "
                "WHERE tenant_id = %s AND reference_type = %s AND reference_value = %s",
                (link["tenant_id"], link["reference_type"], link["reference_value"]),
            )
            row_for_reference = cur.fetchone()
            cur.execute(
                "SELECT * FROM refund_trace_references "
                "WHERE tenant_id = %s AND processor_refund_id = %s AND reference_type = %s",
                (link["tenant_id"], link["processor_refund_id"], link["reference_type"]),
            )
            row_for_refund = cur.fetchone()
            refusal, repeated = trace_reference_record_refusal(
                link, confirmation, obligation, row_for_reference, row_for_refund
            )
            if refusal or repeated:
                return refusal is None, refusal, repeated
            cur.execute(
                """
                INSERT INTO refund_trace_references (
                    tenant_id, reference_type, reference_value, processor_refund_id, payment_id,
                    execution_id, obligation_id, occurrence_id, source_evidence, recorded_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    link["tenant_id"], link["reference_type"], link["reference_value"],
                    link["processor_refund_id"], link["payment_id"], link["execution_id"],
                    link["obligation_id"], link["occurrence_id"],
                    json.dumps(source_evidence, sort_keys=True, default=str), sim_time,
                ),
            )
            return True, None, False

        result: tuple[bool, str | None, bool] = self._run_in_tx(
            _op, commit_if=lambda res: bool(res[0]) and not res[2]
        )
        return result

    def atomic_record_held_credit(
        self, review_key: dict[str, Any], entry: dict[str, Any] | None, sim_time: int
    ) -> tuple[str | None, str, bool]:
        """Holds a posting for the refund's review, as held_credit_write() decides; see the SQLite engine."""
        tenant_id = review_key["tenant_id"]
        review_id = held_credit_review_id(tenant_id, review_key["execution_id"], review_key["obligation_id"])

        def _op(cur: Any) -> tuple[str | None, str, bool]:
            # Postings of one refund, and its resolution, may arrive at once; registry_state serializes them (lock first).
            self._read_registry_state_in_tx(cur, lock=True)
            cur.execute(
                "SELECT * FROM held_credit_reviews WHERE tenant_id = %s AND review_id = %s FOR UPDATE",
                (tenant_id, review_id),
            )
            review = parsed_review(cur.fetchone())
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, review_key["execution_id"], review_key["obligation_id"]),
            )
            refusal, state, row = held_credit_write(review, review_key, cur.fetchone(), entry)
            if refusal or row is None:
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
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        tenant_id, review_id, review_key["execution_id"], review_key["obligation_id"],
                        review_key["payment_id"], review_key["currency"], review_key["expected_amount"],
                        *columns, "{}", "[]", sim_time, sim_time,
                    ),
                )
            else:
                cur.execute(
                    "UPDATE held_credit_reviews SET state = %s, postings = %s, follow_up = %s, follow_up_state = %s, "
                    "updated_at = %s WHERE tenant_id = %s AND review_id = %s",
                    (*columns, sim_time, tenant_id, review_id),
                )
            return None, state, True

        result: tuple[str | None, str, bool] = self._run_in_tx(_op, commit_if=lambda res: bool(res[2]))
        return result

    def get_held_credit_review(self, tenant_id: str, review_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM held_credit_reviews WHERE tenant_id = %s AND review_id = %s", (tenant_id, review_id)
            )
            return parsed_review(cur.fetchone())

        found: dict[str, Any] | None = self._run_read(_op)
        return found

    def list_held_credit_reviews(
        self, tenant_id: str | None = None, state: str | None = "OPEN", limit: int = 100
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if tenant_id is not None:
            clauses.append("tenant_id = %s")
            params.append(tenant_id)
        if state == "OPEN":  # needs a person: an undecided review or unacknowledged follow-up credits
            clauses.append("(state = 'OPEN' OR follow_up_state = 'OPEN')")
        elif state is not None:
            clauses.append("state = %s")
            params.append(state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        def _op(cur: Any) -> list[dict[str, Any]]:
            cur.execute(
                f"SELECT * FROM held_credit_reviews {where} ORDER BY opened_at, review_id LIMIT %s",
                (*params, int(limit)),
            )
            rows = [parsed_review(row) for row in cur.fetchall()]
            return [row for row in rows if row is not None]

        found: list[dict[str, Any]] = self._run_read(_op)
        return found

    def atomic_acknowledge_credit_follow_up(self, decision: dict[str, Any], sim_time: int) -> tuple[bool, str | None]:
        """Records a verified acknowledgement of follow-up credits; see the SQLite engine."""
        tenant_id = decision["tenant_id"]

        def _op(cur: Any) -> tuple[bool, str | None]:
            self._read_registry_state_in_tx(cur, lock=True)
            cur.execute(
                "SELECT * FROM held_credit_reviews WHERE tenant_id = %s AND review_id = %s FOR UPDATE",
                (tenant_id, decision["review_id"]),
            )
            review = parsed_review(cur.fetchone())
            refusal = follow_up_acknowledgement_refusal(review, decision)
            if refusal or review is None:
                return False, refusal or "REVIEW_NOT_FOUND"
            cur.execute(
                "UPDATE held_credit_reviews SET follow_up = %s, follow_up_state = 'DONE', follow_up_decisions = %s, "
                "updated_at = %s WHERE tenant_id = %s AND review_id = %s",
                (
                    json.dumps(acknowledged_follow_up(review, decision, sim_time), sort_keys=True, default=str),
                    json.dumps([*review["follow_up_decisions"], decision], sort_keys=True, default=str),
                    sim_time, tenant_id, decision["review_id"],
                ),
            )
            return True, None

        result: tuple[bool, str | None] = self._run_in_tx(_op, commit_if=lambda res: bool(res[0]))
        return result

    def atomic_decide_held_credit_review(
        self, decision: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, int, int]:
        """Applies a verified reviewer decision in one transaction; see the SQLite engine."""
        tenant_id, exec_id, obligation_id = decision["tenant_id"], decision["execution_id"], decision["obligation_id"]

        def _op(cur: Any) -> tuple[bool, str | None, int, int]:
            # A decision may race a late exact posting or a second reviewer; registry_state serializes them, as in
            # atomic_resolve_customer_credit(). It precedes every plain SELECT (MySQL REPEATABLE READ snapshot).
            self._read_registry_state_in_tx(cur, lock=True)
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT * FROM held_credit_reviews WHERE tenant_id = %s AND review_id = %s FOR UPDATE",
                (tenant_id, decision["review_id"]),
            )
            review = parsed_review(cur.fetchone())
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, exec_id, obligation_id),
            )
            obligation = cur.fetchone()
            refusal = held_credit_review_refusal(review, obligation, decision)
            if refusal or review is None:
                return False, refusal or "REVIEW_NOT_FOUND", 0, 0
            state = "APPROVED" if decision["decision"] == "APPROVE" else "REJECTED"
            new_auth_rev, new_ev_rev = int(ex["auth_revision"]), int(ex["evidence_revision"])
            if state == "APPROVED":
                held = {p["credit_effect_id"]: p for p in review["postings"]}
                records = [
                    held_posting_evidence_record(review, held[credit], sim_time)
                    for credit in decision["cited_credit_effect_ids"]
                ]
                for record in records:
                    cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = %s", (record["evidence_id"],))
                    same_id_row = cur.fetchone()
                    cur.execute(
                        """
                        SELECT tenant_id, execution_id, stable_operation_id, effect_or_outcome, resource_scope
                        FROM effect_evidence WHERE tenant_id = %s AND stable_operation_id = %s
                        """,
                        (tenant_id, record["stable_operation_id"]),
                    )
                    conflict = issuer_credit_conflict(same_id_row, cur.fetchall(), record, exec_id, obligation_id)
                    if conflict:
                        return False, conflict, 0, 0
                records.append(self._review_decision_record(review, decision, sim_time))
                for record in records:
                    inserted, _ = self._insert_effect_evidence_in_tx(cur, record, default_observed_time=sim_time)
                    new_ev_rev += 1 if inserted else 0
                cur.execute(
                    """
                    UPDATE credit_exposure_ledger
                    SET customer_credit_obligation_state = 'RESOLVED', exposure_revision = exposure_revision + 1,
                        updated_at = %s
                    WHERE tenant_id = %s AND resource_id = %s AND currency = %s
                    """,
                    (sim_time, tenant_id, review["payment_id"], review["currency"]),
                )
                cur.execute(
                    """
                    UPDATE obligations SET state = 'RESOLVED', resolution_verifier = %s, version = version + 1,
                        updated_at = %s
                    WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s
                    """,
                    (MANUAL_REVIEW_VERIFIER, sim_time, tenant_id, exec_id, obligation_id),
                )
                new_auth_rev += 1
                cur.execute(
                    "UPDATE executions SET auth_revision = %s, evidence_revision = %s, updated_at = %s "
                    "WHERE tenant_id = %s AND execution_id = %s",
                    (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id),
                )
            cur.execute(
                "UPDATE held_credit_reviews SET state = %s, decision = %s, decided_at = %s, updated_at = %s "
                "WHERE tenant_id = %s AND review_id = %s",
                (state, json.dumps(decision, sort_keys=True, default=str), sim_time, sim_time,
                 tenant_id, decision["review_id"]),
            )
            return True, None, new_auth_rev, new_ev_rev

        result: tuple[bool, str | None, int, int] = self._run_in_tx(_op, commit_if=lambda res: bool(res[0]))
        return result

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
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM refund_trace_references "
                "WHERE tenant_id = %s AND reference_type = %s AND reference_value = %s",
                (tenant_id, reference_type, reference_value),
            )
            row = cur.fetchone()
            if row is None or (row["tenant_id"], row["reference_type"], row["reference_value"]) != (
                tenant_id, reference_type, reference_value
            ):
                return None
            d = dict(row)
            d["source_evidence"] = _parse_json(d.get("source_evidence"), {})
            return d

        found: dict[str, Any] | None = self._run_read(_op)
        return found

    def get_processor_refund_confirmation(
        self, tenant_id: str, processor_refund_id: str
    ) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM processor_refund_confirmations WHERE tenant_id = %s AND processor_refund_id = %s",
                (tenant_id, processor_refund_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["confirmed"] = bool(d.get("confirmed", 0))
            d["trace_reference"] = _parse_json(d.get("trace_reference"), None)
            return d

        return self._run_read(_op)

    def atomic_allocate_pending_refund(
        self,
        resource_id: str,
        amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False, None

        def _op(cur: Any) -> tuple[bool, dict[str, Any] | None]:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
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
            new_overlap = new_pending + int(row["processor_refund_confirmed"]) + int(row["policy_counted_issuer_exposure"])
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET refund_pending = %s,
                    retained_overlap_exposure = %s,
                    exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (new_pending, new_overlap, sim_time, row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]),
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

        return self._run_in_tx(_op)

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
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return False, None
        valid_refund_id, resolved_refund_id = self._resolve_processor_refund_id(processor_refund_id, trace_reference)
        if not valid_refund_id:
            return False, None
        normalized_status = str(provider_status or "").strip().upper()

        def _op(cur: Any) -> tuple[bool, dict[str, Any] | None]:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
            )
            if not row:
                return False, None
            existing_trace = _parse_json(row.get("trace_reference"), None)
            trace_json: str | None = (
                json.dumps(dict(trace_reference), sort_keys=True)
                if trace_reference is not None
                else (json.dumps(existing_trace, sort_keys=True) if existing_trace is not None else None)
            )
            receipt_trace_json: str | None = (
                json.dumps(dict(trace_reference), sort_keys=True) if trace_reference is not None else None
            )

            existing_receipt = None
            if resolved_refund_id is not None:
                cur.execute(
                    "SELECT * FROM processor_refund_confirmations WHERE tenant_id = %s AND processor_refund_id = %s FOR UPDATE",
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
                        if receipt_trace_json and not existing_receipt.get("trace_reference"):
                            cur.execute(
                                "UPDATE processor_refund_confirmations SET trace_reference = %s, updated_at = %s WHERE tenant_id = %s AND processor_refund_id = %s",
                                (receipt_trace_json, sim_time, row["tenant_id"], resolved_refund_id),
                            )
                            if not existing_trace:
                                cur.execute(
                                    """
                                    UPDATE credit_exposure_ledger
                                    SET trace_reference = %s, updated_at = %s
                                    WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                                    """,
                                    (receipt_trace_json, sim_time, row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]),
                                )
                                updated = self._select_credit_exposure_in_tx(
                                    cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
                                )
                                return True, self._row_to_credit_exposure_dict(updated) if updated else None
                        return True, self._row_to_credit_exposure_dict(row)

            if normalized_status not in CONFIRMED_PROCESSOR_REFUND_STATUSES:
                if resolved_refund_id is not None:
                    cur.execute(
                        self._dialect.sql_upsert_refund_confirmation(confirmed=False),
                        (
                            row["tenant_id"], resolved_refund_id, row["resource_id"], row["currency"],
                            row["destination_scope"], amount, normalized_status or "UNKNOWN",
                            receipt_trace_json, sim_time,
                        ),
                    )
                cur.execute(
                    """
                    UPDATE credit_exposure_ledger
                    SET processor_status = %s, trace_reference = %s,
                        exposure_revision = exposure_revision + 1, updated_at = %s
                    WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                    """,
                    (
                        normalized_status or "UNKNOWN", trace_json, sim_time,
                        row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"],
                    ),
                )
                updated = self._select_credit_exposure_in_tx(
                    cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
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
                cur.execute(
                    self._dialect.sql_upsert_refund_confirmation(confirmed=True),
                    (
                        row["tenant_id"], resolved_refund_id, row["resource_id"], row["currency"],
                        row["destination_scope"], amount, normalized_status,
                        receipt_trace_json, sim_time, sim_time,
                    ),
                )
            new_overlap = new_pending + new_confirmed + int(row["policy_counted_issuer_exposure"])
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET refund_pending = %s, processor_refund_confirmed = %s,
                    processor_status = %s, trace_reference = %s,
                    retained_overlap_exposure = %s, exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (
                    new_pending, new_confirmed, normalized_status, trace_json, new_overlap, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"],
                ),
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

        return self._run_in_tx(_op)

    def atomic_record_issuer_dispute_overlap(
        self,
        resource_id: str,
        dispute_amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        if isinstance(dispute_amount, bool) or not isinstance(dispute_amount, int) or dispute_amount <= 0:
            return False, None

        def _op(cur: Any) -> tuple[bool, dict[str, Any] | None]:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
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
                SET policy_counted_issuer_exposure = %s,
                    dispute_reconciliation_open = %s,
                    retained_overlap_exposure = %s,
                    exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (
                    counted, self._dialect.bool_true, total_platform + counted, sim_time,
                    row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"],
                ),
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

        return self._run_in_tx(_op)

    def atomic_record_reversal_or_shortfall(
        self,
        resource_id: str,
        reduced_capacity: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
            )
            if not row:
                return None
            new_cap = max(0, int(reduced_capacity))
            allocated = int(row["refund_pending"]) + int(row["processor_refund_confirmed"])
            shortfall = self._dialect.bool_true if (allocated > new_cap or bool(row["shortfall_conflict"])) else self._dialect.bool_false
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET max_allowable_credit = %s, shortfall_conflict = %s,
                    exposure_revision = exposure_revision + 1, updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (new_cap, shortfall, sim_time, row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]),
            )
            if allocated > new_cap:
                cur.execute(
                    """
                    SELECT DISTINCT execution_id, rendered_bytes
                    FROM outbox
                    WHERE tenant_id = %s AND participant_id = 'processor_pay_v1'
                      AND operation = 'refund' AND dispatch_state = 'UNCLAIMED'
                    """,
                    (row["tenant_id"],),
                )
                affected_execs = set()
                for orow in cur.fetchall():
                    try:
                        p = json.loads(_as_text(orow["rendered_bytes"])).get("parameters", {})
                    except (TypeError, ValueError):
                        p = {}
                    if p.get("payment_id") == row["resource_id"]:
                        affected_execs.add(orow["execution_id"])
                for aff_exec_id in sorted(affected_execs):
                    self._ensure_and_read_execution_in_tx(cur, row["tenant_id"], aff_exec_id, sim_time, lock=True)
                    cur.execute(
                        "UPDATE executions SET auth_revision = auth_revision + 1, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                        (sim_time, row["tenant_id"], aff_exec_id),
                    )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
            )
            return self._row_to_credit_exposure_dict(updated) if updated else None

        return self._run_in_tx(_op)

    def atomic_mark_issuer_posting_resolved(
        self,
        resource_id: str,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        def _op(cur: Any) -> tuple[bool, dict[str, Any] | None]:
            row = self._select_credit_exposure_in_tx(
                cur, resource_id, tenant_id=tenant_id, currency=currency, destination_scope=destination_scope, lock=True
            )
            if not row:
                return False, None
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET customer_credit_obligation_state = 'RESOLVED',
                    exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (sim_time, row["tenant_id"], row["resource_id"], row["currency"], row["destination_scope"]),
            )
            updated = self._select_credit_exposure_in_tx(
                cur, row["resource_id"], tenant_id=row["tenant_id"], currency=row["currency"], destination_scope=row["destination_scope"], lock=False
            )
            return True, self._row_to_credit_exposure_dict(updated) if updated else None

        return self._run_in_tx(_op)

    def persist_evidence_lot(self, lot: dict[str, Any], sim_time: int) -> None:
        new_seq = int(lot.get("source_sequence", 1))
        new_state = lot.get("state", "FINAL")
        new_amount = int(lot["amount_minor_units"])

        def _op(cur: Any) -> None:
            cur.execute(
                """
                SELECT lot_id, state, source_sequence, amount_minor_units, subject_scope FROM evidence_lots
                WHERE tenant_id = %s AND source_authority = %s AND source_effect_id = %s AND currency = %s FOR UPDATE
                """,
                (lot["tenant_id"], lot["source_authority"], lot["source_effect_id"], lot["currency"]),
            )
            prev = cur.fetchone()
            cur.execute(
                self._dialect.sql_upsert_evidence_lot(),
                (
                    lot["lot_id"], lot["tenant_id"], lot["source_authority"], lot["source_effect_id"],
                    lot["currency"], json.dumps(lot.get("subject_scope", {}), sort_keys=True),
                    new_amount, new_seq, lot["evidence_id"], new_state,
                    int(lot.get("verification_revision", 1)), sim_time,
                ),
            )
            if prev is not None and new_seq >= int(prev["source_sequence"]):
                cur.execute(
                    "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = %s AND state IN ('RESERVED', 'CONSUMED')",
                    (prev["lot_id"],),
                )
                used = int(cur.fetchone()["used"])
                became_reversed = new_state == "REVERSED" and prev["state"] != "REVERSED"
                reduced_below_allocated = new_amount < int(prev["amount_minor_units"]) and new_amount < used
                if became_reversed or reduced_below_allocated:
                    cur.execute(
                        "SELECT DISTINCT tenant_id, execution_id FROM lot_allocations WHERE lot_id = %s AND state = 'RESERVED'",
                        (prev["lot_id"],),
                    )
                    for aff in cur.fetchall():
                        self._ensure_and_read_execution_in_tx(cur, aff["tenant_id"], aff["execution_id"], sim_time, lock=True)
                        cur.execute(
                            "UPDATE executions SET auth_revision = auth_revision + 1, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                            (sim_time, aff["tenant_id"], aff["execution_id"]),
                        )
                    scope_obj = lot.get("subject_scope") or _parse_json(prev.get("subject_scope"), {})
                    pay_id = scope_obj.get("payment_id") if isinstance(scope_obj, dict) else None
                    if reduced_below_allocated and pay_id:
                        cur.execute(
                            """
                            UPDATE credit_exposure_ledger
                            SET shortfall_conflict = %s, exposure_revision = exposure_revision + 1, updated_at = %s
                            WHERE tenant_id = %s AND resource_id = %s AND currency = %s
                            """,
                            (self._dialect.bool_true, sim_time, lot["tenant_id"], pay_id, lot["currency"]),
                        )

        self._run_in_tx(_op)

    @staticmethod
    def _allocate_lot_in_tx(
        cur: Any,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int,
        required_payment_id: str | None = None,
        required_currency: str | None = None,
    ) -> tuple[bool, str]:
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            return False, "INVALID_ALLOCATION_QUANTITY"
        cur.execute(
            "SELECT * FROM evidence_lots WHERE lot_id = %s AND tenant_id = %s FOR UPDATE",
            (lot_id, tenant_id),
        )
        lot = cur.fetchone()
        if not lot:
            return False, "EVIDENCE_LOT_NOT_FOUND"
        if lot["state"] != "FINAL":
            return False, f"EVIDENCE_LOT_NOT_FINAL: {lot['state']}"
        if required_currency is not None and lot["currency"] != required_currency:
            return False, "EVIDENCE_LOT_CURRENCY_MISMATCH"
        if required_payment_id is not None:
            scope = _parse_json(lot.get("subject_scope"), {})
            if scope.get("payment_id") != required_payment_id:
                return False, "EVIDENCE_LOT_SUBJECT_MISMATCH"
        cur.execute("SELECT state FROM lot_allocations WHERE allocation_id = %s", (allocation_id,))
        if cur.fetchone() is not None:
            return False, "ALLOCATION_ALREADY_EXISTS"
        cur.execute(
            "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = %s AND state IN ('RESERVED', 'CONSUMED')",
            (lot_id,),
        )
        used = int(cur.fetchone()["used"])
        if used + quantity > int(lot["amount_minor_units"]):
            return False, "EVIDENCE_LOT_CAPACITY_EXCEEDED"
        cur.execute(
            """
            INSERT INTO lot_allocations (
                allocation_id, lot_id, tenant_id, execution_id, obligation_id,
                successor_occurrence_id, quantity, state, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'RESERVED', %s, %s)
            """,
            (allocation_id, lot_id, tenant_id, exec_id, obligation_id, successor_occurrence_id, quantity, sim_time, sim_time),
        )
        cur.execute("UPDATE evidence_lots SET lot_revision = lot_revision + 1, updated_at = %s WHERE lot_id = %s", (sim_time, lot_id))
        return True, "ALLOCATED"

    def atomic_allocate_lot(
        self,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int,
    ) -> tuple[bool, str]:
        return self._run_in_tx(
            lambda cur: self._allocate_lot_in_tx(
                cur, allocation_id, lot_id, tenant_id, exec_id, obligation_id, successor_occurrence_id, quantity, sim_time
            )
        )

    def atomic_increase_lot_allocation(
        self,
        allocation_id: str,
        delta_quantity: int,
        sim_time: int,
        tenant_id: str | None = None,
    ) -> tuple[bool, str]:
        if isinstance(delta_quantity, bool) or not isinstance(delta_quantity, int) or delta_quantity <= 0:
            return False, "INVALID_ALLOCATION_QUANTITY"

        def _op(cur: Any) -> tuple[bool, str]:
            if tenant_id is not None:
                cur.execute(
                    "SELECT * FROM lot_allocations WHERE allocation_id = %s AND tenant_id = %s FOR UPDATE",
                    (allocation_id, tenant_id),
                )
            else:
                cur.execute("SELECT * FROM lot_allocations WHERE allocation_id = %s FOR UPDATE", (allocation_id,))
            alloc = cur.fetchone()
            if not alloc:
                return False, "ALLOCATION_NOT_FOUND"
            if alloc["state"] != "RESERVED":
                return False, f"ALLOCATION_NOT_RESERVED: {alloc['state']}"
            cur.execute("SELECT * FROM evidence_lots WHERE lot_id = %s FOR UPDATE", (alloc["lot_id"],))
            lot = cur.fetchone()
            if not lot or lot["state"] != "FINAL":
                return False, "EVIDENCE_LOT_NOT_FINAL"
            cur.execute(
                "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = %s AND state IN ('RESERVED', 'CONSUMED')",
                (alloc["lot_id"],),
            )
            used = int(cur.fetchone()["used"])
            if used + delta_quantity > int(lot["amount_minor_units"]):
                return False, "EVIDENCE_LOT_CAPACITY_EXCEEDED"
            cur.execute(
                "UPDATE lot_allocations SET quantity = quantity + %s, updated_at = %s WHERE allocation_id = %s",
                (delta_quantity, sim_time, allocation_id),
            )
            cur.execute(
                "UPDATE evidence_lots SET lot_revision = lot_revision + 1, updated_at = %s WHERE lot_id = %s",
                (sim_time, alloc["lot_id"]),
            )
            return True, "ALLOCATION_INCREASED"

        return self._run_in_tx(_op)

    def consume_lot_allocation(
        self, tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int
    ) -> int:
        def _op(cur: Any) -> int:
            cur.execute(
                """
                UPDATE lot_allocations SET state = 'CONSUMED', updated_at = %s
                WHERE tenant_id = %s AND execution_id = %s AND successor_occurrence_id = %s AND state = 'RESERVED'
                """,
                (sim_time, tenant_id, exec_id, occurrence_id),
            )
            return int(cur.rowcount)

        return self._run_in_tx(_op)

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
        sim_time: int,
    ) -> tuple[int, int]:
        def _op(cur: Any) -> tuple[int, int, int | None]:
            # The payment's account may be created at this moment; see persist_credit_exposure().
            self._read_registry_state_in_tx(cur, lock=True)
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT * FROM dispute_exposure_estimates WHERE tenant_id = %s AND payment_id = %s AND dispute_id = %s",
                (tenant_id, payment_id, dispute_id),
            )
            saved_dispute = cur.fetchone()
            repeated = is_repeated_dispute(saved_dispute, dispute_amount, currency)
            cur.execute(
                "SELECT state, version FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, exec_id, obligation_id),
            )
            prev_ob = cur.fetchone()
            if repeated and prev_ob is not None:
                # A repeated notice adds no evidence and never reopens the obligation.
                self._apply_saved_disputes_in_tx(cur, tenant_id, payment_id, sim_time, corrected=False)
                return int(ex["auth_revision"]), int(ex["evidence_revision"]), None
            cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = %s", (evidence_record["evidence_id"],))
            same_id_row = cur.fetchone()
            saved_proof = None
            if saved_dispute is not None:
                cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = %s", (saved_dispute["evidence_id"],))
                saved_proof = cur.fetchone()
            refusal = dispute_notice_refusal(saved_dispute, saved_proof, same_id_row, evidence_record, repeated)
            if refusal:
                # Raised inside _run_in_tx, so the transaction is rolled back and nothing is stored.
                raise DisputeNoticeRefused(refusal)
            ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                cur, evidence_record, default_observed_time=sim_time
            )
            new_ev_rev = int(ex["evidence_revision"]) + (1 if ev_inserted else 0)

            cur.execute(
                self._dialect.sql_upsert_dispute_estimate(),
                (tenant_id, payment_id, dispute_id, dispute_amount, currency, evidence_record["evidence_id"], sim_time, sim_time),
            )
            self._apply_saved_disputes_in_tx(
                cur, tenant_id, payment_id, sim_time, corrected=saved_dispute is not None and not repeated
            )
            old_state = prev_ob["state"] if prev_ob else None
            next_ver = (int(prev_ob["version"]) + 1) if prev_ob else 1
            cur.execute(
                self._dialect.sql_upsert_dispute_obligation(),
                (
                    tenant_id, exec_id, obligation_id,
                    json.dumps({"payment_id": payment_id, "dispute_id": dispute_id}, sort_keys=True),
                    subject_set_digest, obligation_id, next_ver, sim_time,
                ),
            )
            should_bump = old_state is None or old_state != "ACTIVE"
            new_auth_rev = int(ex["auth_revision"]) + (1 if should_bump else 0)
            cur.execute(
                "UPDATE executions SET auth_revision = %s, evidence_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id),
            )
            return new_auth_rev, new_ev_rev, assigned_ev_seq

        new_auth_rev, new_ev_rev, assigned_seq = self._run_in_tx(_op)
        if assigned_seq is not None:
            evidence_record["observation_sequence"] = assigned_seq
        return new_auth_rev, new_ev_rev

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
        def _op(cur: Any) -> tuple[bool, str | None, int, int, int | None]:
            # One bank credit may arrive in parallel for two executions or two payments, which share no other
            # row, so registry_state serializes them (first in the lock order, as in Gate 1 and Gate 2). It must
            # precede the first plain SELECT: under MySQL REPEATABLE READ that SELECT fixes the snapshot, which
            # would hide a credit applied while waiting.
            self._read_registry_state_in_tx(cur, lock=True)
            ex = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s FOR UPDATE",
                (tenant_id, exec_id, obligation_id),
            )
            existing_ob = cur.fetchone()
            if existing_ob is not None:
                if existing_ob["obligation_type"] != "CUSTOMER_CREDIT":
                    return False, "OBLIGATION_TYPE_NOT_CUSTOMER_CREDIT", 0, 0, None
                if existing_ob["subject_set_digest"] and existing_ob["subject_set_digest"] != subject_set_digest:
                    return False, "OBLIGATION_SUBJECT_SCOPE_MISMATCH", 0, 0, None
            trace_matched = False
            if trace_reference is not None:
                # Read after registry_state is locked, so a reference recorded meanwhile by another worker is seen.
                cur.execute(
                    "SELECT * FROM refund_trace_references "
                    "WHERE tenant_id = %s AND reference_type = %s AND reference_value = %s",
                    (tenant_id, *trace_reference),
                )
                refusal = trace_reference_refusal(
                    cur.fetchone(), tenant_id, trace_reference, payment_id, exec_id, obligation_id
                )
                if refusal:
                    return False, refusal, 0, 0, None
                trace_matched = True
            if require_unambiguous and not trace_matched:
                # Read after registry_state is locked, so a refund resolved meanwhile by another worker is seen.
                cur.execute(
                    """
                    SELECT tenant_id, execution_id, obligation_id, obligation_type, subject_set_digest,
                           subject_scope, state
                    FROM obligations
                    WHERE tenant_id = %s AND obligation_type = 'CUSTOMER_CREDIT'
                    """,
                    (tenant_id,),
                )
                # One read gives both the open refunds and the registered ones: with READ COMMITTED, two reads
                # could miss a refund registered between them.
                credit_obligations = cur.fetchall()
                cur.execute(
                    """
                    SELECT tenant_id, execution_id, participant_id, operation, dispatch_state, rendered_bytes
                    FROM outbox
                    WHERE tenant_id = %s AND participant_id = 'processor_pay_v1' AND operation = 'refund'
                    """,
                    (tenant_id,),
                )
                # Another open refund of the payment, or a sent refund registered nowhere, may own the credit.
                if ambiguous_credit_claimants(
                    credit_obligations, tenant_id, payment_id, subject_set_digest, exec_id, obligation_id
                ) or unregistered_refund_claimants(
                    cur.fetchall(), credit_obligations, tenant_id, payment_id, subject_set_digest, exec_id
                ):
                    return False, "AMBIGUOUS_CREDIT_HELD", 0, 0, None
            cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = %s", (evidence_record["evidence_id"],))
            same_id_row = cur.fetchone()
            cur.execute(
                """
                SELECT tenant_id, execution_id, stable_operation_id, effect_or_outcome, resource_scope
                FROM effect_evidence WHERE tenant_id = %s AND stable_operation_id = %s
                """,
                (tenant_id, evidence_record["stable_operation_id"]),
            )
            conflict = issuer_credit_conflict(same_id_row, cur.fetchall(), evidence_record, exec_id, obligation_id)
            if conflict:
                return False, conflict, 0, 0, None
            if existing_ob is not None and existing_ob["state"] == "RESOLVED" and same_id_row is None:
                # Closed already (by its own posting or a reviewer): another credit is not applied to it again.
                return False, "REFUND_ALREADY_RESOLVED", 0, 0, None
            ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                cur, evidence_record, default_observed_time=sim_time
            )
            new_ev_rev = int(ex["evidence_revision"]) + (1 if ev_inserted else 0)
            cur.execute(
                """
                UPDATE credit_exposure_ledger
                SET customer_credit_obligation_state = 'RESOLVED',
                    exposure_revision = exposure_revision + 1,
                    updated_at = %s
                WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                """,
                (sim_time, tenant_id, payment_id, currency, destination_scope),
            )
            old_state = existing_ob["state"] if existing_ob else None
            next_ver = (int(existing_ob["version"]) + 1) if existing_ob else 1
            cur.execute(
                self._dialect.sql_upsert_customer_credit_obligation(),
                (
                    tenant_id, exec_id, obligation_id,
                    json.dumps({"payment_id": payment_id, "destination_scope": destination_scope}, sort_keys=True),
                    subject_set_digest, obligation_id, next_ver, sim_time,
                ),
            )
            new_auth_rev = int(ex["auth_revision"]) + (1 if old_state != "RESOLVED" else 0)
            cur.execute(
                "UPDATE executions SET auth_revision = %s, evidence_revision = %s, updated_at = %s WHERE tenant_id = %s AND execution_id = %s",
                (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id),
            )
            # The refund closed on its own exact posting: a review of earlier held postings has nothing left.
            cur.execute(
                "UPDATE held_credit_reviews SET state = 'CLOSED_BY_POSTING', decided_at = %s, updated_at = %s "
                "WHERE tenant_id = %s AND execution_id = %s AND obligation_id = %s AND state IN ('OPEN', 'REJECTED')",
                (sim_time, sim_time, tenant_id, exec_id, obligation_id),
            )
            return True, None, new_auth_rev, new_ev_rev, assigned_ev_seq

        ok, err, auth_rev, ev_rev, assigned_seq = self._run_in_tx(_op, commit_if=lambda res: bool(res[0]))
        if ok and assigned_seq is not None:
            evidence_record["observation_sequence"] = assigned_seq
        return ok, err, auth_rev, ev_rev

    # =========================================================================
    # GATE 1, GATE 2, OUTBOX, WATERMARKS & TRUST REGISTRY
    # =========================================================================
    @staticmethod
    def _row_to_outbox_dict(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["rendered_bytes"] = _as_text(d.get("rendered_bytes", ""))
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

    def _release_outbox_reservations_in_tx(
        self, cur: Any, row: dict[str, Any], tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int
    ) -> dict[str, Any] | None:
        cur.execute(
            """
            UPDATE lot_allocations SET state = 'RELEASED', updated_at = %s
            WHERE tenant_id = %s AND execution_id = %s AND successor_occurrence_id = %s AND state = 'RESERVED'
            """,
            (sim_time, tenant_id, exec_id, occurrence_id),
        )
        if row["participant_id"] != "processor_pay_v1" or row["operation"] != "refund":
            return None
        try:
            blocked_params = json.loads(_as_text(row["rendered_bytes"])).get("parameters", {})
        except (TypeError, ValueError):
            blocked_params = {}
        b_pay, b_amt = str(blocked_params.get("payment_id", "")), blocked_params.get("amount")
        b_cur = blocked_params.get("currency")
        b_dest = blocked_params.get("destination_scope")
        if not (b_pay and isinstance(b_amt, int) and not isinstance(b_amt, bool) and b_amt > 0):
            return None
        cur.execute(
            "SELECT * FROM credit_exposure_ledger WHERE tenant_id = %s AND resource_id = %s FOR UPDATE",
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
        new_pending = max(0, int(xr["refund_pending"]) - b_amt)
        cur.execute(
            """
            UPDATE credit_exposure_ledger
            SET refund_pending = %s,
                retained_overlap_exposure = %s,
                exposure_revision = exposure_revision + 1,
                updated_at = %s
            WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
            """,
            (
                new_pending,
                new_pending + int(xr["processor_refund_confirmed"]) + int(xr["policy_counted_issuer_exposure"]),
                sim_time,
                xr["tenant_id"], xr["resource_id"], xr["currency"], xr["destination_scope"],
            ),
        )
        return {
            "tenant_id": xr["tenant_id"],
            "payment_id": xr["resource_id"],
            "currency": xr["currency"],
            "destination_scope": xr["destination_scope"],
        }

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
        require_registered_refund_obligation: bool = False,
    ) -> dict[str, Any]:
        def _op(cur: Any) -> dict[str, Any]:
            # Deterministic lock order: registry_state -> executions -> exposure -> lots -> outbox
            reg = self._read_registry_state_in_tx(cur, lock=True)
            exec_row = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            if token_revisions["trust_epoch"] != reg["trust_registry_epoch"]:
                return {"success": False, "error": "TRUST_REGISTRY_EPOCH_MISMATCH"}
            if token_revisions["auth_revision"] != int(exec_row["auth_revision"]):
                return {"success": False, "error": "TOKEN_AUTH_REVISION_MISMATCH"}
            if token_revisions["evidence_revision"] != int(exec_row["evidence_revision"]):
                return {"success": False, "error": "TOKEN_EVIDENCE_REVISION_MISMATCH"}
            if token_revisions["verifier_revision"] != reg["verifier_revision"]:
                return {"success": False, "error": "TOKEN_VERIFIER_REVISION_MISMATCH"}
            if token_revisions["graph_revision"] != int(exec_row["graph_revision"]):
                return {"success": False, "error": "TOKEN_GRAPH_REVISION_MISMATCH"}
            if token_revisions["policy_revision"] != reg["policy_revision"]:
                return {"success": False, "error": "TOKEN_POLICY_REVISION_MISMATCH"}
            if token_revisions["manifest_revision"] != reg["manifest_revision"]:
                return {"success": False, "error": "TOKEN_MANIFEST_REVISION_MISMATCH"}

            cur.execute(
                "SELECT 1 FROM consumed_tokens WHERE issuer = %s AND token_id = %s FOR UPDATE",
                (token_issuer, token_id),
            )
            if cur.fetchone() is not None:
                return {"success": False, "error": "TOKEN_ALREADY_CONSUMED"}

            lookup_occ = token_id if key_by_token else occurrence_id
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s FOR UPDATE",
                (tenant_id, exec_id, lookup_occ),
            )
            existing_db = cur.fetchone()
            if existing_db is not None:
                existing = self._row_to_outbox_dict(existing_db)
                if existing["request_digest"] == row["request_digest"] and existing["participant_id"] == row["participant_id"]:
                    cur.execute(
                        "INSERT INTO consumed_tokens (issuer, token_id, occurrence_id, request_digest, consumed_at) VALUES (%s, %s, %s, %s, %s)",
                        (token_issuer, token_id, lookup_occ, row["request_digest"], sim_time),
                    )
                    return {"success": True, "outbox_record": existing, "status": "EXISTING_REUSED"}
                return {"success": False, "error": "BINDING_CONFLICT"}

            cur.execute("SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s", (tenant_id, exec_id))
            obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}
            if is_financial_refund and require_registered_refund_obligation:
                # A refund is registered before it is dispatched, so its bank credit always has an owner.
                refusal = refund_obligation_refusal(obs.values(), payment_id)
                if refusal:
                    return {"success": False, "error": refusal}

            exposure_rev = 1
            if is_financial_refund:
                for ob_id, ob in obs.items():
                    is_dispute_ob = ob.get("obligation_type") == "DISPUTE_RECONCILIATION" or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                    if is_dispute_ob and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                        return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}

                cur.execute(
                    "SELECT * FROM credit_exposure_ledger WHERE tenant_id = %s AND resource_id = %s FOR UPDATE",
                    (tenant_id, payment_id),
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
                            return {"success": False, "error": "CREDIT_EXPOSURE_CURRENCY_MISMATCH"}
                    if req_dest is not None:
                        matched_rows = [r for r in matched_rows if r["destination_scope"] == req_dest]
                        if not matched_rows:
                            return {"success": False, "error": "CREDIT_EXPOSURE_DESTINATION_MISMATCH"}
                    exp_row = matched_rows[0]
                else:
                    cur.execute("SELECT 1 FROM credit_exposure_ledger WHERE resource_id = %s LIMIT 1", (payment_id,))
                    if cur.fetchone() is not None:
                        return {"success": False, "error": "CREDIT_EXPOSURE_TENANT_MISMATCH"}
                    if require_initialized_exposure:
                        return {"success": False, "error": "PAYMENT_EXPOSURE_NOT_INITIALIZED"}
                    cur.execute("SELECT 1 FROM credit_exposure_ledger WHERE tenant_id = %s LIMIT 1", (tenant_id,))
                    if cur.fetchone() is not None:
                        return {"success": False, "error": "PAYMENT_EXPOSURE_NOT_INITIALIZED"}

                if exp_row:
                    if exp_row["dispute_reconciliation_open"] or exp_row["shortfall_conflict"]:
                        return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}
                    total_used = (
                        int(exp_row["refund_pending"])
                        + int(exp_row["processor_refund_confirmed"])
                        + int(exp_row["policy_counted_issuer_exposure"])
                    )
                    if total_used + refund_amount > int(exp_row["max_allowable_credit"]):
                        return {"success": False, "error": "CREDIT_EXPOSURE_CAP_EXCEEDED"}
                    new_pending = int(exp_row["refund_pending"]) + refund_amount
                    new_overlap = new_pending + int(exp_row["processor_refund_confirmed"]) + int(exp_row["policy_counted_issuer_exposure"])
                    exposure_rev = int(exp_row["exposure_revision"]) + 1
                    cur.execute(
                        """
                        UPDATE credit_exposure_ledger
                        SET refund_pending = %s, retained_overlap_exposure = %s,
                            exposure_revision = %s, updated_at = %s
                        WHERE tenant_id = %s AND resource_id = %s AND currency = %s AND destination_scope = %s
                        """,
                        (
                            new_pending, new_overlap, exposure_rev, sim_time,
                            exp_row["tenant_id"], exp_row["resource_id"], exp_row["currency"], exp_row["destination_scope"],
                        ),
                    )

                lot_id = params.get("evidence_lot_id")
                cur.execute("SELECT lot_id, subject_scope FROM evidence_lots WHERE tenant_id = %s", (tenant_id,))
                governed = any(_parse_json(lr.get("subject_scope"), {}).get("payment_id") == payment_id for lr in cur.fetchall())
                if governed and not lot_id:
                    return {"success": False, "error": "EVIDENCE_LOT_REQUIRED_FOR_PAYMENT"}
                if lot_id:
                    ok_lot, lot_reason = self._allocate_lot_in_tx(
                        cur,
                        allocation_id=f"alloc::{tenant_id}::{exec_id}::{occurrence_id}",
                        lot_id=str(lot_id), tenant_id=tenant_id, exec_id=exec_id,
                        obligation_id=row.get("blocking_obligation_id") or "CUSTOMER_CREDIT",
                        successor_occurrence_id=occurrence_id,
                        quantity=refund_amount, sim_time=sim_time,
                        required_payment_id=payment_id, required_currency=params.get("currency"),
                    )
                    if not ok_lot:
                        return {"success": False, "error": lot_reason.split(":")[0], "details": lot_reason}

            req_edge_id = row.get("required_edge_id")
            b_ob_id = row.get("blocking_obligation_id")

            if is_notification:
                if completion_requested:
                    for target_ob in _designated_blocking_obligations(b_ob_id):
                        ob_rec = obs.get(target_ob)
                        if not ob_rec:
                            return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": target_ob}
                        if ob_rec["state"] != "RESOLVED":
                            return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": target_ob, "current_state": ob_rec["state"]}
                    if not b_ob_id:
                        for other_id, other_ob in obs.items():
                            if other_ob.get("obligation_type") in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                                continue
                            if other_ob.get("state") != "RESOLVED":
                                return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": other_id, "current_state": other_ob.get("state")}
                else:
                    if not req_edge_id:
                        return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK"}
                    cur.execute(
                        """
                        SELECT * FROM edge_satisfaction_links
                        WHERE tenant_id = %s AND execution_id = %s AND edge_id = %s
                          AND (successor_occurrence_id = %s OR successor_occurrence_id = '*')
                        ORDER BY CASE WHEN successor_occurrence_id = %s THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                        """,
                        (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id),
                    )
                    link_row = cur.fetchone()
                    if not link_row:
                        return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                    if int(link_row["valid_until"]) <= sim_time:
                        return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}
                    if "ticket_id" in params and link_row["ticket_id"] and params["ticket_id"] != link_row["ticket_id"]:
                        return {"success": False, "error": "SATISFACTION_LINK_TICKET_MISMATCH"}
                    if "assigned_owner" in params and link_row["assigned_owner"] and params["assigned_owner"] != link_row["assigned_owner"]:
                        return {"success": False, "error": "SATISFACTION_LINK_OWNER_MISMATCH"}
                    if "subject_set_digest" in params and link_row["subject_digest"] and params["subject_set_digest"] != link_row["subject_digest"]:
                        return {"success": False, "error": "SATISFACTION_LINK_SUBJECT_MISMATCH"}
                    compiled_dep = self._get_compiled_dep_constraints_in_tx(cur, tenant_id, exec_id, link_row["obligation_id"])
                    if compiled_dep:
                        if compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                            return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                        rendered_tpl_id = params.get("template_id")
                        if not rendered_tpl_id:
                            try:
                                rendered_tpl_id = json.loads(_as_text(row["rendered_bytes"])).get("parameters", {}).get("template_id")
                            except (TypeError, ValueError):
                                rendered_tpl_id = None
                        if compiled_dep.get("required_template_id") and rendered_tpl_id != compiled_dep["required_template_id"]:
                            return {"success": False, "error": "COMPILED_TEMPLATE_CONSTRAINT_MISMATCH"}
                        status_val = params.get("status_code") or params.get("status")
                        if compiled_dep.get("required_status_code") and status_val != compiled_dep["required_status_code"]:
                            return {"success": False, "error": "COMPILED_STATUS_CODE_CONSTRAINT_MISMATCH"}
                    row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(link_row["valid_until"]))
                    target_pending_ob = b_ob_id or link_row["original_obligation_id"]
                    if target_pending_ob:
                        pend_ob = obs.get(target_pending_ob)
                        if pend_ob and pend_ob["state"] == "RESOLVED":
                            return {"success": False, "error": "ORIGINAL_OBLIGATION_ALREADY_RESOLVED", "obligation_id": target_pending_ob}
                        row["blocking_obligation_id"] = target_pending_ob

            if not is_notification and req_edge_id:
                cur.execute(
                    """
                    SELECT * FROM edge_satisfaction_links
                    WHERE tenant_id = %s AND execution_id = %s AND edge_id = %s
                      AND (successor_occurrence_id = %s OR successor_occurrence_id = '*')
                    ORDER BY CASE WHEN successor_occurrence_id = %s THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                    """,
                    (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id),
                )
                gen_link = cur.fetchone()
                if not gen_link:
                    return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                if int(gen_link["valid_until"]) <= sim_time:
                    return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}
                compiled_dep = self._get_compiled_dep_constraints_in_tx(cur, tenant_id, exec_id, gen_link["obligation_id"])
                if compiled_dep and compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                    return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(gen_link["valid_until"]))
                if not row.get("blocking_obligation_id") and gen_link["original_obligation_id"]:
                    row["blocking_obligation_id"] = gen_link["original_obligation_id"]
            elif not is_notification and not is_financial_refund and b_ob_id:
                ob_rec = obs.get(b_ob_id)
                if not ob_rec:
                    return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": b_ob_id}
                if ob_rec["state"] != "RESOLVED":
                    return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": b_ob_id, "current_state": ob_rec["state"]}

            guards = {
                "auth_rev": int(exec_row["auth_revision"]),
                "evidence_rev": int(exec_row["evidence_revision"]),
                "trust_epoch": reg["trust_registry_epoch"],
                "verifier_rev": reg["verifier_revision"],
                "graph_rev": int(exec_row["graph_revision"]),
                "policy_rev": reg["policy_revision"],
                "manifest_rev": reg["manifest_revision"],
                "exposure_rev": exposure_rev,
            }
            row["guards"] = guards
            row["occurrence_id"] = lookup_occ

            cur.execute(
                """
                INSERT INTO outbox (
                    tenant_id, execution_id, occurrence_id, token_id, operation,
                    request_digest, rendered_bytes, participant_id, action_key,
                    stable_operation_id, owner_epoch, validity_mode, dispatch_deadline,
                    dispatch_state, remote_effect_state, recovery_state, outcome_state,
                    required_edge_id, blocking_obligation_id,
                    auth_rev, evidence_rev, trust_epoch, verifier_rev,
                    graph_rev, policy_rev, manifest_rev, exposure_rev,
                    claim_generation, retry_count, checked_revisions, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    tenant_id, exec_id, lookup_occ, token_id, row["operation"],
                    row["request_digest"], row["rendered_bytes"], row["participant_id"], row["action_key"],
                    row.get("stable_operation_id", f"op_{tenant_id}_{exec_id}_{occurrence_id}"),
                    int(exec_row["owner_epoch"]),
                    row["validity_mode"], row["dispatch_deadline"], row["dispatch_state"],
                    row.get("remote_effect_state", "UNEXECUTED"),
                    row.get("recovery_state", "NONE"),
                    row.get("outcome_state", "UNCLAIMED"),
                    row.get("required_edge_id"), row.get("blocking_obligation_id"),
                    guards["auth_rev"], guards["evidence_rev"], guards["trust_epoch"], guards["verifier_rev"],
                    guards["graph_rev"], guards["policy_rev"], guards["manifest_rev"], guards["exposure_rev"],
                    row.get("claim_generation", 0), 0, "{}", sim_time,
                ),
            )
            cur.execute(
                "INSERT INTO consumed_tokens (issuer, token_id, occurrence_id, request_digest, consumed_at) VALUES (%s, %s, %s, %s, %s)",
                (token_issuer, token_id, lookup_occ, row["request_digest"], sim_time),
            )
            return {"success": True, "outbox_record": row, "status": "NEW_CREATED"}

        # A Gate 1 refusal rolls back reservations as well as the token and outbox.
        # Gate 2 uses its normal commit to durably mark and release stale requests.
        return self._run_in_tx(_op, commit_if=lambda result: result["success"])

    def atomic_gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        disable_gate2_guards: bool = False,
    ) -> dict[str, Any]:
        def _op(cur: Any) -> dict[str, Any]:
            # Deterministic lock order: registry_state -> executions -> outbox
            reg = self._read_registry_state_in_tx(cur, lock=True)
            exec_row = self._ensure_and_read_execution_in_tx(cur, tenant_id, exec_id, sim_time, lock=True)
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s FOR UPDATE",
                (tenant_id, exec_id, occurrence_id),
            )
            db_row = cur.fetchone()
            if not db_row:
                return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}

            row = self._row_to_outbox_dict(db_row)
            if row["dispatch_state"] != "UNCLAIMED":
                return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": row["dispatch_state"]}

            checked_revs = {
                "auth_rev": int(exec_row["auth_revision"]),
                "evidence_rev": int(exec_row["evidence_revision"]),
                "trust_epoch": reg["trust_registry_epoch"],
                "verifier_rev": reg["verifier_revision"],
                "graph_rev": int(exec_row["graph_revision"]),
                "policy_rev": reg["policy_revision"],
                "manifest_rev": reg["manifest_revision"],
            }

            def _block_unclaimed(error_code: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
                cur.execute(
                    """
                    UPDATE outbox
                    SET dispatch_state = 'STALE_BLOCKED', checked_at = %s, checked_revisions = %s
                    WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s
                      AND dispatch_state = 'UNCLAIMED'
                    """,
                    (sim_time, json.dumps(checked_revs, sort_keys=True), tenant_id, exec_id, occurrence_id),
                )
                if cur.rowcount != 1:
                    return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}
                self._release_outbox_reservations_in_tx(cur, row, tenant_id, exec_id, occurrence_id, sim_time)
                resp: dict[str, Any] = {"success": False, "error": error_code, "state": "STALE_BLOCKED"}
                if extra:
                    resp.update(extra)
                return resp

            if not disable_gate2_guards:
                if sim_time >= int(row["dispatch_deadline"]):
                    return _block_unclaimed("DEADLINE_EXPIRED")
                guards = row["guards"]
                if (
                    guards["auth_rev"] != int(exec_row["auth_revision"])
                    or guards["evidence_rev"] != int(exec_row["evidence_revision"])
                    or guards["trust_epoch"] != reg["trust_registry_epoch"]
                    or guards.get("verifier_rev", 1) != reg["verifier_revision"]
                    or guards.get("graph_rev", 1) != int(exec_row["graph_revision"])
                    or guards.get("policy_rev", 1) != reg["policy_revision"]
                    or guards.get("manifest_rev", 1) != reg["manifest_revision"]
                ):
                    return _block_unclaimed("REVISION_GUARD_FAILED", {"stored_guards": guards, "current_guards": checked_revs})

                req_edge_id = row.get("required_edge_id")
                if req_edge_id:
                    cur.execute(
                        """
                        SELECT * FROM edge_satisfaction_links
                        WHERE tenant_id = %s AND execution_id = %s AND edge_id = %s
                          AND (successor_occurrence_id = %s OR successor_occurrence_id = '*')
                        ORDER BY CASE WHEN successor_occurrence_id = %s THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                        """,
                        (tenant_id, exec_id, req_edge_id, occurrence_id, occurrence_id),
                    )
                    link_row = cur.fetchone()
                    if not link_row or int(link_row["valid_until"]) <= sim_time:
                        return _block_unclaimed("SATISFACTION_LINK_INVALIDATED")

                envelope = json.loads(_as_text(row["rendered_bytes"]))
                stored_params = envelope.get("parameters", {})
                op_name = row["operation"]
                cur.execute("SELECT * FROM obligations WHERE tenant_id = %s AND execution_id = %s", (tenant_id, exec_id))
                obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}

                if row["participant_id"] == "processor_pay_v1" and op_name == "refund":
                    for ob_id, ob in obs.items():
                        is_disp = ob.get("obligation_type") == "DISPUTE_RECONCILIATION" or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                        if is_disp and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                            return _block_unclaimed("BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")
                    pay_id = stored_params.get("payment_id", "")
                    if pay_id:
                        cur.execute(
                            "SELECT * FROM credit_exposure_ledger WHERE tenant_id = %s AND resource_id = %s FOR UPDATE",
                            (tenant_id, pay_id),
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
                            if (
                                int(exp_row["refund_pending"])
                                + int(exp_row["processor_refund_confirmed"])
                                + int(exp_row["policy_counted_issuer_exposure"])
                                > int(exp_row["max_allowable_credit"])
                            ):
                                return _block_unclaimed("CREDIT_EXPOSURE_CAP_EXCEEDED_AT_CLAIM")

                lot_ref = stored_params.get("evidence_lot_id") if (row["participant_id"] == "processor_pay_v1" and op_name == "refund") else None
                if lot_ref:
                    cur.execute(
                        """
                        SELECT a.state AS a_state, a.lot_id AS lot_id, l.state AS l_state, l.amount_minor_units AS cap
                        FROM lot_allocations a
                        JOIN evidence_lots l ON l.lot_id = a.lot_id
                        WHERE a.tenant_id = %s AND a.execution_id = %s AND a.successor_occurrence_id = %s
                        """,
                        (tenant_id, exec_id, occurrence_id),
                    )
                    lr = cur.fetchone()
                    if not lr or lr["a_state"] != "RESERVED" or lr["l_state"] != "FINAL":
                        return _block_unclaimed("EVIDENCE_LOT_ALLOCATION_INVALID")
                    cur.execute(
                        "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = %s AND state IN ('RESERVED', 'CONSUMED')",
                        (lr["lot_id"],),
                    )
                    if int(cur.fetchone()["used"]) > int(lr["cap"]):
                        return _block_unclaimed("EVIDENCE_LOT_SHORTFALL_CONFLICT")

                b_id = row.get("blocking_obligation_id")
                if bool(envelope.get("template_is_completion")) or is_completion_intent(op_name, stored_params):
                    for target_ob in _designated_blocking_obligations(b_id):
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
                    blocked_rec = obs.get(b_id)
                    if not blocked_rec or blocked_rec["state"] != "RESOLVED":
                        return _block_unclaimed("BLOCKED_BY_ORIGINAL_OBLIGATION")

            cur.execute(
                """
                UPDATE outbox
                SET dispatch_state = 'CLAIMED', claimed_at = %s, checked_at = %s,
                    checked_revisions = %s, claim_generation = claim_generation + 1
                WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s
                  AND dispatch_state = 'UNCLAIMED'
                """,
                (sim_time, sim_time, json.dumps(checked_revs, sort_keys=True), tenant_id, exec_id, occurrence_id),
            )
            if cur.rowcount != 1:
                return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s",
                (tenant_id, exec_id, occurrence_id),
            )
            return {"success": True, "outbox_record": self._row_to_outbox_dict(cur.fetchone())}

        # Commit durable CLAIMED and STALE_BLOCKED transitions (including released reservations),
        # but roll back no-op rejections (e.g. OUTBOX_ROW_NOT_FOUND) to avoid phantom execution rows.
        return self._run_in_tx(
            _op,
            commit_if=lambda result: bool(result["success"]) or result.get("state") == "STALE_BLOCKED",
        )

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
        def _op(cur: Any) -> dict[str, Any]:
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s FOR UPDATE",
                (tenant_id, exec_id, occurrence_id),
            )
            db_row = cur.fetchone()
            if not db_row:
                return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}
            row = self._row_to_outbox_dict(db_row)
            if row["dispatch_state"] not in ("CLAIMED", "DISPATCHED_PENDING"):
                return {"success": False, "error": "CANNOT_DISPATCH_UNCLAIMED_ROW", "current_state": row["dispatch_state"]}
            cur.execute(
                """
                UPDATE outbox
                SET dispatch_state = 'DISPATCHED',
                    dispatched_at = COALESCE(%s, dispatched_at),
                    remote_effect_state = COALESCE(%s, remote_effect_state),
                    outcome_state = COALESCE(%s, outcome_state)
                WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s
                  AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING')
                """,
                (sim_time, remote_effect_state, outcome_state, tenant_id, exec_id, occurrence_id),
            )
            if cur.rowcount != 1:
                return {"success": False, "error": "CANNOT_DISPATCH_UNCLAIMED_ROW", "current_state": row["dispatch_state"]}
            released_exposure_scope: dict[str, Any] | None = None
            if release_reservations:
                released_exposure_scope = self._release_outbox_reservations_in_tx(
                    cur, row, tenant_id, exec_id, occurrence_id, sim_time
                )
            elif consume_lot:
                cur.execute(
                    """
                    UPDATE lot_allocations SET state = 'CONSUMED', updated_at = %s
                    WHERE tenant_id = %s AND execution_id = %s AND successor_occurrence_id = %s AND state = 'RESERVED'
                    """,
                    (sim_time, tenant_id, exec_id, occurrence_id),
                )
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s",
                (tenant_id, exec_id, occurrence_id),
            )
            return {
                "success": True,
                "outbox_record": self._row_to_outbox_dict(cur.fetchone()),
                "released_exposure_scope": released_exposure_scope,
            }

        return self._run_in_tx(_op)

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
        increment_retry: bool = False,
    ) -> bool:
        where_extra = " AND dispatch_state = 'UNCLAIMED'" if require_unclaimed else ""
        retry_expr = "retry_count = retry_count + 1," if increment_retry else ""

        def _op(cur: Any) -> bool:
            cur.execute(
                f"""
                UPDATE outbox
                SET dispatch_state = %s,
                    claimed_at = COALESCE(%s, claimed_at),
                    dispatched_at = COALESCE(%s, dispatched_at),
                    remote_effect_state = COALESCE(%s, remote_effect_state),
                    recovery_state = COALESCE(%s, recovery_state),
                    {retry_expr}
                    outcome_state = COALESCE(%s, outcome_state)
                WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s{where_extra}
                """,
                (
                    new_state, claimed_at, dispatched_at,
                    remote_effect_state, recovery_state, outcome_state,
                    tenant_id, exec_id, occurrence_id,
                ),
            )
            return cur.rowcount == 1

        return self._run_in_tx(_op)

    def get_outbox_row(self, tenant_id: str, exec_id: str, occurrence_id: str) -> dict[str, Any] | None:
        def _op(cur: Any) -> dict[str, Any] | None:
            cur.execute(
                "SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s",
                (tenant_id, exec_id, occurrence_id),
            )
            row = cur.fetchone()
            return self._row_to_outbox_dict(row) if row else None

        return self._run_read(_op)

    def get_claimed_outbox_row_for_participant(
        self,
        participant_id: str,
        operation: str | None = None,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        allow_unknown_retry: bool = False,
    ) -> dict[str, Any] | None:
        unknown_guard = "" if allow_unknown_retry else " AND outcome_state != 'UNKNOWN' AND remote_effect_state != 'UNKNOWN'"

        def _op(cur: Any) -> dict[str, Any] | None:
            if tenant_id and exec_id and occurrence_id:
                cur.execute(
                    f"""
                    SELECT * FROM outbox
                    WHERE tenant_id = %s AND execution_id = %s AND occurrence_id = %s
                      AND participant_id = %s
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                    """,
                    (tenant_id, exec_id, occurrence_id, participant_id),
                )
            elif operation:
                cur.execute(
                    f"""
                    SELECT * FROM outbox
                    WHERE participant_id = %s AND operation = %s
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                    """,
                    (participant_id, operation),
                )
            else:
                cur.execute(
                    f"""
                    SELECT * FROM outbox
                    WHERE participant_id = %s
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING'){unknown_guard}
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                    """,
                    (participant_id,),
                )
            row = cur.fetchone()
            return self._row_to_outbox_dict(row) if row else None

        return self._run_read(_op)

    def list_outbox_occurrences(self, tenant_id: str, exec_id: str) -> list[dict[str, Any]]:
        def _op(cur: Any) -> list[dict[str, Any]]:
            cur.execute("SELECT * FROM outbox WHERE tenant_id = %s AND execution_id = %s", (tenant_id, exec_id))
            return [self._row_to_outbox_dict(r) for r in cur.fetchall()]

        return self._run_read(_op)

    def is_token_consumed(self, token_id: str, issuer: str | None = None) -> bool:
        def _op(cur: Any) -> bool:
            if issuer is not None:
                cur.execute("SELECT 1 FROM consumed_tokens WHERE issuer = %s AND token_id = %s", (issuer, token_id))
            else:
                cur.execute("SELECT 1 FROM consumed_tokens WHERE token_id = %s", (token_id,))
            return cur.fetchone() is not None

        return self._run_read(_op)

    def get_verifier_watermark(self, participant_id: str, subject_key: str) -> tuple[int, int]:
        def _op(cur: Any) -> tuple[int, int]:
            cur.execute(
                "SELECT max_observation_seq, max_owner_epoch FROM verifier_watermarks WHERE participant_id = %s AND subject_key = %s",
                (participant_id, subject_key),
            )
            row = cur.fetchone()
            if not row:
                return 0, 0
            return int(row["max_observation_seq"]), int(row["max_owner_epoch"])

        return self._run_read(_op)

    def advance_verifier_watermark(
        self,
        participant_id: str,
        subject_key: str,
        observation_seq: int | None = None,
        owner_epoch: int | None = None,
        sim_time: int = 0,
    ) -> tuple[bool, str]:
        if observation_seq is None and owner_epoch is None:
            return True, "UNCHANGED"

        def _op(cur: Any) -> tuple[bool, str]:
            cur.execute(
                "SELECT max_observation_seq, max_owner_epoch FROM verifier_watermarks WHERE participant_id = %s AND subject_key = %s FOR UPDATE",
                (participant_id, subject_key),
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
                self._dialect.sql_upsert_verifier_watermark(),
                (participant_id, subject_key, new_seq, new_ep, sim_time),
            )
            return True, "ADVANCED"

        return self._run_in_tx(_op)

    def is_signing_key_revoked(self, participant_id: str, key_id: str) -> bool:
        def _op(cur: Any) -> bool:
            cur.execute(
                "SELECT status FROM trust_keys WHERE participant_id = %s AND key_id = %s",
                (participant_id, key_id),
            )
            row = cur.fetchone()
            return bool(row is not None and row["status"] == "REVOKED")

        return self._run_read(_op)

    def revoke_signing_key(
        self, participant_id: str, key_id: str, reason: str = "", sim_time: int = 0
    ) -> int:
        def _op(cur: Any) -> int:
            self._read_registry_state_in_tx(cur, lock=True)
            cur.execute(self._dialect.sql_upsert_trust_key(), (participant_id, key_id, sim_time, reason, sim_time))
            cur.execute(
                "UPDATE registry_state SET trust_registry_epoch = trust_registry_epoch + 1, updated_at = %s WHERE registry_key = 'GLOBAL'",
                (sim_time,),
            )
            cur.execute("SELECT trust_registry_epoch FROM registry_state WHERE registry_key = 'GLOBAL'")
            row = cur.fetchone()
            return int(row["trust_registry_epoch"]) if row else 1

        return self._run_in_tx(_op)
