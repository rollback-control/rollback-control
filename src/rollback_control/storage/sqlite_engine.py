"""
SQLite transactional persistence engine.
Provides single-transaction atomic Gate 1 admission, single-transaction conditional
Gate 2 dispatch-claim, atomic qualification transactions, append-only evidence storage,
conserved-capacity credit exposure & evidence-lot transactions, and crash recovery.
Satisfies Claims 1(a)–(g), 3, 5, 6, 7, 8, 10, 12, 13, 14, 15, 17, 18, 19, 20.
"""

import sqlite3
import json
import threading
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from rollback_control.storage.schema import SQLITE_DDL
from rollback_control.core.predicates import is_completion_intent


class SQLiteStorageEngine:
    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        if db_path != ":memory:" and not str(db_path).startswith("file:"):
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._init_db()

    def __enter__(self) -> "SQLiteStorageEngine":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _init_db(self):
        with self._lock:
            self.conn.executescript(SQLITE_DDL)
            # Lightweight forward migration for database files created before original_obligation_id existed.
            cols = {r[1] for r in self.conn.execute("PRAGMA table_info(obligations)").fetchall()}
            if "original_obligation_id" not in cols:
                self.conn.execute("ALTER TABLE obligations ADD COLUMN original_obligation_id TEXT NOT NULL DEFAULT ''")
            self.conn.execute("""
                INSERT OR IGNORE INTO registry_state (
                    registry_key, auth_revision, evidence_revision, trust_registry_epoch,
                    verifier_revision, policy_revision, manifest_revision, graph_revision, owner_epoch, updated_at
                ) VALUES ('GLOBAL', 1, 1, 1, 1, 1, 1, 1, 1, 0)
            """)

    def close(self):
        with self._lock:
            try:
                self.conn.close()
            except Exception:
                pass

    # =========================================================================
    # AUTHORITATIVE REGISTRY STATE (Claim 6, 18, [0045])
    # =========================================================================
    def _read_registry_state_in_tx(self) -> Dict[str, int]:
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

    def get_registry_state(self) -> Dict[str, int]:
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
        set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
        values = list(fields.values())
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute(
                    f"UPDATE registry_state SET {set_clause} WHERE registry_key = 'GLOBAL'",
                    values
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def _ensure_and_read_execution_in_tx(self, tenant_id: str, exec_id: str, sim_time: int = 0) -> Dict[str, Any]:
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

    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> Dict[str, int]:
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
        set_clause = ", ".join(f"{k} = ?" for k in fields.keys())
        values = list(fields.values()) + [sim_time, tenant_id, exec_id]
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                self.conn.execute(
                    f"UPDATE executions SET {set_clause}, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                    values
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def advance_owner_epoch(self, tenant_id: str, exec_id: str, expected_epoch: int, sim_time: int) -> Tuple[bool, int]:
        """Conditional per-execution owner-epoch bump ([0024], Claim 7, P7 fix)."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                ex = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                if ex["owner_epoch"] != expected_epoch:
                    self.conn.execute("ROLLBACK")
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
                    self.conn.execute("ROLLBACK")
                    return False, ex["owner_epoch"]
                self.conn.execute("COMMIT")
                return True, new_epoch
            except Exception:
                self.conn.execute("ROLLBACK")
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
            self.conn.execute("BEGIN IMMEDIATE")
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
                self.conn.execute("ROLLBACK")
                raise

    def get_execution(self, tenant_id: str, exec_id: str) -> Optional[Dict[str, Any]]:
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
        plan_payload: Dict[str, Any],
        sim_time: int
    ):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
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
                self.conn.execute("ROLLBACK")
                raise

    def get_latest_compiled_plan(self, tenant_id: str, exec_id: str) -> Optional[Dict[str, Any]]:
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

    def _get_compiled_dep_constraints_in_tx(self, tenant_id: str, exec_id: str, obligation_id: str) -> Optional[Dict[str, Any]]:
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

    def get_dependency_obligation_constraints(self, tenant_id: str, exec_id: str, obligation_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, obligation_id)

    def append_event_log(self, sim_time: int, source: str, event: str, details: Dict[str, Any]):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute(
                    "INSERT INTO event_log (sim_time, source, event, details) VALUES (?, ?, ?, ?)",
                    (sim_time, source, event, json.dumps(details, sort_keys=True))
                )
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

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
        accepted_alternatives: Optional[List[str]] = None,
        new_auth_revision: Optional[int] = None,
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
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT state FROM obligations WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?",
                    (tenant_id, exec_id, obligation_id)
                )
                existing_row = cur.fetchone()
                old_state = existing_row["state"] if existing_row else None

                if preserve_existing_state and existing_row is not None:
                    # Preserve existing obligation state across graph recompilation (Claims 7, 20)
                    effective_state = old_state
                else:
                    effective_state = state

                self.conn.execute("""
                    INSERT INTO obligations (
                        tenant_id, execution_id, obligation_id, obligation_type,
                        subject_scope, subject_set_digest, predecessor_id, successor_id,
                        predicate_name, state, resolution_verifier, accepted_alternatives,
                        original_obligation_id, owner_id, version, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                        state=excluded.state,
                        subject_scope=excluded.subject_scope,
                        subject_set_digest=CASE WHEN excluded.subject_set_digest != '' THEN excluded.subject_set_digest ELSE obligations.subject_set_digest END,
                        accepted_alternatives=CASE WHEN excluded.accepted_alternatives != '[]' THEN excluded.accepted_alternatives ELSE obligations.accepted_alternatives END,
                        original_obligation_id=CASE WHEN excluded.original_obligation_id != '' THEN excluded.original_obligation_id ELSE obligations.original_obligation_id END,
                        version=excluded.version,
                        owner_id=excluded.owner_id,
                        updated_at=excluded.updated_at
                """, (
                    tenant_id, exec_id, obligation_id, ob_type,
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
                self.conn.execute("ROLLBACK")
                raise

    def get_obligation(self, tenant_id: str, exec_id: str, obligation_id: str) -> Optional[Dict[str, Any]]:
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

    def get_all_obligations(self, tenant_id: str, exec_id: str) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            out: Dict[str, Dict[str, Any]] = {}
            for r in cur.fetchall():
                d = dict(r)
                d["subject_scope"] = json.loads(d["subject_scope"]) if isinstance(d["subject_scope"], str) else d["subject_scope"]
                d["accepted_alternatives"] = json.loads(d.get("accepted_alternatives", "[]")) if isinstance(d.get("accepted_alternatives"), str) else d.get("accepted_alternatives", [])
                out[d["obligation_id"]] = d
            return out

    def atomic_qualify_satisfaction_link(
        self,
        link: Dict[str, Any],
        retained_obligation: Optional[Dict[str, Any]],
        evidence_record: Optional[Dict[str, Any]],
        sim_time: int
    ) -> Tuple[int, int]:
        """
        Single atomic transaction storing the evidence record (append-only),
        storing the scoped satisfaction link (including obligation_id, ticket_id, assigned_owner),
        retaining the original-effect obligation as unresolved, and atomically advancing
        auth_revision (and evidence_revision) inside BEGIN IMMEDIATE (Claims 1(c), 15, 18, 19; [0043]).
        Returns (new_auth_revision, new_evidence_revision).
        """
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                ex = self._ensure_and_read_execution_in_tx(link["tenant_id"], link["execution_id"], sim_time)
                new_auth_rev = ex["auth_revision"] + 1
                new_ev_rev = ex["evidence_revision"]

                if evidence_record:
                    cur_ev = self.conn.execute("""
                        INSERT OR IGNORE INTO effect_evidence (
                            evidence_id, tenant_id, execution_id, source_id,
                            stable_operation_id, request_digest, effect_or_outcome,
                            resource_scope, subject_set_digest, resource_version,
                            observation_sequence, contract_revision, closure_data,
                            key_id, signature, admitted, valid_until, plan_digest_ref,
                            payload, observed_time
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        evidence_record["evidence_id"], evidence_record["tenant_id"], evidence_record["execution_id"],
                        evidence_record["source_id"], evidence_record["stable_operation_id"],
                        evidence_record.get("request_digest", ""), evidence_record["effect_or_outcome"],
                        json.dumps(evidence_record.get("resource_scope", {}), sort_keys=True),
                        evidence_record.get("subject_set_digest", ""), evidence_record.get("resource_version", 1),
                        evidence_record.get("observation_sequence", 1), evidence_record.get("contract_revision", 1),
                        json.dumps(evidence_record.get("closure_data", {}), sort_keys=True),
                        evidence_record.get("key_id", ""), evidence_record.get("signature", ""),
                        1 if evidence_record.get("admitted", True) else 0,
                        evidence_record.get("valid_until", 100), evidence_record.get("plan_digest_ref", ""),
                        json.dumps(evidence_record.get("payload", {}), sort_keys=True),
                        evidence_record.get("observed_time", sim_time)
                    ))
                    if cur_ev.rowcount == 1:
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
                    # Repair evidence for an alternative NEVER sets the original obligation to RESOLVED
                    retained_state = retained_obligation.get("state", "OPEN")
                    if retained_state == "RESOLVED":
                        retained_state = "CONFLICT_BLOCKED"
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
                return new_auth_rev, new_ev_rev
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_satisfaction_link(self, tenant_id: str, exec_id: str, edge_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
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
    def _designated_blocking_obligations(blocking_obligation_id: Optional[str]) -> list[str]:
        """Parse policy-designated blocking residual obligation IDs ([0041], [0102])."""
        if not blocking_obligation_id:
            return ["HOST_RECOVERY_OBLIGATION"]
        parsed = [part.strip() for part in blocking_obligation_id.split(",") if part.strip()]
        return parsed or ["HOST_RECOVERY_OBLIGATION"]

    # =========================================================================
    # GATE 1 SINGLE ATOMIC TRANSACTION (Claims 1(f), 6, 8, 14, 15, 19; [0103])
    # =========================================================================
    def atomic_gate1_transaction(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str,
        token_revisions: Dict[str, int],
        row: Dict[str, Any],
        is_notification: bool,
        completion_requested: bool,
        is_financial_refund: bool,
        payment_id: str,
        refund_amount: int,
        params: Dict[str, Any],
        sim_time: int,
        key_by_token: bool = False
    ) -> Dict[str, Any]:
        """
        Executes ALL Gate 1 validation, token consumption, exposure reservation, and outbox
        creation/lookup inside ONE serializable SQLite BEGIN IMMEDIATE transaction.
        Eliminates TOCTOU races between validation and persistence.
        """
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()

                # 1. Authoritative shared registry & per-execution revision check INSIDE transaction (Claims 1(f), 6, 18; P7 fix)
                reg = self._read_registry_state_in_tx()
                exec_row = self._ensure_and_read_execution_in_tx(tenant_id, exec_id, sim_time)
                if token_revisions["trust_epoch"] != reg["trust_registry_epoch"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TRUST_REGISTRY_EPOCH_MISMATCH"}
                if token_revisions["auth_revision"] != exec_row["auth_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_AUTH_REVISION_MISMATCH"}
                if token_revisions["evidence_revision"] != exec_row["evidence_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_EVIDENCE_REVISION_MISMATCH"}
                if token_revisions["verifier_revision"] != reg["verifier_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_VERIFIER_REVISION_MISMATCH"}
                if token_revisions["graph_revision"] != exec_row["graph_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_GRAPH_REVISION_MISMATCH"}
                if token_revisions["policy_revision"] != reg["policy_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_POLICY_REVISION_MISMATCH"}
                if token_revisions["manifest_revision"] != reg["manifest_revision"]:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "TOKEN_MANIFEST_REVISION_MISMATCH"}

                # 2. Single-use token check INSIDE transaction
                cur.execute("SELECT 1 FROM consumed_tokens WHERE token_id = ?", (token_id,))
                if cur.fetchone() is not None:
                    self.conn.execute("ROLLBACK")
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
                            "INSERT INTO consumed_tokens (token_id, occurrence_id, request_digest, consumed_at) VALUES (?, ?, ?, ?)",
                            (token_id, lookup_occ, row["request_digest"], sim_time)
                        )
                        self.conn.execute("COMMIT")
                        return {"success": True, "outbox_record": existing, "status": "EXISTING_REUSED"}
                    else:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "BINDING_CONFLICT"}

                # 4. Load execution obligations inside transaction
                cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
                obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}

                # 5. Financial credit exposure & dispute reconciliation admission (Claim 14)
                exposure_rev = 1
                if is_financial_refund:
                    # Block if ANY dispute reconciliation obligation is unresolved
                    for ob_id, ob in obs.items():
                        is_dispute_ob = (
                            ob.get("obligation_type") == "DISPUTE_RECONCILIATION"
                            or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                        )
                        if is_dispute_ob and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}

                    # Check & atomically reserve credit exposure cap in the same transaction
                    cur.execute("SELECT * FROM credit_exposure_ledger WHERE resource_id = ?", (payment_id,))
                    exp_row = cur.fetchone()
                    if exp_row:
                        # P8 fix: enforce tenant, currency, and destination scope binding on credit exposure guard ([0108], Claim 14)
                        if exp_row["tenant_id"] != tenant_id:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "CREDIT_EXPOSURE_TENANT_MISMATCH"}
                        req_currency = params.get("currency")
                        if req_currency is not None and req_currency != exp_row["currency"]:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "CREDIT_EXPOSURE_CURRENCY_MISMATCH"}
                        req_dest = params.get("destination_scope")
                        if req_dest is not None and req_dest != exp_row["destination_scope"]:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "CREDIT_EXPOSURE_DESTINATION_MISMATCH"}
                        if exp_row["dispute_reconciliation_open"] or exp_row["shortfall_conflict"]:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"}
                        total_used = (
                            exp_row["refund_pending"]
                            + exp_row["processor_refund_confirmed"]
                            + exp_row["policy_counted_issuer_exposure"]
                        )
                        if total_used + refund_amount > exp_row["max_allowable_credit"]:
                            self.conn.execute("ROLLBACK")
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
                            WHERE resource_id = ?
                        """, (new_pending, new_overlap, exposure_rev, sim_time, payment_id))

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
                        self.conn.execute("ROLLBACK")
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
                            self.conn.execute("ROLLBACK")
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
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": target_ob}
                            if ob_rec["state"] != "RESOLVED":
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": target_ob, "current_state": ob_rec["state"]}
                        if not b_ob_id:
                            for other_id, other_ob in obs.items():
                                if other_ob.get("obligation_type") in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                                    continue
                                if other_ob.get("state") != "RESOLVED":
                                    self.conn.execute("ROLLBACK")
                                    return {"success": False, "error": "BLOCKED_BY_ORIGINAL_OBLIGATION", "blocking_obligation": other_id, "current_state": other_ob.get("state")}
                    else:
                        # Pending-status notification MUST have a valid, unexpired satisfaction link!
                        if not req_edge_id:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK"}
                        cur.execute("""
                            SELECT * FROM edge_satisfaction_links
                            WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                            ORDER BY created_at DESC LIMIT 1
                        """, (tenant_id, exec_id, req_edge_id))
                        link_row = cur.fetchone()
                        if not link_row:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                        if link_row["valid_until"] <= sim_time:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}

                        # Enforce verified field bindings from satisfaction link (Claims 2, 3, [0044])
                        link_ticket = link_row["ticket_id"]
                        link_owner = link_row["assigned_owner"]
                        if "ticket_id" in params and link_ticket and params["ticket_id"] != link_ticket:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "SATISFACTION_LINK_TICKET_MISMATCH"}
                        if "assigned_owner" in params and link_owner and params["assigned_owner"] != link_owner:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "SATISFACTION_LINK_OWNER_MISMATCH"}
                        if "subject_set_digest" in params and link_row["subject_digest"] and params["subject_set_digest"] != link_row["subject_digest"]:
                            self.conn.execute("ROLLBACK")
                            return {"success": False, "error": "SATISFACTION_LINK_SUBJECT_MISMATCH"}

                        # P3 fix: enforce durable compiled dependency obligation constraints from compiled_plans (survives restart!)
                        compiled_dep = self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, link_row["obligation_id"])
                        if compiled_dep:
                            if compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                            rendered_tpl_id = params.get("template_id")
                            if not rendered_tpl_id:
                                try:
                                    rendered_tpl_id = json.loads(row["rendered_bytes"]).get("parameters", {}).get("template_id")
                                except (TypeError, ValueError):
                                    rendered_tpl_id = None
                            if compiled_dep.get("required_template_id") and rendered_tpl_id != compiled_dep["required_template_id"]:
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "COMPILED_TEMPLATE_CONSTRAINT_MISMATCH"}
                            status_val = params.get("status_code") or params.get("status")
                            if compiled_dep.get("required_status_code") and status_val != compiled_dep["required_status_code"]:
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "COMPILED_STATUS_CODE_CONSTRAINT_MISMATCH"}

                        # Cap deadline to link witness deadline (Claim 8)
                        row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(link_row["valid_until"]))

                        # Original obligation must remain unresolved for pending-status notice ([0044])
                        target_pending_ob = b_ob_id or link_row["original_obligation_id"]
                        if target_pending_ob:
                            pend_ob = obs.get(target_pending_ob)
                            if pend_ob and pend_ob["state"] == "RESOLVED":
                                self.conn.execute("ROLLBACK")
                                return {"success": False, "error": "ORIGINAL_OBLIGATION_ALREADY_RESOLVED", "obligation_id": target_pending_ob}
                            row["blocking_obligation_id"] = target_pending_ob

                # 6b. Non-notification successors: enforce satisfaction links AND unresolved blocking obligations (Claims 1(d), 1(f); P4 fix)
                if not is_notification and req_edge_id:
                    cur.execute("""
                        SELECT * FROM edge_satisfaction_links
                        WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                        ORDER BY created_at DESC LIMIT 1
                    """, (tenant_id, exec_id, req_edge_id))
                    gen_link = cur.fetchone()
                    if not gen_link:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "MISSING_OR_UNVERIFIED_SATISFACTION_LINK", "required_edge_id": req_edge_id}
                    if gen_link["valid_until"] <= sim_time:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "SATISFACTION_LINK_EXPIRED"}
                    compiled_dep = self._get_compiled_dep_constraints_in_tx(tenant_id, exec_id, gen_link["obligation_id"])
                    if compiled_dep and compiled_dep.get("required_operation") and row["operation"] != compiled_dep["required_operation"]:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "COMPILED_OPERATION_CONSTRAINT_MISMATCH"}
                    row["dispatch_deadline"] = min(int(row["dispatch_deadline"]), int(gen_link["valid_until"]))
                elif not is_notification and not is_financial_refund and b_ob_id:
                    # P4 fix: a non-notification successor guarded by an original-effect obligation with no
                    # alternative satisfaction link MUST remain blocked while that obligation is unresolved.
                    ob_rec = obs.get(b_ob_id)
                    if not ob_rec:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "OBLIGATION_RECORD_NOT_FOUND_FAIL_CLOSED", "blocking_obligation": b_ob_id}
                    if ob_rec["state"] != "RESOLVED":
                        self.conn.execute("ROLLBACK")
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
                    "INSERT INTO consumed_tokens (token_id, occurrence_id, request_digest, consumed_at) VALUES (?, ?, ?, ?)",
                    (token_id, lookup_occ, row["request_digest"], sim_time)
                )
                self.conn.execute("COMMIT")
                return {"success": True, "outbox_record": row, "status": "NEW_CREATED"}
            except Exception:
                self.conn.execute("ROLLBACK")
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
    ) -> Dict[str, Any]:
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
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur.execute(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, occurrence_id)
                )
                db_row = cur.fetchone()
                if not db_row:
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "OUTBOX_ROW_NOT_FOUND"}

                row = self._row_to_outbox_dict(db_row)
                if row["dispatch_state"] != "UNCLAIMED":
                    self.conn.execute("ROLLBACK")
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

                def _block_unclaimed(error_code: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                    upd = self.conn.execute("""
                        UPDATE outbox
                        SET dispatch_state = 'STALE_BLOCKED',
                            checked_at = ?,
                            checked_revisions = ?
                        WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                          AND dispatch_state = 'UNCLAIMED'
                    """, (sim_time, json.dumps(checked_revs, sort_keys=True), tenant_id, exec_id, occurrence_id))
                    if upd.rowcount != 1:
                        self.conn.execute("ROLLBACK")
                        return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}
                    # Nothing was transmitted: return every reservation this request holds, in the same
                    # transaction as the block (evidence-lot capacity and payment-level credit cap).
                    self.conn.execute("""
                        UPDATE lot_allocations SET state = 'RELEASED', updated_at = ?
                        WHERE tenant_id = ? AND execution_id = ? AND successor_occurrence_id = ? AND state = 'RESERVED'
                    """, (sim_time, tenant_id, exec_id, occurrence_id))
                    if row["participant_id"] == "processor_pay_v1" and row["operation"] == "refund":
                        try:
                            blocked_params = json.loads(row["rendered_bytes"]).get("parameters", {})
                        except (TypeError, ValueError):
                            blocked_params = {}
                        b_pay, b_amt = str(blocked_params.get("payment_id", "")), blocked_params.get("amount")
                        if b_pay and isinstance(b_amt, int) and not isinstance(b_amt, bool) and b_amt > 0:
                            cur.execute("SELECT * FROM credit_exposure_ledger WHERE resource_id = ?", (b_pay,))
                            xr = cur.fetchone()
                            if xr:
                                new_pending = max(0, xr["refund_pending"] - b_amt)
                                self.conn.execute("""
                                    UPDATE credit_exposure_ledger
                                    SET refund_pending = ?,
                                        retained_overlap_exposure = ?,
                                        exposure_revision = exposure_revision + 1,
                                        updated_at = ?
                                    WHERE resource_id = ?
                                """, (
                                    new_pending,
                                    new_pending + xr["processor_refund_confirmed"] + xr["policy_counted_issuer_exposure"],
                                    sim_time, b_pay
                                ))
                    self.conn.execute("COMMIT")
                    resp: Dict[str, Any] = {"success": False, "error": error_code, "state": "STALE_BLOCKED"}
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

                    # 3. Satisfaction link continuing validity check (Claims 1(g), 18)
                    req_edge_id = row.get("required_edge_id")
                    if req_edge_id:
                        cur.execute("""
                            SELECT * FROM edge_satisfaction_links
                            WHERE tenant_id = ? AND execution_id = ? AND edge_id = ?
                            ORDER BY created_at DESC LIMIT 1
                        """, (tenant_id, exec_id, req_edge_id))
                        link_row = cur.fetchone()
                        if not link_row or link_row["valid_until"] <= sim_time:
                            return _block_unclaimed("SATISFACTION_LINK_INVALIDATED")

                    # 4. Continuing obligation & exposure permission check (Claims 1(g), 14, 15, 19)
                    envelope = json.loads(row["rendered_bytes"])
                    stored_params = envelope.get("parameters", {})
                    op_name = row["operation"]
                    cur.execute("SELECT * FROM obligations WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
                    obs = {r["obligation_id"]: dict(r) for r in cur.fetchall()}

                    # 4a. Financial refund exposure & dispute recheck ([0108], Claim 14)
                    if row["participant_id"] == "processor_pay_v1" and op_name == "refund":
                        for ob_id, ob in obs.items():
                            is_disp = ob.get("obligation_type") == "DISPUTE_RECONCILIATION" or ob_id in ("DISPUTE_MUTUAL_EXCLUSION", "DISPUTE_RECONCILIATION_OBLIGATION")
                            if is_disp and ob.get("state") in ("ACTIVE", "OPEN", "CONFLICT_BLOCKED"):
                                return _block_unclaimed("BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")
                        pay_id = stored_params.get("payment_id", "")
                        if pay_id:
                            cur.execute("SELECT * FROM credit_exposure_ledger WHERE resource_id = ?", (pay_id,))
                            exp_row = cur.fetchone()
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

                    # 4a'. Evidence-lot allocation must still be reserved against a FINAL lot (Claim 14)
                    lot_ref = stored_params.get("evidence_lot_id") if (row["participant_id"] == "processor_pay_v1" and op_name == "refund") else None
                    if lot_ref:
                        cur.execute("""
                            SELECT a.state AS a_state, l.state AS l_state FROM lot_allocations a
                            JOIN evidence_lots l ON l.lot_id = a.lot_id
                            WHERE a.tenant_id = ? AND a.execution_id = ? AND a.successor_occurrence_id = ?
                        """, (tenant_id, exec_id, occurrence_id))
                        lr = cur.fetchone()
                        if not lr or lr["a_state"] != "RESERVED" or lr["l_state"] != "FINAL":
                            return _block_unclaimed("EVIDENCE_LOT_ALLOCATION_INVALID")

                    # 4b. Completion vs pending notification check using stored immutable bytes (fixes I-14!)
                    b_id = row.get("blocking_obligation_id")
                    if is_completion_intent(op_name, stored_params):
                        designated_obs = self._designated_blocking_obligations(b_id)
                        for target_ob in designated_obs:
                            target_rec = obs.get(target_ob)
                            if not target_rec or target_rec["state"] != "RESOLVED":
                                return _block_unclaimed("COMPLETION_INVALIDATED_BEFORE_CLAIM")
                        if not b_id:
                            for other_id, other_ob in obs.items():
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
                    self.conn.execute("ROLLBACK")
                    return {"success": False, "error": "ROW_NOT_UNCLAIMED", "current_state": "CLAIMED"}

                cur.execute(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, occurrence_id)
                )
                updated_row = self._row_to_outbox_dict(cur.fetchone())
                self.conn.execute("COMMIT")
                return {"success": True, "outbox_record": updated_row}
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # =========================================================================
    # OUTBOX HELPERS & STATE UPDATES
    # =========================================================================
    @staticmethod
    def _row_to_outbox_dict(row: sqlite3.Row) -> Dict[str, Any]:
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
        claimed_at: Optional[int] = None,
        dispatched_at: Optional[int] = None,
        require_unclaimed: bool = False,
        remote_effect_state: Optional[str] = None,
        recovery_state: Optional[str] = None,
        outcome_state: Optional[str] = None,
        increment_retry: bool = False
    ) -> bool:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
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
                self.conn.execute("ROLLBACK")
                raise

    def get_outbox_row(self, tenant_id: str, exec_id: str, occurrence_id: str) -> Optional[Dict[str, Any]]:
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
        operation: Optional[str] = None,
        tenant_id: Optional[str] = None,
        exec_id: Optional[str] = None,
        occurrence_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            if tenant_id and exec_id and occurrence_id:
                cur.execute("""
                    SELECT * FROM outbox
                    WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
                      AND participant_id = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING')
                """, (tenant_id, exec_id, occurrence_id, participant_id))
            elif operation:
                cur.execute("""
                    SELECT * FROM outbox
                    WHERE participant_id = ? AND operation = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING')
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                """, (participant_id, operation))
            else:
                cur.execute("""
                    SELECT * FROM outbox
                    WHERE participant_id = ?
                      AND dispatch_state IN ('CLAIMED', 'DISPATCHED_PENDING')
                    ORDER BY claimed_at DESC, created_at DESC LIMIT 1
                """, (participant_id,))
            row = cur.fetchone()
            return self._row_to_outbox_dict(row) if row else None

    def list_outbox_occurrences(self, tenant_id: str, exec_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ?", (tenant_id, exec_id))
            return [self._row_to_outbox_dict(r) for r in cur.fetchall()]

    def is_token_consumed(self, token_id: str) -> bool:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT 1 FROM consumed_tokens WHERE token_id = ?", (token_id,))
            return cur.fetchone() is not None

    # =========================================================================
    # CREDIT EXPOSURE LEDGER & CONSUMABLE EVIDENCE LOTS (Claim 14, [0106]–[0109])
    # =========================================================================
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
        trace_reference: Optional[Dict[str, Any]] = None,
        customer_credit_obligation_state: str = "OPEN",
        exposure_revision: int = 1
    ):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                self.conn.execute("""
                    INSERT INTO credit_exposure_ledger (
                        resource_id, tenant_id, currency, destination_scope,
                        max_allowable_credit, refund_pending, processor_refund_confirmed,
                        policy_counted_issuer_exposure, retained_overlap_exposure,
                        dispute_reconciliation_open, shortfall_conflict,
                        processor_status, trace_reference, customer_credit_obligation_state,
                        exposure_revision, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(resource_id) DO UPDATE SET
                        max_allowable_credit=excluded.max_allowable_credit,
                        refund_pending=excluded.refund_pending,
                        processor_refund_confirmed=excluded.processor_refund_confirmed,
                        policy_counted_issuer_exposure=excluded.policy_counted_issuer_exposure,
                        retained_overlap_exposure=excluded.retained_overlap_exposure,
                        dispute_reconciliation_open=excluded.dispute_reconciliation_open,
                        shortfall_conflict=excluded.shortfall_conflict,
                        processor_status=excluded.processor_status,
                        trace_reference=excluded.trace_reference,
                        customer_credit_obligation_state=excluded.customer_credit_obligation_state,
                        exposure_revision=excluded.exposure_revision,
                        updated_at=excluded.updated_at
                """, (
                    resource_id, tenant_id, currency, destination_scope,
                    max_allowable_credit, refund_pending, processor_refund_confirmed,
                    policy_counted_issuer_exposure, retained_overlap_exposure,
                    1 if dispute_reconciliation_open else 0,
                    1 if shortfall_conflict else 0,
                    processor_status,
                    json.dumps(trace_reference, sort_keys=True) if trace_reference else "",
                    customer_credit_obligation_state,
                    exposure_revision, sim_time
                ))
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_credit_exposure(self, resource_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self.conn.cursor()
            cur.execute("SELECT * FROM credit_exposure_ledger WHERE resource_id = ?", (resource_id,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["dispute_reconciliation_open"] = bool(d.get("dispute_reconciliation_open", 0))
            d["shortfall_conflict"] = bool(d.get("shortfall_conflict", 0))
            tr = d.get("trace_reference", "")
            d["trace_reference"] = json.loads(tr) if tr else None
            return d

    def persist_evidence_lot(self, lot: Dict[str, Any], sim_time: int):
        """
        Stores or transitions a consumable evidence lot keyed by (tenant, source_authority, source_effect_id, currency) ([0106]).
        P8 fix: strictly enforces monotonic source_sequence ordering so an older out-of-order observation never
        overwrites a newer lot state ([0047], [0106]). When an in-order update transitions a lot to REVERSED,
        atomically advances auth_revision on any execution holding a RESERVED allocation against that lot ([0109], Claim 18).
        """
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                new_seq = int(lot.get("source_sequence", 1))
                new_state = lot.get("state", "FINAL")
                cur.execute(
                    """
                    SELECT lot_id, state, source_sequence FROM evidence_lots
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
                        state=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.state ELSE evidence_lots.state END,
                        source_sequence=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.source_sequence ELSE evidence_lots.source_sequence END,
                        evidence_id=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.evidence_id ELSE evidence_lots.evidence_id END,
                        verification_revision=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.verification_revision ELSE evidence_lots.verification_revision END,
                        lot_revision=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN evidence_lots.lot_revision + 1 ELSE evidence_lots.lot_revision END,
                        updated_at=CASE WHEN excluded.source_sequence >= evidence_lots.source_sequence THEN excluded.updated_at ELSE evidence_lots.updated_at END
                """, (
                    lot["lot_id"], lot["tenant_id"], lot["source_authority"], lot["source_effect_id"],
                    lot["currency"], json.dumps(lot.get("subject_scope", {}), sort_keys=True),
                    int(lot["amount_minor_units"]), new_seq,
                    lot["evidence_id"], new_state,
                    int(lot.get("verification_revision", 1)), sim_time
                ))
                # Claim 18 / [0109]: if a lot transitions to REVERSED in sequence order, advance affected execution auth_revision
                if prev is not None and new_seq >= prev["source_sequence"] and new_state == "REVERSED" and prev["state"] != "REVERSED":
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
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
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
        required_payment_id: Optional[str] = None,
        required_currency: Optional[str] = None
    ) -> Tuple[bool, str]:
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
        sim_time: int
    ) -> Tuple[bool, str]:
        """Transactional admission rule for an INCREASED quantity allocation on an existing RESERVED allocation (Claim 14, [0106])."""
        if isinstance(delta_quantity, bool) or not isinstance(delta_quantity, int) or delta_quantity <= 0:
            return False, "INVALID_ALLOCATION_QUANTITY"
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.cursor()
                cur.execute("SELECT * FROM lot_allocations WHERE allocation_id = ?", (allocation_id,))
                alloc = cur.fetchone()
                if not alloc:
                    self.conn.execute("ROLLBACK")
                    return False, "ALLOCATION_NOT_FOUND"
                if alloc["state"] != "RESERVED":
                    self.conn.execute("ROLLBACK")
                    return False, f"ALLOCATION_NOT_RESERVED: {alloc['state']}"
                cur.execute("SELECT * FROM evidence_lots WHERE lot_id = ?", (alloc["lot_id"],))
                lot = cur.fetchone()
                if not lot or lot["state"] != "FINAL":
                    self.conn.execute("ROLLBACK")
                    return False, "EVIDENCE_LOT_NOT_FINAL"
                cur.execute(
                    "SELECT COALESCE(SUM(quantity), 0) AS used FROM lot_allocations WHERE lot_id = ? AND state IN ('RESERVED', 'CONSUMED')",
                    (alloc["lot_id"],)
                )
                used = int(cur.fetchone()["used"])
                if used + delta_quantity > int(lot["amount_minor_units"]):
                    self.conn.execute("ROLLBACK")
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
                self.conn.execute("ROLLBACK")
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
    ) -> Tuple[bool, str]:
        """Standalone transactional admission for consumable evidence lots (Claim 14, [0106])."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                ok, reason = self._allocate_lot_in_tx(
                    self.conn.cursor(), allocation_id, lot_id, tenant_id, exec_id,
                    obligation_id, successor_occurrence_id, quantity, sim_time
                )
                self.conn.execute("COMMIT" if ok else "ROLLBACK")
                return ok, reason
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def consume_lot_allocation(self, tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int) -> int:
        """RESERVED -> CONSUMED once the bound request has been dispatched. Returns rows changed."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute("""
                    UPDATE lot_allocations SET state = 'CONSUMED', updated_at = ?
                    WHERE tenant_id = ? AND execution_id = ? AND successor_occurrence_id = ? AND state = 'RESERVED'
                """, (sim_time, tenant_id, exec_id, occurrence_id))
                self.conn.execute("COMMIT")
                return cur.rowcount
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    # =========================================================================
    # INVERSE PLANS & APPEND-ONLY EFFECT EVIDENCE (Claim 12, 18, [0058])
    # =========================================================================
    def persist_inverse_plan(self, plan: Dict[str, Any]):
        """Immutable insert (INSERT OR IGNORE): pre-dispatch plans are never rewritten ([0058])."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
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
                self.conn.execute("ROLLBACK")
                raise

    def get_inverse_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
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

    def persist_effect_evidence(self, ev: Dict[str, Any], advance_evidence_revision: bool = True) -> int:
        """
        Append-only insert (INSERT OR IGNORE) into effect_evidence, atomically advancing
        evidence_revision in registry_state and executions when a new evidence record is admitted (Claim 12, 18).
        Returns the resulting authoritative evidence_revision.
        """
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute("""
                    INSERT OR IGNORE INTO effect_evidence (
                        evidence_id, tenant_id, execution_id, source_id,
                        stable_operation_id, request_digest, effect_or_outcome,
                        resource_scope, subject_set_digest, resource_version,
                        observation_sequence, contract_revision, closure_data,
                        key_id, signature, admitted, valid_until, plan_digest_ref,
                        payload, observed_time
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    ev["evidence_id"], ev["tenant_id"], ev["execution_id"], ev["source_id"],
                    ev["stable_operation_id"], ev.get("request_digest", ""),
                    ev["effect_or_outcome"],
                    json.dumps(ev.get("resource_scope", {}), sort_keys=True),
                    ev.get("subject_set_digest", ""),
                    ev.get("resource_version", 1),
                    ev.get("observation_sequence", 1),
                    ev.get("contract_revision", 1),
                    json.dumps(ev.get("closure_data", {}), sort_keys=True),
                    ev.get("key_id", ""),
                    ev.get("signature", ""),
                    1 if ev.get("admitted", True) else 0,
                    ev.get("valid_until", 100),
                    ev.get("plan_digest_ref", ""),
                    json.dumps(ev.get("payload", {}), sort_keys=True),
                    ev.get("observed_time", 0)
                ))
                ex = self._ensure_and_read_execution_in_tx(ev["tenant_id"], ev["execution_id"], ev.get("observed_time", 0))
                new_ev_rev = ex["evidence_revision"]
                if advance_evidence_revision and cur.rowcount == 1:
                    new_ev_rev = ex["evidence_revision"] + 1
                    self.conn.execute(
                        "UPDATE executions SET evidence_revision = ?, updated_at = ? WHERE tenant_id = ? AND execution_id = ?",
                        (new_ev_rev, ev.get("observed_time", 0), ev["tenant_id"], ev["execution_id"])
                    )
                self.conn.execute("COMMIT")
                return new_ev_rev
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def get_effect_evidence(self, evidence_id: str) -> Optional[Dict[str, Any]]:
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
