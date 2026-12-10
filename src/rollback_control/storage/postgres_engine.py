"""
Production PostgreSQL 15+ StorageBackend Adapter (`PostgresStorageEngine`).

Uses `psycopg` v3 (`psycopg[binary,pool]`) — lazy-imported so offline/local SQLite
users keep zero external dependencies on Windows and Apple macOS.

Supports:
- Local PostgreSQL installations (`localhost:5432`) and remote/cloud PostgreSQL services
  (AWS RDS/Aurora, GCP Cloud SQL, Azure Database, Neon, Supabase) with TLS (`sslmode` / `sslrootcert`).
- Thread-safe connection pooling (`psycopg_pool.ConnectionPool`) with bounded timeouts.
- Concurrent-safe idempotent DDL migration guarded by `pg_advisory_lock`.
- Deterministic `SELECT ... FOR UPDATE` row locking and bounded jittered retries on
  `SQLSTATE 40001` (serialization_failure) and `40P01` (deadlock_detected).
"""

from __future__ import annotations

import contextlib
import importlib
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from rollback_control.core.observability import TelemetrySink
from rollback_control.storage.errors import StorageConnectionError
from rollback_control.storage.protocol import StorageConfig, redact_dsn
from rollback_control.storage.relational_base import POSTGRES_DIALECT, RelationalStorageBase
from rollback_control.storage.schema import POSTGRES_DDL, split_sql_statements

_PG_MIGRATION_ADVISORY_LOCK_KEY = 707_142_026
_PG_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})


def _build_postgres_conninfo(cfg_or_dsn: str | StorageConfig) -> tuple[str, StorageConfig]:
    if isinstance(cfg_or_dsn, StorageConfig):
        cfg = cfg_or_dsn
        base_dsn = cfg.build_dsn()
    else:
        base_dsn = str(cfg_or_dsn).strip()
        cfg = StorageConfig(backend="postgresql", dsn=base_dsn)

    parsed = urlsplit(base_dsn)
    query_pairs = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if "connect_timeout" not in query_pairs:
        query_pairs["connect_timeout"] = str(cfg.connect_timeout_sec)
    if "sslmode" not in query_pairs and cfg.ssl_mode:
        query_pairs["sslmode"] = cfg.ssl_mode
    if cfg.ssl_ca and "sslrootcert" not in query_pairs:
        query_pairs["sslrootcert"] = cfg.ssl_ca
    conninfo = urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(query_pairs), parsed.fragment)
    )
    return conninfo, cfg


class PostgresStorageEngine(RelationalStorageBase):
    """Authoritative PostgreSQL 15+ implementation of `StorageBackend`."""

    _dialect = POSTGRES_DIALECT

    def __init__(
        self,
        dsn_or_config: str | StorageConfig,
        *,
        telemetry: TelemetrySink | None = None,
        max_tx_retries: int = 5,
        auto_migrate: bool | None = None,
        connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(telemetry=telemetry, max_tx_retries=max_tx_retries)
        self._conninfo, self._config = _build_postgres_conninfo(dsn_or_config)
        self.redacted_dsn = redact_dsn(self._conninfo)
        self._auto_migrate = self._config.auto_migrate if auto_migrate is None else bool(auto_migrate)
        self._connection_factory = connection_factory
        self._pool: Any = None
        self._psycopg: Any = None
        self._dict_row: Any = None

        if self._connection_factory is None:
            self._init_driver_and_pool()

        if self._auto_migrate:
            self._init_db()

    def _init_driver_and_pool(self) -> None:
        try:
            psycopg = importlib.import_module("psycopg")
            psycopg_rows = importlib.import_module("psycopg.rows")
            dict_row = psycopg_rows.dict_row
        except ImportError as exc:
            raise ImportError(
                "PostgreSQL backend requires 'psycopg'. Install with: "
                'pip install "rollback_control[postgres]" (or pip install "psycopg[binary,pool]>=3.2.0"). '
                "For zero-dependency offline execution, set storage.backend to 'memory' or 'sqlite'."
            ) from exc

        self._psycopg = psycopg
        self._dict_row = dict_row
        try:
            pool_mod = importlib.import_module("psycopg_pool")
            pool_cls = pool_mod.ConnectionPool

            self._pool = pool_cls(
                conninfo=self._conninfo,
                min_size=self._config.pool_min_size,
                max_size=self._config.pool_max_size,
                timeout=float(self._config.connect_timeout_sec),
                kwargs={"row_factory": dict_row, "autocommit": False},
                open=True,
            )
        except ImportError:
            # Fallback to direct psycopg connections if psycopg_pool isn't installed
            self._pool = None
        except Exception as exc:
            raise StorageConnectionError(
                f"Could not connect to PostgreSQL ({self.redacted_dsn}): {exc}"
            ) from exc

    @contextlib.contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._connection_factory is not None:
            conn = self._connection_factory()
            try:
                yield conn
            finally:
                with contextlib.suppress(Exception):
                    if getattr(conn, "_close_on_release", True):
                        conn.close()
            return

        if self._pool is not None:
            try:
                with self._pool.connection() as conn:
                    yield conn
            except Exception as exc:
                if self._psycopg is not None and isinstance(exc, getattr(self._psycopg, "OperationalError", ())):
                    raise StorageConnectionError(
                        f"PostgreSQL connection error ({self.redacted_dsn}): {exc}"
                    ) from exc
                raise
            return

        assert self._psycopg is not None
        try:
            conn = self._psycopg.connect(
                self._conninfo,
                row_factory=self._dict_row,
                autocommit=False,
            )
        except Exception as exc:
            raise StorageConnectionError(
                f"Could not connect to PostgreSQL ({self.redacted_dsn}): {exc}"
            ) from exc
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _is_retryable_tx_error(self, exc: Exception) -> bool:
        sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if sqlstate in _PG_RETRYABLE_SQLSTATES:
            return True
        msg = str(exc).lower()
        return "deadlock detected" in msg or "could not serialize access" in msg

    def _init_db(self) -> None:
        statements = split_sql_statements(POSTGRES_DDL)

        def _migrate(cur: Any) -> None:
            if self._connection_factory is None:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (_PG_MIGRATION_ADVISORY_LOCK_KEY,))
            for stmt in statements:
                cur.execute(stmt)
            cur.execute(self._dialect.sql_insert_ignore_registry_state())

        self._run_in_tx(_migrate)

    def close(self) -> None:
        if self._pool is not None:
            with contextlib.suppress(Exception):
                self._pool.close()
            self._pool = None

    def health_check(self) -> dict[str, Any]:
        t0 = time.monotonic()

        def _probe(cur: Any) -> int:
            cur.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM information_schema.tables
                WHERE table_schema = CURRENT_SCHEMA()
                  AND table_type = 'BASE TABLE'
                """
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

        table_count = self._run_read(_probe)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "backend": "postgresql",
            "target": self.redacted_dsn,
            "table_count": table_count,
            "latency_ms": latency_ms,
        }


__all__ = ["PostgresStorageEngine"]
