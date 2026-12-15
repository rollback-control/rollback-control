"""
Keep the test suite away from the developer's own settings.

Tests run in an empty temporary folder, so they find no `runtime.json`, `runtime.local.json` or `.env` of this
checkout, and without the variables that select a database or supply its password. Keyboard input is closed, so a
password prompt can never block the run. Used by `conftest.py` (pytest)
and `run_tests.py` (stdlib runner).
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
from collections.abc import Iterator

DEVELOPER_VARIABLES = (
    "ROLLBACK_CONTROL_DB_DSN",
    "ROLLBACK_CONTROL_DB_BACKEND",
    "ROLLBACK_CONTROL_DB_PASSWORD_MYSQL",
    "ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL",
    "ROLLBACK_CONTROL_DB_PASSWORD",
    "MYSQL_PWD",
    "PGPASSWORD",
    "ROLLBACK_CONTROL_STATE_FILE",
)


@contextlib.contextmanager
def isolated_environment() -> Iterator[None]:
    original_cwd = os.getcwd()
    original_stdin = sys.stdin
    removed = {name: os.environ.pop(name) for name in DEVELOPER_VARIABLES if name in os.environ}
    with tempfile.TemporaryDirectory(prefix="rollback_control_tests_", ignore_cleanup_errors=True) as folder:
        os.chdir(folder)
        sys.stdin = io.StringIO()  # not os.devnull: Windows reports NUL as a terminal
        try:
            yield
        finally:
            sys.stdin = original_stdin
            os.chdir(original_cwd)
            for name in DEVELOPER_VARIABLES:
                os.environ.pop(name, None)
            os.environ.update(removed)
