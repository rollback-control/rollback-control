"""
SQLite transactional persistence engine.

Provides single-transaction atomic Gate 1 admission, single-transaction conditional
Gate 2 dispatch-claim, atomic qualification transactions, append-only evidence storage,
conserved-capacity credit exposure & evidence-lot transactions, durable verifier
watermarks, trust-registry key revocation, and crash recovery.
Satisfies Claims 1(a)–(g), 3, 5, 6, 7, 8, 10, 12, 13, 14, 15, 17, 18, 19, 20.
"""

from __future__ import annotations

from rollback_control.storage.sqlite_base import CONFIRMED_PROCESSOR_REFUND_STATUSES
from rollback_control.storage.sqlite_gates import SQLiteGatesMixin


class SQLiteStorageEngine(SQLiteGatesMixin):
    """
    Authoritative local SQLite implementation of `StorageBackend`.
    Composes connection/registry/obligations (`SQLiteBase`), credit exposure & lots
    (`SQLiteExposureMixin`), and two-gate transactions/outbox/trust (`SQLiteGatesMixin`).
    """


__all__ = [
    "CONFIRMED_PROCESSOR_REFUND_STATUSES",
    "SQLiteStorageEngine",
]
