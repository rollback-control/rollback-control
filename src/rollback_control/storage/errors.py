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


__all__ = [
    "StorageConfigurationError",
    "StorageConnectionError",
    "StorageError",
    "StorageImmutabilityError",
    "StorageTransactionConflictError",
]
