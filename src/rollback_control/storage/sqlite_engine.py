import threading
"""
SQLite transactional persistence engine.
Provides atomic transactions, durable outbox persistence, and crash recovery.
"""

import sqlite3
import json
from typing import Dict, Any, List, Optional
from rollback_control.storage.schema import SQLITE_DDL

class SQLiteStorageEngine:
    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10.0)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self):
        with self.conn:
            self.conn.executescript(SQLITE_DDL)

    def close(self):
        self.conn.close()

    def persist_execution(self, tenant_id: str, exec_id: str, policy_ver: str, auth_rev: int, evidence_rev: int, trust_epoch: int, sim_time: int):
        with self.conn:
            self.conn.execute("""
                INSERT INTO executions (tenant_id, execution_id, policy_version, auth_revision, evidence_revision, trust_epoch, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, execution_id) DO UPDATE SET
                    auth_revision=excluded.auth_revision,
                    evidence_revision=excluded.evidence_revision,
                    trust_epoch=excluded.trust_epoch,
                    updated_at=excluded.updated_at
            """, (tenant_id, exec_id, policy_ver, auth_rev, evidence_rev, trust_epoch, sim_time, sim_time))

    def persist_outbox_row(self, row: Dict[str, Any]):
        guards = row["guards"]
        with self.conn:
            self.conn.execute("""
                INSERT INTO outbox (
                    tenant_id, execution_id, occurrence_id, token_id, operation,
                    request_digest, rendered_bytes, participant_id, action_key,
                    validity_mode, dispatch_deadline, dispatch_state,
                    required_edge_id, blocking_obligation_id,
                    auth_rev, evidence_rev, trust_epoch, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, execution_id, occurrence_id) DO UPDATE SET
                    dispatch_state=excluded.dispatch_state,
                    claimed_at=excluded.claimed_at,
                    dispatched_at=excluded.dispatched_at
            """, (
                row["tenant_id"], row["execution_id"], row["occurrence_id"], row["token_id"], row["operation"],
                row["request_digest"], row["rendered_bytes"], row["participant_id"], row["action_key"],
                row["validity_mode"], row["dispatch_deadline"], row["dispatch_state"],
                row.get("required_edge_id"), row.get("blocking_obligation_id"),
                guards["auth_rev"], guards["evidence_rev"], guards["trust_epoch"], row["created_at"]
            ))

    def update_outbox_state(self, tenant_id: str, exec_id: str, occurrence_id: str, new_state: str, claimed_at: Optional[int] = None):
        with self.conn:
            self.conn.execute("""
                UPDATE outbox
                SET dispatch_state = ?, claimed_at = COALESCE(?, claimed_at)
                WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?
            """, (new_state, claimed_at, tenant_id, exec_id, occurrence_id))

    def get_outbox_row(self, tenant_id: str, exec_id: str, occurrence_id: str) -> Optional[Dict[str, Any]]:
        cur = self.conn.cursor()
        cur.execute("SELECT * FROM outbox WHERE tenant_id = ? AND execution_id = ? AND occurrence_id = ?",
                    (tenant_id, exec_id, occurrence_id))
        row = cur.fetchone()
        if row:
            d = dict(row)
            d["guards"] = {
                "auth_rev": d.pop("auth_rev"),
                "evidence_rev": d.pop("evidence_rev"),
                "trust_epoch": d.pop("trust_epoch")
            }
            return d
        return None

    def persist_obligation(self, tenant_id: str, exec_id: str, obligation_id: str,
                           ob_type: str, subject_scope: dict, predicate_name: str,
                           state: str, resolution_verifier: str, owner_id: str,
                           version: int, sim_time: int):
        with self.conn:
            self.conn.execute("""
                INSERT INTO obligations (
                    tenant_id, execution_id, obligation_id, obligation_type,
                    subject_scope, predicate_name, state, resolution_verifier,
                    owner_id, version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, execution_id, obligation_id) DO UPDATE SET
                    state=excluded.state,
                    version=excluded.version,
                    updated_at=excluded.updated_at
            """, (
                tenant_id, exec_id, obligation_id, ob_type, json.dumps(subject_scope),
                predicate_name, state, resolution_verifier, owner_id, version, sim_time
            ))

    def get_obligation(self, tenant_id: str, exec_id: str, obligation_id: str) -> Optional[Dict[str, Any]]:
        cur = self.conn.cursor()
        cur.execute("""
            SELECT * FROM obligations
            WHERE tenant_id = ? AND execution_id = ? AND obligation_id = ?
        """, (tenant_id, exec_id, obligation_id))
        row = cur.fetchone()
        if row:
            d = dict(row)
            d["subject_scope"] = json.loads(d["subject_scope"])
            return d
        return None

    def consume_token(self, token_id: str, occurrence_id: str, sim_time: int):
        with self.conn:
            self.conn.execute("""
                INSERT OR IGNORE INTO consumed_tokens (token_id, occurrence_id, consumed_at)
                VALUES (?, ?, ?)
            """, (token_id, occurrence_id, sim_time))

    def is_token_consumed(self, token_id: str) -> bool:
        cur = self.conn.cursor()
        cur.execute("SELECT 1 FROM consumed_tokens WHERE token_id = ?", (token_id,))
        return cur.fetchone() is not None
