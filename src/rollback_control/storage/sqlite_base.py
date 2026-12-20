"""
SQLite Core Storage Base: connection lifecycle, migrations, transactional helpers,
authoritative registry state, executions, compiled plans, obligations, qualification links,
inverse plans, append-only effect evidence, and atomic obligation resolution.
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

from rollback_control.core.observability import (
    METRIC_STORAGE_BUSY_RETRIES,
    SafeTelemetrySink,
    TelemetrySink,
    emit_structured_log,
    wrap_telemetry,
)
from rollback_control.storage.schema import SQLITE_DDL

CONFIRMED_PROCESSOR_REFUND_STATUSES = frozenset({"SUCCEEDED", "COMPLETED"})

_STORAGE_LOGGER = logging.getLogger("rollback_control.storage.sqlite")


# Obligation types that may be closed without a verifier. Every other type, including an unknown one, needs proof.
PROOF_FREE_OBLIGATION_TYPES = frozenset({"DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"})
UNVERIFIED_RESOLUTION_ERROR = "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED"
CUSTOMER_CREDIT_RESOLUTION_ERROR = "CUSTOMER_CREDIT_REQUIRES_ISSUER_POSTING_VERIFICATION"


def merged_obligation(existing: Any, ob_type: str, state: str, preserve_state: bool) -> tuple[str, str]:
    """
    Type and state to store when an obligation is written again.

    Its type can change only from one that needs no proof to one that does, never back. A RESOLVED state reached
    without proof is not kept across that change. Runs inside the writing transaction, so closing an obligation
    that needs proof by naming a proof-free type is refused here even if its type was corrected a moment ago.
    `existing` is the stored row, read (and locked) in the same transaction.
    """
    if existing is None:
        return ob_type, state
    old_type, old_state = existing["obligation_type"], existing["state"]
    if old_type in PROOF_FREE_OBLIGATION_TYPES and ob_type not in PROOF_FREE_OBLIGATION_TYPES:
        return ob_type, old_state if preserve_state and old_state != "RESOLVED" else state
    if preserve_state:
        return old_type, old_state
    if state == "RESOLVED" and ob_type in PROOF_FREE_OBLIGATION_TYPES and old_type not in PROOF_FREE_OBLIGATION_TYPES:
        raise ValueError(UNVERIFIED_RESOLUTION_ERROR)
    return old_type, state


def saved_dispute_exposure(saved_disputes: Any, currency: str) -> int:
    """
    Total amount of a payment's saved disputes in `currency`, from rows read in the writing transaction.

    Amounts in another currency cannot be added up; such a dispute still blocks the payment.
    """
    return sum(
        int(row["amount_minor_units"]) for row in saved_disputes if str(row["currency"]).upper() == currency.upper()
    )


def warn_about_uncounted_disputes(saved_disputes: Any, currency: str, tenant_id: str, payment_id: str) -> None:
    """Alerts that a dispute blocks an account in another currency, so its amount is missing from the exposure."""
    uncounted = [row for row in saved_disputes if str(row["currency"]).upper() != currency.upper()]
    if uncounted:
        emit_structured_log(
            logging.getLogger("rollback_control.storage"),
            logging.WARNING,
            "DISPUTE_CURRENCY_MISMATCH",
            tenant_id=tenant_id,
            payment_id=payment_id,
            account_currency=currency,
            dispute_ids=[row["dispute_id"] for row in uncounted],
        )


def is_repeated_dispute(saved: Any, amount: int, currency: str) -> bool:
    """True if this dispute is already saved with the same amount and currency. `saved` is its stored row or None."""
    return (
        saved is not None
        and int(saved["amount_minor_units"]) == amount
        and str(saved["currency"]).upper() == currency.upper()
    )


def issuer_credit_conflict(
    row_with_same_evidence_id: Any,
    tenant_evidence_rows: Any,
    evidence_record: dict[str, Any],
    exec_id: str,
    obligation_id: str,
) -> str | None:
    """
    Decides, inside the resolving transaction, whether an issuer credit may resolve this obligation.

    One bank credit proves one refund ([0066]), so a credit already applied to another execution or obligation
    is refused. An evidence_id that already names a different record is refused too, because the append-only
    insert would skip the new proof. Delivering the same credit for the same obligation again is accepted.
    Ids are compared here, not in SQL, because MySQL's default collation ignores case.
    """
    def _is_same_credit(row: Any) -> bool:
        return all(
            row[key] == evidence_record[key] for key in ("tenant_id", "stable_operation_id", "effect_or_outcome")
        )

    for row in tenant_evidence_rows:
        if not _is_same_credit(row):
            continue
        scope = row["resource_scope"]
        if not isinstance(scope, dict):
            scope = json.loads(scope) if scope else {}
        # Rows written before obligation_id was recorded are matched on their execution alone.
        if row["execution_id"] != exec_id or scope.get("obligation_id", obligation_id) != obligation_id:
            return "ISSUER_CREDIT_ALREADY_APPLIED"
    if row_with_same_evidence_id is not None and not _is_same_credit(row_with_same_evidence_id):
        return "EVIDENCE_ID_CONFLICT"
    return None


class SQLiteBase:
    def __init__(self, db_path: str = ":memory:", telemetry: TelemetrySink | None = None):
        self.db_path = db_path
        self.telemetry: SafeTelemetrySink = wrap_telemetry(telemetry)
        if db_path != ":memory:" and not str(db_path).startswith("file:"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        try:
            self._init_db()
        except BaseException:
            self.conn.close()  # e.g. not a SQLite file: do not keep the user's file locked (Windows)
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _init_db(self):
        with self._lock:
            self.conn.execute("PRAGMA foreign_keys = ON")
            self.conn.execute("PRAGMA busy_timeout = 15000")
            if self.db_path != ":memory:" and not str(self.db_path).startswith("file:"):
                self.conn.execute("PRAGMA journal_mode = WAL")
                self.conn.execute("PRAGMA synchronous = FULL")
            self.conn.executescript(SQLITE_DDL)
            # Lightweight forward migration for database files created before original_obligation_id existed.
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(obligations)").fetchall()}
            if "original_obligation_id" not in cols:
                self.conn.execute("ALTER TABLE obligations ADD COLUMN original_obligation_id TEXT NOT NULL DEFAULT ''")
            # Forward migration for legacy credit_exposure_ledger tables with single-column PK (resource_id).
            exp_info = self.conn.execute("PRAGMA table_info(credit_exposure_ledger)").fetchall()
            pk_cols = [r[1] for r in exp_info if int(r[5]) > 0]
            if pk_cols == ["resource_id"]:
                self._begin_immediate()
                try:
                    self.conn.execute("ALTER TABLE credit_exposure_ledger RENAME TO _credit_exposure_ledger_old")
                    self.conn.execute("""
                        CREATE TABLE credit_exposure_ledger (
                            resource_id TEXT NOT NULL,
                            tenant_id TEXT NOT NULL DEFAULT 'tenant_mkt',
                            currency TEXT NOT NULL,
                            destination_scope TEXT NOT NULL DEFAULT 'default_customer_dest',
                            max_allowable_credit INTEGER NOT NULL,
                            refund_pending INTEGER NOT NULL DEFAULT 0,
                            processor_refund_confirmed INTEGER NOT NULL DEFAULT 0,
                            policy_counted_issuer_exposure INTEGER NOT NULL DEFAULT 0,
                            retained_overlap_exposure INTEGER NOT NULL DEFAULT 0,
                            dispute_reconciliation_open INTEGER NOT NULL DEFAULT 0,
                            shortfall_conflict INTEGER NOT NULL DEFAULT 0,
                            processor_status TEXT NOT NULL DEFAULT 'NONE',
                            trace_reference TEXT NOT NULL DEFAULT '',
                            customer_credit_obligation_state TEXT NOT NULL DEFAULT 'OPEN',
                            exposure_revision INTEGER NOT NULL DEFAULT 1,
                            updated_at INTEGER NOT NULL,
                            PRIMARY KEY (tenant_id, resource_id, currency, destination_scope)
                        )
                    """)
                    self.conn.execute("""
                        INSERT INTO credit_exposure_ledger (
                            resource_id, tenant_id, currency, destination_scope,
                            max_allowable_credit, refund_pending, processor_refund_confirmed,
                            policy_counted_issuer_exposure, retained_overlap_exposure,
                            dispute_reconciliation_open, shortfall_conflict,
                            processor_status, trace_reference, customer_credit_obligation_state,
                            exposure_revision, updated_at
                        )
                        SELECT resource_id, tenant_id, currency, destination_scope,
                               max_allowable_credit, refund_pending, processor_refund_confirmed,
                               policy_counted_issuer_exposure, retained_overlap_exposure,
                               dispute_reconciliation_open, shortfall_conflict,
                               processor_status, trace_reference, customer_credit_obligation_state,
                               exposure_revision, updated_at
                        FROM _credit_exposure_ledger_old
                    """)
                    self.conn.execute("DROP TABLE _credit_exposure_ledger_old")
                    self.conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_exposure_resource ON credit_exposure_ledger (resource_id, tenant_id)"
                    )
                    self.conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback()
                    raise
            # Forward migration for legacy consumed_tokens tables with single-column PK (token_id).
            tok_info = self.conn.execute("PRAGMA table_info(consumed_tokens)").fetchall()
            tok_pk_cols = [r[1] for r in tok_info if int(r[5]) > 0]
            if tok_pk_cols == ["token_id"]:
                self._begin_immediate()
                try:
                    self.conn.execute("ALTER TABLE consumed_tokens RENAME TO _consumed_tokens_old")
                    self.conn.execute("""
                        CREATE TABLE consumed_tokens (
                            issuer TEXT NOT NULL DEFAULT 'COORDINATOR_AUTHORITY',
                            token_id TEXT NOT NULL,
                            occurrence_id TEXT NOT NULL,
                            request_digest TEXT NOT NULL DEFAULT '',
                            consumed_at INTEGER NOT NULL,
                            PRIMARY KEY (issuer, token_id)
                        )
                    """)
                    self.conn.execute("""
                        INSERT INTO consumed_tokens (issuer, token_id, occurrence_id, request_digest, consumed_at)
                        SELECT 'COORDINATOR_AUTHORITY', token_id, occurrence_id, request_digest, consumed_at
                        FROM _consumed_tokens_old
                    """)
                    self.conn.execute("DROP TABLE _consumed_tokens_old")
                    self.conn.execute("COMMIT")
                except Exception:
                    self._safe_rollback()
                    raise
            # Forward migration for legacy effect_evidence tables lacking UNIQUE(tenant_id, execution_id, observation_sequence).
            has_ev_seq_unique = False
            for idx_row in self.conn.execute("PRAGMA index_list(effect_evidence)").fetchall():
                if int(idx_row[2]) != 1:  # unique flag
                    continue
                idx_name = str(idx_row[1]).replace('"', '""')
                idx_cols = [
                    str(c[2])
                    for c in sorted(
                        self.conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall(),
                        key=lambda r: int(r[0]),
                    )
                ]
                if idx_cols == ["tenant_id", "execution_id", "observation_sequence"]:
                    has_ev_seq_unique = True
                    break
            if not has_ev_seq_unique:
                self.conn.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_effect_evidence_tenant_exec_seq
                        ON effect_evidence (tenant_id, execution_id, observation_sequence)
                    """
                )
            self.conn.execute("""
                INSERT OR IGNORE INTO registry_state (
                    registry_key, auth_revision, evidence_revision, trust_registry_epoch,
                    verifier_revision, policy_revision, manifest_revision, graph_revision, owner_epoch, updated_at
                ) VALUES ('GLOBAL', 1, 1, 1, 1, 1, 1, 1, 1, 0)
            """)

    def _safe_rollback(self) -> None:
        """Rolls back the active transaction only when one is open, preventing masked OperationalErrors."""
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")
            emit_structured_log(_STORAGE_LOGGER, logging.DEBUG, "SQLITE_TX_ROLLBACK", db_path=self.db_path)

    def _begin_immediate(self, max_busy_retries: int = 5) -> None:
        """Starts a SQLite BEGIN IMMEDIATE transaction with bounded exponential backoff on transient SQLITE_BUSY."""
        for attempt in range(max_busy_retries + 1):
            try:
                self.conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                is_busy = "locked" in msg or "busy" in msg
                if not is_busy or attempt >= max_busy_retries:
                    if is_busy:
                        self.telemetry.increment(
                            METRIC_STORAGE_BUSY_RETRIES,
                            tags={"outcome": "exhausted"},
                        )
                        emit_structured_log(
                            _STORAGE_LOGGER,
                            logging.ERROR,
                            "SQLITE_BUSY_RETRIES_EXHAUSTED",
                            db_path=self.db_path,
                            attempts=attempt + 1,
                            error=str(exc),
                        )
                    raise
                self.telemetry.increment(
                    METRIC_STORAGE_BUSY_RETRIES,
                    tags={"outcome": "retrying"},
                )
                emit_structured_log(
                    _STORAGE_LOGGER,
                    logging.WARNING,
                    "SQLITE_BUSY_RETRY",
                    db_path=self.db_path,
                    attempt=attempt + 1,
                    max_busy_retries=max_busy_retries,
                )
                time.sleep(0.005 * (2 ** attempt) + random.uniform(0.0, 0.005))

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        """Thread-safe transactional context manager with safe rollback and transient SQLITE_BUSY retry."""
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                yield cur
                if self.conn.in_transaction:
                    self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def close(self):
        with self._lock, contextlib.suppress(sqlite3.Error):
            self.conn.close()

    def health_check(self) -> dict[str, Any]:
        """Verifies connectivity and schema readiness for diagnostics (`rollback-control doctor`)."""
        t0 = time.monotonic()
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT COUNT(*) AS cnt FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
            row = cur.fetchone()
            table_count = int(row["cnt"]) if row else 0
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "backend": "memory" if self.db_path == ":memory:" else "sqlite",
            "target": self.db_path,
            "table_count": table_count,
            "latency_ms": latency_ms,
        }

    # =========================================================================
    # AUTHORITATIVE REGISTRY STATE (Claim 6, 18, [0045])
    # =========================================================================
    def _read_registry_state_in_tx(self) -> dict[str, int]:
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM registry_state WHERE registry_key = 'GLOBAL'")
        row = cur.fetchone()
        if row:
            return dict(row)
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
        with self._lock:
            return self._read_registry_state_in_tx()

    def update_registry_state(self, **kwargs):
        if not kwargs:
            return
        allowed = {
            "auth_revision", "evidence_revision", "trust_registry_epoch",
            "verifier_revision", "policy_revision", "manifest_revision",
            "graph_revision", "owner_epoch", "updated_at"
        }
        fields = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values())
        with self._lock:
            self._begin_immediate()
            try:
                self.conn.execute(
                    f"UPDATE registry_state SET {set_clause} WHERE registry_key = 'GLOBAL'",
                    values
                )
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def _ensure_and_read_execution_in_tx(self, tenant_id: str, exec_id: str, sim_time: int = 0) -> dict[str, Any]:
        """
        Ensures a durable per-execution row exists in `executions` and returns it inside an open
        transaction. Execution-scoped revisions (auth_revision, evidence_revision, graph_revision,
        owner_epoch) are isolated per (tenant_id, execution_id), separate from shared global
        registries (trust_registry_epoch, verifier_revision, policy_revision, manifest_revision)
        (P7 fix, Claims 1(c), 1(f), 1(g), 6, 18, [0045]).
        """
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM executions WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
        row = cur.fetchone()
        if row:
            return dict(row)
        reg = self._read_registry_state_in_tx()
        self.conn.execute("""
            INSERT OR IGNORE INTO executions (
                tenant_id, execution_id, policy_version,
                graph_revision, policy_revision, manifest_revision, verifier_revision,
                auth_revision, evidence_revision, trust_epoch, owner_epoch,
                decision, confirmation_status, created_at, updated_at
            ) VALUES (?, ?, '2026-11-14', 1, ?, ?, ?, 1, 1, ?, 1, 'UNSET', 'UNCONFIRMED', ?, ?)
        """, (
            tenant_id, exec_id,
            reg["policy_revision"], reg["manifest_revision"], reg["verifier_revision"],
            reg["trust_registry_epoch"], sim_time, sim_time
        ))
        cur.execute("SELECT * FROM executions WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
        return dict(cur.fetchone())

    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> dict[str, int]:
        """Returns the authoritative combined revision vector (per-execution + shared registry)."""
        with self._lock:
            reg = self._read_registry_state_in_tx()
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM executions WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            ex = cur.fetchone()
            if ex:
                return {
                    "auth_revision": ex["auth_revision"],
                    "evidence_revision": ex["evidence_revision"],
                    "graph_revision": ex["graph_revision"],
                    "owner_epoch": ex["owner_epoch"],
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

    def update_execution_revisions(self, tenant_id: str, exec_id: str, sim_time: int = 0, **kwargs):
        allowed = {"auth_revision", "evidence_revision", "graph_revision", "owner_epoch"}
        fields = {k: int(v) for k, v in kwargs.items() if k in allowed and v is not None}
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = [*fields.values(), sim_time, tenant_id, exec_id]
        with self._lock:
            self._begin_immediate()
            try:
                self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                self.conn.execute(
                    f"UPDATE executions SET {set_clause}, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                    values
                )
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def advance_owner_epoch(self, tenant_id: str, exec_id: str, expected_epoch: int, sim_time: int) -> tuple[bool, int]:
        """Conditional per-execution owner-epoch bump ([0024], Claim 7, P7 fix)."""
        with self._lock:
            self._begin_immediate()
            try:
                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                if ex["owner_epoch"] != expected_epoch:
                    self._safe_rollback()
                    return False, ex["owner_epoch"]
                new_epoch = expected_epoch + 1
                cur = self.conn.execute(
                    """
                    UPDATE executions
                    SET owner_epoch = ?, updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ? AND owner_epoch = ?
                    """,
                    (new_epoch, sim_time, tenant_id, exec_id, expected_epoch)
                )
                if cur.rowcount != 1:
                    self._safe_rollback()
                    return False, ex["owner_epoch"]
                self.conn.execute("COMMIT")
                return True, new_epoch
            except Exception:
                self._safe_rollback()
                raise

    # =========================================================================
    # EXECUTIONS, COMPILED PLANS & EVENTS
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
        confirmation_status: str = "UNCONFIRMED"
    ):
        with self._lock:
            self._begin_immediate()
            try:
                self.conn.execute("""
                    INSERT INTO executions (
                        tenant_id, execution_id, policy_version,
                        graph_revision, policy_revision, manifest_revision, verifier_revision,
                        auth_revision, evidence_revision, trust_epoch, owner_epoch,
                        decision, confirmation_status, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id) DO UPDATE SET
                        graph_revision=excluded.graph_revision,
                        policy_revision=excluded.policy_revision,
                        manifest_revision=excluded.manifest_revision,
                        verifier_revision=excluded.verifier_revision,
                        auth_revision=excluded.auth_revision,
                        evidence_revision=excluded.evidence_revision,
                        trust_epoch=excluded.trust_epoch,
                        owner_epoch=excluded.owner_epoch,
                        decision=CASE WHEN executions.decision IN ('COMMIT', 'ABORT') THEN executions.decision ELSE excluded.decision END,
                        confirmation_status=excluded.confirmation_status,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, exec_id, policy_ver,
                    graph_rev, policy_rev, manifest_rev, verifier_rev,
                    auth_rev, evidence_rev, trust_epoch, owner_epoch,
                    decision, confirmation_status, sim_time, sim_time
                ))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def get_execution(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM executions WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            row = cur.fetchone()
            return dict(row) if row else None

    def persist_compiled_plan(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        sim_time: int
    ):
        with self._lock:
            self._begin_immediate()
            try:
                self.conn.execute("""
                    INSERT INTO compiled_plans (
                        tenant_id, execution_id, graph_revision, policy_revision,
                        manifest_revision, compilation_digest, plan_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id, graph_revision) DO UPDATE SET
                        policy_revision=excluded.policy_revision,
                        manifest_revision=excluded.manifest_revision,
                        compilation_digest=excluded.compilation_digest,
                        plan_json=excluded.plan_json
                """, (
                    tenant_id, exec_id, graph_revision, policy_revision,
                    manifest_revision, compilation_digest,
                    json.dumps(plan_payload, sort_keys=True), sim_time
                ))
                self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                self.conn.execute("""
                    UPDATE executions
                    SET graph_revision = MAX(graph_revision, ?),
                        policy_revision = ?,
                        manifest_revision = ?,
                        updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ?
                """, (graph_revision, policy_revision, manifest_revision, sim_time, tenant_id, exec_id))
                # Shared registries only ever advance monotonically; never downgrade or touch global graph_revision (P7 fix)
                self.conn.execute("""
                    UPDATE registry_state
                    SET policy_revision = MAX(policy_revision, ?),
                        manifest_revision = MAX(manifest_revision, ?),
                        updated_at = ?
                    WHERE registry_key = 'GLOBAL'
                """, (policy_revision, manifest_revision, sim_time))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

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
        """
        Persists `compiled_plans`, `executions` revision sync, `registry_state` monotonic revision
        advance, and ALL compiled obligations (original-effect + dependency obligations) inside
        ONE atomic BEGIN IMMEDIATE transaction, preventing partial compilation state on crash.
        """
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO compiled_plans (
                    tenant_id, execution_id, graph_revision, policy_revision,
                    manifest_revision, compilation_digest, plan_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, execution_id, graph_revision) DO UPDATE SET
                    policy_revision=excluded.policy_revision,
                    manifest_revision=excluded.manifest_revision,
                    compilation_digest=excluded.compilation_digest,
                    plan_json=excluded.plan_json
                """,
                (
                    tenant_id,
                    exec_id,
                    graph_revision,
                    policy_revision,
                    manifest_revision,
                    compilation_digest,
                    json.dumps(plan_payload, sort_keys=True),
                    sim_time,
                ),
            )
            self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
            cur.execute(
                """
                UPDATE executions
                SET graph_revision = MAX(graph_revision, ?),
                    policy_revision = ?,
                    manifest_revision = ?,
                    updated_at = ?
                WHERE tenant_id = ? AND execution_id = ?
                """,
                (graph_revision, policy_revision, manifest_revision, sim_time, tenant_id, exec_id),
            )
            cur.execute(
                """
                UPDATE registry_state
                SET policy_revision = MAX(policy_revision, ?),
                    manifest_revision = MAX(manifest_revision, ?),
                    updated_at = ?
                WHERE registry_key = 'GLOBAL'
                """,
                (policy_revision, manifest_revision, sim_time),
            )

            persisted_obligations: dict[str, dict[str, Any]] = {}
            for ob in obligations:
                ob_id = ob["obligation_id"]
                cur.execute(
                    "SELECT obligation_type, state FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, ob_id),
                )
                existing_row = cur.fetchone()
                effective_type, effective_state = merged_obligation(
                    existing_row, ob["ob_type"], ob["state"], preserve_existing_state
                )
                cur.execute(
                    """
                    INSERT INTO obligations (
                        tenant_id, execution_id, obligation_id, obligation_type,
                        subject_scope, subject_set_digest, predecessor_id, successor_id,
                        predicate_name, state, resolution_verifier, accepted_alternatives,
                        original_obligation_id, owner_id, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                        obligation_type=excluded.obligation_type,
                        state=excluded.state,
                        subject_scope=excluded.subject_scope,
                        subject_set_digest=CASE WHEN excluded.subject_set_digest != '' THEN excluded.subject_set_digest ELSE obligations.subject_set_digest END,
                        accepted_alternatives=CASE WHEN excluded.accepted_alternatives != '[]' THEN excluded.accepted_alternatives ELSE obligations.accepted_alternatives END,
                        original_obligation_id=CASE WHEN excluded.original_obligation_id != '' THEN excluded.original_obligation_id ELSE obligations.original_obligation_id END,
                        version=excluded.version,
                        owner_id=excluded.owner_id,
                        updated_at=excluded.updated_at
                    """,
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
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, ob_id),
                )
                ob_row = cur.fetchone()
                if ob_row is not None:
                    d = dict(ob_row)
                    d["subject_scope"] = (
                        json.loads(d["subject_scope"]) if isinstance(d["subject_scope"], str) else d["subject_scope"]
                    )
                    d["accepted_alternatives"] = (
                        json.loads(d.get("accepted_alternatives", "[]"))
                        if isinstance(d.get("accepted_alternatives"), str)
                        else d.get("accepted_alternatives", [])
                    )
                    persisted_obligations[ob_id] = d

            reg = self._read_registry_state_in_tx()
            cur.execute("SELECT * FROM executions WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            ex = cur.fetchone()
            revs = {
                "auth_revision": ex["auth_revision"],
                "evidence_revision": ex["evidence_revision"],
                "graph_revision": ex["graph_revision"],
                "owner_epoch": ex["owner_epoch"],
                "trust_registry_epoch": reg["trust_registry_epoch"],
                "verifier_revision": reg["verifier_revision"],
                "policy_revision": reg["policy_revision"],
                "manifest_revision": reg["manifest_revision"],
            }
            return {"revisions": revs, "obligations": persisted_obligations}

    def get_latest_compiled_plan(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("""
                SELECT * FROM compiled_plans
                WHERE tenant_id = ? AND execution_id = ?
                ORDER BY graph_revision DESC LIMIT 1
            """, (tenant_id, exec_id))
            row = cur.fetchone()
            if row:
                d = dict(row)
                d["plan_json"] = json.loads(d["plan_json"])
                return d
            return None

    def _get_compiled_dep_constraints_in_tx(self, tenant_id: str, exec_id: str, obligation_id: str) -> dict[str, Any] | None:
        """Reads compiled dependency obligation constraints durably from compiled_plans (survives restart, P3 fix)."""
        if not obligation_id:
            return None
        cur = self.conn.cursor()
        cur.execute("""
            SELECT plan_json FROM compiled_plans
            WHERE tenant_id = ? AND execution_id = ?
            ORDER BY graph_revision DESC LIMIT 1
        """, (tenant_id, exec_id))
        row = cur.fetchone()
        if not row:
            return None
        plan = json.loads(row["plan_json"])
        return plan.get("dependency_obligations", {}).get(obligation_id)

    def get_dependency_obligation_constraints(self, tenant_id: str, exec_id: str, obligation_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, obligation_id)

    def append_event_log(self, sim_time: int, source: str, event: str, details: dict[str, Any]):
        with self._lock:
            self._begin_immediate()
            try:
                self.conn.execute(
                    "INSERT INTO event_log (sim_time, source, event, details) VALUES (?, ?, ?, ?)",
                    (sim_time, source, event, json.dumps(details, sort_keys=True))
                )
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def list_event_logs(
        self, sim_time_from: int | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, int(limit))
        with self._lock:
            cur = self.conn.cursor()
            if sim_time_from is not None:
                cur.execute(
                    "SELECT * FROM event_log WHERE sim_time >= ? ORDER BY event_id ASC LIMIT ?",
                    (int(sim_time_from), safe_limit),
                )
            else:
                cur.execute(
                    "SELECT * FROM event_log ORDER BY event_id ASC LIMIT ?",
                    (safe_limit,),
                )
            rows: list[dict[str, Any]] = []
            for r in cur.fetchall():
                d = dict(r)
                d["details"] = json.loads(d["details"]) if isinstance(d.get("details"), str) else d.get("details", {})
                rows.append(d)
            return rows

    # =========================================================================
    # DURABLE SCENARIO & PLAYBOOK RUN TRACES
    # =========================================================================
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
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO run_traces (
                    run_id, tenant_id, execution_id, scenario_slug, mode, status,
                    config_sha256, runtime_config_digest, config_snapshot,
                    provenance, trace_payload, event_log_count, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    config_snapshot = excluded.config_snapshot,
                    provenance = excluded.provenance,
                    trace_payload = excluded.trace_payload,
                    event_log_count = excluded.event_log_count
                """,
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

    @staticmethod
    def _row_to_run_trace_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for jcol in ("config_snapshot", "provenance", "trace_payload"):
            if isinstance(d.get(jcol), str):
                d[jcol] = json.loads(d[jcol])
        return d

    def get_run_trace(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM run_traces WHERE run_id = ?", (run_id,))
            row = cur.fetchone()
            return self._row_to_run_trace_dict(row) if row else None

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
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if execution_id is not None:
            clauses.append("execution_id = ?")
            params.append(execution_id)
        if scenario_slug is not None:
            clauses.append("scenario_slug = ?")
            params.append(scenario_slug)
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                f"SELECT * FROM run_traces{where_sql} ORDER BY created_at_utc DESC LIMIT ?",
                params,
            )
            return [self._row_to_run_trace_dict(r) for r in cur.fetchall()]

    # =========================================================================
    # OBLIGATIONS & ATOMIC QUALIFICATION TRANSACTION (Claim 1(c), 5, 7, 13, 18)
    # =========================================================================
    def persist_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        ob_type: str,
        subject_scope: dict,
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
        original_obligation_id: str = ""
    ) -> int:
        """
        Persists or updates an obligation inside a single BEGIN IMMEDIATE transaction.
        If preserve_existing_state=True (used during graph recompilation, Claim 7/20),
        existing non-OPEN states (e.g., CONFLICT_BLOCKED, RESOLVED) are preserved.
        If bump_auth_on_change=True, atomically increments auth_revision inside the transaction
        when the obligation state changes or when a new blocking obligation is added (Claim 18).
        Returns the resulting authoritative auth_revision.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT obligation_type, state FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id)
                )
                existing_row = cur.fetchone()
                old_state = existing_row["state"] if existing_row else None

                # Preserve existing obligation state across graph recompilation (Claims 7, 20)
                effective_type, effective_state = merged_obligation(existing_row, ob_type, state, preserve_existing_state)

                self.conn.execute("""
                    INSERT INTO obligations (
                        tenant_id, execution_id, obligation_id, obligation_type,
                        subject_scope, subject_set_digest, predecessor_id, successor_id,
                        predicate_name, state, resolution_verifier, accepted_alternatives,
                        original_obligation_id, owner_id, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                        obligation_type=excluded.obligation_type,
                        state=excluded.state,
                        subject_scope=excluded.subject_scope,
                        subject_set_digest=CASE WHEN excluded.subject_set_digest != '' THEN excluded.subject_set_digest ELSE obligations.subject_set_digest END,
                        accepted_alternatives=CASE WHEN excluded.accepted_alternatives != '[]' THEN excluded.accepted_alternatives ELSE obligations.accepted_alternatives END,
                        original_obligation_id=CASE WHEN excluded.original_obligation_id != '' THEN excluded.original_obligation_id ELSE obligations.original_obligation_id END,
                        version=excluded.version,
                        owner_id=excluded.owner_id,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, exec_id, obligation_id, effective_type,
                    json.dumps(subject_scope, sort_keys=True),
                    subject_set_digest, predecessor_id, successor_id,
                    predicate_name, effective_state, resolution_verifier,
                    json.dumps(accepted_alternatives or []),
                    original_obligation_id or "",
                    owner_id, version, sim_time
                ))

                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                result_auth_rev = ex["auth_revision"]

                is_new_blocking = (
                    old_state is None
                    and ob_type in ("DISPUTE_RECONCILIATION", "CONFLICT", "ORIGINAL_EFFECT", "HOST_RECOVERY", "CUSTOMER_CREDIT")
                    and effective_state in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED")
                )
                state_changed = (old_state is not None and old_state != effective_state)

                if new_auth_revision is not None:
                    result_auth_rev = max(ex["auth_revision"] + 1, int(new_auth_revision))
                    self.conn.execute(
                        "UPDATE executions SET auth_revision = ?, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                        (result_auth_rev, sim_time, tenant_id, exec_id)
                    )
                elif bump_auth_on_change and (state_changed or is_new_blocking):
                    result_auth_rev = ex["auth_revision"] + 1
                    self.conn.execute(
                        "UPDATE executions SET auth_revision = ?, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                        (result_auth_rev, sim_time, tenant_id, exec_id)
                    )

                self.conn.execute("COMMIT")
                return result_auth_rev
            except Exception:
                self._safe_rollback()
                raise

    def get_obligation(self, tenant_id: str, exec_id: str, obligation_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("""
                SELECT * FROM obligations
                WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?
            """, (tenant_id, exec_id, obligation_id))
            row = cur.fetchone()
            if row:
                d = dict(row)
                d["subject_scope"] = json.loads(d["subject_scope"]) if isinstance(d["subject_scope"], str) else d["subject_scope"]
                d["accepted_alternatives"] = json.loads(d.get("accepted_alternatives", "[]")) if isinstance(d.get("accepted_alternatives"), str) else d.get("accepted_alternatives", [])
                return d
            return None

    def get_all_obligations(self, tenant_id: str, exec_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            out: dict[str, dict[str, Any]] = {}
            for r in cur.fetchall():
                d = dict(r)
                d["subject_scope"] = json.loads(d["subject_scope"]) if isinstance(d["subject_scope"], str) else d["subject_scope"]
                d["accepted_alternatives"] = json.loads(d.get("accepted_alternatives", "[]")) if isinstance(d.get("accepted_alternatives"), str) else d.get("accepted_alternatives", [])
                out[d["obligation_id"]] = d
            return out

    def atomic_qualify_satisfaction_link(
        self,
        link: dict[str, Any],
        retained_obligation: dict[str, Any] | None,
        evidence_record: dict[str, Any] | None,
        sim_time: int
    ) -> tuple[int, int]:
        """
        Single atomic transaction storing the evidence record (append-only),
        storing the scoped satisfaction link (including obligation_id, ticket_id, assigned_owner),
        retaining the original-effect obligation as unresolved, and atomically advancing
        auth_revision (and evidence_revision) inside BEGIN IMMEDIATE (Claims 1(c), 15, 18, 19; [0043]).
        Returns (new_auth_revision, new_evidence_revision).
        """
        with self._lock:
            self._begin_immediate()
            try:
                ex = self._ensure_and_read_execution_in_tx(link["tenant_id"], link["execution_id"], sim_time)
                new_auth_rev = ex["auth_revision"] + 1
                new_ev_rev = ex["evidence_revision"]
                assigned_ev_seq: int | None = None

                if evidence_record:
                    ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                        evidence_record,
                        default_observed_time=sim_time,
                    )
                    if ev_inserted:
                        new_ev_rev = ex["evidence_revision"] + 1

                self.conn.execute("""
                    INSERT INTO edge_satisfaction_links (
                        tenant_id, execution_id, successor_occurrence_id, edge_id,
                        obligation_id, alternative_id, original_obligation_id,
                        subject_digest, subject_scope, repair_operation_id,
                        evidence_ids, ticket_id, assigned_owner,
                        verification_revision, valid_until, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id, successor_occurrence_id, edge_id) DO UPDATE SET
                        obligation_id=excluded.obligation_id,
                        alternative_id=excluded.alternative_id,
                        subject_digest=excluded.subject_digest,
                        subject_scope=excluded.subject_scope,
                        repair_operation_id=excluded.repair_operation_id,
                        evidence_ids=excluded.evidence_ids,
                        ticket_id=excluded.ticket_id,
                        assigned_owner=excluded.assigned_owner,
                        verification_revision=excluded.verification_revision,
                        valid_until=excluded.valid_until
                """, (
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
                    sim_time
                ))

                if retained_obligation:
                    # Probe 3 / [0043] fix: NEVER downgrade an already RESOLVED original-effect obligation
                    # back to CONFLICT_BLOCKED when a late repair arrives; reject atomically instead.
                    cur_ob = self.conn.execute(
                        "SELECT state FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                        (link["tenant_id"], link["execution_id"], retained_obligation["obligation_id"])
                    )
                    existing_ob_row = cur_ob.fetchone()
                    if existing_ob_row is not None and existing_ob_row["state"] == "RESOLVED":
                        self._safe_rollback()
                        raise ValueError("ORIGINAL_OBLIGATION_ALREADY_RESOLVED")

                    # Repair evidence for an alternative NEVER sets the original obligation to RESOLVED
                    retained_state = retained_obligation.get("state", "OPEN")
                    if retained_state == "RESOLVED":
                        self._safe_rollback()
                        raise ValueError("ORIGINAL_OBLIGATION_ALREADY_RESOLVED")
                    self.conn.execute("""
                        INSERT INTO obligations (
                            tenant_id, execution_id, obligation_id, obligation_type,
                            subject_scope, subject_set_digest, predecessor_id, successor_id,
                            predicate_name, state, resolution_verifier, accepted_alternatives,
                            owner_id, version, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                            state=excluded.state,
                            owner_id=excluded.owner_id,
                            updated_at=excluded.updated_at
                    """, (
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
                        sim_time
                    ))

                self.conn.execute(
                    "UPDATE executions SET auth_revision = ?, evidence_revision = ?, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                    (new_auth_rev, new_ev_rev, sim_time, link["tenant_id"], link["execution_id"])
                )
                self.conn.execute("COMMIT")
                if evidence_record is not None and assigned_ev_seq is not None:
                    evidence_record["observation_sequence"] = assigned_ev_seq
                return new_auth_rev, new_ev_rev
            except Exception:
                if self.conn.in_transaction:
                    self._safe_rollback()
                raise

    def get_satisfaction_link(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        successor_occurrence_id: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            if successor_occurrence_id is not None:
                cur.execute("""
                    SELECT * FROM edge_satisfaction_links
                    WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                      AND (successor_occurrence_id = ? OR successor_occurrence_id = '*')
                    ORDER BY CASE WHEN successor_occurrence_id = ? THEN 0 ELSE 1 END, created_at DESC LIMIT 1
                """, (tenant_id, exec_id, edge_id, successor_occurrence_id, successor_occurrence_id))
            else:
                cur.execute("""
                    SELECT * FROM edge_satisfaction_links
                    WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                    ORDER BY created_at DESC LIMIT 1
                """, (tenant_id, exec_id, edge_id))
            row = cur.fetchone()
            if row:
                d = dict(row)
                d["subject_scope"] = json.loads(d["subject_scope"]) if isinstance(d.get("subject_scope"), str) else d.get("subject_scope", {})
                d["evidence_ids"] = json.loads(d["evidence_ids"]) if isinstance(d.get("evidence_ids"), str) else d.get("evidence_ids", [])
                d["first_dependency_obligation_id"] = d.get("obligation_id", "")
                return d
            return None

    @staticmethod
    def _designated_blocking_obligations(blocking_obligation_id: str | None) -> list[str]:
        """Parse policy-designated blocking residual obligation IDs ([0041], [0102])."""
        if not blocking_obligation_id:
            return ["HOST_RECOVERY_OBLIGATION"]
        parsed = [part.strip() for part in blocking_obligation_id.split(",") if part.strip()]
        return parsed or ["HOST_RECOVERY_OBLIGATION"]


    # =========================================================================
    # INVERSE PLANS & APPEND-ONLY EFFECT EVIDENCE (Claim 12, 18, [0058])
    # =========================================================================
    def persist_inverse_plan(self, plan: dict[str, Any]):
        """Immutable insert (INSERT OR IGNORE): pre-dispatch plans are never rewritten ([0058])."""
        with self._lock:
            self._begin_immediate()
            try:
                self.conn.execute("""
                    INSERT OR IGNORE INTO inverse_plans (
                        plan_id, tenant_id, execution_id, stable_operation_id,
                        participant_id, resource_id, prestate_version, prestate_values,
                        operation_semantics, forward_request_digest, inverse_template,
                        plan_digest, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    plan["plan_id"], plan["tenant_id"], plan["execution_id"], plan["stable_operation_id"],
                    plan["participant_id"], plan["resource_id"], plan["prestate_version"],
                    json.dumps(plan["prestate_values"], sort_keys=True),
                    plan["operation_semantics"], plan["forward_request_digest"],
                    json.dumps(plan["inverse_template"], sort_keys=True),
                    plan["plan_digest"], plan.get("created_at", 0)
                ))
                self.conn.execute("COMMIT")
            except Exception:
                self._safe_rollback()
                raise

    def get_inverse_plan(self, plan_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM inverse_plans WHERE plan_id = ?", (plan_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["prestate_values"] = json.loads(d["prestate_values"]) if isinstance(d["prestate_values"], str) else d["prestate_values"]
            d["inverse_template"] = json.loads(d["inverse_template"]) if isinstance(d["inverse_template"], str) else d["inverse_template"]
            return d

    def _insert_effect_evidence_in_tx(
        self,
        ev: dict[str, Any],
        default_observed_time: int = 0,
    ) -> tuple[bool, int]:
        """
        Inserts an append-only row into `effect_evidence` inside an already-open BEGIN IMMEDIATE
        transaction, atomically assigning `observation_sequence` scoped to `(tenant_id, execution_id)`
        when `ev.get("observation_sequence")` is None.

        Idempotency is scoped strictly to PRIMARY KEY (`evidence_id`) via
        `ON CONFLICT(evidence_id) DO NOTHING`; any explicit collision on
        `UNIQUE(tenant_id, execution_id, observation_sequence)` for a distinct `evidence_id`
        raises `sqlite3.IntegrityError`.

        Returns `(inserted, assigned_observation_sequence)`.
        """
        cur = self.conn.cursor()
        cur.execute(
            "SELECT observation_sequence FROM effect_evidence WHERE evidence_id = ?",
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
                WHERE tenant_id = ? AND execution_id = ?
                """,
                (ev["tenant_id"], ev["execution_id"]),
            )
            row = cur.fetchone()
            assigned_seq = int(row["max_seq"]) + 1 if row else 1
        else:
            if isinstance(explicit_seq, bool) or not isinstance(explicit_seq, int) or explicit_seq <= 0:
                raise ValueError("observation_sequence must be a positive integer")
            assigned_seq = explicit_seq

        cur_ev = self.conn.execute(
            """
            INSERT INTO effect_evidence (
                evidence_id, tenant_id, execution_id, source_id,
                stable_operation_id, request_digest, effect_or_outcome,
                resource_scope, subject_set_digest, resource_version,
                observation_sequence, contract_revision, closure_data,
                key_id, signature, admitted, valid_until, plan_digest_ref,
                payload, observed_time
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(evidence_id) DO NOTHING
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
                1 if ev.get("admitted", True) else 0,
                ev.get("valid_until", 100),
                ev.get("plan_digest_ref", ""),
                json.dumps(ev.get("payload", {}), sort_keys=True),
                ev.get("observed_time", default_observed_time),
            ),
        )
        return cur_ev.rowcount == 1, assigned_seq

    def persist_effect_evidence(self, ev: dict[str, Any], advance_evidence_revision: bool = True) -> int:
        """
        Append-only insert into effect_evidence inside a single BEGIN IMMEDIATE transaction,
        atomically assigning observation_sequence (when omitted/None) and advancing
        evidence_revision in executions when a new evidence record is admitted (Claim 12, 18).
        Returns the resulting authoritative evidence_revision.
        """
        with self._lock:
            self._begin_immediate()
            try:
                ev_inserted, assigned_seq = self._insert_effect_evidence_in_tx(
                    ev,
                    default_observed_time=0,
                )
                ex = self._ensure_and_read_execution_in_tx(ev["tenant_id"], ev["execution_id"], ev.get("observed_time", 0))
                new_ev_rev = ex["evidence_revision"]
                if advance_evidence_revision and ev_inserted:
                    new_ev_rev = ex["evidence_revision"] + 1
                    self.conn.execute(
                        "UPDATE executions SET evidence_revision = ?, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                        (new_ev_rev, ev.get("observed_time", 0), ev["tenant_id"], ev["execution_id"])
                    )
                self.conn.execute("COMMIT")
                ev["observation_sequence"] = assigned_seq
                return new_ev_rev
            except Exception:
                self._safe_rollback()
                raise

    def get_effect_evidence(self, evidence_id: str) -> dict[str, Any] | None:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM effect_evidence WHERE evidence_id = ?", (evidence_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["resource_scope"] = json.loads(d["resource_scope"]) if isinstance(d["resource_scope"], str) else d["resource_scope"]
            d["closure_data"] = json.loads(d["closure_data"]) if isinstance(d["closure_data"], str) else d["closure_data"]
            d["payload"] = json.loads(d["payload"]) if isinstance(d["payload"], str) else d["payload"]
            d["admitted"] = bool(d.get("admitted", 1))
            return d

    def next_observation_sequence(self, tenant_id: str, exec_id: str) -> int:
        """
        Returns an advisory snapshot of the next monotonic observation_sequence for
        `(tenant_id, exec_id)`. Callers persisting into `effect_evidence` should omit
        `observation_sequence` (or pass `None`) so sequence assignment and insert occur
        atomically inside the same `BEGIN IMMEDIATE` transaction.
        """
        with self._lock:
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT COALESCE(MAX(observation_sequence), 0) AS max_seq
                FROM effect_evidence
                WHERE tenant_id = ? AND execution_id = ?
                """,
                (tenant_id, exec_id)
            )
            row = cur.fetchone()
            return int(row["max_seq"]) + 1 if row else 1

    # =========================================================================
    # SINGLE-TRANSACTION ATOMIC RESOLUTION & DISPUTE MUTATIONS (Claims 13, 14, 18)
    # =========================================================================
    def atomic_resolve_original_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        verifier_id: str,
        evidence_record: dict[str, Any],
        sim_time: int
    ) -> tuple[bool, str | None, int, int]:
        """
        Single atomic BEGIN IMMEDIATE transaction that persists verified resolution evidence
        (bumping evidence_revision) and transitions the original-effect obligation to RESOLVED
        (bumping auth_revision), preventing split-transaction crash divergence.
        """
        with self._lock:
            self._begin_immediate()
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id)
                )
                existing = cur.fetchone()
                if not existing:
                    self._safe_rollback()
                    return False, "OBLIGATION_NOT_FOUND", 0, 0
                # Checked again here because the type may have been corrected after the ledger read it.
                if existing["obligation_type"] == "CUSTOMER_CREDIT":
                    self._safe_rollback()
                    return False, CUSTOMER_CREDIT_RESOLUTION_ERROR, 0, 0

                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                ev_inserted, assigned_ev_seq = self._insert_effect_evidence_in_tx(
                    evidence_record,
                    default_observed_time=sim_time,
                )
                new_ev_rev = ex["evidence_revision"] + (1 if ev_inserted else 0)
                state_changed = existing["state"] != "RESOLVED"
                new_auth_rev = ex["auth_revision"] + (1 if state_changed else 0)
                new_ver = int(existing["version"]) + 1
                self.conn.execute("""
                    UPDATE obligations
                    SET state = 'RESOLVED',
                        resolution_verifier = ?,
                        version = ?,
                        updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?
                """, (verifier_id, new_ver, sim_time, tenant_id, exec_id, obligation_id))
                self.conn.execute("""
                    UPDATE executions
                    SET auth_revision = ?, evidence_revision = ?, updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ?
                """, (new_auth_rev, new_ev_rev, sim_time, tenant_id, exec_id))
                self.conn.execute("COMMIT")
                evidence_record["observation_sequence"] = assigned_ev_seq
                return True, None, new_auth_rev, new_ev_rev
            except Exception:
                self._safe_rollback()
                raise

