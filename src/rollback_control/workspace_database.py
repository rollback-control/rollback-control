"""
Keeps a workspace on one database.

Refunds, disputes and traces saved in one database are invisible in another, so a workspace that changes its database
between runs could refund the same payment twice. The first run with a persistent database records it in
`LOCK_FILE_NAME` next to runtime.json; later runs must use the same one. Only menu [9] replaces the record, after the
user confirms. In-memory runs keep no data and are never restricted. The record holds no username or password.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from rollback_control.runtime_config import RuntimeBundle, _atomic_write_text
from rollback_control.storage.protocol import StorageConfig, redact_dsn

LOCK_FILE_NAME = "rollback_control.database.json"
_DEFAULT_PORTS = {"postgresql": 5432, "mysql": 3306}
_THIS_COMPUTER = ("localhost", "127.0.0.1", "::1")


class WorkspaceDatabaseError(ValueError):
    """The workspace belongs to another database, or its record cannot be read."""


def database_identity(cfg: StorageConfig, root: Path) -> dict[str, Any] | None:
    """What makes two settings the same database (users and options do not matter); None for in-memory storage."""
    if cfg.is_memory:
        return None
    if cfg.is_external_database:
        host = (cfg.host or "localhost").strip().lower()
        return {
            "backend": cfg.backend,
            "host": "localhost" if host in _THIS_COMPUTER else host,
            "port": cfg.port or _DEFAULT_PORTS[cfg.backend],
            "database": cfg.database,
        }
    if cfg.backend == "sqlite":
        path = Path(cfg.sqlite_file).resolve()
        # A file inside the workspace is stored relative to it, so that the folder can be moved or renamed.
        file = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
        return {"backend": "sqlite", "file": os.path.normcase(file).replace("\\", "/")}
    return {"backend": cfg.backend, "address": redact_dsn(cfg.build_dsn())}


def describe(identity: dict[str, Any]) -> str:
    if "host" in identity:
        return f"{identity['backend']} ({identity['host']}:{identity['port']}/{identity['database']})"
    return f"{identity['backend']} ({identity.get('file') or identity.get('address')})"


def _root(bundle: RuntimeBundle) -> Path | None:
    """The workspace folder; None when the built-in defaults are used without a workspace."""
    return None if bundle.source_mode == "bundled_defaults" else bundle.runtime_config.workspace_root.resolve()


def recorded_database(root: Path) -> dict[str, Any] | None:
    file = root / LOCK_FILE_NAME
    for attempt in range(5):
        try:
            database = json.loads(file.read_text(encoding="utf-8"))["database"]
            if isinstance(database, dict) and isinstance(database.get("backend"), str):
                return database
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if attempt < 4:
            time.sleep(0.05)  # another process may be writing it at this moment
    raise WorkspaceDatabaseError(
        f"[DATABASE LOCKED] {file} is damaged or cannot be read, so it is unknown which database holds this "
        "workspace's data. Select the correct database in menu [9] to write it again."
    )


def _content(identity: dict[str, Any]) -> str:
    note = "Written by rollback_control: the one database of this workspace. Change it only with menu [9]."
    return json.dumps({"_comment": note, "database": identity}, indent=2) + "\n"


def check_database(bundle: RuntimeBundle, cfg: StorageConfig) -> bool:
    """
    Raises WorkspaceDatabaseError if this workspace keeps its data in another database than `cfg`. Returns True if
    `cfg` is persistent and nothing is recorded yet, so that the caller must record it.
    """
    root = _root(bundle)
    wanted = database_identity(cfg, root) if root is not None else None
    if root is None or wanted is None:
        return False
    recorded = recorded_database(root)
    if recorded is None:
        return True
    if recorded != wanted:
        raise WorkspaceDatabaseError(
            f"[DATABASE LOCKED] This workspace keeps its data in {describe(recorded)}, but this command would use "
            f"{describe(wanted)}.\n"
            "  Refunds and disputes saved in one database are not visible in the other, so a payment could be "
            "refunded twice.\n"
            "  To use the recorded database, remove --db / --storage-backend, ROLLBACK_CONTROL_DB_DSN and "
            "ROLLBACK_CONTROL_DB_BACKEND, or check runtime.json.\n"
            "  To change the database of this workspace for good, use menu [9]."
        )
    return False


def record_first_database(bundle: RuntimeBundle, cfg: StorageConfig) -> str | None:
    """
    Records the database of the first run. If two runs start together, the first one wins and the other is checked
    against it. Returns a warning if the workspace folder is read-only.
    """
    root = _root(bundle)
    identity = database_identity(cfg, root) if root is not None else None
    if root is None or identity is None:
        return None
    try:
        with (root / LOCK_FILE_NAME).open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(_content(identity))
    except FileExistsError:
        check_database(bundle, cfg)
    except OSError as exc:
        return (
            f"[WARN] Could not record the database of this workspace ({exc}). "
            "Nothing will stop a later run from using another database."
        )
    return None


def database_left_behind(bundle: RuntimeBundle, new: StorageConfig) -> str | None:
    """Describes the database whose data would no longer be visible after switching to `new`, or None."""
    root = _root(bundle)
    wanted = database_identity(new, root) if root is not None else None
    if root is None or wanted is None:
        return None
    try:
        # Workspaces from older releases have no record yet; their saved setting tells where the data is.
        current = recorded_database(root) or database_identity(bundle.runtime_config.storage, root)
    except WorkspaceDatabaseError:
        return f"an unknown database ({LOCK_FILE_NAME} is damaged)"
    return None if current is None or current == wanted else describe(current)


def replace_recorded_database(bundle: RuntimeBundle, new: StorageConfig) -> None:
    """Records a database change that the user has confirmed."""
    root = _root(bundle)
    identity = database_identity(new, root) if root is not None else None
    if root is not None and identity is not None:
        _atomic_write_text(root / LOCK_FILE_NAME, _content(identity))
