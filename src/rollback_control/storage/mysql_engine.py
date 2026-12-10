"""
Production MySQL 8.0+ (InnoDB) StorageBackend Adapter (`MySQLStorageEngine`).

Uses pure-Python `PyMySQL` (+ `cryptography` for MySQL 8 `caching_sha2_password` auth
and optional `DBUtils.PooledDB` for thread-safe pooling) — lazy-imported so offline/local
SQLite installs require zero external dependencies and work seamlessly on Windows x64,
macOS Intel, and macOS Apple Silicon (arm64).

Supports:
- Local MySQL installations (`localhost:3306`) and remote/cloud MySQL services
  (AWS RDS/Aurora, GCP Cloud SQL, Azure Database for MySQL) with TLS.
- Concurrent-safe idempotent DDL migration guarded by MySQL named advisory lock (`GET_LOCK`).
- Deterministic `SELECT ... FOR UPDATE` row locking and bounded jittered retries on
  MySQL errno `1213` (deadlock) and `1205` (lock wait timeout).
"""

from __future__ import annotations

import contextlib
import importlib
import ssl
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from rollback_control.core.observability import TelemetrySink
from rollback_control.storage.errors import (
    StorageConnectionError,
    StorageTransactionConflictError,
)
from rollback_control.storage.protocol import StorageConfig, redact_dsn
from rollback_control.storage.relational_base import MYSQL_DIALECT, RelationalStorageBase
from rollback_control.storage.schema import MYSQL_DDL, split_sql_statements

_MYSQL_RETRYABLE_ERRNOS = frozenset({1205, 1213})
_MYSQL_IDEMPOTENT_DDL_ERRNOS = frozenset({1050, 1061, 1359})  # Table/index/trigger already exists


def _parse_mysql_params(cfg_or_dsn: str | StorageConfig) -> tuple[dict[str, Any], StorageConfig, str]:
    if isinstance(cfg_or_dsn, StorageConfig):
        cfg = cfg_or_dsn
        dsn = cfg.build_dsn()
    else:
        dsn = str(cfg_or_dsn).strip()
        cfg = StorageConfig(backend="mysql", dsn=dsn)

    parsed = urlsplit(dsn)
    qparams = dict(parse_qsl(parsed.query, keep_blank_values=True))

    host = parsed.hostname or cfg.host or "localhost"
    port = parsed.port or cfg.port or 3306
    user = unquote(parsed.username) if parsed.username is not None else cfg.username
    password = unquote(parsed.password) if parsed.password is not None else (cfg.password or "")
    database = unquote(parsed.path.lstrip("/")) if parsed.path.lstrip("/") else cfg.database

    ssl_mode = (qparams.get("ssl_mode") or qparams.get("sslmode") or cfg.ssl_mode or "prefer").strip().lower()
    ssl_ca = qparams.get("ssl_ca") or cfg.ssl_ca

    connect_kwargs: dict[str, Any] = {
        "host": host,
        "port": int(port),
        "user": user,
        "password": password,
        "database": database,
        "charset": "utf8mb4",
        "autocommit": False,
        "connect_timeout": int(cfg.connect_timeout_sec),
        "init_command": "SET SESSION sql_mode='STRICT_TRANS_TABLES,NO_ENGINE_SUBSTITUTION'",
    }

    if ssl_mode in ("require", "verify-ca", "verify-full"):
        ctx = (
            ssl.create_default_context(cafile=ssl_ca)
            if (ssl_ca and ssl_mode != "require")
            else ssl.create_default_context()
        )
        if ssl_mode == "require":
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        elif ssl_mode == "verify-ca":
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:  # verify-full
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.check_hostname = True
        connect_kwargs["ssl"] = ctx

    return connect_kwargs, cfg, redact_dsn(dsn)


def _mysql_errno(exc: Exception) -> int | None:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    errno = getattr(exc, "errno", None)
    return int(errno) if isinstance(errno, int) else None


class MySQLStorageEngine(RelationalStorageBase):
    """Authoritative MySQL 8.0+ (InnoDB) implementation of `StorageBackend`."""

    _dialect = MYSQL_DIALECT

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
        self._connect_kwargs, self._config, self.redacted_dsn = _parse_mysql_params(dsn_or_config)
        self._auto_migrate = self._config.auto_migrate if auto_migrate is None else bool(auto_migrate)
        self._connection_factory = connection_factory
        self._pymysql: Any = None
        self._dict_cursor_cls: Any = None
        self._pool: Any = None

        if self._connection_factory is None:
            self._init_driver_and_pool()

        if self._auto_migrate:
            self._init_db()

    def _init_driver_and_pool(self) -> None:
        try:
            pymysql = importlib.import_module("pymysql")
            pymysql_cursors = importlib.import_module("pymysql.cursors")
        except ImportError as exc:
            raise ImportError(
                "MySQL backend requires 'PyMySQL'. Install with: "
                'pip install "rollback_control[mysql]" (or pip install "pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"). '
                "For zero-dependency offline execution, set storage.backend to 'memory' or 'sqlite'."
            ) from exc

        self._pymysql = pymysql
        self._dict_cursor_cls = pymysql_cursors.DictCursor
        self._connect_kwargs["cursorclass"] = self._dict_cursor_cls

        try:
            pooled_db_mod = importlib.import_module("dbutils.pooled_db")
            pooled_db_cls = pooled_db_mod.PooledDB

            self._pool = pooled_db_cls(
                creator=pymysql,
                mincached=self._config.pool_min_size,
                maxcached=self._config.pool_max_size,
                maxconnections=self._config.pool_max_size,
                blocking=True,
                ping=1,
                **self._connect_kwargs,
            )
        except ImportError:
            self._pool = None
        except Exception as exc:
            raise StorageConnectionError(
                f"Could not connect to MySQL ({self.redacted_dsn}): {exc}"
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
                conn = self._pool.connection()
            except Exception as exc:
                raise StorageConnectionError(
                    f"MySQL connection pool error ({self.redacted_dsn}): {exc}"
                ) from exc
            try:
                yield conn
            finally:
                with contextlib.suppress(Exception):
                    conn.close()
            return

        assert self._pymysql is not None
        try:
            conn = self._pymysql.connect(**self._connect_kwargs)
        except Exception as exc:
            raise StorageConnectionError(
                f"Could not connect to MySQL ({self.redacted_dsn}): {exc}"
            ) from exc
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _is_retryable_tx_error(self, exc: Exception) -> bool:
        errno = _mysql_errno(exc)
        if errno in _MYSQL_RETRYABLE_ERRNOS:
            return True
        msg = str(exc).lower()
        return "deadlock found" in msg or "lock wait timeout" in msg

    def _init_db(self) -> None:
        statements = split_sql_statements(MYSQL_DDL)

        def _migrate(cur: Any) -> None:
            lock_acquired = False
            if self._connection_factory is None:
                cur.execute("SELECT GET_LOCK('rollback_control_ddl', 30) AS got_lock")
                lrow = cur.fetchone()
                lock_acquired = bool(lrow and lrow.get("got_lock") == 1)
                if not lock_acquired:
                    raise StorageTransactionConflictError(
                        f"Could not acquire MySQL DDL migration advisory lock within 30s ({self.redacted_dsn})."
                    )
            try:
                for stmt in statements:
                    try:
                        cur.execute(stmt)
                    except Exception as exc:
                        if _mysql_errno(exc) in _MYSQL_IDEMPOTENT_DDL_ERRNOS:
                            continue
                        raise
                cur.execute(self._dialect.sql_insert_ignore_registry_state())
            finally:
                if lock_acquired:
                    with contextlib.suppress(Exception):
                        cur.execute("DO RELEASE_LOCK('rollback_control_ddl')")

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
                WHERE table_schema = DATABASE()
                  AND table_type = 'BASE TABLE'
                """
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

        table_count = self._run_read(_probe)
        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "backend": "mysql",
            "target": self.redacted_dsn,
            "table_count": table_count,
            "latency_ms": latency_ms,
        }


__all__ = ["MySQLStorageEngine"]
