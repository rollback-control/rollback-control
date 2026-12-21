"""
Comprehensive tests for multi-database storage architecture (SQLite :memory:/file,
PostgreSQL 15+, MySQL 8.0+ InnoDB), TraceSink persistence (`run_traces`),
runtime.json `storage` validation, cross-platform credential resolution,
and CLI `doctor` / `demo` / `traces` wiring.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rollback_control.cli import main as cli_main
from rollback_control.core.ledger import CoordinatorLedger, credit_review_decision_digest
from rollback_control.core.predicates import PredicateLeaf, PredicateNode, compute_subject_set_digest
from rollback_control.reconciliation.exposure_ledger import REFUND_CREDIT_ROUTE
from rollback_control.runtime_config import (
    WorkspaceConfigError,
    initialize_workspace,
    load_runtime_bundle,
    resolve_runtime_storage_config,
    update_runtime_storage_settings,
)
from rollback_control.scenarios.dispute_overlap import run_dispute_overlap_demo
from rollback_control.scenarios.s02_reassignment import run_s02_demo
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo
from rollback_control.simulation.ground_truth import SimulatorGroundTruth
from rollback_control.storage import (
    MYSQL_DDL,
    POSTGRES_DDL,
    SQLITE_DDL,
    SQLiteStorageEngine,
    StorageBackend,
    StorageConfig,
    StorageImmutabilityError,
    StorageTransactionConflictError,
    create_storage_engine,
    is_database_uri,
    redact_dsn,
    register_storage_backend,
    split_sql_statements,
    unregister_storage_backend,
)
from rollback_control.storage.errors import DisputeNoticeRefused
from rollback_control.storage.mysql_engine import MySQLStorageEngine, _parse_mysql_params
from rollback_control.storage.postgres_engine import PostgresStorageEngine


class _DictSQLiteCursor:
    """
    Lightweight DB-API 2.0 cursor translating PostgreSQL/MySQL DML syntax emitted by
    `RelationalStorageBase` onto an in-memory SQLite engine (initialized with `SQLITE_DDL`)
    so both `PostgresStorageEngine` and `MySQLStorageEngine` can be exercised end-to-end
    in zero-dependency CI without requiring external PostgreSQL/MySQL servers.
    """

    def __init__(self, sqlite_conn: sqlite3.Connection, dialect: str) -> None:
        self._conn = sqlite_conn
        self._dialect = dialect
        self._cur = sqlite_conn.cursor()
        self.rowcount = -1

    def _translate_sql(self, sql: str) -> str:
        s = sql.strip()
        # Handle information_schema table count probes used by health_check()
        if "information_schema.tables" in s.lower():
            return "SELECT COUNT(*) AS cnt FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        # Replace DB-API %s placeholders with SQLite ?
        s = s.replace("%s", "?")
        # Strip row-level locking clause
        s = re.sub(r"\s+FOR\s+UPDATE\b", "", s, flags=re.IGNORECASE)
        # Translate GREATEST(a, b) -> MAX(a, b)
        s = re.sub(r"\bGREATEST\s*\(", "MAX(", s, flags=re.IGNORECASE)
        # Strip PostgreSQL ::text cast
        s = s.replace("::text", "")
        if self._dialect == "mysql":
            s = re.sub(r"\bINSERT\s+IGNORE\s+INTO\b", "INSERT OR IGNORE INTO", s, flags=re.IGNORECASE)
            # Translate MySQL ON DUPLICATE KEY UPDATE ... -> SQLite ON CONFLICT DO UPDATE SET ...
            if "ON DUPLICATE KEY UPDATE" in s.upper():
                s = self._translate_mysql_upsert(s)
        return s

    @staticmethod
    def _translate_mysql_upsert(sql: str) -> str:
        m_tbl = re.search(r"INSERT\s+INTO\s+(\w+)", sql, flags=re.IGNORECASE)
        tbl = m_tbl.group(1) if m_tbl else ""
        pk_map = {
            "executions": "(tenant_id, execution_id)",
            "compiled_plans": "(tenant_id, execution_id, graph_revision)",
            "obligations": "(tenant_id, execution_id, obligation_id)",
            "edge_satisfaction_links": "(tenant_id, execution_id, successor_occurrence_id, edge_id)",
            "credit_exposure_ledger": "(tenant_id, resource_id, currency, destination_scope)",
            "processor_refund_confirmations": "(tenant_id, processor_refund_id)",
            "dispute_exposure_estimates": "(tenant_id, payment_id, dispute_id)",
            "evidence_lots": "(tenant_id, source_authority, source_effect_id, currency)",
            "verifier_watermarks": "(participant_id, subject_key)",
            "trust_keys": "(participant_id, key_id)",
            "run_traces": "(run_id)",
        }
        conflict_target = pk_map.get(tbl, "")
        before, after = re.split(r"ON\s+DUPLICATE\s+KEY\s+UPDATE", sql, maxsplit=1, flags=re.IGNORECASE)
        # Replace VALUES(col) -> excluded.col
        after = re.sub(r"VALUES\s*\(\s*(\w+)\s*\)", r"excluded.\1", after, flags=re.IGNORECASE)
        # Replace JSON_LENGTH(x) > 0 -> x != '[]'
        after = re.sub(r"JSON_LENGTH\s*\(\s*([^)]+)\s*\)\s*>\s*0", r"\1 != '[]'", after, flags=re.IGNORECASE)
        # Replace MySQL IF(cond, a, b) -> CASE WHEN cond THEN a ELSE b END
        after = re.sub(
            r"\bIF\s*\(\s*([^,]+?)\s*,\s*([^,]+?)\s*,\s*([^)]+?)\s*\)",
            r"CASE WHEN \1 THEN \2 ELSE \3 END",
            after,
            flags=re.IGNORECASE,
        )
        return f"{before}ON CONFLICT {conflict_target} DO UPDATE SET {after}"

    def execute(self, sql: str, params: Any = None) -> _DictSQLiteCursor:
        translated = self._translate_sql(sql)
        if params is None:
            self._cur.execute(translated)
        else:
            norm_params = tuple(
                (1 if p is True else (0 if p is False else p)) for p in params
            )
            self._cur.execute(translated, norm_params)
        self.rowcount = self._cur.rowcount
        return self

    def fetchone(self) -> dict[str, Any] | None:
        row = self._cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._cur.fetchall()]

    def close(self) -> None:
        self._cur.close()


class _EmulatedRelationalConnection:
    """Wraps a persistent SQLite connection to emulate a pooled PostgreSQL or MySQL connection."""

    _close_on_release = False

    def __init__(self, dialect: str) -> None:
        self._dialect = dialect
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        # Match nullable JSONB/JSON trace_reference columns declared in POSTGRES_DDL & MYSQL_DDL
        emulated_ddl = SQLITE_DDL.replace(
            "trace_reference TEXT NOT NULL DEFAULT ''",
            "trace_reference TEXT",
        )
        self._conn.executescript(emulated_ddl)
        self._conn.execute(
            """
            INSERT OR IGNORE INTO registry_state (
                registry_key, auth_revision, evidence_revision, trust_registry_epoch,
                verifier_revision, policy_revision, manifest_revision, graph_revision, owner_epoch, updated_at
            ) VALUES ('GLOBAL', 1, 1, 1, 1, 1, 1, 1, 1, 0)
            """
        )
        self._conn.commit()

    def cursor(self) -> _DictSQLiteCursor:
        return _DictSQLiteCursor(self._conn, self._dialect)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


class TestMultiDatabaseStorageAndTraces(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        unregister_storage_backend("postgresql")
        unregister_storage_backend("mysql")
        self.tmp.cleanup()

    def test_1_18_table_ddl_parity_and_statement_splitting(self) -> None:
        sqlite_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SQLITE_DDL))
        pg_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", POSTGRES_DDL))
        mysql_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", MYSQL_DDL))

        self.assertEqual(len(sqlite_tables), 20)
        self.assertEqual(sqlite_tables, pg_tables)
        self.assertEqual(sqlite_tables, mysql_tables)
        self.assertIn("run_traces", sqlite_tables)

        # Verify immutability triggers in all 3 DDLs
        for name, ddl in (("SQLITE_DDL", SQLITE_DDL), ("POSTGRES_DDL", POSTGRES_DDL), ("MYSQL_DDL", MYSQL_DDL)):
            self.assertIn("outbox_immutable_request", ddl, name)
            self.assertIn("inverse_plans_immutable", ddl, name)
            self.assertIn("OUTBOX_REQUEST_IMMUTABLE", ddl, name)
            self.assertIn("INVERSE_PLAN_IMMUTABLE", ddl, name)

        # Verify statement splitter preserves PostgreSQL $$ functions and MySQL BEGIN..END; triggers
        pg_stmts = split_sql_statements(POSTGRES_DDL)
        self.assertTrue(any("LANGUAGE plpgsql;" in s for s in pg_stmts))
        mysql_stmts = split_sql_statements(MYSQL_DDL)
        self.assertTrue(any("SIGNAL SQLSTATE '45000'" in s and s.strip().endswith("END;") for s in mysql_stmts))

    def test_2_storage_config_redaction_and_trace_sink_matrix(self) -> None:
        self.assertEqual(
            redact_dsn("postgresql://admin:super_secret@db.corp.internal:5432/rc"),
            "postgresql://admin:***@db.corp.internal:5432/rc",
        )
        self.assertEqual(redact_dsn(":memory:"), ":memory:")
        self.assertTrue(is_database_uri("postgresql://host:5432/db"))
        self.assertTrue(is_database_uri("mysql://host:3306/db"))
        self.assertFalse(is_database_uri("D:/workspace/audit.db"))
        self.assertFalse(is_database_uri("./output/audit.db"))

        # auto matrix: memory -> disk only; sqlite file -> db + disk; postgres/mysql -> db only
        self.assertEqual(StorageConfig(backend="memory", trace_sink="auto").effective_trace_sinks(), (False, True))
        self.assertEqual(StorageConfig(backend="sqlite", sqlite_file="./a.db", trace_sink="auto").effective_trace_sinks(), (True, True))
        self.assertEqual(StorageConfig(backend="postgresql", trace_sink="auto").effective_trace_sinks(), (True, False))
        self.assertEqual(StorageConfig(backend="mysql", trace_sink="auto").effective_trace_sinks(), (True, False))
        self.assertEqual(StorageConfig(backend="postgresql", trace_sink="both").effective_trace_sinks(), (True, True))
        self.assertEqual(StorageConfig(backend="memory", trace_sink="db").effective_trace_sinks(), (True, False))

    def test_3_zero_dependency_import_errors_for_uninstalled_drivers(self) -> None:
        # In the zero-dependency default environment, requesting postgresql/mysql gives an actionable ImportError
        with mock.patch.dict(sys.modules, {"psycopg": None}):
            with self.assertRaises(ImportError) as ctx_pg:
                create_storage_engine("postgresql://user@localhost:5432/rollback_control")
            self.assertIn("rollback_control[postgres]", str(ctx_pg.exception))

        with mock.patch.dict(sys.modules, {"pymysql": None}):
            with self.assertRaises(ImportError) as ctx_my:
                create_storage_engine("mysql://user@localhost:3306/rollback_control")
            self.assertIn("rollback_control[mysql]", str(ctx_my.exception))

    def test_4_runtime_config_storage_validation_secret_guard_and_dotenv(self) -> None:
        ws_root = self.tmp_path / "org_workspace"
        res = initialize_workspace(ws_root / "input", ws_root / "output", write_exe_pointer=False)
        rt_file = res.runtime_file

        # Default init creates memory backend + trace_sink=auto
        bundle = load_runtime_bundle(explicit_runtime=rt_file)
        self.assertEqual(bundle.runtime_config.storage.backend, "memory")
        self.assertEqual(bundle.runtime_config.storage.trace_sink, "auto")
        self.assertTrue(bundle.runtime_config.storage.is_memory)

        # Updating to PostgreSQL via helper writes safe config (no password in JSON)
        update_runtime_storage_settings(
            rt_file,
            backend="postgresql",
            host="pg.internal.example",
            port=5432,
            database="rc_prod",
            username="rc_svc",
            ssl_mode="require",
            trace_sink="auto",
        )
        pg_bundle = load_runtime_bundle(explicit_runtime=rt_file)
        self.assertEqual(pg_bundle.runtime_config.storage.backend, "postgresql")
        self.assertEqual(pg_bundle.runtime_config.storage.host, "pg.internal.example")

        # Workspace .env supplies password cleanly without touching runtime.json
        (ws_root / ".env").write_text('ROLLBACK_CONTROL_DB_PASSWORD="dotenv_pw_123"\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in ("ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL", "ROLLBACK_CONTROL_DB_PASSWORD", "ROLLBACK_CONTROL_DB_DSN"):
                os.environ.pop(var, None)
            resolved = resolve_runtime_storage_config(pg_bundle)
        self.assertEqual(resolved.password, "dotenv_pw_123")
        self.assertIn("rc_svc:dotenv_pw_123@pg.internal.example:5432/rc_prod", resolved.build_dsn())
        self.assertNotIn("dotenv_pw_123", resolved.display_summary())

        # Plaintext password embedded in paths.db_path URI is rejected fail-closed!
        raw_rt = json.loads(rt_file.read_text(encoding="utf-8"))
        raw_rt["paths"]["db_path"] = "postgresql://rc_svc:hardcoded_secret@pg.internal.example:5432/rc_prod"
        rt_file.write_text(json.dumps(raw_rt, indent=2), encoding="utf-8")
        with self.assertRaises(WorkspaceConfigError) as sec_ctx:
            load_runtime_bundle(explicit_runtime=rt_file)
        self.assertIn("SECURITY_VIOLATION_SECRET_IN_CONFIG", str(sec_ctx.exception))

    def test_cli_backend_override_takes_precedence_over_environment_dsn(self) -> None:
        workspace = initialize_workspace(
            self.tmp_path / "input", self.tmp_path / "output", write_exe_pointer=False
        )
        bundle = load_runtime_bundle(explicit_runtime=workspace.runtime_file)
        db_path = self.tmp_path / "environment.db"
        with mock.patch.dict(os.environ, {"ROLLBACK_CONTROL_DB_DSN": str(db_path)}):
            selected = resolve_runtime_storage_config(bundle, backend_override="memory")
            self.assertEqual(selected.build_dsn(), ":memory:")
            selected_ci = resolve_runtime_storage_config(bundle, backend_override=" Memory ")
            self.assertEqual(selected_ci.build_dsn(), ":memory:")
            selected = resolve_runtime_storage_config(bundle, backend_override="sqlite")
            self.assertEqual(selected.build_dsn(), str(db_path))

        # Switching from configured PostgreSQL (port 5432) to MySQL clears stale port/DSN
        update_runtime_storage_settings(
            workspace.runtime_file, backend="postgresql", host="db.example.internal", port=5432, database="rc_db"
        )
        pg_bundle = load_runtime_bundle(explicit_runtime=workspace.runtime_file)
        mysql_cfg = resolve_runtime_storage_config(pg_bundle, backend_override="mysql")
        self.assertEqual(mysql_cfg.backend, "mysql")
        self.assertEqual(mysql_cfg.port, 3306)
        self.assertIsNone(mysql_cfg.dsn)

    def test_validate_config_rejects_ephemeral_memory_db_trace_sink(self) -> None:
        workspace = initialize_workspace(
            self.tmp_path / "mem_sink_in", self.tmp_path / "mem_sink_out", write_exe_pointer=False
        )
        raw_rt = json.loads(workspace.runtime_file.read_text(encoding="utf-8"))
        raw_rt["storage"]["backend"] = "memory"
        raw_rt["storage"]["trace_sink"] = "db"
        workspace.runtime_file.write_text(json.dumps(raw_rt, indent=2), encoding="utf-8")
        with self.assertRaises(WorkspaceConfigError) as ctx:
            load_runtime_bundle(explicit_runtime=workspace.runtime_file)
        self.assertIn("storage.trace_sink", str(ctx.exception))

    def test_trace_lookup_requires_a_persistent_database(self) -> None:
        workspace = initialize_workspace(
            self.tmp_path / "input", self.tmp_path / "output", write_exe_pointer=False
        )
        prefix = ["--runtime", str(workspace.runtime_file), "traces"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli_main([*prefix, "list", "--db", ":memory:"]), 0)
        for action in ("show", "export"):
            with self.subTest(action=action), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli_main([*prefix, action, "missing", "--db", ":memory:"]), 1)
                self.assertIn("ephemeral database", errors.getvalue())

    def test_cli_rejects_discarding_the_only_trace_on_exit(self) -> None:
        workspace = initialize_workspace(
            self.tmp_path / "input", self.tmp_path / "output", write_exe_pointer=False
        )
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            status = cli_main([
                "--runtime", str(workspace.runtime_file), "demo", "--scenario", "S01",
                "--db", ":memory:", "--trace-sink", "db",
            ])
        self.assertEqual(status, 1)
        self.assertIn("--trace-sink disk", errors.getvalue())

    def test_benchmark_exit_status_reflects_recorded_invariants(self) -> None:
        workspace = initialize_workspace(
            self.tmp_path / "input", self.tmp_path / "output", write_exe_pointer=False
        )
        prefix = ["--runtime", str(workspace.runtime_file)]
        for count, total, expected in ((4, 5, 1), (5, 5, 0), (0, 0, 1)):
            summary = {
                "controller_invariants_preserved_count": count,
                "total_fault_scenarios_evaluated": total,
            }
            with (
                self.subTest(count=count, total=total),
                mock.patch("rollback_control.cli.run_executed_comparison", return_value={"summary": summary}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli_main([*prefix, "benchmark"]), expected)
                self.assertEqual(cli_main([*prefix, "verify", "--suite", "benchmarks"]), expected)

    def test_review_states_fit_the_relational_state_column(self) -> None:
        """The emulated connections do not enforce column widths; a real MySQL refuses a state that is too long."""
        from rollback_control.storage import schema

        states = ("OPEN", "APPROVED", "REJECTED", "CLOSED_BY_POSTING")
        for name in ("POSTGRES_DDL", "MYSQL_DDL"):
            table = getattr(schema, name).split("CREATE TABLE IF NOT EXISTS held_credit_reviews", 1)[1].split(");", 1)[0]
            match = re.search(r"\bstate VARCHAR\((\d+)\)", table)
            assert match is not None, name
            self.assertGreaterEqual(int(match.group(1)), max(map(len, states)), name)

    def test_5b_cli_lists_open_held_credit_reviews_and_doctor_warns(self) -> None:
        ws_root = self.tmp_path / "review_ws"
        res_init = initialize_workspace(ws_root / "input", ws_root / "output", write_exe_pointer=False)
        db_file = ws_root / "output" / "reviews.db"
        update_runtime_storage_settings(res_init.runtime_file, backend="sqlite", sqlite_file=str(db_file), trace_sink="auto")
        prefix = ["--runtime", str(res_init.runtime_file)]

        def run(*args: str) -> tuple[int, str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                rc = cli_main([*prefix, *args])
            return rc, out.getvalue()

        rc, doctor = run("doctor")
        self.assertEqual(rc, 0)
        self.assertNotIn("Held Credit Reviews", doctor)
        with SQLiteStorageEngine(str(db_file)) as engine:
            coord = self._credit_ledger(engine, "t", "pay", ("e1",))
            review_id = self._post_credit(coord, "t", "pay", "e1", "c1", amount=150)["review_id"]

        rc, doctor = run("doctor")
        self.assertEqual(rc, 0)  # advisory: an open review does not fail doctor
        self.assertIn("[WARN] Held Credit Reviews: 1 open", doctor)
        rc, listed = run("reviews", "list")
        self.assertEqual(rc, 0)
        self.assertIn(review_id, listed)
        self.assertIn("c1=150 (POSTING_AMOUNT_SHORT)", listed)
        self.assertIn("(0 found, state=APPROVED)", run("reviews", "list", "--state", "approved")[1])
        with SQLiteStorageEngine(str(db_file)) as engine:
            coord = CoordinatorLedger(storage_engine=engine)
            coord.sim_time = 10
            self._post_credit(coord, "t", "pay", "e1", "c2", amount=50)  # c1 + c2 = 200, still held for review
            self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "c3")["success"])  # exact: closes it
            self._post_credit(coord, "t", "pay", "e1", "c4")  # after the close: a follow-up credit
        rc, listed = run("reviews", "list")
        self.assertIn("CLOSED_BY_POSTING", listed)
        self.assertIn("after close, to acknowledge: c4=200", listed)
        rc, shown = run("reviews", "show", review_id, "--tenant", "t")
        self.assertEqual((rc, json.loads(shown)["expected_amount"]), (0, 200))
        self.assertEqual(run("reviews", "show", "rv_missing", "--tenant", "t")[0], 1)

    def test_5_sqlite_file_persists_run_traces_and_cli_traces_subcommands(self) -> None:
        ws_root = self.tmp_path / "sqlite_ws"
        res_init = initialize_workspace(ws_root / "input", ws_root / "output", write_exe_pointer=False)
        db_file = ws_root / "output" / "audit_traces.db"
        update_runtime_storage_settings(
            res_init.runtime_file,
            backend="sqlite",
            sqlite_file=str(db_file),
            trace_sink="auto",
        )

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc_doc = cli_main(["--runtime", str(res_init.runtime_file), "doctor"])
        self.assertEqual(rc_doc, 0, err_buf.getvalue())
        self.assertIn("Storage Engine (sqlite): Operational (20 tables", out_buf.getvalue())

        out_demo, err_demo = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_demo), contextlib.redirect_stderr(err_demo):
            rc_demo = cli_main(["--runtime", str(res_init.runtime_file), "demo", "--scenario", "S01"])
        self.assertEqual(rc_demo, 0, err_demo.getvalue())

        # Verify trace stored in SQLite `run_traces` table
        with SQLiteStorageEngine(str(db_file)) as storage:
            traces = storage.list_run_traces(scenario_slug="s01")
            self.assertEqual(len(traces), 1)
            run_id = traces[0]["run_id"]
            self.assertEqual(traces[0]["status"], "PASSED")
            self.assertEqual(traces[0]["trace_payload"]["scenario"], "DISPUTE_OVERLAP")
            self.assertGreater(len(storage.list_event_logs()), 0)

        # Verify CLI `traces list`, `traces show`, and `traces export`
        out_list = io.StringIO()
        with contextlib.redirect_stdout(out_list):
            self.assertEqual(cli_main(["--runtime", str(res_init.runtime_file), "traces", "list"]), 0)
        self.assertIn(run_id, out_list.getvalue())

        out_show = io.StringIO()
        with contextlib.redirect_stdout(out_show):
            self.assertEqual(cli_main(["--runtime", str(res_init.runtime_file), "traces", "show", run_id]), 0)
        shown = json.loads(out_show.getvalue())
        self.assertEqual(shown["run_id"], run_id)

        export_dir = self.tmp_path / "exported_traces"
        out_exp = io.StringIO()
        with contextlib.redirect_stdout(out_exp):
            self.assertEqual(
                cli_main(["--runtime", str(res_init.runtime_file), "traces", "export", run_id, "--out", str(export_dir)]),
                0,
            )
        self.assertTrue((export_dir / f"{run_id}_exported_trace.json").is_file())

    def test_6_postgres_and_mysql_adapters_full_end_to_end_scenarios_and_db_only_traces(self) -> None:
        for backend_name, engine_cls, scheme in (
            ("postgresql", PostgresStorageEngine, "postgresql"),
            ("mysql", MySQLStorageEngine, "mysql"),
        ):
            with self.subTest(backend=backend_name):
                emulated_conn = _EmulatedRelationalConnection(backend_name)
                try:
                    # Register factory returning real PostgresStorageEngine / MySQLStorageEngine backed by emulated DB-API
                    def _factory(dsn: str, _cls: Any = engine_cls, _conn: Any = emulated_conn) -> StorageBackend:
                        return _cls(
                            dsn,
                            auto_migrate=False,
                            connection_factory=lambda: _conn,
                        )

                    register_storage_backend(scheme, _factory)
                    dsn = f"{scheme}://rc_user:secret_pw@db.example.com:{5432 if scheme == 'postgresql' else 3306}/rc_db"
                    storage_cfg = StorageConfig(backend=backend_name, dsn=dsn, trace_sink="auto")

                    # Protocol conformance + health_check
                    eng = create_storage_engine(storage_cfg)
                    self.assertIsInstance(eng, StorageBackend)
                    hc = eng.health_check()
                    self.assertTrue(hc["ok"])
                    self.assertEqual(hc["backend"], backend_name)
                    self.assertEqual(hc["table_count"], 20)
                    self.assertNotIn("secret_pw", hc["target"])

                    # Execute ALL 4 canonical patent scenarios (S01, S02, S14, S24) against this DB adapter!
                    out_dir = self.tmp_path / f"out_{backend_name}"
                    out_dir.mkdir()
                    r1 = run_dispute_overlap_demo(verbose=False, output_dir=str(out_dir), storage_config=storage_cfg)
                    r2 = run_s02_demo(verbose=False, output_dir=str(out_dir), storage_config=storage_cfg)
                    r14 = run_s14_demo(verbose=False, output_dir=str(out_dir), storage_config=storage_cfg)
                    r24 = run_s24_demo(verbose=False, output_dir=str(out_dir), storage_config=storage_cfg)

                    for res in (r1, r2, r14, r24):
                        self.assertEqual(res["status"], "PASSED")
                        self.assertTrue(res["trace_storage"]["persisted_in_db"])
                        self.assertFalse(res["trace_storage"]["persisted_on_disk"])
                        self.assertTrue(str(res["trace_path"]).startswith(f"db://{backend_name}/run_traces/"))

                    # Because trace_sink="auto" on external DB stores traces in DB only, output_dir stays empty!
                    self.assertEqual(list(out_dir.iterdir()), [])

                    # Verify all 4 traces + redacted configs are durably stored in `run_traces` in the respective DB!
                    stored_traces = eng.list_run_traces(limit=20)
                    self.assertEqual(len(stored_traces), 4)
                    stored_slugs = {t["scenario_slug"] for t in stored_traces}
                    self.assertEqual(stored_slugs, {"s01", "s02", "s14", "s24"})
                    for t in stored_traces:
                        self.assertNotIn("secret_pw", json.dumps(t))

                    # Verify CoordinatorLedger durable key revocation & watermarks on this adapter
                    coord = CoordinatorLedger(storage_engine=eng)
                    new_epoch = eng.revoke_signing_key("processor_pay_v1", "key_test_rev", reason="rotation", sim_time=99)
                    self.assertGreaterEqual(new_epoch, 2)
                    self.assertTrue(eng.is_signing_key_revoked("processor_pay_v1", "key_test_rev"))
                    ok_wm, _ = eng.advance_verifier_watermark("processor_pay_v1", "subj_1", observation_seq=5, owner_epoch=2, sim_time=100)
                    self.assertTrue(ok_wm)
                    ok_stale, reason_stale = eng.advance_verifier_watermark("processor_pay_v1", "subj_1", observation_seq=3, owner_epoch=2, sim_time=101)
                    self.assertFalse(ok_stale)
                    self.assertIn("STALE_OBSERVATION_SEQUENCE", reason_stale)
                    self.assertIsNotNone(coord.get_or_create_execution("t_rel", "e_rel"))
                finally:
                    unregister_storage_backend(scheme)
                    emulated_conn.close()

    def test_7_postgres_and_mysql_transient_conflict_retry_and_immutability_mapping(self) -> None:
        # 1. PostgreSQL SQLSTATE 40001 retry -> succeeds on 2nd attempt
        attempts_pg = {"n": 0}

        class _PGRetryErr(Exception):
            sqlstate = "40001"

        class _FlakyPGConn:
            _close_on_release = False

            def cursor(self) -> Any:
                class _Cur:
                    rowcount = 1

                    def execute(self, sql: str, params: Any = None) -> None:
                        attempts_pg["n"] += 1
                        if attempts_pg["n"] == 1:
                            raise _PGRetryErr("could not serialize access due to concurrent update")

                    def close(self) -> None:
                        pass

                return _Cur()

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        pg_eng = PostgresStorageEngine(
            "postgresql://u@localhost:5432/db",
            auto_migrate=False,
            max_tx_retries=2,
            connection_factory=lambda: _FlakyPGConn(),
        )
        pg_eng.append_event_log(1, "TEST", "RETRY_OK", {"k": "v"})
        self.assertEqual(attempts_pg["n"], 2)

        # 2. MySQL errno 1213 deadlock exhausted -> raises StorageTransactionConflictError
        class _MySQLDeadlockErr(Exception):
            def __init__(self) -> None:
                super().__init__(1213, "Deadlock found when trying to get lock")

        class _AlwaysDeadlockMySQLConn:
            _close_on_release = False

            def cursor(self) -> Any:
                class _Cur:
                    def execute(self, sql: str, params: Any = None) -> None:
                        raise _MySQLDeadlockErr()

                    def close(self) -> None:
                        pass

                return _Cur()

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        my_eng = MySQLStorageEngine(
            "mysql://u@localhost:3306/db",
            auto_migrate=False,
            max_tx_retries=1,
            connection_factory=lambda: _AlwaysDeadlockMySQLConn(),
        )
        with self.assertRaises(StorageTransactionConflictError):
            my_eng.append_event_log(1, "TEST", "DEADLOCK", {})

        # 3. DB trigger error maps to StorageImmutabilityError
        class _ImmutConn:
            _close_on_release = False

            def cursor(self) -> Any:
                class _Cur:
                    def execute(self, sql: str, params: Any = None) -> None:
                        raise RuntimeError("OUTBOX_REQUEST_IMMUTABLE")

                    def close(self) -> None:
                        pass

                return _Cur()

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        immut_eng = PostgresStorageEngine(
            "postgresql://u@localhost:5432/db",
            auto_migrate=False,
            connection_factory=lambda: _ImmutConn(),
        )
        with self.assertRaises(StorageImmutabilityError):
            immut_eng.append_event_log(1, "TEST", "IMMUT", {})

    def test_8_runtime_json_field_schema_parity_and_strict_storage_validation(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        root_rt = json.loads((repo_root / "runtime.json").read_text(encoding="utf-8"))
        def_rt = json.loads((repo_root / "src" / "rollback_control" / "defaults" / "runtime.json").read_text(encoding="utf-8"))

        def _non_meta_keys(obj: dict[str, Any]) -> set[str]:
            return {k for k in obj if not k.startswith("_")}

        self.assertEqual(_non_meta_keys(root_rt), _non_meta_keys(def_rt))
        for section in ("paths", "storage", "scenario_configs", "engine", "default_action"):
            self.assertEqual(_non_meta_keys(root_rt[section]), _non_meta_keys(def_rt[section]), section)
        # Strict 1-to-1 invariant: every `_comment_<field>` under storage MUST match an actual sibling attribute
        for label, rt_obj in (("runtime.json", root_rt), ("defaults/runtime.json", def_rt)):
            self.assertEqual({k for k in rt_obj if k.startswith("_")}, {"_description"}, label)
            real_storage_keys = _non_meta_keys(rt_obj["storage"])
            meta_storage_keys = {k for k in rt_obj["storage"] if k.startswith("_")}
            expected_meta_keys = {"_description"} | {f"_comment_{k}" for k in real_storage_keys}
            self.assertEqual(meta_storage_keys, expected_meta_keys, label)

        # Validate repo-root runtime.json loads cleanly with every field bound
        bundle = load_runtime_bundle(explicit_runtime=repo_root / "runtime.json")
        self.assertEqual(bundle.runtime_config.storage.backend, "memory")
        self.assertEqual(bundle.runtime_config.storage.ssl_mode, "prefer")
        self.assertEqual(bundle.runtime_config.storage.trace_sink, "auto")

        # Invalid ssl_mode & non-string host/password_env fail closed
        ws_root = self.tmp_path / "strict_val_ws"
        init_res = initialize_workspace(ws_root / "input", ws_root / "output", write_exe_pointer=False)
        bad_rt = json.loads(init_res.runtime_file.read_text(encoding="utf-8"))
        bad_rt["storage"]["ssl_mode"] = "requried"
        bad_rt["storage"]["host"] = 12345
        bad_rt["storage"]["password_env"] = True
        init_res.runtime_file.write_text(json.dumps(bad_rt, indent=2), encoding="utf-8")

        with self.assertRaises(WorkspaceConfigError) as err_ctx:
            load_runtime_bundle(explicit_runtime=init_res.runtime_file)
        msg = str(err_ctx.exception)
        self.assertIn("storage.ssl_mode", msg)
        self.assertIn("storage.host", msg)
        self.assertIn("storage.password_env", msg)

    def test_refused_refund_preserves_credit_capacity_and_token(self) -> None:
        for dialect, engine_class in (("postgresql", PostgresStorageEngine), ("mysql", MySQLStorageEngine)):
            with self.subTest(dialect=dialect), contextlib.ExitStack() as stack:
                connection = _EmulatedRelationalConnection(dialect)
                stack.callback(connection.close)
                engine = stack.enter_context(engine_class(
                    f"{dialect}://localhost/test", connection_factory=lambda conn=connection: conn, auto_migrate=False,
                ))
                tenant = "test-tenant"
                payment = "test-payment"
                engine.persist_credit_exposure(payment, "USD", 100, 0, 0, 0, 0, tenant_id=tenant)
                before = engine.get_credit_exposure(payment, tenant_id=tenant)
                revisions = engine.get_execution_revisions(tenant, "exec")
                revisions["trust_epoch"] = revisions["trust_registry_epoch"]
                for _ in range(2):
                    result = engine.atomic_gate1_transaction(
                        tenant_id=tenant, exec_id="exec", occurrence_id="refund", token_id="token",
                        token_revisions=revisions, row={}, is_notification=False, completion_requested=False,
                        is_financial_refund=True, payment_id=payment, refund_amount=100,
                        params={"currency": "USD", "evidence_lot_id": "missing-lot"}, sim_time=1,
                    )
                    self.assertEqual(result["error"], "EVIDENCE_LOT_NOT_FOUND")
                    self.assertEqual(engine.get_credit_exposure(payment, tenant_id=tenant), before)
                    self.assertIsNone(engine.get_outbox_row(tenant, "exec", "refund"))
                    self.assertFalse(engine.is_token_consumed("token"))

                # Even when BOTH credit exposure and lot allocation succeed, a later Gate 1 refusal
                # (missing satisfaction link) must roll back both reservations cleanly.
                engine.persist_evidence_lot(
                    {
                        "lot_id": "lot_1",
                        "tenant_id": tenant,
                        "source_authority": "PROCESSOR",
                        "source_effect_id": "eff_1",
                        "source_sequence": 1,
                        "evidence_id": "ev_lot_1",
                        "subject_scope": {"payment_id": payment},
                        "amount_minor_units": 100,
                        "currency": "USD",
                        "state": "FINAL",
                    },
                    sim_time=1,
                )
                refused_after_lot = engine.atomic_gate1_transaction(
                    tenant_id=tenant,
                    exec_id="exec",
                    occurrence_id="refund_with_lot",
                    token_id="token_lot",
                    token_revisions=revisions,
                    row={"required_edge_id": "edge_missing"},
                    is_notification=False,
                    completion_requested=False,
                    is_financial_refund=True,
                    payment_id=payment,
                    refund_amount=100,
                    params={"currency": "USD", "evidence_lot_id": "lot_1"},
                    sim_time=2,
                )
                self.assertEqual(refused_after_lot["error"], "MISSING_OR_UNVERIFIED_SATISFACTION_LINK")
                self.assertEqual(engine.get_credit_exposure(payment, tenant_id=tenant), before)
                ok_alloc, alloc_status = engine.atomic_allocate_lot(
                    "alloc_verify_free", "lot_1", tenant, "exec", "CUSTOMER_CREDIT", "verify_occ", 100, sim_time=3
                )
                self.assertTrue(ok_alloc, alloc_status)

                # Negative lookups on nonexistent executions must roll back without creating phantom executions
                ok_res, err_res, _, _ = engine.atomic_resolve_original_obligation(
                    tenant, "phantom_exec_1", "MISSING_OB", "VERIFIER_X", {"evidence_id": "ev_x"}, sim_time=4
                )
                self.assertFalse(ok_res)
                self.assertEqual(err_res, "OBLIGATION_NOT_FOUND")
                self.assertIsNone(engine.get_execution(tenant, "phantom_exec_1"))

                gate2_missing = engine.atomic_gate2_claim(tenant, "phantom_exec_2", "missing_occ", sim_time=4)
                self.assertFalse(gate2_missing["success"])
                self.assertEqual(gate2_missing["error"], "OUTBOX_ROW_NOT_FOUND")
                self.assertIsNone(engine.get_execution(tenant, "phantom_exec_2"))

    @contextlib.contextmanager
    def _credit_engines(self) -> Iterator[list[tuple[str, StorageBackend]]]:
        """SQLite plus both relational engines, so credit identity rules are proven on each of them."""
        with contextlib.ExitStack() as stack:
            engines: list[tuple[str, StorageBackend]] = [("sqlite", stack.enter_context(SQLiteStorageEngine(":memory:")))]
            for dialect, engine_class in (("postgresql", PostgresStorageEngine), ("mysql", MySQLStorageEngine)):
                connection = _EmulatedRelationalConnection(dialect)
                stack.callback(connection.close)
                engines.append((dialect, stack.enter_context(engine_class(
                    f"{dialect}://localhost/test", connection_factory=lambda conn=connection: conn, auto_migrate=False,
                ))))
            yield engines

    @staticmethod
    def _credit_ledger(engine: StorageBackend, tenant: str, payment: str, execs: tuple[str, ...]) -> CoordinatorLedger:
        coord = CoordinatorLedger(storage_engine=engine)
        coord.sim_time = 10
        coord.exposure_manager.initialize_account(payment, 400, "USD", tenant_id=tenant, destination_scope="acct")
        _, _, digest = compute_subject_set_digest([payment])
        for exec_id in execs:
            coord.register_obligation(tenant, exec_id, "REFUND_OB", {
                "type": "CUSTOMER_CREDIT", "state": "OPEN",
                "subject_scope": {"subjects": [payment], "subject_set_digest": digest},
            })
        return coord

    @staticmethod
    def _post_credit(
        coord: CoordinatorLedger, tenant: str, payment: str, exec_id: str, effect_id: str,
        *, route: str = REFUND_CREDIT_ROUTE, evidence_id: str | None = None, obligation_id: str = "REFUND_OB",
        bind: bool = True, trace_reference: Any = None, amount: int = 200, forge_amount: int | None = None,
    ) -> dict[str, Any]:
        """
        Posts a bank credit. `bind` names the credit the refund expects; without it only the route matches.
        `trace_reference` is signed into the posting, e.g. {"reference_type": "ARN", "reference_value": "..."}.
        """
        _, _, digest = compute_subject_set_digest([payment])
        payload: dict[str, Any] = {
            "tenant_id": tenant, "payment_id": payment, "subject_set_digest": digest, "currency": "USD",
            "destination_scope": "acct", "amount": amount, "finality": "FINAL", "credit_effect_id": effect_id,
            "credit_route": route, "closure_data": {"bank_settlement_final": True},
            "observed_time": 10, "valid_until": 600,
        }
        if evidence_id is not None:
            payload["evidence_id"] = evidence_id
        if trace_reference is not None:
            payload["trace_reference"] = trace_reference
        evidence = coord.verifier_registry.sign_evidence("service_issuer_posting_v1", "key_issuer_posting_v1", payload)
        if forge_amount is not None:
            evidence["amount"] = forge_amount  # changed after signing
        return coord.verify_and_resolve_customer_credit(
            tenant, exec_id, payment, obligation_id, evidence,
            expected_amount=200, expected_route=REFUND_CREDIT_ROUTE,
            expected_credit_effect_id=effect_id if bind else None,
        )

    def _assert_rejected_unchanged(
        self, engine: StorageBackend, coord: CoordinatorLedger, exec_id: str, error: str, **post: Any
    ) -> None:
        exposure = engine.get_credit_exposure("pay", tenant_id="t")
        revisions = engine.get_execution_revisions("t", exec_id)
        result = self._post_credit(coord, "t", "pay", exec_id, **post)
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], error)
        obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
        assert obligation is not None
        self.assertEqual(obligation["state"], "OPEN")
        self.assertEqual(engine.get_credit_exposure("pay", tenant_id="t"), exposure)
        self.assertEqual(engine.get_execution_revisions("t", exec_id), revisions)

    def test_dispute_credit_never_resolves_a_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self._assert_rejected_unchanged(
                        engine, coord, "e1", "ISSUER_POSTING_VERIFICATION_FAILED", effect_id="disp_1", route="DISPUTE"
                    )

    def test_dispute_amount_and_number_must_match_signed_notice_on_any_engine(self) -> None:
        _, _, digest = compute_subject_set_digest(["pay"])

        def notify(coord: CoordinatorLedger, dispute_id: str, dispute_amount: int, signed: dict[str, Any]) -> dict[str, Any]:
            evidence = coord.verifier_registry.sign_evidence("processor_pay_v1", "key_processor_pay_v1", {
                "event": "charge.dispute.created", "payment_id": "pay", "currency": "USD",
                "tenant_id": "t", "subject_set_digest": digest, "observation_sequence": 1,
                "observed_time": 10, "valid_until": 200, **signed,
            })
            return coord.record_authenticated_dispute_notification("t", "e1", "pay", dispute_id, dispute_amount, evidence)

        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    revisions = engine.get_execution_revisions("t", "e1")
                    exposure = engine.get_credit_exposure("pay", tenant_id="t")

                    # Different, wrong type or missing: all refused, and nothing is stored.
                    bad_notices: tuple[tuple[str, str, int, dict[str, Any]], ...] = (
                        ("amount", "d1", 1, {"dispute_id": "d1", "amount": 400}),
                        ("amount", "d1", 500, {"dispute_id": "d1", "amount": 400}),
                        ("amount", "d1", 400, {"dispute_id": "d1", "amount": "400"}),
                        ("amount", "d1", 400, {"dispute_id": "d1"}),
                        ("dispute_id", "d2", 400, {"dispute_id": "d1", "amount": 400}),
                        ("dispute_id", "D1", 400, {"dispute_id": "d1", "amount": 400}),
                        ("dispute_id", "1", 400, {"dispute_id": 1, "amount": 400}),
                        ("dispute_id", "d1", 400, {"amount": 400}),
                    )
                    for field, dispute_id, dispute_amount, signed in bad_notices:
                        case = (dispute_id, dispute_amount, signed)
                        refused = notify(coord, dispute_id, dispute_amount, signed)
                        self.assertFalse(refused["success"], case)
                        self.assertEqual(refused["error"], "DISPUTE_AUTHENTICATION_FAILED", case)
                        self.assertIn(field, refused["details"], case)
                        self.assertIsNone(engine.get_dispute_exposure_estimate("t", "pay", dispute_id), case)
                    self.assertIsNone(engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION"))
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self.assertEqual(engine.get_credit_exposure("pay", tenant_id="t"), exposure)

                    # A refused notice does not stop the correct one from being recorded.
                    self.assertTrue(notify(coord, "d1", 400, {"dispute_id": "d1", "amount": 400})["success"])
                    estimate = engine.get_dispute_exposure_estimate("t", "pay", "d1")
                    assert estimate is not None
                    self.assertEqual(estimate["amount_minor_units"], 400)

    @staticmethod
    def _notify_dispute(
        coord: CoordinatorLedger, dispute_id: str, amount: int, *, exec_id: str = "e1", payment: str = "pay",
        currency: str = "USD", evidence_id: str | None = None, obligation_id: str = "DISPUTE_MUTUAL_EXCLUSION",
        sequence: int | None = 1,
    ) -> dict[str, Any]:
        """Records a signed dispute notice. A corrected amount needs a newer `sequence` than the saved notice."""
        _, _, digest = compute_subject_set_digest([payment])
        notice: dict[str, Any] = {
            "event": "charge.dispute.created", "payment_id": payment, "dispute_id": dispute_id, "amount": amount,
            "currency": currency, "tenant_id": "t", "subject_set_digest": digest, "observation_sequence": sequence,
            "observed_time": 10, "valid_until": 200,
        }
        if sequence is None:
            del notice["observation_sequence"]
        if evidence_id is not None:
            notice["evidence_id"] = evidence_id
        evidence = coord.verifier_registry.sign_evidence("processor_pay_v1", "key_processor_pay_v1", notice)
        return coord.record_authenticated_dispute_notification(
            "t", exec_id, payment, dispute_id, amount, evidence, obligation_id=obligation_id
        )

    @staticmethod
    def _authorize_refund(coord: CoordinatorLedger, exec_id: str, payment: str = "pay", amount: int = 100) -> dict[str, Any]:
        occurrence = f"refund_{exec_id}"
        params = {"payment_id": payment, "amount": amount, "currency": "USD", "idempotency_key": f"key_{exec_id}"}
        token = coord.issue_authorization_token("t", exec_id, occurrence, "processor_pay_v1", "refund", params, expiry=100)
        return coord.gateway.authorize(
            "t", exec_id, token, occurrence, "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100,
        )

    def _assert_dispute_exposure(self, engine: StorageBackend, amount: int, payment: str = "pay") -> None:
        exposure = engine.get_credit_exposure(payment, tenant_id="t")
        assert exposure is not None
        self.assertTrue(exposure["dispute_reconciliation_open"])
        self.assertEqual(exposure["policy_counted_issuer_exposure"], amount)
        self.assertEqual(
            exposure["retained_overlap_exposure"],
            amount + exposure["refund_pending"] + exposure["processor_refund_confirmed"],
        )

    def test_dispute_saved_before_the_payment_blocks_its_refunds_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = CoordinatorLedger(storage_engine=engine)
                    coord.sim_time = 10
                    self.assertTrue(self._notify_dispute(coord, "d1", 150, exec_id="disputes")["success"])
                    self.assertIsNone(engine.get_credit_exposure("pay", tenant_id="t"))

                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self._assert_dispute_exposure(engine, 150)
                    summary = coord.exposure_manager.accounts[("t", "pay", "USD", "acct")]
                    self.assertTrue(summary["dispute_reconciliation_open"])
                    self.assertFalse(coord.exposure_manager.allocate_pending_refund("pay", 1, tenant_id="t"))
                    self.assertEqual(
                        self._authorize_refund(coord, "e1")["error"], "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"
                    )
                    # Another payment, and the same payment number of another tenant, are not affected.
                    coord.exposure_manager.initialize_account("pay_2", 400, "USD", tenant_id="t")
                    coord.exposure_manager.initialize_account("pay", 400, "USD", tenant_id="t2")
                    self.assertTrue(self._authorize_refund(coord, "e2", "pay_2")["success"])
                    other = engine.get_credit_exposure("pay", tenant_id="t2")
                    assert other is not None
                    self.assertFalse(other["dispute_reconciliation_open"])

    def test_creating_the_payment_again_keeps_its_dispute_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self.assertTrue(self._notify_dispute(coord, "d1", 150, exec_id="disputes")["success"])
                    coord.exposure_manager.initialize_account("pay", 400, "USD", tenant_id="t", destination_scope="acct")
                    self._assert_dispute_exposure(engine, 150)
                    self.assertEqual(
                        self._authorize_refund(coord, "e1")["error"], "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION"
                    )
                    # The same holds for a dispute that was counted without a saved notice.
                    coord.exposure_manager.initialize_account("pay_2", 400, "USD", tenant_id="t")
                    self.assertTrue(coord.exposure_manager.record_issuer_dispute_overlap("pay_2", 70, "d2", tenant_id="t"))
                    coord.exposure_manager.initialize_account("pay_2", 400, "USD", tenant_id="t")
                    self._assert_dispute_exposure(engine, 70, "pay_2")

    def test_creating_the_payment_again_keeps_its_refunds_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    def register(limit: int = 400, engine: StorageBackend = engine) -> CoordinatorLedger:
                        coord = CoordinatorLedger(storage_engine=engine)  # a restarted worker has no memory
                        coord.sim_time = 10
                        coord.exposure_manager.initialize_account("pay", limit, "USD", tenant_id="t")
                        return coord

                    def stored(engine: StorageBackend = engine) -> dict[str, Any]:
                        exposure = engine.get_credit_exposure("pay", tenant_id="t")
                        assert exposure is not None
                        return exposure

                    self.assertTrue(self._authorize_refund(register(), "e1", amount=400)["success"])
                    pending = stored()
                    self.assertEqual(pending["refund_pending"], 400)
                    coord = register()
                    self.assertEqual(stored(), pending)
                    self.assertFalse(coord.exposure_manager.allocate_pending_refund("pay", 1, tenant_id="t"))
                    self.assertFalse(self._authorize_refund(coord, "e2", amount=400)["success"])

                    receipt = {"processor_refund_id": "re_1"}
                    self.assertTrue(
                        coord.exposure_manager.confirm_processor_refund("pay", 400, receipt, tenant_id="t")
                    )
                    confirmed = stored()
                    self.assertEqual((confirmed["refund_pending"], confirmed["processor_refund_confirmed"]), (0, 400))
                    coord = register()
                    self.assertEqual(stored(), confirmed)
                    self.assertFalse(coord.exposure_manager.allocate_pending_refund("pay", 1, tenant_id="t"))
                    # The receipt is kept too, so a repeated confirmation is still recognised.
                    coord.exposure_manager.confirm_processor_refund("pay", 400, receipt, tenant_id="t")
                    self.assertEqual(stored(), confirmed)

                    # Only the limit can change, and the earlier refund counts against the new one.
                    coord = register(limit=500)
                    self.assertEqual((stored()["max_allowable_credit"], stored()["processor_refund_confirmed"]), (500, 400))
                    self.assertFalse(coord.exposure_manager.allocate_pending_refund("pay", 101, tenant_id="t"))
                    self.assertTrue(coord.exposure_manager.allocate_pending_refund("pay", 100, tenant_id="t"))

    def test_disputes_on_one_payment_add_up_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self._notify_dispute(coord, "d1", 100)
                    self._notify_dispute(coord, "d2", 50)
                    self._assert_dispute_exposure(engine, 150)
                    # A corrected amount, with a newer signed sequence, replaces the earlier one of the same dispute.
                    self.assertTrue(self._notify_dispute(coord, "d1", 120, sequence=2)["success"])
                    self._assert_dispute_exposure(engine, 170)
                    # An estimate recorded without a notice cannot hide the saved disputes.
                    coord.exposure_manager.record_issuer_dispute_overlap("pay", 10, "d3", tenant_id="t")
                    self._assert_dispute_exposure(engine, 170)
                    # The processor may write the currency in small letters. Sequences count up per payment.
                    self._notify_dispute(coord, "d4", 30, currency="usd", sequence=3)
                    self._assert_dispute_exposure(engine, 200)
                    # A higher estimate stays when a notice is repeated; only a corrected notice may lower it.
                    coord.exposure_manager.record_issuer_dispute_overlap("pay", 300, "d3", tenant_id="t")
                    self._notify_dispute(coord, "d4", 30, sequence=3)
                    self._assert_dispute_exposure(engine, 300)
                    self.assertTrue(self._notify_dispute(coord, "d4", 20, sequence=4)["success"])
                    self._assert_dispute_exposure(engine, 190)
                    # Amounts in another currency cannot be added, but they still block.
                    coord.exposure_manager.initialize_account("pay_eur", 400, "USD", tenant_id="t")
                    with self.assertLogs("rollback_control.storage", "WARNING") as logs:
                        self._notify_dispute(coord, "d5", 90, payment="pay_eur", currency="EUR", exec_id="disputes")
                    self.assertIn("DISPUTE_CURRENCY_MISMATCH", logs.output[0])
                    self._assert_dispute_exposure(engine, 0, "pay_eur")
                    self.assertFalse(self._authorize_refund(coord, "e5", "pay_eur")["success"])

    def test_repeated_dispute_notice_changes_nothing_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))

                    def state(engine: StorageBackend = engine) -> tuple[Any, ...]:
                        return (
                            engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION"),
                            engine.get_credit_exposure("pay", tenant_id="t"),
                            engine.get_execution_revisions("t", "e1"),
                            engine.get_dispute_exposure_estimate("t", "pay", "d1"),
                        )

                    self.assertTrue(self._notify_dispute(coord, "d1", 100, evidence_id="ev_1")["success"])
                    coord.register_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION", {
                        "type": "DISPUTE_RECONCILIATION", "state": "RESOLVED",
                    })
                    before = state()
                    self.assertEqual(before[0]["state"], "RESOLVED")
                    for evidence_id in ("ev_1", "ev_2"):
                        repeated = self._notify_dispute(coord, "d1", 100, evidence_id=evidence_id)
                        self.assertTrue(repeated["success"])
                        self.assertEqual(repeated["evidence_id"], "ev_1")
                        self.assertEqual(repeated["auth_revision"], before[2]["auth_revision"])
                        self.assertEqual(repeated["evidence_revision"], before[2]["evidence_revision"])
                        self.assertEqual(state(), before)

                    # A newer corrected amount, another dispute, or the first report in another execution is news.
                    self.assertTrue(self._notify_dispute(coord, "d1", 110, evidence_id="ev_3", sequence=2)["success"])
                    reopened = engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION")
                    assert reopened is not None
                    self.assertEqual(reopened["state"], "ACTIVE")
                    self._assert_dispute_exposure(engine, 110)
                    self._notify_dispute(coord, "d1", 110, exec_id="e2", evidence_id="ev_4", sequence=2)
                    elsewhere = engine.get_obligation("t", "e2", "DISPUTE_MUTUAL_EXCLUSION")
                    assert elsewhere is not None
                    self.assertEqual(elsewhere["state"], "ACTIVE")

    def test_dispute_corrections_need_a_newer_signed_sequence_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))

                    def state(dispute_id: str = "d1", engine: StorageBackend = engine) -> tuple[Any, ...]:
                        estimate = engine.get_dispute_exposure_estimate("t", "pay", dispute_id)
                        proof = engine.get_effect_evidence(estimate["evidence_id"]) if estimate else None
                        return (
                            estimate, proof["payload"]["amount"] if proof else None,
                            engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION"),
                            engine.get_credit_exposure("pay", tenant_id="t"),
                            engine.get_execution_revisions("t", "e1"),
                        )

                    def refused(code: str, amount: int, coord: CoordinatorLedger = coord, **notice: Any) -> None:
                        before = state()
                        result = self._notify_dispute(coord, "d1", amount, **notice)
                        self.assertEqual((result["success"], result.get("error")), (False, code), notice)
                        self.assertEqual(state(), before, notice)

                    self.assertTrue(self._notify_dispute(coord, "d1", 100, evidence_id="ev_1")["success"])
                    # Two amounts with the same sequence: nobody can tell which is right, so neither replaces the other.
                    refused("DISPUTE_CORRECTION_CONFLICT", 120, evidence_id="ev_2")
                    # The verifier refuses a notice without a signed sequence before storage sees it.
                    refused("DISPUTE_AUTHENTICATION_FAILED", 120, evidence_id="ev_2", sequence=None)
                    self.assertTrue(self._notify_dispute(coord, "d1", 120, evidence_id="ev_3", sequence=2)["success"])
                    self._assert_dispute_exposure(engine, 120)
                    self.assertEqual(state()[1], 120)

                    # Replaying the first notice brings back nothing, even after the dispute was resolved.
                    coord.register_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION", {
                        "type": "DISPUTE_RECONCILIATION", "state": "RESOLVED",
                    })
                    refused("DISPUTE_AUTHENTICATION_FAILED", 100, evidence_id="ev_1")
                    resolved = engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION")
                    assert resolved is not None
                    self.assertEqual(resolved["state"], "RESOLVED")
                    # An evidence id names one signed notice for ever.
                    refused("EVIDENCE_ID_CONFLICT", 130, evidence_id="ev_3", sequence=3)
                    rejected = [e["details"]["reason"] for e in engine.list_event_logs()
                                if e["event"] == "DISPUTE_NOTICE_REJECTED"]
                    self.assertEqual(rejected, ["DISPUTE_CORRECTION_CONFLICT", "EVIDENCE_ID_CONFLICT"])

                    # Without evidence ids, each version still gets its own id, so the stored proof matches the count.
                    self.assertTrue(self._notify_dispute(coord, "d2", 100, sequence=4)["success"])
                    first = state("d2")
                    self.assertTrue(self._notify_dispute(coord, "d2", 140, sequence=5)["success"])
                    second = state("d2")
                    self.assertNotEqual(first[0]["evidence_id"], second[0]["evidence_id"])
                    self.assertEqual((second[0]["amount_minor_units"], second[1]), (140, 140))
                    self.assertGreater(second[4]["evidence_revision"], first[4]["evidence_revision"])
                    self._assert_dispute_exposure(engine, 260)

    def test_notice_verified_before_a_newer_correction_cannot_overwrite_it_on_any_engine(self) -> None:
        """
        Two workers: one has verified the first notice when the other commits a newer correction. The verifier's
        watermark no longer helps the first worker, so the dispute transaction itself must refuse the older notice.
        """
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    verified: list[dict[str, Any]] = []
                    record = engine.atomic_record_dispute_notification

                    def keep(
                        _record: Any = record, _verified: list[dict[str, Any]] = verified, **call: Any
                    ) -> tuple[int, int]:
                        _verified.append(json.loads(json.dumps(call)))
                        return _record(**call)

                    with mock.patch.object(engine, "atomic_record_dispute_notification", side_effect=keep):
                        self.assertTrue(self._notify_dispute(coord, "d1", 100, evidence_id="ev_1")["success"])
                    self.assertTrue(self._notify_dispute(coord, "d1", 120, evidence_id="ev_2", sequence=2)["success"])
                    coord.register_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION", {
                        "type": "DISPUTE_RECONCILIATION", "state": "RESOLVED",
                    })

                    def unchanged(engine: StorageBackend = engine) -> tuple[Any, ...]:
                        return (
                            engine.get_dispute_exposure_estimate("t", "pay", "d1"),
                            engine.get_obligation("t", "e1", "DISPUTE_MUTUAL_EXCLUSION"),
                            engine.get_credit_exposure("pay", tenant_id="t"),
                            engine.get_execution_revisions("t", "e1"),
                        )

                    before = unchanged()
                    resent = json.loads(json.dumps(verified[0]))
                    resent["evidence_record"]["evidence_id"] = "ev_1_resent"
                    unordered = json.loads(json.dumps(verified[0]))
                    unordered["evidence_record"]["evidence_id"] = "ev_unordered"
                    del unordered["evidence_record"]["payload"]["observation_sequence"]
                    for label, call, code in (
                        ("stored", verified[0], "DISPUTE_NOTICE_SUPERSEDED"),
                        ("resent", resent, "DISPUTE_NOTICE_SUPERSEDED"),
                        ("unordered", unordered, "DISPUTE_CORRECTION_UNORDERED"),
                    ):
                        with self.subTest(notice=label), self.assertRaises(DisputeNoticeRefused) as refusal:
                            engine.atomic_record_dispute_notification(**call)
                        self.assertEqual(refusal.exception.code, code)
                        self.assertEqual(unchanged(), before)
                    self.assertEqual(before[0]["amount_minor_units"], 120)
                    self.assertEqual(before[1]["state"], "RESOLVED")

    def test_retry_stops_for_a_dispute_saved_by_another_execution_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    coord.exposure_manager.initialize_account("pay_2", 400, "USD", tenant_id="t")
                    sim = SimulatorGroundTruth()
                    sim.bind_gateway(coord.gateway)
                    for exec_id, payment in (("e1", "pay"), ("e2", "pay_2")):
                        sim.seed_payment(payment, 400, "USD")
                        self.assertTrue(self._authorize_refund(coord, exec_id, payment)["success"])
                        self.assertTrue(coord.gate2_claim("t", exec_id, f"refund_{exec_id}")["success"])
                        coord.gateway.submit_claimed_outbox_record("t", exec_id, f"refund_{exec_id}", sim)
                        coord.record_operation_timeout_unknown("t", exec_id, f"refund_{exec_id}", is_compensation=False)
                    self._notify_dispute(coord, "d1", 100, exec_id="disputes")

                    def retry(exec_id: str, coord: CoordinatorLedger = coord, sim: Any = sim) -> dict[str, Any]:
                        return coord.dispatch_automatic_retry(
                            tenant_id="t", exec_id=exec_id, occurrence_id=f"refund_{exec_id}", adapter_or_simulator=sim,
                            initial_dispatch_time=10, remaining_delay_bound_sec=1,
                        )

                    withheld = retry("e1")
                    self.assertFalse(withheld["success"])
                    self.assertEqual(withheld["reasons"], ["DISPUTE_RECONCILIATION_BLOCK"])
                    # Without a dispute, the same retry is allowed and pays nothing extra.
                    self.assertTrue(retry("e2")["success"])
                    self.assertEqual(sim.payments["pay_2"]["refunded_amount"], 100)

    def test_one_bank_credit_resolves_only_one_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    # The bank may deliver the same event again: same refund, still accepted, nothing re-authorized.
                    revisions = engine.get_execution_revisions("t", "e1")
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)

                    for evidence_id in (None, "ev_other_envelope"):
                        self._assert_rejected_unchanged(
                            engine, coord, "e2", "ISSUER_CREDIT_ALREADY_APPLIED",
                            effect_id="credit_1", evidence_id=evidence_id,
                        )
                    same_exec = self._post_credit(coord, "t", "pay", "e1", "credit_1", obligation_id="REFUND_OB_2")
                    self.assertEqual(same_exec.get("error"), "ISSUER_CREDIT_ALREADY_APPLIED")
                    self.assertIsNone(engine.get_obligation("t", "e1", "REFUND_OB_2"))

                    # A second, distinct bank credit resolves the second refund; ids are compared exactly.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e2", "CREDIT_1", evidence_id="ev_2")["success"])

    def test_route_only_credit_is_held_while_another_refund_is_open_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    sim = SimulatorGroundTruth()
                    sim.bind_gateway(coord.gateway)
                    # Two refunds of one payment: the route alone cannot tell which one this credit belongs to.
                    self._assert_rejected_unchanged(
                        engine, coord, "e1", "AMBIGUOUS_CREDIT_HELD", effect_id="credit_2", bind=False
                    )
                    self.assertFalse(self._send_completed_email(coord, sim, "e1")["success"])
                    self.assertEqual(sim.delivered_notifications, [])
                    held = [e["details"] for e in engine.list_event_logs() if e["event"] == "ISSUER_POSTING_REJECTED"]
                    self.assertEqual(
                        [(d["reason"], d["credit_effect_id"], d["obligation_id"]) for d in held],
                        [("AMBIGUOUS_CREDIT_HELD", "credit_2", "REFUND_OB")],
                    )
                    # A named credit is not ambiguous and resolves its own refund.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e2", "credit_2")["success"])
                    # With no other refund of the payment open, the route identifies the remaining one.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1", bind=False)["success"])

                    # Open refunds of another payment or another tenant do not make a credit ambiguous.
                    other = self._credit_ledger(engine, "t", "pay_x", ("e3",))
                    for tenant, exec_id, payment in (("t", "e4", "pay_y"), ("t2", "e5", "pay_x")):
                        _, _, digest = compute_subject_set_digest([payment])
                        other.register_obligation(tenant, exec_id, "REFUND_OB", {
                            "type": "CUSTOMER_CREDIT", "state": "OPEN",
                            "subject_scope": {"subjects": [payment], "subject_set_digest": digest},
                        })
                    self.assertTrue(self._post_credit(other, "t", "pay_x", "e3", "credit_x", bind=False)["success"])

    def test_refund_terms_are_read_from_the_stored_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self.assertIsNone(coord.refund_instruction_terms("t", "e1", "refund_e1"))
                    self.assertTrue(self._authorize_refund(coord, "e1", amount=150)["success"])
                    # Authorized but never handed over for dispatch: nothing was sent that a posting could confirm.
                    self.assertIsNone(coord.refund_instruction_terms("t", "e1", "refund_e1"))
                    self.assertTrue(coord.gate2_claim("t", "e1", "refund_e1")["success"])
                    expected = {"payment_id": "pay", "amount": 150, "currency": "USD", "idempotency_key": "key_e1"}
                    self.assertEqual(coord.refund_instruction_terms("t", "e1", "refund_e1"), expected)
                    # A restarted worker reads the same terms back from the database.
                    restarted = CoordinatorLedger(storage_engine=engine)
                    self.assertEqual(restarted.refund_instruction_terms("t", "e1", "refund_e1"), expected)
                    self.assertIsNone(restarted.refund_instruction_terms("t", "e2", "refund_e1"))

    def _dispatched_refund(self, coord: CoordinatorLedger, exec_id: str, *, status: str = "SUCCEEDED") -> None:
        """Takes a $200 refund through Gate 1 and Gate 2 and records the processor's status as re_<exec_id>."""
        self.assertTrue(self._authorize_refund(coord, exec_id, amount=200)["success"])
        self.assertTrue(coord.gate2_claim("t", exec_id, f"refund_{exec_id}")["success"])
        coord.exposure_manager.confirm_processor_refund(
            "pay", 200, provider_status=status, sim_time=10, tenant_id="t", processor_refund_id=f"re_{exec_id}"
        )

    @staticmethod
    def _record_reference(
        coord: CoordinatorLedger, exec_id: str, arn: str, *, sign: bool = True, **changes: Any
    ) -> dict[str, Any]:
        """
        Delivers the processor's signed update for refund_<exec_id> carrying `arn`. `changes` replaces fields of
        the signed update; with sign=False they are changed after signing, as a forger would.
        """
        _, _, digest = compute_subject_set_digest(["pay"])
        update: dict[str, Any] = {
            "event": "refund.updated", "tenant_id": "t", "payment_id": "pay", "subject_set_digest": digest,
            "amount": 200, "currency": "USD", "idempotency_key": f"key_{exec_id}",
            "processor_refund_id": f"re_{exec_id}",
            "trace_reference": {"reference_type": "ARN", "reference_value": arn, "reference_status": "AVAILABLE"},
            "observation_sequence": 5, "observed_time": 10, "valid_until": 200,
        }
        if sign:
            update.update(changes)
        evidence = coord.verifier_registry.sign_evidence("processor_pay_v1", "key_processor_pay_v1", update)
        if not sign:
            evidence.update(changes)
        return coord.record_processor_refund_reference("t", exec_id, f"refund_{exec_id}", "REFUND_OB", evidence)

    @staticmethod
    def _logged_reasons(engine: StorageBackend, event_type: str) -> list[str]:
        return [str(e["details"].get("reason")) for e in engine.list_event_logs() if e["event"] == event_type]

    def test_processor_reference_must_match_the_dispatched_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    # Nothing was handed over for dispatch yet, so there is no refund the reference could name.
                    self.assertEqual(self._record_reference(coord, "e1", "ARN_1")["error"], "REFUND_NOT_DISPATCHED")
                    self._dispatched_refund(coord, "e1")

                    refused: tuple[tuple[str, dict[str, Any], bool], ...] = (
                        # Signed, but not about our refund: another idempotency key, amount, currency or refund.
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"idempotency_key": "key_other"}, True),
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"amount": 150}, True),
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"currency": "EUR"}, True),
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"tenant_id": "t2"}, True),
                        # Changed after signing.
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"processor_refund_id": "re_e2"}, False),
                        ("PROCESSOR_REFUND_AUTHENTICATION_FAILED", {"trace_reference": {
                            "reference_type": "ARN", "reference_value": "ARN_9", "reference_status": "AVAILABLE",
                        }}, False),
                        # Not yet usable, or malformed.
                        ("TRACE_REFERENCE_NOT_AVAILABLE", {"trace_reference": {
                            "reference_type": "ARN", "reference_value": "ARN_1", "reference_status": "PENDING",
                        }}, True),
                        ("TRACE_REFERENCE_INVALID", {"trace_reference": {"reference_type": "ARN"}}, True),
                        ("TRACE_REFERENCE_INVALID", {"trace_reference": {
                            "reference_type": "ARN", "reference_value": "ARN 1", "reference_status": "AVAILABLE",
                        }}, True),
                        ("PROCESSOR_REFUND_ID_MISSING", {"processor_refund_id": " "}, True),
                        # Signed and matching, but the processor never confirmed this refund ID.
                        ("PROCESSOR_REFUND_NOT_FOUND", {"processor_refund_id": "re_unknown"}, True),
                    )
                    for error, changes, sign in refused:
                        with self.subTest(error=error, changes=changes):
                            result = self._record_reference(coord, "e1", "ARN_1", sign=sign, **changes)
                            self.assertEqual(result["error"], error, result)
                    self.assertIsNone(engine.get_refund_trace_reference("t", "ARN", "ARN_1"))
                    self.assertEqual(
                        len(self._logged_reasons(engine, "REFUND_TRACE_REFERENCE_REJECTED")), len(refused) + 1
                    )

                    recorded = self._record_reference(coord, "e1", "arn_1")
                    self.assertEqual(
                        (recorded["success"], recorded["repeated"], recorded["reference_value"]), (True, False, "ARN_1")
                    )
                    stored = engine.get_refund_trace_reference("t", "ARN", "ARN_1")
                    assert stored is not None
                    self.assertEqual(
                        (stored["processor_refund_id"], stored["payment_id"], stored["execution_id"],
                         stored["obligation_id"], stored["occurrence_id"]),
                        ("re_e1", "pay", "e1", "REFUND_OB", "refund_e1"),
                    )
                    self.assertTrue(stored["source_evidence"]["signature"])
                    # A repeat, in any spelling, changes nothing; another ARN for the same refund is refused.
                    self.assertTrue(self._record_reference(coord, "e1", " ARN_1 ")["repeated"])
                    self.assertEqual(self._record_reference(coord, "e1", "ARN_2")["error"], "TRACE_REFERENCE_CHANGED")

                    # The second refund: not confirmed by the processor yet, then confirmed but given e1's ARN.
                    self._dispatched_refund(coord, "e2", status="PENDING")
                    self.assertEqual(
                        self._record_reference(coord, "e2", "ARN_2")["error"], "PROCESSOR_REFUND_NOT_CONFIRMED"
                    )
                    coord.exposure_manager.confirm_processor_refund(
                        "pay", 200, provider_status="SUCCEEDED", sim_time=10, tenant_id="t", processor_refund_id="re_e2"
                    )
                    self.assertEqual(self._record_reference(coord, "e2", "ARN_1")["error"], "TRACE_REFERENCE_CONFLICT")
                    self.assertTrue(self._record_reference(coord, "e2", "ARN_2")["success"])
                    restarted = CoordinatorLedger(storage_engine=engine)
                    self.assertTrue(self._record_reference(restarted, "e2", "ARN_2")["repeated"])

    def test_bank_reference_closes_only_the_refund_it_names_on_any_engine(self) -> None:
        def arn(value: str) -> dict[str, str]:
            return {"reference_type": "ARN", "reference_value": value}

        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    for exec_id, value in (("e1", "ARN_1"), ("e2", "ARN_2")):
                        self._dispatched_refund(coord, exec_id)
                        self.assertTrue(self._record_reference(coord, exec_id, value)["success"])

                    def state(exec_id: str, engine: StorageBackend = engine) -> str:
                        obligation = engine.get_obligation("t", exec_id, "REFUND_OB")
                        assert obligation is not None
                        return str(obligation["state"])

                    # Without a reference the route cannot tell the two refunds apart.
                    held = self._post_credit(coord, "t", "pay", "e1", "c1", bind=False)
                    self.assertEqual(held["error"], "AMBIGUOUS_CREDIT_HELD")
                    for value, error in (("ARN_2", "TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND"),
                                         ("ARN_9", "TRACE_REFERENCE_UNKNOWN")):
                        result = self._post_credit(coord, "t", "pay", "e1", "c1", bind=False, trace_reference=arn(value))
                        self.assertEqual(result["error"], error)
                    malformed = self._post_credit(
                        coord, "t", "pay", "e1", "c1", bind=False, trace_reference={"reference_type": "ARN"}
                    )
                    self.assertEqual(
                        (malformed["error"], malformed["reason"]),
                        ("ISSUER_POSTING_VERIFICATION_FAILED", "POSTING_TRACE_REFERENCE_INVALID"),
                    )
                    self.assertEqual((state("e1"), state("e2")), ("OPEN", "OPEN"))
                    self.assertEqual(
                        self._logged_reasons(engine, "ISSUER_POSTING_REJECTED"),
                        ["AMBIGUOUS_CREDIT_HELD", "TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND",
                         "TRACE_REFERENCE_UNKNOWN", "POSTING_TRACE_REFERENCE_INVALID"],
                    )

                    # Its own reference names the refund exactly, so the other open refund does not hold it.
                    closed = self._post_credit(coord, "t", "pay", "e1", "c1", bind=False, trace_reference=arn("arn_1"))
                    self.assertTrue(closed["success"], closed)
                    self.assertEqual((state("e1"), state("e2")), ("RESOLVED", "OPEN"))
                    # A named credit must still carry the right reference: e2's credit with e1's ARN is refused.
                    wrong = self._post_credit(coord, "t", "pay", "e2", "c2", trace_reference=arn("ARN_1"))
                    self.assertEqual(wrong["error"], "TRACE_REFERENCE_BELONGS_TO_OTHER_REFUND")
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e2", "c2", trace_reference=arn("ARN_2"))["success"])
                    self.assertEqual(state("e2"), "RESOLVED")

    # -------------------------------------------------------------------------
    # Held-credit review queue (manual close)
    # -------------------------------------------------------------------------
    @staticmethod
    def _approval(
        coord: CoordinatorLedger, review: dict[str, Any], terms: dict[str, Any], reviewer: str, key: str,
        *, participant: str = "credit_review_v1", sign: bool = True, **changes: Any,
    ) -> dict[str, Any]:
        """One reviewer's signed approval of `terms` for `review`; `changes` alter it (after signing if sign=False)."""
        identity = {k: review[k] for k in ("tenant_id", "review_id", "execution_id", "obligation_id", "payment_id")}
        _, _, digest = compute_subject_set_digest([review["payment_id"]])
        approval: dict[str, Any] = {
            **identity, "reviewer_id": reviewer, "decision": terms["decision"],
            "decision_digest": credit_review_decision_digest({**terms, **identity}),
            "subject_set_digest": digest, "observed_time": 10, "valid_until": 1000,
        }
        if sign:
            approval.update(changes)
        signed = coord.verifier_registry.sign_evidence(participant, key, approval)
        if not sign:
            signed.update(changes)
        return signed

    def _decide(
        self, coord: CoordinatorLedger, review_id: str, terms: dict[str, Any], reviewers: tuple[tuple[str, str], ...]
    ) -> dict[str, Any]:
        review = coord.storage_engine.get_held_credit_review("t", review_id)
        assert review is not None
        approvals = [self._approval(coord, review, terms, reviewer, key) for reviewer, key in reviewers]
        return coord.decide_held_credit_review("t", review_id, terms, approvals)

    @staticmethod
    def _review_state(engine: StorageBackend, review_id: str) -> tuple[str, list[str]]:
        review = engine.get_held_credit_review("t", review_id)
        assert review is not None
        return str(review["state"]), [p["credit_effect_id"] for p in review["postings"]]

    _ALICE = ("alice", "key_credit_reviewer_a_v1")
    _BOB = ("bob", "key_credit_reviewer_b_v1")

    def test_held_postings_are_queued_and_split_postings_close_by_review_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    short = self._post_credit(coord, "t", "pay", "e1", "c1", amount=150)
                    self.assertEqual(short["reason"], "POSTING_AMOUNT_SHORT")
                    review_id = short["review_id"]
                    self.assertEqual(self._review_state(engine, review_id), ("OPEN", ["c1"]))
                    # Delivered again: the review holds each bank credit once.
                    self.assertEqual(self._post_credit(coord, "t", "pay", "e1", "c1", amount=150)["review_id"], review_id)
                    # Forged, or a dispute credit: refused and never queued.
                    forged = self._post_credit(coord, "t", "pay", "e1", "c9", amount=150, forge_amount=100)
                    self.assertEqual((forged["reason"], "review_id" in forged), ("POSTING_EVIDENCE_REJECTED", False))
                    dispute = self._post_credit(coord, "t", "pay", "e1", "d1", amount=150, route="DISPUTE")
                    self.assertNotIn("review_id", dispute)
                    self.assertIn("review_id", self._post_credit(coord, "t", "pay", "e1", "c2", amount=50))
                    self.assertEqual(self._review_state(engine, review_id), ("OPEN", ["c1", "c2"]))
                    queued = [e for e in engine.list_event_logs() if e["event"] == "HELD_CREDIT_QUEUED_FOR_REVIEW"]
                    self.assertEqual([e["details"]["credit_effect_id"] for e in queued], ["c1", "c2"])
                    self.assertEqual([r["review_id"] for r in engine.list_held_credit_reviews("t")], [review_id])

                    # Two postings adding up exactly to the instructed $200: one reviewer may close the refund.
                    terms = {
                        "decision": "APPROVE", "reason_code": "SPLIT_POSTINGS", "cited_credit_effect_ids": ["c1", "c2"],
                        "credited_total": 200, "external_reference": "bank statement line 7",
                    }
                    decided = self._decide(coord, review_id, terms, (self._ALICE,))
                    self.assertTrue(decided["success"], decided)
                    obligation = engine.get_obligation("t", "e1", "REFUND_OB")
                    assert obligation is not None
                    self.assertEqual(
                        (obligation["state"], obligation["resolution_verifier"]),
                        ("RESOLVED", "VERIFIER_MANUAL_CREDIT_REVIEW"),
                    )
                    review = engine.get_held_credit_review("t", review_id)
                    assert review is not None
                    self.assertEqual((review["state"], review["decision"]["approvers"]),
                                     ("APPROVED", ["key_credit_reviewer_a_v1"]))
                    self.assertEqual(engine.list_held_credit_reviews("t"), [])

                    # Final: no second decision, and no later posting closes it again or reopens the review.
                    self.assertEqual(self._decide(coord, review_id, terms, (self._ALICE,))["error"], "REVIEW_ALREADY_APPROVED")
                    late = self._post_credit(coord, "t", "pay", "e1", "c3")
                    self.assertEqual((late["error"], late["review_state"]), ("REFUND_ALREADY_RESOLVED", "FOLLOW_UP"))
                    late_short = self._post_credit(coord, "t", "pay", "e1", "c4", amount=10)
                    self.assertEqual(late_short["review_state"], "FOLLOW_UP")
                    # A held posting delivered again is not extra money: the follow-up list below stays c3, c4.
                    self._post_credit(coord, "t", "pay", "e1", "c1", amount=150)
                    self.assertEqual(self._review_state(engine, review_id), ("APPROVED", ["c1", "c2"]))
                    review = engine.get_held_credit_review("t", review_id)
                    assert review is not None
                    self.assertEqual(
                        ([p["credit_effect_id"] for p in review["follow_up"]], review["follow_up_state"]),
                        (["c3", "c4"], "OPEN"),
                    )
                    # c3, c4 and the redelivered c1 are all kept in the event log.
                    self.assertEqual(self._logged_reasons(engine, "ISSUER_POSTING_REJECTED")[-3:],
                                     ["REFUND_ALREADY_RESOLVED", "POSTING_AMOUNT_SHORT", "POSTING_AMOUNT_SHORT"])
                    self.assertEqual([r["review_id"] for r in engine.list_held_credit_reviews("t")], [review_id])

    def test_reviewer_rules_refuse_without_changing_anything_on_any_engine(self) -> None:
        good = {
            "decision": "APPROVE", "reason_code": "SHORT_CREDIT_ACCEPTED", "cited_credit_effect_ids": ["c1"],
            "credited_total": 150, "external_reference": "ticket FIN-42", "difference_handling": "WRITE_OFF",
        }
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    review_id = self._post_credit(coord, "t", "pay", "e1", "c1", amount=150)["review_id"]
                    review = engine.get_held_credit_review("t", review_id)
                    assert review is not None
                    revisions = engine.get_execution_revisions("t", "e1")
                    alice, bob = self._ALICE, self._BOB
                    refused: tuple[tuple[str, dict[str, Any], list[dict[str, Any]]], ...] = (
                        ("SECOND_REVIEWER_REQUIRED", good, [self._approval(coord, review, good, *alice)]),
                        ("DUPLICATE_REVIEWER", good, [self._approval(coord, review, good, *alice)] * 2),
                        ("DUPLICATE_REVIEWER", good, [self._approval(coord, review, good, *alice),
                                                      self._approval(coord, review, good, "carol", alice[1])]),
                        ("DUPLICATE_REVIEWER", good, [self._approval(coord, review, good, *alice),
                                                      self._approval(coord, review, good, "ALICE", bob[1])]),
                    )
                    variants: tuple[tuple[str, dict[str, Any]], ...] = (
                        ("DIFFERENCE_HANDLING_REQUIRED", {"difference_handling": None}),
                        ("DIFFERENCE_HANDLING_REQUIRED", {"difference_handling": "RECORD_FOR_FINANCE"}),
                        ("EXTERNAL_REFERENCE_REQUIRED", {"external_reference": " "}),
                        ("CREDITED_TOTAL_MISMATCH", {"credited_total": 200}),
                        ("CITED_POSTING_UNKNOWN", {"cited_credit_effect_ids": ["c9"]}),
                        ("CITED_POSTING_DUPLICATE", {"cited_credit_effect_ids": ["c1", "c1"], "credited_total": 300}),
                        ("REVIEW_RULE_NOT_MET", {"reason_code": "SPLIT_POSTINGS", "difference_handling": None}),
                        ("REVIEW_RULE_NOT_MET", {"reason_code": "EXCESS_CREDIT_ACCEPTED",
                                                 "difference_handling": "RECORD_FOR_FINANCE"}),
                        ("REVIEW_REASON_INVALID", {"reason_code": "TIMED_OUT"}),
                        ("REVIEW_DECISION_INVALID", {"decision": "MAYBE"}),
                    )
                    refused += tuple(
                        (error, {**good, **change}, [self._approval(coord, review, {**good, **change}, *who)
                                                     for who in (alice, bob)])
                        for error, change in variants
                    )
                    # Signed for other terms, changed after signing, or signed by a key that is not a reviewer's.
                    other = {**good, "credited_total": 1}
                    rejected = "REVIEWER_APPROVAL_REJECTED"
                    refused += (
                        (rejected, good, [self._approval(coord, review, other, *alice),
                                          self._approval(coord, review, good, *bob)]),
                        (rejected, good, [self._approval(coord, review, good, *alice, sign=False, reviewer_id="bob2"),
                                          self._approval(coord, review, good, *bob)]),
                        (rejected, good, [self._approval(coord, review, good, "eve", "key_processor_pay_v1",
                                                         participant="processor_pay_v1"),
                                          self._approval(coord, review, good, *bob)]),
                        (rejected, good, [self._approval(coord, review, good, *alice, valid_until=5),
                                          self._approval(coord, review, good, *bob)]),
                        ("REVIEWER_APPROVAL_REQUIRED", good, []),
                    )
                    for error, terms, approvals in refused:
                        with self.subTest(error=error, terms=terms):
                            result = coord.decide_held_credit_review("t", review_id, terms, approvals)
                            self.assertEqual(result["error"], error, result)
                            self.assertEqual(self._review_state(engine, review_id), ("OPEN", ["c1"]))
                            obligation = engine.get_obligation("t", "e1", "REFUND_OB")
                            assert obligation is not None
                            self.assertEqual(obligation["state"], "OPEN")
                            self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self.assertEqual(len(self._logged_reasons(engine, "CREDIT_REVIEW_REFUSED")), len(refused))

                    # Two different reviewers, an outside reference and a recorded write-off: closed.
                    self.assertTrue(self._decide(coord, review_id, good, (alice, bob))["success"])

    def test_review_rejection_reopens_on_a_new_posting_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    review_id = self._post_credit(coord, "t", "pay", "e1", "c1", amount=250)["review_id"]
                    rejected = self._decide(coord, review_id, {"decision": "REJECT"}, (self._ALICE,))
                    self.assertTrue(rejected["success"], rejected)
                    self.assertEqual(self._review_state(engine, review_id), ("REJECTED", ["c1"]))
                    obligation = engine.get_obligation("t", "e1", "REFUND_OB")
                    assert obligation is not None
                    self.assertEqual(obligation["state"], "OPEN")
                    # The same posting again changes nothing; a new one opens the review again.
                    self._post_credit(coord, "t", "pay", "e1", "c1", amount=250)
                    self.assertEqual(self._review_state(engine, review_id)[0], "REJECTED")
                    self._post_credit(coord, "t", "pay", "e1", "c2", amount=30)
                    self.assertEqual(self._review_state(engine, review_id), ("OPEN", ["c1", "c2"]))
                    excess = {
                        "decision": "APPROVE", "reason_code": "EXCESS_CREDIT_ACCEPTED", "cited_credit_effect_ids": ["c1"],
                        "credited_total": 250, "external_reference": "ARN 7412", "difference_handling": "RECORD_FOR_FINANCE",
                    }
                    self.assertTrue(self._decide(coord, review_id, excess, (self._ALICE, self._BOB))["success"])

    def test_one_held_bank_credit_closes_only_one_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    # A route-only credit while two refunds are open is held, for each refund it was offered to.
                    first = self._post_credit(coord, "t", "pay", "e1", "c1", bind=False)
                    second = self._post_credit(coord, "t", "pay", "e2", "c1", bind=False)
                    self.assertEqual((first["error"], second["error"]), ("AMBIGUOUS_CREDIT_HELD",) * 2)
                    assign = {
                        "decision": "APPROVE", "reason_code": "CREDIT_ASSIGNED", "cited_credit_effect_ids": ["c1"],
                        "credited_total": 200, "external_reference": "issuer reply 2026-12-20",
                    }
                    self.assertTrue(self._decide(coord, first["review_id"], assign, (self._ALICE,))["success"])
                    taken = self._decide(coord, second["review_id"], assign, (self._BOB,))
                    self.assertEqual(taken["error"], "ISSUER_CREDIT_ALREADY_APPLIED")
                    self.assertEqual(self._post_credit(coord, "t", "pay", "e2", "c1")["error"], "ISSUER_CREDIT_ALREADY_APPLIED")
                    obligation = engine.get_obligation("t", "e2", "REFUND_OB")
                    assert obligation is not None
                    self.assertEqual(obligation["state"], "OPEN")

    def test_missing_posting_review_and_close_by_late_posting_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    self.assertEqual(
                        coord.open_credit_review("t", "e1", "refund_e1", "REFUND_OB")["error"], "REFUND_NOT_DISPATCHED"
                    )
                    self._dispatched_refund(coord, "e1")
                    opened = coord.open_credit_review("t", "e1", "refund_e1", "REFUND_OB")
                    self.assertEqual((opened["success"], opened["opened"]), (True, True))
                    self.assertFalse(coord.open_credit_review("t", "e1", "refund_e1", "REFUND_OB")["opened"])
                    self.assertEqual(
                        coord.open_credit_review("t", "e1", "refund_e1", "OTHER_OB")["error"], "REFUND_OBLIGATION_MISMATCH"
                    )
                    missing = {
                        "decision": "APPROVE", "reason_code": "NO_ISSUER_POSTING", "cited_credit_effect_ids": [],
                        "credited_total": 200, "external_reference": "cardholder statement 2026-12",
                    }
                    self.assertEqual(
                        self._decide(coord, opened["review_id"], missing, (self._ALICE,))["error"],
                        "SECOND_REVIEWER_REQUIRED",
                    )
                    self.assertTrue(self._decide(coord, opened["review_id"], missing, (self._ALICE, self._BOB))["success"])

                    # A held short posting, then the exact posting arrives: the refund closes and so does its review.
                    review_id = self._post_credit(coord, "t", "pay", "e2", "c5", amount=199)["review_id"]
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e2", "c6")["success"])
                    self.assertEqual(self._review_state(engine, review_id), ("CLOSED_BY_POSTING", ["c5"]))
                    late = {
                        "decision": "APPROVE", "reason_code": "SHORT_CREDIT_ACCEPTED", "cited_credit_effect_ids": ["c5"],
                        "credited_total": 199, "external_reference": "x", "difference_handling": "WRITE_OFF",
                    }
                    self.assertEqual(
                        self._decide(coord, review_id, late, (self._ALICE, self._BOB))["error"], "REVIEW_NOT_OPEN"
                    )

    # -------------------------------------------------------------------------
    # Refunds registered late, credits after the close
    # -------------------------------------------------------------------------
    def _authorize_refund_occurrence(
        self, coord: CoordinatorLedger, exec_id: str, occurrence: str, payment: str = "pay", amount: int = 200
    ) -> dict[str, Any]:
        params = {"payment_id": payment, "amount": amount, "currency": "USD", "idempotency_key": f"key_{occurrence}"}
        token = coord.issue_authorization_token("t", exec_id, occurrence, "processor_pay_v1", "refund", params, expiry=100)
        return coord.gateway.authorize(
            "t", exec_id, token, occurrence, "processor_pay_v1", "refund", params, "PARTICIPANT_GUARDED", deadline=100,
        )

    def _register_refund(self, coord: CoordinatorLedger, exec_id: str, payment: str = "pay") -> None:
        _, _, digest = compute_subject_set_digest([payment])
        coord.register_obligation("t", exec_id, "REFUND_OB", {
            "type": "CUSTOMER_CREDIT", "state": "OPEN",
            "subject_scope": {"subjects": [payment], "subject_set_digest": digest},
        })

    def test_strict_gate1_refuses_a_refund_without_its_obligation_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    coord.exposure_manager.initialize_account("other", 400, "USD", tenant_id="t", destination_scope="acct")
                    coord.require_registered_refund_obligation = True
                    exposure = engine.get_credit_exposure("pay", tenant_id="t")
                    # No obligation in e2, or only one for another payment: refused, and nothing is reserved or queued.
                    self.assertEqual(self._authorize_refund_occurrence(coord, "e2", "r_e2")["error"],
                                     "REFUND_OBLIGATION_NOT_REGISTERED")
                    self._register_refund(coord, "e3", payment="other")
                    self.assertEqual(self._authorize_refund_occurrence(coord, "e3", "r_e3")["error"],
                                     "REFUND_OBLIGATION_NOT_REGISTERED")
                    self.assertIsNone(engine.get_outbox_row("t", "e2", "r_e2"))
                    self.assertEqual(engine.get_credit_exposure("pay", tenant_id="t"), exposure)

                    # Registered first: allowed. Once its refund is closed, another refund in e1 has no open owner.
                    self.assertTrue(self._authorize_refund_occurrence(coord, "e1", "refund_e1")["success"])
                    self.assertTrue(coord.gate2_claim("t", "e1", "refund_e1")["success"])
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "c1")["success"])
                    self.assertEqual(self._authorize_refund_occurrence(coord, "e1", "r_e1_b", amount=50)["error"],
                                     "REFUND_OBLIGATION_NOT_OPEN")
                    self._register_refund(coord, "e2")
                    self.assertTrue(self._authorize_refund_occurrence(coord, "e2", "r_e2", amount=100)["success"])

                    # The default (demonstration scenarios) does not require it.
                    relaxed = CoordinatorLedger(storage_engine=engine)
                    relaxed.sim_time = 10
                    self.assertTrue(self._authorize_refund_occurrence(relaxed, "e4", "r_e4", amount=50)["success"])

    def test_route_only_credit_is_held_for_a_sent_unregistered_refund_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    # Not a claimant: a refund authorized but never handed over, or a sent refund of another payment.
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    coord.exposure_manager.initialize_account("other", 400, "USD", tenant_id="t", destination_scope="acct")
                    for exec_id, payment in (("e1", "pay"), ("e9", "other")):
                        self.assertTrue(self._authorize_refund_occurrence(coord, exec_id, f"refund_{exec_id}", payment)["success"])
                        self.assertTrue(coord.gate2_claim("t", exec_id, f"refund_{exec_id}")["success"])
                    self.assertTrue(self._authorize_refund_occurrence(coord, "e2", "refund_e2", amount=100)["success"])
                    # Nor a sent refund whose own (registered) obligation is already closed.
                    self._register_refund(coord, "e5")
                    self.assertTrue(self._authorize_refund_occurrence(coord, "e5", "refund_e5", amount=100)["success"])
                    self.assertTrue(coord.gate2_claim("t", "e5", "refund_e5")["success"])
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e5", "c5")["success"])
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "c1", bind=False)["success"])

                    # The case from the review: f2's refund was sent before its obligation was registered.
                    coord = self._credit_ledger(engine, "t", "payb", ("f1",))
                    for exec_id in ("f1", "f2"):
                        self.assertTrue(self._authorize_refund_occurrence(coord, exec_id, f"refund_{exec_id}", "payb")["success"])
                        self.assertTrue(coord.gate2_claim("t", exec_id, f"refund_{exec_id}")["success"])
                    held = self._post_credit(coord, "t", "payb", "f1", "credit_of_f2", bind=False)
                    self.assertEqual(held["error"], "AMBIGUOUS_CREDIT_HELD")
                    self.assertEqual(self._review_state(engine, held["review_id"]), ("OPEN", ["credit_of_f2"]))
                    self._register_refund(coord, "f2", payment="payb")
                    again = self._post_credit(coord, "t", "payb", "f1", "credit_of_f2", bind=False)
                    self.assertEqual(again["error"], "AMBIGUOUS_CREDIT_HELD")
                    # Named exactly, each credit closes its own refund.
                    self.assertTrue(self._post_credit(coord, "t", "payb", "f2", "credit_of_f2")["success"])
                    self.assertTrue(self._post_credit(coord, "t", "payb", "f1", "credit_of_f1")["success"])

    def test_credit_after_close_is_kept_for_follow_up_on_any_engine(self) -> None:
        def acknowledge(coord: CoordinatorLedger, review_id: str, terms: dict[str, Any], **changes: Any) -> dict[str, Any]:
            review = coord.storage_engine.get_held_credit_review("t", review_id)
            assert review is not None
            approval = self._approval(coord, review, terms, *self._ALICE, **changes)
            return coord.acknowledge_credit_follow_up("t", review_id, terms, [approval])

        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "c1")["success"])
                    extra = self._post_credit(coord, "t", "pay", "e1", "c2")
                    self.assertEqual((extra["error"], extra["review_state"]), ("REFUND_ALREADY_RESOLVED", "FOLLOW_UP"))
                    review_id = extra["review_id"]
                    # Delivered again: the credit that closed it stays applied, the extra one is kept once.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "c1")["success"])
                    self._post_credit(coord, "t", "pay", "e1", "c2")
                    review = engine.get_held_credit_review("t", review_id)
                    assert review is not None
                    self.assertEqual(
                        (review["state"], review["postings"], [p["credit_effect_id"] for p in review["follow_up"]],
                         review["follow_up_state"]),
                        ("CLOSED_BY_POSTING", [], ["c2"], "OPEN"),
                    )
                    self.assertEqual([r["review_id"] for r in engine.list_held_credit_reviews("t")], [review_id])
                    self.assertEqual(coord.open_credit_review("t", "e1", "refund_e1", "REFUND_OB")["error"],
                                     "REFUND_NOT_DISPATCHED")

                    good = {"decision": "ACKNOWLEDGE", "cited_credit_effect_ids": ["c2"],
                            "external_reference": "finance ticket 9", "difference_handling": "RETURN_TO_BANK"}
                    revisions = engine.get_execution_revisions("t", "e1")
                    for error, change, approval_change in (
                        ("EXTERNAL_REFERENCE_REQUIRED", {"external_reference": ""}, {}),
                        ("DIFFERENCE_HANDLING_REQUIRED", {"difference_handling": "WRITE_OFF"}, {}),
                        ("FOLLOW_UP_CITATION_MISMATCH", {"cited_credit_effect_ids": []}, {}),
                        ("REVIEW_DECISION_INVALID", {"decision": "APPROVE"}, {}),
                        ("REVIEWER_APPROVAL_REJECTED", {}, {"sign": False, "decision_digest": "0" * 64}),
                    ):
                        with self.subTest(error=error):
                            result = acknowledge(coord, review_id, {**good, **change}, **approval_change)
                            self.assertEqual(result["error"], error, result)
                            stored = engine.get_held_credit_review("t", review_id)
                            assert stored is not None
                            self.assertEqual(stored["follow_up_state"], "OPEN")
                    self.assertTrue(acknowledge(coord, review_id, good)["success"])
                    review = engine.get_held_credit_review("t", review_id)
                    assert review is not None
                    self.assertEqual((review["follow_up_state"], len(review["follow_up_decisions"])), ("DONE", 1))
                    self.assertEqual(engine.list_held_credit_reviews("t"), [])
                    obligation = engine.get_obligation("t", "e1", "REFUND_OB")
                    assert obligation is not None
                    self.assertEqual((obligation["state"], obligation["resolution_verifier"]),
                                     ("RESOLVED", "VERIFIER_ISSUER_POSTING_FINAL"))
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self.assertEqual(acknowledge(coord, review_id, good)["error"], "FOLLOW_UP_NOT_OPEN")
                    # A new extra credit opens the follow-up again, and only it is acknowledged next.
                    self._post_credit(coord, "t", "pay", "e1", "c3", amount=5)
                    self.assertEqual(acknowledge(coord, review_id, good)["error"], "FOLLOW_UP_CITATION_MISMATCH")
                    self.assertTrue(acknowledge(coord, review_id, {**good, "cited_credit_effect_ids": ["c3"]})["success"])

    @staticmethod
    def _authorize_completed_email(coord: CoordinatorLedger, exec_id: str) -> dict[str, Any]:
        """Asks Gate 1 to queue the "Completed" email for one refund."""
        occurrence, recipient = f"email_{exec_id}", f"{exec_id}@example.com"
        params = {
            "template_id": "TPL_COMPLETION_NOTICE_V1", "status": "COMPLETED",
            "case_id": f"case_{exec_id}", "payment_id": "pay",
        }
        token = coord.issue_authorization_token(
            "t", exec_id, occurrence, "service_notification_v1", "send_completion_notification", params,
            blocking_obligation_id="REFUND_OB", expiry=100, recipient=recipient,
        )
        return coord.gateway.authorize(
            "t", exec_id, token, occurrence, "service_notification_v1", "send_completion_notification", params,
            "DISPATCH_GUARDED", deadline=100, blocking_obligation_id="REFUND_OB", recipient=recipient,
        )

    def _send_completed_email(self, coord: CoordinatorLedger, sim: SimulatorGroundTruth, exec_id: str) -> dict[str, Any]:
        """Takes the "Completed" email for one refund as far as the gates allow and returns the Gate 1 result."""
        gate1 = self._authorize_completed_email(coord, exec_id)
        if gate1["success"] and coord.gate2_claim("t", exec_id, f"email_{exec_id}")["success"]:
            coord.gateway.submit_claimed_outbox_record(
                "t", exec_id, f"email_{exec_id}", sim, recipient=f"{exec_id}@example.com"
            )
        return gate1

    def test_reused_bank_credit_keeps_second_refund_completion_email_suppressed_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    sim = SimulatorGroundTruth()
                    sim.bind_gateway(coord.gateway)

                    def _emailed(_sim: SimulatorGroundTruth = sim) -> list[str]:
                        return [n["recipient"] for n in _sim.delivered_notifications]

                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    reused = self._post_credit(coord, "t", "pay", "e2", "credit_1")
                    self.assertEqual(reused.get("error"), "ISSUER_CREDIT_ALREADY_APPLIED")

                    self.assertTrue(self._send_completed_email(coord, sim, "e1")["success"])
                    blocked = self._send_completed_email(coord, sim, "e2")
                    self.assertFalse(blocked["success"])
                    self.assertEqual(blocked["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")
                    self.assertIsNone(engine.get_outbox_row("t", "e2", "email_e2"))
                    self.assertEqual(_emailed(), ["e1@example.com"])

                    # The second refund's own credit releases its email, so the block above came from the reused credit.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e2", "credit_2")["success"])
                    self.assertTrue(self._send_completed_email(coord, sim, "e2")["success"])
                    self.assertEqual(_emailed(), ["e1@example.com", "e2@example.com"])

    def test_gate2_stops_queued_completion_email_when_refund_is_reopened_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    sim = SimulatorGroundTruth()
                    sim.bind_gateway(coord.gateway)
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    self.assertTrue(self._authorize_completed_email(coord, "e1")["success"])

                    # Reopened in storage without a new auth_revision, so that the revision guard cannot stop the
                    # email first and Gate 2 has to read the refund's state itself.
                    revisions = engine.get_execution_revisions("t", "e1")
                    engine.persist_obligation(
                        "t", "e1", "REFUND_OB", "CUSTOMER_CREDIT", {}, "REFUND_OB", "OPEN",
                        "VERIFIER_ISSUER_POSTING_FINAL", "COORDINATOR", 2, 10,
                    )
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)

                    gate2 = coord.gate2_claim("t", "e1", "email_e1")
                    self.assertFalse(gate2["success"])
                    self.assertEqual(gate2["error"], "COMPLETION_INVALIDATED_BEFORE_CLAIM")
                    row = engine.get_outbox_row("t", "e1", "email_e1")
                    assert row is not None
                    self.assertEqual(row["dispatch_state"], "STALE_BLOCKED")
                    sent = coord.gateway.submit_claimed_outbox_record(
                        "t", "e1", "email_e1", sim, recipient="e1@example.com"
                    )
                    self.assertFalse(sent["success"])
                    self.assertEqual(sim.delivered_notifications, [])

    def test_relabelled_obligation_cannot_be_resolved_without_proof_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    sim = SimulatorGroundTruth()
                    sim.bind_gateway(coord.gateway)
                    # Listed here, not read from the ledger, so that dropping a type from its rule fails this test.
                    for protected in ("ORIGINAL_EFFECT", "HOST_RECOVERY", "CUSTOMER_CREDIT", "RESTORATION", "CONFLICT"):
                        created = coord.register_obligation("t", "e1", protected, {"type": protected, "state": "RESOLVED"})
                        self.assertFalse(created["success"], protected)
                        self.assertIsNone(engine.get_obligation("t", "e1", protected))
                        coord.register_obligation("t", "e1", protected, {"type": protected, "state": "OPEN"})
                    obligations = engine.get_all_obligations("t", "e1")
                    revisions = engine.get_execution_revisions("t", "e1")

                    for obligation_id in obligations:
                        for label in (
                            {"type": "DEPENDENCY_OBLIGATION"}, {"obligation_type": "DISPUTE_RECONCILIATION"},
                            {"type": "UNKNOWN"}, {},
                        ):
                            result = coord.register_obligation("t", "e1", obligation_id, {**label, "state": "RESOLVED"})
                            self.assertFalse(result["success"], (obligation_id, label))
                            self.assertEqual(result["error"], "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED")
                    self.assertEqual(engine.get_all_obligations("t", "e1"), obligations)
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self.assertEqual(
                        self._send_completed_email(coord, sim, "e1").get("error"), "BLOCKED_BY_ORIGINAL_OBLIGATION"
                    )
                    self.assertEqual(sim.delivered_notifications, [])

                    # The refund's own credit still resolves it and releases the email.
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    self.assertTrue(self._send_completed_email(coord, sim, "e1")["success"])
                    self.assertEqual(len(sim.delivered_notifications), 1)

                    # A type that needs no verifier can still be resolved directly, even when another
                    # execution uses the same id for a refund.
                    self.assertTrue(coord.register_obligation(
                        "t", "e2", "REFUND_OB", {"type": "DISPUTE_RECONCILIATION", "state": "RESOLVED"}
                    )["success"])

    @staticmethod
    def _refund_data(obligation_type: str, state: str) -> dict[str, Any]:
        _, _, digest = compute_subject_set_digest(["pay"])
        return {
            "type": obligation_type, "state": state,
            "subject_scope": {"subjects": ["pay"], "subject_set_digest": digest},
        }

    def _mistyped_refund(
        self, engine: StorageBackend, obligation_type: str, state: str = "OPEN"
    ) -> tuple[CoordinatorLedger, SimulatorGroundTruth]:
        """A refund whose first registration, in execution e1, names the wrong type."""
        coord = self._credit_ledger(engine, "t", "pay", ())
        sim = SimulatorGroundTruth()
        sim.bind_gateway(coord.gateway)
        coord.register_obligation("t", "e1", "REFUND_OB", self._refund_data(obligation_type, state))
        return coord, sim

    def _assert_refund(self, engine: StorageBackend, obligation_type: str, state: str) -> None:
        obligation = engine.get_obligation("t", "e1", "REFUND_OB")
        assert obligation is not None
        self.assertEqual((obligation["obligation_type"], obligation["state"]), (obligation_type, state))

    def _assert_only_its_own_credit_releases_the_email(
        self, engine: StorageBackend, coord: CoordinatorLedger, sim: SimulatorGroundTruth
    ) -> None:
        self._assert_refund(engine, "CUSTOMER_CREDIT", "OPEN")
        self.assertEqual(self._send_completed_email(coord, sim, "e1").get("error"), "BLOCKED_BY_ORIGINAL_OBLIGATION")
        self.assertEqual(sim.delivered_notifications, [])
        credit = self._post_credit(coord, "t", "pay", "e1", "credit_1")
        self.assertTrue(credit["success"], credit)
        self._assert_refund(engine, "CUSTOMER_CREDIT", "RESOLVED")
        self.assertTrue(self._send_completed_email(coord, sim, "e1")["success"])
        self.assertEqual(len(sim.delivered_notifications), 1)

    def test_corrected_refund_type_is_saved_and_cannot_be_removed_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord, sim = self._mistyped_refund(engine, "DEPENDENCY_OBLIGATION")
                    self.assertTrue(coord.register_obligation(
                        "t", "e1", "REFUND_OB", self._refund_data("CUSTOMER_CREDIT", "OPEN")
                    )["success"])
                    self._assert_refund(engine, "CUSTOMER_CREDIT", "OPEN")
                    for proof_free in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                        # Naming the old type again is accepted, as before, but does not bring it back.
                        self.assertTrue(coord.register_obligation(
                            "t", "e1", "REFUND_OB", self._refund_data(proof_free, "OPEN")
                        )["success"])
                        closed = coord.register_obligation(
                            "t", "e1", "REFUND_OB", self._refund_data(proof_free, "RESOLVED")
                        )
                        self.assertEqual(closed.get("error"), "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED")
                    self._assert_only_its_own_credit_releases_the_email(engine, coord, sim)

    def test_correcting_a_refund_closed_under_the_wrong_type_reopens_it_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord, sim = self._mistyped_refund(engine, "DISPUTE_RECONCILIATION", "RESOLVED")
                    self._assert_refund(engine, "DISPUTE_RECONCILIATION", "RESOLVED")
                    before = engine.get_execution_revisions("t", "e1")["auth_revision"]
                    corrected = coord.register_obligation(
                        "t", "e1", "REFUND_OB", self._refund_data("CUSTOMER_CREDIT", "OPEN")
                    )
                    self.assertTrue(corrected["success"])
                    # Reopening must also invalidate every authorization given while it was closed.
                    self.assertEqual(corrected["auth_revision"], before + 1)
                    self._assert_only_its_own_credit_releases_the_email(engine, coord, sim)

    def test_unknown_type_cannot_be_closed_without_proof_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord, sim = self._mistyped_refund(engine, "customer_credit")
                    for label in ("customer_credit", "DEPENDENCY_OBLIGATION"):
                        closed = coord.register_obligation(
                            "t", "e1", "REFUND_OB", self._refund_data(label, "RESOLVED")
                        )
                        self.assertEqual(closed.get("error"), "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED", label)
                    self._assert_refund(engine, "customer_credit", "OPEN")
                    self.assertEqual(
                        self._send_completed_email(coord, sim, "e1").get("error"), "BLOCKED_BY_ORIGINAL_OBLIGATION"
                    )
                    self.assertEqual(sim.delivered_notifications, [])

    def test_storage_refuses_to_close_a_refund_corrected_after_the_ledger_check_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord, sim = self._mistyped_refund(engine, "DEPENDENCY_OBLIGATION")
                    stale = engine.get_obligation("t", "e1", "REFUND_OB")
                    coord.register_obligation("t", "e1", "REFUND_OB", self._refund_data("CUSTOMER_CREDIT", "OPEN"))
                    revisions = engine.get_execution_revisions("t", "e1")
                    # The ledger still sees the type from before the correction made by another worker.
                    with mock.patch.object(engine, "get_obligation", return_value=stale):
                        closed = coord.register_obligation(
                            "t", "e1", "REFUND_OB", self._refund_data("DEPENDENCY_OBLIGATION", "RESOLVED")
                        )
                    self.assertFalse(closed["success"])
                    self.assertEqual(closed["error"], "UNVERIFIED_OBLIGATION_RESOLUTION_REJECTED")
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self._assert_only_its_own_credit_releases_the_email(engine, coord, sim)

    def test_generic_resolution_refuses_a_refund_corrected_after_the_ledger_check_on_any_engine(self) -> None:
        """`resolve_original_obligation()` reads the type before its transaction, so storage has to check it again."""
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord, sim = self._mistyped_refund(engine, "DEPENDENCY_OBLIGATION")
                    stale = engine.get_obligation("t", "e1", "REFUND_OB")
                    coord.register_obligation("t", "e1", "REFUND_OB", self._refund_data("CUSTOMER_CREDIT", "OPEN"))
                    revisions = engine.get_execution_revisions("t", "e1")
                    _, _, digest = compute_subject_set_digest(["pay"])
                    posting = coord.verifier_registry.sign_evidence(
                        "service_issuer_posting_v1", "key_issuer_posting_v1", {
                            "evidence_id": "ev_dispute", "tenant_id": "t", "payment_id": "pay",
                            "subject_set_digest": digest, "currency": "USD", "destination_scope": "acct",
                            "amount": 200, "finality": "FINAL", "credit_effect_id": "disp_1", "credit_route": "DISPUTE",
                            "closure_data": {"bank_settlement_final": True}, "observed_time": 10, "valid_until": 600,
                        },
                    )
                    tree = PredicateNode(operator="LEAF", leaf=PredicateLeaf(
                        verifier_id="VERIFIER_ISSUER_POSTING_FINAL",
                        expected_authority="ISSUER_BANK_POSTING_AUTHORITY_V1", tenant_id="t",
                        subject_set_digest=digest, field_path="finality",
                        comparator="TYPED_EQUALITY", typed_expected_value="FINAL",
                    ))
                    with mock.patch.object(engine, "get_obligation", return_value=stale):
                        resolved = coord.resolve_original_obligation(
                            "t", "e1", "REFUND_OB", "service_issuer_posting_v1", "VERIFIER_ISSUER_POSTING_FINAL",
                            tree, posting,
                        )
                    self.assertFalse(resolved["success"])
                    self.assertEqual(resolved["error"], "CUSTOMER_CREDIT_REQUIRES_ISSUER_POSTING_VERIFICATION")
                    self.assertEqual(engine.get_execution_revisions("t", "e1"), revisions)
                    self._assert_only_its_own_credit_releases_the_email(engine, coord, sim)

    def test_recompiling_a_workflow_applies_the_same_type_rule_on_any_engine(self) -> None:
        def _compile(engine: StorageBackend, obligation_type: str, preserve: bool) -> None:
            data = self._refund_data(obligation_type, "OPEN")
            saved = engine.atomic_persist_compiled_workflow(
                "t", "e1", 1, 1, 1, "digest", {}, [{
                    "obligation_id": "REFUND_OB", "ob_type": obligation_type, "subject_scope": data["subject_scope"],
                    "predicate_name": "REFUND_OB", "state": "OPEN",
                    "resolution_verifier": "VERIFIER_ISSUER_POSTING_FINAL", "owner_id": "COORDINATOR",
                }], 10, preserve_existing_state=preserve,
            )
            self.assertEqual(saved["obligations"]["REFUND_OB"], engine.get_obligation("t", "e1", "REFUND_OB"))

        for preserve in (False, True):
            with self._credit_engines() as engines:
                for name, engine in engines:
                    with self.subTest(engine=name, preserve_existing_state=preserve):
                        coord, sim = self._mistyped_refund(engine, "DEPENDENCY_OBLIGATION", "RESOLVED")
                        _compile(engine, "CUSTOMER_CREDIT", preserve)
                        self._assert_refund(engine, "CUSTOMER_CREDIT", "OPEN")
                        _compile(engine, "DEPENDENCY_OBLIGATION", preserve)
                        self._assert_only_its_own_credit_releases_the_email(engine, coord, sim)
                        # A state reached with proof survives a recompilation that preserves states.
                        _compile(engine, "CUSTOMER_CREDIT", True)
                        self._assert_refund(engine, "CUSTOMER_CREDIT", "RESOLVED")

    def test_proof_free_types_can_still_be_closed_directly_on_any_engine(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                for proof_free in ("DEPENDENCY_OBLIGATION", "DISPUTE_RECONCILIATION"):
                    with self.subTest(engine=name, type=proof_free):
                        coord = CoordinatorLedger(storage_engine=engine)
                        for state in ("OPEN", "RESOLVED"):
                            self.assertTrue(coord.register_obligation(
                                "t", "e1", proof_free, {"type": proof_free, "state": state}
                            )["success"])
                        obligation = engine.get_obligation("t", "e1", proof_free)
                        assert obligation is not None
                        self.assertEqual((obligation["obligation_type"], obligation["state"]), (proof_free, "RESOLVED"))

    def test_reused_evidence_id_cannot_resolve_a_refund_without_saving_its_proof(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1", "e2"))
                    self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1", evidence_id="ev_1")["success"])
                    self._assert_rejected_unchanged(
                        engine, coord, "e2", "EVIDENCE_ID_CONFLICT", effect_id="credit_2", evidence_id="ev_1"
                    )

    def test_credit_resolution_takes_the_registry_lock_before_any_other_statement(self) -> None:
        """
        The emulated engines cannot run two transactions at once, so this pins the lock that stops one bank
        credit from resolving refunds of two payments in parallel on real PostgreSQL / MySQL servers.
        """
        with self._credit_engines() as engines:
            for name, engine in engines[1:]:
                with self.subTest(engine=name):
                    coord = self._credit_ledger(engine, "t", "pay", ("e1",))
                    statements: list[str] = []
                    original = _DictSQLiteCursor.execute

                    def _record(
                        cursor: _DictSQLiteCursor, sql: str, params: Any = None,
                        _seen: list[str] = statements, _run: Any = original,
                    ) -> _DictSQLiteCursor:
                        _seen.append(" ".join(sql.split()))
                        return _run(cursor, sql, params)

                    first_statement: list[str] = []

                    def _resolve(
                        _call: Any = engine.atomic_resolve_customer_credit, _seen: list[str] = statements,
                        _first: list[str] = first_statement, **kwargs: Any,
                    ) -> Any:
                        _seen.clear()
                        result = _call(**kwargs)
                        _first.append(_seen[0])
                        return result

                    with (
                        mock.patch.object(_DictSQLiteCursor, "execute", _record),
                        mock.patch.object(engine, "atomic_resolve_customer_credit", _resolve),
                    ):
                        self.assertTrue(self._post_credit(coord, "t", "pay", "e1", "credit_1")["success"])
                    self.assertIn("FROM registry_state", first_statement[0])
                    self.assertTrue(first_statement[0].endswith("FOR UPDATE"))

    def test_tenants_may_receive_bank_credits_with_the_same_id(self) -> None:
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name):
                    for tenant in ("tenant_a", "tenant_b"):
                        coord = self._credit_ledger(engine, tenant, f"pay_{tenant}", ("e1",))
                        self.assertTrue(self._post_credit(coord, tenant, f"pay_{tenant}", "e1", "credit_1")["success"])

    def test_gateway_handover_config_gives_the_same_result_on_any_engine(self) -> None:
        config = Path(__file__).resolve().parents[1] / "input" / "configs" / "s02_gateway_handover.json"
        first_id = json.loads(config.read_text(encoding="utf-8"))["execution_id"]
        with self._credit_engines() as engines:
            for name, engine in engines:
                with self.subTest(engine=name), mock.patch(
                    "rollback_control.scenarios.s02_reassignment.create_storage_engine",
                    side_effect=lambda _cfg, _engine=engine: contextlib.nullcontext(_engine),
                ):
                    # The second run must not overwrite the first one.
                    for exec_id in (first_id, f"{first_id}_run2"):
                        res = run_s02_demo(
                            verbose=False, output_dir=str(self.tmp_path / name), config=config,
                            storage_config=StorageConfig(backend=name, trace_sink="both"),
                        )
                        self.assertEqual(res["execution_id"], exec_id)
                        self.assertEqual(res["resources"], ["gateway_api_key", "merchant_account", "webhook_endpoint"])
                        self.assertTrue(res["partial_witness_rejected"])
                        self.assertTrue(res["premature_completion_blocked"])
                        self.assertTrue(res["completion_dispatched_after_verification"])
                        obligation = engine.get_obligation("tenant_mkt", exec_id, "REASSIGNMENT_ORIGINAL_OBLIGATION")
                        assert obligation is not None
                        self.assertEqual(obligation["state"], "RESOLVED")
                    stored = {trace["execution_id"] for trace in engine.list_run_traces(limit=10)}
                    self.assertEqual(stored, {first_id, f"{first_id}_run2"})

    def test_confirmed_refund_demo_can_be_repeated_in_the_same_database(self) -> None:
        db_path = str(self.tmp_path / "repeat.db")
        for _ in range(2):
            result = run_dispute_overlap_demo(
                verbose=False, output_dir=str(self.tmp_path / "out"),
                config={"include_final_issuer_posting": True, "db_path": db_path},
            )
            self.assertEqual(result["customer_credit_obligation_state"], "RESOLVED")

    def test_9_generated_runtime_json_parity_across_windows_macos_init_autobootstrap_and_menu(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        canonical_rt = json.loads((repo_root / "runtime.json").read_text(encoding="utf-8"))
        canonical_storage = canonical_rt["storage"]

        def _assert_matches_canonical_storage(rt_path: Path, *, expect_exact_sqlite_path: bool = True) -> None:
            self.assertTrue(rt_path.is_file(), f"Missing generated runtime.json at {rt_path}")
            obj = json.loads(rt_path.read_text(encoding="utf-8"))
            self.assertEqual(obj["schema_version"], canonical_rt["schema_version"])
            self.assertEqual(obj["engine"], canonical_rt["engine"])
            self.assertEqual(obj["default_action"], canonical_rt["default_action"])
            self.assertEqual(obj["scenario_configs"], canonical_rt["scenario_configs"])
            gen_storage = obj["storage"]
            self.assertEqual(list(gen_storage.keys()), list(canonical_storage.keys()))
            for k, v in canonical_storage.items():
                if k == "sqlite_file" and not expect_exact_sqlite_path:
                    self.assertTrue(str(gen_storage[k]).endswith("rollback_control.db"))
                else:
                    self.assertEqual(gen_storage[k], v, f"Mismatch on storage.{k} in {rt_path}")

        state_file = self.tmp_path / "state.json"

        # 1. Windows frozen executable auto-bootstrap (default first run)
        win_exe_dir = self.tmp_path / "win_app"
        win_cwd = self.tmp_path / "win_cwd"
        win_exe_dir.mkdir()
        win_cwd.mkdir()
        os.chdir(win_cwd)
        with (
            mock.patch.dict(
                os.environ,
                {
                    "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
                    "ROLLBACK_CONTROL_BINARY_DIR": str(win_exe_dir),
                    "ROLLBACK_CONTROL_STATE_FILE": str(state_file),
                },
                clear=False,
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli_main(["doctor"]), 0)
        _assert_matches_canonical_storage(win_exe_dir / "runtime.json")

        # 2. Apple macOS `.app` bundle + `init --dir ... --out-dir ...` (custom external workspace + exe pointer)
        mac_host = self.tmp_path / "mac_downloads"
        mac_bin_dir = mac_host / "RollbackControl.app" / "Contents" / "MacOS"
        mac_bin_dir.mkdir(parents=True)
        mac_custom_ws = self.tmp_path / "mac_org_ws"
        with (
            mock.patch.dict(
                os.environ,
                {
                    "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
                    "ROLLBACK_CONTROL_BINARY_DIR": str(mac_bin_dir),
                    "ROLLBACK_CONTROL_STATE_FILE": str(state_file),
                },
                clear=False,
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                cli_main(["init", "--dir", str(mac_custom_ws / "input"), "--out-dir", str(mac_custom_ws / "output")]),
                0,
            )
        _assert_matches_canonical_storage(mac_custom_ws / "runtime.json")
        _assert_matches_canonical_storage(mac_host / "runtime.json", expect_exact_sqlite_path=False)

        # 3. Interactive console menu `[1]` initializing a user-specified external folder
        menu_cwd = self.tmp_path / "menu_cwd"
        menu_target = self.tmp_path / "menu_user_ws"
        menu_cwd.mkdir()
        os.chdir(menu_cwd)
        menu_state = self.tmp_path / "menu_state.json"

        class _FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        answers = iter(["1", str(menu_target), "Q"])
        with (
            mock.patch.dict(os.environ, {"ROLLBACK_CONTROL_STATE_FILE": str(menu_state)}, clear=False),
            mock.patch.object(sys, "stdin", _FakeTTY()),
            mock.patch("builtins.input", side_effect=lambda _prompt="": next(answers)),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            os.environ.pop("ROLLBACK_CONTROL_ASSUME_FROZEN", None)
            os.environ.pop("ROLLBACK_CONTROL_BINARY_DIR", None)
            self.assertEqual(cli_main([]), 0)
        _assert_matches_canonical_storage(menu_target / "runtime.json")

    def test_10_mysql_tls_ssl_mode_matrix_and_fail_closed_ddl_advisory_lock(self) -> None:
        import ssl

        # 1. Unified SSLContext behavior across all ssl_mode settings
        kw_disable, _, _ = _parse_mysql_params(StorageConfig(backend="mysql", ssl_mode="disable"))
        self.assertNotIn("ssl", kw_disable)

        kw_require, _, _ = _parse_mysql_params(StorageConfig(backend="mysql", ssl_mode="require"))
        self.assertIsInstance(kw_require["ssl"], ssl.SSLContext)
        self.assertFalse(kw_require["ssl"].check_hostname)
        self.assertEqual(kw_require["ssl"].verify_mode, ssl.CERT_NONE)

        kw_verify_ca, _, _ = _parse_mysql_params(StorageConfig(backend="mysql", ssl_mode="verify-ca"))
        self.assertIsInstance(kw_verify_ca["ssl"], ssl.SSLContext)
        self.assertFalse(kw_verify_ca["ssl"].check_hostname)
        self.assertEqual(kw_verify_ca["ssl"].verify_mode, ssl.CERT_REQUIRED)

        kw_verify_full, _, _ = _parse_mysql_params(StorageConfig(backend="mysql", ssl_mode="verify-full"))
        self.assertIsInstance(kw_verify_full["ssl"], ssl.SSLContext)
        self.assertTrue(kw_verify_full["ssl"].check_hostname)
        self.assertEqual(kw_verify_full["ssl"].verify_mode, ssl.CERT_REQUIRED)

        # Verify ssl_ca is passed to ssl.create_default_context(cafile=...) for verify-ca / verify-full
        fake_ctx = ssl.create_default_context()
        with mock.patch("rollback_control.storage.mysql_engine.ssl.create_default_context", return_value=fake_ctx) as m_ctx:
            kw_ca_full, _, _ = _parse_mysql_params(
                StorageConfig(backend="mysql", ssl_mode="verify-full", ssl_ca="/etc/ssl/certs/ca.pem")
            )
            m_ctx.assert_called_once_with(cafile="/etc/ssl/certs/ca.pem")
            self.assertIs(kw_ca_full["ssl"], fake_ctx)
            self.assertTrue(fake_ctx.check_hostname)
            self.assertEqual(fake_ctx.verify_mode, ssl.CERT_REQUIRED)

        # 2. Fail-closed MySQL DDL advisory lock when GET_LOCK returns 0 (timeout) or None (error)
        class _LockFailCursor:
            def __init__(self, sql_log: list[str], got_lock_val: Any) -> None:
                self._sql_log = sql_log
                self._got_lock_val = got_lock_val

            def execute(self, sql: str, params: Any = None) -> None:
                self._sql_log.append(sql)

            def fetchone(self) -> dict[str, Any]:
                return {"got_lock": self._got_lock_val}

            def close(self) -> None:
                pass

        class _LockFailConn:
            def __init__(self, sql_log: list[str], got_lock_val: Any) -> None:
                self._sql_log = sql_log
                self._got_lock_val = got_lock_val

            def cursor(self) -> _LockFailCursor:
                return _LockFailCursor(self._sql_log, self._got_lock_val)

            def commit(self) -> None:
                pass

            def rollback(self) -> None:
                pass

            def close(self) -> None:
                pass

        class _LockFailPool:
            def __init__(self, sql_log: list[str], got_lock_val: Any) -> None:
                self._sql_log = sql_log
                self._got_lock_val = got_lock_val

            def connection(self) -> _LockFailConn:
                return _LockFailConn(self._sql_log, self._got_lock_val)

            def close(self) -> None:
                pass

        for lock_return in (0, None):
            with self.subTest(got_lock=lock_return):
                executed_sql: list[str] = []
                eng = MySQLStorageEngine(
                    "mysql://u@localhost:3306/rc_db",
                    auto_migrate=False,
                    connection_factory=lambda log=executed_sql, val=lock_return: _LockFailConn(log, val),
                )
                eng._connection_factory = None
                eng._pool = _LockFailPool(executed_sql, lock_return)

                with self.assertRaises(StorageTransactionConflictError):
                    eng._init_db()

                # Only GET_LOCK was attempted — zero DDL statements ran without holding the lock
                self.assertEqual(len(executed_sql), 1)
                self.assertIn("GET_LOCK", executed_sql[0])


class _FakeDbServer:
    """In-memory stand-in for a MySQL / PostgreSQL server: records connections and statements."""

    def __init__(self, databases: set[str]) -> None:
        self.databases = set(databases)
        self.statements: list[tuple[str, Any]] = []
        self.connects: list[Any] = []

    def cursor(self) -> Any:
        server = self

        class _Cur:
            row: Any = None

            def execute(self, sql: Any, params: Any = None) -> None:
                text = str(sql)
                server.statements.append((text, params))
                if "SCHEMATA" in text or "pg_database" in text:
                    self.row = (1,) if params[0] in server.databases else None
                elif text.startswith("CREATE DATABASE"):
                    quote = "`" if "`" in text else '"'
                    server.databases.add(text.split(quote)[1])

            def fetchone(self) -> Any:
                return self.row

            def close(self) -> None:
                pass

        return _Cur()

    def close(self) -> None:
        pass


def _fake_pymysql(server: _FakeDbServer) -> Any:
    def connect(**kwargs: Any) -> _FakeDbServer:
        server.connects.append(kwargs)
        return server

    return mock.Mock(connect=connect)


def _fake_psycopg(server: _FakeDbServer) -> tuple[Any, Any]:
    def connect(conninfo: str, autocommit: bool = False) -> _FakeDbServer:
        server.connects.append((conninfo, autocommit))
        return server

    class _SQL:
        def __init__(self, template: str) -> None:
            self.template = template

        def format(self, ident: Any) -> str:
            return self.template.replace("{}", f'"{ident.name}"')

    class _Identifier:
        def __init__(self, name: str) -> None:
            self.name = name

    return mock.Mock(connect=connect), mock.Mock(SQL=_SQL, Identifier=_Identifier)


class TestDatabaseProvisioning(unittest.TestCase):
    """Menu [9] database bootstrap: create only when missing, reuse an existing database untouched."""

    MYSQL = StorageConfig(backend="mysql", host="localhost", port=3306, database="rollback_control_db",
                          username="amitd", password="s3cret", ssl_mode="disable")
    PG = StorageConfig(backend="postgresql", host="localhost", port=5432, database="rollback_control_db",
                       username="amitd", password="s3cret", ssl_mode="disable")

    def test_mysql_missing_database_is_created_once_without_selecting_a_database(self) -> None:
        from rollback_control.storage.provisioning import create_database_if_missing

        server = _FakeDbServer({"mysql", "sys"})
        with mock.patch.dict(sys.modules, {"pymysql": _fake_pymysql(server)}):
            self.assertTrue(create_database_if_missing(self.MYSQL))
            self.assertFalse(create_database_if_missing(self.MYSQL))  # second run: found, reused
        self.assertIn("rollback_control_db", server.databases)
        self.assertNotIn("database", server.connects[0])  # connected to the server, not the missing database
        self.assertTrue(server.connects[0]["autocommit"])
        self.assertEqual(server.connects[0]["password"], "s3cret")
        creates = [sql for sql, _ in server.statements if sql.startswith("CREATE")]
        self.assertEqual(creates, ["CREATE DATABASE IF NOT EXISTS `rollback_control_db` CHARACTER SET utf8mb4"])
        self.assertFalse(any("DROP" in sql.upper() for sql, _ in server.statements))

    def test_existing_database_is_reused_without_any_ddl(self) -> None:
        from rollback_control.storage.provisioning import create_database_if_missing

        for cfg in (self.MYSQL, self.PG):
            with self.subTest(cfg.backend):
                server = _FakeDbServer({"rollback_control_db"})
                pg_mod, pg_sql = _fake_psycopg(server)
                fakes = {"pymysql": _fake_pymysql(server), "psycopg": pg_mod, "psycopg.sql": pg_sql}
                with mock.patch.dict(sys.modules, fakes):
                    self.assertFalse(create_database_if_missing(cfg))
                self.assertEqual(len(server.statements), 1)  # existence check only
                self.assertTrue(server.statements[0][0].startswith("SELECT"))
                self.assertEqual(server.statements[0][1], ("rollback_control_db",))  # bound parameter

    def test_postgres_missing_database_is_created_from_maintenance_db_in_autocommit(self) -> None:
        from rollback_control.storage.provisioning import create_database_if_missing

        server = _FakeDbServer(set())
        pg_mod, pg_sql = _fake_psycopg(server)
        with mock.patch.dict(sys.modules, {"psycopg": pg_mod, "psycopg.sql": pg_sql}):
            self.assertTrue(create_database_if_missing(self.PG))
        conninfo, autocommit = server.connects[0]
        self.assertIn("@localhost:5432/postgres?", conninfo)
        self.assertTrue(autocommit)
        self.assertIn('CREATE DATABASE "rollback_control_db"', [sql for sql, _ in server.statements])

    def test_postgres_concurrent_creation_race_reuses_the_database(self) -> None:
        from rollback_control.storage.provisioning import create_database_if_missing

        class _DuplicateDatabase(Exception):
            sqlstate = "42P04"

        server = _FakeDbServer(set())
        pg_mod, pg_sql = _fake_psycopg(server)
        real_cursor = server.cursor

        def racing_cursor() -> Any:
            cur = real_cursor()
            original = cur.execute

            def execute(sql: Any, params: Any = None) -> None:
                if str(sql).startswith("CREATE DATABASE"):
                    raise _DuplicateDatabase("database already exists")
                original(sql, params)

            cur.execute = execute
            return cur

        server.cursor = racing_cursor  # type: ignore[method-assign]
        with mock.patch.dict(sys.modules, {"psycopg": pg_mod, "psycopg.sql": pg_sql}):
            self.assertFalse(create_database_if_missing(self.PG))

    def test_unsafe_database_names_are_rejected_before_connecting(self) -> None:
        from rollback_control.storage.errors import StorageConfigurationError
        from rollback_control.storage.provisioning import create_database_if_missing

        bad_names = ["rc`; DROP DATABASE mysql; --", "my-db", "a b", "x" * 65, "12345"]
        for name in bad_names:
            for base in (self.MYSQL, self.PG):
                with self.subTest(name=name, backend=base.backend):
                    server = _FakeDbServer(set())
                    pg_mod, pg_sql = _fake_psycopg(server)
                    fakes = {"pymysql": _fake_pymysql(server), "psycopg": pg_mod, "psycopg.sql": pg_sql}
                    cfg = dataclasses.replace(base, database=name)
                    with mock.patch.dict(sys.modules, fakes), self.assertRaises(StorageConfigurationError):
                        create_database_if_missing(cfg)
                    self.assertEqual(server.connects, [])

    def test_server_errors_are_classified_into_actionable_statuses(self) -> None:
        from rollback_control.storage.errors import StorageConnectionError
        from rollback_control.storage.provisioning import ProbeStatus, classify_storage_error

        class _PGError(Exception):
            def __init__(self, msg: str, sqlstate: str | None = None) -> None:
                super().__init__(msg)
                self.sqlstate = sqlstate

        def wrapped(inner: Exception) -> StorageConnectionError:
            try:
                raise StorageConnectionError("Could not connect to MySQL (mysql://amitd:***@localhost)") from inner
            except StorageConnectionError as exc:
                return exc

        cases = [
            (Exception(1045, "Access denied for user 'amitd'@'localhost' (using password: NO)"), ProbeStatus.AUTH_FAILED),
            (Exception(1049, "Unknown database 'rollback_control_db'"), ProbeStatus.DATABASE_MISSING),
            (Exception(1044, "Access denied for user 'amitd'@'localhost' to database 'x'"), ProbeStatus.PERMISSION_DENIED),
            (Exception(1419, "You do not have the SUPER privilege and binary logging is enabled"), ProbeStatus.PERMISSION_DENIED),
            (Exception(2003, "Can't connect to MySQL server on 'localhost'"), ProbeStatus.UNREACHABLE),
            (RuntimeError("'cryptography' package is required for sha256_password"), ProbeStatus.DRIVER_MISSING),
            (ImportError("No module named 'pymysql'"), ProbeStatus.DRIVER_MISSING),
            (_PGError('database "rc" does not exist', "3D000"), ProbeStatus.DATABASE_MISSING),
            (_PGError('FATAL: database "rc" does not exist'), ProbeStatus.DATABASE_MISSING),
            (_PGError("password authentication failed for user", "28P01"), ProbeStatus.AUTH_FAILED),
            (_PGError("connection refused"), ProbeStatus.UNREACHABLE),
            (_PGError("something else broke"), ProbeStatus.ERROR),
        ]
        for inner, expected in cases:
            with self.subTest(str(inner)):
                self.assertEqual(classify_storage_error(wrapped(inner)), expected)

    def test_postgres_probe_surfaces_the_server_answer_before_the_pool_hides_it(self) -> None:
        """psycopg_pool only reports a timeout; the direct pre-connection must classify the real cause fast."""
        from rollback_control.storage import provisioning
        from rollback_control.storage.provisioning import ProbeStatus, probe_database

        class _OperationalError(Exception):
            sqlstate = None

        cases = {
            'FATAL:  password authentication failed for user "amitd"': ProbeStatus.AUTH_FAILED,
            'FATAL:  database "rollback_control_db" does not exist': ProbeStatus.DATABASE_MISSING,
            'connection to server at "localhost" (::1), port 5432 failed: Connection refused': ProbeStatus.UNREACHABLE,
        }
        for message, expected in cases.items():
            with self.subTest(expected.value):
                conninfos: list[str] = []

                def connect(
                    conninfo: str, _message: str = message, _seen: list[str] = conninfos, **_: Any
                ) -> Any:
                    _seen.append(conninfo)
                    raise _OperationalError(_message)

                engine_factory = mock.Mock(side_effect=AssertionError("pool engine must not be built"))
                with (
                    mock.patch.dict(sys.modules, {"psycopg": mock.Mock(connect=connect)}),
                    mock.patch.object(provisioning, "create_storage_engine", engine_factory),
                ):
                    result = probe_database(self.PG)
                self.assertEqual(result.status, expected)
                engine_factory.assert_not_called()
                self.assertIn("@localhost:5432/rollback_control_db", conninfos[0])
                self.assertIn("connect_timeout=10", conninfos[0])

        # A successful pre-connection is closed and the engine (pool + idempotent migration) runs next.
        conn = mock.Mock()
        engine = mock.MagicMock()
        engine.__enter__.return_value.health_check.return_value = {"table_count": 18}
        with (
            mock.patch.dict(sys.modules, {"psycopg": mock.Mock(connect=mock.Mock(return_value=conn))}),
            mock.patch.object(provisioning, "create_storage_engine", return_value=engine),
        ):
            result = probe_database(self.PG)
        self.assertEqual((result.status, result.table_count), (ProbeStatus.OK, 18))
        conn.close.assert_called_once()

    def test_database_driver_report_lists_versions_or_missing_modules_per_backend(self) -> None:
        from rollback_control.storage import provisioning

        real_import = provisioning.importlib.import_module
        fakes = {
            "psycopg": types.SimpleNamespace(__version__="3.3.10", pq=types.SimpleNamespace(__impl__="binary")),
            "psycopg_pool": types.SimpleNamespace(__version__="3.3.4"),
            "pymysql": types.SimpleNamespace(__version__="1.2.4"),
            "cryptography": types.SimpleNamespace(__version__="51.0.1"),
            "dbutils": types.SimpleNamespace(__version__="3.2.0"),
            "dbutils.pooled_db": types.SimpleNamespace(),
        }

        def all_present(name: str, *args: object) -> object:
            return fakes[name] if name in fakes else real_import(name, *args)

        def no_metadata(dist_name: str) -> str:
            raise provisioning.importlib.metadata.PackageNotFoundError(dist_name)

        with (
            mock.patch.object(provisioning.importlib, "import_module", side_effect=all_present),
            mock.patch.object(provisioning.importlib.metadata, "version", side_effect=no_metadata),
        ):
            ready, text = provisioning.database_driver_report()
        self.assertTrue(ready)
        self.assertEqual(
            text,
            "PostgreSQL ready (psycopg 3.3.10 [binary], psycopg_pool 3.3.4) | "
            "MySQL ready (pymysql 1.2.4, cryptography 51.0.1, dbutils 3.2.0)",
        )

        def postgres_missing(name: str, *args: object) -> object:
            if name.startswith("psycopg"):
                raise ImportError(f"No module named {name!r}")
            return all_present(name, *args)

        with (
            mock.patch.object(provisioning.importlib, "import_module", side_effect=postgres_missing),
            mock.patch.object(provisioning.importlib.metadata, "version", side_effect=no_metadata),
        ):
            ready, text = provisioning.database_driver_report()
        self.assertFalse(ready)
        self.assertTrue(text.startswith("PostgreSQL not available (missing psycopg, psycopg_pool) | MySQL ready ("), text)

    def test_probe_reports_missing_driver_and_status_instead_of_raising(self) -> None:
        from rollback_control.storage.provisioning import ProbeStatus, missing_storage_drivers, probe_database

        with mock.patch.dict(sys.modules, {"pymysql": None, "psycopg": None}):
            self.assertEqual(probe_database(self.MYSQL).status, ProbeStatus.DRIVER_MISSING)
            self.assertIn("pymysql", missing_storage_drivers("mysql"))
            self.assertEqual(missing_storage_drivers("postgresql"), ["psycopg"])
        self.assertEqual(missing_storage_drivers("sqlite"), [])


if __name__ == "__main__":
    unittest.main()
