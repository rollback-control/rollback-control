"""
Database bootstrap helpers for the interactive storage wizard (menu [9]).

- `missing_storage_drivers()`: which optional DB driver packages are absent (offline builds ship none).
- `probe_database()`: open the configured database, run the idempotent schema migration and report a
  classified outcome (`ProbeStatus`) instead of a raw driver exception tuple.
- `create_database_if_missing()`: `CREATE DATABASE` for PostgreSQL / MySQL when the target database does
  not exist yet. It never drops, recreates or alters an existing database: an existing database is
  detected first and reused as is, and the MySQL statement is additionally `IF NOT EXISTS`, so repeated
  or concurrent runs are harmless.

Database names cannot be bound as SQL parameters, so `validate_database_name()` restricts a name that is
about to be created to a conservative portable identifier before it is quoted into DDL.
Drivers stay optional and are imported lazily, so the zero-dependency core is unaffected.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.metadata
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from rollback_control.storage.errors import StorageConfigurationError, StorageConnectionError, StorageError
from rollback_control.storage.protocol import StorageConfig, create_storage_engine


class ProbeStatus(StrEnum):
    OK = "ok"
    DRIVER_MISSING = "driver_missing"
    AUTH_FAILED = "auth_failed"
    DATABASE_MISSING = "database_missing"
    PERMISSION_DENIED = "permission_denied"
    UNREACHABLE = "unreachable"
    ERROR = "error"


@dataclass(frozen=True)
class ProbeResult:
    status: ProbeStatus
    detail: str = ""
    table_count: int | None = None


_DRIVER_MODULES: dict[str, tuple[str, ...]] = {
    # MySQL 8 defaults to caching_sha2_password, which PyMySQL can only complete with `cryptography`.
    "mysql": ("pymysql", "cryptography"),
    "postgresql": ("psycopg",),
}
DRIVER_INSTALL_HINTS: dict[str, str] = {
    "mysql": '"pymysql>=1.1.0" "cryptography>=42.0.0" "dbutils>=3.1.0"',
    "postgresql": '"psycopg[binary,pool]>=3.2.0"',
}

_MYSQL_ERRNO_STATUS: dict[int, ProbeStatus] = {
    1045: ProbeStatus.AUTH_FAILED,  # Access denied for user (bad user/password)
    1049: ProbeStatus.DATABASE_MISSING,  # Unknown database
    1044: ProbeStatus.PERMISSION_DENIED,  # Access denied for user to database
    1142: ProbeStatus.PERMISSION_DENIED,  # command denied (e.g. CREATE on a table)
    1227: ProbeStatus.PERMISSION_DENIED,  # requires SUPER / specific privilege
    1419: ProbeStatus.PERMISSION_DENIED,  # CREATE TRIGGER with binary logging needs SUPER / trust setting
    2002: ProbeStatus.UNREACHABLE,
    2003: ProbeStatus.UNREACHABLE,  # Can't connect to MySQL server
    2005: ProbeStatus.UNREACHABLE,  # Unknown server host
    2006: ProbeStatus.UNREACHABLE,
    2013: ProbeStatus.UNREACHABLE,
}
_PG_SQLSTATE_STATUS: dict[str, ProbeStatus] = {
    "28P01": ProbeStatus.AUTH_FAILED,
    "28000": ProbeStatus.AUTH_FAILED,
    "3D000": ProbeStatus.DATABASE_MISSING,
    "42501": ProbeStatus.PERMISSION_DENIED,
}
_PG_DUPLICATE_DATABASE = "42P04"

_MYSQL_DB_NAME = re.compile(r"[A-Za-z0-9_$]{1,64}")
_PG_DB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")


def missing_storage_drivers(backend: str) -> list[str]:
    """Return the driver modules required for `backend` that cannot be imported (empty list = ready)."""
    missing: list[str] = []
    for module in _DRIVER_MODULES.get(backend, ()):
        try:
            importlib.import_module(module)
        except ImportError:
            missing.append(module)
    return missing


# Everything the enterprise build bundles per backend, including the optional connection-pool libraries the
# engines fall back without. `doctor` reports it and the release smoke test requires "ready" for both.
_BUNDLED_DRIVER_MODULES: dict[str, tuple[str, ...]] = {
    "postgresql": ("psycopg", "psycopg_pool"),
    "mysql": ("pymysql", "cryptography", "dbutils.pooled_db"),
}
_DRIVER_LABELS = {"postgresql": "PostgreSQL", "mysql": "MySQL"}
# Top-level module -> distribution name, so the reported version is the installed package's own metadata.
_DRIVER_DISTRIBUTIONS = {
    "psycopg": "psycopg",
    "psycopg_pool": "psycopg-pool",
    "pymysql": "PyMySQL",
    "cryptography": "cryptography",
    "dbutils": "DBUtils",
}


def _driver_version(top_module: str) -> str:
    try:
        return importlib.metadata.version(_DRIVER_DISTRIBUTIONS.get(top_module, top_module))
    except importlib.metadata.PackageNotFoundError:
        return str(getattr(importlib.import_module(top_module), "__version__", "") or "").strip()


def database_driver_report() -> tuple[bool, str]:
    """
    Describe which PostgreSQL / MySQL driver packages this installation can import, e.g.
    "PostgreSQL ready (psycopg 3.3.10 [binary], psycopg_pool 3.3.4) | MySQL ready (...)".
    Returns (all_ready, text). Importing psycopg also proves its libpq client library loads.
    """
    parts: list[str] = []
    all_ready = True
    for backend, modules in _BUNDLED_DRIVER_MODULES.items():
        found: list[str] = []
        missing: list[str] = []
        for name in modules:
            try:
                module = importlib.import_module(name)
            except ImportError:
                missing.append(name)
                continue
            top = name.split(".", 1)[0]
            version = _driver_version(top)
            label = top + (f" {version}" if version else "")
            if name == "psycopg":
                impl = getattr(getattr(module, "pq", None), "__impl__", "")
                label += f" [{impl}]" if impl else ""
            found.append(label)
        if missing:
            all_ready = False
            parts.append(f"{_DRIVER_LABELS[backend]} not available (missing {', '.join(missing)})")
        else:
            parts.append(f"{_DRIVER_LABELS[backend]} ready ({', '.join(found)})")
    return all_ready, " | ".join(parts)


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def classify_storage_error(exc: BaseException) -> ProbeStatus:
    """Map a driver / storage exception (searching its cause chain) to an actionable `ProbeStatus`."""
    for err in _exception_chain(exc):
        if isinstance(err, ImportError):
            return ProbeStatus.DRIVER_MISSING
        args = getattr(err, "args", ())
        if args and isinstance(args[0], int) and args[0] in _MYSQL_ERRNO_STATUS:
            return _MYSQL_ERRNO_STATUS[args[0]]
        sqlstate = getattr(err, "sqlstate", None) or getattr(err, "pgcode", None)
        if isinstance(sqlstate, str) and sqlstate in _PG_SQLSTATE_STATUS:
            return _PG_SQLSTATE_STATUS[sqlstate]

    # Match only driver/server messages: our own wrappers ("Could not connect to MySQL (...)") say nothing about
    # the cause and would otherwise make every failure look like an unreachable server.
    chain = list(_exception_chain(exc))
    driver_messages = [str(err) for err in chain if not isinstance(err, StorageError)] or [str(exc)]
    message = " ".join(driver_messages).lower()
    if "'cryptography' package is required" in message:
        return ProbeStatus.DRIVER_MISSING
    if "unknown database" in message or re.search(r'database "[^"]*" does not exist', message):
        return ProbeStatus.DATABASE_MISSING
    if "password authentication failed" in message or re.search(r"access denied for user '[^']*'@'[^']*' \(using", message):
        return ProbeStatus.AUTH_FAILED
    if "access denied" in message or "permission denied" in message:
        return ProbeStatus.PERMISSION_DENIED
    if any(
        marker in message
        for marker in (
            "can't connect",
            "connection refused",
            "could not connect",
            "could not translate host",
            "timeout expired",
            "timed out",
            "name or service not known",
            "getaddrinfo failed",
        )
    ):
        return ProbeStatus.UNREACHABLE
    return ProbeStatus.ERROR


def probe_database(cfg: StorageConfig) -> ProbeResult:
    """
    Connect with `cfg`, apply the idempotent schema migration (when `auto_migrate` is on) and run the
    health check. Existing tables and data are left untouched (`CREATE ... IF NOT EXISTS` only).
    """
    try:
        if cfg.backend == "postgresql":
            _postgres_preflight(cfg)
        with create_storage_engine(cfg) as engine:
            health = engine.health_check()
    except Exception as exc:  # noqa: BLE001 - drivers raise their own hierarchies; classify, never leak tuples
        return ProbeResult(classify_storage_error(exc), str(exc))
    return ProbeResult(ProbeStatus.OK, "", int(health.get("table_count", 0)))


def _postgres_preflight(cfg: StorageConfig) -> None:
    """
    One direct `psycopg.connect()` before the engine opens its pool. `psycopg_pool` connects in background
    workers and only reports "couldn't get a connection after N sec", hiding the server's actual answer
    (wrong password, missing database, refused connection) that the wizard needs to react correctly.
    """
    from rollback_control.storage.postgres_engine import _build_postgres_conninfo

    psycopg = importlib.import_module("psycopg")
    conninfo, _ = _build_postgres_conninfo(cfg)
    conn = psycopg.connect(conninfo)
    with contextlib.suppress(Exception):
        conn.close()


def validate_database_name(backend: str, name: str) -> str:
    """Accept only a conservative identifier for a database that is about to be created."""
    if backend == "mysql":
        if _MYSQL_DB_NAME.fullmatch(name) and not name.isdigit():
            return name
        rule = "letters, digits, '_' or '$' (1-64 characters, not only digits)"
    elif backend == "postgresql":
        if _PG_DB_NAME.fullmatch(name):
            return name
        rule = "a letter or '_' followed by letters, digits, '_' or '$' (at most 63 characters)"
    else:
        raise StorageConfigurationError(f"Automatic database creation is not supported for backend {backend!r}.")
    raise StorageConfigurationError(
        f"Database name {name!r} cannot be created automatically: use only {rule}, "
        "or create the database yourself and run the wizard again."
    )


def target_database_name(cfg: StorageConfig) -> str:
    """The database the engine will connect to (a DSN path wins over the structured `database` field)."""
    path = urlsplit(cfg.build_dsn()).path.lstrip("/")
    return unquote(path) if path else cfg.database


def create_database_if_missing(cfg: StorageConfig) -> bool:
    """
    Create the configured PostgreSQL / MySQL database when it does not exist.

    Returns True when it was created, False when it already existed (left untouched).
    Raises `StorageConfigurationError` for a name that cannot be created safely, `ImportError` when the
    driver is missing, and `StorageConnectionError` (driver error as `__cause__`) for server-side failures.
    """
    name = validate_database_name(cfg.backend, target_database_name(cfg))
    if cfg.backend == "mysql":
        return _create_mysql_database(cfg, name)
    return _create_postgres_database(cfg, name)


def _create_mysql_database(cfg: StorageConfig, name: str) -> bool:
    from rollback_control.storage.mysql_engine import _parse_mysql_params

    pymysql = importlib.import_module("pymysql")
    connect_kwargs, _, redacted = _parse_mysql_params(cfg)
    connect_kwargs.pop("database", None)  # connect to the server itself: the database does not exist yet
    connect_kwargs["autocommit"] = True
    try:
        conn = pymysql.connect(**connect_kwargs)
    except Exception as exc:
        raise StorageConnectionError(f"Could not connect to the MySQL server ({redacted}): {exc}") from exc
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s", (name,))
            if cur.fetchone():
                return False
            # `name` is restricted to [A-Za-z0-9_$] above, so backtick quoting is injection-safe.
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4")
            return True
        except Exception as exc:
            raise StorageConnectionError(f"Could not create MySQL database '{name}' ({redacted}): {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _create_postgres_database(cfg: StorageConfig, name: str) -> bool:
    from rollback_control.storage.postgres_engine import _build_postgres_conninfo
    from rollback_control.storage.protocol import redact_dsn

    psycopg = importlib.import_module("psycopg")
    psycopg_sql = importlib.import_module("psycopg.sql")
    conninfo, _ = _build_postgres_conninfo(cfg)
    parsed = urlsplit(conninfo)
    redacted = redact_dsn(conninfo)

    conn: Any = None
    last_exc: Exception | None = None
    # CREATE DATABASE cannot run inside the target database (it does not exist) or inside a transaction.
    for maintenance_db in ("postgres", "template1"):
        maint_info = urlunsplit((parsed.scheme, parsed.netloc, f"/{maintenance_db}", parsed.query, parsed.fragment))
        try:
            conn = psycopg.connect(maint_info, autocommit=True)
            break
        except Exception as exc:  # noqa: BLE001 - re-raised below as StorageConnectionError when no fallback works
            last_exc = exc
            if classify_storage_error(exc) not in (ProbeStatus.DATABASE_MISSING, ProbeStatus.PERMISSION_DENIED):
                break
    if conn is None:
        raise StorageConnectionError(f"Could not connect to the PostgreSQL server ({redacted}): {last_exc}") from last_exc
    try:
        cur = conn.cursor()
        try:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if cur.fetchone():
                return False
            try:
                cur.execute(psycopg_sql.SQL("CREATE DATABASE {}").format(psycopg_sql.Identifier(name)))
            except Exception as exc:
                if getattr(exc, "sqlstate", None) == _PG_DUPLICATE_DATABASE:
                    return False  # created concurrently by another process: reuse it
                raise
            return True
        except Exception as exc:
            raise StorageConnectionError(f"Could not create PostgreSQL database '{name}' ({redacted}): {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                cur.close()
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def manual_create_database_sql(cfg: StorageConfig) -> str:
    """SQL an administrator can run when the configured user may not create the database itself."""
    name = target_database_name(cfg)
    user = cfg.username or "rollback_user"
    if cfg.backend == "mysql":
        local = (cfg.host or "localhost").lower() in ("localhost", "127.0.0.1", "::1")
        grantee = f"'{user}'@'localhost'" if local else f"'{user}'@'%'"
        return (
            f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4;\n"
            f"GRANT ALL PRIVILEGES ON `{name}`.* TO {grantee};"
        )
    return f'CREATE DATABASE "{name}" OWNER "{user}";'


__all__ = [
    "DRIVER_INSTALL_HINTS",
    "ProbeResult",
    "ProbeStatus",
    "classify_storage_error",
    "create_database_if_missing",
    "manual_create_database_sql",
    "missing_storage_drivers",
    "probe_database",
    "target_database_name",
    "validate_database_name",
]
