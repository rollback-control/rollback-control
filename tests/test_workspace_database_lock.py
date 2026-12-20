"""One workspace keeps its data in one database: the first run records it, and later runs may not use another."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from rollback_control import cli as cli_module
from rollback_control import workspace_database as lock
from rollback_control.runtime_config import initialize_workspace, load_runtime_bundle
from rollback_control.scenarios.config import write_scenario_run_artifacts
from rollback_control.scenarios.playbook_runner import run_declarative_playbook
from rollback_control.storage import StorageConfig, create_storage_engine
from rollback_control.storage.relational_base import RelationalStorageBase

POSTGRES = StorageConfig(backend="postgresql", host="localhost", port=5432, database="rc", username="alice")
MYSQL = StorageConfig(backend="mysql", host="localhost", port=3306, database="rc", username="alice")


class TestWorkspaceDatabaseLock(unittest.TestCase):
    def setUp(self) -> None:
        self._cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name).resolve()
        self.runtime = initialize_workspace(
            self.ws / "input", self.ws / "output", write_exe_pointer=False
        ).runtime_file
        os.chdir(self.ws)
        self.lock_file = self.ws / lock.LOCK_FILE_NAME

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        self.tmp.cleanup()

    def run_cli(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli_module.main(["--runtime", str(self.runtime), *args])
        return code, out.getvalue()

    def demo(self, *args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
        return self.run_cli("demo", "--scenario", "S14", *args, env=env)

    def menu(self, *answers: str) -> str:
        out = io.StringIO()
        with (
            mock.patch("builtins.input", side_effect=answers),
            mock.patch("sys.stdin", mock.Mock(isatty=lambda: True)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            bundle = cli_module._interactive_configure_storage(load_runtime_bundle(explicit_runtime=self.runtime))
        self.assertIsNotNone(bundle)
        return out.getvalue()

    def set_storage(self, **storage: Any) -> None:
        raw = json.loads(self.runtime.read_text(encoding="utf-8"))
        raw["storage"] = storage
        self.runtime.write_text(json.dumps(raw), encoding="utf-8")

    def test_first_run_records_the_database_and_another_one_is_refused(self) -> None:
        code, out = self.demo("--db", "one.db")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            json.loads(self.lock_file.read_text(encoding="utf-8"))["database"], {"backend": "sqlite", "file": "one.db"}
        )
        self.assertEqual(self.demo("--db", str(self.ws / "one.db"))[0], 0)

        attempts: list[tuple[tuple[str, ...], dict[str, str]]] = [
            (("--db", "two.db"), {}),
            (("--db", "mysql://alice:s3cret@localhost:3306/rc"), {}),
            (("--storage-backend", "postgresql"), {}),
            ((), {"ROLLBACK_CONTROL_DB_DSN": "postgresql://alice:s3cret@localhost:5432/rc"}),
            ((), {"ROLLBACK_CONTROL_DB_BACKEND": "mysql"}),
        ]
        for args, env in attempts:
            with self.subTest(args=args, env=env):
                code, out = self.demo(*args, env=env)
                self.assertEqual(code, 1)
                self.assertIn("[DATABASE LOCKED]", out)
                self.assertIn("one.db", out)
                self.assertNotIn("s3cret", out)
        self.assertFalse((self.ws / "two.db").exists())

    def test_memory_runs_and_reading_old_traces_stay_possible(self) -> None:
        self.assertEqual(self.demo()[0], 0)
        self.assertFalse(self.lock_file.exists())
        with create_storage_engine(str(self.ws / "old.db")):
            pass
        self.assertEqual(self.demo("--db", "one.db")[0], 0)
        self.assertEqual(self.demo("--db", ":memory:")[0], 0)
        code, out = self.run_cli("traces", "list", "--db", "old.db")
        self.assertEqual(code, 0, out)

    def test_failed_first_connection_records_nothing(self) -> None:
        (self.ws / "blocked").write_text("a file, not a folder", encoding="utf-8")
        code, out = self.demo("--db", "blocked/one.db")
        self.assertEqual(code, 1, out)
        self.assertFalse(self.lock_file.exists())

    def test_same_database_is_recognised_and_another_one_is_not(self) -> None:
        root = self.ws
        identity = lock.database_identity(POSTGRES, root)
        self.assertNotIn("username", json.dumps(identity))
        for same in (
            replace(POSTGRES, username="bob", password="x"), replace(POSTGRES, host="127.0.0.1"),
            replace(POSTGRES, port=None), replace(POSTGRES, host="LOCALHOST"),
        ):
            self.assertEqual(lock.database_identity(same, root), identity)
        for other in (
            MYSQL, replace(POSTGRES, database="rc2"), replace(POSTGRES, port=5433), replace(POSTGRES, host="db.example"),
            StorageConfig(backend="sqlite", sqlite_file=str(root / "rc.db")),
        ):
            self.assertNotEqual(lock.database_identity(other, root), identity)
        self.assertIsNone(lock.database_identity(StorageConfig(), root))

    def test_every_database_refuses_the_other_two(self) -> None:
        bundle = load_runtime_bundle(explicit_runtime=self.runtime)
        databases = [StorageConfig(backend="sqlite", sqlite_file=str(self.ws / "rc.db")), POSTGRES, MYSQL]
        for used in databases:
            self.lock_file.unlink(missing_ok=True)
            self.assertTrue(lock.check_database(bundle, used))
            lock.record_first_database(bundle, used)
            for other in databases:
                with self.subTest(used=used.backend, other=other.backend):
                    if other is used:
                        self.assertFalse(lock.check_database(bundle, other))
                    else:
                        with self.assertRaises(lock.WorkspaceDatabaseError):
                            lock.check_database(bundle, other)

    def test_first_of_two_simultaneous_runs_wins(self) -> None:
        bundle = load_runtime_bundle(explicit_runtime=self.runtime)
        self.assertIsNone(lock.record_first_database(bundle, POSTGRES))
        self.assertIsNone(lock.record_first_database(bundle, POSTGRES))
        with self.assertRaises(lock.WorkspaceDatabaseError):
            lock.record_first_database(bundle, MYSQL)

    def test_damaged_record_stops_runs(self) -> None:
        self.lock_file.write_text("{", encoding="utf-8")
        code, out = self.demo("--db", "one.db")
        self.assertEqual(code, 1)
        self.assertIn(lock.LOCK_FILE_NAME, out)

    def test_workspace_folder_can_be_moved(self) -> None:
        bundle = load_runtime_bundle(explicit_runtime=self.runtime)
        lock.record_first_database(bundle, StorageConfig(backend="sqlite", sqlite_file=str(self.ws / "output" / "rc.db")))
        self.assertEqual(lock.recorded_database(self.ws), {"backend": "sqlite", "file": "output/rc.db"})

    def test_menu_switch_needs_confirmation(self) -> None:
        self.set_storage(backend="sqlite", sqlite_file="./one.db")
        self.assertEqual(self.demo()[0], 0)
        before = self.runtime.read_bytes()

        out = self.menu("2", "./two.db", "y", "n")
        self.assertIn("will NOT be visible", out)
        self.assertEqual(self.runtime.read_bytes(), before)
        self.assertEqual(self.demo()[0], 0)

        self.menu("2", "./two.db", "y", "y")
        self.assertEqual(self.demo()[0], 0)
        self.assertEqual(self.demo("--db", "one.db")[0], 1)
        # Choosing the same database again asks nothing extra.
        self.assertNotIn("will NOT be visible", self.menu("2", "./two.db", "y"))

    def test_menu_warns_in_a_workspace_from_an_older_release(self) -> None:
        self.set_storage(backend="sqlite", sqlite_file="./one.db")
        self.assertFalse(self.lock_file.exists())
        self.assertIn("will NOT be visible", self.menu("2", "./two.db", "y", "y"))
        self.assertEqual(lock.recorded_database(self.ws), {"backend": "sqlite", "file": "two.db"})

    def test_database_in_use_is_shown(self) -> None:
        self.set_storage(backend="sqlite", sqlite_file="./one.db")
        code, out = self.demo("--db", ":memory:")
        self.assertIn("Storage: memory", out)
        self.assertIn("saved setting not used: sqlite", out)
        code, out = self.run_cli("validate-config", env={"ROLLBACK_CONTROL_DB_DSN": "mysql://alice:s3cret@localhost/rc"})
        self.assertEqual(code, 0, out)
        self.assertIn("ROLLBACK_CONTROL_DB_DSN", out)
        self.assertIn("Storage: mysql", out)
        self.assertNotIn("s3cret", out)

        self.assertEqual(self.demo()[0], 0)
        code, out = self.run_cli("validate-config")
        self.assertEqual(code, 0, out)
        code, out = self.run_cli("validate-config", env={"ROLLBACK_CONTROL_DB_BACKEND": "mysql"})
        self.assertEqual(code, 1)
        self.assertIn("[DATABASE LOCKED]", out)
        self.assertNotIn("READY FOR EXECUTION", out)
        code, out = self.run_cli("doctor", "--db", "two.db")
        self.assertEqual(code, 0, out)
        self.assertIn("[DATABASE LOCKED]", out)

    def test_trace_time_is_utc_and_label_names_the_real_database(self) -> None:
        local = datetime(2026, 1, 2, 9, 0, tzinfo=timezone(timedelta(hours=-6)))
        row = RelationalStorageBase._row_to_run_trace_dict({"created_at_utc": local})
        self.assertEqual(row["created_at_utc"], "2026-01-02T15:00:00+00:00")
        for address, label in (
            ("postgres://u@h/x", "postgresql"), ("postgresql://u@h/x", "postgresql"),
            ("mysql+pymysql://u@h/x", "mysql"), ("sqlite:///x.db", "sqlite"), ("x.db", "sqlite"), (":memory:", "memory"),
        ):
            with self.subTest(address=address):
                storage = mock.Mock()
                result: dict[str, Any] = {"status": "PASSED"}
                write_scenario_run_artifacts(
                    str(self.ws / "out"), "s01", "e1", "t.json", result, {"db_path": address}, storage=storage
                )
                self.assertEqual(result["provenance"]["storage_backend"], label)
                self.assertEqual(storage.persist_run_trace.called, label != "memory")

    def test_playbook_started_from_code_keeps_its_trace_in_the_database(self) -> None:
        db_file = str(self.ws / "playbook.db")
        run = run_declarative_playbook("S05", verbose=False, output_dir=str(self.ws / "out"), db_override=db_file)
        with create_storage_engine(db_file) as engine:
            self.assertIsNotNone(engine.get_run_trace(run["run_id"]))


if __name__ == "__main__":
    unittest.main()
