"""
Menu [9] saved connections, environment-override warning and test-before-save, and menu [R] reset to defaults.

Server databases are simulated at the connection probe; everything else (menu, validation, runtime.json
writes, SQLite files) is the real code running in an isolated temporary workspace.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rollback_control import cli as cli_module
from rollback_control import runtime_config as rc
from rollback_control.storage.provisioning import ProbeResult, ProbeStatus
from rollback_control.workspace_database import LOCK_FILE_NAME

OK = ProbeResult(ProbeStatus.OK, "", 18)
DOWN = ProbeResult(ProbeStatus.UNREACHABLE, "connection refused")
KEEP_VARS = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA")


def server_answers(choice: str, database: str, *, host: str = "", user: str = "amitd") -> list[str]:
    """Wizard answers up to and including 'save: y' (Enter for port, SSL mode and trace storage)."""
    return [choice, host, "", database, user, "", "", "y"]


class TestSavedConnectionsAndReset(unittest.TestCase):
    def setUp(self) -> None:
        cwd = os.getcwd()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, cwd)
        self.ws = Path(tmp.name).resolve() / "ws"
        self.ws.mkdir()
        os.chdir(self.ws)
        env = {k: v for k, v in os.environ.items() if k.upper() in KEEP_VARS}
        env["ROLLBACK_CONTROL_STATE_FILE"] = str(self.ws.parent / "state.json")
        for patcher in (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(rc, "_saved_windows_variable_names", return_value=set()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        rc.initialize_workspace(self.ws / "input", self.ws / "output", write_exe_pointer=False)
        self.rt = self.ws / "runtime.json"
        self.factory = self.rt.read_bytes()

    def menu(
        self,
        *answers: str,
        probes: list[ProbeResult] | None = None,
        missing: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> str:
        """Run one console session; `self.prompts` and `self.probed` record what was asked and tested."""
        self.prompts: list[str] = []
        self.probed: list[Any] = []
        script = iter([*answers, "Q"])
        results = iter(probes or [])

        def ask(prompt: str = "") -> str:
            self.prompts.append(prompt)
            answer = next(script)
            if answer == "<CTRL-C>":
                raise KeyboardInterrupt
            return answer

        def probe(cfg: Any) -> ProbeResult:
            self.probed.append(cfg)
            self.saved_during_probe = self.data()
            return next(results)

        patches: list[Any] = [
            mock.patch("builtins.input", side_effect=ask),
            mock.patch.object(cli_module, "_read_secret", side_effect=ask),
            mock.patch.object(cli_module, "missing_storage_drivers", return_value=missing or []),
            mock.patch.dict(os.environ, env or {}),
        ]
        if probes is not None:
            patches.append(mock.patch.object(cli_module, "probe_database", side_effect=probe))
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(out))
            try:
                bundle, error = rc.load_runtime_bundle(), None
            except rc.WorkspaceConfigError as exc:
                bundle, error = None, exc
            self.assertEqual(cli_module._run_interactive_menu(bundle, startup_error=error), 0)
        self.assertEqual(list(script), [], "the session ended before every scripted answer was used")
        return out.getvalue()

    def data(self) -> dict[str, Any]:
        return dict(json.loads(self.rt.read_text(encoding="utf-8-sig")))

    def active(self) -> tuple[Any, ...]:
        s = self.data()["storage"]
        return s["backend"], s["host"], s["port"], s["database"], s["username"]

    def saved(self) -> list[tuple[str, str]]:
        return [(c["backend"], c["database"]) for c in self.data().get("saved_connections", [])]

    def edit(self, change: Any) -> None:
        data = self.data()
        change(data)
        self.rt.write_text(json.dumps(data, indent=2), encoding="utf-8")

    # ------------------------------------------------------------------ saved connections
    def test_every_server_to_server_switch_keeps_both_connections_and_switches_back_by_number(self) -> None:
        cases = {
            "mysql_to_postgresql": (("4", "mysql", 3306), ("3", "postgresql", 5432)),
            "postgresql_to_mysql": (("3", "postgresql", 5432), ("4", "mysql", 3306)),
            "mysql_to_mysql": (("4", "mysql", 3306), ("4", "mysql", 3306)),
            "postgresql_to_postgresql": (("3", "postgresql", 5432), ("3", "postgresql", 5432)),
        }
        for name, ((c1, b1, p1), (c2, b2, p2)) in cases.items():
            with self.subTest(name):
                self.rt.write_bytes(self.factory)
                (self.ws / LOCK_FILE_NAME).unlink(missing_ok=True)
                self.menu("9", *server_answers(c1, "first_db"), "pw", probes=[OK])
                self.menu("9", *server_answers(c2, "second_db", user="other"), "pw", "y", probes=[OK])
                self.assertEqual(self.active(), (b2, "localhost", p2, "second_db", "other"))
                self.assertEqual(self.saved(), [(b1, "first_db"), (b2, "second_db")])

                out = self.menu("9", "S1", "pw", "y", probes=[OK])
                self.assertIn("[S2]", out)
                self.assertEqual(self.active(), (b1, "localhost", p1, "first_db", "amitd"))
                self.assertEqual((self.probed[0].backend, self.probed[0].database), (b1, "first_db"))
                self.assertEqual(self.saved(), [(b1, "first_db"), (b2, "second_db")])
                self.menu("9", "s2", "pw", "y", probes=[OK])
                self.assertEqual(self.active(), (b2, "localhost", p2, "second_db", "other"))

    def test_switching_restores_each_connections_own_advanced_settings(self) -> None:
        self.menu("9", *server_answers("4", "my"), "pw", probes=[OK])
        self.edit(lambda d: d["storage"].update(password_env="MY_TEAM_SECRET", ssl_ca="./ca.pem", auto_migrate=False))
        self.menu("9", *server_answers("3", "pg"), "pw", "y", probes=[OK], env={"MY_TEAM_SECRET": "mysql-only"})
        storage = self.data()["storage"]
        self.assertEqual(storage["password_env"], "ROLLBACK_CONTROL_DB_PASSWORD")  # never MySQL's variable
        self.assertNotIn("ssl_ca", storage)
        self.assertEqual(self.probed[0].password, "pw")

        self.menu("9", "S1", "pw", "y", probes=[OK])
        storage = self.data()["storage"]
        self.assertEqual(
            (storage["password_env"], storage["ssl_ca"], storage["auto_migrate"]), ("MY_TEAM_SECRET", "./ca.pem", False)
        )
        self.menu("9", "S2", "pw", "y", probes=[OK])
        self.assertNotIn("ssl_ca", self.data()["storage"])

    def test_reconfiguring_keeps_a_custom_password_variable(self) -> None:
        self.edit(lambda d: d["storage"].update(password_env="MY_TEAM_SECRET"))
        self.menu("9", *server_answers("4", "db1"), "1", probes=[OK], env={"MY_TEAM_SECRET": "x"})
        self.assertEqual(self.data()["storage"]["password_env"], "MY_TEAM_SECRET")
        self.menu("9", "1", "y")
        self.menu("9", *server_answers("4", "db2"), "1", probes=[OK], env={"MY_TEAM_SECRET": "x"})
        self.assertEqual(self.data()["storage"]["password_env"], "MY_TEAM_SECRET")

    def test_database_configured_by_an_older_version_is_remembered_when_switching(self) -> None:
        self.edit(lambda d: d["storage"].update(backend="mysql", port=3306, database="old_db", username="amitd"))
        self.assertNotIn("saved_connections", self.data())
        self.menu("9", "1", "y")
        self.assertEqual(self.data()["storage"]["backend"], "memory")
        self.assertEqual(self.saved(), [("mysql", "old_db")])
        self.menu("9", "S1", "pw", probes=[OK])
        self.assertEqual(self.active(), ("mysql", "localhost", 3306, "old_db", "amitd"))

    def test_saving_the_same_connection_again_updates_it_instead_of_duplicating(self) -> None:
        self.menu("9", *server_answers("4", "db"), "pw", probes=[OK])
        self.menu("9", "4", "LOCALHOST", "", "", "", "require", "both", "y", "pw", probes=[OK])
        entries = self.data()["saved_connections"]
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["ssl_mode"], entries[0]["trace_sink"]), ("require", "both"))

    def test_passwords_are_never_written(self) -> None:
        out = self.menu("9", *server_answers("4", "db"), "s3cret-typed", probes=[OK])
        self.menu("9", *server_answers("3", "db"), "s3cret-typed", "y", probes=[OK])
        for text in (out, self.rt.read_text(encoding="utf-8")):
            self.assertNotIn("s3cret-typed", text)

    def test_delete_removes_an_inactive_connection_but_never_the_active_one(self) -> None:
        self.menu("9", *server_answers("4", "one"), "pw", probes=[OK])
        self.menu("9", *server_answers("3", "two"), "pw", "y", probes=[OK])
        before = self.rt.read_bytes()
        out = self.menu("9", "D", "S2", "C")
        self.assertIn("is the current database", out)
        self.menu("9", "D", "1", "n", "C")
        self.menu("9", "D", "x", "C", "C")
        self.assertEqual(self.rt.read_bytes(), before)
        self.menu("9", "D", "1", "y", "C")
        self.assertEqual(self.saved(), [("postgresql", "two")])
        self.assertEqual(self.active()[0], "postgresql")

    def test_invalid_saved_connections_are_rejected_with_their_position(self) -> None:
        good = {"backend": "mysql", "host": "h", "port": 3306, "database": "d", "username": "u"}
        cases: dict[str, Any] = {
            "saved_connections": "not-a-list",
            "saved_connections[0]": ["not-an-object"],
            "saved_connections[0].port": [{**good, "port": 99999}],
            "saved_connections[1].backend": [good, {**good, "backend": "sqlite"}],
            "saved_connections[0].nickname": [{**good, "nickname": "x"}],
            "saved_connections[0].password": [{**good, "password": "plain"}],
        }
        for field, value in cases.items():
            with self.subTest(field):
                self.rt.write_bytes(self.factory)
                self.edit(lambda d, v=value: d.update(saved_connections=v))
                with self.assertRaises(rc.WorkspaceConfigError) as ctx:
                    rc.load_runtime_bundle(explicit_runtime=self.rt)
                self.assertIn(field, [i.field for i in ctx.exception.issues])

    # ------------------------------------------------------------------ test before save
    def test_nothing_is_written_until_the_connection_test_passes(self) -> None:
        self.menu("9", *server_answers("4", "db"), "pw", probes=[OK])
        self.assertEqual(self.saved_during_probe["storage"]["backend"], "memory")
        self.assertEqual(self.active()[0], "mysql")

    def test_failed_connection_keeps_previous_by_default_or_saves_anyway_or_edits(self) -> None:
        self.menu("9", *server_answers("4", "working"), "pw", probes=[OK])
        before = self.rt.read_bytes()

        out = self.menu("9", *server_answers("3", "offline"), "pw", "", probes=[DOWN])
        self.assertIn("[SERVER UNREACHABLE]", out)
        self.assertNotIn("Settings are saved", out)
        self.assertEqual(self.rt.read_bytes(), before)

        self.menu("9", *server_answers("3", "offline"), "<CTRL-C>")  # Ctrl+C at the password prompt
        self.assertEqual(self.rt.read_bytes(), before)

        # [1] edit: the values just typed are offered again, only the host is corrected.
        self.menu("9", *server_answers("3", "fixed", host="typo"), "pw", "1",
                  "localhost", "", "", "", "", "", "y", "pw", "y", probes=[DOWN, OK])
        self.assertIn("Database host [typo]: ", self.prompts)
        self.assertIn("Database name [fixed]: ", self.prompts)
        self.assertEqual(self.active(), ("postgresql", "localhost", 5432, "fixed", "amitd"))
        self.assertEqual(self.saved(), [("mysql", "working"), ("postgresql", "fixed")])

        self.menu("9", *server_answers("3", "offline"), "pw", "2", "y", probes=[DOWN])
        self.assertEqual(self.active()[3], "offline")

    def test_missing_driver_does_not_replace_a_working_database_silently(self) -> None:
        out = self.menu("9", *server_answers("4", "db"), "3", missing=["pymysql"])
        self.assertIn("[DRIVER MISSING]", out)
        self.assertEqual(self.rt.read_bytes(), self.factory)

    def test_unusable_sqlite_file_is_not_saved(self) -> None:
        (self.ws / "notes.db").write_text("this is not a database" * 50, encoding="utf-8")
        out = self.menu("9", "2", "./notes.db", "y", "3")
        self.assertIn("[NOT READY]", out)
        self.assertEqual(self.rt.read_bytes(), self.factory)

    # ------------------------------------------------------------------ environment override
    def test_override_is_announced_and_the_chosen_database_is_the_one_tested(self) -> None:
        cases = {
            "ROLLBACK_CONTROL_DB_DSN": "mysql://old:dsn-secret@oldhost:3306/olddb",
            "ROLLBACK_CONTROL_DB_BACKEND": "mysql",
        }
        for var, value in cases.items():
            with self.subTest(var):
                self.rt.write_bytes(self.factory)
                out = self.menu("9", *server_answers("3", "chosen"), "pw", probes=[OK], env={var: value})
                self.assertIn(f"[OVERRIDE ACTIVE] Environment variable {var}", out)
                self.assertNotIn("dsn-secret", out)
                self.assertEqual((self.probed[0].backend, self.probed[0].database), ("postgresql", "chosen"))
                self.assertEqual(self.active()[0], "postgresql")

    def test_override_in_dotenv_is_announced_and_matching_or_absent_override_is_silent(self) -> None:
        self.assertNotIn("[OVERRIDE ACTIVE]", self.menu("0"))
        self.assertNotIn("[OVERRIDE ACTIVE]", self.menu("0", env={"ROLLBACK_CONTROL_DB_BACKEND": "memory"}))
        (self.ws / ".env").write_text("ROLLBACK_CONTROL_DB_BACKEND=mysql\n", encoding="utf-8")
        out = self.menu()
        self.assertIn("[OVERRIDE ACTIVE] ROLLBACK_CONTROL_DB_BACKEND in ", out)

    def test_main_menu_shows_the_current_database(self) -> None:
        self.assertIn("Current: memory (SQLite :memory:)", self.menu())
        self.menu("9", *server_answers("4", "db"), "pw", probes=[OK])
        self.assertIn("Current: mysql (mysql://amitd@localhost:3306/db)", self.menu())

    # ------------------------------------------------------------------ [R] reset to defaults
    def test_reset_restores_defaults_keeps_a_backup_and_touches_nothing_else(self) -> None:
        self.menu("9", *server_answers("4", "db"), "pw", probes=[OK])
        self.edit(lambda d: d["engine"].update(max_cache_entries=7))
        customised = self.rt.read_bytes()
        marker = self.ws / "output" / "my_trace.json"
        marker.write_text("{}", encoding="utf-8")

        out = self.menu("R", "maybe", "n")
        self.assertIn("1 saved connection", out)
        self.assertEqual(self.rt.read_bytes(), customised)
        self.menu("r", "<CTRL-C>")
        self.assertEqual(self.rt.read_bytes(), customised)

        out = self.menu("R", "y")
        self.assertIn("[RESET DONE]", out)
        self.assertEqual(self.data(), json.loads(self.factory))
        backup = self.ws / "runtime.json.bak"
        self.assertEqual(backup.read_bytes(), customised)
        self.assertTrue(marker.is_file())

        # A second reset has nothing to do and must not overwrite the useful backup with defaults.
        self.assertIn("already uses the default settings", self.menu("R"))
        self.assertEqual(backup.read_bytes(), customised)

    def test_reset_keeps_custom_workspace_folders(self) -> None:
        (self.ws / "input").rename(self.ws / "team_input")

        def customise(data: dict[str, Any]) -> None:
            data["paths"] = {k: v.replace("./input", "./team_input") for k, v in data["paths"].items()}
            data["storage"].update(backend="sqlite", sqlite_file="./x.db")

        self.edit(customise)
        self.menu("R", "y")
        data = self.data()
        self.assertEqual(data["paths"]["configs_dir"], "./team_input/configs")
        self.assertEqual(data["storage"], json.loads(self.factory)["storage"])

    def test_reset_repairs_a_broken_runtime_json(self) -> None:
        for name, broken in {"syntax": b"{ not json", "value": self.factory.replace(b'"memory"', b'"oracle"')}.items():
            with self.subTest(name):
                self.rt.write_bytes(broken)
                self.menu("R", "y", "0")
                self.assertEqual(self.data(), json.loads(self.factory))
                self.assertEqual((self.ws / "runtime.json.bak").read_bytes(), broken)

    def test_reset_follows_the_executable_pointer_to_the_active_workspace(self) -> None:
        exe_dir = self.ws.parent / "app"
        exe_dir.mkdir()
        pointer = exe_dir / "runtime.json"
        pointer.write_text(json.dumps({"active_workspace_runtime": str(self.rt)}), encoding="utf-8")
        pointer_before = pointer.read_bytes()
        os.chdir(exe_dir)
        self.rt.write_bytes(b"{ broken")
        self.menu("R", "y")
        self.assertEqual(self.data(), json.loads(self.factory))
        self.assertEqual(pointer.read_bytes(), pointer_before)

    def test_reset_that_cannot_produce_a_valid_workspace_changes_nothing(self) -> None:
        (self.ws / "input").rename(self.ws / "moved")
        self.edit(lambda d: d["storage"].update(backend="sqlite"))
        before = self.rt.read_bytes()
        out = self.menu("R", "y")
        self.assertIn("[NOT RESET]", out)
        self.assertEqual(self.rt.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.ws.iterdir()), ["moved", "output", "runtime.json"])


if __name__ == "__main__":
    unittest.main()
