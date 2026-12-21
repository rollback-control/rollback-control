"""
Backend-agnostic storage exception hierarchy for rollback_control.
Allows CLI, scenarios, and services to handle SQLite, PostgreSQL, and MySQL
errors uniformly without coupling to sqlite3, psycopg, or pymysql types.
"""

from __future__ import annotations


class StorageError(RuntimeError):
    """Base exception for all persistence backend failures."""


class StorageConfigurationError(StorageError, ValueError):
    """Raised when storage configuration, URI scheme, or credentials are invalid."""


class StorageConnectionError(StorageError):
    """Raised when a database server is unreachable, authentication fails, or TLS fails."""


class StorageTransactionConflictError(StorageError):
    """Raised when serialization/deadlock/lock retries are exhausted."""


class StorageImmutabilityError(StorageError):
    """Raised when a DB immutability trigger blocks mutation of outbox or inverse_plans."""


class DisputeNoticeRefused(ValueError):
    """
    Raised inside the dispute notification transaction when a notice must not be recorded (see
    dispute_notice_refusal()). The transaction is rolled back, so nothing is stored; `code` names the reason.
    It is a refusal of the notice, not a storage failure, so it is not a StorageError and is never retried.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


__all__ = [
    "DisputeNoticeRefused",
    "StorageConfigurationError",
    "StorageConnectionError",
    "StorageError",
    "StorageImmutabilityError",
    "StorageTransactionConflictError",
]
