"""
Personal settings in a source checkout live in the gitignored `runtime.local.json`, never in the tracked
`runtime.json`: automatic discovery, menu [9] / [R], the CI defaults check and test-suite isolation.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from rollback_control import cli as cli_module  # noqa: E402
from rollback_control import runtime_config as rc  # noqa: E402
from rollback_control.storage.provisioning import ProbeResult, ProbeStatus  # noqa: E402

MYSQL_ANSWERS = ["9", "4", "", "", "team_db", "dev", "", "", "y", "pw"]


def _load_check_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_runtime_defaults", REPO_ROOT / "packaging" / "check_runtime_defaults.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Workspace(unittest.TestCase):
    """A temporary folder that looks like a source checkout of this project."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        self.root = Path(tmp.name).resolve() / "checkout"
        self.root.mkdir()
        rc.initialize_workspace(self.root / "input", self.root / "output", write_exe_pointer=False)
        defaults = self.root / "src" / "rollback_control" / "defaults"
        defaults.mkdir(parents=True)
        shutil.copy(REPO_ROOT / "src" / "rollback_control" / "defaults" / "runtime.json", defaults)
        (self.root / "pyproject.toml").write_text('[project]\nname = "rollback_control"\n', encoding="utf-8")
        os.chdir(self.root)
        self.tracked = self.root / "runtime.json"
        self.local = self.root / "runtime.local.json"
        self.factory = self.tracked.read_bytes()

    def menu(self, *answers: str, runtime: Path | None = None, status: ProbeStatus = ProbeStatus.OK) -> str:
        script = iter([*answers, "Q"])
        out = io.StringIO()

        def ask(_prompt: str = "") -> str:
            return next(script)

        with (
            mock.patch("builtins.input", side_effect=ask),
            mock.patch.object(cli_module, "_read_secret", side_effect=ask),
            mock.patch.object(cli_module, "missing_storage_drivers", return_value=[]),
            mock.patch.object(cli_module, "probe_database", return_value=ProbeResult(status, "", 18)),
            mock.patch.object(rc, "_saved_windows_variable_names", return_value=set()),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(out),
        ):
            cli_module._run_interactive_menu(rc.load_runtime_bundle(explicit_runtime=runtime))
        self.assertEqual(list(script), [])
        return out.getvalue()

    @staticmethod
    def database(path: Path) -> tuple[str, str]:
        storage = json.loads(path.read_text(encoding="utf-8"))["storage"]
        return storage["backend"], storage["database"]

    def write_local(self, **storage: Any) -> None:
        data = json.loads(self.factory)
        data["storage"].update(storage)
        self.local.write_text(json.dumps(data), encoding="utf-8")


class TestLocalRuntimeSettings(_Workspace):
    def test_new_clone_needs_no_local_file_and_menu_9_creates_it(self) -> None:
        self.assertEqual(rc.load_runtime_bundle().runtime_config.runtime_file, self.tracked)
        out = self.menu(*MYSQL_ANSWERS)
        self.assertIn(f"Updated {self.local} to mysql", out)
        self.assertEqual(self.database(self.local), ("mysql", "team_db"))
        self.assertEqual(self.tracked.read_bytes(), self.factory)

        # The next start finds it without any --runtime option, also when started from another folder.
        self.assertEqual(rc.load_runtime_bundle().runtime_config.storage.database, "team_db")
        with mock.patch.object(rc, "_read_active_workspace_state_pointer", return_value=self.tracked):
            os.chdir(self.root.parent)
            self.assertEqual(rc.load_runtime_bundle().runtime_config.runtime_file, self.local)

    def test_explicit_runtime_wins_for_reading_but_the_tracked_file_is_never_written(self) -> None:
        self.write_local(backend="mysql", port=3306, database="mine", username="dev")
        before = rc.load_runtime_bundle(explicit_runtime=self.tracked)
        self.assertEqual(before.runtime_config.storage.backend, "memory")

        self.menu(*MYSQL_ANSWERS, "y", runtime=self.tracked)  # y = leave the database "mine"
        self.assertEqual(self.tracked.read_bytes(), self.factory)
        saved = [c["database"] for c in json.loads(self.local.read_text(encoding="utf-8"))["saved_connections"]]
        self.assertEqual(saved, ["mine", "team_db"])  # the connections already remembered there are kept

    def test_cancelled_or_failed_setup_creates_no_local_file(self) -> None:
        self.menu("9", "C")
        self.menu(*MYSQL_ANSWERS, "3", status=ProbeStatus.UNREACHABLE)
        with mock.patch.object(rc, "write_runtime_settings", side_effect=OSError("disk full")):
            out = self.menu(*MYSQL_ANSWERS)
        self.assertIn("[NOT SAVED]", out)
        self.assertFalse(self.local.exists())
        self.assertEqual(self.tracked.read_bytes(), self.factory)

    def test_reset_restores_the_local_file_and_leaves_the_tracked_one_alone(self) -> None:
        self.menu(*MYSQL_ANSWERS)
        self.menu("R", "y")
        self.assertEqual(json.loads(self.local.read_text(encoding="utf-8")), json.loads(self.factory))
        self.assertTrue((self.root / "runtime.local.json.bak").is_file())
        self.assertFalse((self.root / "runtime.json.bak").exists())
        self.assertEqual(self.tracked.read_bytes(), self.factory)

    def test_packaged_app_and_external_workspaces_keep_using_runtime_json(self) -> None:
        (self.root / "pyproject.toml").unlink()
        self.write_local(backend="sqlite")
        self.assertEqual(rc.load_runtime_bundle().runtime_config.runtime_file, self.tracked)
        self.menu(*MYSQL_ANSWERS)
        self.assertEqual(self.database(self.tracked), ("mysql", "team_db"))


class TestRuntimeDefaultsCheck(_Workspace):
    def setUp(self) -> None:
        super().setUp()
        self.script = _load_check_script()

    def check(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.script.main([*argv, "--root", str(self.root)])
        return code, out.getvalue()

    def test_repository_file_has_default_settings(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.script.main(["--root", str(REPO_ROOT)]), 0)

    def test_every_kind_of_personal_change_is_named_without_its_value_and_can_be_fixed(self) -> None:
        changes: dict[str, Any] = {
            "storage.host": lambda d: d["storage"].update(host="db.private.example"),
            "storage.ssl_ca": lambda d: d["storage"].update(ssl_ca="db.private.example"),
            "engine.max_cache_entries": lambda d: d["engine"].pop("max_cache_entries"),
            "saved_connections": lambda d: d.update(saved_connections=[{"host": "db.private.example"}]),
        }
        for name, change in changes.items():
            with self.subTest(name):
                data = json.loads(self.factory)
                change(data)
                self.tracked.write_text(json.dumps(data), encoding="utf-8")
                code, out = self.check()
                self.assertEqual(code, 1)
                self.assertIn("runtime.json must contain only the default settings", out)
                self.assertIn(name, out)
                self.assertIn("check_runtime_defaults.py --fix", out)
                self.assertNotIn("db.private.example", out)
                self.assertEqual(self.check("--fix")[0], 0)
                self.assertEqual(self.tracked.read_bytes(), self.factory)
                self.assertEqual(self.check()[0], 0)

    def test_unreadable_file_fails_the_check(self) -> None:
        self.tracked.write_text("{ broken", encoding="utf-8")
        self.assertEqual(self.check()[0], 1)

    def test_personal_files_added_to_git_by_force_fail_the_check(self) -> None:
        self.write_local()
        self.assertEqual(self.check()[0], 0)  # present but not tracked
        for command in (["init", "-q"], ["add", "-f", "runtime.local.json"]):
            subprocess.run(["git", *command], cwd=self.root, check=True, capture_output=True)
        code, out = self.check()
        self.assertEqual(code, 1)
        self.assertIn("git rm --cached runtime.local.json", out)


class TestSuiteIsolation(unittest.TestCase):
    def test_tests_never_see_the_developers_database(self) -> None:
        import isolation

        with tempfile.TemporaryDirectory() as tmp:
            developer = Path(tmp).resolve()
            rc.initialize_workspace(developer / "input", developer / "output", write_exe_pointer=False)
            rc.apply_runtime_storage_settings(developer / "runtime.json", backend="mysql", port=3306, database="real")
            (developer / ".env").write_text("ROLLBACK_CONTROL_DB_DSN=mysql://u:p@real:3306/real\n", encoding="utf-8")
            origin = os.getcwd()
            os.chdir(developer)
            try:
                with mock.patch.dict(os.environ, {"ROLLBACK_CONTROL_DB_BACKEND": "mysql"}):
                    with isolation.isolated_environment():
                        bundle = rc.load_runtime_bundle()
                        self.assertEqual(rc.resolve_runtime_storage_config(bundle).backend, "memory")
                    self.assertEqual(os.environ["ROLLBACK_CONTROL_DB_BACKEND"], "mysql")
                self.assertEqual(Path.cwd().resolve(), developer)
            finally:
                os.chdir(origin)

    def test_tests_never_wait_for_the_keyboard(self) -> None:
        # `doctor` asks for a missing database password on a terminal, which would hang the stdlib runner.
        import isolation

        terminal = mock.MagicMock()
        terminal.isatty.return_value = True
        with mock.patch.object(sys, "stdin", terminal):
            with isolation.isolated_environment():
                self.assertFalse(sys.stdin.isatty())
                self.assertRaises(EOFError, input)
            self.assertIs(sys.stdin, terminal)

    def test_this_test_runs_isolated(self) -> None:
        self.assertNotEqual(Path.cwd().resolve(), REPO_ROOT)
        self.assertEqual(rc.load_runtime_bundle().source_mode, "bundled_defaults")


if __name__ == "__main__":
    unittest.main()
